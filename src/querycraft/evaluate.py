"""Eval runs: ask a question set end to end, score it, and keep every run.

    querycraft eval                 run eval/seed_questions.jsonl (spends LLM budget)
    querycraft eval-history         one line per past run
    querycraft eval-diff A B        what changed between two runs

Every run is kept, never overwritten:
  eval/results/runs/<time>_<id>.json   full run: config fingerprints + every question
  eval/results/history.jsonl           one summary line per run (append-only)
  eval/results/latest.json             copy of the newest run
  audit.eval_runs / audit.eval_results the same in Postgres (for Grafana), and each
                                       question is in audit.queries with source=eval

A question passes when its result matches the gold SQL's result (lenient
execution match: same row count; every gold column equals some result column,
ignoring row order and extra columns; numbers within rounding tolerance), or,
for questions without gold SQL, when the engine did what `expected_behavior`
says (for example, asked a clarifying question).
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
import uuid
from decimal import Decimal
from pathlib import Path
from typing import Any

from querycraft.audit import RequestContext, record_eval_run
from querycraft.config import Settings
from querycraft.db import connect, run_readonly_query
from querycraft.pipeline import QueryEngine
from querycraft.runinfo import file_fingerprint, git_dirty

log = logging.getLogger(__name__)

RESULTS_DIR = Path("eval/results")


# ------------------------------------------------------------------ scoring
def _norm(v: Any) -> Any:
    if isinstance(v, Decimal | float):
        return round(float(v), 2)
    if isinstance(v, dt.date | dt.datetime):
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


# ------------------------------------------------------------------ running
def run_eval(
    engine: QueryEngine,
    settings: Settings,
    questions_path: Path,
    *,
    results_dir: Path = RESULTS_DIR,
    notes: str | None = None,
    user_id: str = "eval",
) -> dict[str, Any]:
    """Ask every question, score it, store the run everywhere. Returns the run."""
    run_id = uuid.uuid4()
    started = dt.datetime.now(dt.UTC)
    questions = [json.loads(x) for x in questions_path.read_text().splitlines() if x.strip()]
    ctx = RequestContext(source="eval", user_id=user_id, eval_run_id=run_id)
    records: list[dict[str, Any]] = []
    with connect(settings.require_reader_url()) as conn:
        for q in questions:
            r = engine.ask(q["question"], ctx=ctx)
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
                    "query_id": str(r.query_id) if r.audited else None,
                    "trace_id": r.trace_id,
                }
            )
            mark = "PASS" if passed else "FAIL"
            print(f"{mark}  {q['id']}  {r.status:9} ${r.usage.cost_usd:.5f}  {q['question']}")

    latencies = [rec["latency_ms"] or 0.0 for rec in records]
    run = {
        "id": str(run_id),
        "started_at": started.isoformat(timespec="seconds"),
        "finished_at": dt.datetime.now(dt.UTC).isoformat(timespec="seconds"),
        "git_sha": engine.info.git_sha,
        "git_dirty": git_dirty(),
        "llm_provider": engine.info.llm_provider,
        "primary_model": engine.info.primary_model,
        "prompt_hash": engine.info.prompt_hash,
        "glossary_hash": engine.info.glossary_hash,
        "questions_file": str(questions_path),
        "questions_hash": file_fingerprint(questions_path),
        "total": len(records),
        "passed": sum(rec["passed"] for rec in records),
        "cost_usd": round(sum(rec["cost_usd"] for rec in records), 9),
        "avg_latency_ms": round(statistics.fmean(latencies), 1) if latencies else None,
        "p50_latency_ms": round(statistics.median(latencies), 1) if latencies else None,
        "repairs": sum(rec["repairs"] for rec in records),
        "notes": notes,
    }
    save_run(run, records, results_dir)
    if settings.app_database_url is not None:
        try:
            record_eval_run(settings.require_app_url(), run, records)
        except Exception as e:
            log.error("eval run not stored in audit database", extra={"error": str(e)})
    return {"run": run, "results": records}


# ------------------------------------------------------------------ storage
def _by_difficulty(records: list[dict[str, Any]]) -> dict[str, str]:
    groups: dict[str, list[bool]] = {}
    for rec in records:
        groups.setdefault(rec["difficulty"], []).append(bool(rec["passed"]))
    return {k: f"{sum(v)}/{len(v)}" for k, v in sorted(groups.items())}


def save_run(run: dict[str, Any], records: list[dict[str, Any]], results_dir: Path) -> Path:
    runs_dir = results_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = run["started_at"].replace(":", "").replace("-", "")[:15]
    path = runs_dir / f"{stamp}_{run['id'][:8]}.json"
    body = json.dumps({"run": run, "results": records}, indent=2, default=str)
    path.write_text(body + "\n")
    (results_dir / "latest.json").write_text(body + "\n")
    summary = {
        **{k: run[k] for k in ("id", "started_at", "git_sha", "primary_model", "prompt_hash")},
        "glossary_hash": run["glossary_hash"],
        "score": f"{run['passed']}/{run['total']}",
        "by_difficulty": _by_difficulty(records),
        "failed": [r["id"] for r in records if not r["passed"]],
        "cost_usd": run["cost_usd"],
        "p50_latency_ms": run.get("p50_latency_ms"),
        "repairs": run["repairs"],
        "file": path.name,
        "notes": run.get("notes"),
    }
    with (results_dir / "history.jsonl").open("a") as f:
        f.write(json.dumps(summary, default=str) + "\n")
    return path


def load_history(results_dir: Path = RESULTS_DIR) -> list[dict[str, Any]]:
    path = results_dir / "history.jsonl"
    if not path.exists():
        return []
    return [json.loads(x) for x in path.read_text().splitlines() if x.strip()]


def find_run(ref: str, results_dir: Path = RESULTS_DIR) -> dict[str, Any]:
    """Load a run by id prefix, file name, or 'latest' / 'previous'."""
    history = load_history(results_dir)
    if ref in ("latest", "previous"):
        idx = -1 if ref == "latest" else -2
        if len(history) < abs(idx):
            raise FileNotFoundError(f"not enough runs in history for '{ref}'")
        ref = history[idx]["file"]
    matches = [h["file"] for h in history if h["id"].startswith(ref) or h["file"] == ref]
    if len(matches) != 1:
        raise FileNotFoundError(f"run '{ref}' not found (or ambiguous) in {results_dir}")
    data: dict[str, Any] = json.loads((results_dir / "runs" / matches[0]).read_text())
    return data


def diff_runs(a: dict[str, Any], b: dict[str, Any]) -> dict[str, Any]:
    ra = {r["id"]: r for r in a["results"]}
    rb = {r["id"]: r for r in b["results"]}
    common = sorted(set(ra) & set(rb))
    changed_config = {
        k: (a["run"].get(k), b["run"].get(k))
        for k in ("git_sha", "primary_model", "prompt_hash", "glossary_hash", "questions_hash")
        if a["run"].get(k) != b["run"].get(k)
    }
    return {
        "config_changes": changed_config,
        "fixed": [q for q in common if not ra[q]["passed"] and rb[q]["passed"]],
        "broken": [q for q in common if ra[q]["passed"] and not rb[q]["passed"]],
        "still_failing": [q for q in common if not ra[q]["passed"] and not rb[q]["passed"]],
        "only_in_a": sorted(set(ra) - set(rb)),
        "only_in_b": sorted(set(rb) - set(ra)),
        "score": (
            f"{a['run']['passed']}/{a['run']['total']}",
            f"{b['run']['passed']}/{b['run']['total']}",
        ),
        "cost_usd": (a["run"]["cost_usd"], b["run"]["cost_usd"]),
    }
