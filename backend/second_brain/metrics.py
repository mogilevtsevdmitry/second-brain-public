"""Bounded local diagnostics with no search text."""

import fcntl
import json
import math
import os
from time import perf_counter

from .store import now


def append_event(path, event, max_bytes=1024**2):
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    with path.with_suffix(".lock").open("a") as lock:
        lock_path = path.with_suffix(".lock")
        lock_path.chmod(0o600)
        fcntl.flock(lock, fcntl.LOCK_EX)
        if path.is_file() and path.stat().st_size >= max_bytes:
            path.replace(path.with_suffix(".1.jsonl"))
        with os.fdopen(os.open(path, os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600), "a") as out:
            os.fchmod(out.fileno(), 0o600)
            out.write(json.dumps({"at": now(), **event}, ensure_ascii=False) + "\n")


def search_event(settings, channel, mode, start, *, found=0, shown=0, success=False):
    try:
        settings.check_storage()
        append_event(
            settings.data_dir / "operations/search-metrics.jsonl",
            {
                "channel": channel,
                "mode": mode,
                "ms": round((perf_counter() - start) * 1000, 1),
                "found": found,
                "shown": shown,
                "success": success,
            },
        )
    except (OSError, RuntimeError):
        pass  # Search remains available when diagnostic storage is unavailable.


def latency_report(settings, channel, mode):
    settings.check_storage()
    path = settings.data_dir / "operations/search-metrics.jsonl"
    values = []
    if path.is_file():
        with path.open("rb") as stream:
            stream.seek(max(0, path.stat().st_size - 128 * 1024))
            for line in stream:
                try:
                    item = json.loads(line)
                    if item["success"] and item["channel"] == channel and item["mode"] == mode:
                        values.append(float(item["ms"]))
                except (ValueError, KeyError, TypeError):
                    continue
    timings = sorted(values[-100:])
    return {
        "samples": len(timings),
        "p95_ms": timings[math.ceil(0.95 * len(timings)) - 1] if timings else None,
    }


def measured_timeout(settings, mode):
    try:
        report = latency_report(settings, "api-memory", mode)
        if report["samples"] >= 20:
            # Keep the startup allowance while slow observations can raise the budget.
            return min(120, max(30, math.ceil(report["p95_ms"] / 1000 * 2)))
    except (OSError, RuntimeError):
        pass
    return 30
