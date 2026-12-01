#!/usr/bin/env python3
"""Versioned local update with code/config rollback and an independent catalog safety snapshot."""

import fcntl
import io
import json
import os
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
    (version / "rollback-config.json").write_bytes(original_config)
    (version / "rollback-config.json").chmod(0o600)
    old_target = APP.resolve()
    domain = f"gui/{os.getuid()}"
    plist = Path.home() / "Library/LaunchAgents" / (LABEL + ".plist")
    stopped = False
    switched = False
    try:
        cfg = json.loads(original_config)
        env = {key: value for key, value in os.environ.items() if key != "SECOND_BRAIN_DATA"}
        env["SECOND_BRAIN_CONFIG"] = str(CONFIG)
        run(
            str(APP / ".venv/bin/python"),
            "-c",
            "from second_brain.settings import Settings; Settings.load().check_storage()",
            env=env,
        )
        data = Path(cfg["data_dir"])
        # Wait for restic/import subprocesses to finish before stopping their owner.
        with quiescent_writer(data / "operations/writer.lock"):
            run("launchctl", "bootout", domain + "/" + LABEL)
            stopped = True
            wait_listener(False)
        safety = data / "snapshots" / ("pre-update-" + head[:12] + ".db")
        safety.parent.mkdir(exist_ok=True)
        with sqlite3.connect((data / "catalog/brain.db").as_uri() + "?mode=ro", uri=True) as source:
            with sqlite3.connect(safety) as target:
                source.backup(target)
        if not APP.is_symlink():
            old_target = (
                INSTALL / "releases" / ("previous-" + previous["commit"][:12] + "-" + str(int(time.time())))
            )
            APP.rename(old_target)
        link = INSTALL / "app.next"
        link.unlink(missing_ok=True)
        link.symlink_to(version, target_is_directory=True)
        link.replace(APP)
        switched = True
        seed = run(str(version / ".venv/bin/second-brain"), "seed-cache")
        (version / "cache-seed.json").write_text(seed.stdout)
        run("launchctl", "bootstrap", domain, str(plist))
        wait_listener(True)
        with urllib.request.urlopen("http://127.0.0.1:8765/api/status", timeout=15) as response:
            status = json.load(response)
        if not status.get("storage", {}).get("connected"):
            raise RuntimeError("storage_not_ready")
        release = {"commit": head, "app": str(APP), "release": str(version), "previous": str(old_target)}
        temporary = INSTALL / "release.json.next"
        temporary.write_text(json.dumps(release, indent=2))
        temporary.replace(INSTALL / "release.json")
        print(
            json.dumps(
                {"updated": True, "commit": head, "records": status["records"], "rollback": str(old_target)},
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
        CONFIG.write_bytes(original_config)
        CONFIG.chmod(0o600)
        if stopped:
            subprocess.run(["launchctl", "bootstrap", domain, str(plist)], capture_output=True)
        raise


if __name__ == "__main__":
    main()
