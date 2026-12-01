"""Bounded, read-only code hosting imports with per-project backfill cursors."""

import base64
import json
import subprocess
import time
import urllib.error
import urllib.parse
import urllib.request

from .credentials import load_secret
from .store import connection, get_state, put_state, save_record


class SourceError(RuntimeError):
    def __init__(self, code):
        self.code = code
        super().__init__(code)


class SameOriginRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        old, new = urllib.parse.urlsplit(req.full_url), urllib.parse.urlsplit(newurl)
        if (old.scheme, old.netloc) != (new.scheme, new.netloc):
            raise SourceError("unsafe_redirect")
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class ReadOnlyHTTP:
    def __init__(self, base, headers=None, timeout=10):
        parsed = urllib.parse.urlsplit(base)
        if (
            parsed.username
            or parsed.password
            or not parsed.hostname
            or (
                parsed.scheme != "https"
                and not (parsed.scheme == "http" and parsed.hostname in ("127.0.0.1", "localhost"))
            )
        ):
            raise SourceError("invalid_api_base")
        self.base, self.headers, self.timeout = base.rstrip("/"), headers or {}, timeout
        self.opener = urllib.request.build_opener(SameOriginRedirect())

    def request(self, path, method="GET", data=None, headers=None):
        for attempt in range(2):
            try:
                return self._request_once(path, method, data, headers)
            except SourceError as exc:
                if attempt == 0 and exc.code in ("network_unavailable", "http_502", "http_503", "http_504"):
                    time.sleep(0.3)
                    continue
                raise

    def _request_once(self, path, method="GET", data=None, headers=None):
        if method not in ("GET", "PROPFIND", "REPORT") or not path.startswith("/") or path.startswith("//"):
            raise SourceError("read_only_violation")
        request = urllib.request.Request(
            self.base + path,
            data=data,
            method=method,
            headers={"User-Agent": "SecondBrain/0.4", **self.headers, **(headers or {})},
        )
        try:
            with self.opener.open(request, timeout=self.timeout) as response:
                body = response.read(8 * 1024 * 1024 + 1)
                if len(body) > 8 * 1024 * 1024:
                    raise SourceError("response_too_large")
                return body, dict(response.headers)
        except urllib.error.HTTPError as exc:
            if exc.code == 403 and (
                exc.headers.get("X-RateLimit-Remaining") == "0"
                or exc.headers.get("RateLimit-Remaining") == "0"
            ):
                raise SourceError("rate_limited") from None
            if exc.code in (401, 403):
                raise SourceError("authentication_or_scope") from None
            if exc.code == 429:
                raise SourceError("rate_limited") from None
            raise SourceError("http_" + str(exc.code)) from None
        except (urllib.error.URLError, TimeoutError, OSError):
            raise SourceError("network_unavailable") from None

    def get(self, path):
        body, _ = self.request(path)
        try:
            return json.loads(body)
        except ValueError:
            raise SourceError("unexpected_schema") from None


def page_items(client, path, pages=100):
    result = []
    for page in range(1, pages + 1):
        batch = client.get(path + ("&" if "?" in path else "?") + f"per_page=100&page={page}")
        if not isinstance(batch, list):
            raise SourceError("unexpected_schema")
        result.extend(batch)
        if len(batch) < 100:
            return result
    # Never present a truncated catalogue as the complete set of projects.
    raise SourceError("pagination_limit")


def save(settings, records, totals, progress):
    for record in records:
        totals["scanned"] += 1
        with connection(settings) as conn:
            changed = save_record(settings, conn, record)
        totals["imported" if changed else "unchanged"] += 1
        progress(**totals)


def record(source, identity, title, project, location, updated, messages, kind="document"):
    return {
        "source": source,
        "external_id": str(identity),
        "title": title,
        "project": project,
        "kind": kind,
        "location": location,
        "updated_at": updated or "1970-01-01T00:00:00Z",
        "messages": messages or [{"role": "document", "text": title}],
    }


def github_projects(settings, totals, progress):
    cfg = settings.connections["github"]
    if cfg.get("api_base", "https://api.github.com") != "https://api.github.com":
        raise SourceError("credential_host_mismatch")
    auth = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=15)
    if auth.returncode:
        raise SourceError("authentication_required")
    client = ReadOnlyHTTP(
        cfg.get("api_base", "https://api.github.com"),
        {"Authorization": "Bearer " + auth.stdout.strip(), "Accept": "application/vnd.github+json"},
    )
    repos = page_items(
        client, "/user/repos?affiliation=owner,collaborator,organization_member&sort=full_name"
    )
    excluded = set(cfg.get("exclude_repos", [])) | {settings.github_repo}
    repos = [r for r in repos if r["full_name"] not in excluded and not r.get("fork")]
    with connection(settings) as conn:
        cursor = get_state(conn, "github:cursor", {"offset": 0, "pages": {}})
    if not repos:
        return
    offset = cursor["offset"] % len(repos)
    for i in range(min(int(cfg.get("batch_repositories", 4)), len(repos))):
        repo = repos[(offset + i) % len(repos)]
        name = repo["full_name"]
        prefix = "/repos/" + name
        try:
            text = repo.get("description") or ""
            try:
                readme = client.get(prefix + "/readme")
                text += "\n\n" + base64.b64decode(readme.get("content", "")).decode("utf-8", errors="replace")
            except SourceError as exc:
                if exc.code != "http_404":
                    raise
            save(
                settings,
                [
                    record(
                        "github",
                        f"repo:{repo['id']}",
                        name,
                        name,
                        repo["html_url"],
                        repo.get("updated_at"),
                        [
                            {
                                "role": "document",
                                "text": f"# {name}\n\n{text}\n\nТемы: {', '.join(repo.get('topics', []))}",
                            }
                        ],
                    )
                ],
                totals,
                progress,
            )
            old_page = int(cursor["pages"].get(name, 2))
            pages = [1] + ([old_page] if old_page else [])
            for page in pages:
                issues = client.get(
                    prefix + f"/issues?state=all&sort=updated&direction=desc&per_page=20&page={page}"
                )
                for issue in issues:
                    messages = [
                        {
                            "role": "document",
                            "text": "Состояние на источнике: " + str(issue.get("state", "не указано")),
                        },
                        {
                            "role": "comment",
                            "text": f"{issue.get('user', {}).get('login', '')}:\n{issue.get('body') or issue['title']}",
                            "timestamp": issue.get("created_at"),
                        },
                    ]
                    if issue.get("comments"):
                        for comment in page_items(
                            client, prefix + f"/issues/{issue['number']}/comments", pages=3
                        ):
                            messages.append(
                                {
                                    "role": "comment",
                                    "text": f"{comment.get('user', {}).get('login', '')}:\n{comment.get('body', '')}",
                                    "timestamp": comment.get("created_at"),
                                }
                            )
                    if issue.get("pull_request"):
                        for review in client.get(prefix + f"/pulls/{issue['number']}/reviews?per_page=50"):
                            messages.append(
                                {
                                    "role": "comment",
                                    "text": f"Review {review.get('state', '')}: {review.get('body', '')}",
                                    "timestamp": review.get("submitted_at"),
                                }
                            )
                    save(
                        settings,
                        [
                            record(
                                "github",
                                f"issue:{issue['id']}",
                                issue["title"],
                                name,
                                issue["html_url"],
                                issue.get("updated_at"),
                                messages,
                                "discussion",
                            )
                        ],
                        totals,
                        progress,
                    )
                if page == old_page:
                    cursor["pages"][name] = page + 1 if len(issues) == 20 else 0
                elif page == 1 and len(issues) < 20:
                    cursor["pages"][name] = 0
            # Cursor moves only after the project's discussions were committed.
            cursor["offset"] = (offset + i + 1) % len(repos)
            cursor["visited"] = list(set(cursor.get("visited", [])) | {name})
            with connection(settings) as conn:
                put_state(conn, "github:cursor", cursor)
        except SourceError as exc:
            totals["errors"] += 1
            totals["error_code"] = exc.code
    totals["details"] = {
        "repositories": len(repos),
        "next_repository": cursor["offset"],
        "backfill_remaining": len({r["full_name"] for r in repos} - set(cursor.get("visited", [])))
        + sum(bool(v) for v in cursor["pages"].values()),
    }


def gitlab_projects(settings, totals, progress):
    cfg = settings.connections["gitlab"]
    details = {}
    accounts = list(cfg.get("accounts", []))
    with connection(settings) as conn:
        next_account = get_state(conn, "gitlab:account-order", {}).get("next_account")
    offset = next((i for i, a in enumerate(accounts) if a["name"] == next_account), 0)
    accounts = accounts[offset:] + accounts[:offset]
    if accounts:
        with connection(settings) as conn:
            put_state(conn, "gitlab:account-order", {
                "next_account": accounts[1 % len(accounts)]["name"]
            })
    for account in accounts:
        label = account["name"]
        try:
            credentials = load_secret(account["credential_ref"])
            token = credentials.get(account.get("token_field", "GITLAB_TOKEN")) or credentials.get("token")
            client = ReadOnlyHTTP(
                account["base_url"].rstrip("/") + "/api/v4", {"PRIVATE-TOKEN": token or ""}, timeout=8
            )
            repos = page_items(client, "/projects?membership=true&simple=true&order_by=id&sort=asc")
            if account.get("project_paths"):
                allowed = set(account["project_paths"])
                repos = [repo for repo in repos if repo["path_with_namespace"] in allowed]
            key = "gitlab:cursor:" + label
            with connection(settings) as conn:
                cursor = get_state(conn, key, {"offset": 0, "pages": {}})
            if not repos:
                details[label] = {"status": "ok", "repositories": 0}
                continue
            offset = cursor["offset"] % len(repos)
            for i in range(min(int(cfg.get("batch_repositories", 3)), len(repos))):
                repo = repos[(offset + i) % len(repos)]
                pid = str(repo["id"])
                name = repo["path_with_namespace"]
                try:
                    prefix = "/projects/" + pid
                    metadata = client.get(prefix)
                    if not isinstance(metadata, dict):
                        raise SourceError("unexpected_schema")
                    repo = {**repo, **metadata}
                    text = repo.get("description") or ""
                    if repo.get("default_branch"):
                        try:
                            raw, _ = client.request(
                                prefix
                                + "/repository/files/README.md/raw?"
                                + urllib.parse.urlencode({"ref": repo["default_branch"]})
                            )
                            text += "\n\n" + raw.decode("utf-8", errors="replace")
                        except SourceError as exc:
                            if exc.code != "http_404":
                                raise
                    save(
                        settings,
                        [
                            record(
                                "gitlab",
                                account["base_url"] + ":repo:" + pid,
                                name,
                                name,
                                repo["web_url"],
                                repo.get("last_activity_at"),
                                [{"role": "document", "text": f"# {name}\n\n{text}"}],
                            )
                        ],
                        totals,
                        progress,
                    )
                    for resource in ("merge_requests", "issues"):
                        if (
                            repo.get(resource + "_enabled") is False
                            or repo.get(resource + "_access_level") == "disabled"
                        ):
                            continue
                        entry = pid + ":" + resource
                        old_page = int(cursor["pages"].get(entry, 2))
                        for page in [1] + ([old_page] if old_page else []):
                            items = client.get(
                                prefix
                                + f"/{resource}?state=all&order_by=updated_at&sort=desc&per_page=20&page={page}"
                            )
                            for item in items:
                                messages = [
                                    {
                                        "role": "comment",
                                        "text": f"{item.get('author', {}).get('name', '')}:\n{item.get('description') or item['title']}",
                                        "timestamp": item.get("created_at"),
                                    }
                                ]
                                for note in page_items(
                                    client, prefix + f"/{resource}/{item['iid']}/notes?sort=asc", pages=3
                                ):
                                    messages.append(
                                        {
                                            "role": "comment",
                                            "text": f"{note.get('author', {}).get('name', '')}:\n{note.get('body', '')}",
                                            "timestamp": note.get("created_at"),
                                        }
                                    )
                                save(
                                    settings,
                                    [
                                        record(
                                            "gitlab",
                                            account["base_url"] + ":" + resource + ":" + str(item["id"]),
                                            item["title"],
                                            name,
                                            item["web_url"],
                                            item.get("updated_at"),
                                            messages,
                                            "discussion",
                                        )
                                    ],
                                    totals,
                                    progress,
                                )
                            if page == old_page:
                                cursor["pages"][entry] = page + 1 if len(items) == 20 else 0
                            elif page == 1 and len(items) < 20:
                                cursor["pages"][entry] = 0
                    cursor["offset"] = (offset + i + 1) % len(repos)
                    cursor["visited"] = list(set(cursor.get("visited", [])) | {pid})
                    cursor.setdefault("retry", {}).pop(pid, None)
                    with connection(settings) as conn:
                        put_state(conn, key, cursor)
                except SourceError as exc:
                    totals["errors"] += 1
                    totals["error_code"] = exc.code
                    cursor.setdefault("retry", {})[pid] = exc.code
                    with connection(settings) as conn:
                        put_state(conn, key, cursor)
            details[label] = {
                "status": "partial" if cursor.get("retry") else "ok",
                "repositories": len(repos),
                "next_repository": cursor["offset"],
                "backfill_remaining": len({str(r["id"]) for r in repos} - set(cursor.get("visited", [])))
                + sum(bool(v) for v in cursor["pages"].values()),
            }
        except (SourceError, OSError, ValueError) as exc:
            totals["errors"] += 1
            totals["error_code"] = getattr(exc, "code", "credentials_unavailable")
            details[label] = {"status": "error", "error_code": totals["error_code"]}
    details["backfill_remaining"] = sum(
        v.get("backfill_remaining", 0) for v in details.values() if isinstance(v, dict)
    )
    totals["details"] = details


def import_remote(settings, source, progress):
    totals = {"scanned": 0, "imported": 0, "unchanged": 0, "errors": 0, "skipped": 0, "deferred": 0}
    if source == "github":
        github_projects(settings, totals, progress)
    elif source == "gitlab":
        gitlab_projects(settings, totals, progress)
    elif source in ("gmail", "yandex_mail"):
        from .mail_sources import import_mail

        return import_mail(settings, source, progress)
    elif source == "calendar":
        from .calendar_source import import_calendar

        return import_calendar(settings, progress)
    return totals
