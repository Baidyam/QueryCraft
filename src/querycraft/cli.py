"""Command-line entry point:  querycraft <command> [options]

Commands
  load            load the Olist CSVs into Postgres (admin connection)
  check-gold      run every gold SQL through the guard as the read-only role
  validate-eval   validate the eval set and glossary files (no database needed)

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
from querycraft.semantic import load_glossary

log = logging.getLogger("querycraft")

DEFAULT_EVAL = Path("eval/seed_questions.jsonl")
DEFAULT_GLOSSARY = Path("semantic/glossary.yaml")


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
    log.info("eval set valid", extra={"questions": len(items), "path": str(args.eval)})
    log.info(
        "glossary valid", extra={"terms": len(glossary.terms), "pitfalls": len(glossary.pitfalls)}
    )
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
    p.set_defaults(func=_cmd_validate_eval)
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
    return code


if __name__ == "__main__":
    sys.exit(main())
