import email
import hashlib
import imaplib
import json
import re
import time
from datetime import timezone
from email import policy
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from pathlib import Path

from .credentials import mail_credentials
from .remote_sources import SourceError
from .store import connection, digest, get_state, put_state, save_record


class PlainHTML(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.parts = []
        self.hidden = 0

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self.hidden += 1
        elif tag in ("br", "p", "div", "li"):
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style"):
            self.hidden = max(0, self.hidden - 1)

    def handle_data(self, data):
        if not self.hidden:
            self.parts.append(data)


def store_object(settings, raw, directory, suffix):
    key = hashlib.sha256(raw).hexdigest()
    path = settings.data_dir / "objects" / directory / key[:2] / (key + suffix)
    path.parent.mkdir(parents=True, exist_ok=True)
    if not path.exists():
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_bytes(raw)
        temp.replace(path)
    return str(path.relative_to(settings.data_dir))


def parse_mail(raw, settings):
    message = email.message_from_bytes(raw, policy=policy.default)
    message_id = str(message.get("Message-ID") or "").strip() or digest(raw.decode("utf-8", errors="replace"))
    refs = re.findall(r"<[^>]+>", str(message.get("References") or message.get("In-Reply-To") or ""))
    root = refs[0] if refs else message_id
    try:
        dt = parsedate_to_datetime(str(message.get("Date")))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        when = dt.astimezone(timezone.utc).isoformat()
    except (ValueError, TypeError, OverflowError):
        when = "1970-01-01T00:00:00Z"
    body = message.get_body(preferencelist=("plain", "html")) if message.is_multipart() else message
    text = ""
    if body is not None:
        try:
            text = body.get_content()
        except (LookupError, UnicodeError):
            text = (body.get_payload(decode=True) or b"").decode("utf-8", errors="replace")
        if not isinstance(text, str):
            text = ""
        if body.get_content_type() == "text/html":
            parser = PlainHTML()
            parser.feed(text)
            text = "".join(parser.parts)
    attachments = []
    for part in message.iter_attachments():
        data = part.get_payload(decode=True)
        if not data:
            continue
        name = Path(part.get_filename() or "attachment").name
        extension = Path(name).suffix[:12]
        if not re.fullmatch(r"\.[A-Za-z0-9]+", extension):
            extension = ".bin"
        attachments.append(
            {
                "name": name,
                "bytes": len(data),
                "object": store_object(settings, data, "attachments", extension),
            }
        )
    original = store_object(settings, raw, "mail", ".eml")
    text = f"От: {message.get('From', '')}\nКому: {message.get('To', '')}\nДата: {message.get('Date', '')}\n\n{text}"
    if attachments:
        text += "\n\nВложения: " + ", ".join(x["name"] for x in attachments)
    return {
        "message_id": message_id,
        "thread": root,
        "subject": str(message.get("Subject") or "Без темы"),
        "text": text,
        "timestamp": when,
        "original": original,
        "attachments": attachments,
    }


def mailbox_names(client, gmail):
    status, rows = client.list()
    if status != "OK":
        raise SourceError("mailbox_unavailable")
    folders = []
    for row in rows or []:
        if not isinstance(row, bytes):
            continue
        match = re.search(rb'"((?:\\.|[^"\\])*)"\s*$', row)
        name = (
            match[1].decode("ascii", errors="replace") if match else row.rsplit(b" ", 1)[-1].decode("ascii")
        )
        if gmail and b"\\All" in row:
            return [name]
        if b"\\noselect" not in row.lower():
            folders.append(name)
    return list(dict.fromkeys(["INBOX", *folders]))


def choose_uids(all_uids, cursor, budget):
    retry = [x for x in cursor.get("retry_uids", []) if x in set(all_uids)][: max(1, budget // 4)]
    fresh = [x for x in all_uids if x > cursor.get("last_uid", 0)]
    if not cursor:
        return all_uids[-budget:]
    historical = [x for x in all_uids if x < cursor.get("backfill_before", 0)]
    result = list(dict.fromkeys([*retry, *fresh]))[:budget]
    for uid in reversed(historical):
        if len(result) >= budget:
            break
        if uid not in result:
            result.append(uid)
    return result


def import_mail(settings, source, progress):
    cfg = settings.connections[source]
    login, password = mail_credentials(cfg)
    if not login or not password:
        raise SourceError("authentication_required")
    host = "imap.gmail.com" if source == "gmail" else "imap.yandex.ru"
    totals = {"scanned": 0, "imported": 0, "unchanged": 0, "errors": 0, "skipped": 0, "deferred": 0}
    account = digest(login.lower())[:16]
    client = None
    # Leave time for cleanup and the parent worker's hard deadline. A soft stop commits progress.
    deadline = time.monotonic() + max(1, min(90, int(cfg.get("pass_seconds", 20))))
    visited = 0
    try:
        client = imaplib.IMAP4_SSL(host, timeout=15)
        client.login(login, password)
        folders = mailbox_names(client, source == "gmail")
        remaining = 0
        with connection(settings) as conn:
            conn.execute("""CREATE TABLE IF NOT EXISTS mail_messages(source TEXT,account TEXT,message_id TEXT,
                thread TEXT,content TEXT,PRIMARY KEY(source,account,message_id))""")
            folder_key = f"mail-folders:{source}:{account}"
            next_folder = get_state(conn, folder_key, {}).get("next_folder")
        offset = folders.index(next_folder) if next_folder in folders else 0
        folders = folders[offset:] + folders[:offset]
        for index, folder in enumerate(folders):
            if time.monotonic() >= deadline:
                break
            visited += 1
            # Reserve the next folder before network I/O: a deadline on a large folder
            # must not permanently starve the remaining folders.
            with connection(settings) as conn:
                put_state(conn, folder_key, {"next_folder": folders[(index + 1) % len(folders)]})
            typ, _ = client.select('"' + folder.replace('"', '\\"') + '"', readonly=True)
            if typ != "OK":
                raise SourceError("mailbox_unavailable")
            validity = (client.response("UIDVALIDITY")[1] or [b""])[0]
            validity = validity.decode() if isinstance(validity, bytes) else str(validity)
            key = f"mail:{source}:{account}:{folder}"
            with connection(settings) as conn:
                cursor = get_state(conn, key, {})
            if cursor.get("validity") != validity:
                cursor = {}
            typ, data = client.uid("search", None, "ALL")
            if typ != "OK":
                raise SourceError("imap_search_failed")
            all_uids = sorted(int(x) for x in data[0].split())
            available_uids = set(all_uids)
            cursor["retry_uids"] = [uid for uid in cursor.get("retry_uids", []) if uid in available_uids]
            selected = choose_uids(all_uids, cursor, int(cfg.get("batch_messages", 40)))

            def checkpoint(uid, failed=False, *, all_uids=all_uids, validity=validity, key=key):
                nonlocal cursor
                retries = [x for x in cursor.get("retry_uids", []) if x in all_uids and x != uid]
                if failed:
                    retries.append(uid)
                cursor = {
                    "validity": validity,
                    "last_uid": max(cursor.get("last_uid", 0), uid),
                    "backfill_before": min(cursor.get("backfill_before", uid + 1), uid),
                    "retry_uids": retries,
                    "remaining": sum(
                        x < min(cursor.get("backfill_before", uid + 1), uid)
                        or x > max(cursor.get("last_uid", 0), uid)
                        for x in all_uids
                    )
                    + len(retries),
                }
                with connection(settings) as conn:
                    put_state(conn, key, cursor)

            if selected:
                # Inspect sizes before fetching bodies. BODY.PEEK does not mark a message read.
                typ, sizes = client.uid("fetch", ",".join(map(str, selected)), "(UID RFC822.SIZE)")
                if typ != "OK":
                    raise SourceError("imap_fetch_failed")
                allowed = set()
                for value in sizes:
                    line = value[0] if isinstance(value, tuple) else value
                    if not isinstance(line, bytes):
                        continue
                    uid = re.search(rb"UID (\d+)", line)
                    size = re.search(rb"RFC822.SIZE (\d+)", line)
                    if uid and size and int(size[1]) <= int(cfg.get("max_message_bytes", 64 * 1024 * 1024)):
                        allowed.add(int(uid[1]))
                for uid in selected:
                    if time.monotonic() >= deadline:
                        break
                    if uid not in allowed:
                        totals["deferred"] += 1
                        checkpoint(uid, failed=True)
                        continue
                    typ, bodies = client.uid("fetch", str(uid), "(UID BODY.PEEK[])")
                    raw = next(
                        (r[1] for r in bodies if isinstance(r, tuple) and isinstance(r[1], bytes)), None
                    )
                    if typ != "OK" or raw is None:
                        totals["errors"] += 1
                        checkpoint(uid, failed=True)
                        continue
                    parsed = parse_mail(raw, settings)
                    totals["scanned"] += 1
                    with connection(settings) as conn:
                        conn.execute(
                            "INSERT OR REPLACE INTO mail_messages VALUES(?,?,?,?,?)",
                            (
                                source,
                                account,
                                parsed["message_id"],
                                parsed["thread"],
                                json.dumps(parsed, ensure_ascii=False),
                            ),
                        )
                        thread = [
                            json.loads(r[0])
                            for r in conn.execute(
                                "SELECT content FROM mail_messages WHERE source=? AND account=? AND thread=?",
                                (source, account, parsed["thread"]),
                            )
                        ]
                        thread.sort(key=lambda m: (m["timestamp"], m["message_id"]))
                        rec = {
                            "source": source,
                            "external_id": account + ":" + parsed["thread"],
                            "kind": "email",
                            "title": thread[0]["subject"],
                            "project": "Почта",
                            "updated_at": thread[-1]["timestamp"],
                            "location": f"imap://{host}/thread/{digest(parsed['thread'])}",
                            "messages": [
                                {"role": "email", "text": m["text"], "timestamp": m["timestamp"]}
                                for m in thread
                            ],
                            "mail_items": thread,
                        }
                        changed = save_record(settings, conn, rec)
                    totals["imported" if changed else "unchanged"] += 1
                    checkpoint(uid)
                    progress(**totals)
            remaining += sum(x < cursor.get("backfill_before", 0) for x in all_uids) + len(
                cursor.get("retry_uids", [])
            )
            cursor.update(
                validity=validity,
                remaining=(
                    sum(
                        x < cursor.get("backfill_before", 0) or x > cursor.get("last_uid", 0)
                        for x in all_uids
                    )
                    + len(cursor.get("retry_uids", []))
                ),
            )
            with connection(settings) as conn:
                put_state(conn, key, cursor)
        # Count all previously inventoried folders, including those not visited in this bounded pass.
        with connection(settings) as conn:
            cursors = [get_state(conn, f"mail:{source}:{account}:{folder}", {}) for folder in folders]
        remaining = sum(int(c.get("remaining", 0)) for c in cursors)
        unknown = sum("remaining" not in c for c in cursors)
        totals["details"] = {
            "backfill_remaining": remaining,
            "mailboxes": len(folders),
            "mailboxes_pending": unknown,
            "mailboxes_visited": visited,
            "read_only": True,
        }
    except imaplib.IMAP4.abort:
        raise SourceError("network_unavailable") from None
    except imaplib.IMAP4.error:
        raise SourceError("authentication_or_imap_error") from None
    except (OSError, TimeoutError):
        raise SourceError("network_unavailable") from None
    finally:
        if client:
            try:
                client.logout()
            except (OSError, imaplib.IMAP4.error):
                pass
    return totals
