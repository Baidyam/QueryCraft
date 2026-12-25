"""Application-level SQL guard: the second safety layer after the database role.

The read-only role already makes writes impossible, but its timeout and
read-only settings are only session defaults that a statement such as
`SET statement_timeout = 0` can override. Every query the system runs must
therefore pass this check first:

* it parses as PostgreSQL,
* it is exactly ONE statement (no `SELECT 1; SET ...` chaining),
* that statement is a read query (SELECT / UNION / VALUES, with optional CTEs),
* it contains no write, DDL, `SELECT ... INTO`, row locks or dangerous functions.
"""

from __future__ import annotations

import sqlglot
from sqlglot import exp
from sqlglot.errors import ParseError

# Expression types that must never appear anywhere in the tree (this also
# catches data-modifying CTEs such as `WITH x AS (DELETE ... RETURNING *)`).
_FORBIDDEN_NODES: tuple[type[exp.Expression], ...] = (
    exp.Insert,
    exp.Update,
    exp.Delete,
    exp.Merge,
    exp.Create,
    exp.Drop,
    exp.Alter,
    exp.Command,  # anything sqlglot cannot model: SET, COPY, GRANT, VACUUM, ...
    exp.Into,  # SELECT ... INTO new_table
    exp.Lock,  # SELECT ... FOR UPDATE
    exp.Set,
    exp.Transaction,
    exp.Commit,
    exp.Rollback,
)

# Functions that change server state, read files, sleep or reach other hosts.
FORBIDDEN_FUNCTIONS = frozenset(
    {
        "set_config",
        "pg_sleep",
        "pg_sleep_for",
        "pg_sleep_until",
        "pg_read_file",
        "pg_read_binary_file",
        "pg_ls_dir",
        "pg_stat_file",
        "lo_import",
        "lo_export",
        "lo_from_bytea",
        "lo_put",
        "pg_terminate_backend",
        "pg_cancel_backend",
        "pg_reload_conf",
        "pg_rotate_logfile",
        "pg_advisory_lock",
        "pg_advisory_xact_lock",
        "pg_try_advisory_lock",
        "dblink",
        "dblink_exec",
        "dblink_connect",
        "query_to_xml",
        "query_to_xml_and_xmlschema",
        "table_to_xml",
        "cursor_to_xml",
    }
)


class UnsafeSQLError(ValueError):
    """The SQL was rejected by the guard. The message is safe to show users."""


def _function_name(node: exp.Func) -> str:
    if isinstance(node, exp.Anonymous):
        return str(node.name).lower()
    return node.sql_name().lower()


def _check_tables(stmt: exp.Query, allowed_tables: frozenset[str]) -> None:
    """Only catalog tables (or the query's own CTEs) may be read: no pg_catalog,
    information_schema or other schemas."""
    cte_names = {cte.alias_or_name.lower() for cte in stmt.find_all(exp.CTE)}
    allowed = {t.lower() for t in allowed_tables}
    for table in stmt.find_all(exp.Table):
        if not isinstance(table.this, exp.Identifier):
            continue  # table functions such as generate_series(...)
        name = table.name.lower()
        schema = (table.db or "").lower()
        if schema and schema != "public":
            raise UnsafeSQLError(f"table outside the public schema: {schema}.{name}")
        if name not in allowed and name not in cte_names:
            raise UnsafeSQLError(f"unknown table: {name}")


def validate_readonly_sql(sql: str, *, allowed_tables: frozenset[str] | None = None) -> exp.Query:
    """Return the parsed statement if `sql` is a single safe read query.

    If `allowed_tables` is given, every table referenced must be in it (or be a
    CTE defined by the query). Raises UnsafeSQLError otherwise.
    """
    if not sql or not sql.strip():
        raise UnsafeSQLError("empty query")

    try:
        statements = [s for s in sqlglot.parse(sql, read="postgres") if s is not None]
    except ParseError as e:
        raise UnsafeSQLError(f"could not parse SQL: {str(e).splitlines()[0]}") from e

    if len(statements) != 1:
        raise UnsafeSQLError(f"expected exactly 1 statement, got {len(statements)}")
    stmt = statements[0]

    if not isinstance(stmt, exp.Query):
        raise UnsafeSQLError(f"only read queries are allowed, got {stmt.key.upper()}")

    for node in stmt.walk():
        if isinstance(node, _FORBIDDEN_NODES):
            raise UnsafeSQLError(f"forbidden construct: {node.key.upper()}")
        if isinstance(node, exp.Func) and _function_name(node) in FORBIDDEN_FUNCTIONS:
            raise UnsafeSQLError(f"forbidden function: {_function_name(node)}")

    if allowed_tables is not None:
        _check_tables(stmt, allowed_tables)
    return stmt
