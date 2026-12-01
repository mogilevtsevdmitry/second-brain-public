from datetime import datetime

from second_brain.backups import backup_due_targets, create_backups
from second_brain.settings import Settings
from second_brain.store import connection, put_state


def configured(tmp_path):
    settings = Settings(data_dir=tmp_path, volume=None, backup_targets={"icloud": {}, "yandex": {}})
    with connection(settings) as conn:
        for target in settings.backup_targets:
            put_state(conn, "backup:" + target, {"at": "2026-11-04T19:25:00+00:00", "snapshot": target})
    return settings


def test_midnight_uses_configured_timezone_and_survives_restart(tmp_path):
    settings = configured(tmp_path)
    assert backup_due_targets(settings, datetime.fromisoformat("2026-11-05T18:59:59+00:00")) == []
    # 19:00 UTC is midnight in Yekaterinburg, even when the process runs in UTC.
    assert backup_due_targets(settings, datetime.fromisoformat("2026-11-05T19:00:00+00:00")) == [
        "icloud", "yandex"
    ]
    restarted = Settings(data_dir=tmp_path, volume=None, backup_targets=settings.backup_targets)
    assert backup_due_targets(restarted, datetime.fromisoformat("2026-11-05T12:00:00+00:00")) == []


def test_missed_night_catches_up_and_failed_target_does_not_duplicate_success(tmp_path):
    settings = configured(tmp_path)
    current = datetime.fromisoformat("2026-11-07T10:00:00+05:00")
    assert backup_due_targets(settings, current) == ["icloud", "yandex"]
    with connection(settings) as conn:
        put_state(conn, "backup:icloud", {"at": "2026-11-07T00:01:00+05:00", "snapshot": "new"})
        put_state(conn, "backup:yandex", {"at": "2026-11-04T19:25:00+00:00", "snapshot": "old",
                                         "status": "error", "attempted_at": current.isoformat()})
    assert backup_due_targets(settings, current) == ["yandex"]


def test_timestamp_without_success_or_without_timezone_is_not_daily_receipt(tmp_path):
    settings = configured(tmp_path)
    current = datetime.fromisoformat("2026-11-05T12:00:00+05:00")
    with connection(settings) as conn:
        put_state(conn, "backup:icloud", {"at": current.isoformat(), "status": "error"})
        put_state(conn, "backup:yandex", {"at": "2026-11-05T01:00:00", "snapshot": "old"})
    assert backup_due_targets(settings, current) == ["icloud", "yandex"]


def test_scheduled_copy_skips_snapshot_preparation_when_already_saved(tmp_path, monkeypatch):
    settings = configured(tmp_path)
    monkeypatch.setattr("second_brain.backups.backup_due_targets", lambda _: [])
    monkeypatch.setattr("second_brain.backups.prepare_snapshot", lambda _: 1 / 0)
    assert create_backups(settings, scheduled=True) == {"targets": [], "configured": True}
