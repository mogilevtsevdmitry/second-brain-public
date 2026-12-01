"""Bound filesystem/provider waits so a protected source cannot stall all scheduled work."""

import multiprocessing
import queue
import time

from .store import connection, get_state, now, put_state


def _import_child(settings, source, events):
    from .importers import import_sources

    try:
        result = import_sources(settings, source, lambda **value: events.put({"progress": value}))
        events.put({"result": result})
    except BaseException as exc:
        events.put({"failure": getattr(exc, "code", type(exc).__name__)})


def isolated_import(settings, source="all", progress=lambda **kw: None, timeout=None):
    from .sources import SOURCES, configured

    selected = list(SOURCES) if source == "all" else [source]
    totals = {"scanned": 0, "imported": 0, "unchanged": 0, "errors": 0, "skipped": 0, "deferred": 0}
    context = multiprocessing.get_context("spawn")
    for key in selected:
        if not configured(settings, key):
            continue
        with connection(settings) as conn:
            prior = get_state(conn, "source:" + key, {})
        progress(source=key, **totals)
        events = context.Queue()
        process = context.Process(target=_import_child, args=(settings, key, events))
        budget = (
            timeout
            if timeout is not None
            else int(settings.connections.get(key, {}).get("time_budget_seconds", 120))
        )
        process.start()
        deadline = time.monotonic() + budget
        result = None
        failure = None
        last = {}
        while process.is_alive() or not events.empty():
            try:
                event = events.get(timeout=0.15)
                if "result" in event:
                    result = event["result"]
                elif "failure" in event:
                    failure = event["failure"]
                elif "progress" in event:
                    last = event["progress"]
                    current = {k: totals[k] + int(last.get(k, 0)) for k in totals}
                    progress(source=key, **current)
            except queue.Empty:
                pass
            if time.monotonic() > deadline and process.is_alive():
                process.terminate()
                process.join(3)
                if process.is_alive():
                    process.kill()
                    process.join(3)
                failure = "source_timeout"
                break
        process.join(3)
        events.close()
        if result is None:
            result = {k: int(last.get(k, 0)) for k in totals}
            result["errors"] = max(1, result["errors"])
            with connection(settings) as conn:
                put_state(
                    conn,
                    "source:" + key,
                    {
                        "status": "error",
                        "at": now(),
                        "last_success": prior.get("last_success"),
                        "error_code": failure or "worker_interrupted",
                        "details": prior.get("details", {}),
                        **result,
                    },
                )
        for name in totals:
            totals[name] += result.get(name, 0)
    with connection(settings) as conn:
        put_state(conn, "last_import", {**totals, "at": now()})
    return totals
