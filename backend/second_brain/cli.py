from __future__ import annotations

import argparse
import json
import os
from copy import deepcopy
from pathlib import Path

from .service import Service
from .settings import Settings


def main():
    parser = argparse.ArgumentParser(description="Second Brain — локальная память")
    from .sources import SOURCES

    parser.add_argument(
        "command",
        choices=[
            "serve",
            "import",
            "index",
            "search",
            "export",
            "status",
            "sources",
            "backup",
            "restore-check",
            "catalog-restore",
            "retention",
            "watch",
            "watch-install",
            "seed-cache",
            "knowledge",
        ],
    )
    parser.add_argument("--source", default="all", choices=["all", *SOURCES])
    parser.add_argument("--target")
    parser.add_argument("--query", default="")
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument(
        "--remote", action="store_true", help="Восстановить из настроенного удалённого restic"
    )
    parser.add_argument(
        "--keep-restore", action="store_true", help="Сохранить каталог пробного восстановления"
    )
    parser.add_argument("--snapshot", type=Path, help="Путь к страховочному снимку SQLite")
    parser.add_argument(
        "--apply-restore", action="store_true", help="Заменить каталог после остановки приложения"
    )
    parser.add_argument(
        "--apply-retention", action="store_true", help="Применить удаление после проверки dry-run"
    )
    parser.add_argument(
        "--notify", action="store_true", help="Показать локальное уведомление при новой проблеме"
    )
    parser.add_argument("--log-file", type=Path)
    args = parser.parse_args()
    settings = Settings.load()
    if args.command == "serve":
        import uvicorn

        from .api import create_app

        log_config = uvicorn.config.LOGGING_CONFIG
        install = Path.home() / ".local/share/second-brain"
        log_file = args.log_file
        if log_file is None and Path(__file__).resolve().is_relative_to(install.resolve()):
            log_file = install / "logs/server.log"
        if log_file:
            log_file.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            os.umask(0o077)
            log_file.touch(mode=0o600, exist_ok=True)
            log_file.chmod(0o600)
            log_config = deepcopy(log_config)
            for handler in log_config["handlers"].values():
                handler.pop("stream", None)
                handler.update(
                    {
                        "class": "logging.handlers.RotatingFileHandler",
                        "filename": str(log_file),
                        "maxBytes": 10 * 1024**2,
                        "backupCount": 3,
                        "encoding": "utf-8",
                    }
                )
            log_config["loggers"]["uvicorn.access"]["handlers"] = ["default"]
            log_config["handlers"].pop("access", None)
        uvicorn.run(
            create_app(settings), host="127.0.0.1", port=args.port, access_log=False, log_config=log_config
        )
        return
    if args.command in ("watch", "watch-install"):
        from .health import check, install_monitor

        result = (
            install_monitor(args.port)
            if args.command == "watch-install"
            else check(settings, args.port, notify=args.notify)
        )
        print(json.dumps(result, ensure_ascii=False))
        return
    service = Service(settings)
    if args.command == "seed-cache":
        with service.writing():
            result = service.search.seed_existing_cache()
        print(json.dumps(result))
        return
    if args.command == "status":
        result = service.status()
    elif args.command == "sources":
        from .sources import source_status

        result = source_status(settings)
    elif args.command == "catalog-restore":
        from .backups import restore_catalog

        if args.snapshot is None:
            parser.error("Укажите --snapshot")
        with service.writing():
            result = restore_catalog(settings, args.snapshot, apply=args.apply_restore)
    elif args.command in ("restore-check", "retention"):
        from .backups import restore_probe, retention

        if args.target not in settings.backup_targets:
            parser.error("Укажите настроенный --target")
        with service.writing():
            if args.command == "restore-check":
                result = restore_probe(settings, args.target, remote=args.remote, keep=args.keep_restore)
            else:
                result = retention(settings, args.target, apply=args.apply_retention)
    elif args.command == "search":
        result = service.search.search(args.query)
    else:
        result = service.run(args.command, source=args.source, push=args.push)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
