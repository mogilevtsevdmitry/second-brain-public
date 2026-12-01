"""Non-sensitive retrieval evaluation. Uses the real local embedding model, not synthetic vectors."""

import json
import statistics
import tempfile
import time
from pathlib import Path

from second_brain.retrieval import Embeddings, Search
from second_brain.settings import Settings
from second_brain.store import connection, save_record

CASES = [
    (
        "migration",
        "Решили отложить миграцию до проверки восстановления резервной копии.",
        "Почему решили повременить с переездом сервера?",
    ),
    (
        "microphone",
        "После разблокировки телефона аудиосессия не возобновлялась. Исправили повторную активацию микрофона.",
        "Из-за чего диктовка переставала слышать после сна смартфона?",
    ),
    (
        "refund",
        "Возврат оплаты производится на исходную банковскую карту после отмены заказа.",
        "Как покупателю получить деньги обратно, если заказ отменён?",
    ),
    (
        "calendar",
        "Повторяющиеся встречи синхронизируем через CalDAV, учитываем часовые пояса и исключения.",
        "Как переносить регулярные события между календарями?",
    ),
    (
        "renovation",
        "Для ванной выбрали влагостойкую затирку и гидроизоляцию перед укладкой плитки.",
        "Как защитить санузел от протечек при ремонте?",
    ),
    (
        "git",
        "Работа над каждой задачей ведётся в отдельном worktree. После создания PR ветка сохраняется на сервере.",
        "Где разрабатывать независимые изменения, чтобы они не мешали друг другу?",
    ),
    (
        "key",
        "API-ключи храним в защищённом хранилище, секреты исключены из резервных текстовых копий.",
        "Куда положить токены, чтобы они не оказались на GitHub?",
    ),
    ("exact", "Ошибка ERS-92199: недоступна замена разрешения. Исправление подтверждено.", "ERS-92199"),
]


def main():
    production = Settings.load()
    embedder = Embeddings(production)
    cold = time.perf_counter()
    embedder.query("проверка готовности")
    cold_ms = (time.perf_counter() - cold) * 1000
    with tempfile.TemporaryDirectory(dir=production.data_dir / "snapshots", prefix="search-eval-") as tmp:
        settings = Settings(data_dir=Path(tmp), volume=None)
        with connection(settings) as conn:
            for key, text, _ in CASES:
                save_record(
                    settings,
                    conn,
                    {
                        "source": "evaluation",
                        "external_id": key,
                        "title": key,
                        "project": "Evaluation",
                        "updated_at": "2026-11-03",
                        "messages": [{"role": "user", "text": text}],
                    },
                )
        search = Search(settings, embedder)
        search.index_pending()
        output = []
        for key, _, query in CASES:
            row = {"case": key}
            for mode in ("lexical", "hybrid"):
                result = search.search(query, mode=mode)
                titles = [r["title"] for r in result["results"]]
                row[mode] = {
                    "rank": titles.index(key) + 1 if key in titles else None,
                    "elapsed_ms": result["elapsed_ms"],
                }
            output.append(row)
        timings = sorted(row["hybrid"]["elapsed_ms"] for row in output)
        report = {
            "model": production.model,
            "cold_start_ms": round(cold_ms),
            "cases": output,
            "hybrid_recall_at_3": sum(
                bool(row["hybrid"]["rank"] and row["hybrid"]["rank"] <= 3) for row in output
            )
            / len(output),
            "hybrid_p95_ms_small_corpus": timings[-1],
            "hybrid_median_ms_small_corpus": statistics.median(timings),
            "note": "Small non-sensitive smoke corpus; not a full-scale performance acceptance.",
        }
        target = production.data_dir / "operations/search-evaluation.json"
        target.write_text(json.dumps(report, indent=2, ensure_ascii=False))
        print(json.dumps(report, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    main()
