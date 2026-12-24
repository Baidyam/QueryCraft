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

from querycraft.sql_guard import validate_readonly_sql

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


def run_readonly_query(
    conn: psycopg.Connection[Any],
    sql: str,
    *,
    timeout_ms: int,
    max_rows: int,
) -> QueryResult:
    """Validate and execute `sql` safely. Raises UnsafeSQLError or psycopg.Error."""
    validate_readonly_sql(sql)
    query = sql.strip().rstrip(";")

    start = time.perf_counter()
    with conn.transaction(force_rollback=True):
        with conn.cursor() as setup:
            setup.execute("SET TRANSACTION READ ONLY")
            setup.execute("SELECT set_config('statement_timeout', %s, true)", (str(timeout_ms),))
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
