"""Verify that every gold SQL in the eval set passes the SQL guard and executes
as the read-only role, exactly as model-generated SQL will be run later."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from typing import Literal

import psycopg

from querycraft.db import connect, run_readonly_query
from querycraft.eval_set import EvalItem
from querycraft.sql_guard import UnsafeSQLError

log = logging.getLogger(__name__)

Status = Literal["ok", "fail", "skip"]


@dataclass(frozen=True)
class GoldResult:
    id: str
    status: Status
    rows: int | None = None
    elapsed_ms: float | None = None
    error: str | None = None


def check_gold(
    reader_url: str,
    items: list[EvalItem],
    *,
    timeout_ms: int,
    max_rows: int,
) -> list[GoldResult]:
    results: list[GoldResult] = []
    with connect(reader_url) as conn:
        for item in items:
            if item.gold_sql is None:
                results.append(GoldResult(item.id, "skip"))
                log.info("skip", extra={"id": item.id, "behavior": item.expected_behavior})
                continue
            try:
                res = run_readonly_query(
                    conn, item.gold_sql, timeout_ms=timeout_ms, max_rows=max_rows
                )
            except (UnsafeSQLError, psycopg.Error) as e:
                msg = f"{type(e).__name__}: {str(e).splitlines()[0] if str(e) else ''}"
                results.append(GoldResult(item.id, "fail", error=msg))
                log.error("gold SQL failed", extra={"id": item.id, "error": msg})
                continue
            results.append(GoldResult(item.id, "ok", rows=len(res.rows), elapsed_ms=res.elapsed_ms))
            log.info(
                "ok",
                extra={
                    "id": item.id,
                    "rows": len(res.rows),
                    "ms": res.elapsed_ms,
                    "truncated": res.truncated,
                },
            )
    return results
