"""Provision public offline ranking weights; never called by a private search request."""

import json
import os
from pathlib import Path

from fastembed.rerank.cross_encoder import TextCrossEncoder
from second_brain.ranking import MODEL
from second_brain.settings import Settings


def main():
    os.environ["HF_HUB_DISABLE_IMPLICIT_TOKEN"] = "1"
    settings = Settings.load()
    settings.check_storage()
    directory = settings.data_dir / "models/rerank"
    directory.mkdir(parents=True, exist_ok=True)
    model = TextCrossEncoder(MODEL, cache_dir=str(directory), threads=4)
    scores = list(
        model.rerank(
            query="Какой порт выбран?",
            documents=["Для сервиса выбран порт 9000.", "Обсудили ремонт ванной."],
            batch_size=2,
        )
    )
    if len(scores) != 2 or scores[0] <= scores[1]:
        raise SystemExit("Контрольная проверка локальной модели не пройдена")
    path = Path(model.model._model_dir).resolve()
    if not path.is_relative_to(directory.resolve()):
        raise SystemExit("Неверный каталог загруженной модели")
    temporary = directory / "ready.tmp"
    temporary.write_text(json.dumps({"model": MODEL, "path": str(path)}))
    temporary.replace(directory / "ready.json")
    print(json.dumps({"model": MODEL, "ready": True, "private_text_sent": False}))


if __name__ == "__main__":
    main()
