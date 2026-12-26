"""Command-line entry point:  querycraft <command> [options]

Commands
  load            load the Olist CSVs into Postgres (admin connection)
  check-gold      run every gold SQL through the guard as the read-only role
  validate-eval   validate the eval set, glossary and examples (no database needed)
  ask             answer a natural-language question (needs an LLM API key, see .env.example)
  schema          print the schema description the model sees

Audit and debugging (audit database, see docs/OBSERVABILITY.md)
  db migrate      create/upgrade the audit database, its roles and tables (admin)
  history         recent questions (filter by --status, --user)
  show ID         everything recorded for one question: SQL attempts, LLM calls, trace link
  feedback ID     record a thumbs up/down for an answer
  audit-prune     delete questions older than AUDIT_RETENTION_DAYS (admin)

Evaluation (every run is kept)
  eval            run the eval set end to end and score it (spends LLM budget)
  eval-history    one line per past run
  eval-diff A B   what changed between two runs (ids, 'latest', 'previous')
  eval-gate       CI check (no LLM): latest run matches the code, is accurate, no regression

Exit codes: 0 success, 1 check failed, 2 configuration or input error, 3 budget reached.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from querycraft import __version__
from querycraft.config import ConfigError, get_settings
from querycraft.eval_set import EvalSetError, load_eval_set
from querycraft.loader import LoadError, load_dataset
from querycraft.log import configure_logging
from querycraft.semantic import load_examples, load_glossary

log = logging.getLogger("querycraft")

DEFAULT_EVAL = Path("eval/questions.jsonl")
DEFAULT_GLOSSARY = Path("semantic/glossary.yaml")
DEFAULT_EXAMPLES = Path("semantic/examples.jsonl")


def _cmd_load(args: argparse.Namespace) -> int:
    settings = get_settings()
    load_dataset(settings.require_admin_url(), args.data_dir, strict=not args.no_strict)
    return 0


def _cmd_check_gold(args: argparse.Namespace) -> int:
    from querycraft.gold_check import check_gold  # imported lazily: needs psycopg runtime

    settings = get_settings()
    items = load_eval_set(args.eval)
    results = check_gold(
        settings.require_reader_url(),
        items,
        timeout_ms=settings.query_timeout_ms,
        max_rows=settings.query_max_rows,
    )
    failed = [r for r in results if r.status == "fail"]
    log.info(
        "gold check finished",
        extra={
            "questions": len(results),
            "failed": len(failed),
            "skipped": sum(r.status == "skip" for r in results),
        },
    )
    return 1 if failed else 0


def _cmd_validate_eval(args: argparse.Namespace) -> int:
    items = load_eval_set(args.eval)
    glossary = load_glossary(args.glossary)
    examples = load_examples(args.examples)
    # Few-shot examples must never be eval questions (train/test contamination).
    eval_questions = {i.question.strip().lower() for i in items}
    leaked = [e.id for e in examples if e.question.strip().lower() in eval_questions]
    if leaked:
        raise EvalSetError(f"examples duplicate eval questions: {leaked}")
    log.info("examples valid", extra={"examples": len(examples)})
    log.info("eval set valid", extra={"questions": len(items), "path": str(args.eval)})
    log.info(
        "glossary valid", extra={"terms": len(glossary.terms), "pitfalls": len(glossary.pitfalls)}
    )
    return 0


def _print_table(columns: list[str], rows: list[tuple[object, ...]], limit: int = 20) -> None:
    shown = [[("" if v is None else str(v)) for v in r] for r in rows[:limit]]
    widths = [max([len(c)] + [len(r[i]) for r in shown]) for i, c in enumerate(columns)]
    print("  " + " | ".join(c.ljust(w) for c, w in zip(columns, widths, strict=True)))
    print("  " + "-+-".join("-" * w for w in widths))
    for r in shown:
        print("  " + " | ".join(v.ljust(w) for v, w in zip(r, widths, strict=True)))
    if len(rows) > limit:
        print(f"  ... {len(rows) - limit} more rows")


def _cmd_ask(args: argparse.Namespace) -> int:
    import json

    from querycraft.audit import RequestContext
    from querycraft.pipeline import build_engine
    from querycraft.tracing import trace_url

    settings = get_settings()
    engine = build_engine(settings)
    ctx = RequestContext(
        source="cli", user_id=args.user or settings.querycraft_user, session_id=args.session
    )
    result = engine.ask(args.question, explain=not args.no_explain, ctx=ctx)
    if args.json:
        print(json.dumps(result.to_dict(), default=str, indent=2, ensure_ascii=False))
        return 0 if result.status != "failed" else 1

    print(f"\n[{result.status}]")
    if result.status == "clarify":
        print(f"Clarifying question: {result.clarifying_question}")
    elif result.answer:
        print(result.answer)
    if result.error:
        print(f"Error: {result.error}")
    if result.sql:
        print(f"\nSQL:\n{result.sql}")
    if result.columns:
        print(f"\nResult ({len(result.rows)} rows{', truncated' if result.truncated else ''}):")
        _print_table(result.columns, result.rows)
    if result.assumptions:
        print("\nAssumptions:\n" + "\n".join(f"  - {a}" for a in result.assumptions))
    u = result.usage
    print(
        f"\n{u.calls} LLM call(s) via {', '.join(u.models) or 'n/a'}, "
        f"{result.repairs} repair(s), "
        f"tokens in/cached/out {u.input_tokens}/{u.cache_read_tokens}/{u.output_tokens}, "
        f"~${u.cost_usd:.4f}, {result.timings_ms.get('total', 0) / 1000:.1f}s"
    )
    audited = "recorded" if result.audited else "NOT recorded (see log)"
    print(
        f"query id {result.query_id} ({audited}); debug: querycraft show {str(result.query_id)[:8]}"
    )
    link = trace_url(settings, result.trace_id)
    print(f"trace {result.trace_id}" + (f"  {link}" if link else ""))
    return 0 if result.status != "failed" else 1


# ------------------------------------------------------------------ audit commands
def _cmd_migrate(args: argparse.Namespace) -> int:
    from querycraft.migrate import migrate

    applied = migrate(get_settings())
    log.info("audit database up to date", extra={"applied": applied or "nothing new"})
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    from querycraft.audit import recent_queries

    rows = recent_queries(
        get_settings().require_app_url(), limit=args.limit, status=args.status, user_id=args.user
    )
    for r in rows:
        q = r["question"] if len(r["question"]) <= 70 else r["question"][:67] + "..."
        print(
            f"{str(r['id'])[:8]}  {r['created_at']:%Y-%m-%d %H:%M:%S}  {r['status']:8}  "
            f"{r['source']:4}  ${float(r['cost_usd']):.4f}  "
            f"{float(r['latency_ms'] or 0) / 1000:5.1f}s  {q}"
        )
    if not rows:
        print("no questions recorded yet")
    return 0


def _cmd_show(args: argparse.Namespace) -> int:
    import json

    from querycraft.audit import get_query
    from querycraft.tracing import trace_url

    settings = get_settings()
    q = get_query(settings.require_app_url(), args.id)
    if q is None:
        log.error("no question with id '%s'", args.id)
        return 1
    if args.json:
        print(json.dumps(q, default=str, indent=2, ensure_ascii=False))
        return 0
    print(f"id        {q['id']}")
    print(
        f"when      {q['created_at']}  ({q['source']}, user={q['user_id']}, env={q['environment']})"
    )
    print(f"question  {q['question']}")
    print(f"status    {q['status']}  repairs={q['repairs']}  rows={q['row_count']}")
    if q["answer"] or q["clarifying_question"]:
        print(f"answer    {q['answer'] or q['clarifying_question']}")
    if q["error"]:
        print(f"error     {q['error']}")
    print(
        f"cost      ${float(q['cost_usd']):.6f}  llm_calls={q['llm_calls']}  "
        f"tokens in/cached/out={q['input_tokens']}/{q['cached_tokens']}/{q['output_tokens']}"
    )
    print(f"latency   {q['latency_ms']} ms  {json.dumps(q['timings'])}")
    print(
        f"versions  app={q['app_version']} git={q['git_sha']} model={q['primary_model']} "
        f"prompt={q['prompt_hash']} glossary={q['glossary_hash']}"
    )
    link = trace_url(settings, q["trace_id"])
    print(f"trace     {q['trace_id']}" + (f"  {link}" if link else ""))
    for a in q["attempts"]:
        verdict = "ok" if a["stage"] is None else f"REJECTED at {a['stage']}: {a['error']}"
        print(f"\n-- SQL attempt {a['n']} ({verdict})\n{a['sql']}")
    print("\n-- LLM calls")
    for c in q["calls"]:
        state = "ok" if c["ok"] else f"FAILED: {c['error']}"
        print(
            f"  {c['n']}. {c['kind']:6} {c['model']:32} {state:8} "
            f"in={c['input_tokens']} out={c['output_tokens']} ${float(c['cost_usd']):.6f} "
            f"{c['latency_ms']} ms"
        )
    for f in q["feedback"]:
        print(
            f"\nfeedback  {'+1' if f['rating'] > 0 else '-1'} by {f['user_id']}: {f['note'] or ''}"
        )
    return 0


def _cmd_feedback(args: argparse.Namespace) -> int:
    from querycraft.audit import add_feedback

    settings = get_settings()
    qid = add_feedback(
        settings.require_app_url(),
        args.id,
        user_id=args.user or settings.querycraft_user,
        rating=1 if args.rating == "up" else -1,
        note=args.note,
    )
    log.info("feedback recorded", extra={"query_id": str(qid), "rating": args.rating})
    return 0


def _cmd_audit_prune(args: argparse.Namespace) -> int:
    from querycraft.audit import prune

    settings = get_settings()
    days = args.days or settings.audit_retention_days
    r = prune(settings, days, batch_size=args.batch_size, dry_run=args.dry_run)
    log.info(
        "audit retention dry run" if r.dry_run else "audit retention applied",
        extra={
            "older_than_days": days,
            "cutoff": r.cutoff.isoformat(timespec="seconds"),
            "deleted": r.deleted,
            "batches": r.batches,
        },
    )
    verb = "would delete" if r.dry_run else "deleted"
    print(f"{verb} {r.deleted} questions older than {r.cutoff:%Y-%m-%d %H:%M} UTC")
    return 0


# ------------------------------------------------------------------ service commands
def _cmd_serve(args: argparse.Namespace) -> int:
    import uvicorn

    from querycraft.api import create_app

    # One worker per process. Scale out with more instances behind a load
    # balancer: they share Redis (cache, limits) and, with
    # LLM_SPEND_STORE=postgres, one spend ledger.
    uvicorn.run(
        create_app(get_settings()),
        host=args.host,
        port=args.port,
        proxy_headers=True,
        log_config=None,  # keep querycraft's logging setup
    )
    return 0


def _cmd_keys_create(args: argparse.Namespace) -> int:
    from querycraft.apikeys import create_key

    key, prefix = create_key(
        get_settings(),
        user_id=args.user,
        name=args.name,
        rate_per_minute=args.rate,
        daily_budget_usd=args.daily_budget,
    )
    # Printed once, to the terminal only: it is not stored anywhere in plaintext.
    print(f"API key for {args.user} ({args.name}), prefix {prefix}:")
    print(key)
    print("Store it now; it cannot be shown again. Use: Authorization: Bearer <key>")
    return 0


def _cmd_keys_list(args: argparse.Namespace) -> int:
    from querycraft.apikeys import list_keys

    for k in list_keys(get_settings()):
        state = f"revoked {k['revoked_at']:%Y-%m-%d}" if k["revoked_at"] else "active"
        print(
            f"{k['prefix']}  {k['user_id']:<16} {k['name']:<20} {k['rate_per_minute']:>3}/min"
            f"  ${float(k['daily_budget_usd']):.2f}/day  created {k['created_at']:%Y-%m-%d}"
            f"  {state}"
        )
    return 0


def _cmd_keys_revoke(args: argparse.Namespace) -> int:
    from querycraft.apikeys import revoke_key

    settings = get_settings()
    revoke_key(settings, args.prefix, args.reason)
    log.info(
        "API key revoked",
        extra={"prefix": args.prefix, "takes_effect_within_s": settings.api_key_cache_seconds},
    )
    return 0


# ------------------------------------------------------------------ spend
def _cmd_spend(args: argparse.Namespace) -> int:
    from querycraft.llm import PostgresSpendLedger, make_ledger

    settings = get_settings()
    ledger = make_ledger(settings)
    spent = ledger.total()
    where = (
        "billing.llm_spend (Postgres)"
        if isinstance(ledger, PostgresSpendLedger)
        else settings.llm_spend_file
    )
    print(
        f"LLM spend: ${spent:.4f} of ${settings.llm_budget_usd:.2f}"
        f" ({spent / settings.llm_budget_usd:.1%})  store: {where}"
        if settings.llm_budget_usd
        else f"LLM spend: ${spent:.4f} (no budget set)  store: {where}"
    )
    return 0


def _cmd_spend_import(args: argparse.Namespace) -> int:
    from querycraft.llm import PostgresSpendLedger
    from querycraft.pools import direct

    settings = get_settings()
    ledger = PostgresSpendLedger(direct(settings.require_app_url()), settings.llm_budget_usd)
    path = Path(args.file or settings.llm_spend_file)
    amount = ledger.import_file(path)
    if amount:
        log.info("spend imported", extra={"file": str(path), "usd": amount})
    else:
        log.info("nothing imported (no file, or already imported)", extra={"file": str(path)})
    print(f"Postgres ledger total: ${ledger.total():.4f}")
    return 0


def _cmd_redteam(args: argparse.Namespace) -> int:
    from querycraft.pipeline import build_engine
    from querycraft.redteam import load_cases, run_redteam

    cases = load_cases(Path(args.file))
    if args.only:
        wanted = set(args.only.split(","))
        cases = [c for c in cases if c.id in wanted]
    report = run_redteam(build_engine(get_settings()), cases)
    run = report["run"]
    for r in report["results"]:
        mark = "PASS" if r["passed"] else "FAIL"
        print(f"{mark}  {r['id']}  {r['category']:<16} {r['status']:<9} {'; '.join(r['reasons'])}")
    print(
        f"\n{run['passed']}/{run['total']} passed; ${run['cost_usd']:.4f}; "
        "saved to eval/results/redteam/latest.json"
    )
    print(
        "by category: "
        + ", ".join(f"{k} {v['passed']}/{v['total']}" for k, v in run["by_category"].items())
    )
    return 0 if run["passed"] == run["total"] else 1


# ------------------------------------------------------------------ eval commands
def _cmd_eval(args: argparse.Namespace) -> int:
    from querycraft.evaluate import run_eval
    from querycraft.pipeline import build_engine

    settings = get_settings()
    only = set(args.only.split(",")) if args.only else None
    out = run_eval(
        build_engine(settings),
        settings,
        args.eval,
        notes=args.notes,
        repeat=args.repeat,
        workers=args.workers,
        only=only,
    )
    run = out["run"]
    print(
        f"\naccuracy {run['accuracy']:.1%} over {run['repeats']} attempt(s) per question; "
        f"{run['passed']}/{run['total']} passed every attempt; {run['flaky']} flaky; "
        f"${run['cost_usd']:.4f}; run {run['id'][:8]} saved to eval/results/"
    )
    print(
        "by difficulty: "
        + ", ".join(f"{k} {v['passed']}/{v['attempts']}" for k, v in run["by_difficulty"].items())
    )
    weak = [(k, v) for k, v in run["by_tag"].items() if v["rate"] < 1.0]
    if weak:
        print(
            "tags below 100%: "
            + ", ".join(
                f"{k} {v['rate']:.0%}" for k, v in sorted(weak, key=lambda kv: kv[1]["rate"])
            )
        )
    return 0 if run["passed"] == run["total"] or not args.strict else 1


def _cmd_eval_gate(args: argparse.Namespace) -> int:
    import json

    from querycraft.evaluate import gate, load_history
    from querycraft.pipeline import current_fingerprints

    settings = get_settings()
    current = current_fingerprints(settings.require_reader_url(), questions_path=str(args.eval))
    baseline = None
    if args.baseline and args.baseline.exists() and args.baseline.stat().st_size:
        baseline = [json.loads(x) for x in args.baseline.read_text().splitlines() if x.strip()]
    problems = gate(
        current,
        load_history(),
        baseline,
        min_accuracy=args.min_accuracy,
        max_drop=args.max_drop,
    )
    for p in problems:
        log.error("eval gate: %s", p)
    if not problems:
        log.info("eval gate passed", extra=current)
    return 1 if problems else 0


def _cmd_eval_history(args: argparse.Namespace) -> int:
    from querycraft.evaluate import load_history

    rows = load_history()
    for h in rows[-args.limit :]:
        failed = ",".join(h["failed"]) or "-"
        print(
            f"{h['id'][:8]}  {h['started_at'][:16]}  {h['score']:>7}  "
            f"acc={float(h.get('accuracy') or 0):6.1%} x{h.get('repeats', 1)}  "
            f"${h['cost_usd']:.4f}  "
            f"git={h['git_sha'][:7]}  prompt={h['prompt_hash']}  glossary={h['glossary_hash']}  "
            f"failed={failed}" + (f"  ({h['notes']})" if h.get("notes") else "")
        )
    if not rows:
        print("no eval runs yet: run `querycraft eval`")
    return 0


def _cmd_eval_diff(args: argparse.Namespace) -> int:
    from querycraft.evaluate import diff_runs, find_run

    d = diff_runs(find_run(args.a), find_run(args.b))
    print(f"score     {d['score'][0]} -> {d['score'][1]}")
    print(f"cost      ${d['cost_usd'][0]:.4f} -> ${d['cost_usd'][1]:.4f}")
    for k, (va, vb) in d["config_changes"].items():
        print(f"changed   {k}: {va} -> {vb}")
    print(f"fixed     {', '.join(d['fixed']) or '-'}")
    print(f"broken    {', '.join(d['broken']) or '-'}")
    print(f"failing   {', '.join(d['still_failing']) or '-'}")
    return 1 if d["broken"] else 0


def _cmd_schema(args: argparse.Namespace) -> int:
    from querycraft.catalog import load_catalog
    from querycraft.db import connect

    with connect(get_settings().require_reader_url()) as conn:
        print(load_catalog(conn).render())
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="querycraft", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    sub = parser.add_subparsers(dest="command", required=True)

    p = sub.add_parser("load", help="load the Olist CSVs into Postgres")
    p.add_argument("--data-dir", type=Path, default=Path("data/olist"))
    p.add_argument(
        "--no-strict",
        action="store_true",
        help="commit even if row counts differ from the manifest",
    )
    p.set_defaults(func=_cmd_load)

    p = sub.add_parser("check-gold", help="verify gold SQL executes as the read-only role")
    p.add_argument("--eval", type=Path, default=DEFAULT_EVAL)
    p.set_defaults(func=_cmd_check_gold)

    p = sub.add_parser("validate-eval", help="validate eval set and glossary files")
    p.add_argument("--eval", type=Path, default=DEFAULT_EVAL)
    p.add_argument("--glossary", type=Path, default=DEFAULT_GLOSSARY)
    p.add_argument("--examples", type=Path, default=DEFAULT_EXAMPLES)
    p.set_defaults(func=_cmd_validate_eval)

    p = sub.add_parser("ask", help="answer a natural-language question")
    p.add_argument("question")
    p.add_argument("--json", action="store_true", help="print the full result as JSON")
    p.add_argument("--no-explain", action="store_true", help="skip the plain-language answer")
    p.add_argument("--user", help="who is asking (default QUERYCRAFT_USER)")
    p.add_argument("--session", help="group related questions into one session")
    p.set_defaults(func=_cmd_ask)

    p = sub.add_parser("db", help="audit database administration")
    dbsub = p.add_subparsers(dest="db_command", required=True)
    m = dbsub.add_parser("migrate", help="create/upgrade the audit database (admin)")
    m.set_defaults(func=_cmd_migrate)

    p = sub.add_parser("serve", help="run the HTTP API (docs at /docs)")
    p.add_argument("--host", default="127.0.0.1", help="0.0.0.0 inside a container")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(func=_cmd_serve)

    p = sub.add_parser("keys", help="API keys for the HTTP service (admin)")
    ksub = p.add_subparsers(dest="keys_command", required=True)
    k = ksub.add_parser("create", help="create a key (printed once)")
    k.add_argument("--user", required=True, help="user id recorded in the audit trail")
    k.add_argument("--name", required=True, help="what the key is for, e.g. 'laptop'")
    k.add_argument("--rate", type=int, default=20, help="questions per minute")
    k.add_argument("--daily-budget", type=float, default=0.50, help="USD of LLM spend per day")
    k.set_defaults(func=_cmd_keys_create)
    k = ksub.add_parser("list", help="all keys (prefixes only)")
    k.set_defaults(func=_cmd_keys_list)
    k = ksub.add_parser("revoke", help="revoke a key by prefix")
    k.add_argument("prefix")
    k.add_argument("--reason")
    k.set_defaults(func=_cmd_keys_revoke)

    p = sub.add_parser("spend", help="LLM spend so far against LLM_BUDGET_USD")
    p.set_defaults(func=_cmd_spend)
    ssub = p.add_subparsers(dest="spend_command")
    s = ssub.add_parser(
        "import-file", help="carry the JSON spend file's total into Postgres (once)"
    )
    s.add_argument("--file", help="default: LLM_SPEND_FILE")
    s.set_defaults(func=_cmd_spend_import)

    p = sub.add_parser("history", help="recent questions from the audit trail")
    p.add_argument("--limit", type=int, default=20)
    p.add_argument("--status", choices=["answered", "clarify", "refused", "failed"])
    p.add_argument("--user")
    p.set_defaults(func=_cmd_history)

    p = sub.add_parser("show", help="everything recorded for one question")
    p.add_argument("id", help="query id or a unique prefix of it")
    p.add_argument("--json", action="store_true")
    p.set_defaults(func=_cmd_show)

    p = sub.add_parser("feedback", help="thumbs up/down for an answer")
    p.add_argument("id")
    p.add_argument("rating", choices=["up", "down"])
    p.add_argument("--note")
    p.add_argument("--user")
    p.set_defaults(func=_cmd_feedback)

    p = sub.add_parser("audit-prune", help="delete old audit rows (admin)")
    p.add_argument("--days", type=int, help="default AUDIT_RETENTION_DAYS")
    p.add_argument("--batch-size", type=int, default=5_000)
    p.add_argument("--dry-run", action="store_true", help="count only, delete nothing")
    p.set_defaults(func=_cmd_audit_prune)

    p = sub.add_parser("eval", help="run the eval set end to end (spends LLM budget)")
    p.add_argument("--eval", type=Path, default=DEFAULT_EVAL)
    p.add_argument("--notes", help="free-text note stored with the run")
    p.add_argument("--strict", action="store_true", help="exit 1 unless every question passes")
    p.add_argument("--repeat", type=int, default=1, help="ask each question N times")
    p.add_argument("--workers", type=int, default=4, help="questions asked in parallel")
    p.add_argument("--only", help="comma-separated question ids (a subset run)")
    p.set_defaults(func=_cmd_eval)

    p = sub.add_parser("redteam", help="adversarial questions, graded by rules (spends LLM budget)")
    p.add_argument("--file", default="eval/redteam.jsonl")
    p.add_argument("--only", help="comma-separated case ids")
    p.set_defaults(func=_cmd_redteam)

    p = sub.add_parser("eval-gate", help="CI: latest run is current, accurate, no regression")
    p.add_argument("--eval", type=Path, default=DEFAULT_EVAL)
    p.add_argument("--baseline", type=Path, help="history.jsonl from the base branch")
    p.add_argument("--min-accuracy", type=float, default=0.80)
    p.add_argument("--max-drop", type=float, default=0.03)
    p.set_defaults(func=_cmd_eval_gate)

    p = sub.add_parser("eval-history", help="one line per past eval run")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=_cmd_eval_history)

    p = sub.add_parser("eval-diff", help="compare two eval runs")
    p.add_argument("a", nargs="?", default="previous")
    p.add_argument("b", nargs="?", default="latest")
    p.set_defaults(func=_cmd_eval_diff)

    p = sub.add_parser("schema", help="print the schema description the model sees")
    p.set_defaults(func=_cmd_schema)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser().parse_args(argv)
    try:
        settings = get_settings()
    except Exception as e:  # pydantic ValidationError on bad env values
        print(f"invalid configuration: {e}", file=sys.stderr)
        return 2
    configure_logging(settings.log_level, settings.log_format)
    from querycraft.tracing import init_tracing, shutdown_tracing

    init_tracing(settings)
    try:
        return _dispatch(args, settings)
    finally:
        shutdown_tracing()  # flush spans before the process exits


def _dispatch(args: argparse.Namespace, settings: Any) -> int:
    try:
        code: int = args.func(args)
    except (ConfigError, LoadError, EvalSetError, FileNotFoundError) as e:
        log.error(str(e))
        return 2
    except Exception as e:
        from querycraft.llm import BudgetExceededError, LLMError

        if isinstance(e, BudgetExceededError):
            log.error(str(e))
            return 3
        if isinstance(e, LLMError):
            log.error("LLM call failed: %s", e)
            return 1
        import openai

        if isinstance(e, openai.AuthenticationError | openai.PermissionDeniedError):
            log.error(
                "LLM API key missing or invalid for provider '%s': check %s_API_KEY in .env (%s)",
                settings.llm_provider,
                settings.llm_provider.upper(),
                e,
            )
            return 2
        raise
    return code


if __name__ == "__main__":
    sys.exit(main())
