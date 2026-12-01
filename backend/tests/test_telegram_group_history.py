import json

import numpy as np
import pytest
from second_brain.remote_sources import SourceError
from second_brain.retrieval import Search
from second_brain.service import Service
from second_brain.settings import Settings
from second_brain.store import connection, save_record


class Encoder:
    key = "telegram-group-fixture"
    ready = True

    def documents(self, texts):
        return [np.array([1.0, 0.0], dtype=np.float32) for _ in texts]

    def query(self, text):
        return np.array([1.0, 0.0], dtype=np.float32)


def record(messages, **extra):
    return {
        "source": "telegram",
        "external_id": "account:123",
        "title": "Group",
        "project": "Telegram",
        "location": "/unused/result.json#123",
        "kind": "conversation",
        "telegram_chat_type": "private_group",
        "updated_at": messages[-1]["timestamp"],
        "messages": messages,
        **extra,
    }


def msg(identity, text):
    return {
        "message_id": identity,
        "role": "participant",
        "text": text,
        "sender_id": "fixture",
        "timestamp": f"2026-11-{identity:02}T10:00:00Z",
    }


def test_partial_group_export_preserves_old_messages_ready_ids_and_reimport_is_noop(tmp_path):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    svc = Service(s, Search(s, Encoder()))
    old = record([msg(1, "Existing original group message")])
    new = record([msg(2, "New group message from a partial export")])
    with svc.writing():
        with connection(s) as c:
            save_record(s, c, old)
    svc.run("index", limit=100)
    before = svc.status()
    with connection(s) as c:
        old_id = c.execute("SELECT id FROM chunks").fetchone()[0]
    with svc.writing():
        with connection(s) as c:
            assert save_record(s, c, new)
    after = svc.status()
    assert after["indexed"] == before["indexed"] == 1 and after["chunks"] == 2
    with connection(s) as c:
        assert (
            c.execute("SELECT embedding_key FROM chunks WHERE id=?", (old_id,)).fetchone()[0]
            == svc.search.embedder.key
        )
    with svc.writing():
        with connection(s) as c:
            assert not save_record(s, c, new)
            assert not save_record(s, c, old)
            assert c.execute("SELECT message_count FROM records").fetchone()[0] == 2
    assert svc.run("index", limit=100)["indexed"] == 1


def test_conflicting_group_message_is_preserved_as_visible_variant_not_silently_overwritten(tmp_path):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    old = record([msg(1, "Original group statement")])
    edited = record([msg(1, "Different exported group statement")])
    with connection(s) as c:
        save_record(s, c, old)
        save_record(s, c, edited)
        texts = [r[0] for r in c.execute("SELECT text FROM messages ORDER BY position")]
        assert len(texts) == 2 and texts[0] == "Original group statement"
        assert "Расхождение версий" in texts[1] and "Different exported" in texts[1]
        assert not save_record(s, c, edited)


def test_legacy_group_type_is_verified_from_allowed_original_and_raw_source_is_retained(tmp_path):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    original = s.data_dir / "inbox/old.json"
    original.parent.mkdir(parents=True)
    original.write_text(
        json.dumps(
            {
                "personal_information": {"user_id": "account"},
                "chats": {
                    "list": [
                        {
                            "type": "private_group",
                            "id": 123,
                            "messages": [
                                {
                                    "id": 1,
                                    "from": "F",
                                    "from_id": "fixture",
                                    "text": "Existing message",
                                    "date": "2026-11-01T10:00:00Z",
                                }
                            ],
                        }
                    ]
                },
            }
        )
    )
    old = record([msg(1, "F:\nExisting message")], location=str(original) + "#123")
    old.pop("telegram_chat_type")
    with connection(s) as c:
        save_record(s, c, old)
        save_record(s, c, record([msg(2, "Additional message")]))
        row = c.execute("SELECT id,revision FROM records").fetchone()
    archived = json.loads((s.data_dir / "archive/telegram" / row[0] / (row[1] + ".json")).read_text())
    assert len(archived["messages"]) == 2 and len(archived["telegram_sources"]) == 1
    assert (s.data_dir / archived["telegram_sources"][0]).read_bytes() == original.read_bytes()


def test_partial_group_import_does_not_read_unknown_legacy_locations_or_replace_history(tmp_path):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    old = record([msg(1, "Keep this original message")])
    old.pop("telegram_chat_type")
    with connection(s) as c:
        save_record(s, c, old)
        with pytest.raises(SourceError, match="telegram_export_scope_unverified"):
            save_record(s, c, record([msg(2, "New message")]))
        assert c.execute("SELECT message_count FROM records").fetchone()[0] == 1
