import asyncio
import json
import subprocess
import threading
import zipfile

import httpx
import numpy as np
import pytest
from fastapi.testclient import TestClient
from second_brain.api import create_app
from second_brain.exporter import export_texts, job_lock, redact
from second_brain.importers import import_sources, parse_codex, parse_export, parse_inbox
from second_brain.retrieval import Search, token_windows
from second_brain.service import Service
from second_brain.settings import Settings
from second_brain.store import connection, save_record


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "memory", volume=None, roots={})


def record(
    identity="one",
    text="Решили отложить миграцию до проверки восстановления резервной копии.",
    source="codex",
    project="SimpleClaw",
):
    return {
        "source": source,
        "external_id": identity,
        "title": "План миграции",
        "project": project,
        "location": "/source.json",
        "updated_at": "2026-11-02T10:00:00Z",
        "messages": [{"role": "user", "text": text, "timestamp": "2026-11-02T10:00:00Z"}],
    }


class DeterministicEmbeddings:
    key = "test-fixture-model-v1"
    ready = True

    def vector(self, text):
        # Controlled vectors test retrieval/fusion; real model quality is measured separately.
        if any(x in text.lower() for x in ("миграц", "переезд", "сервер")):
            return np.array([1.0, 0.0, 0.0], dtype=np.float32)
        return np.array([0.0, 1.0, 0.0], dtype=np.float32)

    def documents(self, texts):
        return [self.vector(t) for t in texts]

    def query(self, text):
        return self.vector(text)


def seed(settings, *records):
    with connection(settings) as conn:
        for r in records:
            save_record(settings, conn, r)


def test_versioned_idempotent_import_and_full_source(settings):
    long = "История решения\n" * 4000
    item = record(text=long)
    seed(settings, item, item)
    with connection(settings) as conn:
        assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 1
        assert conn.execute("SELECT text FROM messages").fetchone()[0] == long
        assert "".join(r[0] for r in conn.execute("SELECT text FROM chunks ORDER BY position,rowid")) == long
    item["messages"][0]["text"] = "Новое подтверждённое решение"
    seed(settings, item)
    assert len(list(settings.data_dir.glob("archive/codex/*/*.json"))) == 2
    assert Search(settings).search("История", mode="lexical")["results"] == []


def test_embedding_windows_cover_the_complete_source_without_truncation():
    class FakeTokenizer:
        def encode(self, text, **kwargs):
            class Encoding:
                offsets = [(i, i + 1) for i in range(len(text))]

            return Encoding()

    text = "Длинный разговор с кодом и уточнениями. " * 100
    windows = token_windows(FakeTokenizer(), text)
    assert len(windows) > 1
    assert "".join(windows) == text


def test_chatgpt_selected_branch_not_abandoned_branch():
    def node(text, role="user", parent=None):
        return {
            "parent": parent,
            "message": {"author": {"role": role}, "content": {"parts": [text]}, "create_time": 1},
        }

    data = {
        "id": "chat",
        "current_node": "good",
        "mapping": {
            "start": node("Начало"),
            "bad": node("Брошенная идея", "assistant", "start"),
            "good": node("Принятое решение", "assistant", "start"),
        },
    }
    imported = parse_export(data, "/export.json")[0]
    assert [m["text"] for m in imported["messages"]] == ["Начало", "Принятое решение"]


def test_codex_branch_reconstructs_parent_and_excludes_agents(tmp_path):
    parent = tmp_path / "parent.jsonl"
    child = tmp_path / "child.jsonl"

    def message(text, ordinal):
        return {
            "ordinal": ordinal,
            "type": "response_item",
            "timestamp": "2026-01-01",
            "payload": {"type": "message", "role": "user", "content": [{"type": "input_text", "text": text}]},
        }

    parent.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {"type": "session_meta", "payload": {"id": "thread", "thread_source": "user"}},
                message("Оригинал", 1),
                message("Брошенная ветка", 2),
            ]
        )
    )
    child.write_text(
        "\n".join(
            json.dumps(x)
            for x in [
                {
                    "type": "session_meta",
                    "payload": {"history_base": {"thread_id": "thread", "end_ordinal_exclusive": 2}},
                },
                message("После правки", 3),
            ]
        )
    )
    parsed = parse_codex(child, {"thread": parent})[0]
    assert [m["text"] for m in parsed["messages"]] == ["Оригинал", "После правки"]
    parent.write_text(json.dumps({"type": "session_meta", "payload": {"thread_source": "guardian"}}))
    assert parse_codex(parent, {}) == []


def test_inbox_reimport_does_not_duplicate_and_detects_updates(settings):
    inbox = settings.data_dir / "inbox"
    inbox.mkdir(parents=True)
    path = inbox / "chat.json"
    path.write_text(json.dumps(record()))
    assert import_sources(settings, "inbox")["imported"] == 1
    assert import_sources(settings, "inbox")["unchanged"] == 1
    updated = record(text="Изменённое решение")
    path.write_text(json.dumps(updated))
    assert import_sources(settings, "inbox")["imported"] == 1
    with connection(settings) as conn:
        assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 1


def test_zip_reader_does_not_extract_paths(tmp_path):
    archive = tmp_path / "chat.zip"
    with zipfile.ZipFile(archive, "w") as z:
        z.writestr("../escape.txt", "malicious")
        z.writestr("conversations.json", json.dumps([record()]))
    assert len(parse_inbox(archive)) == 1
    assert not (tmp_path.parent / "escape.txt").exists()


def test_hybrid_finds_paraphrase_and_filters_before_ranking(settings):
    seed(settings, record(), record("two", "Обсудили тренировку и питание.", project="Fitness"))
    search = Search(settings, DeterministicEmbeddings())
    assert search.index_pending()["indexed"] == 2
    assert search.search("переезд сервера", mode="lexical")["results"] == []
    result = search.search("переезд сервера")
    assert len(result["results"]) == 1
    assert result["results"][0]["via"] == ["semantic"]
    assert search.search("переезд сервера", project="Fitness")["results"] == []
    assert search.search("переезд сервера", source="claude")["results"] == []


def test_old_vectors_never_return_after_revision_change(settings):
    seed(settings, record())
    search = Search(settings, DeterministicEmbeddings())
    search.index_pending()
    seed(settings, record(text="Новый разговор про питание"))
    assert search.search("переезд сервера")["results"] == []
    search.index_pending()
    assert search.search("переезд сервера")["results"] == []


def test_fts_queries_cannot_inject_sql_or_fts_operators(settings):
    seed(settings, record(text="Ошибка ERS-92199. Исправление подтверждено."))
    search = Search(settings)
    assert search.search("ERS-92199", mode="lexical")["results"]
    assert isinstance(search.search('" OR *; DROP TABLE records --', mode="lexical")["results"], list)
    with connection(settings) as conn:
        assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 1


def test_export_redacts_secrets_and_preserves_original(settings):
    secret = "glpat-" + "A" * 24
    seed(settings, record(text=f"Использовали {secret} и password=example-secret-123"))
    exported = export_texts(settings)
    assert exported["files"] == 1
    root = settings.data_dir / "exports/github"
    content = next(root.glob("conversations/**/*.md")).read_text()
    assert secret not in content
    assert "example-secret-123" not in content
    with connection(settings) as conn:
        assert secret in conn.execute("SELECT text FROM messages").fetchone()[0]
    tracked = subprocess.check_output(["git", "-C", str(root), "ls-files"], text=True).splitlines()
    assert all(p.endswith((".md", ".json")) for p in tracked)
    assert export_texts(settings)["commit"] == exported["commit"]


@pytest.mark.parametrize(
    "secret",
    [
        "sk-" + "Z" * 32,
        "ghp_" + "a" * 36,
        "https://host/path?access_token=hidden-value-123",
        "Bearer secret-token-1234567",
        "-----BEGIN PRIVATE KEY-----\nABC123\n-----END PRIVATE KEY-----",
    ],
)
def test_secret_patterns(secret):
    assert redact(secret) != secret


def test_export_rejects_public_repo_and_retries_pending_commit(settings, monkeypatch, tmp_path):
    import sys

    from second_brain import exporter

    # This test replaces the scanner; model its executable dependency on every CI platform too.
    real_which = exporter.shutil.which
    monkeypatch.setattr(
        exporter.shutil, "which", lambda name: sys.executable if name == "gitleaks" else real_which(name)
    )
    monkeypatch.setattr(exporter, "scan_and_redact", lambda *args, **kwargs: 0)
    seed(settings, record())
    settings.github_repo = "owner/private-memory"
    real_run = subprocess.run
    visibility = [False]

    def run(args, **kwargs):
        if args[0] == "gh":
            return subprocess.CompletedProcess(args, 0, "true\n" if visibility[0] else "false\n", "")
        return real_run(args, **kwargs)

    monkeypatch.setattr(exporter.subprocess, "run", run)
    with pytest.raises(RuntimeError, match="private"):
        export_texts(settings, push=True)
    # The failed push left a valid local commit; a retry must push with no new changes.
    root = settings.data_dir / "exports/github"
    bare = tmp_path / "remote.git"
    real_run(["git", "init", "--bare", str(bare)], check=True, capture_output=True)
    remote = f"https://github.com/{settings.github_repo}.git"
    real_run(["git", "-C", str(root), "config", f"url.{bare}.insteadOf", remote], check=True)
    visibility[0] = True
    outcome = export_texts(settings, push=True)
    assert outcome["verified"]
    assert (
        subprocess.check_output(["git", "--git-dir", str(bare), "rev-parse", "main"], text=True).strip()
        == outcome["commit"]
    )


def test_writer_lock_and_disconnected_storage(settings, tmp_path):
    with job_lock(settings):
        with pytest.raises(RuntimeError, match="Другой процесс"):
            with job_lock(settings):
                pass
    disconnected = Settings(data_dir=tmp_path / "absent/memory", volume=tmp_path / "absent")
    with pytest.raises(RuntimeError, match="не подключено"):
        with connection(disconnected):
            pass
    assert not disconnected.data_dir.exists()


def test_storage_responds_while_overlapping_status_requests_share_one_read(settings, monkeypatch, tmp_path):
    seed(settings, record())
    service = Service(settings, Search(settings, DeterministicEmbeddings()))
    original_status = service.status
    started = threading.Event()
    finish = threading.Event()
    calls = []

    def slow_status():
        calls.append(True)
        started.set()
        assert finish.wait(5)
        return original_status()

    monkeypatch.setattr(service, "status", slow_status)
    app = create_app(settings, service, scheduling=False)

    async def verify():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
            reads = [asyncio.create_task(client.get("/api/status")) for _ in range(2)]
            try:
                assert await asyncio.to_thread(started.wait, 2)
                response = await asyncio.wait_for(client.get("/api/storage"), timeout=2)
                assert response.json() == {
                    "connected": True,
                    "path": str(settings.data_dir),
                    "managed_volume": False,
                }
                assert all(not read.done() for read in reads)
            finally:
                finish.set()
            results = await asyncio.gather(*reads)
            assert [r.json()["records"] for r in results] == [1, 1]
            assert len(calls) == 1
            settings.volume = tmp_path / "disconnected"
            assert (await client.get("/api/storage")).status_code == 503

    asyncio.run(verify())


def test_api_contract_csrf_pagination_and_local_only(settings):
    item = record()
    item["messages"] = [{"role": "user", "text": f"Сообщение {i}"} for i in range(210)]
    seed(settings, item)
    service = Service(settings, Search(settings, DeterministicEmbeddings()))
    with TestClient(create_app(settings, service, scheduling=False)) as client:
        assert client.get("/api/status").json()["records"] == 1
        graph = client.get("/api/graph").json()
        assert graph["edge_type"] == "project_membership"
        assert graph["projects"][0]["project"] == "SimpleClaw"
        node_ids = {node["id"] for node in graph["nodes"]}
        assert all(link["source"] in node_ids and link["target"] in node_ids for link in graph["links"])
        assert graph["shown_records"] == graph["total_records"] == 1
        assert any(node["kind"] == "record" for node in graph["nodes"])
        rid = client.get("/api/records").json()["records"][0]["id"]
        r = client.get(f"/api/records/{rid}?offset=100&limit=100").json()
        assert r["messages"][0]["position"] == 100 and r["next_offset"] == 200
        assert client.get("/api/records/missing").status_code == 404
        assert client.get("/api/search?q=Сообщение&mode=lexical").status_code == 200
        assert client.get("/api/status", headers={"host": "evil.example"}).status_code == 400
        assert client.post("/api/index").status_code == 403
        headers = {"X-Second-Brain": "local", "Origin": "https://evil.example"}
        assert client.post("/api/index", headers=headers).status_code == 403
        assert (
            client.post(
                "/api/uploads", files={"file": ("bad.html", "<script/>")}, headers={"X-Second-Brain": "local"}
            ).status_code
            == 415
        )
        service.lock.acquire()
        try:
            assert client.post("/api/index", headers={"X-Second-Brain": "local"}).status_code == 409
        finally:
            service.lock.release()
