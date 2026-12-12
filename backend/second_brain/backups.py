"""Consistent encrypted backups. A sync-folder receipt is never labelled a verified remote upload."""

import json
import os
import secrets
import shutil
import sqlite3
import subprocess
import threading
import time
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

from .credentials import load_secret, secret_file
from .retrieval import MODEL_REVISION, Embeddings, Search
from .store import catalog_version, connection, get_state, now, put_state
from .workspace import EXTRACTOR

_cloud_probes = {}
_cloud_probe_lock = threading.Lock()


def mirror_tree(source, destination, hardlink=False):
    if source.is_symlink() or destination.is_symlink():
        raise RuntimeError("snapshot_directory_is_symlink")
    destination.mkdir(parents=True, exist_ok=True)
    entries = {}
    directories = set()
    for item in source.rglob("*"):
        relative = item.relative_to(source)
        if item.is_symlink() or any(
            p in (".cache", ".git", "__pycache__", "node_modules", ".venv") for p in relative.parts
        ):
            continue
        if not item.is_file() or item.name.endswith((".tmp", ".lock", ".upload", ".incomplete")):
            continue
        entries[relative] = item
        directories.update(relative.parents)
    for existing in sorted(destination.rglob("*"), reverse=True):
        relative = existing.relative_to(destination)
        if existing.is_symlink():
            existing.unlink()
        elif existing.is_dir():
            if relative not in directories:
                existing.rmdir()
        elif relative not in entries:
            existing.unlink()
    for relative, item in entries.items():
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
    if stage.is_symlink() or not stage.resolve().is_relative_to(settings.data_dir.resolve()):
        raise RuntimeError("unsafe_snapshot_stage")
    stage.mkdir(parents=True, exist_ok=True)
    for name in ("archive", "objects", "knowledge", "inbox", "models", "indexes"):
        mirror_tree(settings.data_dir / name, stage / name, hardlink=name in ("archive", "objects", "models"))
    catalog = stage / "catalog"
    if catalog.is_symlink():
        raise RuntimeError("unsafe_snapshot_catalog")
    catalog.mkdir(exist_ok=True)
    temporary = catalog / "brain.preparing.db"
    temporary.unlink(missing_ok=True)
    embedder = Embeddings(settings)
    with connection(settings) as source:
        with sqlite3.connect(temporary) as target:
            source.backup(target)
            count = target.execute("SELECT count(*) FROM records").fetchone()[0]
            schema = catalog_version(target)
            chunks = target.execute("SELECT count(*) FROM chunks").fetchone()[0]
            indexed = indexed_count(target, embedder.key)
    temporary.replace(catalog / "brain.db")
    manifest = {
        "version": 2,
        "prepared_at": now(),
        "records": count,
        "schema_version": schema,
        "extractor_version": EXTRACTOR,
        "model": settings.model,
        "model_revision": MODEL_REVISION,
        "embedding_key": embedder.key,
        "chunks": chunks,
        "indexed": indexed,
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
        cached = _cloud_probes.setdefault(
            key,
            {
                "checked": -1000,
                "result": {"client_upload_confirmed": False},
                "running": False,
            },
        )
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


def restic(settings, repo, password, *arguments, cwd=None, remote_credentials=None):
    executable = shutil.which("restic")
    if not executable:
        raise RuntimeError("restic_not_installed")
    env = {k: v for k, v in os.environ.items() if not k.startswith("RESTIC_")}
    if remote_credentials:
        credentials = load_secret(remote_credentials)
        env["RESTIC_REST_USERNAME"] = credentials["username"]
        env["RESTIC_REST_PASSWORD"] = credentials["password"]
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
                saved = datetime.fromisoformat(state.get("completed_at", state.get("at", "")))
                ready = bool(state.get("snapshot")) and saved.tzinfo is not None and saved >= midnight
            except (ValueError, TypeError):
                ready = False
            if not ready:
                due.append(name)
    return due


def create_backups(settings, progress=lambda **kw: None, *, scheduled=False):
    targets = (
        {name: settings.backup_targets[name] for name in backup_due_targets(settings)}
        if scheduled
        else settings.backup_targets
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
            "started_at": now(),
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
            completed = now()
            state.update(
                status="prepared",
                at=completed,
                completed_at=completed,
                snapshot=summary["snapshot_id"],
                files=summary.get("total_files_processed"),
                bytes_added=summary.get("data_added", 0),
                remote_message="Ожидается подтверждение облачного клиента",
            )
            state["cloud_client"] = {"client_upload_confirmed": False}
            state["client_upload_confirmed"] = False
            if previous.get("last_verified_restore"):
                state["last_verified_restore"] = previous["last_verified_restore"]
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


READY = """FROM chunks c WHERE c.embedding_key=? AND NOT EXISTS (
    SELECT 1 FROM vector_metadata_updates p WHERE p.chunk_id=c.id AND p.embedding_key=c.embedding_key
)"""


def indexed_count(conn, key):
    return conn.execute("SELECT count(*) " + READY, (key,)).fetchone()[0]


def verify_restored_snapshot(root, manifest, settings):
    db = root / "catalog/brain.db"
    if not db.is_file():
        raise RuntimeError("restore_catalog_missing")
    restored = replace(settings, data_dir=root, volume=None, volume_uuid=None)
    model = manifest.get("model")
    if not model and (root / "configuration.json").is_file():
        model = json.loads((root / "configuration.json").read_text()).get("model")
    if model:
        restored.model = model
    embedder = Embeddings(restored, offline=True)
    with sqlite3.connect(db.as_uri() + "?mode=ro", uri=True) as conn:
        version = catalog_version(conn)
        integrity = conn.execute("PRAGMA integrity_check").fetchone()[0]
        count = conn.execute("SELECT count(*) FROM records").fetchone()[0]
        chunks = conn.execute("SELECT count(*) FROM chunks").fetchone()[0]
        if integrity != "ok" or count != manifest["records"]:
            raise RuntimeError("restore_verification_failed")
        for field, expected in (
            ("schema_version", version),
            ("chunks", chunks),
            ("model_revision", MODEL_REVISION),
            ("embedding_key", embedder.key),
        ):
            if field in manifest and manifest[field] != expected:
                raise RuntimeError("restore_manifest_mismatch:" + field)
        expected = {
            chunk: (record, revision)
            for chunk, record, revision in conn.execute(
                "SELECT c.id,c.record_id,c.revision " + READY, (embedder.key,)
            )
        }
        first = conn.execute("SELECT c.text " + READY + " LIMIT 1", (embedder.key,)).fetchone()
    result = {
        "records": count,
        "chunks": chunks,
        "indexed": len(expected),
        "sqlite_integrity": "ok",
        "verified_catalog": True,
        "verified_restore": False,
        "search_check": "index_not_ready",
    }
    if manifest.get("indexed", len(expected)) != len(expected):
        raise RuntimeError("restore_index_count_mismatch")
    if not expected:
        return result
    if not (root / "indexes/vectors").is_dir():
        raise RuntimeError("restore_vector_index_missing")
    search = Search(restored, embedder)
    table = search.vectors().open_table(search.table_name)
    actual = {}
    for batch in table.to_arrow().select(["id", "record_id", "revision"]).to_batches():
        for row in batch.to_pylist():
            if row["id"] in expected:
                if row["id"] in actual:
                    raise RuntimeError("restore_duplicate_vector")
                actual[row["id"]] = (row["record_id"], row["revision"])
    if actual != expected:
        raise RuntimeError("restore_vector_metadata_mismatch")
    vector = embedder.query(first[0][:500])
    hits = table.search(vector).limit(5).to_list()
    if not any(row["id"] in expected for row in hits):
        raise RuntimeError("restore_semantic_probe_failed")
    return {**result, "verified_restore": True, "search_check": "passed"}


def restore_probe(settings, target, *, remote=False, keep=False):
    cfg = settings.backup_targets[target]
    with connection(settings) as conn:
        state = get_state(conn, "backup:" + target, {})
    snapshot = state.get("snapshot")
    if not snapshot:
        raise RuntimeError("snapshot_missing")
    repo = Path(cfg["directory"]).expanduser()
    if remote:
        repo = cfg.get("remote_repository", "")
        url = urlsplit(repo.removeprefix("rest:"))
        if not (
            repo.startswith("rest:https://")
            and url.hostname
            and url.username is None
            and not url.query
            and not url.fragment
        ):
            raise RuntimeError("verified_remote_repository_not_configured")
    snapshots = settings.data_dir / "snapshots"
    snapshots.mkdir(exist_ok=True)
    if snapshots.is_symlink():
        raise RuntimeError("unsafe_restore_directory")
    try:
        with TemporaryDirectory(dir=snapshots, prefix="restore-", delete=not keep) as name:
            destination = Path(name)
            restic(
                settings,
                repo,
                secret_file(cfg["password_ref"]),
                "restore",
                snapshot,
                "--target",
                str(destination),
                "--verify",
                **(
                    {"remote_credentials": cfg["remote_credentials_ref"]}
                    if remote and cfg.get("remote_credentials_ref")
                    else {}
                ),
            )
            manifests = [
                p for p in destination.rglob("snapshot.json") if (p.parent / "catalog/brain.db").is_file()
            ]
            if len(manifests) != 1:
                raise RuntimeError("restore_manifest_missing_or_ambiguous")
            with manifests[0].open() as source:
                manifest = json.load(source)
            verification = verify_restored_snapshot(manifests[0].parent, manifest, settings)
    except Exception as error:
        state["restore_error"] = {
            "at": now(),
            "snapshot": snapshot,
            "remote": remote,
            "code": type(error).__name__,
        }
        with connection(settings) as conn:
            put_state(conn, "backup:" + target, state)
        raise
    receipt = {
        "at": now(),
        "snapshot": snapshot,
        **verification,
        "verified_remote": remote,
        "path": str(destination) if keep else None,
    }
    with connection(settings) as conn:
        state.update(restore=receipt, verified_remote=state.get("verified_remote", False) or remote)
        state.pop("restore_error", None)
        if receipt["verified_restore"]:
            state["last_verified_restore"] = {
                "snapshot": snapshot,
                "at": receipt["at"],
                "verified_restore": True,
            }
        put_state(conn, "backup:" + target, state)
    return receipt


def retention(settings, target, *, apply=False):
    cfg = settings.backup_targets[target]
    root = Path(cfg["sync_root"]).expanduser().resolve()
    repo = Path(cfg["directory"]).expanduser().resolve()
    if not repo.is_relative_to(root) or repo.is_relative_to(settings.data_dir.resolve()):
        raise RuntimeError("unsafe_retention_target")
    if not (repo / "config").is_file():
        raise RuntimeError("backup_repository_missing")
    rules = (
        "--tag",
        "second-brain",
        "--host",
        "second-brain",
        "--keep-daily",
        "14",
        "--keep-weekly",
        "8",
        "--keep-monthly",
        "12",
    )
    password = secret_file(cfg["password_ref"])
    plan = json.loads(restic(settings, repo, password, "forget", *rules, "--dry-run", "--json"))
    if apply:
        with connection(settings) as conn:
            state = get_state(conn, "backup:" + target, {})
        receipt = state.get("restore") or {}
        if (
            not receipt.get("verified_restore")
            or receipt.get("verified_remote")
            or receipt.get("snapshot") != state.get("snapshot")
            or state.get("restore_error")
        ):
            raise RuntimeError("retention_requires_verified_latest_snapshot")
        if any(item.get("id") == state["snapshot"] for group in plan or [] for item in group["remove"] or []):
            raise RuntimeError("retention_would_remove_latest_snapshot")
        restic(settings, repo, password, "forget", *rules, "--prune")
    return {"target": target, "applied": apply, "plan": plan}


def restore_catalog(settings, snapshot, *, apply=False):
    settings.check_storage()
    snapshot = Path(snapshot).expanduser().resolve(strict=True)
    if snapshot.parent != settings.data_dir.resolve() / "snapshots" or not snapshot.name.startswith(
        "pre-update-"
    ):
        raise RuntimeError("expected_pre_update_catalog_snapshot")
    with sqlite3.connect(snapshot.as_uri() + "?mode=ro", uri=True) as source:
        schema = catalog_version(source)
        if source.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("catalog_snapshot_invalid")
        if not apply:
            return {"valid": True, "applied": False, "schema": schema}
        if shutil.which("launchctl"):
            service = subprocess.run(
                ["launchctl", "print", f"gui/{os.getuid()}/com.dmitry.second-brain"],
                capture_output=True,
                timeout=10,
            )
            if service.returncode == 0:
                raise RuntimeError("stop_second_brain_launch_agent_before_restore")
        rollback = snapshot.with_name("before-manual-restore-" + secrets.token_hex(8) + ".db")
        with sqlite3.connect(settings.db_path) as live:
            with sqlite3.connect(rollback) as saved:
                live.backup(saved)
            source.backup(live)
    with connection(settings) as live:
        # A newer vector index may no longer cover the older catalog revision.
        live.execute("UPDATE chunks SET embedding_key=NULL")
    return {"valid": True, "applied": True, "previous_catalog": str(rollback), "reindex_required": True}
