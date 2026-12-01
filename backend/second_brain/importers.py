from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import zipfile
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path

from .store import connection, digest, get_state, now, put_state, save_record

ROLLOUT = re.compile(r"rollout-.*?-([0-9a-f-]{36})(?:_([0-9a-f-]{36}))?\.jsonl(?:\.zst)?$")


def timestamp(value):
    if isinstance(value, (int, float)):
        if value > 10_000_000_000:
            value /= 1000
        return datetime.fromtimestamp(value, timezone.utc).isoformat()
    return str(value or "")


def text_blocks(content):
    if isinstance(content, str):
        return content
    return "\n".join(
        b.get("text", "")
        for b in content or []
        if isinstance(b, dict) and b.get("type") in ("text", "input_text", "output_text")
    )


def human_text(text):
    return text and not text.lstrip().startswith(
        (
            "<environment_context",
            "<permissions",
            "<external_codex",
            "# AGENTS.md instructions",
            "<turn_aborted",
            "<user_instructions",
            "<recommended_plugins",
            "<skills_instructions",
            "<tools>",
            "<environment_details",
            "<system_reminder",
            "<INSTRUCTIONS>",
        )
    )


def lines(path):
    if path.name.endswith(".zst"):
        executable = shutil.which("zstd")
        if not executable:
            raise RuntimeError("Для сжатых сессий требуется zstd")
        result = subprocess.run(
            [executable, "-dcq", "--", str(path)], capture_output=True, check=True, timeout=120
        )
        data = result.stdout.decode("utf-8", errors="replace").splitlines()
    else:
        data = path.read_text(encoding="utf-8", errors="replace").splitlines()
    for line in data:
        try:
            item = json.loads(line)
        except ValueError:
            continue
        if isinstance(item, dict):
            yield item


def codex_history(path, parts, end=None, stack=()):
    if path in stack or len(stack) > 32:
        raise ValueError("Цикл веток разговора")
    items = iter(lines(path))
    first = next(items, {})
    base = first.get("payload", {}).get("history_base")
    if base:
        parent = parts.get(base.get("thread_id"))
        if not parent:
            raise ValueError("Не найдено начало ветки разговора")
        yield from codex_history(parent, parts, base.get("end_ordinal_exclusive"), (*stack, path))
    for item in (first, *items):
        if end is not None and isinstance(item.get("ordinal"), int) and item["ordinal"] >= end:
            break
        yield item


def parse_codex(path, parts):
    meta, messages = {}, []
    for item in codex_history(path, parts):
        p = item.get("payload", {})
        if item.get("type") == "session_meta":
            if not meta:
                meta = p
            if (p.get("thread_source") and p["thread_source"] != "user") or isinstance(p.get("source"), dict):
                return []
        if item.get("type") != "response_item" or p.get("type") != "message":
            continue
        role = p.get("role")
        if role not in ("user", "assistant"):
            continue
        text = text_blocks(p.get("content"))
        if not text or (role == "user" and not human_text(text)):
            continue
        messages.append({"role": role, "text": text, "timestamp": item.get("timestamp")})
    if not any(m["role"] == "user" for m in messages):
        return []
    match = ROLLOUT.match(path.name)
    return [
        {
            "source": "codex",
            "external_id": match[1] if match else meta.get("id", path.stem),
            "title": next(m["text"].splitlines()[0][:140] for m in messages if m["role"] == "user"),
            "project": project_name(meta.get("cwd", "")),
            "location": str(path),
            "updated_at": messages[-1].get("timestamp") or now(),
            "messages": messages,
        }
    ]


@lru_cache(maxsize=2048)
def project_name(cwd):
    if not isinstance(cwd, str):
        return ""
    path = Path(cwd)
    # Every worktree of the same repository resolves to the same common Git directory.
    if cwd and path.is_dir():
        try:
            r = subprocess.run(
                ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"],
                capture_output=True,
                text=True,
                timeout=3,
            )
        except (OSError, subprocess.SubprocessError):
            return path.name
        if r.returncode == 0:
            return Path(r.stdout.strip()).parent.name
    return path.name if cwd else ""


def parse_claude(path):
    messages, seen, cwd, session = [], set(), "", path.stem
    for item in lines(path):
        if (
            item.get("isSidechain")
            or item.get("parent_tool_use_id")
            or item.get("type") not in ("user", "assistant")
        ):
            continue
        uid = item.get("uuid")
        if uid and uid in seen:
            continue
        seen.add(uid)
        msg = item.get("message", {})
        role = msg.get("role", item["type"])
        text = text_blocks(msg.get("content"))
        if text and (role != "user" or human_text(text)):
            messages.append(
                {
                    "role": role,
                    "text": text,
                    "timestamp": timestamp(item.get("timestamp") or item.get("_audit_timestamp")),
                }
            )
        cwd = item.get("cwd", cwd)
        session = item.get("sessionId") or item.get("session_id") or session
    if not messages:
        return []
    return [
        {
            "source": "claude",
            "external_id": session,
            "title": messages[0]["text"].splitlines()[0][:140],
            "project": project_name(cwd),
            "location": str(path),
            "updated_at": messages[-1]["timestamp"] or now(),
            "messages": messages,
        }
    ]


def parse_export(data, location, settings=None):
    if isinstance(data, dict) and (
        isinstance(data.get("chats"), dict)
        or any(
            isinstance(m, dict) and ("date_unixtime" in m or "from_id" in m) for m in data.get("messages", [])
        )
    ):
        from .telegram_source import parse_telegram

        return parse_telegram(data, location, settings)
    # ChatGPT export uses current_node/parent to keep only the selected branch.
    conversations = data if isinstance(data, list) else [data]
    result = []
    for conv in conversations:
        messages = []
        mapping = conv.get("mapping")
        if mapping:
            node, visited, chain = conv.get("current_node"), set(), []
            if not node:
                children = {n.get("parent") for n in mapping.values()}
                leaves = [k for k in mapping if k not in children]
                node = max(leaves, key=lambda k: (mapping[k].get("message") or {}).get("create_time") or 0)
            while node in mapping and node not in visited:
                visited.add(node)
                chain.append(mapping[node])
                node = mapping[node].get("parent")
            for n in reversed(chain):
                msg = n.get("message") or {}
                role = msg.get("author", {}).get("role")
                parts = msg.get("content", {}).get("parts") or []
                text = "\n".join(p for p in parts if isinstance(p, str))
                if role in ("user", "assistant") and text:
                    messages.append(
                        {"role": role, "text": text, "timestamp": timestamp(msg.get("create_time"))}
                    )
        else:
            # Portable interchange and Claude web exports.
            for msg in conv.get("messages", conv.get("chat_messages", [])):
                role = {"human": "user"}.get(msg.get("sender"), msg.get("role", msg.get("sender")))
                text = msg.get("text") or text_blocks(msg.get("content"))
                if role in ("user", "assistant") and text:
                    messages.append(
                        {
                            "role": role,
                            "text": text,
                            "timestamp": timestamp(msg.get("timestamp", msg.get("created_at"))),
                        }
                    )
        if not messages:
            continue
        source = "chatgpt" if mapping else "export"
        identity = str(
            conv.get("id")
            or conv.get("uuid")
            or conv.get("external_id")
            or hashlib.sha256((source + messages[0]["text"]).encode()).hexdigest()
        )
        result.append(
            {
                "source": source,
                "external_id": identity,
                "title": conv.get("title") or conv.get("name") or messages[0]["text"][:140],
                "project": conv.get("project", ""),
                "location": str(location),
                "updated_at": timestamp(conv.get("update_time")) or messages[-1]["timestamp"] or now(),
                "messages": messages,
            }
        )
    return result


def parse_inbox(path, settings=None):
    if path.suffix == ".zip":
        with zipfile.ZipFile(path) as z:
            info = next((x for x in z.infolist() if x.filename == "conversations.json"), None)
            if not info or info.file_size > 100 * 1024 * 1024:
                raise ValueError("ZIP должен содержать conversations.json не более 100 МиБ")
            # Read just this member, never extract archive paths to disk.
            return parse_export(json.loads(z.read(info)), path, settings)
    return parse_export(json.loads(path.read_text(encoding="utf-8")), path, settings)


def _import_file_sources(settings, source="all", progress=lambda **kw: None):
    settings.check_storage()
    totals = {"scanned": 0, "imported": 0, "unchanged": 0, "errors": 0, "skipped": 0}
    selected = ["codex", "claude", "inbox"] if source == "all" else [source]
    for kind in selected:
        roots = (
            [settings.data_dir / "inbox"]
            if kind == "inbox"
            else [Path(p).expanduser() for p in settings.roots.get(kind, [])]
        )
        paths = sorted(
            {
                p
                for root in roots
                if root.is_dir()
                for p in root.rglob("*")
                if p.is_file()
                and not p.is_symlink()
                and (p.suffix in ((".json", ".zip") if kind == "inbox" else (".jsonl", ".zst")))
                and "subagents" not in p.parts
            }
        )
        parts, newest, families = {}, {}, {}
        if kind == "claude":
            canonical = []
            for candidate in paths:
                if candidate.name == "audit.jsonl":
                    continue
                try:
                    with candidate.open() as handle:
                        header = json.loads(handle.readline())
                    if not header.get("isSidechain"):
                        canonical.append(candidate)
                except (OSError, ValueError):
                    pass
            selected = []
            for p in paths:
                if p.name == "audit.jsonl":
                    # Desktop audit IDs differ from SDK IDs. Prefer its canonical transcript
                    # within the same local session directory, not an unrelated ID match.
                    if any(candidate.is_relative_to(p.parent) for candidate in canonical):
                        continue
                selected.append(p)
            paths = selected
        if kind == "codex":
            for p in paths:
                match = ROLLOUT.match(p.name)
                if match:
                    try:
                        stat = p.stat()
                    except FileNotFoundError:
                        continue
                    parts[match[2] or match[1]] = p
                    families.setdefault(match[1], []).append(f"{p}:{stat.st_mtime_ns}:{stat.st_size}")
                    if match[1] not in newest or p.name > newest[match[1]].name:
                        newest[match[1]] = p
            paths = list(newest.values())
        family_hashes = {key: digest("|".join(sorted(values))) for key, values in families.items()}
        for path in paths:
            totals["scanned"] += 1
            try:
                stat = path.stat()
                signature = f"parser-v3:{stat.st_mtime_ns}:{stat.st_size}"
                # Only this conversation's branches invalidate it, not every active chat on disk.
                if kind == "codex":
                    signature += ":" + family_hashes[ROLLOUT.match(path.name)[1]]
                with connection(settings) as conn:
                    prior = conn.execute(
                        "SELECT signature FROM imports WHERE path=?", (str(path),)
                    ).fetchone()
                    if prior and prior[0] == signature:
                        totals["unchanged"] += 1
                        continue
                    records = (
                        parse_codex(path, parts)
                        if kind == "codex"
                        else parse_claude(path)
                        if kind == "claude"
                        else parse_inbox(path, settings)
                    )
                    if path.stat().st_mtime_ns != stat.st_mtime_ns:
                        totals["skipped"] += 1
                        continue
                    if records:
                        with path.open("rb") as handle:
                            raw_hash = hashlib.file_digest(handle, "sha256").hexdigest()
                        raw = settings.data_dir / "objects/raw" / raw_hash[:2] / (raw_hash + path.suffix)
                        raw.parent.mkdir(parents=True, exist_ok=True)
                        if not raw.exists():
                            shutil.copyfile(path, raw)
                        for record in records:
                            if record["source"] == "telegram":
                                record["raw_export_object"] = str(raw.relative_to(settings.data_dir))
                            totals["imported"] += save_record(settings, conn, record)
                            totals["deferred"] = totals.get("deferred", 0) + record.get(
                                "deferred_attachments", 0
                            )
                    conn.execute(
                        "INSERT OR REPLACE INTO imports VALUES(?,?,?)", (str(path), signature, now())
                    )
            except FileNotFoundError:
                totals["skipped"] += 1  # Codex can compress/move a journal during import; retry next pass.
            except Exception as exc:
                totals["errors"] += 1
                # Do not log message contents, token-bearing URLs, or exception text.
                totals["error_code"] = getattr(exc, "code", type(exc).__name__)
                progress(error=type(exc).__name__)
            progress(**totals)
    with connection(settings) as conn:
        put_state(conn, "last_import", {**totals, "at": now()})
    return totals


def import_sources(settings, source="all", progress=lambda **kw: None):
    from .local_sources import import_extended
    from .remote_sources import import_remote
    from .sources import SOURCES, configured

    if source != "all" and source not in SOURCES:
        raise ValueError("Unknown source")
    totals = {"scanned": 0, "imported": 0, "unchanged": 0, "errors": 0, "skipped": 0, "deferred": 0}
    selected = list(SOURCES) if source == "all" else [source]
    for key in selected:
        if not configured(settings, key):
            continue
        with connection(settings) as conn:
            previous = get_state(conn, "source:" + key, {})
        try:
            if key in ("codex", "claude", "inbox"):
                result = _import_file_sources(settings, key, progress)
            elif key in ("kimi", "cursor", "opencode", "obsidian"):
                result = import_extended(settings, key, progress)
            else:
                result = import_remote(settings, key, progress)
            status = (
                ("partial" if result.get("scanned", 0) else "error")
                if result.get("errors")
                else "partial"
                if result.get("deferred")
                else "backfilling"
                if result.get("details", {}).get("backfill_remaining")
                or result.get("details", {}).get("mailboxes_pending")
                else "ok"
            )
            state = {
                **result,
                "status": status,
                "at": now(),
                "last_success": now()
                if result.get("scanned", 0) or not result.get("errors")
                else previous.get("last_success"),
                "error_code": result.get("error_code"),
            }
        except Exception as exc:
            result = {"errors": 1}
            state = {
                "status": "error",
                "at": now(),
                "last_success": previous.get("last_success"),
                "error_code": getattr(exc, "code", type(exc).__name__),
                "errors": 1,
            }
        with connection(settings) as conn:
            put_state(conn, "source:" + key, state)
        for name in totals:
            totals[name] += result.get(name, 0)
        progress(source=key, **totals)
    with connection(settings) as conn:
        put_state(conn, "last_import", {**totals, "at": now()})
    return totals
