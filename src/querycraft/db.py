"""Database access helpers.

`run_readonly_query` is the ONLY way the system should execute SQL it did not
write itself. It layers the application's protections on top of the role's:

1. `validate_readonly_sql`: single, read-only statement (see sql_guard).
2. `BEGIN READ ONLY` + `SET LOCAL statement_timeout` per query, so session
   defaults that a client could have changed do not matter.
3. A server-side cursor (`DECLARE ... CURSOR FOR`), which Postgres only accepts
   for SELECT/VALUES, and which streams rows so we can stop at `max_rows`.
4. The transaction is always rolled back.
"""

from __future__ import annotations

import time
from dataclasses import dataclass
from typing import Any

import psycopg

from querycraft.sql_guard import UnsafeSQLError, validate_readonly_sql

APPLICATION_NAME = "querycraft"


def connect(url: str, *, autocommit: bool = True) -> psycopg.Connection[Any]:
    return psycopg.connect(
        url,
        autocommit=autocommit,
        connect_timeout=10,
        application_name=APPLICATION_NAME,
    )


@dataclass(frozen=True)
class QueryResult:
    columns: list[str]
    rows: list[tuple[Any, ...]]
    truncated: bool
    elapsed_ms: float


class QueryCostError(UnsafeSQLError):
    """The planner's cost estimate exceeds the configured limit."""

    def __init__(self, cost: float, limit: float) -> None:
        super().__init__(f"estimated cost {cost:,.0f} exceeds limit {limit:,.0f}")
        self.cost = cost
        self.limit = limit


def run_readonly_query(
    conn: psycopg.Connection[Any],
    sql: str,
    *,
    timeout_ms: int,
    max_rows: int,
    max_cost: float | None = None,
    allowed_tables: frozenset[str] | None = None,
) -> QueryResult:
    """Validate and execute `sql` safely.

    Raises UnsafeSQLError (incl. QueryCostError) or psycopg.Error.
    """
    validate_readonly_sql(sql, allowed_tables=allowed_tables)
    query = sql.strip().rstrip(";")

    start = time.perf_counter()
    with conn.transaction(force_rollback=True):
        with conn.cursor() as setup:
            setup.execute("SET TRANSACTION READ ONLY")
            setup.execute("SELECT set_config('statement_timeout', %s, true)", (str(timeout_ms),))
            if max_cost is not None:
                # Cost gate: ask the planner first, refuse obviously runaway plans
                # (missing join conditions, fan-outs) before they consume the database.
                row = setup.execute("EXPLAIN (FORMAT JSON) " + query).fetchone()
                cost = float(row[0][0]["Plan"]["Total Cost"]) if row else 0.0
                if cost > max_cost:
                    raise QueryCostError(cost, max_cost)
        with conn.cursor(name="querycraft_q") as cur:
            cur.itersize = min(max_rows + 1, 2_000)
            cur.execute(query)
            rows = cur.fetchmany(max_rows + 1)
            columns = [d.name for d in cur.description or []]
    elapsed_ms = (time.perf_counter() - start) * 1000

    truncated = len(rows) > max_rows
    return QueryResult(
        columns=columns,
        rows=rows[:max_rows],
        truncated=truncated,
        elapsed_ms=round(elapsed_ms, 1),
    )
