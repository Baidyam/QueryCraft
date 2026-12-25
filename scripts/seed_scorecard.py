"""Run the seed questions through the live engine and score them against gold SQL.

This is a small, interim scorecard (Phase B). Phase C replaces it with the full
eval harness: 150+ questions, repeated runs and a CI gate.

Each question is asked end to end (prompt -> LLM -> guard -> Postgres -> answer).
A question passes when:
  - it has gold SQL, the engine answered, and the result matches the gold result
    (lenient execution match: same row count; every gold column equals some
    result column, ignoring row order and extra columns; numbers within
    rounding tolerance), or
  - it has no gold SQL and the engine did what `expected_behavior` says
    (for example, asked a clarifying question).

This spends real money (about $0.01 for 15 questions) and counts against the
LLM budget.

Usage:
    python scripts/seed_scorecard.py [--out eval/results/seed_scorecard.json]
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
from decimal import Decimal
from pathlib import Path
from typing import Any

from querycraft.config import Settings
from querycraft.db import connect, run_readonly_query
from querycraft.pipeline import build_engine


def _norm(v: Any) -> Any:
    if isinstance(v, (Decimal, float)):
        return round(float(v), 2)
    if isinstance(v, (dt.date, dt.datetime)):
        return str(v)[:10]
    return v


def _same(a: Any, b: Any) -> bool:
    if isinstance(a, float) and isinstance(b, float):
        return abs(a - b) <= max(0.051, 0.005 * abs(a))
    return bool(a == b)


def _sort_key(v: Any) -> tuple[bool, str, Any]:
    return (v is None, type(v).__name__, v if v is not None else 0)


def results_match(
    gold_rows: list[tuple[Any, ...]], rows: list[tuple[Any, ...]], n_gold: int, n_pred: int
) -> bool:
    if len(gold_rows) != len(rows):
        return False
    pred = [sorted((_norm(r[i]) for r in rows), key=_sort_key) for i in range(n_pred)]
    for j in range(n_gold):
        gold = sorted((_norm(r[j]) for r in gold_rows), key=_sort_key)
        if not any(all(_same(x, y) for x, y in zip(gold, p, strict=True)) for p in pred):
            return False
    return True


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--questions", default="eval/seed_questions.jsonl")
    ap.add_argument("--out", default="eval/results/seed_scorecard.json")
    args = ap.parse_args()

    settings = Settings()
    engine = build_engine(settings)
    questions = [json.loads(line) for line in Path(args.questions).read_text().splitlines() if line]
    records: list[dict[str, Any]] = []
    with connect(settings.require_reader_url()) as conn:
        for q in questions:
            r = engine.ask(q["question"])
            if q.get("gold_sql"):
                gold = run_readonly_query(
                    conn,
                    q["gold_sql"],
                    timeout_ms=settings.query_timeout_ms,
                    max_rows=settings.query_max_rows,
                )
                passed = r.status == "answered" and results_match(
                    gold.rows, r.rows, len(gold.columns), len(r.columns)
                )
            else:
                passed = r.status == q.get("expected_behavior")
            records.append(
                {
                    "id": q["id"],
                    "difficulty": q["difficulty"],
                    "question": q["question"],
                    "status": r.status,
                    "passed": passed,
                    "repairs": r.repairs,
                    "cost_usd": r.usage.cost_usd,
                    "latency_ms": r.timings_ms.get("total"),
                    "models": r.usage.models,
                    "sql": r.sql,
                    "answer": r.answer,
                    "clarifying_question": r.clarifying_question,
                    "error": r.error,
                }
            )
            mark = "PASS" if passed else "FAIL"
            print(f"{mark}  {q['id']}  {r.status:9} ${r.usage.cost_usd:.5f}  {q['question']}")

    n = len(records)
    passed_n = sum(rec["passed"] for rec in records)
    summary = {
        "run_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "provider": settings.llm_provider,
        "passed": passed_n,
        "total": n,
        "total_cost_usd": round(sum(rec["cost_usd"] for rec in records), 6),
        "avg_latency_ms": round(sum(rec["latency_ms"] or 0 for rec in records) / n, 1),
        "repairs": sum(rec["repairs"] for rec in records),
    }
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"summary": summary, "results": records}, indent=2, default=str))
    print(f"\n{passed_n}/{n} passed, ${summary['total_cost_usd']:.4f}, wrote {out}")


if __name__ == "__main__":
    main()
