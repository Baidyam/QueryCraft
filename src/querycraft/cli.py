"""Command-line entry point:  querycraft <command> [options]

Commands
  load            load the Olist CSVs into Postgres (admin connection)
  check-gold      run every gold SQL through the guard as the read-only role
  validate-eval   validate the eval set, glossary and examples (no database needed)
  ask             answer a natural-language question (needs an LLM API key, see .env.example)
  schema          print the schema description the model sees

Exit codes: 0 success, 1 check failed, 2 configuration or input error.
"""

from __future__ import annotations

import argparse
import logging
import sys
from collections.abc import Sequence
from pathlib import Path

from querycraft import __version__
from querycraft.config import ConfigError, get_settings
from querycraft.eval_set import EvalSetError, load_eval_set
from querycraft.loader import LoadError, load_dataset
from querycraft.log import configure_logging
from querycraft.semantic import load_examples, load_glossary

log = logging.getLogger("querycraft")

DEFAULT_EVAL = Path("eval/seed_questions.jsonl")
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

    from querycraft.pipeline import build_engine

    engine = build_engine(get_settings())
    result = engine.ask(args.question, explain=not args.no_explain)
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
    return 0 if result.status != "failed" else 1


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
    p.set_defaults(func=_cmd_ask)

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
