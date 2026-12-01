"""Fail-closed, width-preserving secret projection for data leaving the local UI via MCP."""

import json
import os
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from .exporter import SECRET_RULES


class ProjectionError(RuntimeError):
    pass


def mask_width(text):
    return "".join(c if c in "\r\n" else "*" for c in text)


def mask_known(text):
    rules = [
        *SECRET_RULES,
        (r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*", "[REDACTED]"),
        (r"\beyJ[\w-]+(?:\.[\w-]*){0,2}", "[REDACTED]"),
        (r'(?i)(\btoken[\s"\x27]*[:=]\s*["\x27]?)[^\s"\x27,}]+', r"\1[REDACTED]"),
    ]
    for pattern, replacement in rules:

        def hide(match, replacement=replacement):
            prefix = match.group(1) if replacement.startswith(r"\1") else ""
            return prefix + mask_width(match[0][len(prefix) :])

        text = re.sub(pattern, hide, text, flags=re.S)
    return text


def report_directory():
    from .settings import Settings

    try:
        settings = Settings.load()
        settings.check_storage()
        path = settings.data_dir / "operations"
        path.mkdir(parents=True, exist_ok=True, mode=0o700)
        return path
    except (OSError, ValueError, RuntimeError, TypeError):
        raise ProjectionError(
            "Защитной проверке MCP нужно подключённое хранилище. Проверь приложение и диск."
        ) from None


def secret_lines(lines):
    executable = shutil.which("gitleaks")
    if not executable:
        raise ProjectionError(
            "Защитная проверка MCP недоступна: нужен gitleaks. Локальное приложение доступно."
        )
    env = {k: v for k, v in os.environ.items() if not k.startswith("GITLEAKS_")}
    try:
        with tempfile.TemporaryDirectory(dir=report_directory(), prefix="mcp-secret-scan-") as temporary:
            report = Path(temporary) / "report.json"
            report.touch(mode=0o600)
            result = subprocess.run(
                [
                    executable,
                    "stdin",
                    "--no-banner",
                    "--redact=100",
                    "--ignore-gitleaks-allow",
                    "--report-format",
                    "json",
                    "--report-path",
                    str(report),
                    "--gitleaks-ignore-path",
                    "/dev/null",
                    "--timeout",
                    "3",
                ],
                input="".join(lines),
                capture_output=True,
                text=True,
                timeout=5,
                env=env,
                cwd="/",
            )
            report_text = report.read_text() if report.exists() else ""
        if result.returncode == 0:
            return set()
        if result.returncode != 1:
            raise ProjectionError("Защитная проверка MCP не завершена. Повтори запрос.")
        findings = json.loads(report_text)
        if not isinstance(findings, list) or not findings:
            raise ProjectionError("Защитная проверка MCP не завершена. Повтори запрос.")
        affected = set()
        for item in findings:
            start, end = int(item["StartLine"]), int(item["EndLine"])
            if not 1 <= start <= end <= len(lines):
                raise ValueError("invalid scanner coordinates")
            affected.update(range(start - 1, end))
        return affected
    except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
        raise ProjectionError("Защитная проверка MCP не завершена. Повтори запрос.") from None


def protect_payload(payload):
    fields = []

    def previously_masked(value):
        if isinstance(value, dict):
            return (
                isinstance(value.get("privacy"), dict) and value["privacy"].get("redacted") is True
            ) or any(previously_masked(v) for v in value.values())
        return isinstance(value, list) and any(previously_masked(v) for v in value)

    known_changed = [bool(previously_masked(payload))]
    sensitive = {
        "password",
        "passwd",
        "apikey",
        "token",
        "accesstoken",
        "refreshtoken",
        "authorization",
        "secret",
        "пароль",
    }

    def copy(value, key=""):
        name = re.sub(r"[^a-zа-я0-9]", "", key.casefold())
        if name in sensitive and value is not None:
            masked = mask_width(str(value))
            known_changed[0] |= bool(str(value))
            return masked
        if isinstance(value, dict):
            return {k: copy(v, k) for k, v in value.items()}
        if isinstance(value, list):
            return [copy(v, key) for v in value]
        if isinstance(value, str):
            masked = mask_known(value)
            known_changed[0] |= masked != value
            return masked
        return value

    protected = copy(payload)

    def collect(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if isinstance(item, str) and item:
                    fields.append((value, key, item.splitlines(keepends=True)))
                else:
                    collect(item)
        elif isinstance(value, list):
            for key, item in enumerate(value):
                if isinstance(item, str) and item:
                    fields.append((value, key, item.splitlines(keepends=True)))
                else:
                    collect(item)

    collect(protected)
    lines = []
    mapping = []
    for i, (_, key, parts) in enumerate(fields):
        for j, line in enumerate(parts):
            lines.append(str(key) + ": " + line + ("" if line.endswith("\n") else "\n"))
            mapping.append((i, j))
    for line in secret_lines(lines) if lines else set():
        field, part = mapping[line]
        fields[field][2][part] = mask_width(fields[field][2][part])
        known_changed[0] = True
    for parent, key, parts in fields:
        parent[key] = "".join(parts)
    if isinstance(protected, dict):
        protected["privacy"] = {
            "redacted": known_changed[0],
            "secret_check": "patterns_and_gitleaks",
            "original_offsets_preserved": True,
        }
    return protected
