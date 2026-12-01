from second_brain import workspace as ws
from second_brain.settings import Settings
from second_brain.store import connection, save_record


def test_relative_deadline_uses_source_message_timezone_and_never_current_time():
    assert ws.due_date("TODO сделать до завтра", "2026-11-04T23:30:00Z") == "2026-11-06"
    assert ws.due_date("TODO сделать до завтра", None) is None
    assert ws.due_date("TODO сделать до завтра", "1970-01-01T00:00:00Z") is None
    assert ws.due_date("TODO сделать до завтра", "2026-11-04T23:30:00") is None
    assert ws.due_date("TODO сделать до пятницы", "2026-11-04T23:30:00Z") is None
    assert ws.due_date("TODO сделать до 30.02.2026") is None
    assert ws.due_date("TODO сделать до 12.11.2026") == "2026-11-12"


def test_repeated_relative_task_with_different_anchors_is_ambiguous(tmp_path):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    for i in range(2):
        with connection(s) as c:
            save_record(
                s,
                c,
                {
                    "source": "codex",
                    "external_id": str(i),
                    "title": "Fixture",
                    "project": "A",
                    "updated_at": f"2026-11-0{i + 1}",
                    "messages": [
                        {
                            "role": "user",
                            "text": "TODO проверить сервис до завтра; ответственный: Иван",
                            "timestamp": f"2026-11-0{i + 1}T10:00:00Z",
                        }
                    ],
                },
            )
    ws.extract(s, 100)
    card = ws.list_cards(s)["cards"][0]
    assert card["due_date"] is None and card["due_date_ambiguous"]
    assert card["due_date_candidates"] == ["2026-11-02", "2026-11-03"]
    assert card["assignee"] == "Иван" and card["status"] == "candidate"


def test_note_mtime_and_foreign_mail_timezone_do_not_become_relative_deadlines(tmp_path):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    with connection(s) as c:
        for source in ["obsidian", "gmail"]:
            save_record(
                s,
                c,
                {
                    "source": source,
                    "external_id": source,
                    "title": "Fixture",
                    "project": "A",
                    "updated_at": "2026-11-04",
                    "messages": [
                        {
                            "role": "document",
                            "text": "TODO проверить сервис до завтра",
                            "timestamp": "2026-11-04T10:00:00Z",
                        }
                    ],
                },
            )
    ws.extract(s, 100)
    assert ws.list_cards(s)["cards"][0]["due_date"] is None
