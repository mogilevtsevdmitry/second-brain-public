"""Behavioral tests with fictional sources; no personal data or external providers."""

from datetime import date

import pytest
from fastapi.testclient import TestClient
from second_brain import workspace as ws
from second_brain.api import create_app
from second_brain.service import Service
from second_brain.settings import Settings
from second_brain.store import connection, digest, save_record


@pytest.fixture
def settings(tmp_path):
    return Settings(data_dir=tmp_path / "memory", volume=None, roots={})


def seed(
    settings,
    identity="one",
    text="Решили оставить базу локальной.",
    project="Atlas",
    source="codex",
    role="user",
):
    record = dict(
        source=source,
        external_id=identity,
        title="Обсуждение проекта",
        project=project,
        updated_at="2026-11-03T09:00:00Z",
        location="/fictional.json",
        messages=[dict(role=role, text=text, timestamp="2026-11-02T11:00:00Z")],
    )
    with connection(settings) as conn:
        save_record(settings, conn, record)
    return digest(source + ":" + identity)[:24]


def cards(settings, **kwargs):
    return ws.list_cards(settings, **kwargs)["cards"]


def confirm(settings, card, status="confirmed"):
    return ws.review(settings, card["id"], card["version"], status)


def test_extraction_preserves_source_and_every_line(settings):
    text = "Обычная вводная\n" * 200 + "Решили оставить базу локальной.\n" + "Конец\n" * 200
    seed(settings, text=text)
    assert ws.extract(settings)["processed"] == 1
    result = cards(settings)
    assert len(result) == 1
    assert result[0]["status"] == "candidate"
    assert result[0]["text"] == "Решили оставить базу локальной."
    assert result[0]["evidence"][0]["active"]
    with connection(settings) as conn:
        assert conn.execute("SELECT text FROM messages").fetchone()[0] == text
    assert ws.extract(settings)["processed"] == 0
    assert len(cards(settings)) == 1


def test_tasks_deduplicate_with_all_sources(settings):
    seed(settings, text="- [ ] Сделать проверку до 2026-11-05")
    seed(settings, identity="two", source="gmail", text="- [ ] Сделать проверку до 2026-11-05")
    ws.extract(settings)
    task = cards(settings)[0]
    assert len(task["evidence"]) == 2
    assert task["due_date"] == "2026-11-05"
    assert task["status"] == "candidate"
    confirm(settings, task, "open")
    week = ws.week(settings, start="2026-11-02")
    assert len(week["week"]) == 1
    assert week["candidates"] == []


def test_assistant_suggestions_never_become_obligations(settings):
    seed(settings, text="Нужно сделать резервную копию.", role="assistant")
    ws.extract(settings)
    task = cards(settings)[0]
    assert task["status"] == "candidate"
    assert task["evidence"][0]["role"] == "assistant"
    assert ws.week(settings, start="2026-11-02")["unscheduled"] == []
    assert ws.context(settings, "Atlas")["included_ids"] == []


@pytest.mark.parametrize(
    "text,expected",
    [
        ("TODO проверить отчёт от 2026-11-05", None),
        ("TODO проверить завтра", None),
        ("TODO проверить до 2026-02-31", None),
        ("TODO проверить до 2026-11-05", "2026-11-05"),
    ],
)
def test_only_explicit_valid_deadlines(text, expected):
    assert ws.due_date(text) == expected


def test_changed_revision_requires_review_even_if_quote_survives(settings):
    rid = seed(settings)
    ws.extract(settings)
    old = cards(settings)[0]
    confirm(settings, old)
    assert ws.context(settings, "Atlas")["included_ids"] == [old["id"]]
    seed(settings, text="Решили оставить базу локальной.\nДобавлено уточнение.")
    assert cards(settings) == []  # stale source cannot enter current context
    assert cards(settings, include_stale=True)[0]["stale"]
    with pytest.raises(ws.WorkspaceError):
        ws.review(settings, old["id"], old["version"], "confirmed")
    ws.extract(settings)
    new = cards(settings)[0]
    assert new["status"] == "candidate"
    assert len(new["evidence"]) == 2
    assert new["evidence"][1]["record_id"] == rid
    assert ws.context(settings, "Atlas")["included_ids"] == []


def test_new_supporting_evidence_invalidates_old_review(settings):
    seed(settings)
    ws.extract(settings)
    old = confirm(settings, cards(settings)[0])
    seed(settings, identity="two")
    ws.extract(settings)
    assert cards(settings)[0]["status"] == "candidate"
    with pytest.raises(ws.WorkspaceError):
        confirm(settings, old)


def test_explicit_replacement_and_cycle_guard(settings):
    seed(settings, text="Решили оставить базу локальной.\nРешили перенести базу на сервер.")
    ws.extract(settings)
    a, b = [confirm(settings, c) for c in cards(settings)]
    ws.relate(settings, a["id"], b["id"], "supersedes", a["version"], b["version"])
    assert ws.context(settings, "Atlas")["included_ids"] == [a["id"]]
    with pytest.raises(ws.WorkspaceError, match="цикл"):
        ws.relate(settings, b["id"], a["id"], "supersedes", b["version"], a["version"])
    confirm(settings, a, "rejected")
    assert ws.context(settings, "Atlas")["included_ids"] == [b["id"]]


def test_hypothesis_cannot_replace_decision(settings):
    seed(settings, text="Решили оставить базу локальной.\nВозможно стоит перенести базу.")
    ws.extract(settings)
    a, b = [confirm(settings, c) for c in cards(settings)]
    with pytest.raises(ws.WorkspaceError):
        ws.relate(settings, a["id"], b["id"], "supersedes", a["version"], b["version"])


def test_project_aliases_and_isolation(settings):
    seed(settings)
    ws.extract(settings)
    pid = cards(settings)[0]["project_id"]
    ws.add_alias(settings, pid, "Atlas checkout")
    seed(settings, identity="two", project="Atlas checkout", text="Предпочитаю русский язык.")
    seed(settings, identity="secret", project="Other", text="Решили отложить закрытый проект.")
    ws.extract(settings)
    assert len(cards(settings, project_filter="Atlas")) == 2
    assert len(cards(settings, project_filter="Atlas checkout")) == 2
    assert ws.context(settings, "Atlas", include_candidates=True)["candidate_count"] == 2
    assert "закрытый" not in ws.context(settings, "Atlas", include_candidates=True)["markdown"]
    other = cards(settings, project_filter="Other")[0]
    with pytest.raises(ws.WorkspaceError):
        ws.add_alias(settings, other["project_id"], "Atlas")


def test_context_budget_and_candidates_explicit(settings):
    seed(settings, text="Решили " + "длинное обоснование " * 90)
    ws.extract(settings)
    assert ws.context(settings, "Atlas")["included_ids"] == []
    result = ws.context(settings, "Atlas", 1000, True)
    assert len(result["markdown"]) <= 1000
    assert result["truncated"]
    assert result["included_ids"] == []
    with pytest.raises(ws.WorkspaceError):
        ws.context(settings, "")


def test_manual_card_rejects_invented_quote_and_revision(settings):
    rid = seed(settings, text="Явного решения пока нет.")
    with connection(settings) as conn:
        rev = conn.execute("SELECT revision FROM records").fetchone()[0]
    with pytest.raises(ws.WorkspaceError):
        ws.create_card(settings, rid, rev, 0, "Решили всё сделать", "decision")
    with pytest.raises(ws.WorkspaceError):
        ws.create_card(settings, rid, "0" * 64, 0, "Явного решения пока нет.", "note")
    assert ws.create_card(settings, rid, rev, 0, "Явного решения пока нет.", "note")["status"] == "candidate"


def test_search_operators_are_data_and_exact_terms_work(settings):
    seed(settings, text="Решили исправить ERS-12345 до релиза.")
    ws.extract(settings)
    assert len(cards(settings, q="ERS-12345")) == 1
    assert cards(settings, q='" OR *') == []


def test_week_end_exclusive_overdue_and_unscheduled(settings):
    for i, text in enumerate(
        [
            "- [ ] Проверить до 2026-11-01",
            "- [ ] Проверить до 2026-11-02",
            "- [ ] Проверить до 2026-11-09",
            "- [ ] Проверить в другой день",
        ]
    ):
        seed(settings, identity=str(i), text=text)
    ws.extract(settings)
    for card in cards(settings):
        confirm(settings, card, "open")
    data = ws.week(settings, start="2026-11-02")
    assert [len(data[k]) for k in ("week", "overdue", "unscheduled")] == [1, 1, 1]
    assert date.fromisoformat(data["end_exclusive"]) == date(2026, 11, 9)
    with pytest.raises(ws.WorkspaceError):
        ws.week(settings, start="tomorrow")


def test_review_conflict_and_audit(settings):
    seed(settings)
    ws.extract(settings)
    card = cards(settings)[0]
    confirm(settings, card)
    with pytest.raises(ws.WorkspaceError):
        confirm(settings, card, "rejected")
    with connection(settings) as conn:
        assert conn.execute("SELECT count(*) FROM memory_reviews").fetchone()[0] == 1


def test_api_csrf_busy_validation_and_historical_source(settings):
    rid = seed(settings)
    with connection(settings) as conn:
        rev = conn.execute("SELECT revision FROM records").fetchone()[0]
    seed(settings, text="Новое сообщение")
    service = Service(settings)
    client = TestClient(create_app(settings, service, scheduling=False))
    response = client.get(f"/api/records/{rid}?revision={rev}")
    assert response.status_code == 200
    assert response.json()["historical"]
    assert response.json()["messages"][0]["text"] == "Решили оставить базу локальной."
    assert client.get(f"/api/records/{rid}?revision=../../file").status_code == 422
    assert client.post("/api/workspace/cards", json={}).status_code == 403
    headers = {"X-Second-Brain": "local"}
    assert client.post("/api/workspace/cards", json={}, headers=headers).status_code == 422
    body = dict(
        record_id=rid, revision=rev, position=0, quote="Решили оставить базу локальной.", kind="decision"
    )
    assert client.post("/api/workspace/cards", json=body, headers=headers).status_code == 409
    with service.writing():
        assert (
            client.post(
                "/api/workspace/projects/aliases",
                json={"project_id": "a" * 24, "alias": "test"},
                headers=headers,
            ).status_code
            == 409
        )
    assert client.get("/api/workspace/context?project=Atlas&max_chars=10").status_code == 422
    assert client.get("/api/workspace/context?project=Atlas").status_code == 200


def test_graph_links_always_have_endpoints(settings):
    rid = seed(settings)
    ws.extract(settings)
    client = TestClient(create_app(settings, scheduling=False))
    graph = client.get("/api/graph").json()
    ids = {n["id"] for n in graph["nodes"]}
    assert any(n["kind"] == "card" for n in graph["nodes"])
    assert all(e["source"] in ids and e["target"] in ids for e in graph["links"])
    assert ws.graph_data(settings, {rid + "not-present"}) == ([], [])


def test_mcp_scope_and_lossless_long_message(settings, monkeypatch):
    monkeypatch.setattr("second_brain.agent_safety.secret_lines", lambda lines: set())
    import asyncio

    from mcp.server.mcpserver.exceptions import ToolError
    from second_brain import workspace_mcp

    rid = seed(settings, text="Решили " + "очень длинная история " * 2000)
    other = seed(settings, identity="other", project="Private", text="Закрытый текст")
    client = TestClient(create_app(settings, scheduling=False))

    class LocalClient:
        def __init__(self, **kwargs):
            assert kwargs["trust_env"] is False
            assert kwargs["follow_redirects"] is False

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def get(self, url, params):
            assert url.startswith(workspace_mcp.BASE + "/")
            return client.get("/api" + url.removeprefix(workspace_mcp.BASE), params=params)

    monkeypatch.setattr(workspace_mcp.httpx, "Client", LocalClient)
    server = workspace_mcp.build_server("Atlas")

    async def scenario():
        tools = await server.list_tools()
        assert {t.name for t in tools} == {
            "search_memory",
            "read_memory",
            "list_knowledge",
            "get_project_context",
            "get_weekly_tasks",
        }
        assert all(t.annotations.read_only_hint for t in tools)
        with pytest.raises(ToolError, match="вне разрешённого"):
            await server.call_tool("read_memory", dict(record_id=other))
        with pytest.raises(ToolError, match="Неверный идентификатор"):
            await server.call_tool("read_memory", dict(record_id="../status"))
        parts, cursor, revision = [], dict(position=0, char_offset=0), ""
        while cursor is not None:
            response = await server.call_tool(
                "read_memory", dict(record_id=rid, revision=revision, max_chars=1200, **cursor)
            )
            assert not response.is_error
            import json

            item = response.structured_content or json.loads(response.content[0].text)
            parts.append(item["text"])
            cursor, revision = item["next"], item["revision"]
        assert "".join(parts) == "Решили " + "очень длинная история " * 2000
        with pytest.raises(ToolError, match="max_chars"):
            await server.call_tool("get_project_context", dict(max_chars=100))

    asyncio.run(scenario())


def test_text_export_contains_knowledge_and_review_history(settings):
    from second_brain.exporter import export_texts

    seed(settings)
    ws.extract(settings)
    confirm(settings, cards(settings)[0])
    exported = export_texts(settings)
    snapshots = list((settings.data_dir / "exports/github/conversations/workspace").glob("*.md"))
    assert snapshots
    snapshot = snapshots[0].read_text()
    assert "memory_reviews" in snapshot and "confirmed" in snapshot
    assert export_texts(settings)["commit"] == exported["commit"]


def test_checked_task_proposes_completion_without_auto_acceptance(settings):
    seed(settings, text="- [ ] Проверить резервную копию")
    ws.extract(settings)
    old = confirm(settings, cards(settings)[0], "open")
    seed(settings, text="- [x] Проверить резервную копию")
    ws.extract(settings)
    task = cards(settings)[0]
    assert task["id"] == old["id"]
    assert task["status"] == "candidate"
    assert task["suggested_status"] == "done"
    assert confirm(settings, task, "done")["status"] == "done"


def test_encrypted_restore_preserves_knowledge_reviews_and_aliases(settings, tmp_path, monkeypatch):
    import shutil
    import sqlite3
    from pathlib import Path

    from second_brain import backups

    if not shutil.which("restic"):
        pytest.skip("restic CLI unavailable")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    monkeypatch.setattr(backups, "cloud_client_status", lambda *args: {"client_upload_confirmed": False})
    cloud = tmp_path / "cloud"
    cloud.mkdir()
    settings.backup_targets = {
        "icloud": {
            "sync_root": str(cloud),
            "directory": str(cloud / "encrypted"),
            "password_ref": str(tmp_path / ".secrets/backup.key"),
            "minimum_free_bytes": 0,
        }
    }
    seed(settings)
    ws.extract(settings)
    card = confirm(settings, cards(settings)[0])
    ws.add_alias(settings, card["project_id"], "Alternate Atlas")
    backups.create_backups(settings)
    restored = backups.restore_probe(settings, "icloud", keep=True)
    assert restored["verified_catalog"] and not restored["verified_remote"]
    db = next(Path(restored["path"]).rglob("brain.db"))
    with sqlite3.connect(db) as conn:
        assert conn.execute("SELECT status FROM memory_cards").fetchone()[0] == "confirmed"
        assert conn.execute("SELECT count(*) FROM memory_reviews").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM memory_evidence").fetchone()[0] == 1
        assert conn.execute("SELECT count(*) FROM memory_aliases").fetchone()[0] == 2


@pytest.mark.parametrize(
    "text",
    [
        "Проверено:",
        "### Сделано и проверено",
        "- **Результат:** 107 passed, 0 failed (2 skip — existing TODO).",
        "MEMORY.md:100-102|note=[verified against current main]",
        "Classify the previous goal turn as progress, a verified wait, or no progress.",
        "| Контекст | Собирать справку: что решили и что осталось. |",
        "```python\n# TODO удалить после релиза\n```",
        "Подробности: /tmp/native-verified.log и /tmp/core-verified.log.",
        "Все остальное согласовано, сделай реализацию.",
    ],
)
def test_extraction_ignores_structural_noise(text):
    assert list(ws.candidate_lines(text)) == []


def test_wrapped_sentence_is_an_exact_quote(settings):
    text = "`migrate` применил две миграции (проверено: колонок раньше не\r\nбыло в тестовой базе)."
    seed(settings, text=text)
    ws.extract(settings)
    card = cards(settings)[0]
    assert card["text"] == text
    assert card["evidence"][0]["quote"] in text


def test_alias_merge_preserves_sources_reviews_and_deduplicates(settings):
    first = seed(settings, project="Atlas", text="Решили хранить базу локально.")
    seed(settings, identity="other", project="org/atlas", text="Решили хранить базу локально.")
    ws.extract(settings)
    a = cards(settings, project_filter="Atlas")[0]
    old = cards(settings, project_filter="org/atlas")[0]
    confirm(settings, a)
    result = ws.add_alias(settings, a["project_id"], "org/atlas", merge_existing=True)
    assert result["combined"] == 1
    merged = cards(settings, project_filter="Atlas")
    assert len(merged) == 1 and len(merged[0]["evidence"]) == 2
    assert merged[0]["status"] == "candidate"
    assert cards(settings, project_filter="org/atlas")[0]["id"] == a["id"]
    assert ws.get_card(settings, old["id"])["merged_into"] == a["id"]
    with connection(settings) as conn:
        assert conn.execute("SELECT count(*) FROM memory_reviews").fetchone()[0] == 1
        assert conn.execute("SELECT project FROM records WHERE id=?", (first,)).fetchone()[0] == "Atlas"
    seed(settings, identity="third", project="org/atlas", text="Решили хранить базу локально.")
    ws.extract(settings)
    assert len(cards(settings, project_filter="Atlas")) == 1
    assert len(cards(settings, project_filter="Atlas")[0]["evidence"]) == 3


def test_upgrade_retires_only_unreviewed_automatic_noise(settings):
    rid = seed(settings, text="Проверено:\n\nРешили сохранить архив локально.")
    with connection(settings) as conn:
        row = conn.execute("SELECT * FROM records WHERE id=?", (rid,)).fetchone()
        auto_id = ws._add(conn, row, 0, "Проверено:", "status")
        conn.execute(
            "INSERT INTO memory_extracted VALUES(?,?,?)", (rid, row["revision"], "explicit-quotes-v1")
        )
    manual = ws.create_card(settings, rid, row["revision"], 0, "Проверено:", "note")
    ws.extract(settings)
    assert auto_id not in [c["id"] for c in cards(settings)]
    assert ws.get_card(settings, auto_id)["stale_reason"] == "extractor_changed"
    assert manual["id"] in [c["id"] for c in cards(settings)]
    assert ws.extract(settings)["processed"] == 0


def test_code_bearing_verification_is_not_dropped():
    text = "В тесте это проверено: `object.name = 'Модель'`."
    assert list(ws.candidate_lines(text)) == [(text, "status")]


@pytest.mark.parametrize(
    "text",
    ["корректный 400). Гипотеза о маршруте опровергнута.", "две причины**, обе исправлены, проверено."],
)
def test_wrapped_sentence_tail_is_not_standalone_knowledge(text):
    assert list(ws.candidate_lines(text)) == []


def test_progress_checks_extractor_and_revision(settings):
    seed(settings)
    assert ws.progress(settings)["pending_records"] == 1
    ws.extract(settings)
    assert ws.progress(settings)["all_current"]
    seed(settings, text="Новое уточнение к источнику.")
    assert not ws.progress(settings)["all_current"]


def test_curated_project_summary_retains_business_facts_without_trigger_words(settings):
    text = "# Проект\n\n## Суть\n\nСтатус документа берём из sign, связанная лицензия хранится отдельно.\n\n## Детали\n\nДругие сведения."
    seed(settings, text=text, source="obsidian")
    ws.extract(settings)
    card = cards(settings)[0]
    assert card["kind"] == "note" and card["status"] == "candidate"
    assert card["text"] in text
    assert "из sign" in card["text"]


def test_alias_merge_can_reverse_without_redirect_cycles(settings):
    seed(settings, project="Atlas")
    seed(settings, identity="other", project="org/atlas")
    ws.extract(settings)
    a, b = cards(settings, project_filter="Atlas")[0], cards(settings, project_filter="org/atlas")[0]
    ws.add_alias(settings, a["project_id"], "org/atlas", True)
    ws.add_alias(settings, b["project_id"], "Atlas", True)
    ws.add_alias(settings, a["project_id"], "org/atlas", True)
    assert len(cards(settings)) == 1
    with connection(settings) as conn:
        redirects = dict(conn.execute("SELECT from_id,to_id FROM memory_card_redirects"))
    for identity in redirects:
        visited = set()
        while identity in redirects:
            assert identity not in visited
            visited.add(identity)
            identity = redirects[identity]


def test_large_index_batch_and_retry_reuse_cache_without_duplicate_vectors(settings):
    import numpy as np
    from second_brain.retrieval import Search

    class Embeddings:
        key = "fictional-batch-model"
        ready = True
        computed = 0

        def documents(self, texts):
            self.computed += len(texts)
            return [np.array([1.0, 0.0], dtype=np.float32) for _ in texts]

    for i in range(130):
        seed(settings, identity=str(i), text=f"Архив проекта: уникальная запись {i}")
    embedder = Embeddings()
    search = Search(settings, embedder)
    assert search.index_pending(limit=96)["indexed"] == 96
    assert search.index_pending(limit=130)["indexed"] == 34
    table = search.vectors().open_table(search.table_name)
    assert table.count_rows() == 130 and embedder.computed == 130
    # Replay the state after vector commit but before SQLite acknowledged it.
    with connection(settings) as conn:
        conn.execute("UPDATE chunks SET embedding_key=NULL WHERE id=(SELECT id FROM chunks LIMIT 1)")
    assert search.index_pending(limit=1)["indexed"] == 1
    table = search.vectors().open_table(search.table_name)
    assert table.count_rows() == 130 and embedder.computed == 130
    assert search.index_pending()["indexed"] == 0
