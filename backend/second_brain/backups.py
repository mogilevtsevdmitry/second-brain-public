"""Consistent encrypted backups. A sync-folder receipt is never labelled a verified remote upload."""

import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .credentials import secret_file
from .store import connection, get_state, now, put_state

_cloud_probes = {}
_cloud_probe_lock = threading.Lock()


def mirror_tree(source, destination, hardlink=False):
    destination.mkdir(parents=True, exist_ok=True)
    for item in source.rglob("*"):
        relative = item.relative_to(source)
        if item.is_symlink() or any(
            p in (".cache", ".git", "__pycache__", "node_modules", ".venv") for p in relative.parts
        ):
            continue
        if not item.is_file() or item.name.endswith((".tmp", ".lock", ".upload", ".incomplete")):
            continue
        target = destination / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        if target.exists():
            a, b = item.stat(), target.stat()
            if hardlink and a.st_ino == b.st_ino and a.st_dev == b.st_dev:
                continue
            if not hardlink and (a.st_size, a.st_mtime_ns) == (b.st_size, b.st_mtime_ns):
                continue
        temporary = target.with_name(target.name + ".preparing")
        temporary.unlink(missing_ok=True)
        if hardlink:
            os.link(item, temporary)
        else:
            shutil.copy2(item, temporary)
        temporary.replace(target)


def prepare_snapshot(settings):
    settings.check_storage()
    stage = settings.data_dir / "snapshots/prepared-full-backup"
    stage.mkdir(parents=True, exist_ok=True)
    for name in ("archive", "objects", "knowledge", "inbox", "models", "indexes"):
        source = settings.data_dir / name
        if source.exists():
            mirror_tree(source, stage / name, hardlink=name in ("archive", "objects", "models"))
    catalog = stage / "catalog"
    catalog.mkdir(exist_ok=True)
    temporary = catalog / "brain.preparing.db"
    temporary.unlink(missing_ok=True)
    with connection(settings) as source:
        with sqlite3.connect(temporary) as target:
            source.backup(target)
        count = source.execute("SELECT count(*) FROM records").fetchone()[0]
    temporary.replace(catalog / "brain.db")
    manifest = {
        "version": 1,
        "prepared_at": now(),
        "records": count,
        "source": "SecondBrain",
        "restore": "Canonical files and SQLite; credentials and encryption keys are held separately.",
    }
    (stage / "snapshot.json").write_text(json.dumps(manifest, indent=2))

    def without_secrets(value):
        if isinstance(value, dict):
            return {
                k: (
                    "[excluded]"
                    if k.lower() in ("password", "token", "api_key", "access_token", "refresh_token")
                    else without_secrets(v)
                )
                for k, v in value.items()
            }
        if isinstance(value, list):
            return [without_secrets(v) for v in value]
        return value

    config = without_secrets(
        {
            "model": settings.model,
            "roots": settings.roots,
            "connections": settings.connections,
            "github_repo": settings.github_repo,
            "interval": settings.interval,
        }
    )
    (stage / "configuration.json").write_text(json.dumps(config, ensure_ascii=False, indent=2))
    return stage, manifest


def cloud_client_status(repo):
    helper = Path(__file__).resolve().parents[2] / "scripts/cloud_status.swift"
    if not helper.exists() or not Path("/usr/bin/swift").exists():
        return {"client_upload_confirmed": False}
    try:
        result = subprocess.run(
            ["/usr/bin/swift", str(helper), str(repo)], capture_output=True, text=True, timeout=45
        )
        return json.loads(result.stdout) if result.returncode == 0 else {"client_upload_confirmed": False}
    except (ValueError, OSError, subprocess.SubprocessError):
        return {"client_upload_confirmed": False}


def cached_cloud_status(repo, snapshot):
    key = (str(repo), snapshot)
    with _cloud_probe_lock:
        for old in list(_cloud_probes):
            if old[0] == key[0] and old != key:
                del _cloud_probes[old]
        cached = _cloud_probes.setdefault(key, {
            "checked": -1000,
            "result": {"client_upload_confirmed": False},
            "running": False,
        })
        result = dict(cached["result"])
        if cached["running"] or time.monotonic() - cached["checked"] < 60:
            return result
        cached.update(checked=time.monotonic(), running=True)

    def probe():
        value = cloud_client_status(repo)
        with _cloud_probe_lock:
            if _cloud_probes.get(key) is cached:
                cached.update(result=value, checked=time.monotonic(), running=False)

    threading.Thread(target=probe, daemon=True).start()
    return result


def password_file(reference):
    path = secret_file(reference)
    if not path.exists():
        path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
        path.parent.chmod(0o700)
        fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(fd, "w") as out:
            out.write(secrets.token_urlsafe(48))
    path.chmod(0o600)
    return path


def restic(settings, repo, password, *arguments, cwd=None):
    executable = shutil.which("restic")
    if not executable:
        raise RuntimeError("restic_not_installed")
    env = {k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")}
    result = subprocess.run(
        [
            executable,
            "--repo",
            str(repo),
            "--password-file",
            str(password),
            "--cache-dir",
            str(settings.data_dir / "operations/restic-cache"),
            *arguments,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=1800,
        env=env,
    )
    if result.returncode:
        raise RuntimeError("restic_failed")
    return result.stdout


def backup_due_targets(settings, current=None):
    """A successful snapshot since local midnight survives restarts; missed nights catch up."""
    if not settings.backup_targets:
        return []
    local = (current or datetime.now().astimezone()).astimezone(ZoneInfo(settings.backup_timezone))
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    due = []
    with connection(settings) as conn:
        for name in settings.backup_targets:
            state = get_state(conn, "backup:" + name, {})
            try:
                saved = datetime.fromisoformat(state.get("at", ""))
                ready = bool(state.get("snapshot")) and saved.tzinfo is not None and saved >= midnight
            except (ValueError, TypeError):
                ready = False
            if not ready:
                due.append(name)
    return due


def create_backups(settings, progress=lambda **kw: None, *, scheduled=False):
    targets = (
        {name: settings.backup_targets[name] for name in backup_due_targets(settings)}
        if scheduled else settings.backup_targets
    )
    if not targets:
        return {"targets": [], "configured": bool(settings.backup_targets)}
    stage, manifest = prepare_snapshot(settings)
    results = []
    for name, cfg in targets.items():
        root = Path(cfg["sync_root"]).expanduser()
        repo = Path(cfg["directory"]).expanduser()
        with connection(settings) as conn:
            previous = get_state(conn, "backup:" + name, {})
        state = {
            "target": name,
            "at": now(),
            "verified_remote": False,
            "delivery": "sync_folder",
            "records": manifest["records"],
        }
        try:
            if not root.is_dir() or not repo.resolve().is_relative_to(root.resolve()):
                raise RuntimeError("sync_folder_unavailable")
            if repo.resolve().is_relative_to(settings.data_dir.resolve()):
                raise RuntimeError("recursive_backup_target")
            if shutil.disk_usage(root).free < int(cfg.get("minimum_free_bytes", 1024**3)):
                raise RuntimeError("destination_low_space")
            password = password_file(cfg["password_ref"])
            repo.mkdir(parents=True, exist_ok=True)
            if not (repo / "config").exists():
                restic(settings, repo, password, "init", "--json")
            raw = restic(
                settings,
                repo,
                password,
                "backup",
                ".",
                "--json",
                "--tag",
                "second-brain",
                "--host",
                "second-brain",
                cwd=stage,
            )
            summary = next(
                (
                    json.loads(line)
                    for line in reversed(raw.splitlines())
                    if line.startswith("{") and json.loads(line).get("message_type") == "summary"
                ),
                {},
            )
            if not summary.get("snapshot_id"):
                raise RuntimeError("snapshot_not_confirmed")
            state.update(
                status="prepared",
                snapshot=summary["snapshot_id"],
                files=summary.get("total_files_processed"),
                bytes_added=summary.get("data_added", 0),
                remote_message="Ожидается подтверждение облачного клиента",
            )
            state["cloud_client"] = {"client_upload_confirmed": False}
            state["client_upload_confirmed"] = False
        except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
            # An unsuccessful attempt is not a replacement for a known-good snapshot.
            state = {
                **(previous or state),
                "status": "error",
                "attempted_at": now(),
                "error_code": str(exc) if isinstance(exc, RuntimeError) else type(exc).__name__,
            }
        with connection(settings) as conn:
            put_state(conn, "backup:" + name, state)
        results.append(state)
        progress(target=name, status=state["status"])
    return {"targets": results, "configured": True}


def backup_status(settings):
    with connection(settings) as conn:
        states = [
            {
                "target": name,
                "configured": True,
                **get_state(
                    conn,
                    "backup:" + name,
                    {"status": "not_started", "verified_remote": False, "delivery": "sync_folder"},
                ),
            }
            for name in settings.backup_targets
        ]
    for state in states:
        if state.get("status") != "prepared" or state["target"] != "icloud":
            continue
        cfg = settings.backup_targets[state["target"]]
        repo = str(Path(cfg["directory"]).expanduser())
        state["cloud_client"] = cached_cloud_status(repo, state.get("snapshot"))
        state["client_upload_confirmed"] = state["cloud_client"].get("client_upload_confirmed", False)
    return {"targets": states, "configured": bool(states)}


def restore_probe(settings, target):
    cfg = settings.backup_targets[target]
    with connection(settings) as conn:
        state = get_state(conn, "backup:" + target, {})
    snapshot = state.get("snapshot")
    if not snapshot:
        raise RuntimeError("snapshot_missing")
    destination = settings.data_dir / "snapshots" / ("restore-" + target + "-" + snapshot[:12])
    destination.mkdir(parents=True, exist_ok=True)
    restic(
        settings,
        Path(cfg["directory"]).expanduser(),
        secret_file(cfg["password_ref"]),
        "restore",
        snapshot,
        "--target",
        str(destination),
        "--verify",
    )
    manifest_path = next(destination.rglob("snapshot.json"))
    manifest = json.loads(manifest_path.read_text())
    db = manifest_path.parent / "catalog/brain.db"
    with sqlite3.connect(db) as conn:
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        count = conn.execute("SELECT count(*) FROM records").fetchone()[0]
    if integrity != "ok" or count != manifest["records"]:
        raise RuntimeError("restore_verification_failed")
    receipt = {
        "at": now(),
        "snapshot": snapshot,
        "records": count,
        "sqlite_integrity": "ok",
        "verified_remote": False,
        "verified_restore": True,
        "path": str(destination),
    }
    with connection(settings) as conn:
        state.update(restore=receipt)
        put_state(conn, "backup:" + target, state)
    return receipt
