from __future__ import annotations

import threading
import time
from contextlib import contextmanager

from .exporter import export_texts, job_lock
from .import_workers import isolated_import
from .retrieval import Search
from .store import connection, get_state, now, put_state


class Service:
    def __init__(self, settings, search=None):
        self.settings = settings
        self.search = search or Search(settings)
        self.lock = threading.Lock()
        self.waiter_lock = threading.Lock()
        self.waiting_writers = 0
        self.job = None
        self.stop = threading.Event()
        self.backfill_cursor = 0
        self.backfill_after = {}
        self.backup_after = 0.0

    def progress(self, **fields):
        if self.job:
            self.job.update(fields)

    @contextmanager
    def writing(self):
        with self.waiter_lock:
            if self.waiting_writers:
                raise RuntimeError("Ожидается сохранение пользовательской операции")
        if not self.lock.acquire(blocking=False):
            raise RuntimeError("Задача уже выполняется")
        try:
            with job_lock(self.settings):
                yield
        finally:
            self.lock.release()

    def run(self, kind, **args):
        with self.writing():
            return self.execute(kind, **args)

    @contextmanager
    def writing_when_idle(self, timeout=30):
        deadline = time.monotonic() + timeout
        with self.waiter_lock:
            self.waiting_writers += 1
        acquired = False
        guard = None
        try:
            acquired = self.lock.acquire(timeout=max(0, deadline - time.monotonic()))
            if not acquired:
                raise RuntimeError("Задача уже выполняется")
            while True:
                candidate = job_lock(self.settings)
                try:
                    candidate.__enter__()
                    guard = candidate
                    break
                except RuntimeError:
                    if time.monotonic() >= deadline or self.stop.wait(0.1):
                        raise
            yield
        finally:
            try:
                if guard is not None:
                    guard.__exit__(None, None, None)
            finally:
                if acquired:
                    self.lock.release()
                with self.waiter_lock:
                    self.waiting_writers -= 1

    def execute(self, kind, **args):
        self.settings.refresh_operational()
        self.job = {"kind": kind, "state": "running", "started_at": now()}
        try:
            if kind == "import":
                result = isolated_import(self.settings, args.get("source", "all"), self.progress)
            elif kind == "knowledge":
                from .workspace import extract

                result = extract(self.settings, args.get("limit", 8))
            elif kind == "index":
                result = self.search.index_pending(self.progress, limit=args.get("limit", 64))
            elif kind == "export":
                result = export_texts(self.settings, args.get("push", False))
            elif kind == "backup":
                from .backups import create_backups

                result = create_backups(self.settings, self.progress, scheduled=args.get("scheduled", False))
            else:
                raise ValueError("Неизвестная задача")
            self.job.update(state="done", finished_at=now(), result=result)
        except Exception as exc:
            self.job.update(state="error", finished_at=now(), error=type(exc).__name__)
            raise
        finally:
            with connection(self.settings) as conn:
                put_state(conn, "last_job", self.job)
        return result

    def submit(self, kind, **args):
        # Reserve the in-process lock synchronously: a second HTTP request gets 409.
        with self.waiter_lock:
            if self.waiting_writers:
                return False
        if not self.lock.acquire(blocking=False):
            return False
        guard = job_lock(self.settings)
        try:
            guard.__enter__()
        except RuntimeError:
            self.lock.release()
            return False

        def worker():
            try:
                self.execute(kind, **args)
            except Exception:
                if not self.job or self.job.get("state") != "error":
                    self.job = {"kind": kind, "state": "error", "error": "StorageOrLockError"}
            finally:
                guard.__exit__(None, None, None)
                self.lock.release()

        self.job = {"kind": kind, "state": "queued", "started_at": now()}
        threading.Thread(target=worker, daemon=True).start()
        return True

    def pending_index(self):
        with connection(self.settings) as conn:
            return conn.execute(
                "SELECT (SELECT count(*) FROM chunks WHERE embedding_key IS NULL OR embedding_key!=?) + (SELECT count(*) FROM vector_metadata_updates)",
                (self.search.embedder.key,),
            ).fetchone()[0]

    def semantic_candidates(self, generator, record_id, project, expected_revision=""):
        """Infer outside writer ownership; commit only exact quotes of the unchanged source."""
        import numpy as np

        from . import workspace as ws
        from .answers import MODEL, SEMANTIC_PROMPT_VERSION, prepare
        from .exporter import redact
        from .store import digest

        with connection(self.settings) as conn:
            record = conn.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
            aliases = ws.project_names(conn, project) or []
            if not record or record["project"].casefold() not in {a.casefold() for a in aliases}:
                raise ws.WorkspaceError("Запись не найдена в выбранном проекте", 404)
            if expected_revision and record["revision"] != expected_revision:
                raise ws.WorkspaceError("Источник обновился. Открой актуальную запись.", 409)
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT c.*,r.title,r.source,r.project,m.role,m.timestamp AS message_timestamp FROM chunks c JOIN records r ON r.id=c.record_id LEFT JOIN messages m ON m.record_id=c.record_id AND m.position=c.position WHERE c.record_id=? ORDER BY c.position,c.rowid",
                    (record_id,),
                )
            ]
        indexes = sorted(set(np.linspace(0, len(rows) - 1, min(8, len(rows)), dtype=int))) if rows else []
        evidence = prepare([rows[i] for i in indexes])
        result = (
            generator.generate(
                "Выдели решения, обязательства и полезные знания из этих фрагментов.", evidence
            )
            if evidence
            else {"statements": []}
        )
        model = result.get("model", MODEL)
        allowed = {e["id"]: e for e in evidence}
        ids = []
        seen_quotes = set()
        with self.writing_when_idle():
            with connection(self.settings) as conn:
                current = conn.execute("SELECT * FROM records WHERE id=?", (record_id,)).fetchone()
                if not current or current["revision"] != record["revision"]:
                    raise ws.WorkspaceError("Источник изменился. Повтори извлечение по новой версии.", 409)
                if current["project"].casefold() not in {
                    a.casefold() for a in (ws.project_names(conn, project) or [])
                }:
                    raise ws.WorkspaceError("Изменилась область проекта", 409)
                for statement in result["statements"]:
                    refs = statement.get("sources", [])
                    kind = statement.get("kind")
                    if len(refs) != 1 or kind not in ws.KINDS or refs[0]["id"] not in allowed:
                        continue
                    quote = refs[0]["quote"]
                    item = allowed[refs[0]["id"]]
                    if (
                        not 24 <= len(quote) <= 700
                        or statement["text"] != quote
                        or quote not in item["text"]
                        or redact(quote) != quote
                    ):
                        continue
                    source_message = conn.execute(
                        "SELECT text FROM messages WHERE record_id=? AND position=?",
                        (record_id, item["position"]),
                    ).fetchone()
                    if not source_message or not ws.natural_quote(source_message[0], quote):
                        continue
                    identity = (item["position"], quote)
                    if identity in seen_quotes:
                        continue
                    seen_quotes.add(identity)
                    cid = ws._add(conn, current, item["position"], quote, kind)
                    conn.execute(
                        "INSERT OR IGNORE INTO memory_semantic_evidence VALUES(?,?,?,?,?,?,?,?)",
                        (
                            cid,
                            record_id,
                            current["revision"],
                            item["position"],
                            digest(quote),
                            model,
                            SEMANTIC_PROMPT_VERSION,
                            now(),
                        ),
                    )
                    ids.append(cid)
        return {
            "card_ids": sorted(set(ids)),
            "suggestions_only": True,
            "source_revision": record["revision"],
            "coverage": {
                "total_parts": len(rows),
                "evidence_parts_included": len(evidence),
                "truncated": len(rows) > len(evidence),
            },
            "model": model,
            "prompt_version": SEMANTIC_PROMPT_VERSION,
        }

    def catch_up(self, kind):
        # Release writer ownership after each committed batch; stop between batches.
        while not self.stop.is_set():
            if kind == "index":
                if not self.pending_index():
                    return
                result = self.run("index")
                if not result.get("indexed") and not result.get("metadata_updated"):
                    return
            else:
                result = self.run("knowledge", limit=32)
                if not result.get("processed") or not result.get("remaining"):
                    return

    def scheduler(self):
        # The interval is idle time after a full sync, not time spent inside it.
        # Otherwise slow exports immediately trigger another import and starve indexing.
        last_sync = time.monotonic()
        while not self.stop.wait(5):
            due = time.monotonic() - last_sync >= self.settings.interval
            jobs = [("knowledge", {}), ("index", {})]
            if due:
                jobs += [
                    ("import", {}),
                    ("knowledge", {}),
                    ("index", {}),
                ]
            else:
                try:
                    source = self.next_backfill()
                except Exception:
                    source = None  # A disconnected SSD must not terminate the scheduler thread.
                if source:
                    jobs += [("import", {"source": source}), ("knowledge", {}), ("index", {})]
            # Full encrypted snapshots have a separate daily clock from imports/exports.
            if time.monotonic() >= self.backup_after:
                try:
                    from .backups import backup_due_targets

                    self.settings.refresh_operational()
                    if backup_due_targets(self.settings):
                        jobs.append(("backup", {"scheduled": True}))
                except Exception:
                    self.backup_after = time.monotonic() + 300
            if due:
                jobs.append(("export", {"push": self.settings.auto_push}))
            for kind, args in jobs:
                if self.stop.is_set():
                    return
                try:
                    if kind in ("knowledge", "index"):
                        self.catch_up(kind)
                    else:
                        result = self.run(kind, **args)
                        if kind == "import" and args.get("source"):
                            self.backfill_after[args["source"]] = time.monotonic() + (
                                5 if result.get("imported") or result.get("scanned") else 300
                            )
                except Exception:
                    # Retry on the next tick; preserve backup attempts after model failures.
                    continue
                finally:
                    if kind == "backup":
                        self.backup_after = time.monotonic() + 300
            if due:
                last_sync = time.monotonic()

    def next_backfill(self):
        """One bounded source pass between index drains; normal backups/exports keep their turn."""
        sources = ("obsidian", "gmail", "yandex_mail")
        with connection(self.settings) as conn:
            for step in range(len(sources)):
                i = (self.backfill_cursor + step) % len(sources)
                name = sources[i]
                state = get_state(conn, "source:" + name, {})
                details = state.get("details", {})
                if (
                    details.get("backfill_remaining", 0) or details.get("mailboxes_pending", 0)
                ) and time.monotonic() >= self.backfill_after.get(name, 0):
                    self.backfill_cursor = (i + 1) % len(sources)
                    return name
        return None

    def status(self):
        with connection(self.settings) as conn:
            records = conn.execute("SELECT count(*) FROM records").fetchone()[0]
            chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
            indexed = conn.execute(
                "SELECT count(*) FROM chunks WHERE embedding_key=?", (self.search.embedder.key,)
            ).fetchone()[0]
            sources = [
                dict(r)
                for r in conn.execute("""SELECT source,count(*) AS records,
                sum(message_count) AS messages,max(updated_at) AS updated_at FROM records GROUP BY source""")
            ]
            projects = [
                dict(r)
                for r in conn.execute("""SELECT COALESCE(p.name,r.project) AS project,count(*) AS records FROM records r
                LEFT JOIN memory_aliases a ON a.alias=r.project COLLATE NOCASE
                LEFT JOIN memory_projects p ON p.id=a.project_id
                WHERE r.project!='' GROUP BY COALESCE(p.name,r.project) ORDER BY records DESC""")
            ]
            result = {
                "records": records,
                "chunks": chunks,
                "indexed": indexed,
                "sources": sources,
                "projects": projects,
                "last_import": get_state(conn, "last_import"),
                "last_export": get_state(conn, "last_export"),
                "job": self.job or get_state(conn, "last_job"),
                "model": self.settings.model,
                "model_ready": self.search.embedder.ready,
                "storage": {
                    "connected": True,
                    "path": str(self.settings.data_dir),
                    "managed_volume": self.settings.volume is not None,
                },
                "github_repo": self.settings.github_repo,
                "auto_push": self.settings.auto_push,
                "interval": self.settings.interval,
            }
        return result
