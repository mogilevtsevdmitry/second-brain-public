import asyncio
import json
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest
from fastapi.testclient import TestClient
from second_brain import backups, workspace, workspace_mcp
from second_brain.api import create_app
from second_brain.health import findings
from second_brain.metrics import append_event, measured_timeout
from second_brain.retrieval import Embeddings, Search
from second_brain.settings import Settings
from second_brain.store import SCHEMA_VERSION, connection, save_record


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "memory", volume=None, roots={})


def seed(settings, key, text, project="Atlas"):
    with connection(settings) as conn:
        save_record(
            settings,
            conn,
            {
                "source": "codex",
                "external_id": key,
                "title": key,
                "location": "/fictional",
                "project": project,
                "updated_at": "2026-01-01T10:00:00Z",
                "messages": [{"role": "user", "text": text, "timestamp": "2026-01-01T10:00:00Z"}],
            },
        )
        return conn.execute("SELECT id FROM records WHERE external_id=?", (key,)).fetchone()[0]


def test_stage_removes_deleted_and_filtered_files(settings):
    inbox = settings.data_dir / "inbox"
    inbox.mkdir(parents=True)
    (inbox / "deleted.txt").write_text("fictional")
    stage, _ = backups.prepare_snapshot(settings)
    assert (stage / "inbox/deleted.txt").is_file()
    (inbox / "deleted.txt").unlink()
    (inbox / "partial.tmp").write_text("unfinished")
    (stage / "inbox/partial.tmp").write_text("old")
    backups.prepare_snapshot(settings)
    assert not list((stage / "inbox").iterdir())


def test_completion_across_midnight_closes_due_window(settings, tmp_path, monkeypatch):
    folder = tmp_path / "sync"
    folder.mkdir()
    settings.backup_targets = {
        "demo": {
            "sync_root": str(folder),
            "directory": str(folder / "repo"),
            "password_ref": str(tmp_path / "fictional"),
            "minimum_free_bytes": 0,
        }
    }
    clock = {"value": "2026-12-11T18:59:59+00:00"}

    def restic(*args, **kwargs):
        if "backup" in args:
            clock["value"] = "2026-12-11T19:00:10+00:00"
            return json.dumps({"message_type": "summary", "snapshot_id": "fictional-snapshot"})
        return ""

    monkeypatch.setattr(backups, "restic", restic)
    monkeypatch.setattr(backups, "now", lambda: clock["value"])
    monkeypatch.setattr(backups, "password_file", lambda value: Path(value))
    receipt = backups.create_backups(settings)["targets"][0]
    assert receipt["completed_at"] == clock["value"] != receipt["started_at"]
    assert backups.backup_due_targets(settings, datetime.fromisoformat(clock["value"])) == []


def test_restore_accepts_consistent_partial_index_and_rejects_missing_vectors(settings, monkeypatch):
    seed(settings, "first", "Решили использовать одну модель.")
    seed(settings, "second", "Решили дописать другой сценарий.")
    search = Search(settings)
    with connection(settings) as conn:
        chunk = conn.execute("""SELECT c.id,c.record_id,c.revision,r.project,r.source FROM chunks c
                             JOIN records r ON r.id=c.record_id LIMIT 1""").fetchone()
        conn.execute("UPDATE chunks SET embedding_key=? WHERE id=?", (search.embedder.key, chunk["id"]))
    _, manifest = backups.prepare_snapshot(settings)
    assert (
        manifest["schema_version"] == SCHEMA_VERSION and manifest["indexed"] == 1 and manifest["chunks"] == 2
    )
    with pytest.raises(RuntimeError, match="restore_vector_index_missing"):
        backups.verify_restored_snapshot(settings.data_dir, manifest, settings)
    search.vectors().create_table(search.table_name, [{**dict(chunk), "vector": [1.0, 0.0]}])
    monkeypatch.setattr(Embeddings, "query", lambda self, text: np.array([1.0, 0.0], dtype=np.float32))
    result = backups.verify_restored_snapshot(settings.data_dir, manifest, settings)
    assert result["verified_restore"] and result["search_check"] == "passed" and result["indexed"] == 1


def test_schema_gate_preserves_unknown_version(settings):
    with connection(settings) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
        conn.execute("PRAGMA user_version=999")
    with pytest.raises(RuntimeError, match="unsupported_schema_version"):
        with connection(settings):
            pytest.fail("A newer schema was accepted")


def test_memory_search_status_exclusions_age_and_one_projection(settings, monkeypatch):
    secret = seed(settings, "secret", "Решили выбрать старый вариант локального каталога.", "Other")
    older = seed(settings, "old", "Решили выбрать старый вариант локального каталога.")
    newer = seed(settings, "new", "Решили выбрать новый вариант локального каталога.")
    workspace.extract(settings)
    cards = workspace.list_cards(settings, "Atlas")["cards"]
    indexed = {
        card["evidence"][0]["record_id"]: workspace.review(settings, card["id"], card["version"], "confirmed")
        for card in cards
    }
    old, new = indexed[older], indexed[newer]
    workspace.relate(settings, new["id"], old["id"], "supersedes", new["version"], old["version"])
    with connection(settings) as conn:
        conn.execute("UPDATE memory_reviews SET at='2020-01-01T10:00:00Z'")
    assert {c["id"] for c in workspace.list_cards(settings, "Atlas", status="review_due")["cards"]} == {
        old["id"],
        new["id"],
    }
    client = TestClient(create_app(settings, scheduling=False))
    payload = {"project": "Atlas", "question": "вариант локального каталога", "mode": "lexical"}
    result = client.post(
        "/api/workspace/search-memory", headers={"X-Second-Brain": "local"}, json=payload
    ).json()
    matches = {row["record_id"]: row for row in result["results"]}
    assert secret not in matches and matches[older]["cards"][0]["superseded_by"] == [new["id"]]
    result = client.post(
        "/api/workspace/search-memory",
        headers={"X-Second-Brain": "local"},
        json={**payload, "exclude_ids": [older]},
    ).json()
    assert [row["record_id"] for row in result["results"]] == [newer]
    assert client.post("/api/workspace/search-memory", json=payload).status_code == 403

    class LocalClient:
        def __init__(self, **kwargs):
            pass

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def post(self, url, json, headers):
            return client.post("/api" + url.removeprefix(workspace_mcp.BASE), json=json, headers=headers)

    monkeypatch.setattr(workspace_mcp.httpx, "Client", LocalClient)
    calls = []

    def projection(value):
        calls.append(value)
        return {**value, "privacy": {"redacted": False}}

    with (
        patch.object(Settings, "load", return_value=settings),
        patch.object(workspace_mcp, "protect_payload", side_effect=projection),
    ):
        result = asyncio.run(
            workspace_mcp.build_server("Atlas").call_tool(
                "search_memory", {"query": payload["question"], "mode": "lexical"}
            )
        )
    assert not result.is_error and len(calls) == 1
    assert all("original_text" not in row for row in result.structured_content["results"])


def test_health_alerts_stalled_queues_and_derives_timeout_without_raw_queries(settings):
    current = datetime.fromisoformat("2026-12-12T12:00:00+00:00")
    stale = "2026-12-11T10:00:00+00:00"
    issues, progress = findings(
        {"chunks": 12, "indexed": 10},
        [{"configured": True, "source": "obsidian", "details": {"backfill_remaining": 3}}],
        [{"target": "demo", "at": "2026-12-01T10:00:00+00:00"}],
        {"index": {"since": stale, "pending": 2}, "source:obsidian": {"since": stale, "pending": 3}},
        current,
    )
    assert set(issues) == {
        "stalled:index",
        "stalled:source:obsidian",
        "backup_stale:demo",
        "restore_stale:demo",
    }
    assert progress["index"]["pending"] == 2
    path = settings.data_dir / "operations/search-metrics.jsonl"
    event = {"channel": "api-memory", "mode": "hybrid", "success": True, "ms": 20000}
    for _ in range(20):
        append_event(path, event)
    assert measured_timeout(settings, "hybrid") == 40
    assert path.stat().st_mode & 0o777 == 0o600 and "query" not in json.loads(
        path.read_text().splitlines()[0]
    )


def test_retention_plans_first_and_blocks_removal_without_current_local_restore(
    settings, tmp_path, monkeypatch
):
    root = tmp_path / "sync"
    repo = root / "backup"
    repo.mkdir(parents=True)
    (repo / "config").touch()
    settings.backup_targets = {
        "demo": {
            "sync_root": str(root),
            "directory": str(repo),
            "password_ref": str(tmp_path / "fictional-key"),
        }
    }
    calls = []

    def restic(*arguments, **kwargs):
        calls.append(arguments)
        return json.dumps([{"keep": [], "remove": []}])

    monkeypatch.setattr(backups, "restic", restic)
    monkeypatch.setattr(backups, "secret_file", Path)
    assert backups.retention(settings, "demo")["applied"] is False
    assert "--dry-run" in calls[-1] and "--prune" not in calls[-1]
    with pytest.raises(RuntimeError, match="retention_requires_verified_latest_snapshot"):
        backups.retention(settings, "demo", apply=True)
    assert len(calls) == 2 and all("--dry-run" in call for call in calls)
