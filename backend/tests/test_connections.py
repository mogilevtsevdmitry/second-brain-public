import json
import shutil
import sqlite3
from email.message import EmailMessage
from pathlib import Path

import numpy as np
import pytest
from fastapi.testclient import TestClient
from second_brain.api import create_app
from second_brain.backups import create_backups, prepare_snapshot, restore_probe
from second_brain.credentials import load_secret, secret_file
from second_brain.importers import import_sources
from second_brain.local_sources import cursor_records, kimi_records, opencode_records
from second_brain.mail_sources import choose_uids, parse_mail
from second_brain.retrieval import Search
from second_brain.service import Service
from second_brain.settings import Settings
from second_brain.store import connection, save_record


@pytest.fixture
def memory(tmp_path):
    return Settings(data_dir=tmp_path / "memory", volume=None, roots={})


def example(identity="one", text="Обсудили переход на новую архитектуру"):
    return {
        "source": "codex",
        "external_id": identity,
        "title": "Архитектура",
        "project": "Example",
        "updated_at": "2026-11-03T10:00:00Z",
        "messages": [{"role": "user", "text": text}],
    }


def test_obsidian_is_read_only_excludes_secrets_and_preserves_rename(memory, tmp_path):
    vault = tmp_path / "vault"
    (vault / "03-Проекты/Test").mkdir(parents=True)
    note = vault / "03-Проекты/Test/Решение.md"
    original = "# Решение\n\nСохранили причину выбора."
    note.write_text(original)
    (vault / "Пароли.md").write_text("private credential")
    (vault / ".obsidian").mkdir()
    (vault / ".obsidian/private.md").write_text("private settings")
    (vault / "exclude.md").write_text("---\nsecond_brain: exclude\n---\nPrivate")
    (vault / "escape.md").symlink_to(vault / "Пароли.md")
    memory.roots = {"obsidian": [str(vault)]}
    assert import_sources(memory, "obsidian")["imported"] == 1
    assert note.read_text() == original
    with connection(memory) as conn:
        rid = conn.execute("SELECT id FROM records").fetchone()[0]
    renamed = note.with_name("Итог.md")
    note.rename(renamed)
    assert import_sources(memory, "obsidian")["imported"] == 1
    with connection(memory) as conn:
        assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 1
        assert conn.execute("SELECT id FROM records").fetchone()[0] == rid
        assert conn.execute("SELECT kind FROM record_metadata").fetchone()[0] == "document"


def test_cursor_reads_only_visible_messages_never_credentials(tmp_path):
    path = tmp_path / "cursor.db"
    with sqlite3.connect(path) as conn:
        conn.executescript(
            "CREATE TABLE cursorDiskKV(key TEXT,value TEXT);CREATE TABLE ItemTable(key TEXT,value TEXT);"
        )
        composer = {
            "composerId": "one",
            "name": "Проект",
            "createdAt": 1000000000000,
            "speculativeSummarizationEncryptionKey": "DO_NOT_IMPORT_KEY",
            "fullConversationHeadersOnly": [{"bubbleId": "a", "type": 1}, {"bubbleId": "b", "type": 2}],
        }
        conn.execute("INSERT INTO ItemTable VALUES(?,?)", ("auth", "DO_NOT_IMPORT_CREDENTIAL"))
        conn.executemany(
            "INSERT INTO cursorDiskKV VALUES(?,?)",
            [
                ("composerData:one", json.dumps(composer)),
                ("composerData:empty", None),
                ("bubbleId:one:a", json.dumps({"type": 1, "text": "Вопрос пользователя"})),
                (
                    "bubbleId:one:b",
                    json.dumps(
                        {"type": 2, "text": "Ответ ассистента", "allThinkingBlocks": ["PRIVATE_REASONING"]}
                    ),
                ),
            ],
        )
    records = list(cursor_records(path))
    assert [m["role"] for m in records[0]["messages"]] == ["user", "assistant"]
    assert all(
        secret not in repr(records)
        for secret in ("DO_NOT_IMPORT_KEY", "DO_NOT_IMPORT_CREDENTIAL", "PRIVATE_REASONING")
    )


def test_opencode_v2_and_legacy_are_read_only_and_skip_subagents(tmp_path):
    path = tmp_path / "opencode.db"
    with sqlite3.connect(path) as conn:
        conn.executescript("""CREATE TABLE session_v2(id TEXT,parent_id TEXT,title TEXT,directory TEXT,time_updated INTEGER);
          CREATE TABLE session_message(id TEXT,session_id TEXT,type TEXT,seq INTEGER,time_created INTEGER,data TEXT);
          CREATE TABLE credential(secret TEXT); INSERT INTO credential VALUES('PRIVATE_KEY');""")
        conn.executemany(
            "INSERT INTO session_v2 VALUES(?,?,?,?,?)",
            [("main", None, "Main", "", 1000000000000), ("child", "main", "Subagent", "", 1000000000000)],
        )
        conn.executemany(
            "INSERT INTO session_message VALUES(?,?,?,?,?,?)",
            [
                ("a", "main", "user", 1, 1000000000000, json.dumps({"text": "Вопрос"})),
                (
                    "b",
                    "main",
                    "assistant",
                    2,
                    1000000000000,
                    json.dumps({"content": [{"type": "text", "text": "Ответ"}]}),
                ),
                ("c", "child", "user", 1, 1000000000000, json.dumps({"text": "Служебное"})),
            ],
        )
    data = list(opencode_records(path))
    assert len(data) == 1 and len(data[0]["messages"]) == 2
    assert "PRIVATE_KEY" not in repr(data)


def test_kimi_wire_and_context_exclude_system_and_title_jobs(tmp_path):
    wire = tmp_path / "session_main/agents/main/wire.jsonl"
    wire.parent.mkdir(parents=True)
    events = [
        {"type": "config.update", "systemPrompt": "SYSTEM_ONLY"},
        {
            "type": "context.append_message",
            "message": {"role": "user", "content": [{"type": "text", "text": "Вопрос"}]},
        },
        {
            "type": "context.append_message",
            "message": {"role": "assistant", "content": [{"type": "text", "text": "Ответ"}]},
        },
        {"type": "context.append_message", "message": {"role": "tool", "content": "TOOL_ONLY"}},
    ]
    wire.write_text("\n".join(json.dumps(x) for x in events))
    title = tmp_path / "ctitle-hidden/agents/main/wire.jsonl"
    title.parent.mkdir(parents=True)
    shutil.copy(wire, title)
    records = [x for x in kimi_records([tmp_path]) if x]
    assert len(records) == 1 and len(records[0]["messages"]) == 2
    assert "SYSTEM_ONLY" not in repr(records) and "TOOL_ONLY" not in repr(records)


class CountingEmbedding:
    key = "counting-model"
    ready = True

    def __init__(self):
        self.computed = 0

    def documents(self, texts):
        self.computed += len(texts)
        return [np.array([1.0, 0.0], dtype=np.float32) for _ in texts]

    def query(self, text):
        return np.array([1.0, 0.0], dtype=np.float32)


def test_embeddings_reused_for_unchanged_text_across_revisions(memory):
    one = example()
    two = example("two")
    with connection(memory) as conn:
        save_record(memory, conn, one)
        save_record(memory, conn, two)
    embedder = CountingEmbedding()
    search = Search(memory, embedder)
    search.index_pending()
    assert embedder.computed == 1
    one["messages"].append({"role": "assistant", "text": "Новая часть беседы"})
    with connection(memory) as conn:
        save_record(memory, conn, one)
    search.index_pending()
    assert embedder.computed == 2


def test_mail_html_never_fetches_trackers_and_stores_attachments(memory):
    memory.check_storage()
    message = EmailMessage()
    message["Subject"] = "Договор"
    message["Message-ID"] = "<reply@example.test>"
    message["References"] = "<root@example.test>"
    message["From"] = "sender@example.test"
    message["To"] = "user@example.test"
    message.set_content(
        '<html><style>HIDDEN_STYLE</style><script>HIDDEN_SCRIPT</script><p>Текст письма</p><img src="https://tracker.invalid/pixel"></html>',
        subtype="html",
    )
    message.add_attachment(
        b"example-document", maintype="application", subtype="pdf", filename="../../contract.pdf"
    )
    data = parse_mail(message.as_bytes(), memory)
    assert data["thread"] == "<root@example.test>"
    assert "Текст письма" in data["text"]
    assert "HIDDEN_SCRIPT" not in data["text"] and "tracker.invalid" not in data["text"]
    assert data["attachments"][0]["name"] == "contract.pdf"
    assert (memory.data_dir / data["attachments"][0]["object"]).read_bytes() == b"example-document"


def test_uid_backfill_keeps_failed_messages_retryable():
    cursor = {"last_uid": 10, "backfill_before": 7, "retry_uids": [9]}
    selected = choose_uids(list(range(1, 13)), cursor, 5)
    assert 9 in selected and 11 in selected and 12 in selected
    assert len(selected) == len(set(selected)) == 5
    assert choose_uids([1, 2, 3], {}, 2) == [2, 3]
    assert (
        len(
            set(choose_uids(list(range(1, 13)), {"last_uid": 10, "backfill_before": 7, "retry_uids": [6]}, 5))
        )
        == 5
    )


def test_credential_references_cannot_escape_protected_storage(tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    with pytest.raises(ValueError):
        secret_file(tmp_path / "password.json")
    root = tmp_path / ".secrets"
    root.mkdir()
    outside = tmp_path / "outside.json"
    outside.write_text("{}")
    (root / "link.json").symlink_to(outside)
    with pytest.raises(ValueError):
        load_secret(root / "link.json")


def test_connection_api_never_echoes_password_and_protects_file(memory, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    memory.config_file = tmp_path / ".config/brain.json"
    memory.config_file.parent.mkdir(parents=True)
    memory.config_file.write_text("{}")
    service = Service(memory, Search(memory, CountingEmbedding()))
    monkeypatch.setattr(service, "submit", lambda *args, **kwargs: False)
    with TestClient(create_app(memory, service, scheduling=False)) as client:
        password = "fixture-password-only"
        r = client.put(
            "/api/connections/calendar",
            headers={"X-Second-Brain": "local"},
            json={"login": "user@example.test", "password": password},
        )
        assert r.status_code == 200 and password not in r.text
        saved = tmp_path / ".secrets/second-brain/connections/calendar.json"
        assert saved.stat().st_mode & 0o777 == 0o600
        assert password not in memory.config_file.read_text()
        r = client.get("/api/sources")
        assert password not in r.text
        assert any(s["source"] == "calendar" and s["configured"] for s in r.json()["sources"])
        invalid = client.put(
            "/api/connections/calendar",
            headers={"X-Second-Brain": "local"},
            json={"login": "user@example.test", "password": {"value": password}},
        )
        assert invalid.status_code == 422 and password not in invalid.text


def test_telegram_export_preserves_authors_rich_text_and_attachment_boundary(memory, tmp_path):
    from second_brain.telegram_source import parse_telegram

    directory = tmp_path / "export"
    directory.mkdir()
    (directory / "photo.jpg").write_bytes(b"photo-fixture")
    outside = tmp_path / "private.jpg"
    outside.write_bytes(b"DO_NOT_READ")
    data = {
        "personal_information": {"user_id": 1},
        "chats": {
            "list": [
                {
                    "id": 2,
                    "name": "Диалог",
                    "messages": [
                        {
                            "id": 3,
                            "type": "message",
                            "from": "Автор",
                            "from_id": "user2",
                            "date_unixtime": "1762180000",
                            "text": [
                                "Ссылка ",
                                {"type": "text_link", "text": "на проект", "href": "https://example.test"},
                            ],
                            "photo": "photo.jpg",
                        },
                        {
                            "id": 4,
                            "type": "message",
                            "from": "Автор",
                            "text": "Вложение",
                            "file": "../private.jpg",
                        },
                    ],
                }
            ]
        },
    }
    memory.check_storage()
    rows = parse_telegram(data, directory / "result.json", memory)
    assert rows[0]["source"] == "telegram" and rows[0]["external_id"] == "1:2"
    assert (
        "Автор" in rows[0]["messages"][0]["text"] and "https://example.test" in rows[0]["messages"][0]["text"]
    )
    assert rows[0]["deferred_attachments"] == 1
    assert not any(
        p.read_bytes() == b"DO_NOT_READ" for p in (memory.data_dir / "objects").rglob("*") if p.is_file()
    )


def test_claude_desktop_prefers_sdk_transcript_and_keeps_audit_fallback(memory, tmp_path):
    root = tmp_path / "desktop"
    local = root / "local-one"
    local.mkdir(parents=True)
    sdk = {
        "type": "user",
        "sessionId": "sdk-id",
        "uuid": "u",
        "message": {"role": "user", "content": "Original question"},
        "timestamp": "2026-11-03T00:00:00Z",
    }
    audit = {
        "type": "user",
        "session_id": "desktop-id",
        "uuid": "a",
        "message": {"role": "user", "content": "Original question"},
        "_audit_timestamp": "2026-11-03T00:00:00Z",
    }
    (local / "sdk-id.jsonl").write_text(json.dumps(sdk))
    (local / "audit.jsonl").write_text(json.dumps(audit))
    second = root / "local-two"
    second.mkdir()
    audit["session_id"] = "audit-only"
    (second / "audit.jsonl").write_text(json.dumps(audit))
    memory.roots = {"claude": [str(root)]}
    assert import_sources(memory, "claude")["imported"] == 2
    with connection(memory) as conn:
        ids = {r[0] for r in conn.execute("SELECT external_id FROM records")}
        assert ids == {"sdk-id", "audit-only"}


def test_seed_existing_vectors_does_not_recompute_model(memory):
    with connection(memory) as conn:
        save_record(memory, conn, example())
    embedder = CountingEmbedding()
    search = Search(memory, embedder)
    search.index_pending()
    with connection(memory) as conn:
        conn.execute("DELETE FROM embedding_cache")
    assert search.seed_existing_cache()["seeded"] == 1
    assert search.seed_existing_cache()["seeded"] == 0
    assert embedder.computed == 1


def test_update_waits_for_active_writer_before_stopping_service(tmp_path):
    import importlib.util

    from second_brain.exporter import job_lock

    script = Path(__file__).resolve().parents[2] / "scripts/update.py"
    spec = importlib.util.spec_from_file_location("release_update", script)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    settings = Settings(data_dir=tmp_path / "memory", volume=None, roots={})
    with job_lock(settings):
        with pytest.raises(RuntimeError, match="writer_busy"):
            with module.quiescent_writer(settings.data_dir / "operations/writer.lock", timeout=0):
                raise AssertionError("active backup writer was bypassed")
    with module.quiescent_writer(settings.data_dir / "operations/writer.lock", timeout=0):
        pass


def test_optional_git_metadata_timeout_does_not_drop_chat(tmp_path, monkeypatch):
    import subprocess

    from second_brain.importers import project_name

    project_name.cache_clear()
    monkeypatch.setattr(
        subprocess, "run", lambda *args, **kwargs: (_ for _ in ()).throw(subprocess.TimeoutExpired("git", 3))
    )
    assert project_name(str(tmp_path)) == tmp_path.name


def test_blocked_source_worker_is_bounded_and_preserves_catalog(memory, tmp_path):
    import os

    from second_brain.import_workers import isolated_import

    vault = tmp_path / "vault"
    vault.mkdir()
    os.mkfifo(vault / "blocked.md")
    memory.roots = {"obsidian": [str(vault)]}
    with connection(memory) as conn:
        save_record(memory, conn, example())
    result = isolated_import(memory, "obsidian", timeout=2)
    assert result["errors"] == 1
    with connection(memory) as conn:
        assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 1
        from second_brain.store import get_state

        assert get_state(conn, "source:obsidian")["error_code"] == "source_timeout"


def test_http_submission_rejects_external_writer_synchronously(memory):
    from second_brain.exporter import job_lock

    service = Service(memory, Search(memory, CountingEmbedding()))
    with job_lock(memory):
        assert service.submit("index") is False
    assert service.lock.acquire(blocking=False)
    service.lock.release()


def test_snapshot_uses_consistent_sqlite_and_preserves_source(memory):
    with connection(memory) as conn:
        save_record(memory, conn, example())
    stage, manifest = prepare_snapshot(memory)
    with sqlite3.connect(stage / "catalog/brain.db") as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == manifest["records"] == 1
    with connection(memory) as conn:
        save_record(memory, conn, example("new"))
    with sqlite3.connect(stage / "catalog/brain.db") as conn:
        assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 1


@pytest.mark.skipif(not shutil.which("restic"), reason="restic integration requires installed CLI")
def test_encrypted_backup_restore_does_not_claim_remote_upload(memory, tmp_path, monkeypatch):
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    from second_brain import backups

    monkeypatch.setattr(backups, "cloud_client_status", lambda *args: {"client_upload_confirmed": False})
    cloud = tmp_path / "cloud"
    cloud.mkdir()
    memory.backup_targets = {
        "icloud": {
            "sync_root": str(cloud),
            "directory": str(cloud / "archive"),
            "password_ref": str(tmp_path / ".secrets/backup.key"),
            "minimum_free_bytes": 0,
        }
    }
    with connection(memory) as conn:
        save_record(memory, conn, example(text="PRIVATE_ARCHIVE_CONTENT"))
    result = create_backups(memory)
    assert result["targets"][0]["status"] == "prepared"
    assert result["targets"][0]["verified_remote"] is False
    outcome = restore_probe(memory, "icloud")
    assert outcome["verified_catalog"] and outcome["records"] == 1
    assert not outcome["verified_restore"] and outcome["path"] is None
    assert not list((memory.data_dir / "snapshots").glob("restore-*"))
    assert outcome["verified_remote"] is False
    # The cloud folder contains only the encrypted restic repository, not plaintext source notes.
    for path in cloud.rglob("*"):
        if path.is_file():
            assert b"PRIVATE_ARCHIVE_CONTENT" not in path.read_bytes()
