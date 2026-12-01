"""Isolated fictional API/UI fixture for Postman and browser QA; never loads user configuration."""

import argparse
import tempfile
from pathlib import Path

import numpy as np
import uvicorn
from second_brain.api import create_app
from second_brain.retrieval import Search
from second_brain.service import Service
from second_brain.settings import Settings
from second_brain.store import connection, save_record


class Encoder:
    key = "fixture-v1"
    ready = True

    def documents(self, texts):
        return [np.array([1.0, 0.0], dtype=np.float32) for _ in texts]

    def query(self, text):
        return np.array([1.0, 0.0], dtype=np.float32)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--port", type=int, default=18765)
    args = parser.parse_args()
    if args.port == 8765 or not 1024 <= args.port <= 65535:
        raise SystemExit("Выбери отдельный тестовый порт, не основной8765")
    with tempfile.TemporaryDirectory(prefix="second-brain-fictional-") as temporary:
        settings = Settings(data_dir=Path(temporary), volume=None, roots={})
        svc = Service(settings, Search(settings, Encoder()))
        examples = [
            (
                "sample-port",
                "Example",
                "Решили использовать порт 9000. Нужно сделать проверку до 2026-11-10.",
            ),
            ("related", "Example", "Проверка сервиса использует порт 9000."),
            ("other", "Other", "Решили использовать порт 7777."),
        ]
        for name, project, text in examples:
            with svc.writing():
                with connection(settings) as conn:
                    save_record(
                        settings,
                        conn,
                        {
                            "source": "fixture",
                            "external_id": name,
                            "title": name,
                            "project": project,
                            "updated_at": "2026-11-04",
                            "messages": [{"role": "user", "text": text}],
                        },
                    )
        svc.run("knowledge", limit=100)
        svc.run("index", limit=100)
        uvicorn.run(
            create_app(settings, svc, scheduling=False), host="127.0.0.1", port=args.port, access_log=False
        )


if __name__ == "__main__":
    main()
