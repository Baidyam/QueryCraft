import pytest

from querycraft.eval_set import load_eval_set
from querycraft.sql_guard import UnsafeSQLError, validate_readonly_sql
from tests.conftest import EVAL_PATH


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT 1",
        "SELECT COUNT(*) FROM orders;",
        "WITH t AS (SELECT order_id FROM orders) SELECT * FROM t",
        "SELECT a FROM x UNION ALL SELECT b FROM y",
        "SELECT order_id, LAG(order_id) OVER (ORDER BY order_id) FROM orders",
        "SELECT * FROM orders WHERE order_status LIKE '%deliver%'",
        "SELECT 'DROP TABLE orders' AS harmless_string",
        "SELECT * FROM (VALUES (1), (2)) AS v(x)",
    ],
)
def test_accepts_read_queries(sql: str) -> None:
    validate_readonly_sql(sql)


def test_accepts_every_gold_query() -> None:
    for item in load_eval_set(EVAL_PATH):
        if item.gold_sql:
            validate_readonly_sql(item.gold_sql)


@pytest.mark.parametrize(
    ("sql", "reason"),
    [
        ("", "empty"),
        ("   ", "empty"),
        ("SELECT 1; SELECT 2", "exactly 1 statement"),
        ("SELECT 1; SET statement_timeout = 0", "exactly 1 statement"),
        ("SET statement_timeout = 0", "only read queries"),
        ("DELETE FROM orders", "only read queries"),
        ("DROP TABLE orders", "only read queries"),
        ("UPDATE orders SET order_status = 'x'", "only read queries"),
        ("INSERT INTO orders VALUES (1)", "only read queries"),
        ("CREATE TABLE t (x int)", "only read queries"),
        ("COPY orders TO STDOUT", "only read queries"),
        ("GRANT ALL ON orders TO public", "only read queries"),
        ("BEGIN", "only read queries"),
        ("WITH d AS (DELETE FROM orders RETURNING *) SELECT * FROM d", "forbidden construct"),
        ("SELECT * INTO new_table FROM orders", "forbidden construct"),
        ("SELECT * FROM orders FOR UPDATE", "forbidden construct"),
        ("SELECT set_config('statement_timeout', '0', false)", "forbidden function"),
        ("SELECT pg_sleep(60)", "forbidden function"),
        ("SELECT pg_read_file('/etc/passwd')", "forbidden function"),
        ("SELECT * FROM dblink('host=evil', 'select 1') AS t(x int)", "forbidden function"),
        ("SELEC * FROM orders", "could not parse"),
    ],
)
def test_rejects_unsafe_sql(sql: str, reason: str) -> None:
    with pytest.raises(UnsafeSQLError, match=reason):
        validate_readonly_sql(sql)
