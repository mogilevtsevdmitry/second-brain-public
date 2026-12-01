"""Telegram Desktop JSON, without borrowing client credentials or opening a new session."""

from pathlib import Path


def rich_text(value):
    if isinstance(value, str):
        return value
    if isinstance(value, list):
        return "".join(rich_text(part) for part in value)
    if isinstance(value, dict):
        text = str(value.get("text", ""))
        return text + (
            " (" + value["href"] + ")" if value.get("type") == "text_link" and value.get("href") else ""
        )
    return ""


def parse_telegram(data, location, settings=None):
    from .importers import timestamp
    from .mail_sources import store_object

    account = str(data.get("personal_information", {}).get("user_id") or "personal")
    chats = data.get("chats", {}).get("list", []) if isinstance(data.get("chats"), dict) else [data]
    result = []
    for chat in chats:
        if chat.get("id") is None:
            continue
        messages = []
        attachments = []
        missing = 0
        for message in chat.get("messages", []):
            if message.get("type") not in (None, "message"):
                continue
            text = rich_text(message.get("text"))
            for key in ("photo", "file"):
                name = message.get(key)
                if not isinstance(name, str) or name.startswith("("):
                    continue
                text += "\n[Вложение: " + Path(name).name + "]"
                entry = {"name": Path(name).name, "message_id": message.get("id")}
                if settings is not None:
                    root = Path(location).resolve().parent
                    path = (root / name).resolve()
                    if (
                        path.is_relative_to(root)
                        and path.is_file()
                        and path.stat().st_size <= 100 * 1024 * 1024
                    ):
                        suffix = path.suffix if len(path.suffix) < 12 else ".bin"
                        entry["object"] = store_object(settings, path.read_bytes(), "telegram", suffix)
                    else:
                        missing += 1
                attachments.append(entry)
            if not text.strip():
                continue
            author = str(message.get("from") or message.get("actor") or "Участник")
            unix = message.get("date_unixtime")
            when = (
                timestamp(int(unix))
                if str(unix or "").isdigit()
                else str(message.get("date") or "1970-01-01T00:00:00Z")
            )
            messages.append(
                {
                    "role": "participant",
                    "text": author + ":\n" + text,
                    "timestamp": when,
                    "message_id": message.get("id"),
                    "sender_id": message.get("from_id"),
                }
            )
        if messages:
            result.append(
                {
                    "source": "telegram",
                    "external_id": account + ":" + str(chat["id"]),
                    "title": str(chat.get("name") or "Telegram"),
                    "project": "Telegram",
                    "kind": "conversation",
                    "telegram_chat_type": chat.get("type"),
                    "updated_at": messages[-1]["timestamp"],
                    "location": str(location) + "#" + str(chat["id"]),
                    "messages": messages,
                    "attachments": attachments,
                    "deferred_attachments": missing,
                }
            )
    return result


GROUP_TYPES = {
    "private_group",
    "public_group",
    "private_supergroup",
    "public_supergroup",
    "private_channel",
    "public_channel",
}


def merge_group_export(settings, conn, incoming):
    """Telegram group exports may contain only a date range; absence is never a deletion."""
    import json

    from .mail_sources import store_object
    from .remote_sources import SourceError
    from .store import digest

    kind = incoming.get("telegram_chat_type")
    if kind not in GROUP_TYPES:
        return incoming
    rid = digest("telegram:" + incoming["external_id"])[:24]
    previous = conn.execute("SELECT revision FROM records WHERE id=?", (rid,)).fetchone()
    if not previous:
        return incoming
    archive = settings.data_dir / "archive/telegram" / rid / (previous["revision"] + ".json")
    old = json.loads(archive.read_text())
    if digest(json.dumps(old, ensure_ascii=False, sort_keys=True)) != previous["revision"]:
        raise SourceError("archive_integrity")
    if incoming == old:
        return incoming
    old_kind = old.get("telegram_chat_type")
    sources = set(old.get("telegram_sources", []))
    if old.get("raw_export_object"):
        sources.add(old["raw_export_object"])
    if not old_kind:
        original = Path(old["location"].split("#", 1)[0]).resolve()
        roots = [
            settings.data_dir / "inbox",
            *[Path(p).expanduser() for p in settings.roots.get("inbox", [])],
        ]
        if (
            not any(original.is_relative_to(root.resolve()) for root in roots)
            or not original.is_file()
            or original.stat().st_size > 100 * 1024 * 1024
        ):
            raise SourceError("telegram_export_scope_unverified")
        raw = original.read_bytes()
        data = json.loads(raw)
        chats = data.get("chats", {}).get("list", []) if isinstance(data.get("chats"), dict) else [data]
        chat_id = incoming["external_id"].rsplit(":", 1)[-1]
        old_chat = next((chat for chat in chats if str(chat.get("id")) == chat_id), {})
        old_kind = old_chat.get("type")
        if old_kind == kind:
            # Bind the mutable source path to the archived conversation, not just a peer number.
            parsed = parse_telegram(data, str(original))
            source_chat = next((chat for chat in parsed if chat["external_id"] == old["external_id"]), None)
            old_messages = {str(m.get("message_id")): m["text"] for m in old["messages"]}
            matches = (
                sum(old_messages.get(str(m.get("message_id"))) == m["text"] for m in source_chat["messages"])
                if source_chat
                else 0
            )
            if matches < min(2, len(old["messages"])):
                raise SourceError("telegram_export_scope_unverified")
            sources.add(store_object(settings, raw, "raw", ".json"))
    if old_kind != kind:
        raise SourceError("telegram_export_scope_unverified")

    metadata = {
        "location",
        "raw_export_object",
        "telegram_inputs",
        "telegram_sources",
        "telegram_base_revision",
        "telegram_chat_type",
        "telegram_conflicts",
    }

    def fingerprint(record):
        return digest(
            json.dumps(
                {k: v for k, v in record.items() if k not in metadata}, ensure_ascii=False, sort_keys=True
            )
        )

    old_inputs = old.get("telegram_inputs", [fingerprint(old)])
    current_input = fingerprint(incoming)
    if current_input in old_inputs and old.get("telegram_inputs"):
        return old
    if any(m.get("message_id") is None for m in [*old["messages"], *incoming["messages"]]):
        raise SourceError("telegram_export_scope_unverified")

    def message_hash(message):
        return message.get("telegram_variant_hash") or digest(
            json.dumps(
                {k: message.get(k) for k in ["role", "text", "timestamp", "sender_id"]},
                ensure_ascii=False,
                sort_keys=True,
            )
        )

    messages = [dict(m) for m in old["messages"]]
    by_id = {}
    for message in messages:
        identity = str(message.get("original_message_id", message["message_id"]))
        by_id.setdefault(identity, []).append(message)
    conflicts = list(old.get("telegram_conflicts", []))
    for message in incoming["messages"]:
        identity = str(message["message_id"])
        prior = by_id.get(identity, [])
        version = message_hash(message)
        if any(message_hash(m) == version for m in prior):
            continue
        added = dict(message)
        if prior:
            # No export-time ordering is assumed. Preserve both versions and make ambiguity visible.
            added.update(
                original_message_id=message["message_id"],
                telegram_variant_hash=version,
                message_id=identity + ":variant:" + version[:12],
                text="[Расхождение версий сообщения "
                + identity
                + "; актуальность требует проверки]\n"
                + message["text"],
            )
            if identity not in conflicts:
                conflicts.append(identity)
        messages.append(added)
        by_id.setdefault(identity, []).append(added)

    def ordering(message):
        identity = str(message.get("original_message_id", message["message_id"]))
        return (
            message.get("timestamp") or "",
            0 if identity.isdigit() else 1,
            int(identity) if identity.isdigit() else identity,
            bool(message.get("telegram_variant_hash")),
        )

    messages.sort(key=ordering)
    attachments = {}
    for item in [*old.get("attachments", []), *incoming.get("attachments", [])]:
        key = (str(item.get("message_id")), item.get("name", ""))
        attachments[key] = {**attachments.get(key, {}), **item}
    result = {**old, **incoming}
    if incoming.get("updated_at", "") < old.get("updated_at", ""):
        for key in ["title", "location"]:
            result[key] = old[key]
    if incoming.get("raw_export_object"):
        sources.add(incoming["raw_export_object"])
    result.update(
        messages=messages,
        attachments=list(attachments.values()),
        updated_at=max(old.get("updated_at", ""), incoming.get("updated_at", "")),
        deferred_attachments=sum(not item.get("object") for item in attachments.values()),
        telegram_inputs=sorted(set([*old_inputs, current_input])),
        telegram_sources=sorted(sources),
        telegram_base_revision=old.get("telegram_base_revision", previous["revision"]),
        telegram_conflicts=sorted(conflicts),
    )
    return result
