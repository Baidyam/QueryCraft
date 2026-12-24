"""Integration tests against a real Postgres initialised by docker compose
(sql/01_schema.sql + sql/02_readonly_role.sh) and loaded with the CI sample.

Run with:  pytest -m integration
"""

from __future__ import annotations

import json
import shutil
from pathlib import Path
from typing import Any

import psycopg
import pytest
from psycopg import errors

from querycraft.db import connect, run_readonly_query
from querycraft.eval_set import load_eval_set
from querycraft.gold_check import check_gold
from querycraft.loader import MANIFEST_NAME, TABLES, LoadError, load_dataset
from querycraft.sql_guard import UnsafeSQLError
from tests.conftest import EVAL_PATH, SAMPLE_DIR

pytestmark = pytest.mark.integration


# ------------------------------------------------------------------ loader
def test_sample_loads_with_manifest_counts(loaded_sample: dict[str, int]) -> None:
    manifest = json.loads((SAMPLE_DIR / MANIFEST_NAME).read_text())
    assert loaded_sample == manifest["row_counts"]


def test_zip_prefixes_are_five_chars(reader_conn: Any) -> None:
    row = reader_conn.execute(
        "SELECT COUNT(*) FROM customers WHERE length(customer_zip_code_prefix) <> 5"
    ).fetchone()
    assert row[0] == 0


def test_strict_count_mismatch_rolls_back(
    admin_url: str, loaded_sample: dict[str, int], tmp_path: Path
) -> None:
    for spec in TABLES:
        shutil.copy(SAMPLE_DIR / spec.filename, tmp_path / spec.filename)
    manifest = json.loads((SAMPLE_DIR / MANIFEST_NAME).read_text())
    manifest["row_counts"]["orders"] += 1
    (tmp_path / MANIFEST_NAME).write_text(json.dumps(manifest))

    with pytest.raises(LoadError, match="row count check failed"):
        load_dataset(admin_url, tmp_path)

    # The failed load must not have wiped or changed the existing data.
    with connect(admin_url) as conn:
        row = conn.execute("SELECT COUNT(*) FROM orders").fetchone()
    assert row is not None and row[0] == loaded_sample["orders"]


# ------------------------------------------------------------------ database role
@pytest.mark.parametrize(
    ("sql", "error"),
    [
        ("INSERT INTO category_translation VALUES ('x', 'y')", errors.ReadOnlySqlTransaction),
        ("DROP TABLE orders", errors.ReadOnlySqlTransaction),
    ],
)
def test_reader_role_cannot_write(reader_conn: Any, sql: str, error: type[Exception]) -> None:
    with pytest.raises(error):
        reader_conn.execute(sql)


def test_reader_cannot_write_even_after_disabling_read_only(reader_conn: Any) -> None:
    """Role defaults can be overridden; the missing GRANT is the real lock."""
    reader_conn.execute("SET default_transaction_read_only = off")
    with pytest.raises(errors.InsufficientPrivilege):
        reader_conn.execute("DELETE FROM order_reviews")


def test_reader_cannot_create_temp_tables(reader_conn: Any) -> None:
    reader_conn.execute("SET default_transaction_read_only = off")
    with pytest.raises(errors.InsufficientPrivilege):
        reader_conn.execute("CREATE TEMP TABLE junk AS SELECT 1")


# ------------------------------------------------------------------ app-level guard
def test_run_readonly_query_returns_rows(reader_conn: Any) -> None:
    res = run_readonly_query(
        reader_conn, "SELECT COUNT(*) AS n FROM orders", timeout_ms=5_000, max_rows=10
    )
    assert res.columns == ["n"]
    assert res.rows[0][0] > 0
    assert not res.truncated


def test_run_readonly_query_truncates(reader_conn: Any) -> None:
    res = run_readonly_query(
        reader_conn, "SELECT order_id FROM orders", timeout_ms=5_000, max_rows=5
    )
    assert len(res.rows) == 5
    assert res.truncated


def test_timeout_enforced_even_if_session_disabled_it(reader_conn: Any) -> None:
    reader_conn.execute("SET statement_timeout = 0")
    with pytest.raises(errors.QueryCanceled):
        run_readonly_query(
            reader_conn,
            "SELECT COUNT(*) FROM generate_series(1, 500000000)",
            timeout_ms=200,
            max_rows=1,
        )


def test_guard_blocks_chained_statements(reader_conn: Any) -> None:
    with pytest.raises(UnsafeSQLError):
        run_readonly_query(
            reader_conn, "SELECT 1; SET statement_timeout = 0", timeout_ms=1_000, max_rows=1
        )


def test_connection_usable_after_failed_query(reader_conn: Any) -> None:
    with pytest.raises(psycopg.Error):
        run_readonly_query(
            reader_conn, "SELECT no_such_column FROM orders", timeout_ms=1_000, max_rows=1
        )
    res = run_readonly_query(reader_conn, "SELECT 1", timeout_ms=1_000, max_rows=1)
    assert res.rows == [(1,)]


# ------------------------------------------------------------------ gold SQL
def test_every_gold_query_runs_as_reader(reader_url: str, loaded_sample: dict[str, int]) -> None:
    results = check_gold(reader_url, load_eval_set(EVAL_PATH), timeout_ms=15_000, max_rows=1_000)
    failures = [r for r in results if r.status == "fail"]
    assert failures == []
