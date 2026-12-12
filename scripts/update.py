#!/usr/bin/env python3
"""Versioned local update with code/config rollback and an independent catalog safety snapshot."""

import fcntl
import io
import json
import os
import plistlib
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import tarfile
import time
import urllib.request
from contextlib import contextmanager
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
INSTALL = Path.home() / ".local/share/second-brain"
APP = INSTALL / "app"
LABEL = "com.dmitry.second-brain"
CONFIG = Path.home() / ".config/second-brain/config.json"


def run(*args, **kwargs):
    return subprocess.run(list(args), check=True, capture_output=True, text=True, **kwargs)


def needs_cache_seed(conn):
    table = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='embedding_cache'"
    ).fetchone()
    return not table or conn.execute("SELECT 1 FROM embedding_cache LIMIT 1").fetchone() is None


def wait_listener(opened, timeout=60):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection(("127.0.0.1", 8765), timeout=0.5):
                active = True
        except OSError:
            active = False
        if active == opened:
            return
        time.sleep(0.25)
    raise RuntimeError("listener_timeout")


@contextmanager
def quiescent_writer(path, timeout=3600):
    with path.open("a") as handle:
        # Queue on the kernel lock instead of polling past millisecond gaps between jobs.
        # This CLI runs on the main thread; the alarm bounds only lock acquisition.
        def timed_out(_signum, _frame):
            raise RuntimeError("writer_busy")

        previous_handler = signal.signal(signal.SIGALRM, timed_out)
        previous_timer = signal.setitimer(signal.ITIMER_REAL, max(0.001, timeout))
        started = time.monotonic()
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0)
            signal.signal(signal.SIGALRM, previous_handler)
            if previous_timer[0]:
                signal.setitimer(
                    signal.ITIMER_REAL,
                    max(0.001, previous_timer[0] - (time.monotonic() - started)),
                    previous_timer[1],
                )
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def main():
    if not APP.exists() or not (ROOT / "web/dist/index.html").exists():
        raise SystemExit("Нужны установленное приложение и собранный интерфейс")
    if run("git", "-C", str(ROOT), "status", "--porcelain").stdout:
        raise SystemExit("Перед установкой зафиксируйте все изменения")
    previous = json.loads((INSTALL / "release.json").read_text())
    head = run("git", "-C", str(ROOT), "rev-parse", "HEAD").stdout.strip()
    run("git", "-C", str(ROOT), "merge-base", "--is-ancestor", previous["commit"], head)
    version = INSTALL / "releases" / (head[:12] + "-" + str(int(time.time())))
    version.mkdir(parents=True, mode=0o700)
    INSTALL.chmod(0o700)
    archive = subprocess.check_output(["git", "-C", str(ROOT), "archive", "HEAD"])
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        tar.extractall(version, filter="data")
    shutil.copytree(ROOT / "web/dist", version / "web/dist")
    # Existing tabs can still request a lazy chunk from the previous build.
    for asset in (APP / "web/dist/assets").glob("*"):
        target = version / "web/dist/assets" / asset.name
        if asset.is_file() and not target.exists():
            shutil.copy2(asset, target)
    uv = shutil.which("uv")
    if not uv:
        raise SystemExit("uv is required")
    run(uv, "sync", "--frozen", "--no-dev", "--python", "3.12", cwd=version)
    original_config = CONFIG.read_bytes()
    rollback_config = version / "rollback-config.json"
    rollback_config.write_bytes(original_config)
    rollback_config.chmod(0o600)
    old_target = APP.resolve()
    rename_current = not APP.is_symlink()
    if rename_current:
        old_target = INSTALL / "releases" / ("previous-" + previous["commit"][:12] + "-" + version.name)
    domain = f"gui/{os.getuid()}"
    plist = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    original_plist = plist.read_bytes()
    python = version / ".venv/bin/python"
    safety = None
    stopped = False
    switched = False
    temporary = INSTALL / "release.json.next"
    try:
        cfg = json.loads(original_config)
        env = {key: value for key, value in os.environ.items() if key != "SECOND_BRAIN_DATA"}
        env["SECOND_BRAIN_CONFIG"] = str(CONFIG)
        run(
            str(python),
            "-c",
            (
                "from second_brain.settings import Settings; from second_brain.store import catalog_version;"
                "import sqlite3; s=Settings.load(); s.check_storage();"
                "catalog_version(sqlite3.connect(s.db_path.as_uri()+'?mode=ro', uri=True))"
            ),
            env=env,
        )
        data = Path(cfg["data_dir"])
        safety = data / "snapshots" / ("pre-update-" + version.name + ".db")
        # Reserve the final receipt before taking the running service offline.
        release = {
            "commit": head,
            "app": str(APP),
            "release": str(version),
            "previous": str(old_target),
            "catalog_snapshot": str(safety),
        }
        temporary.write_text(json.dumps(release, indent=2))
        # Wait for restic/import subprocesses to finish before stopping their owner.
        with quiescent_writer(data / "operations/writer.lock"):
            run("launchctl", "bootout", domain + "/" + LABEL)
            stopped = True
            wait_listener(False)
        safety.parent.mkdir(exist_ok=True)
        with sqlite3.connect((data / "catalog/brain.db").as_uri() + "?mode=ro", uri=True) as source:
            seed_required = needs_cache_seed(source)
            with sqlite3.connect(safety) as target:
                source.backup(target)
        if rename_current:
            APP.rename(old_target)
        link = INSTALL / "app.next"
        link.unlink(missing_ok=True)
        link.symlink_to(version, target_is_directory=True)
        link.replace(APP)
        switched = True
        if seed_required:
            seed = run(str(version / ".venv/bin/second-brain"), "seed-cache", env=env)
            (version / "cache-seed.json").write_text(seed.stdout)
        else:
            (version / "cache-seed.json").write_text(json.dumps({"skipped": "existing_cache"}))
        launch_config = plistlib.loads(original_plist)
        log = INSTALL / "logs/launcher.log"
        log.touch(mode=0o600, exist_ok=True)
        log.chmod(0o600)
        launch_config.update(StandardOutPath=str(log), StandardErrorPath=str(log))
        plist.write_bytes(plistlib.dumps(launch_config))
        run("launchctl", "bootstrap", domain, str(plist))
        wait_listener(True)
        with urllib.request.urlopen("http://127.0.0.1:8765/api/storage", timeout=15) as response:
            status = json.load(response)
        if not status.get("connected") or status.get("path") != str(data):
            raise RuntimeError("storage_not_ready")
        temporary.replace(INSTALL / "release.json")
        print(
            json.dumps(
                {
                    "updated": True,
                    "commit": head,
                    "rollback": str(old_target),
                    "catalog_snapshot": str(safety),
                    "restore_instructions": "docs/operations.md",
                    "snapshot_check": shlex.join(
                        [str(APP / ".venv/bin/second-brain"), "catalog-restore", "--snapshot", str(safety)]
                    ),
                    "restore_after_stop": shlex.join(
                        [
                            str(APP / ".venv/bin/second-brain"),
                            "catalog-restore",
                            "--snapshot",
                            str(safety),
                            "--apply-restore",
                        ]
                    ),
                },
                indent=2,
            )
        )
    except BaseException:
        if stopped:
            subprocess.run(["launchctl", "bootout", domain + "/" + LABEL], capture_output=True)
        if switched:
            link = INSTALL / "app.rollback"
            link.unlink(missing_ok=True)
            link.symlink_to(old_target, target_is_directory=True)
            link.replace(APP)
        elif not APP.exists() and old_target.exists():
            APP.symlink_to(old_target, target_is_directory=True)
        if switched:
            rollback_config.replace(CONFIG)
        if stopped:
            plist.write_bytes(original_plist)
            subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True)
        if safety is not None and safety.is_file():
            print("Страховой снимок SQLite:", safety, flush=True)
            print(
                "Проверка:",
                shlex.join(["sqlite3", "-readonly", str(safety), "PRAGMA integrity_check;"]),
                flush=True,
            )
            print(
                "Восстановление после остановки службы:",
                shlex.join(
                    [
                        str(version / ".venv/bin/second-brain"),
                        "catalog-restore",
                        "--snapshot",
                        str(safety),
                        "--apply-restore",
                    ]
                ),
                flush=True,
            )
        raise
    finally:
        temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    main()
