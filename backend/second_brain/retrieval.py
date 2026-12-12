from __future__ import annotations

import re
import threading
import time

import numpy as np

from .store import connection, digest, now, put_state

MODEL_REVISION = "761b726dd34fb83930e26aab4e9ac3899aa1fa78"
STOP_WORDS = set(
    """и в во на по не ни но а о об от до из за к ко с со у для при над под без
    как что это этот эта эти то тот та те мы вы я он она они оно мне нам вам меня нас вас
    его ее их наш наши наша наше свой свои себя себе был была были будет было быть есть
    где когда куда почему зачем какой какая какие чтобы если или же уже еще ещё ли бы
    the a an of to for in on and or is are was were be how what why where when we you it
    can could should would with from by as at not do does did this that our your""".split()
)


def token_windows(tokenizer, text, size=480):
    offsets = tokenizer.encode(text, add_special_tokens=False).offsets
    if not offsets:
        return [text]
    result, start = [], 0
    for i in range(size, len(offsets), size):
        end = offsets[i][0]
        if end > start:
            result.append(text[start:end])
            start = end
    result.append(text[start:])
    return result


class Embeddings:
    """Local ONNX embeddings; text is never sent to an external provider."""

    def __init__(self, settings, *, offline=False):
        self.settings = settings
        self.offline = offline
        self._model = None
        self._tokenizer = None
        self.lock = threading.Lock()
        self.key = digest(f"{settings.model}:{MODEL_REVISION}:quantized:384:mean:normalized:window-mean-v2")

    def load(self):
        with self.lock:
            if self._model is None:
                from fastembed import TextEmbedding
                from fastembed.common.model_description import ModelSource, PoolingType

                self.settings.check_storage()
                model_path = None
                if self.settings.model == "intfloat/multilingual-e5-small":
                    from huggingface_hub import snapshot_download

                    directory = self.settings.data_dir / "models" / ("e5-" + MODEL_REVISION[:12])
                    required = [
                        "onnx/model_quantized.onnx",
                        "config.json",
                        "tokenizer.json",
                        "tokenizer_config.json",
                        "special_tokens_map.json",
                    ]
                    if all((directory / name).is_file() for name in required):
                        model_path = str(directory)  # Fully offline warm/cold starts after first download.
                    elif self.offline:
                        raise RuntimeError("restored_embedding_model_incomplete")
                    else:
                        model_path = snapshot_download(
                            "Xenova/multilingual-e5-small",
                            revision=MODEL_REVISION,
                            local_dir=str(directory),
                            allow_patterns=required,
                        )
                    supported = {x["model"] for x in TextEmbedding.list_supported_models()}
                    if self.settings.model not in supported:
                        TextEmbedding.add_custom_model(
                            model=self.settings.model,
                            pooling=PoolingType.MEAN,
                            normalization=True,
                            sources=ModelSource(hf="Xenova/multilingual-e5-small"),
                            dim=384,
                            model_file="onnx/model_quantized.onnx",
                            license="MIT",
                            size_in_gb=0.12,
                        )
                self._model = TextEmbedding(
                    model_name=self.settings.model,
                    threads=4,
                    cache_dir=str(self.settings.data_dir / "models"),
                    specific_model_path=model_path,
                    local_files_only=self.offline,
                )
                from tokenizers import Tokenizer

                self._tokenizer = Tokenizer.from_str(self._model.model.tokenizer.to_str())
                self._tokenizer.no_truncation()
                self._tokenizer.no_padding()
        return self._model

    def documents(self, texts):
        if self.settings.model == "intfloat/multilingual-e5-small":
            model = self.load()
            windows = [token_windows(self._tokenizer, text) for text in texts]
            vectors = iter(
                model.embed(["passage: " + window for group in windows for window in group], batch_size=32)
            )
            output = []
            for group in windows:
                vector = np.mean([next(vectors) for _ in group], axis=0)
                output.append(vector / max(float(np.linalg.norm(vector)), 1e-12))
            return output
        return list(self.load().passage_embed(texts, batch_size=32))

    def query(self, text):
        if self.settings.model == "intfloat/multilingual-e5-small":
            return next(self.load().embed(["query: " + text]))
        return next(self.load().query_embed(text))

    @property
    def ready(self):
        return self._model is not None


class Search:
    def __init__(self, settings, embedder=None):
        self.settings = settings
        self.embedder = embedder or Embeddings(settings)
        self.vector_lock = threading.RLock()
        from .ranking import LocalReranker

        self.reranker = LocalReranker(settings)

    def vectors(self):
        import lancedb

        self.settings.check_storage()
        return lancedb.connect(str(self.settings.data_dir / "indexes/vectors"))

    @property
    def table_name(self):
        return "chunks_" + self.embedder.key[:16]

    def seed_existing_cache(self):
        """Reuse already-computed vectors when upgrading from the first release."""
        with connection(self.settings) as conn:
            hashes = {
                r["id"]: r["content_hash"]
                for r in conn.execute(
                    "SELECT id,content_hash FROM chunks WHERE embedding_key=?", (self.embedder.key,)
                )
            }
        if not hashes:
            return {"seeded": 0}
        with self.vector_lock:
            db = self.vectors()
            if self.table_name not in db.table_names():
                return {"seeded": 0}
            arrow = db.open_table(self.table_name).to_arrow().select(["id", "vector"])
        count = 0
        for batch in arrow.to_batches(max_chunksize=256):
            with connection(self.settings) as conn:
                for row in batch.to_pylist():
                    if row["id"] not in hashes:
                        continue
                    data = np.asarray(row["vector"], dtype=np.float32).tobytes()
                    result = conn.execute(
                        "INSERT OR IGNORE INTO embedding_cache VALUES(?,?,?)",
                        (hashes[row["id"]], self.embedder.key, data),
                    )
                    count += result.rowcount
        return {"seeded": count}

    def refresh_metadata(self, limit=512):
        """Replay bounded records of metadata work, never encode their unchanged text."""
        with connection(self.settings) as conn:
            rows = conn.execute(
                """WITH selected AS MATERIALIZED (
                    SELECT c.record_id,q.embedding_key FROM vector_metadata_updates q
                    JOIN chunks c ON c.id=q.chunk_id
                    GROUP BY c.record_id,q.embedding_key ORDER BY c.record_id LIMIT ?
                ) SELECT q.* FROM vector_metadata_updates q JOIN chunks c ON c.id=q.chunk_id
                JOIN selected s ON s.record_id=c.record_id AND s.embedding_key=q.embedding_key
                ORDER BY q.chunk_id""",
                (limit,),
            ).fetchall()
        groups = {}
        for row in rows:
            key = (row["embedding_key"], row["revision"], row["source"], row["project"])
            groups.setdefault(key, []).append(row["chunk_id"])
        for (model_key, revision, source, project), ids in groups.items():
            predicate = "id IN (" + ",".join("'" + cid.replace("'", "''") + "'" for cid in ids) + ")"
            with self.vector_lock:
                db = self.vectors()
                name = "chunks_" + model_key[:16]
                present = set()
                if name in db.table_names():
                    table = db.open_table(name)
                    present = {
                        r["id"]
                        for r in table.search().where(predicate).select(["id"]).limit(len(ids)).to_list()
                    }
                    if present:
                        table.update(
                            where=predicate,
                            values={"revision": revision, "source": source, "project": project},
                        )
            with connection(self.settings) as conn:
                for cid in ids:
                    if cid not in present:
                        conn.execute(
                            "UPDATE chunks SET embedding_key=NULL WHERE id=? AND revision=? AND embedding_key=?",
                            (cid, revision, model_key),
                        )
                    conn.execute(
                        "DELETE FROM vector_metadata_updates WHERE chunk_id=? AND revision=? AND embedding_key=?",
                        (cid, revision, model_key),
                    )
        return len(rows)

    def index_pending(self, progress=lambda **kw: None, limit=512):
        metadata_updated = self.refresh_metadata(limit)
        with connection(self.settings) as conn:
            rows = conn.execute(
                """WITH candidates AS MATERIALIZED (
                    SELECT c.id,r.source,r.project,r.updated_at,c.position
                    FROM chunks c JOIN records r INDEXED BY records_retrieval_metadata ON r.id=c.record_id
                    WHERE c.embedding_key IS NULL OR c.embedding_key!=?
                    ORDER BY r.updated_at DESC,c.position LIMIT ?
                ) SELECT c.*,p.source,p.project FROM candidates p JOIN chunks c ON c.id=p.id
                ORDER BY p.updated_at DESC,p.position""",
                (self.embedder.key, limit),
            ).fetchall()
        done = 0
        # Persist each batch so interrupted indexing can resume.
        # Persist bounded batches, reducing full merge transactions during backfill.
        for start in range(0, len(rows), 128):
            batch = rows[start : start + 128]
            cached = {}
            with connection(self.settings) as conn:
                for row in batch:
                    saved = conn.execute(
                        "SELECT vector FROM embedding_cache WHERE content_hash=? AND model_key=?",
                        (row["content_hash"], self.embedder.key),
                    ).fetchone()
                    if saved:
                        cached[row["content_hash"]] = np.frombuffer(saved["vector"], dtype=np.float32).copy()
            missing = {r["content_hash"]: r["text"] for r in batch if r["content_hash"] not in cached}
            if missing:
                new_vectors = self.embedder.documents(list(missing.values()))
                with connection(self.settings) as conn:
                    for key, vector in zip(missing, new_vectors, strict=True):
                        vector = np.asarray(vector, dtype=np.float32)
                        conn.execute(
                            "INSERT OR REPLACE INTO embedding_cache VALUES(?,?,?)",
                            (key, self.embedder.key, vector.tobytes()),
                        )
                        cached[key] = vector
            embeddings = [cached[r["content_hash"]] for r in batch]
            entries = [
                {
                    "id": r["id"],
                    "record_id": r["record_id"],
                    "revision": r["revision"],
                    "source": r["source"],
                    "project": r["project"],
                    "vector": v.tolist(),
                }
                for r, v in zip(batch, embeddings, strict=True)
            ]
            with self.vector_lock:
                db = self.vectors()
                if self.table_name in db.table_names():
                    table = db.open_table(self.table_name)
                    table.merge_insert("id").when_matched_update_all().when_not_matched_insert_all().execute(
                        entries
                    )
                else:
                    db.create_table(self.table_name, entries)
            with connection(self.settings) as conn:
                conn.executemany(
                    "UPDATE chunks SET embedding_key=? WHERE id=? AND revision=?",
                    [(self.embedder.key, r["id"], r["revision"]) for r in batch],
                )
            done += len(batch)
            progress(indexed=done, total=len(rows))
        # Old revisions are never shown; compact away their vectors after successful indexing.
        with connection(self.settings) as conn:
            active = {r["id"] for r in conn.execute("SELECT id FROM chunks")}
            put_state(conn, "last_index", {"at": now(), "indexed": done, "model": self.settings.model})
        with self.vector_lock:
            db = self.vectors()
            if self.table_name in db.table_names():
                table = db.open_table(self.table_name)
                stale = [
                    r["id"] for r in table.to_arrow().select(["id"]).to_pylist() if r["id"] not in active
                ]
                for offset in range(0, len(stale), 500):
                    table.delete(
                        "id IN (" + ",".join("'" + x + "'" for x in stale[offset : offset + 500]) + ")"
                    )
        return {"indexed": done, "metadata_updated": metadata_updated, "model": self.settings.model}

    def search(self, query, source="", project="", mode="hybrid", limit=30, rerank=False, *, exclude_ids=()):
        start = time.perf_counter()
        terms = [t for t in dict.fromkeys(re.findall(r"[\w-]+", query.lower())) if t not in STOP_WORDS]
        # Quoted FTS tokens prevent operators supplied by a user from becoming SQL/FTS syntax.
        match = " OR ".join('"' + t.replace('"', '""') + '"*' for t in terms)
        where, params = "", []
        if source:
            where += " AND r.source=?"
            params.append(source)
        if exclude_ids:
            where += " AND r.id NOT IN (" + ",".join("?" for _ in exclude_ids) + ")"
            params.extend(exclude_ids)
        project_aliases = []
        if project:
            from .workspace import project_names

            with connection(self.settings) as conn:
                project_aliases = project_names(conn, project) or []
            where += " AND r.project COLLATE NOCASE IN (" + ",".join("?" for _ in project_aliases) + ")"
            params.extend(project_aliases)
        with connection(self.settings) as conn:
            lexical = (
                conn.execute(
                    """SELECT c.id, bm25(chunk_fts,0,4,1,2) AS score
                FROM chunk_fts JOIN chunks c ON c.id=chunk_fts.id
                JOIN records r ON r.id=c.record_id WHERE chunk_fts MATCH ?"""
                    + where
                    + " ORDER BY score LIMIT 70",
                    [match, *params],
                ).fetchall()
                if match
                else []
            )
        ranked = [r["id"] for r in lexical]
        scores = {cid: 1 / (60 + i + 1) for i, cid in enumerate(ranked)}
        via = {cid: ["lexical"] for cid in ranked}
        semantic_status = "not_requested"
        if mode == "hybrid":
            with self.vector_lock:
                db = self.vectors()
                available = self.table_name in db.table_names()
            if available:
                try:
                    vector = np.asarray(self.embedder.query(query), dtype=np.float32)
                    with self.vector_lock:
                        scan = db.open_table(self.table_name).search(vector).distance_type("cosine")
                        filters = []
                        if source:
                            filters.append("source = '" + source.replace("'", "''") + "'")
                        if project_aliases:
                            filters.append(
                                "lower(project) IN ("
                                + ",".join(
                                    "'" + value.lower().replace("'", "''") + "'" for value in project_aliases
                                )
                                + ")"
                            )
                        if exclude_ids:
                            filters.append(
                                "record_id NOT IN ("
                                + ",".join("'" + value.replace("'", "''") + "'" for value in exclude_ids)
                                + ")"
                            )
                        if filters:
                            with connection(self.settings) as conn:
                                pending = conn.execute(
                                    "SELECT chunk_id FROM vector_metadata_updates WHERE embedding_key=?",
                                    (self.embedder.key,),
                                ).fetchall()
                                allowed = (
                                    conn.execute(
                                        "SELECT q.chunk_id FROM vector_metadata_updates q JOIN chunks c ON c.id=q.chunk_id JOIN records r ON r.id=c.record_id WHERE q.embedding_key=?"
                                        + where,
                                        [self.embedder.key, *params],
                                    ).fetchall()
                                    if pending
                                    else []
                                )
                            expression = " AND ".join(filters)
                            if pending:

                                def quoted(rows):
                                    return ",".join(
                                        "'" + r["chunk_id"].replace("'", "''") + "'" for r in rows
                                    )

                                expression = "(" + expression + ") AND id NOT IN (" + quoted(pending) + ")"
                                if allowed:
                                    expression = "(" + expression + ") OR id IN (" + quoted(allowed) + ")"
                            scan = scan.where(expression, prefilter=True)
                        dense = scan.limit(70).to_list()
                    for i, r in enumerate(dense):
                        if r.get("_distance", 1) > 0.55:
                            continue
                        cid = r["id"]
                        scores[cid] = scores.get(cid, 0) + 1 / (60 + i + 1)
                        via.setdefault(cid, []).append("semantic")
                    semantic_status = "ready"
                except Exception:
                    semantic_status = "unavailable"
            else:
                semantic_status = "index_pending"
        if not scores:
            return {
                "results": [],
                "found_records": 0,
                "elapsed_ms": round((time.perf_counter() - start) * 1000, 1),
                "semantic_status": semantic_status,
                "reranker_status": "not_applicable" if rerank else "not_requested",
            }
        with connection(self.settings) as conn:
            ids = list(scores)
            records = conn.execute(
                """SELECT c.*,r.title,r.source,r.project,r.updated_at,m.role,m.timestamp AS message_timestamp FROM chunks c
                JOIN records r ON r.id=c.record_id LEFT JOIN messages m ON m.record_id=c.record_id AND m.position=c.position WHERE c.id IN ("""
                + ",".join("?" for _ in ids)
                + ")"
                + where,
                [*ids, *params],
            ).fetchall()
        exact = re.compile(r"\b(?:[a-z]+-\d+|[0-9a-f]{7,40})\b", re.I)
        identifiers = exact.findall(query)
        for r in records:
            if identifiers and any(x.lower() in (r["text"] + " " + r["title"]).lower() for x in identifiers):
                scores[r["id"]] += 0.1
        records = sorted(records, key=lambda r: scores[r["id"]], reverse=True)
        rrf_scores = dict(scores)
        reranker_status = "not_requested"
        if rerank and mode == "hybrid":
            unique_candidates = {}
            for row in records:
                unique_candidates.setdefault(row["record_id"], row)
            candidates = list(unique_candidates.values())[:40]
            try:
                values = (
                    self.reranker.rank(query, [r["title"] + "\n" + r["text"] for r in candidates])
                    if candidates
                    else None
                )
                if values is not None:
                    refined_scores = {cid: -1 + score for cid, score in scores.items()}
                    for row, value in zip(candidates, values, strict=True):
                        bonus = (
                            1
                            if identifiers
                            and any(
                                x.lower() in (row["text"] + " " + row["title"]).lower() for x in identifiers
                            )
                            else 0
                        )
                        refined_scores[row["id"]] = 1 / (1 + np.exp(-np.clip(value, -30, 30))) + bonus
                    scores = refined_scores
                    records = sorted(records, key=lambda r: scores[r["id"]], reverse=True)
                    reranker_status = "ready"
                else:
                    reranker_status = "not_installed"
            except Exception:
                reranker_status = "unavailable"
        results, groups = [], set()
        for r in records:
            if r["record_id"] in groups:
                continue
            groups.add(r["record_id"])
            results.append(
                {
                    "id": r["id"],
                    "record_id": r["record_id"],
                    "title": r["title"],
                    "source": r["source"],
                    "project": r["project"],
                    "updated_at": r["updated_at"],
                    "position": r["position"],
                    "revision": r["revision"],
                    "role": r["role"],
                    "message_timestamp": r["message_timestamp"],
                    "text": r["text"],
                    "via": via[r["id"]],
                    "score": round(float(scores[r["id"]]), 5),
                    "rrf_score": round(rrf_scores[r["id"]], 5),
                }
            )
            if len(results) >= limit:
                break
        return {
            "results": results,
            "found_records": len({row["record_id"] for row in records}),
            "elapsed_ms": round((time.perf_counter() - start) * 1000, 1),
            "semantic_status": semantic_status,
            "reranker_status": reranker_status,
        }
