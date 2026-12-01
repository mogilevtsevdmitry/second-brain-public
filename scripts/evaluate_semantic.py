"""Synthetic local-model card selection/classification smoke, not human production accuracy."""

import argparse
import json
import time
from pathlib import Path

from second_brain.answers import MODEL, SEMANTIC_PROMPT_VERSION, LocalGenerator
from second_brain.exporter import redact
from second_brain.workspace import natural_quote


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True, type=Path)
    args = parser.parse_args()
    cases = json.loads((Path(__file__).resolve().parents[1] / "eval/semantic-cases.json").read_text())[
        "cases"
    ]
    generator = LocalGenerator(cards=True)
    rows = []
    for case in cases:
        start = time.monotonic()
        try:
            result = generator.generate(
                "Выдели решения, обязательства и полезные знания из этих фрагментов.",
                [{"id": "e0", "text": case["text"], "role": "user"}],
            )
            accepted = [
                s
                for s in result["statements"]
                if 24 <= len(s["text"]) <= 700
                and natural_quote(case["text"], s["text"])
                and redact(s["text"]) == s["text"]
            ]
            kinds = [s["kind"] for s in accepted]
            expected = case["kind"]
            ok = (
                (expected in kinds or (expected == "note" and "status" in kinds))
                if expected
                else not accepted
            )
            row = {
                "case": case["id"],
                "pass": ok,
                "kinds": kinds,
                "seconds": round(time.monotonic() - start, 2),
            }
        except RuntimeError:
            row = {"case": case["id"], "pass": False, "error": "model_unavailable"}
        rows.append(row)
        print(json.dumps(row), flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(
        json.dumps(
            {
                "model": MODEL,
                "prompt": SEMANTIC_PROMPT_VERSION,
                "cases": rows,
                "passed": sum(r["pass"] for r in rows),
                "total": len(rows),
                "synthetic": True,
                "human_independent_accuracy": False,
            },
            indent=2,
        )
    )
    if not all(r["pass"] for r in rows):
        raise SystemExit(1)


if __name__ == "__main__":
    main()
