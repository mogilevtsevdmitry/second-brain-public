#!/usr/bin/env python3
"""First-time setup for a local macOS installation."""

import getpass
import json
import os
import shutil
import socket
import subprocess
import sys
import time
import warnings
import webbrowser
from pathlib import Path

import httpx
from install import APP, INSTALL, ROOT, check_install_paths, install
from pydantic import ValidationError
from second_brain.answers import SYSTEM, Generated, parse_generation
from second_brain.credentials import secret_file
from second_brain.generation import PROVIDER_TITLES, Provider, cli_environment
from second_brain.settings import Settings
from second_brain.sources import LOCAL, SOURCES
from storage import CONFIG, info

BASE_URL = "http://127.0.0.1:8765"
SIMPLECLAW = "https://simple-claw.ru/v1"
INBOX_SOURCES = ["chatgpt", "export", "telegram"]


def ask(label, default=""):
    value = input(f"{label} [{default}]: " if default else f"{label}: ").strip()
    return value or default


def choose_many(values):
    for i, source in enumerate(values, 1):
        print(f"  {i}. {SOURCES[source][0]}")
    while True:
        raw = ask("Номера через запятую (Enter — пропустить)")
        if not raw:
            return []
        try:
            indexes = {int(part) for part in raw.split(",")}
            if indexes and min(indexes) >= 1 and max(indexes) <= len(values):
                return [source for i, source in enumerate(values, 1) if i in indexes]
        except ValueError:
            pass
        print("Выберите номера из списка.")


def storage_config(raw_path):
    selected = Path(raw_path).expanduser()
    if not selected.is_absolute():
        raise ValueError("Укажите абсолютный путь к отдельной папке.")
    path = selected.resolve()
    if any(
        path.is_relative_to(root.resolve())
        for root in (ROOT, INSTALL, CONFIG.parent, Path.home() / ".secrets")
    ):
        raise ValueError("Хранилище должно быть отдельно от кода, установки, конфигурации и ключей.")
    volumes = Path("/Volumes")
    if path == volumes or (selected.is_relative_to(volumes) and not path.is_relative_to(volumes)):
        raise ValueError("Укажите папку внутри подключённого тома.")
    volume = next((p for p in path.parents if p != Path("/") and os.path.ismount(p)), None)
    if os.path.ismount(path) or (path.is_relative_to(volumes) and (volume is None or volume == volumes)):
        raise ValueError("Подключите внешний том и укажите папку внутри него.")
    uuid = None
    if volume:
        uuid = info(volume).get("VolumeUUID")
        if not uuid:
            raise ValueError("Не удалось определить UUID внешнего тома.")
    parent = next(candidate for candidate in (path, *path.parents) if candidate.exists())
    if not parent.is_dir() or (path.exists() and path.stat().st_uid != os.getuid()):
        raise ValueError("Укажите папку, принадлежащую текущему пользователю.")
    for entry in path.iterdir() if path.exists() else ():
        if entry.name != ".volume-id" or not uuid or entry.is_symlink() or entry.read_text().strip() != uuid:
            raise ValueError("Выберите новую или пустую папку.")
    git = shutil.which("git")
    if (
        git
        and subprocess.run([git, "-C", str(parent), "rev-parse", "--git-dir"], capture_output=True).returncode
        == 0
    ):
        raise ValueError("Выберите новую или пустую папку вне Git-репозиториев.")
    return {"data_dir": str(path), "volume": str(volume) if volume else None, "volume_uuid": uuid}


def choose_storage():
    print("\n1. Хранилище")
    print("Выберите отдельную папку. Для шифрования используйте FileVault или зашифрованный том.")
    while True:
        try:
            return storage_config(
                ask("Путь к папке", str(Path.home() / "Library/Application Support/Second Brain"))
            )
        except (ValueError, OSError, subprocess.SubprocessError) as exc:
            print(exc if isinstance(exc, ValueError) else "Проверьте доступность папки или тома.")


def choose_sources(data_dir):
    print("\n2. Источники для локального импорта")
    print("Экспорты JSON и ZIP можно будет загрузить из интерфейса.")
    defaults = Settings().roots
    selected = choose_many([source for source in LOCAL if source != "inbox"])
    roots = {}
    for source in selected:
        paths = defaults[source]
        if source == "obsidian" or not any(Path(path).exists() for path in defaults[source]):
            paths = []
            while True:
                root = Path(ask(f"Путь к источнику «{SOURCES[source][0]}» (Enter — пропустить)")).expanduser()
                if root == Path("."):
                    break
                if root.is_absolute() and (root.is_file() if source == "opencode" else root.is_dir()):
                    paths = [str(root.resolve())]
                    break
                print("Укажите существующий абсолютный путь.")
        for path in paths:
            root = Path(path).resolve()
            if root.is_relative_to(data_dir) or data_dir.is_relative_to(root):
                print(f"Пропущен путь {root}: он пересекается с каталогом данных.")
            else:
                roots.setdefault(source, []).append(path)
    return roots


def probe(provider, token):
    quote = "В вымышленном проекте выбран порт 9000."
    payload = {
        "question": "Какой порт выбран в вымышленном проекте?",
        "evidence": [{"id": "e0", "role": "user", "text": quote}],
    }
    content, _ = provider.request(SYSTEM, payload, Generated.model_json_schema(), 800, token=token)
    if not any(
        ref.id == "e0" and "9000" in ref.quote and ref.quote in quote and "9000" in statement.text
        for statement in parse_generation(Generated, content).statements
        for ref in statement.sources
    ):
        raise ValueError("Провайдер не вернул ответ с точной цитатой.")


def ensure_cli_login(provider):
    status = ["login", "status"] if provider.kind == "codex" else ["auth", "status"]
    login = ["login"] if provider.kind == "codex" else ["auth", "login"]
    env = cli_environment()
    try:
        result = subprocess.run([provider.executable, *status], env=env, capture_output=True, timeout=15)
        if result.returncode == 0:
            return True
        if ask("Вход не найден. Открыть авторизацию? [да/нет]", "да").casefold() in ("да", "д", "yes", "y"):
            return subprocess.run([provider.executable, *login], env=env).returncode == 0
    except (OSError, subprocess.SubprocessError):
        pass
    print("Вход в CLI не подтверждён.")
    return False


def choose_provider(roots):
    print("\n3. Провайдер генерации")
    choices = ("none", "codex", "claude", "openai", "ollama")
    while True:
        for i, key in enumerate(choices, 1):
            title = PROVIDER_TITLES[key]
            print(f"  {i}. {title}" + (" (SimpleClaw или другой)" if key == "openai" else ""))
        raw = ask("Ваш выбор", "1")
        if raw not in ("1", "2", "3", "4", "5"):
            print("Выберите номер от 1 до 5.")
            continue
        kind = choices[int(raw) - 1]
        token = None
        options = {"kind": kind}
        if kind in ("codex", "claude"):
            command = "codex" if kind == "codex" else "claude"
            print(f"Используется вход {command} на этом Mac. Запросы обрабатывает облачный сервис.")
            executable = shutil.which(command) or ask(
                "Абсолютный путь к CLI (Enter — выбрать другой вариант)"
            )
            if not Path(executable).expanduser().is_absolute() or not os.access(
                Path(executable).expanduser(), os.X_OK
            ):
                print(
                    f"Установите {command} и выполните {'codex login' if kind == 'codex' else 'claude auth login'}."
                )
                continue
            options.update(
                executable=str(Path(executable).expanduser()), model=ask("Модель (Enter — по умолчанию)")
            )
        elif kind == "openai":
            options.update(base_url=ask("Базовый URL API", SIMPLECLAW), model=ask("Имя модели у провайдера"))
        elif kind == "ollama":
            print(
                "Проверяется локальный Ollama на 127.0.0.1:11435. Подготовка описана в docs/local-model.md."
            )
        try:
            provider = Provider.model_validate(options)
        except ValidationError:
            print("Проверьте путь к CLI или базовый URL и имя модели. Ключ в URL недопустим.")
            continue
        if kind in ("codex", "claude") and not ensure_cli_login(provider):
            continue
        if kind == "openai":
            with warnings.catch_warnings():
                warnings.simplefilter("error", getpass.GetPassWarning)
                try:
                    token = getpass.getpass("Ключ API (ввод скрыт): ").strip()
                except getpass.GetPassWarning:
                    raise SystemExit("Терминал не поддерживает скрытый ввод ключа API.") from None
            if not token or len(token) > 4096 or any(char.isspace() for char in token):
                print("Нужен непустой ключ API без пробелов.")
                continue
        if kind != "none":
            print("Проверочный запрос содержит вымышленный текст и может учитываться в лимите провайдера.")
            if ask("Проверить выбранную модель? [да/нет]", "да").casefold() not in ("да", "д", "yes", "y"):
                continue
            try:
                probe(provider, token)
            except (RuntimeError, ValueError, TypeError, AttributeError) as exc:
                print(str(exc) if isinstance(exc, RuntimeError) else "Модель не вернула проверяемый ответ.")
                continue
            print("Модель вернула ответ с точной цитатой.")
        if provider.external:
            print("Какие источники разрешено передавать провайдеру?")
            print("Передача только по кнопке генерации. Провайдер получает вопрос и выбранные фрагменты.")
            selected = choose_many([*roots, "inbox"])
            provider.share_sources = [source for source in selected if source != "inbox"]
            if "inbox" in selected:
                provider.share_sources.extend(INBOX_SOURCES)
        return provider, token


def write_private(path, data):
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
    try:
        with os.fdopen(fd, "w") as handle:
            json.dump(data, handle, ensure_ascii=False, indent=2)
            handle.write("\n")
    except BaseException:
        path.unlink()
        raise


def provision(storage, roots, provider, token):
    npm = shutil.which("npm")
    subprocess.run([npm, "--prefix", "web", "ci", "--ignore-scripts"], cwd=ROOT, check=True)
    subprocess.run([npm, "--prefix", "web", "run", "build"], cwd=ROOT, check=True)

    data = Path(storage["data_dir"])
    if storage_config(str(data)) != storage:
        raise RuntimeError("Выбранный том изменился. Установка остановлена.")
    data.mkdir(mode=0o700, parents=True, exist_ok=True)
    data.chmod(0o700)
    if storage["volume_uuid"] and not (data / ".volume-id").exists():
        with (data / ".volume-id").open("x") as marker:
            marker.write(storage["volume_uuid"] + "\n")
    key_path = None
    config = {**storage, "roots": roots, "backup_timezone": "UTC"}
    try:
        if token is not None:
            path = secret_file(Path.home() / ".secrets/second-brain/generation.json")
            write_private(path, {"token": token})
            key_path = path
            provider.credential_ref = str(key_path)
        config["generation"] = provider.model_dump(exclude_defaults=True)
        write_private(CONFIG, config)
        try:
            paths = [str(Path(shutil.which("node")).parent)]
            if provider.executable:
                paths.insert(0, str(Path(provider.executable).parent))
            install(mount=False, extra_paths=paths)
        except BaseException:
            CONFIG.unlink()
            raise
    except BaseException:
        if key_path is not None:
            key_path.unlink()
        raise


def wait_ready(storage):
    with httpx.Client(timeout=3, trust_env=False, follow_redirects=False) as client:
        deadline = time.monotonic() + 40
        while time.monotonic() < deadline:
            try:
                response = client.get(BASE_URL + "/api/status")
                response.raise_for_status()
                result = response.json().get("storage", {})
                if result.get("connected") and result.get("path") == storage["data_dir"]:
                    return client.post(
                        BASE_URL + "/api/imports", headers={"X-Second-Brain": "local"}, json={"source": "all"}
                    ).status_code in (200, 202)
            except (httpx.HTTPError, ValueError):
                pass
            time.sleep(0.5)
    raise RuntimeError(f"Служба установлена, но ещё недоступна. Журнал: {INSTALL / 'logs/server.log'}")


def main():
    if sys.argv[1:] in (["-h"], ["--help"]):
        print("Пошаговая первая установка Second Brain на macOS. Запуск: ./setup.sh")
        return
    if sys.argv[1:]:
        raise SystemExit("Запуск: ./setup.sh")
    if sys.platform != "darwin" or os.getuid() == 0:
        raise SystemExit("Запустите мастер в пользовательском терминале macOS без sudo.")
    if not sys.stdin.isatty():
        raise SystemExit("Запустите ./setup.sh в интерактивном терминале.")
    if CONFIG.exists() or CONFIG.is_symlink() or APP.exists():
        raise SystemExit(f"Уже есть установка или настройки ({CONFIG}). Для обновления см. README.")
    check_install_paths()
    if os.environ.get("SECOND_BRAIN_CONFIG") or os.environ.get("SECOND_BRAIN_DATA"):
        raise SystemExit(
            "Перед первой установкой уберите SECOND_BRAIN_CONFIG и SECOND_BRAIN_DATA из окружения."
        )
    if not all(shutil.which(name) for name in ("node", "npm", "git")):
        raise SystemExit("Установите Node.js 22 с npm и Git. Затем повторите ./setup.sh.")
    version = subprocess.check_output(["node", "--version"], text=True).strip()
    if not version.startswith("v22."):
        raise SystemExit(f"Нужен Node.js 22, обнаружен {version}.")
    if subprocess.check_output(["git", "status", "--porcelain"], cwd=ROOT, text=True).strip():
        raise SystemExit("Для установки нужен чистый checkout. Скачайте проект через git clone.")
    with socket.socket() as listener:
        try:
            listener.bind(("127.0.0.1", 8765))
        except OSError:
            raise SystemExit("Порт 8765 уже занят. Освободите его перед первой установкой.") from None

    print("Second Brain — первая установка")
    storage = choose_storage()
    roots = choose_sources(Path(storage["data_dir"]))
    provider, token = choose_provider(roots)
    print("\n4. Установка")
    print("Хранилище:", storage["data_dir"])
    print("Импорт:", ", ".join(SOURCES[source][0] for source in roots) or "ручная загрузка файлов")
    print("Генерация:", PROVIDER_TITLES[provider.kind])
    if ask("Начать установку? [да/нет]", "нет").casefold() not in ("да", "д", "yes", "y"):
        return
    provision(storage, roots, provider, token)
    imported = wait_ready(storage)
    print("Second Brain готов. Открыть:", BASE_URL)
    if imported and roots:
        print("Первый импорт запущен. Прогресс виден в разделе «Источники».")
    elif roots:
        print("Выбранные источники можно загрузить кнопкой «Обновить» в интерфейсе.")
    try:
        webbrowser.open(BASE_URL)
    except OSError:
        pass  # The URL is already printed if there is no browser handler.


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, EOFError):
        raise SystemExit("\nНастройка прервана.") from None
    except (OSError, RuntimeError, subprocess.SubprocessError) as exc:
        raise SystemExit(str(exc)) from None
