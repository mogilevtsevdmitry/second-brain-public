"""Observable scheduling guarantees: new history gets indexed before slow copies."""

from types import SimpleNamespace

from second_brain.service import Service


class Clock:
    current = 0

    def monotonic(self):
        return self.current


class Ticks:
    def __init__(self, clock, advances):
        self.clock, self.advances = clock, iter(advances)
        self.stopped = False

    def wait(self, _seconds):
        step = next(self.advances, None)
        if step is None:
            return True
        self.clock.current += step
        return self.stopped

    def is_set(self):
        return self.stopped


def harness(monkeypatch, advances):
    clock = Clock()
    monkeypatch.setattr("second_brain.service.time.monotonic", clock.monotonic)
    service = Service(SimpleNamespace(interval=300, auto_push=True), search=SimpleNamespace())
    service.stop = Ticks(clock, advances)
    monkeypatch.setattr(service, "next_backfill", lambda: None)
    monkeypatch.setattr(service.settings, "refresh_operational", lambda: None, raising=False)
    monkeypatch.setattr("second_brain.backups.backup_due_targets", lambda _settings: ["icloud"])
    return service, clock


def test_slow_copy_does_not_restart_import_or_leave_new_fragments_pending(monkeypatch):
    service, clock = harness(monkeypatch, [301, 5])
    pending = 129
    calls = []

    def run(kind, **kwargs):
        nonlocal pending
        calls.append(kind)
        if kind == "index":
            done = min(64, pending)
            pending -= done
            return {"indexed": done}
        if kind == "import":
            assert pending == 0  # Existing backlog must finish before a new scan.
            pending += 96
        if kind in {"backup", "export"}:
            assert pending == 0  # Never park imported fragments behind a slow copy.
        if kind == "export":
            clock.current += 1000
        return {"processed": 0, "remaining": 0}

    monkeypatch.setattr(service, "run", run)
    monkeypatch.setattr(service, "pending_index", lambda: pending)
    service.scheduler()
    assert pending == 0
    assert calls.count("index") == 5  # 129 old + 96 newly imported, in bounded batches.
    assert calls.count("import") == 1  # Copy duration must not count as idle sync time.
    assert calls.count("export") == 1


def test_knowledge_backlog_is_finished_before_copy(monkeypatch):
    service, _ = harness(monkeypatch, [301])
    remaining = 67
    copied = []

    def run(kind, **kwargs):
        nonlocal remaining
        if kind == "knowledge":
            processed = min(32, remaining)
            remaining -= processed
            return {"processed": processed, "remaining": remaining}
        if kind in {"backup", "export"}:
            assert remaining == 0
            copied.append(kind)
        return {}

    monkeypatch.setattr(service, "run", run)
    monkeypatch.setattr(service, "pending_index", lambda: 0)
    service.scheduler()
    assert copied == ["backup", "export"]


def test_shutdown_waits_only_for_current_batch_and_skips_later_jobs(monkeypatch):
    service, _ = harness(monkeypatch, [301])
    calls = []

    def run(kind, **kwargs):
        calls.append(kind)
        if kind == "index":
            service.stop.stopped = True
            return {"indexed": 64}
        return {"processed": 0}

    monkeypatch.setattr(service, "run", run)
    monkeypatch.setattr(service, "pending_index", lambda: 100)
    service.scheduler()
    assert calls == ["knowledge", "index"]


def test_busy_writer_or_zero_progress_does_not_spin(monkeypatch):
    service, _ = harness(monkeypatch, [5, 5])
    attempts = 0

    def run(kind, **kwargs):
        nonlocal attempts
        if kind == "index":
            attempts += 1
            if attempts == 1:
                raise RuntimeError("Другой процесс уже изменяет память")
            return {"indexed": 0}
        return {"processed": 0}

    monkeypatch.setattr(service, "run", run)
    monkeypatch.setattr(service, "pending_index", lambda: 100)
    service.scheduler()
    assert attempts == 2


def test_daily_backup_runs_between_syncs_without_repeating_import(monkeypatch):
    service, _ = harness(monkeypatch, [5, 5, 5])
    calls = []
    midnight_checks = iter([[], ["icloud"]])
    monkeypatch.setattr("second_brain.backups.backup_due_targets", lambda _: next(midnight_checks))
    monkeypatch.setattr(service, "pending_index", lambda: 0)

    def run(kind, **kwargs):
        calls.append((kind, kwargs))
        return {"processed": 0}

    monkeypatch.setattr(service, "run", run)
    service.scheduler()
    assert [args for kind, args in calls if kind == "backup"] == [{"scheduled": True}]
    assert not any(kind in ("import", "export") for kind, _ in calls)


def test_daily_receipt_does_not_reduce_import_or_export_frequency(monkeypatch):
    service, _ = harness(monkeypatch, [301, 301])
    calls = []
    monkeypatch.setattr("second_brain.backups.backup_due_targets", lambda _: [])
    monkeypatch.setattr(service, "pending_index", lambda: 0)
    monkeypatch.setattr(service, "run", lambda kind, **kw: calls.append(kind) or {"processed": 0})
    service.scheduler()
    assert calls.count("import") == calls.count("export") == 2
    assert "backup" not in calls
