from __future__ import annotations

import fcntl
import json
import os
import re
import shutil
import subprocess
import tempfile
from contextlib import contextmanager
from pathlib import Path

from .store import connection, digest, now, put_state

SECRET_RULES = [
    (r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", "[PRIVATE KEY REDACTED]"),
    (r"\b(?:sk|sc|pk|rk)[-_][\w-]{16,}", "[TOKEN REDACTED]"),
    (r"\b(?:gh[pousr]_|github_pat_|glpat-|gldt-|glrt-)[\w-]{12,}", "[TOKEN REDACTED]"),
    (r"\bxox[abprs]-[\w-]+", "[TOKEN REDACTED]"),
    (r"\b\d{8,12}:[A-Za-z0-9_-]{30,}", "[TOKEN REDACTED]"),
    (r"\bAKIA[0-9A-Z]{16}\b", "[TOKEN REDACTED]"),
    (r"\bAIza[\w-]{30,}", "[TOKEN REDACTED]"),
    (r"\beyJ[\w-]+\.[\w-]+\.[\w-]+", "[TOKEN REDACTED]"),
    (r"(?i)(bearer\s+)[\w.~+/=-]+", r"\1[REDACTED]"),
    (
        r"(?i)((?:api[_-]?key|access[_-]?token|refresh[_-]?token|secret|password|passwd|пароль)"
        r"[\s\"\x27]*[:=]\s*[\"\x27]?)[^\s\"\x27,}]+",
        r"\1[REDACTED]",
    ),
    (r"(?i)([?&](?:token|key|password|secret|access_token)=)[^&\s)\"]+", r"\1[REDACTED]"),
    (r"(?i)(https?://)[^/\s:@]+:[^/\s@]+@", r"\1[REDACTED]@"),
]


def redact(text):
    for pattern, replacement in SECRET_RULES:
        text = re.sub(pattern, replacement, text, flags=re.S)
    return text


@contextmanager
def job_lock(settings):
    settings.check_storage()
    path = settings.data_dir / "operations/writer.lock"
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a") as file:
        try:
            fcntl.flock(file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Другой процесс уже изменяет память") from None
        try:
            yield
        finally:
            fcntl.flock(file, fcntl.LOCK_UN)


def git(repo: Path, *args, check=True):
    result = subprocess.run(["git", "-C", str(repo), *args], capture_output=True, text=True, timeout=90)
    if check and result.returncode:
        raise RuntimeError("Ошибка Git: " + args[0] + ". Проверьте доступ и состояние удалённой ветки.")
    return result


def scan_and_redact(root, report, required=False):
    executable = shutil.which("gitleaks")
    if not executable:
        if required:
            raise RuntimeError("Для отправки текстов установите gitleaks: экспорт остановлен до проверки")
        return 0
    report.parent.mkdir(parents=True, exist_ok=True)
    cleaned = 0
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITLEAKS_")}
    for attempt in range(3):
        result = subprocess.run(
            [
                executable,
                "dir",
                str(root),
                "--no-banner",
                "--redact=100",
                "--ignore-gitleaks-allow",
                "--gitleaks-ignore-path",
                str(report.parent / "no-ignore-file"),
                "--report-format",
                "json",
                "--report-path",
                str(report),
                "--timeout",
                "90",
            ],
            capture_output=True,
            text=True,
            timeout=100,
            env=env,
        )
        if result.returncode == 0:
            return cleaned
        if result.returncode != 1 or not report.exists():
            raise RuntimeError("Проверка секретов не завершена; отправка остановлена")
        findings = json.loads(report.read_text())
        if not findings or attempt == 2:
            raise RuntimeError("Проверка секретов не пройдена; отправка остановлена")
        affected = {}
        for finding in findings:
            p = Path(finding["File"])
            if not p.is_absolute():
                p = root / p
            p = p.resolve()
            if not p.is_relative_to((root / "conversations").resolve()) or p.suffix != ".md":
                raise RuntimeError("Неожиданная находка проверки секретов; отправка остановлена")
            affected.setdefault(p, set()).update(range(finding["StartLine"] - 1, finding["EndLine"]))
        for p, numbers in affected.items():
            lines = p.read_text().splitlines(keepends=True)
            for number in numbers:
                if 0 <= number < len(lines):
                    lines[number] = "[REDACTED BY SECRET SCAN]\n"
                    cleaned += 1
            p.write_text("".join(lines), encoding="utf-8")
    return cleaned


def export_texts(settings, push=False):
    if push and not settings.github_repo:
        raise RuntimeError("Репозиторий текстов ещё не настроен")
    root = settings.data_dir / "exports/github"
    root.mkdir(parents=True, exist_ok=True)
    if root.is_symlink() or not root.resolve().is_relative_to(settings.data_dir.resolve()):
        raise RuntimeError("Небезопасный каталог текстовой копии")
    if not (root / ".git").exists():
        git(root, "init", "-b", "main")
        git(root, "config", "user.name", "Second Brain")
        git(root, "config", "user.email", "second-brain@localhost")
    manifest = []
    cache_path = settings.data_dir / "operations/text-export-cache.json"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    scanner = shutil.which("gitleaks")
    scanner_signature = (
        f"{scanner}:{Path(scanner).stat().st_mtime_ns}:{Path(scanner).stat().st_size}" if scanner else "none"
    )
    policy = digest(
        "incremental-export-v1:" + json.dumps(SECRET_RULES, ensure_ascii=False) + scanner_signature
    )
    try:
        saved_cache = json.loads(cache_path.read_text())
    except (OSError, ValueError):
        saved_cache = {}
    current_head = git(root, "rev-parse", "HEAD", check=False).stdout.strip()
    cache = (
        saved_cache.get("versions", {})
        if saved_cache.get("policy") == policy and saved_cache.get("commit") == current_head
        else {}
    )
    versions = {}
    dirty_before = set(
        git(root, "ls-files", "--modified", "--others", "--exclude-standard", "-z").stdout.split("\0")
    )
    reused = 0
    with connection(settings) as conn:
        records = conn.execute("SELECT * FROM records ORDER BY id").fetchall()
    for r in records:
        # Export all normalized revisions as text. Raw logs/credentials and binary files never enter Git.
        directory = settings.data_dir / "archive" / r["source"] / r["id"]
        for version in directory.glob("*.json"):
            version_key = f"{r['source']}/{r['id']}/{version.stem}"
            cached = cache.get(version_key, [])
            if cached and all(
                entry["path"] not in dirty_before
                and (root / entry["path"]).is_file()
                and [(root / entry["path"]).stat().st_mtime_ns, (root / entry["path"]).stat().st_size]
                == entry["stat"]
                for entry in cached
            ):
                for entry in cached:
                    manifest.append(
                        {k: entry[k] for k in ("path", "sha256", "record_id")}
                        | {"active": version.stem == r["revision"]}
                    )
                versions[version_key] = [e["path"] for e in cached]
                reused += 1
                continue
            versions[version_key] = []
            data = json.loads(version.read_text(encoding="utf-8"))
            if digest(json.dumps(data, ensure_ascii=False, sort_keys=True)) != version.stem:
                raise RuntimeError("Нарушена целостность исходной ревизии; текстовый экспорт остановлен")
            parts = [
                f"# {data['title']}",
                f"Источник: {r['source']}",
                f"Проект: {data.get('project', '')}",
                f"Обновлено: {data['updated_at']}",
            ]
            for i, msg in enumerate(data["messages"]):
                parts.append(f"\n## {i + 1}. {msg['role']} · {msg.get('timestamp') or ''}\n\n{msg['text']}")
            content = redact("\n\n".join(parts))
            # A single text file must not grow unbounded; split at stable 500k character boundaries.
            for part, offset in enumerate(range(0, len(content), 500_000)):
                relative = Path("conversations") / r["source"] / r["id"] / f"{version.stem}-{part:04}.md"
                versions[version_key].append(str(relative))
                target = root / relative
                if target.is_symlink() or not target.parent.resolve().is_relative_to(root.resolve()):
                    raise RuntimeError("Небезопасный путь текстовой копии")
                target.parent.mkdir(parents=True, exist_ok=True)
                segment = content[offset : offset + 500_000]
                if not target.exists() or target.read_text(encoding="utf-8") != segment:
                    temp = target.with_suffix(".tmp")
                    temp.write_text(segment, encoding="utf-8")
                    temp.replace(target)
                manifest.append(
                    {
                        "path": str(relative),
                        "sha256": digest(segment),
                        "record_id": r["id"],
                        "active": version.stem == r["revision"],
                    }
                )
    # Derived state is exported as versioned text, under the existing scanner allowlist.
    from .workspace import text_snapshot

    knowledge = text_snapshot(settings)
    if knowledge:
        content = redact(knowledge)
        version = digest(content)
        directory = root / "conversations/workspace"
        if directory.is_symlink() or not directory.resolve().is_relative_to(root.resolve()):
            raise RuntimeError("Небезопасный путь текстовой копии")
        directory.mkdir(parents=True, exist_ok=True)
        active = set()
        for part, offset in enumerate(range(0, len(content), 500_000)):
            target = directory / f"{version}-{part:04}.md"
            active.add(target.name)
            if not target.exists():
                target.write_text(content[offset : offset + 500_000], encoding="utf-8")
        # Preserve previous snapshots; the full history is intentionally retained.
        workspace_cache = {entry["path"]: entry for entry in cache.get("workspace", [])}
        versions["workspace"] = []
        for snapshot in directory.glob("*.md"):
            relative = str(snapshot.relative_to(root))
            versions["workspace"].append(relative)
            prior = workspace_cache.get(relative)
            stat = snapshot.stat()
            trusted_hash = (
                prior["sha256"]
                if prior
                and relative not in dirty_before
                and prior["stat"] == [stat.st_mtime_ns, stat.st_size]
                else digest(snapshot.read_text())
            )
            manifest.append(
                {
                    "path": str(snapshot.relative_to(root)),
                    "sha256": trusted_hash,
                    "record_id": "workspace",
                    "active": snapshot.name in active,
                }
            )

    allowed = {entry["path"] for entry in manifest}
    changed = set(
        filter(
            None,
            git(root, "ls-files", "--modified", "--others", "--exclude-standard", "-z").stdout.split("\0"),
        )
    )
    if any(path not in allowed | {"manifest.json", "README.md"} for path in changed):
        raise RuntimeError("В текстовой копии появились непредусмотренные файлы; отправка остановлена")
    tracked = set(filter(None, git(root, "ls-files", "-z").stdout.split("\0")))
    if tracked - allowed - {"manifest.json", "README.md"}:
        raise RuntimeError("В истории текстовой копии есть непредусмотренные файлы; отправка остановлена")
    to_scan = changed & allowed
    to_scan |= dirty_before & allowed
    # Existing files with no matching receipt also need a scan (first upgrade or policy change).
    trusted = {entry["path"] for entries in cache.values() for entry in entries}
    to_scan |= allowed - trusted
    if push and not shutil.which("gitleaks"):
        raise RuntimeError("Для отправки текстов установите gitleaks: экспорт остановлен до проверки")
    redacted_lines = 0
    if to_scan:
        (settings.data_dir / "snapshots").mkdir(parents=True, exist_ok=True)
        with tempfile.TemporaryDirectory(
            dir=settings.data_dir / "snapshots", prefix="export-scan-"
        ) as temporary:
            stage = Path(temporary)
            for relative in to_scan:
                target = root / relative
                if (
                    target.is_symlink()
                    or not target.is_file()
                    or not target.resolve().is_relative_to(root.resolve())
                ):
                    raise RuntimeError("Небезопасный путь текстовой копии; отправка остановлена")
                dest = stage / relative
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(target, dest)
            redacted_lines = scan_and_redact(
                stage, settings.data_dir / "operations/secret-scan.json", required=push
            )
            for relative in to_scan:
                target = root / relative
                temporary_file = target.with_suffix(".tmp")
                shutil.copy2(stage / relative, temporary_file)
                temporary_file.replace(target)
        for entry in manifest:
            if entry["path"] in to_scan:
                entry["sha256"] = digest((root / entry["path"]).read_text(encoding="utf-8"))
    entries = {entry["path"]: entry for entry in manifest}
    next_cache = {
        key: [
            {**entries[path], "stat": [(root / path).stat().st_mtime_ns, (root / path).stat().st_size]}
            for path in paths
        ]
        for key, paths in versions.items()
    }
    manifest_path = root / "manifest.json"
    manifest_path.write_text(
        json.dumps({"schema": 1, "files": manifest}, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    (root / "README.md").write_text(
        "# Second Brain — текстовая память\n\nЧастная текстовая копия. Секреты маскируются по шаблонам. "
        "Бинарные вложения, ключи, базы и индексы сюда не включаются. "
        "Manifest связывает версии и активные записи. Исходный архив остаётся на зашифрованном SSD.\n",
        encoding="utf-8",
    )
    # Explicit allowlist. Fail closed if an unexpected file was staged by anything else.
    for name in ("conversations", "manifest.json", "README.md"):
        if (root / name).exists():
            git(root, "add", "--", name)
    staged = git(root, "diff", "--cached", "--name-only", "-z").stdout.split("\0")
    for name in filter(None, staged):
        if name not in ("manifest.json", "README.md") and not (
            name.startswith("conversations/") and name.endswith(".md")
        ):
            raise RuntimeError("В экспорт попал непредусмотренный файл")
    if git(root, "diff", "--cached", "--quiet", check=False).returncode == 1:
        git(root, "commit", "-m", f"Text snapshot {now()}")
    head = git(root, "rev-parse", "HEAD").stdout.strip()
    temporary_cache = cache_path.with_suffix(".tmp")
    temporary_cache.write_text(json.dumps({"policy": policy, "commit": head, "versions": next_cache}))
    temporary_cache.chmod(0o600)
    temporary_cache.replace(cache_path)
    status = {
        "at": now(),
        "files": len(manifest),
        "commit": head,
        "pushed": False,
        "verified": False,
        "redacted_lines": redacted_lines,
        "reused_versions": reused,
        "scanned_files": len(to_scan),
    }
    if push:
        if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", settings.github_repo or ""):
            raise RuntimeError("Некорректное имя репозитория GitHub")
        # Verify visibility every time; never publish personal texts into a public repo.
        check = subprocess.run(
            ["gh", "api", f"repos/{settings.github_repo}", "--jq", ".private"],
            capture_output=True,
            text=True,
            timeout=30,
        )
        if check.returncode or check.stdout.strip() != "true":
            raise RuntimeError("Текстовая копия разрешена только в доступный private-репозиторий")
        remote = f"https://github.com/{settings.github_repo}.git"
        current = git(root, "remote", "get-url", "origin", check=False)
        if current.returncode:
            git(root, "remote", "add", "origin", remote)
        elif current.stdout.strip() != remote:
            raise RuntimeError("Адрес удалённого репозитория отличается от настроек")
        # Always push pending commits, even if the working tree has not changed. No force/rebase.
        git(root, "push", "-u", "origin", "HEAD:refs/heads/main")
        remote_head = git(root, "ls-remote", "origin", "refs/heads/main").stdout.split()
        if not remote_head or remote_head[0] != head:
            raise RuntimeError("Отправка не подтверждена удалённым HEAD")
        status.update(pushed=True, verified=True)
    with connection(settings) as conn:
        put_state(conn, "last_export", status)
    return status
