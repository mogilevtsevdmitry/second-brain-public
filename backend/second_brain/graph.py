"""Catalogue-wide graph navigation; similarity is explicitly an unverified hypothesis."""

from collections import defaultdict

import numpy as np

from .store import connection, digest
from .workspace import graph_data, project_names


def centroids(conn, record_ids, model_key):
    if not record_ids:
        return {}
    grouped = defaultdict(list)
    for start in range(0, len(record_ids), 400):
        part = record_ids[start : start + 400]
        placeholders = ",".join("?" for _ in part)
        chunks = conn.execute(
            f"SELECT id,record_id FROM chunks WHERE embedding_key=? AND record_id IN ({placeholders}) ORDER BY record_id,position,id",
            [model_key, *part],
        )
        for row in chunks:
            grouped[row["record_id"]].append(row["id"])
    selected = []
    for ids in grouped.values():
        selected.extend(
            ids[i] for i in sorted(set(np.linspace(0, len(ids) - 1, min(16, len(ids)), dtype=int)))
        )
    sums = {}
    for start in range(0, len(selected), 500):
        part = selected[start : start + 500]
        rows = conn.execute(
            "SELECT c.record_id,e.vector FROM chunks c JOIN embedding_cache e ON e.content_hash=c.content_hash AND e.model_key=? WHERE c.id IN ("
            + ",".join("?" for _ in part)
            + ")",
            [model_key, *part],
        )
        for row in rows:
            vector = np.frombuffer(row["vector"], dtype=np.float32)
            if not np.isfinite(vector).all():
                continue
            rid = row["record_id"]
            if rid not in sums:
                sums[rid] = np.zeros_like(vector)
            if sums[rid].shape != vector.shape:
                continue
            sums[rid] += vector
    result = {}
    for rid, value in sums.items():
        norm = np.linalg.norm(value)
        if norm > 0:
            result[rid] = value / norm
    return result


def similarity_links(vectors, threshold, neighbours=3):
    ids = sorted(vectors)
    if len(ids) < 2:
        return []
    matrix = np.stack([vectors[rid] for rid in ids])
    scores = matrix @ matrix.T
    np.fill_diagonal(scores, -1)
    pairs = {}
    for i, rid in enumerate(ids):
        for j in np.argsort(scores[i])[::-1][:neighbours]:
            score = float(scores[i, j])
            if score < threshold:
                continue
            pair = tuple(sorted((rid, ids[j])))
            pairs[pair] = score
    return [
        {
            "source": "record:" + a,
            "target": "record:" + b,
            "kind": "similarity",
            "confirmed": False,
            "similarity": round(score, 4),
        }
        for (a, b), score in sorted(pairs.items())
    ]


def explore(
    settings,
    search,
    limit=3000,
    offset=0,
    project="",
    source="",
    q="",
    similarity=False,
    min_similarity=0.85,
    record_id="",
    *,
    preview=False,
):
    filters, params = [], []
    info = {
        "status": "not_requested",
        "method": "cosine_of_sampled_fragment_centroids",
        "threshold": min_similarity,
        "checked_records": 0,
        "sample_limit": 300,
        "max_fragments_per_record": 16,
        "confirmed": False,
    }
    with connection(settings) as conn:
        aliases = project_names(conn, project) if project else None
        if aliases:
            filters.append("project IN (" + ",".join("?" for _ in aliases) + ")")
            params.extend(aliases)
        if source:
            filters.append("source=?")
            params.append(source)
        # q finds records outside the initial 3000-node view as well.
        if q:
            escaped = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            filters.append("(title LIKE ? ESCAPE '\\' OR project LIKE ? ESCAPE '\\')")
            params.extend(["%" + escaped + "%"] * 2)
        where = " WHERE " + " AND ".join(filters) if filters else ""
        total = 0 if preview else conn.execute("SELECT COUNT(*) FROM records" + where, params).fetchone()[0]
        canonical = {
            r["alias"]: r["name"]
            for r in conn.execute(
                "SELECT a.alias,p.name FROM memory_aliases a JOIN memory_projects p ON p.id=a.project_id"
            )
        }
        if preview:
            rows = conn.execute(
                "SELECT id,title,source,project FROM records ORDER BY rowid DESC LIMIT 24"
            ).fetchall()
        else:
            records = "records" if filters else "records INDEXED BY records_retrieval_metadata"
            # Select the page from metadata before fetching titles from the table.
            rows = conn.execute(
                f"""WITH page AS MATERIALIZED (
                    SELECT id,updated_at FROM {records}{where}
                    ORDER BY updated_at DESC,id LIMIT ? OFFSET ?
                )
                SELECT r.id,r.title,r.source,r.project FROM page p
                JOIN records r ON r.id=p.id ORDER BY p.updated_at DESC,p.id""",
                [*params, limit, offset],
            ).fetchall()
        vectors = {}
        if record_id:
            scoped = [r[0] for r in conn.execute("SELECT id FROM records" + where, params)]
            if record_id in scoped:
                vectors = centroids(conn, scoped, search.embedder.key)
                if record_id in vectors:
                    anchor = vectors[record_id]
                    ranked = sorted(
                        ((float(anchor @ v), rid) for rid, v in vectors.items() if rid != record_id),
                        reverse=True,
                    )
                    ids = [record_id] + [rid for score, rid in ranked if score >= min_similarity][
                        : min(39, limit - 1)
                    ]
                    rows = conn.execute(
                        "SELECT id,title,source,project FROM records WHERE id IN ("
                        + ",".join("?" for _ in ids)
                        + ")",
                        ids,
                    ).fetchall()
                    vectors = {rid: vectors[rid] for rid in ids if rid in vectors}
                    info["status"] = "ready"
                else:
                    rows = [r for r in rows if r["id"] == record_id]
                    if not rows:
                        rows = conn.execute(
                            "SELECT id,title,source,project FROM records WHERE id=?", (record_id,)
                        ).fetchall()
                    info["status"] = "index_pending"
            else:
                rows = []
                info["status"] = "anchor_not_found"
        elif similarity:
            vectors = centroids(conn, [r["id"] for r in rows[:300]], search.embedder.key)
            info["status"] = "ready" if vectors else "index_pending"
    nodes, links, hubs, groups = [], [], {}, defaultdict(list)
    for row in rows:
        project_label = canonical.get(row["project"], row["project"]) or "Без проекта"
        pid, sid = "project:" + digest(project_label)[:16], "source:" + row["source"]
        for key, kind, label in [(pid, "project", project_label), (sid, "source", row["source"])]:
            if key not in hubs:
                hubs[key] = dict(id=key, kind=kind, label=label, count=0)
            hubs[key]["count"] += 1
        rid = "record:" + row["id"]
        nodes.append(
            dict(
                id=rid,
                kind="record",
                label=row["title"],
                record_id=row["id"],
                project=project_label,
                source=row["source"],
                project_id=pid,
            )
        )
        links.extend(
            [
                dict(source=pid, target=rid, kind="project_membership"),
                dict(source=sid, target=rid, kind="source_membership"),
            ]
        )
        groups[project_label].append(dict(row))
    nodes.extend(hubs.values())
    if preview:
        return {"preview": True, "nodes": nodes, "links": links, "shown_records": len(rows)}
    card_nodes, card_links = graph_data(settings, {r["id"] for r in rows})
    nodes.extend(card_nodes)
    links.extend(card_links)
    if similarity or record_id:
        # Keep pairwise work bounded even when an anchor search has scanned the whole scope.
        vectors = dict(list(vectors.items())[:300])
        links.extend(similarity_links(vectors, min_similarity))
        info["checked_records"] = len(vectors)
    shown = len(rows)
    return {
        "projects": [
            dict(project=p, count=len(items), records=items[:3])
            for p, items in sorted(groups.items(), key=lambda x: -len(x[1]))[:8]
        ],
        "nodes": nodes,
        "links": links,
        "edge_type": "project_membership",
        "edge_types": [
            "project_membership",
            "source_membership",
            "evidence",
            "supports",
            "supersedes",
            "resolves",
            "arose_from",
            "similarity",
        ],
        "knowledge_limit": 300,
        "total_records": total,
        "shown_records": shown,
        "truncated": total > offset + shown if not record_id else total > shown,
        "next_offset": offset + shown if not record_id and offset + shown < total else None,
        "similarity": info,
    }
