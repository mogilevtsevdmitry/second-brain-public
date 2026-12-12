from __future__ import annotations

import hashlib
import json
import sqlite3
from collections import defaultdict, deque
from contextlib import contextmanager
from datetime import datetime, timezone

from .settings import Settings
from .workspace_schema import SCHEMA as WORKSPACE_SCHEMA


def now():
    return datetime.now(timezone.utc).isoformat()


def digest(text: str):
    return hashlib.sha256(text.encode()).hexdigest()


SCHEMA = """
CREATE TABLE IF NOT EXISTS records (
 id TEXT PRIMARY KEY, source TEXT NOT NULL, external_id TEXT NOT NULL,
 title TEXT NOT NULL, project TEXT NOT NULL, updated_at TEXT NOT NULL,
 revision TEXT NOT NULL, location TEXT NOT NULL, message_count INTEGER NOT NULL,
 UNIQUE(source, external_id));
CREATE TABLE IF NOT EXISTS messages (
 record_id TEXT NOT NULL, position INTEGER NOT NULL, role TEXT NOT NULL,
 text TEXT NOT NULL, timestamp TEXT, PRIMARY KEY(record_id, position));
CREATE TABLE IF NOT EXISTS chunks (
 id TEXT PRIMARY KEY, record_id TEXT NOT NULL, revision TEXT NOT NULL,
 position INTEGER NOT NULL, text TEXT NOT NULL, content_hash TEXT NOT NULL,
 embedding_key TEXT);
CREATE INDEX IF NOT EXISTS chunks_record ON chunks(record_id);
CREATE INDEX IF NOT EXISTS chunks_index_metadata ON chunks(embedding_key,record_id,position,id);
CREATE INDEX IF NOT EXISTS chunks_embedding ON chunks(embedding_key);
CREATE INDEX IF NOT EXISTS records_source_stats ON records(source,message_count,updated_at);
CREATE INDEX IF NOT EXISTS records_project ON records(project);
CREATE INDEX IF NOT EXISTS records_retrieval_metadata ON records(id,revision,source,project,updated_at);
CREATE VIRTUAL TABLE IF NOT EXISTS chunk_fts USING fts5(
 id UNINDEXED, title, text, project, tokenize='unicode61 remove_diacritics 2');
CREATE TABLE IF NOT EXISTS vector_metadata_updates (
 chunk_id TEXT PRIMARY KEY REFERENCES chunks(id) ON DELETE CASCADE,
 embedding_key TEXT NOT NULL, revision TEXT NOT NULL, source TEXT NOT NULL, project TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS vector_metadata_model ON vector_metadata_updates(embedding_key);
CREATE TABLE IF NOT EXISTS imports (
 path TEXT PRIMARY KEY, signature TEXT NOT NULL, updated_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS record_metadata (record_id TEXT PRIMARY KEY, kind TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS embedding_cache (
 content_hash TEXT NOT NULL, model_key TEXT NOT NULL, vector BLOB NOT NULL,
 PRIMARY KEY(content_hash,model_key));
"""

SCHEMA_VERSION = 1


def catalog_version(conn):
    version = conn.execute("PRAGMA user_version").fetchone()[0]
    if version not in (0, SCHEMA_VERSION):
        raise RuntimeError(f"unsupported_schema_version:{version}")
    if version == 0:
        columns = {row[1] for row in conn.execute("PRAGMA table_info(messages)")}
        if columns and columns != {"record_id", "position", "role", "text", "timestamp"}:
            raise RuntimeError("unsupported_legacy_messages_schema")
    return version


@contextmanager
def connection(settings: Settings):
    settings.check_storage()
    settings.db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(settings.db_path, timeout=30)
    try:
        version = catalog_version(conn)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA foreign_keys=ON")
        if version == 0:
            conn.executescript(
                "BEGIN IMMEDIATE;\n"
                + SCHEMA
                + WORKSPACE_SCHEMA
                + f"\nPRAGMA user_version={SCHEMA_VERSION};\nCOMMIT;"
            )
        yield conn
        conn.commit()
    except BaseException:
        conn.rollback()
        raise
    finally:
        conn.close()


def split_text(text: str, size=2200):
    # Source messages remain intact. Only search fragments are split.
    offset = 0
    while offset < len(text):
        end = min(offset + size, len(text))
        if end < len(text):
            boundary = max(
                text.rfind("\n", offset + size // 2, end), text.rfind(" ", offset + size // 2, end)
            )
            if boundary > offset:
                end = boundary
        yield text[offset:end]
        offset = end


def save_record(settings, conn, record):
    if record["source"] == "telegram":
        from .telegram_source import merge_group_export

        record = merge_group_export(settings, conn, record)
    payload = json.dumps(record, ensure_ascii=False, sort_keys=True)
    revision = digest(payload)
    rid = digest(record["source"] + ":" + record["external_id"])[:24]
    existing = conn.execute("SELECT revision,title,project FROM records WHERE id=?", (rid,)).fetchone()
    if existing and existing["revision"] == revision:
        return False
    if existing:
        # Derived review never silently survives a change to its source revision.
        conn.execute(
            """UPDATE memory_cards SET status='candidate',reviewed_signature=''
            WHERE id IN (SELECT card_id FROM memory_evidence WHERE record_id=?)""",
            (rid,),
        )
    archive = settings.data_dir / "archive" / record["source"] / rid
    archive.mkdir(parents=True, exist_ok=True)
    target = archive / (revision + ".json")
    if not target.exists():
        temp = target.with_suffix(".tmp")
        temp.write_text(payload, encoding="utf-8")
        temp.replace(target)
    previous = conn.execute(
        "SELECT * FROM chunks WHERE record_id=? ORDER BY position,rowid", (rid,)
    ).fetchall()
    available = defaultdict(deque)
    # Equal text can occur more than once. Retain every occurrence at most once.
    for part in sorted(previous, key=lambda p: (p["embedding_key"] is None, p["position"])):
        available[(part["content_hash"], part["text"])].append(part)
    reserved = {p["id"] for p in previous}
    kept = set()
    fts_metadata_changed = not existing or (existing["title"], existing["project"]) != (
        record["title"],
        record.get("project", ""),
    )
    conn.execute("DELETE FROM messages WHERE record_id=?", (rid,))
    conn.execute(
        """INSERT OR REPLACE INTO records
        (id,source,external_id,title,project,updated_at,revision,location,message_count)
        VALUES(?,?,?,?,?,?,?,?,?)""",
        (
            rid,
            record["source"],
            record["external_id"],
            record["title"],
            record.get("project", ""),
            record["updated_at"],
            revision,
            record.get("location", ""),
            len(record["messages"]),
        ),
    )
    conn.execute(
        "INSERT OR REPLACE INTO record_metadata VALUES(?,?)", (rid, record.get("kind", "conversation"))
    )
    for i, msg in enumerate(record["messages"]):
        conn.execute(
            "INSERT INTO messages(record_id,position,role,text,timestamp) VALUES(?,?,?,?,?)",
            (rid, i, msg["role"], msg["text"], msg.get("timestamp")),
        )
        for part_no, text in enumerate(split_text(msg["text"])):
            content_hash = digest(text)
            matches = available[(content_hash, text)]
            if matches:
                old = matches.popleft()
                cid = old["id"]
                kept.add(cid)
                conn.execute("UPDATE chunks SET revision=?,position=? WHERE id=?", (revision, i, cid))
                if old["embedding_key"]:
                    conn.execute(
                        "INSERT OR REPLACE INTO vector_metadata_updates VALUES(?,?,?,?,?)",
                        (cid, old["embedding_key"], revision, record["source"], record.get("project", "")),
                    )
                if not fts_metadata_changed:
                    continue
                conn.execute("DELETE FROM chunk_fts WHERE id=?", (cid,))
            else:
                # Ordinals alone can collide after deleting one of several equal occurrences.
                nonce = 0
                while True:
                    cid = digest(f"{rid}:fragment-v2:{content_hash}:{i}:{part_no}:{nonce}")[:32]
                    if cid not in reserved:
                        break
                    nonce += 1
                reserved.add(cid)
                kept.add(cid)
                conn.execute(
                    "INSERT INTO chunks VALUES(?,?,?,?,?,?,NULL)", (cid, rid, revision, i, text, content_hash)
                )
            conn.execute(
                "INSERT INTO chunk_fts VALUES(?,?,?,?)",
                (cid, record["title"], text, record.get("project", "")),
            )
    for old in previous:
        if old["id"] not in kept:
            conn.execute("DELETE FROM chunk_fts WHERE id=?", (old["id"],))
            conn.execute("DELETE FROM chunks WHERE id=?", (old["id"],))
    return True


def get_state(conn, key, default=None):
    row = conn.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return json.loads(row["value"]) if row else default


def put_state(conn, key, value):
    conn.execute("INSERT OR REPLACE INTO state VALUES(?,?)", (key, json.dumps(value, ensure_ascii=False)))
