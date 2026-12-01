"""Resolve credential references from the agreed protected directory. Never expose values to UI/logs."""

import json
import re
import shlex
from pathlib import Path


def secret_file(reference):
    root = (Path.home() / ".secrets").resolve()
    path = Path(reference).expanduser().resolve()
    if not path.is_relative_to(root):
        raise ValueError("Credential reference is outside protected storage")
    return path


def load_secret(reference):
    path = secret_file(reference)
    text = path.read_text()
    if path.suffix == ".json":
        result = json.loads(text)
        if not isinstance(result, dict):
            raise ValueError("Invalid credential object")
        return result
    result = {}
    for line in text.splitlines():
        match = re.match(r"(?:export\s+)?([A-Za-z_][A-Za-z_0-9]*)\s*=\s*(.*)", line)
        if match:
            values = shlex.split(match[2], comments=True)
            result[match[1]] = values[0] if values else ""
    return result or {"token": text.strip()}


def mail_credentials(config):
    data = load_secret(config["credential_ref"])
    prefix = config.get("prefix", "")
    if prefix:
        return data.get(prefix + "_EMAIL", ""), data.get(prefix + "_APP_PASSWORD", "")
    return data.get("login") or data.get("email", ""), data.get("password", "")


def save_mail_connection(settings, source, login, password):
    if source not in ("gmail", "yandex_mail", "calendar"):
        raise ValueError("Unsupported connection")
    if not login or "@" not in login or len(login) > 320 or not password or len(password) > 4096:
        raise ValueError("Укажите адрес почты и пароль приложения")
    if settings.config_file is None:
        raise ValueError("Не настроен файл локальной конфигурации")
    target = secret_file(Path.home() / ".secrets/second-brain/connections" / (source + ".json"))
    target.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    target.parent.chmod(0o700)
    temporary = target.with_suffix(".tmp")
    temporary.write_text(json.dumps({"login": login, "password": password}, ensure_ascii=False))
    temporary.chmod(0o600)
    temporary.replace(target)
    config = settings.config_file
    state = json.loads(config.read_text()) if config.exists() else {}
    connections = {**settings.connections, source: {"enabled": True, "credential_ref": str(target)}}
    state["connections"] = connections
    config.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    temp = config.with_suffix(".tmp")
    temp.write_text(json.dumps(state, ensure_ascii=False, indent=2))
    temp.chmod(0o600)
    temp.replace(config)
    settings.connections = connections
