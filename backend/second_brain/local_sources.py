"""Read-only adapters. Client credential/account tables are never copied."""

import json
import os
import re
import sqlite3
import time
import urllib.parse
from pathlib import Path

from .importers import human_text, lines, project_name, text_blocks, timestamp
from .store import connection, digest, get_state, now, put_state, save_record

UNKNOWN_TIME = "1970-01-01T00:00:00Z"


def iso(value):
    if isinstance(value, (int, float)) and value > 10_000_000_000:
        value /= 1000
    return timestamp(value) or UNKNOWN_TIME


def title_from(messages):
    users = [m["text"].strip() for m in messages if m["role"] == "user"]
    return next(
        (t.splitlines()[0][:140] for t in users if len(t) > 12), users[0][:140] if users else "Разговор"
    )


def read_kimi(path):
    messages, prompts = [], []
    for item in lines(path):
        if item.get("type") == "turn.prompt":
            text = text_blocks(item.get("input"))
            if text and human_text(text):
                prompts.append({"role": "user", "text": text, "timestamp": iso(item.get("time"))})
        if item.get("type") == "context.append_message":
            message = item.get("message", {})
        else:
            message = item
        role = message.get("role")
        if role not in ("user", "assistant"):
            continue
        text = text_blocks(message.get("content"))
        if not text or (role == "user" and not human_text(text)):
            continue
        messages.append({"role": role, "text": text, "timestamp": iso(item.get("time"))})
    messages = messages or prompts
    if not any(m["role"] == "user" for m in messages):
        return None
    folder = (
        path.parents[2] if path.parent.name == "main" and path.parent.parent.name == "agents" else path.parent
    )
    metadata = {}
    for name in ("state.json", "kimi.json"):
        f = folder / name
        if f.is_file():
            try:
                metadata.update(json.loads(f.read_text()))
            except (ValueError, TypeError):
                pass
    cwd = metadata.get("work_dir") or metadata.get("cwd") or ""
    identity = folder.name.removeprefix("session_")
    return {
        "source": "kimi",
        "external_id": identity,
        "title": metadata.get("title") or title_from(messages),
        "project": project_name(cwd),
        "updated_at": messages[-1]["timestamp"],
        "location": str(path),
        "messages": messages,
    }


def kimi_records(roots):
    selected = {}
    for root in roots:
        for p in root.rglob("*.jsonl"):
            if p.name not in ("wire.jsonl", "context.jsonl") or p.is_symlink():
                continue
            if any(x.startswith("ctitle-") or x.startswith("agent-") for x in p.parts):
                continue
            if "agents" in p.parts and p.parent.name != "main":
                continue
            folder = p.parents[2] if p.parent.name == "main" else p.parent
            key = folder.name.removeprefix("session_")
            if key not in selected or p.name == "wire.jsonl":
                selected[key] = p
    for path in selected.values():
        yield read_kimi(path)


def opencode_records(path):
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        conn.execute("BEGIN")
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        seen = set()
        for session_table in ("session_v2", "session"):
            if session_table not in tables:
                continue
            for row in conn.execute("SELECT * FROM " + session_table + " WHERE parent_id IS NULL"):
                session = dict(row)
                if session["id"] in seen:
                    continue
                seen.add(session["id"])
                messages, raw_messages = [], []
                if session_table == "session_v2" and "session_message" in tables:
                    for m in conn.execute(
                        "SELECT * FROM session_message WHERE session_id=? ORDER BY seq", (session["id"],)
                    ):
                        data = json.loads(m["data"])
                        role = data.get("role") or m["type"]
                        if role not in ("user", "assistant"):
                            continue
                        text = data.get("text") or text_blocks(data.get("content"))
                        if text:
                            messages.append({"role": role, "text": text, "timestamp": iso(m["time_created"])})
                            raw_messages.append(dict(m))
                elif {"message", "part"} <= tables:
                    for m in conn.execute(
                        "SELECT * FROM message WHERE session_id=? ORDER BY time_created,id", (session["id"],)
                    ):
                        data = json.loads(m["data"])
                        role = data.get("role")
                        if role not in ("user", "assistant"):
                            continue
                        parts = [
                            json.loads(p["data"])
                            for p in conn.execute(
                                "SELECT data FROM part WHERE message_id=? ORDER BY time_created,id",
                                (m["id"],),
                            )
                        ]
                        text = text_blocks(parts)
                        if text:
                            messages.append({"role": role, "text": text, "timestamp": iso(m["time_created"])})
                            raw_messages.append({"message": data, "parts": parts})
                if messages:
                    yield {
                        "source": "opencode",
                        "external_id": session["id"],
                        "title": session.get("title") or title_from(messages),
                        "project": project_name(session.get("directory") or ""),
                        "updated_at": iso(session.get("time_updated")),
                        "messages": messages,
                        "location": str(path) + "#" + session["id"],
                        "raw_messages": raw_messages,
                    }
    finally:
        conn.close()


def cursor_records(path, projects=None):
    conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
    try:
        conn.execute("BEGIN")
        rows = conn.execute("SELECT key,value FROM cursorDiskKV WHERE key LIKE 'composerData:%'").fetchall()
        for key, value in rows:
            if value is None:
                continue
            data = json.loads(value)
            if not isinstance(data, dict) or data.get("isSpecSubagentDone") or data.get("isSpec"):
                continue
            headers = data.get("fullConversationHeadersOnly") or data.get("conversation") or []
            messages = []
            for header in headers:
                bubble = header
                bubble_id = header.get("bubbleId")
                if bubble_id:
                    raw = conn.execute(
                        "SELECT value FROM cursorDiskKV WHERE key=?",
                        (
                            "bubbleId:"
                            + str(data.get("composerId") or key.split(":", 1)[1])
                            + ":"
                            + bubble_id,
                        ),
                    ).fetchone()
                    if raw and raw[0]:
                        bubble = json.loads(raw[0])
                text = bubble.get("text")
                role = {1: "user", 2: "assistant"}.get(bubble.get("type"))
                if role and isinstance(text, str) and text and (role != "user" or human_text(text)):
                    messages.append({"role": role, "text": text, "timestamp": iso(bubble.get("createdAt"))})
            if not messages:
                continue
            # Explicit allowlist: no speculative encryption keys, provider config, reasoning, or auth state.
            yield {
                "source": "cursor",
                "external_id": str(data.get("composerId") or key.split(":", 1)[1]),
                "title": data.get("name") or title_from(messages),
                "project": (projects or {}).get(str(data.get("composerId") or key.split(":", 1)[1]), ""),
                "updated_at": iso(data.get("lastUpdatedAt") or data.get("createdAt")),
                "messages": messages,
                "location": str(path) + "#" + key,
            }
    finally:
        conn.close()


def cursor_workspaces(root):
    projects = {}
    histories = []
    for path in root.glob("*/state.vscdb"):
        workspace = path.parent / "workspace.json"
        name = ""
        if workspace.exists():
            try:
                info = json.loads(workspace.read_text())
                folder = info.get("folder", "")
                parsed = urllib.parse.urlsplit(folder)
                if parsed.scheme == "file":
                    name = project_name(urllib.parse.unquote(parsed.path))
            except (ValueError, TypeError):
                pass
        conn = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)
        try:
            row = conn.execute("SELECT value FROM ItemTable WHERE key='composer.composerData'").fetchone()
            if row and row[0]:
                for composer in json.loads(row[0]).get("allComposers", []):
                    if composer.get("composerId"):
                        projects[composer["composerId"]] = name
            row = conn.execute("SELECT value FROM ItemTable WHERE key='aiService.prompts'").fetchone()
            if row and row[0]:
                histories.append((path, name, json.loads(row[0])))
        except (sqlite3.Error, ValueError, TypeError):
            pass
        finally:
            conn.close()
    return projects, histories


def cursor_prompt_history(histories, settings):
    for path, project, prompts in histories:
        messages = []
        for prompt in prompts:
            text = prompt.get("text") if isinstance(prompt, dict) else ""
            if isinstance(text, str) and text:
                messages.append({"role": "user", "text": text})
        if messages:
            yield {
                "source": "cursor",
                "external_id": "prompt-history:" + path.parent.name,
                "kind": "prompt_history",
                "title": "Сохранённые запросы Cursor" + (" — " + project if project else ""),
                "project": project,
                "updated_at": UNKNOWN_TIME,
                "location": str(path) + "#aiService.prompts",
                "messages": messages,
            }


def obsidian_records(root, settings):
    protected = {"пароли", "passwords", "credentials", "secrets"}
    missing = {}
    with connection(settings) as conn:
        for prior in conn.execute(
            "SELECT id,external_id,location FROM records WHERE source=?", ("obsidian",)
        ):
            if not Path(prior["location"]).exists():
                old = conn.execute(
                    "SELECT text FROM messages WHERE record_id=? AND position=0", (prior["id"],)
                ).fetchone()
                if old:
                    missing[digest(old[0])] = prior["external_id"]
    for path in root.rglob("*.md"):
        relative = path.relative_to(root)
        if path.is_symlink() or any(p.startswith(".") or p.lower() in protected for p in relative.parts):
            continue
        if path.stem.lower() in protected:
            continue
        text = path.read_text(encoding="utf-8")
        if re.search(r"(?im)^second_brain:\s*(exclude|false)\s*$", text[:4000]):
            continue
        title = next(
            (line.lstrip("# ").strip() for line in text.splitlines() if line.startswith("# ")), path.stem
        )
        project = (
            relative.parts[1] if len(relative.parts) > 2 and relative.parts[0] == "03-Проекты" else "Знания"
        )
        identity = str(relative)
        content_hash = digest(text)
        # Rename detection reuses an identity only if its prior path disappeared.
        identity = missing.pop(content_hash, identity)
        yield {
            "source": "obsidian",
            "external_id": identity,
            "kind": "document",
            "title": title,
            "project": project,
            "updated_at": iso(path.stat().st_mtime),
            "location": str(path),
            "messages": [{"role": "document", "text": text}],
        }


def import_extended(settings, source, progress):
    if source == "obsidian":
        return import_obsidian(settings, progress)
    totals = {"scanned": 0, "imported": 0, "unchanged": 0, "errors": 0, "skipped": 0}
    roots = [Path(p).expanduser() for p in settings.roots.get(source, []) if Path(p).expanduser().exists()]
    if source == "cursor":
        projects = {}
        histories = []
        for root in roots:
            if root.is_dir():
                mapped, old = cursor_workspaces(root)
                projects.update(mapped)
                histories.extend(old)
        streams = [cursor_records(root, projects) for root in roots if root.is_file()]
        streams.append(cursor_prompt_history(histories, settings))
    else:
        streams = (
            [kimi_records(roots)]
            if source == "kimi"
            else [
                (
                    opencode_records(root)
                    if source == "opencode"
                    else cursor_records(root)
                    if source == "cursor"
                    else obsidian_records(root, settings)
                )
                for root in roots
            ]
        )
    for stream in streams:
        for record in stream:
            totals["scanned"] += 1
            if not record:
                totals["skipped"] += 1
                continue
            with connection(settings) as conn:
                changed = save_record(settings, conn, record)
            totals["imported" if changed else "unchanged"] += 1
            progress(**totals)
    return totals


def import_obsidian(settings, progress):
    """Commit each file independently; unchanged/cloud-only files never block a pass."""
    protected = {"пароли", "passwords", "credentials", "secrets"}
    totals = dict(scanned=0, imported=0, unchanged=0, errors=0, skipped=0, deferred=0)
    cfg = settings.connections.get("obsidian", {})
    deadline = time.monotonic() + max(1, min(90, int(cfg.get("scan_seconds", 60))))
    limit = max(1, min(2000, int(cfg.get("batch_files", 256))))
    paths = []
    roots = [Path(p).expanduser() for p in settings.roots.get("obsidian", [])]
    for root in roots:
        for directory, folders, names in os.walk(root, followlinks=False):
            folders[:] = sorted(
                n
                for n in folders
                if not n.startswith(".")
                and n.casefold() not in protected
                and not (Path(directory) / n).is_symlink()
            )
            for name in sorted(names):
                path = Path(directory) / name
                if (
                    name.endswith(".md")
                    and not name.startswith(".")
                    and path.stem.casefold() not in protected
                ):
                    paths.append((root, path))
    with connection(settings) as conn:
        signatures = dict(conn.execute("SELECT path,signature FROM imports WHERE path LIKE 'obsidian:%'"))
        cursor = get_state(conn, "obsidian_scan", {}).get("next_path", "")
        missing = {}
        for old in conn.execute("SELECT id,external_id,location FROM records WHERE source='obsidian'"):
            if not Path(old["location"]).exists():
                text = conn.execute(
                    "SELECT text FROM messages WHERE record_id=? AND position=0", (old["id"],)
                ).fetchone()
                if text:
                    missing.setdefault(digest(text[0]), []).append(old["external_id"])
    paths.sort(key=lambda item: str(item[1]))
    offset = next((i for i, (_, p) in enumerate(paths) if str(p) >= cursor), 0) if cursor else 0
    paths = paths[offset:] + paths[:offset]
    changed, pending = 0, 0
    for i, (root, path) in enumerate(paths):
        key = "obsidian:" + str(path)
        try:
            stat = path.stat(follow_symlinks=False)
            if path.is_symlink():
                totals["skipped"] += 1
                continue
            signature = f"obsidian-v2:{stat.st_mtime_ns}:{stat.st_size}"
            if signatures.get(key) == signature:
                totals["scanned"] += 1
                totals["unchanged"] += 1
                continue
            if changed >= limit or time.monotonic() >= deadline:
                pending += 1
                continue
            # Persist the successor before an iCloud read: a hung file cannot starve later notes.
            successor = str(paths[(i + 1) % len(paths)][1])
            with connection(settings) as conn:
                put_state(conn, "obsidian_scan", {"next_path": successor})
            changed += 1
            # macOS marks evicted iCloud files with SF_DATALESS. Reading would hydrate synchronously.
            if getattr(stat, "st_flags", 0) & 0x40000000:
                totals["deferred"] += 1
                continue
            text = path.read_text(encoding="utf-8")
            if path.stat().st_mtime_ns != stat.st_mtime_ns:
                pending += 1
                continue
            relative = path.relative_to(root)
            excluded = re.search(r"(?im)^second_brain:\s*(exclude|false)\s*$", text[:4000])
            with connection(settings) as conn:
                if not excluded:
                    identity = str(relative)
                    identities = missing.get(digest(text), [])
                    if identities:
                        identity = identities.pop()
                    record = {
                        "source": "obsidian",
                        "external_id": identity,
                        "kind": "document",
                        "title": next(
                            (line[2:].strip() for line in text.splitlines() if line.startswith("# ")),
                            path.stem,
                        ),
                        "project": relative.parts[1]
                        if len(relative.parts) > 2 and relative.parts[0] == "03-Проекты"
                        else "Знания",
                        "updated_at": iso(stat.st_mtime),
                        "location": str(path),
                        "messages": [{"role": "document", "text": text}],
                    }
                    saved = save_record(settings, conn, record)
                    totals["imported" if saved else "unchanged"] += 1
                    totals["scanned"] += 1
                else:
                    totals["skipped"] += 1
                conn.execute("INSERT OR REPLACE INTO imports VALUES(?,?,?)", (key, signature, now()))
        except FileNotFoundError:
            totals["skipped"] += 1
        except (OSError, UnicodeError):
            totals["errors"] += 1
        progress(**totals)
    totals["details"] = {
        "backfill_remaining": pending,
        "cloud_files_deferred": totals["deferred"],
        "files": len(paths),
    }
    return totals
