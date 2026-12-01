import copy
from contextlib import contextmanager

import numpy as np
import pytest
from fastapi.testclient import TestClient
from second_brain.api import create_app
from second_brain.retrieval import Search
from second_brain.service import Service
from second_brain.settings import Settings
from second_brain.store import connection, digest, save_record


class Encoder:
    key = "stable-fixture-v1"
    ready = True

    def __init__(self):
        self.encoded = []

    def documents(self, texts):
        self.encoded.extend(texts)
        return [np.array([1.0, 0.0], dtype=np.float32) for _ in texts]

    def query(self, text):
        return np.array([1.0, 0.0], dtype=np.float32)


@pytest.fixture
def setup(tmp_path):
    settings = Settings(data_dir=tmp_path / "data", volume=None, roots={})
    encoder = Encoder()
    search = Search(settings, encoder)
    return settings, encoder, search, Service(settings, search)


def item(texts=("Первая мысль проекта", "Вторая мысль проекта"), identity="one", project="Atlas"):
    return dict(
        source="codex",
        external_id=identity,
        title="Исходный заголовок",
        project=project,
        location="/fictional.json",
        updated_at="2026-11-03T10:00:00Z",
        messages=[dict(role="user", text=t, timestamp="2026-11-03T10:00:00Z") for t in texts],
    )


def save(settings, record):
    with connection(settings) as conn:
        return save_record(settings, conn, record)


def chunks(settings):
    with connection(settings) as conn:
        return {r["id"]: dict(r) for r in conn.execute("SELECT * FROM chunks")}


def vector_rows(search):
    return {r["id"]: r for r in search.vectors().open_table(search.table_name).to_arrow().to_pylist()}


def ready(client):
    response = client.get("/api/status")
    assert response.status_code == 200
    return response.json()["indexed"]


def test_appended_message_preserves_counter_ids_vectors_and_current_citations(setup):
    settings, encoder, search, service = setup
    record = item()
    save(settings, record)
    search.index_pending()
    old = chunks(settings)
    vectors = vector_rows(search)
    encoder.encoded.clear()
    client = TestClient(create_app(settings, service, scheduling=False))
    before = ready(client)
    record["messages"].append(dict(role="assistant", text="Новое сообщение в разговоре"))
    save(settings, record)
    new = chunks(settings)
    assert ready(client) == before
    assert set(old) <= set(new) and len(new) == len(old) + 1
    assert all(new[cid]["embedding_key"] == old[cid]["embedding_key"] for cid in old)
    assert all(new[cid]["revision"] != old[cid]["revision"] for cid in old)
    assert service.pending_index() > 0
    result = search.index_pending()
    assert result["indexed"] == 1 and result["metadata_updated"] == len(old)
    assert encoder.encoded == ["Новое сообщение в разговоре"]
    assert ready(client) == before + 1 and service.pending_index() == 0
    current = vector_rows(search)
    assert all(current[cid]["vector"] == vectors[cid]["vector"] for cid in old)
    assert all(current[cid]["revision"] == new[cid]["revision"] for cid in old)
    rid = next(iter(new.values()))["record_id"]
    reader = client.get("/api/records/" + rid).json()
    assert [m["text"] for m in reader["messages"]] == [m["text"] for m in record["messages"]]
    assert len(list(settings.data_dir.glob("archive/codex/*/*.json"))) == 2


@pytest.mark.parametrize(
    "field,value",
    [
        ("title", "Новый уникальный заголовок"),
        ("updated_at", "2026-11-04T12:00:00Z"),
        ("location", "/moved.json"),
    ],
)
def test_metadata_only_change_does_not_encode_text_or_reset_readiness(setup, field, value):
    settings, encoder, search, service = setup
    record = item()
    save(settings, record)
    search.index_pending()
    old = chunks(settings)
    encoder.encoded.clear()
    record[field] = value
    save(settings, record)
    assert chunks(settings).keys() == old.keys()
    assert all(r["embedding_key"] == encoder.key for r in chunks(settings).values())
    result = search.index_pending()
    assert result["indexed"] == 0 and result["metadata_updated"] == len(old) and not encoder.encoded
    assert service.pending_index() == 0
    if field == "title":
        assert search.search("уникальный", mode="lexical")["results"]


def test_insert_and_remove_messages_keep_surviving_fragment_positions(setup):
    settings, encoder, search, _ = setup
    record = item()
    save(settings, record)
    search.index_pending()
    old = chunks(settings)
    record["messages"].insert(0, dict(role="user", text="Вставленное начало"))
    save(settings, record)
    now = chunks(settings)
    assert all(now[cid]["position"] == row["position"] + 1 for cid, row in old.items())
    search.index_pending()
    encoder.encoded.clear()
    record["messages"].pop(1)
    save(settings, record)
    result = search.index_pending()
    assert result["indexed"] == 0 and not encoder.encoded
    assert len(chunks(settings)) == 2 and len(vector_rows(search)) == 2


def test_edit_only_invalidates_the_changed_piece(setup):
    settings, encoder, search, _ = setup
    record = item(("начало " * 400, "середина " * 400, "окончание " * 400))
    save(settings, record)
    search.index_pending()
    old = chunks(settings)
    encoder.encoded.clear()
    record["messages"][1]["text"] = "полностью изменённый текст середины"
    save(settings, record)
    current = chunks(settings)
    surviving = {cid for cid, row in old.items() if row["position"] != 1}
    assert surviving <= set(current)
    assert all(current[cid]["embedding_key"] == encoder.key for cid in surviving)
    assert sum(r["embedding_key"] is None for r in current.values()) == 1
    search.index_pending()
    assert encoder.encoded == ["полностью изменённый текст середины"]
    assert not search.search("середина", mode="lexical")["results"]


def test_duplicate_reorder_delete_append_does_not_collide_or_reencode(setup):
    settings, encoder, search, _ = setup
    record = item(("одна строка", "другая строка"))
    save(settings, record)
    search.index_pending()
    old = chunks(settings)
    other = next(r for r in old.values() if r["text"] == "другая строка")
    record["messages"].reverse()
    save(settings, record)
    search.index_pending()
    record["messages"].pop()
    save(settings, record)
    search.index_pending()
    encoder.encoded.clear()
    record["messages"].append(copy.deepcopy(record["messages"][0]))
    save(settings, record)
    current = chunks(settings)
    assert other["id"] in current and len(current) == 2
    assert sum(r["embedding_key"] == encoder.key for r in current.values()) == 1
    search.index_pending()
    assert not encoder.encoded and len(vector_rows(search)) == 2


def test_scope_filters_are_correct_before_metadata_queue_is_replayed(setup):
    settings, encoder, search, service = setup
    records = [item((f"переносимая запись {i}",), str(i), "Before") for i in range(75)]
    keep = item(("остающаяся запись",), "keep", "Before")
    for record in [*records, keep]:
        save(settings, record)
    search.index_pending()
    encoder.encoded.clear()
    for record in records:
        record["project"] = "After"
        save(settings, record)
    # More stale-tagged entries than retrieval top-70: postfilter alone would lose keep.
    before = search.search("несуществующийзапрос", project="Before")["results"]
    after = search.search("несуществующийзапрос", project="After")["results"]
    assert len(before) == 1 and before[0]["text"] == "остающаяся запись"
    assert after and all(r["project"] == "After" for r in after)
    assert all(r["embedding_key"] == encoder.key for r in chunks(settings).values())
    service.catch_up("index")
    assert service.pending_index() == 0 and not encoder.encoded
    assert {r["project"] for r in vector_rows(search).values()} == {"Before", "After"}


def test_metadata_replay_survives_failure_after_vector_write(setup, monkeypatch):
    from second_brain import retrieval

    settings, encoder, search, _ = setup
    record = item(("сохраняемый текст",))
    save(settings, record)
    search.index_pending()
    encoder.encoded.clear()
    record["project"] = "Renamed"
    save(settings, record)
    original = retrieval.connection

    class Broken:
        def __init__(self, conn):
            self.conn = conn

        def __getattr__(self, name):
            return getattr(self.conn, name)

        def execute(self, sql, *args):
            if sql.startswith("DELETE FROM vector_metadata_updates"):
                raise RuntimeError("simulated ack failure")
            return self.conn.execute(sql, *args)

    @contextmanager
    def failing(settings):
        with original(settings) as conn:
            yield Broken(conn)

    monkeypatch.setattr(retrieval, "connection", failing)
    with pytest.raises(RuntimeError, match="simulated ack failure"):
        search.refresh_metadata()
    with connection(settings) as conn:
        assert conn.execute("SELECT count(*) FROM vector_metadata_updates").fetchone()[0] == 1
    monkeypatch.setattr(retrieval, "connection", original)
    assert search.index_pending()["indexed"] == 0 and not encoder.encoded
    assert len(vector_rows(search)) == 1
    assert search.search("несуществующийзапрос", project="Renamed")["results"]


def test_missing_vector_is_repaired_not_falsely_reported_ready(setup):
    settings, encoder, search, service = setup
    record = item()
    save(settings, record)
    search.index_pending()
    old = next(iter(chunks(settings)))
    search.vectors().open_table(search.table_name).delete("id='" + old + "'")
    record["updated_at"] = "2026-11-04"
    save(settings, record)
    encoder.encoded.clear()
    search.index_pending()
    assert not encoder.encoded and len(vector_rows(search)) == 2 and service.pending_index() == 0


def test_encoder_change_does_not_reuse_other_model_readiness(setup):
    settings, encoder, search, _ = setup
    record = item()
    save(settings, record)
    search.index_pending()
    record["messages"].append(dict(role="user", text="новое сообщение"))
    save(settings, record)
    other = Encoder()
    other.key = "other-encoder-v2"
    second = Search(settings, other)
    assert sum(r["embedding_key"] == other.key for r in chunks(settings).values()) == 0
    second.index_pending()
    assert len(other.encoded) == 3 and all(r["embedding_key"] == other.key for r in chunks(settings).values())


def test_legacy_revision_ids_survive_first_incremental_import(setup):
    settings, encoder, search, _ = setup
    record = item(("исторический фрагмент",))
    save(settings, record)
    search.index_pending()
    row = next(iter(chunks(settings).values()))
    legacy = digest(f"{row['record_id']}:{row['revision']}:0:0")[:32]
    with connection(settings) as conn:
        conn.execute("UPDATE chunks SET id=? WHERE id=?", (legacy, row["id"]))
        conn.execute("UPDATE chunk_fts SET id=? WHERE id=?", (legacy, row["id"]))
    search.vectors().open_table(search.table_name).update(
        where="id='" + row["id"] + "'", values={"id": legacy}
    )
    record["messages"].append(dict(role="user", text="добавление в исторический чат"))
    save(settings, record)
    assert chunks(settings)[legacy]["embedding_key"] == encoder.key
    search.index_pending()
    assert legacy in vector_rows(search)


def test_long_chat_metadata_is_refreshed_as_one_record_without_encoding(setup):
    settings, encoder, search, service = setup
    record = item(tuple(f"Фрагмент разговора номер {i}" for i in range(140)))
    save(settings, record)
    search.index_pending()
    encoder.encoded.clear()
    record["updated_at"] = "2026-11-04T13:00:00Z"
    save(settings, record)
    result = search.index_pending(limit=1)
    assert result["indexed"] == 0 and result["metadata_updated"] == 140
    assert not encoder.encoded and service.pending_index() == 0
    assert len(vector_rows(search)) == 140
