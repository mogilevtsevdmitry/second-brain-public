"""Independent local health checks for the installed app and its project MCP."""

import asyncio
import json
import math
import os
import plistlib
import shutil
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from tempfile import NamedTemporaryFile
from time import perf_counter

import httpx

from .metrics import latency_report, measured_timeout
from .store import now

LABEL = "com.dmitry.second-brain.health"


def write_private(path, data):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as out:
        temporary = Path(out.name)
        try:
            json.dump(data, out, ensure_ascii=False, indent=2)
            out.close()
            temporary.replace(path)
        finally:
            temporary.unlink(missing_ok=True)


def age_seconds(value, current):
    try:
        return (current - datetime.fromisoformat(value)).total_seconds()
    except (ValueError, TypeError):
        return float("inf")


def findings(status, sources, backups, previous, current):
    issues, progress = [], {}
    outstanding = max(0, status["chunks"] - status["indexed"])
    queues = {"index": outstanding}
    for source in sources:
        if source["configured"]:
            details = source.get("details", {})
            queues["source:" + source["source"]] = sum(
                max(0, int(details.get(key, 0) or 0)) for key in ("backfill_remaining", "mailboxes_pending")
            )
            if source.get("status") == "error" and age_seconds(source.get("last_success"), current) > 86400:
                issues.append("import_failed:" + source["source"])
    for key, pending in queues.items():
        old = previous.get(key, {})
        since = old.get("since") if pending and old.get("pending") == pending else current.isoformat()
        progress[key] = {"pending": pending, "since": since}
        if pending and age_seconds(since, current) > 6 * 3600:
            issues.append("stalled:" + key)
    for target in backups:
        name = target["target"]
        if age_seconds(target.get("completed_at", target.get("at")), current) > 48 * 3600:
            issues.append("backup_stale:" + name)
        if target.get("status") == "error":
            issues.append("backup_failed:" + name)
        if target.get("restore_error"):
            issues.append("restore_failed:" + name)
        restore = target.get("last_verified_restore") or target.get("restore") or {}
        if not restore.get("verified_restore") or age_seconds(restore.get("at"), current) > 14 * 86400:
            issues.append("restore_stale:" + name)
    return issues, progress


async def run_probes(cases, settings, port):
    from .workspace_mcp import build_server

    results = []
    for index, case in enumerate(cases, 1):
        start = perf_counter()
        mode = case.get("mode", "hybrid")
        state = "passed"
        limit_ms = (measured_timeout(settings, mode) + 5) * 1000
        try:
            server = build_server(case["project"], port, measure=True)
            response = await server.call_tool(
                "search_memory", {"query": case["query"], "mode": mode, "limit": 3}
            )
            data = response.structured_content or json.loads(response.content[0].text)
            if response.is_error or (mode == "hybrid" and data.get("semantic_status") != "ready"):
                state = "search_unavailable"
            elif not any(
                row["record_id"] == case["record_id"]
                and ("position" not in case or row["position"] == case["position"])
                for row in data["results"]
            ):
                state = "expected_result_missing"
        except Exception:
            state = "search_failed"
        elapsed = round((perf_counter() - start) * 1000)
        if state == "passed" and elapsed > limit_ms:
            state = "search_slow"
        results.append({"case": index, "state": state, "ms": elapsed})
    return results


def read_json(path, default):
    try:
        return json.loads(path.read_text())
    except (OSError, ValueError):
        return default


def check(settings, port, notify=False):
    local = Path.home() / ".local/share/second-brain"
    report_path = local / "logs/health.json"
    previous = read_json(report_path, {})
    report = {
        "at": now(),
        "issues": [],
        "progress": previous.get("progress", {}),
        "backups": {},
        "probes": [],
        "latency": {},
    }
    with httpx.Client(base_url=f"http://127.0.0.1:{port}/api", trust_env=False, timeout=180) as client:
        try:
            client.get("/storage", timeout=8).raise_for_status()
            status, sources, backups = [
                client.get(path).raise_for_status().json() for path in ("/status", "/sources", "/backups")
            ]
        except httpx.HTTPError as error:
            report["issues"].append(
                "storage_unavailable"
                if (settings.volume is not None and not settings.volume.is_mount())
                or (getattr(error, "response", None) is not None and error.response.status_code == 503)
                else "app_unavailable_or_slow"
            )
        else:
            report["issues"], report["progress"] = findings(
                status, sources["sources"], backups["targets"], report["progress"], datetime.now(timezone.utc)
            )
            for target, cfg in settings.backup_targets.items():
                root = Path(cfg["sync_root"]).expanduser().resolve()
                repo = Path(cfg["directory"]).expanduser().resolve()
                try:
                    if not repo.is_relative_to(root):
                        raise OSError("Backup directory outside configured root")
                    size = shutil.disk_usage(root).free
                    row = {"free_bytes": size}
                    report["backups"][target] = row
                    if size < int(cfg.get("minimum_free_bytes", 1024**3)):
                        report["issues"].append("free_space_low:" + target)
                    if not repo.is_dir():
                        raise OSError("Backup directory unavailable")
                    result = subprocess.run(
                        ["du", "-sk", str(repo)], capture_output=True, text=True, timeout=12, check=True
                    )
                    row["repo_bytes"] = int(result.stdout.split()[0]) * 1024
                    if cfg.get("max_repo_bytes") and row["repo_bytes"] > int(cfg["max_repo_bytes"]):
                        report["issues"].append("repository_large:" + target)
                except (OSError, ValueError, subprocess.SubprocessError):
                    report["issues"].append("backup_directory_probe_failed:" + target)
            cases = read_json(Path.home() / ".config/second-brain/health-probes.json", [])
            if isinstance(cases, list) and 3 <= len(cases) <= 5:
                report["probes"] = asyncio.run(run_probes(cases, settings, port))
                report["issues"].extend(
                    f"{probe['state']}:{probe['case']}"
                    for probe in report["probes"]
                    if probe["state"] != "passed"
                )
                timings = sorted(probe["ms"] for probe in report["probes"])
                report["probe_p95_ms"] = timings[math.ceil(0.95 * len(timings)) - 1]
            else:
                report["issues"].append("search_probes_not_configured")
            try:
                for channel in ("api-search", "api-memory", "mcp"):
                    report["latency"][channel] = {
                        m: latency_report(settings, channel, m) for m in ("lexical", "hybrid")
                    }
            except (OSError, RuntimeError):
                report["issues"].append("metrics_unavailable")
    write_private(report_path, report)
    new = sorted(set(report["issues"]) - set(previous.get("issues", [])))
    if notify and new and shutil.which("osascript"):
        subprocess.run(
            [
                "osascript",
                "-e",
                "on run argv",
                "-e",
                'display notification (item 1 of argv) with title "Second Brain"',
                "-e",
                "end run",
                "--",
                ", ".join(new),
            ],
            timeout=15,
            check=False,
            capture_output=True,
        )
    return report


def install_monitor(port):
    home = Path.home()
    local = home / ".local/share/second-brain"
    binary = local / "app/.venv/bin/second-brain"
    if not binary.is_file():
        raise RuntimeError("installed_second_brain_required")
    plist = home / "Library/LaunchAgents" / f"{LABEL}.plist"
    domain = f"gui/{os.getuid()}"
    if plist.exists():
        existing = plistlib.loads(plist.read_bytes())
        if existing["ProgramArguments"] != [str(binary), "watch", "--port", str(port), "--notify"]:
            raise RuntimeError("health_launch_agent_has_other_configuration")
    else:
        plist.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "Label": LABEL,
            "RunAtLoad": True,
            "StartInterval": 3600,
            "ProgramArguments": [str(binary), "watch", "--port", str(port), "--notify"],
            "EnvironmentVariables": {
                "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin"
            },
        }
        with plist.open("xb") as out:
            os.fchmod(out.fileno(), 0o600)
            plistlib.dump(payload, out)
    active = subprocess.run(["launchctl", "print", f"{domain}/{LABEL}"], capture_output=True).returncode == 0
    if not active:
        subprocess.run(["launchctl", "bootstrap", domain, str(plist)], check=True)
    return {"installed": True, "interval": 3600, "label": LABEL}
