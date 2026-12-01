from __future__ import annotations

import argparse
import json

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
            "seed-cache",
            "knowledge",
        ],
    )
    parser.add_argument("--source", default="all", choices=["all", *SOURCES])
    parser.add_argument("--target")
    parser.add_argument("--query", default="")
    parser.add_argument("--push", action="store_true")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    settings = Settings.load()
    if args.command == "serve":
        import uvicorn

        from .api import create_app

        uvicorn.run(create_app(settings), host="127.0.0.1", port=args.port, access_log=False)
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
    elif args.command == "restore-check":
        from .backups import restore_probe

        if args.target not in settings.backup_targets:
            parser.error("Укажите настроенный --target")
        with service.writing():
            result = restore_probe(settings, args.target)
    elif args.command == "search":
        result = service.search.search(args.query)
    else:
        result = service.run(args.command, source=args.source, push=args.push)
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
