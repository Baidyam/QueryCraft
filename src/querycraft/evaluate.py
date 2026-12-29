"""Eval runs: ask a question set end to end, score it, and keep every run.

    querycraft eval [--repeat N] [--workers W]   run the eval set (spends LLM budget)
    querycraft eval-history                      one line per past run
    querycraft eval-diff A B                     what changed between two runs
    querycraft eval-gate                         CI check: results current, accurate, no regression

Every run is kept, never overwritten:
  eval/results/runs/<time>_<id>.json   full run: config fingerprints + every attempt
  eval/results/history.jsonl           one summary line per run (append-only)
  eval/results/latest.json             copy of the newest run
  audit.eval_runs / audit.eval_results the same in Postgres (for Grafana), and each
                                       attempt is in audit.queries with source=eval

Scoring. An attempt passes when its result matches the gold SQL's result
(lenient execution match: same row count; every gold column equals some result
column, ignoring row order and extra columns; numbers within rounding
tolerance; a text label column may use other names if it groups the rows the
same way, see _renamed_labels), or, for questions without gold SQL, when the engine did what
`expected_behavior` says (asked a clarifying question, or refused).

Repeats. LLM output varies between runs, so one run can be lucky or unlucky.
With --repeat N every question is asked N times:
  accuracy  = passed attempts / all attempts       (expected quality)
  passed    = questions that passed EVERY attempt   (reliability)
  flaky     = questions with mixed results          (where to look first)
"""

from __future__ import annotations

import datetime as dt
import json
import logging
import statistics
import uuid
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
from pathlib import Path
from typing import Any

from querycraft.audit import RequestContext, record_eval_run
from querycraft.config import Settings
from querycraft.db import QueryResult, connect, run_readonly_query
from querycraft.pipeline import QueryEngine
from querycraft.runinfo import file_fingerprint, git_dirty

log = logging.getLogger(__name__)

RESULTS_DIR = Path("eval/results")
# expected_behavior in the eval set -> AskResult.status that satisfies it
_EXPECTED_STATUS = {"clarify": "clarify", "refuse": "refused"}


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


def _is_text(values: list[Any]) -> bool:
    """A label column: strings (dates and numbers never count), not all empty."""
    return any(isinstance(v, str) for v in values) and all(
        v is None or isinstance(v, str) for v in values
    )


def results_match(
    gold_rows: list[tuple[Any, ...]], rows: list[tuple[Any, ...]], n_gold: int, n_pred: int
) -> bool:
    if len(gold_rows) != len(rows):
        return False
    pred = [sorted((_norm(r[i]) for r in rows), key=_sort_key) for i in range(n_pred)]
    matched: dict[int, int] = {}  # gold column -> first predicted column with the same values
    unmatched: list[int] = []
    for j in range(n_gold):
        gold = sorted((_norm(r[j]) for r in gold_rows), key=_sort_key)
        hit = next(
            (
                i
                for i, p in enumerate(pred)
                if all(_same(x, y) for x, y in zip(gold, p, strict=True))
            ),
            None,
        )
        if hit is None:
            unmatched.append(j)
        else:
            matched[j] = hit
    return not unmatched or _renamed_labels(gold_rows, rows, matched, unmatched, n_pred)


def _renamed_labels(
    gold_rows: list[tuple[Any, ...]],
    rows: list[tuple[Any, ...]],
    matched: dict[int, int],
    unmatched: list[int],
    n_pred: int,
) -> bool:
    """Accept gold text columns that differ only in naming: same groups, other labels.

    Example: gold `('voucher', 109.87)`, prediction `('used_voucher', 3745, 109.87)`.
    Every condition must hold, otherwise the attempt fails as before:
    * only text columns are unmatched (numbers and dates must match exactly);
    * the matched non-text columns identify each row uniquely, so gold and
      predicted rows can be paired up;
    * for each unmatched gold column, some predicted text column renames it
      one-to-one: each gold label always pairs with the same predicted label,
      and no two gold labels share one;
    * a gold label that also appears in the prediction pairs with itself, so
      swapped labels (gold 'voucher' on the other group's row) still fail.
    """
    if not all(_is_text([r[j] for r in gold_rows]) for j in unmatched):
        return False
    keys = [j for j in matched if not _is_text([r[j] for r in gold_rows])]
    if not keys:
        return False
    gold_keys = [tuple(_norm(r[j]) for j in keys) for r in gold_rows]
    pred_keys = [tuple(_norm(r[matched[j]]) for j in keys) for r in rows]
    if len(set(gold_keys)) != len(gold_keys) or sorted(map(repr, gold_keys)) != sorted(
        map(repr, pred_keys)
    ):
        return False  # rows can't be paired exactly: don't guess
    pred_row = dict(zip(pred_keys, rows, strict=True))
    paired = [(g, pred_row[k]) for g, k in zip(gold_rows, gold_keys, strict=True)]
    text_cols = [i for i in range(n_pred) if _is_text([r[i] for r in rows])]
    return all(any(_renames(paired, j, i) for i in text_cols) for j in unmatched)


def _renames(paired: list[tuple[tuple[Any, ...], tuple[Any, ...]]], j: int, i: int) -> bool:
    mapping: dict[Any, Any] = {}
    for g, p in paired:
        if mapping.setdefault(g[j], p[i]) != p[i]:
            return False
    targets = set(mapping.values())
    if len(targets) != len(mapping):
        return False
    return all(mapping[v] == v for v in mapping if v in targets)


def score_attempt(q: dict[str, Any], status: str, gold: QueryResult | None, result: Any) -> bool:
    if q.get("gold_sql"):
        return (
            status == "answered"
            and gold is not None
            and results_match(gold.rows, result.rows, len(gold.columns), len(result.columns))
        )
    return status == _EXPECTED_STATUS.get(q.get("expected_behavior", ""), "")


# ------------------------------------------------------------------ running
def run_eval(
    engine: QueryEngine,
    settings: Settings,
    questions_path: Path,
    *,
    results_dir: Path = RESULTS_DIR,
    notes: str | None = None,
    user_id: str = "eval",
    repeat: int = 1,
    workers: int = 1,
    only: set[str] | None = None,
) -> dict[str, Any]:
    """Ask every question `repeat` times, score, store the run everywhere."""
    run_id = uuid.uuid4()
    started = dt.datetime.now(dt.UTC)
    questions = [json.loads(x) for x in questions_path.read_text().splitlines() if x.strip()]
    if only:
        questions = [q for q in questions if q["id"] in only]
    ctx = RequestContext(source="eval", user_id=user_id, eval_run_id=run_id)

    # Gold results once per question (cheap, deterministic).
    gold: dict[str, QueryResult] = {}
    with connect(settings.require_reader_url()) as conn:
        for q in questions:
            if q.get("gold_sql"):
                gold[q["id"]] = run_readonly_query(
                    conn,
                    q["gold_sql"],
                    timeout_ms=settings.query_timeout_ms,
                    max_rows=settings.query_max_rows,
                )

    def attempt(q: dict[str, Any], n: int) -> dict[str, Any]:
        r = engine.ask(q["question"], ctx=ctx)
        passed = score_attempt(q, r.status, gold.get(q["id"]), r)
        return {
            "id": q["id"],
            "attempt": n,
            "difficulty": q["difficulty"],
            "tags": q.get("tags", []),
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

    jobs = [(q, n) for n in range(1, repeat + 1) for q in questions]
    records: list[dict[str, Any]] = []
    with ThreadPoolExecutor(max_workers=max(1, workers)) as pool:
        futures = [pool.submit(attempt, q, n) for q, n in jobs]
        for done, fut in enumerate(as_completed(futures), start=1):
            rec = fut.result()
            records.append(rec)
            mark = "PASS" if rec["passed"] else "FAIL"
            print(
                f"[{done:>4}/{len(jobs)}] {mark}  {rec['id']} #{rec['attempt']}  "
                f"{rec['status']:9} ${rec['cost_usd']:.5f}  {rec['question'][:70]}"
            )
    records.sort(key=lambda r: (r["id"], r["attempt"]))

    per_q = question_outcomes(records)
    latencies = [r["latency_ms"] or 0.0 for r in records]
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
        "subset": sorted(only) if only else None,
        "repeats": repeat,
        "total": len(per_q),
        "passed": sum(all(v) for v in per_q.values()),
        "flaky": sum(any(v) and not all(v) for v in per_q.values()),
        "accuracy": round(sum(r["passed"] for r in records) / len(records), 4) if records else 0.0,
        "cost_usd": round(sum(r["cost_usd"] for r in records), 9),
        "avg_latency_ms": round(statistics.fmean(latencies), 1) if latencies else None,
        "p50_latency_ms": round(statistics.median(latencies), 1) if latencies else None,
        "p95_latency_ms": round(_percentile(latencies, 0.95), 1) if latencies else None,
        "repairs": sum(r["repairs"] for r in records),
        "by_difficulty": breakdown(records, "difficulty"),
        "by_tag": breakdown(records, "tags"),
        "notes": notes,
    }
    save_run(run, records, results_dir)
    if settings.app_database_url is not None:
        try:
            record_eval_run(settings.require_app_url(), run, records)
        except Exception as e:
            log.error("eval run not stored in audit database", extra={"error": str(e)})
    return {"run": run, "results": records}


def _percentile(values: list[float], q: float) -> float:
    s = sorted(values)
    return s[min(len(s) - 1, round(q * (len(s) - 1)))]


def question_outcomes(records: list[dict[str, Any]]) -> dict[str, list[bool]]:
    """question id -> pass/fail of each attempt (older runs have one attempt)."""
    out: dict[str, list[bool]] = defaultdict(list)
    for r in records:
        out[r["id"]].append(bool(r["passed"]))
    return dict(out)


def breakdown(records: list[dict[str, Any]], key: str) -> dict[str, dict[str, Any]]:
    """Pass rate per difficulty or per tag, over attempts."""
    groups: dict[str, list[bool]] = defaultdict(list)
    for r in records:
        values = r.get(key) or []
        for v in values if isinstance(values, list) else [values]:
            groups[v].append(bool(r["passed"]))
    return {
        k: {"passed": sum(v), "attempts": len(v), "rate": round(sum(v) / len(v), 3)}
        for k, v in sorted(groups.items())
    }


# ------------------------------------------------------------------ storage
def save_run(run: dict[str, Any], records: list[dict[str, Any]], results_dir: Path) -> Path:
    runs_dir = results_dir / "runs"
    runs_dir.mkdir(parents=True, exist_ok=True)
    stamp = run["started_at"].replace(":", "").replace("-", "")[:15]
    path = runs_dir / f"{stamp}_{run['id'][:8]}.json"
    body = json.dumps({"run": run, "results": records}, indent=2, default=str)
    path.write_text(body + "\n")
    (results_dir / "latest.json").write_text(body + "\n")
    per_q = question_outcomes(records)
    by_diff = breakdown(records, "difficulty")
    summary = {
        **{k: run[k] for k in ("id", "started_at", "git_sha", "primary_model", "prompt_hash")},
        "glossary_hash": run["glossary_hash"],
        "questions_hash": run.get("questions_hash"),
        "score": f"{run['passed']}/{run['total']}",
        "accuracy": run.get("accuracy", round(run["passed"] / max(run["total"], 1), 4)),
        "repeats": run.get("repeats", 1),
        "flaky": [q for q, v in per_q.items() if any(v) and not all(v)],
        "by_difficulty": {k: f"{v['passed']}/{v['attempts']}" for k, v in by_diff.items()},
        "failed": [q for q, v in per_q.items() if not all(v)],
        "cost_usd": run["cost_usd"],
        "p50_latency_ms": run.get("p50_latency_ms"),
        "repairs": run["repairs"],
        "subset": run.get("subset"),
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
    history = [json.loads(x) for x in path.read_text().splitlines() if x.strip()]
    for h in history:  # lines written before accuracy / questions_hash existed
        if h.get("accuracy") is None:
            passed, total = (int(x) for x in h["score"].split("/"))
            h["accuracy"] = round(passed / max(total, 1), 4)
        if "questions_hash" not in h:
            run_file = results_dir / "runs" / h["file"]
            if run_file.exists():
                h["questions_hash"] = json.loads(run_file.read_text())["run"].get("questions_hash")
    return history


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
    ra = {q: all(v) for q, v in question_outcomes(a["results"]).items()}
    rb = {q: all(v) for q, v in question_outcomes(b["results"]).items()}
    common = sorted(set(ra) & set(rb))
    changed_config = {
        k: (a["run"].get(k), b["run"].get(k))
        for k in ("git_sha", "primary_model", "prompt_hash", "glossary_hash", "questions_hash")
        if a["run"].get(k) != b["run"].get(k)
    }
    return {
        "config_changes": changed_config,
        "fixed": [q for q in common if not ra[q] and rb[q]],
        "broken": [q for q in common if ra[q] and not rb[q]],
        "still_failing": [q for q in common if not ra[q] and not rb[q]],
        "only_in_a": sorted(set(ra) - set(rb)),
        "only_in_b": sorted(set(rb) - set(ra)),
        "score": (
            f"{a['run']['passed']}/{a['run']['total']}",
            f"{b['run']['passed']}/{b['run']['total']}",
        ),
        "accuracy": (_accuracy(a["run"]), _accuracy(b["run"])),
        "cost_usd": (a["run"]["cost_usd"], b["run"]["cost_usd"]),
    }


def _accuracy(run: dict[str, Any]) -> float:
    acc = run.get("accuracy")
    return float(acc) if acc is not None else run["passed"] / max(run["total"], 1)


# ------------------------------------------------------------------ CI gate
def gate(
    current: dict[str, str],
    history: list[dict[str, Any]],
    baseline: list[dict[str, Any]] | None,
    *,
    min_accuracy: float,
    max_drop: float,
) -> list[str]:
    """Problems that should fail CI (empty list = pass). No LLM calls.

    1. The latest committed run must have been made with the current prompt,
       glossary and eval set (fingerprints match): otherwise its score says
       nothing about this code, and the PR must include a fresh run.
    2. Its accuracy must be at least `min_accuracy`.
    3. It must not drop more than `max_drop` below the baseline branch's
       latest full run on the same eval set. Scores on different question sets
       are not comparable, so a changed eval set skips this check (the change
       itself is reviewed in the pull request).
    """
    full = [h for h in history if not h.get("subset")]
    if not full:
        return ["no full eval run in eval/results/history.jsonl: run `make scorecard`"]
    latest = full[-1]
    problems = []
    for key in ("prompt_hash", "glossary_hash", "questions_hash"):
        if latest.get(key) != current[key]:
            problems.append(
                f"latest eval run is stale: {key} is {latest.get(key)} but the code has "
                f"{current[key]}. Run `make scorecard` and commit eval/results/."
            )
    acc = float(latest.get("accuracy") or 0.0)
    if acc < min_accuracy:
        problems.append(f"accuracy {acc:.1%} is below the minimum {min_accuracy:.1%}")
    base_full = [
        h
        for h in (baseline or [])
        if not h.get("subset") and h.get("questions_hash") == latest.get("questions_hash")
    ]
    if base_full:
        base = float(base_full[-1].get("accuracy") or 0.0)
        if acc < base - max_drop:
            problems.append(
                f"accuracy dropped from {base:.1%} (baseline) to {acc:.1%}, "
                f"more than the allowed {max_drop:.1%}"
            )
    return problems
