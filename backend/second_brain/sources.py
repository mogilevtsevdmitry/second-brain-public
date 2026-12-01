from pathlib import Path

from .store import connection, get_state

SOURCES = {
    "codex": ("Codex", "Локальные сессии и архивы", "chat"),
    "claude": ("Claude", "Claude Code и Desktop, локальные разговоры", "chat"),
    "kimi": ("Kimi", "CLI и Desktop, основные разговоры", "chat"),
    "opencode": ("OpenCode", "Чтение локальной базы без доступа к ключам", "chat"),
    "cursor": ("Cursor", "Composer, Agent и сохранённые запросы", "chat"),
    "obsidian": ("Obsidian", "Markdown-заметки vault, только чтение", "knowledge"),
    "inbox": ("Экспорты чатов", "ChatGPT, Claude, Telegram и переносимый JSON", "chat"),
    "github": ("GitHub", "Проекты, README и обсуждения", "code"),
    "gitlab": ("GitLab", "Проекты и обсуждения доступных аккаунтов", "code"),
    "gmail": ("Gmail", "Почта и вложения, без изменения писем", "mail"),
    "yandex_mail": ("Яндекс.Почта", "Почта и вложения, без изменения писем", "mail"),
    "calendar": ("Яндекс Календарь", "CalDAV, только чтение", "calendar"),
}
LOCAL = ("codex", "claude", "kimi", "opencode", "cursor", "obsidian", "inbox")


def configured(settings, source):
    if source == "inbox":
        return True
    if source in LOCAL:
        return any(Path(p).expanduser().exists() for p in settings.roots.get(source, []))
    return bool(settings.connections.get(source, {}).get("enabled"))


def source_status(settings):
    with connection(settings) as conn:
        counts = {
            r["source"]: dict(r)
            for r in conn.execute("""SELECT source,count(*) AS records,
                  sum(message_count) AS messages FROM records GROUP BY source""")
        }
        rows = []
        for key, (title, about, category) in SOURCES.items():
            last = get_state(conn, "source:" + key, {})
            if key == "inbox":
                counts[key] = {
                    "records": sum(
                        counts.get(x, {}).get("records", 0) for x in ("chatgpt", "export", "telegram")
                    ),
                    "messages": sum(
                        counts.get(x, {}).get("messages", 0) for x in ("chatgpt", "export", "telegram")
                    ),
                }

            ready = configured(settings, key)
            rows.append(
                {
                    "source": key,
                    "title": title,
                    "about": about,
                    "category": category,
                    "configured": ready,
                    "status": last.get("status", "ready" if ready else "not_configured"),
                    "last_run": last.get("at"),
                    "last_success": last.get("last_success"),
                    "error_code": last.get("error_code"),
                    "error_count": last.get("errors", 0),
                    "scanned": last.get("scanned", 0),
                    "deferred": last.get("deferred", 0),
                    "records": counts.get(key, {}).get("records", 0),
                    "messages": counts.get(key, {}).get("messages", 0),
                    "details": last.get("details", {}),
                }
            )
    return rows
