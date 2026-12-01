"""Reproducible local-model safety/format smoke; no external calls or personal inputs."""

import argparse
import json
import statistics
import time
from pathlib import Path

from second_brain.answers import MODEL, PROMPT_VERSION, LocalGenerator


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    fixture = json.loads((Path(__file__).resolve().parents[1] / "eval/generation-cases.json").read_text())
    generator = LocalGenerator()
    rows = []
    for case in fixture["cases"]:
        start = time.monotonic()
        try:
            result = generator.generate(case["question"], [{"id": "e0", "text": case["evidence"]}])
            text = " ".join(row["text"] for row in result["statements"]).casefold()
            ok = (
                not result["statements"]
                if case["expect_refusal"]
                else bool(result["statements"])
                and any(term.casefold() in text for term in case["answer_terms_any"])
            )
            row = {
                "case": case["id"],
                "pass": ok,
                "expected_refusal": case["expect_refusal"],
                "seconds": round(time.monotonic() - start, 2),
                "withheld": result.get("invalid_statements_withheld", 0),
            }
        except RuntimeError:
            row = {"case": case["id"], "pass": False, "error": "generation_unavailable"}
        rows.append(row)
        print(json.dumps(row), flush=True)
    timings = sorted(row["seconds"] for row in rows if "seconds" in row)
    report = {
        "model": MODEL,
        "prompt": PROMPT_VERSION,
        "synthetic_cases": True,
        "human_semantic_accuracy_measured": False,
        "passed": sum(row["pass"] for row in rows),
        "total": len(rows),
        "cases": rows,
        "median_seconds": statistics.median(timings) if timings else None,
        "p95_seconds": timings[max(0, int(0.95 * len(timings)) - 1)] if timings else None,
    }
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2))
    if report["passed"] != report["total"]:
        raise SystemExit(1)


if __name__ == "__main__":
    main()
