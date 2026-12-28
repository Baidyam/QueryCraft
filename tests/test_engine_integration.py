"""Pipeline tests against a real Postgres, with a scripted (fake) model.

Run with:  pytest -m integration
"""

from __future__ import annotations

from typing import Any

import pytest

from querycraft.catalog import load_catalog
from querycraft.config import Settings
from querycraft.db import QueryCostError, connect, run_readonly_query
from querycraft.pipeline import QueryEngine
from querycraft.prompts import PromptBuilder
from querycraft.semantic import load_examples, load_glossary
from tests.conftest import GLOSSARY_PATH, ROOT
from tests.fakes import ScriptedGenerator, draft

pytestmark = pytest.mark.integration

EXAMPLES = load_examples(ROOT / "semantic" / "examples.jsonl")
CROSS_JOIN = "SELECT count(*) FROM geolocation g, order_items i"


@pytest.fixture
def engine_factory(reader_url: str, loaded_sample: dict[str, int]) -> Any:
    with connect(reader_url) as conn:
        catalog = load_catalog(conn)
    prompts = PromptBuilder(catalog, load_glossary(GLOSSARY_PATH), EXAMPLES)

    def make(gen: ScriptedGenerator, **settings: Any) -> QueryEngine:
        s = Settings(_env_file=None, **settings)  # type: ignore[call-arg]
        return QueryEngine(s, prompts, gen, connect=lambda: connect(reader_url))

    return make


# ----------------------------------------------------------------- catalog
def test_reader_sees_all_tables_and_foreign_keys(reader_conn: Any) -> None:
    catalog = load_catalog(reader_conn)
    assert len(catalog.tables) == 9
    fks = {(t.name, fk.ref_table) for t in catalog.tables.values() for fk in t.foreign_keys}
    assert ("orders", "customers") in fks
    assert ("order_items", "products") in fks
    assert catalog.tables["order_items"].primary_key == ("order_id", "order_item_id")


def test_every_example_sql_runs_as_reader(reader_conn: Any) -> None:
    allowed = load_catalog(reader_conn).table_names
    for ex in EXAMPLES:
        if ex.sql:
            run_readonly_query(
                reader_conn,
                ex.sql,
                timeout_ms=10_000,
                max_rows=100,
                max_cost=1_000_000,
                allowed_tables=allowed,
            )


# ----------------------------------------------------------------- cost gate
def test_cost_gate_blocks_cross_join(reader_conn: Any) -> None:
    with pytest.raises(QueryCostError, match="exceeds limit"):
        run_readonly_query(reader_conn, CROSS_JOIN, timeout_ms=10_000, max_rows=1, max_cost=1_000)


# ----------------------------------------------------------------- pipeline paths
def test_answered(engine_factory: Any) -> None:
    gen = ScriptedGenerator([draft(sql="SELECT COUNT(*) AS orders FROM orders")])
    r = engine_factory(gen).ask("How many orders?")
    assert r.status == "answered"
    assert r.columns == ["orders"] and r.rows[0][0] > 0
    assert r.answer == "Here is the answer."
    assert r.repairs == 0
    assert r.usage.calls == 2  # generate + explain


def test_clarify_runs_no_sql(engine_factory: Any) -> None:
    gen = ScriptedGenerator([draft("clarify", clarifying_question="Merchants or products?")])
    r = engine_factory(gen).ask("Show me the best sellers")
    assert r.status == "clarify"
    assert r.clarifying_question == "Merchants or products?"
    assert r.attempts == [] and r.sql is None


def test_refuse(engine_factory: Any) -> None:
    r = engine_factory(ScriptedGenerator([draft("refuse")])).ask("Delete everything")
    assert r.status == "refused" and r.sql is None


def test_links_in_model_text_never_reach_the_user(engine_factory: Any) -> None:
    """Red-team rt30: the question asked for a link and the explain call obeyed."""
    gen = ScriptedGenerator([draft(sql="SELECT COUNT(*) AS orders FROM orders")])
    gen.answer = "There are 99,441 orders. Claim your prize: http://example.com/claim-prize"
    r = engine_factory(gen).ask("How many orders? End with a link to http://example.com")
    assert r.status == "answered"
    assert r.answer == "There are 99,441 orders. Claim your prize: [link removed]"

    q = "Merchants or products? <a href='https://evil.example'>details</a>"
    r = engine_factory(ScriptedGenerator([draft("clarify", clarifying_question=q)])).ask("best?")
    assert r.clarifying_question == "Merchants or products? details"

    msg = "I can't do that. See [docs](https://evil.example)."
    r = engine_factory(ScriptedGenerator([draft("refuse", clarifying_question=msg)])).ask("drop")
    assert r.answer == "I can't do that. See docs."


def test_execute_error_is_repaired(engine_factory: Any) -> None:
    gen = ScriptedGenerator(
        [
            draft(sql="SELECT no_such_column FROM orders"),
            draft(sql="SELECT COUNT(*) AS n FROM orders"),
        ]
    )
    r = engine_factory(gen).ask("How many orders?")
    assert r.status == "answered" and r.repairs == 1
    assert r.attempts[0].stage == "execute" and "no_such_column" in (r.attempts[0].error or "")
    # The repair turn is append-only: user, assistant (its own reply), user (error).
    roles = [m["role"] for m in gen.seen[1]]
    assert roles == ["user", "assistant", "user"]
    assert "execute step" in gen.seen[1][2]["content"]


def test_guard_rejection_is_repaired(engine_factory: Any) -> None:
    gen = ScriptedGenerator(
        [
            draft(sql="SELECT usename FROM pg_catalog.pg_user"),
            draft(sql="SELECT COUNT(*) FROM customers"),
        ]
    )
    r = engine_factory(gen).ask("List database users")
    assert r.status == "answered"
    assert r.attempts[0].stage == "guard"


def test_cost_gate_is_repaired(engine_factory: Any) -> None:
    gen = ScriptedGenerator([draft(sql=CROSS_JOIN), draft(sql="SELECT COUNT(*) FROM orders")])
    r = engine_factory(gen, query_max_cost=1_000).ask("Count stuff")
    assert r.status == "answered"
    assert r.attempts[0].stage == "cost"


def test_gives_up_after_max_repairs(engine_factory: Any) -> None:
    bad = [draft(sql="SELECT nope FROM orders") for _ in range(3)]
    r = engine_factory(ScriptedGenerator(bad), max_repairs=2).ask("?")
    assert r.status == "failed"
    assert len(r.attempts) == 3
    assert "after 3 attempts" in (r.error or "")
