from pathlib import Path

from second_brain.importers import import_sources
from second_brain.service import Service
from second_brain.settings import Settings
from second_brain.store import connection, get_state, put_state


def test_vault_batches_resume_and_unchanged_files_are_not_read(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    for i in range(4):
        (vault / f"{i}.md").write_text(f"# Note {i}\nContent {i}")
    s = Settings(
        data_dir=tmp_path / "memory",
        volume=None,
        roots={"obsidian": [str(vault)]},
        connections={"obsidian": {"batch_files": 1}},
    )
    calls = []
    read = Path.read_text

    def counted(path, *args, **kwargs):
        if path.parent == vault:
            calls.append(path.name)
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", counted)
    results = [import_sources(s, "obsidian") for _ in range(4)]
    assert [r["imported"] for r in results] == [1, 1, 1, 1]
    assert sorted(calls) == ["0.md", "1.md", "2.md", "3.md"]
    with connection(s) as c:
        assert get_state(c, "source:obsidian")["details"]["backfill_remaining"] == 0
    before = len(calls)
    assert import_sources(s, "obsidian")["imported"] == 0
    assert len(calls) == before
    (vault / "2.md").write_text("# Changed\nUpdated content")
    assert import_sources(s, "obsidian")["imported"] == 1
    assert calls[-1] == "2.md"
    with connection(s) as c:
        assert c.execute("SELECT COUNT(*) FROM records").fetchone()[0] == 4


def test_unreadable_note_does_not_starve_later_notes(tmp_path, monkeypatch):
    vault = tmp_path / "vault"
    vault.mkdir()
    for name in ["bad", "good"]:
        (vault / f"{name}.md").write_text("# " + name)
    s = Settings(
        data_dir=tmp_path / "memory",
        volume=None,
        roots={"obsidian": [str(vault)]},
        connections={"obsidian": {"batch_files": 1}},
    )
    read = Path.read_text

    def fail(path, *args, **kwargs):
        if path.name == "bad.md":
            raise OSError("fixture")
        return read(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fail)
    assert import_sources(s, "obsidian")["errors"] == 1
    assert import_sources(s, "obsidian")["imported"] == 1
    with connection(s) as c:
        assert c.execute("SELECT title FROM records").fetchone()[0] == "good"
        assert "next_path" in get_state(c, "obsidian_scan")


def test_backfill_rotates_sources_and_respects_stall_backoff(tmp_path):
    s = Settings(data_dir=tmp_path / "memory", volume=None)
    svc = Service(s)
    with connection(s) as c:
        for source in ["obsidian", "gmail", "yandex_mail"]:
            put_state(c, "source:" + source, {"details": {"backfill_remaining": 3}})
    assert [svc.next_backfill() for _ in range(4)] == ["obsidian", "gmail", "yandex_mail", "obsidian"]
    svc.backfill_after["gmail"] = float("inf")
    assert svc.next_backfill() == "yandex_mail"


def test_mail_soft_deadline_retains_both_history_and_unprocessed_fresh_uids(tmp_path, monkeypatch):
    from email.message import EmailMessage

    from second_brain.mail_sources import import_mail

    clock = [0]
    fetched = []
    s = Settings(
        data_dir=tmp_path / "memory",
        volume=None,
        connections={"gmail": {"batch_messages": 40, "pass_seconds": 1}},
    )
    monkeypatch.setattr("second_brain.mail_sources.time.monotonic", lambda: clock[0])
    monkeypatch.setattr(
        "second_brain.mail_sources.mail_credentials", lambda cfg: ("test@example.test", "fixture")
    )

    class IMAP:
        def __init__(self, *args, **kwargs):
            pass

        def login(self, *args):
            pass

        def list(self):
            return "OK", [b'(\\All) "/" "All Mail"']

        def select(self, *args, **kwargs):
            return "OK", []

        def response(self, *args):
            return "UIDVALIDITY", [b"1"]

        def logout(self):
            pass

        def uid(self, operation, value, query):
            if operation == "search":
                return "OK", [b"1 2 3 4 5 6"]
            if query == "(UID RFC822.SIZE)":
                return "OK", [f"(UID {uid} RFC822.SIZE 100)".encode() for uid in value.split(",")]
            assert query == "(UID BODY.PEEK[])"
            fetched.append(int(value))
            clock[0] += 2
            message = EmailMessage()
            message["Message-ID"] = f"<{value}@example.test>"
            message.set_content("Fixture")
            return "OK", [(b"BODY", message.as_bytes())]

    monkeypatch.setattr("second_brain.mail_sources.imaplib.IMAP4_SSL", IMAP)
    # Starting a new cursor and expiring mid-batch must retain the higher fresh UIDs.
    for _ in range(6):
        clock[0] = 0
        result = import_mail(s, "gmail", lambda **kw: None)
    assert sorted(fetched) == list(range(1, 7))
    assert result["details"]["backfill_remaining"] == 0
    clock[0] = 0
    assert import_mail(s, "gmail", lambda **kw: None)["scanned"] == 0
    assert len(fetched) == 6
