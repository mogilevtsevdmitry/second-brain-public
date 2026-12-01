import re
from email.message import EmailMessage

import pytest
from second_brain.calendar_source import event_timestamp
from second_brain.mail_sources import import_mail, mailbox_names
from second_brain.remote_sources import SourceError, page_items
from second_brain.settings import Settings
from second_brain.store import connection, get_state, put_state


def test_mail_resume_after_worker_interruption_and_reaches_other_folders(tmp_path, monkeypatch):
    settings = Settings(data_dir=tmp_path / "memory", volume=None, connections={"yandex_mail": {}})
    monkeypatch.setattr("second_brain.mail_sources.mail_credentials", lambda cfg: ("u@example.test", "fake"))
    fetched = []
    selected = []

    class IMAP:
        def __init__(self, *args, **kwargs):
            pass

        def login(self, *args):
            pass

        def list(self):
            return "OK", [b'(\\HasNoChildren) "/" "INBOX"', b'(\\Sent) "/" "Sent"']

        def select(self, folder, readonly):
            assert readonly is True
            self.folder = folder.strip('"')
            selected.append(self.folder)
            return "OK", []

        def response(self, name):
            return name, [b"1"]

        def uid(self, operation, value, query):
            if operation == "search":
                return "OK", [b"1 2 3"]
            if query == "(UID RFC822.SIZE)":
                return "OK", [f"(UID {uid} RFC822.SIZE 100)".encode() for uid in value.split(",")]
            uid = int(value)
            fetched.append((self.folder, uid))
            m = EmailMessage()
            m["Message-ID"] = f"<{self.folder}-{uid}@example.test>"
            m["Subject"] = "Synthetic letter"
            m.set_content("Synthetic body")
            return "OK", [(b"BODY", m.as_bytes())]

        def logout(self):
            pass

    monkeypatch.setattr("second_brain.mail_sources.imaplib.IMAP4_SSL", IMAP)

    def interrupt(**progress):
        raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        import_mail(settings, "yandex_mail", interrupt)
    assert fetched == [("INBOX", 1)]
    result = import_mail(settings, "yandex_mail", lambda **value: None)
    assert selected[:2] == ["INBOX", "Sent"]
    assert fetched.count(("INBOX", 1)) == 1
    assert set(fetched) == {(folder, uid) for folder in ["INBOX", "Sent"] for uid in [1, 2, 3]}
    assert result["errors"] == 0
    with connection(settings) as conn:
        assert conn.execute("SELECT count(*) FROM records").fetchone()[0] == 6
    count = len(fetched)
    import_mail(settings, "yandex_mail", lambda **value: None)
    assert len(fetched) == count


def test_custom_mail_folders_are_included_and_noselect_is_skipped():
    class Mailboxes:
        def list(self):
            return "OK", [
                b'(\\HasNoChildren) "/" "INBOX"',
                b'(\\Noselect) "/" "Parent"',
                b'(\\HasNoChildren) "/" "Parent/Archive"',
                b'(\\All) "/" "All Mail"',
            ]

    assert mailbox_names(Mailboxes(), False) == ["INBOX", "Parent/Archive", "All Mail"]
    assert mailbox_names(Mailboxes(), True) == ["All Mail"]


def test_project_catalogue_never_silently_truncates():
    class FullPages:
        def get(self, path):
            return [{}] * 100

    with pytest.raises(SourceError, match="pagination_limit"):
        page_items(FullPages(), "/projects", pages=2)


@pytest.mark.parametrize("interrupt_at", [1, 2])
def test_interrupted_gitlab_account_does_not_starve_the_other(tmp_path, monkeypatch, interrupt_at):
    from second_brain.remote_sources import import_remote

    settings = Settings(data_dir=tmp_path / "memory", volume=None, connections={"gitlab": {
        "accounts": [{"name": name, "base_url": "https://" + name + ".example.test", "credential_ref": "fixture"}
                     for name in ["first", "second"]]
    }})
    monkeypatch.setattr("second_brain.remote_sources.load_secret", lambda reference: {"token": "fixture"})
    calls = []

    class Client:
        def __init__(self, base, *args, **kwargs):
            self.base = base

        def get(self, path):
            assert "simple=true" in path
            calls.append(self.base)
            if len(calls) == interrupt_at:
                raise KeyboardInterrupt
            return []

    monkeypatch.setattr("second_brain.remote_sources.ReadOnlyHTTP", Client)
    with pytest.raises(KeyboardInterrupt):
        import_remote(settings, "gitlab", lambda **value: None)
    calls.clear()
    # Leave the next pass uninterrupted while retaining its first selected account.
    monkeypatch.setattr(Client, "get", lambda self, path: calls.append(self.base) or [])
    assert import_remote(settings, "gitlab", lambda **value: None)["errors"] == 0
    assert calls[0] == "https://second.example.test/api/v4"


def test_calendar_timestamp_is_browser_compatible():
    assert re.fullmatch(r"2026-11-03T07:00:00\+00:00", event_timestamp("20261103T070000Z"))
    assert event_timestamp("invalid").startswith("1970-01-01T")


def test_imap_connection_abort_is_not_reported_as_bad_credentials(tmp_path, monkeypatch):
    import imaplib

    settings = Settings(data_dir=tmp_path / "memory", volume=None, connections={"yandex_mail": {}})
    monkeypatch.setattr("second_brain.mail_sources.mail_credentials", lambda cfg: ("u@example.test", "fake"))

    def disconnected(*args, **kwargs):
        raise imaplib.IMAP4.abort("Connection closed")

    monkeypatch.setattr("second_brain.mail_sources.imaplib.IMAP4_SSL", disconnected)
    with pytest.raises(SourceError, match="network_unavailable"):
        import_mail(settings, "yandex_mail", lambda **value: None)


def test_low_space_never_starts_backup_and_preserves_last_verified_snapshot(tmp_path, monkeypatch):
    from collections import namedtuple

    from second_brain.backups import create_backups

    root = tmp_path / "cloud"
    root.mkdir()
    settings = Settings(data_dir=tmp_path / "memory", volume=None, backup_targets={
        "icloud": {"sync_root": str(root), "directory": str(root / "backup")}
    })
    prior = {"snapshot": "verified-snapshot", "records": 42, "at": "2026-11-01T00:00:00Z",
             "status": "prepared", "target": "icloud", "restore": {"verified_restore": True}}
    with connection(settings) as conn:
        put_state(conn, "backup:icloud", prior)
    Usage = namedtuple("Usage", "total used free")
    monkeypatch.setattr("second_brain.backups.shutil.disk_usage", lambda path: Usage(100, 99, 1))

    def no_write(*args, **kwargs):
        raise AssertionError("A backup must not start on a full destination")

    monkeypatch.setattr("second_brain.backups.restic", no_write)
    result = create_backups(settings)["targets"][0]
    assert result["error_code"] == "destination_low_space"
    assert all(result[k] == prior[k] for k in ("snapshot", "records", "at", "restore"))
    with connection(settings) as conn:
        assert get_state(conn, "backup:icloud")["snapshot"] == prior["snapshot"]


def test_status_counters_do_not_scan_large_chunk_texts(tmp_path):
    settings = Settings(data_dir=tmp_path / "memory", volume=None)
    with connection(settings) as conn:
        conn.executemany("INSERT INTO chunks VALUES(?,?,?,?,?,?,?)", [
            (str(i), "example", "revision", i, "Large text " * 1000, str(i), key)
            for i, key in enumerate([None, "current", "old", "current"])
        ])
        sql = "SELECT count(*) FROM chunks WHERE embedding_key=?"
        assert conn.execute(sql, ("current",)).fetchone()[0] == 2
        plan = " ".join(str(tuple(row)) for row in conn.execute("EXPLAIN QUERY PLAN " + sql, ("current",)))
        assert "COVERING INDEX chunks_embedding" in plan


def test_slow_cloud_probe_is_nonblocking_and_confirmation_is_snapshot_specific(tmp_path, monkeypatch):
    import threading
    import time

    from second_brain.backups import backup_status

    settings = Settings(data_dir=tmp_path / "memory", volume=None, backup_targets={
        "icloud": {"directory": str(tmp_path / "cloud")}
    })
    started, release = threading.Event(), threading.Event()
    calls = []

    def slow_probe(repo):
        calls.append(str(repo))
        started.set()
        release.wait(3)
        return {"client_upload_confirmed": True}

    monkeypatch.setattr("second_brain.backups.cloud_client_status", slow_probe)
    monkeypatch.setattr("second_brain.backups._cloud_probes", {})

    def set_snapshot(value):
        with connection(settings) as conn:
            put_state(conn, "backup:icloud", {"status": "prepared", "snapshot": value})

    def wait_for_confirmation():
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if backup_status(settings)["targets"][0]["client_upload_confirmed"]:
                return
            time.sleep(0.005)
        pytest.fail("Background probe did not publish its result")

    try:
        for snapshot in ["old", "new"]:
            started.clear()
            release.clear()
            set_snapshot(snapshot)
            first = backup_status(settings)["targets"][0]
            assert first["client_upload_confirmed"] is False
            assert started.wait(1)
            # The response was returned while the probe is still waiting.
            assert not release.is_set()
            release.set()
            wait_for_confirmation()
        assert len(calls) == 2
    finally:
        release.set()
