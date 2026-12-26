"""Spend ledger selection and failure policy, and database-outage handling,
without a database."""

from __future__ import annotations

import logging
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import psycopg
import pytest

from querycraft.config import Settings
from querycraft.llm import (
    BudgetCheckUnavailableError,
    BudgetExceededError,
    Conversation,
    PostgresSpendLedger,
    SpendLedger,
    Usage,
    make_ledger,
)
from querycraft.pipeline import QueryEngine
from tests.fakes import FakeOpenAI, ScriptedGenerator, draft, response
from tests.test_api_unit import FakeEngine, ask, client
from tests.test_engine_unit import GOOD, _builder
from tests.test_engine_unit import _client as llm_client


def settings(**kw: Any) -> Settings:
    return Settings(_env_file=None, **kw)  # type: ignore[call-arg]


@contextmanager
def down() -> Iterator[Any]:
    raise psycopg.OperationalError("connection refused")
    yield  # pragma: no cover


# ------------------------------------------------------------------ ledger
def test_spend_store_is_chosen_by_setting(tmp_path: Path) -> None:
    file_ledger = make_ledger(settings(llm_spend_file=str(tmp_path / "s.json")))
    assert isinstance(file_ledger, SpendLedger)
    pg = make_ledger(
        settings(llm_spend_store="postgres", app_database_url="postgresql://u:p@h/db"),
        connector=down,
    )
    assert isinstance(pg, PostgresSpendLedger)


def test_postgres_store_needs_the_app_database() -> None:
    from querycraft.config import ConfigError

    with pytest.raises(ConfigError):
        make_ledger(settings(llm_spend_store="postgres"))


def test_unreadable_spend_total_blocks_the_call() -> None:
    ledger = PostgresSpendLedger(down, budget_usd=5.0)
    with pytest.raises(BudgetCheckUnavailableError, match="no call made"):
        ledger.check()
    assert issubclass(BudgetCheckUnavailableError, BudgetExceededError)  # same 503 path


def test_the_client_sends_nothing_when_the_ledger_is_unreachable() -> None:
    fake = FakeOpenAI([response(payload=GOOD)])
    client_ = llm_client(fake)
    client_.ledger = PostgresSpendLedger(down, budget_usd=5.0)
    with pytest.raises(BudgetExceededError):
        client_.generate(Conversation("P", []))
    assert fake.calls == []


def test_a_failed_spend_insert_is_logged_not_raised(caplog: pytest.LogCaptureFixture) -> None:
    ledger = PostgresSpendLedger(down, budget_usd=5.0)
    with caplog.at_level(logging.ERROR):
        ledger.record("m", Usage(calls=1, cost_usd=0.002))  # the answer must still be returned
    rec = next(r for r in caplog.records if r.getMessage() == "spend record failed")
    assert rec.usd == 0.002 and rec.model == "m"  # type: ignore[attr-defined]


# ------------------------------------------------------------- db outages
def test_database_outage_is_reported_as_db_error() -> None:
    gen = ScriptedGenerator([draft(sql="SELECT 1")])
    engine = QueryEngine(settings(), _builder(), gen, connect=down)
    result = engine.ask("How many orders?")
    assert result.status == "failed" and result.error_kind == "db"


def test_connection_is_not_held_while_the_model_thinks() -> None:
    """The reader connection is borrowed after the SQL is generated, not
    before: the LLM call happens with no connection checked out."""
    events: list[str] = []

    class Gen(ScriptedGenerator):
        def generate(self, conv: Conversation) -> Any:
            events.append("llm")
            return super().generate(conv)

    @contextmanager
    def connect() -> Iterator[Any]:
        events.append("borrow")
        try:
            raise psycopg.OperationalError("stop here")
            yield  # pragma: no cover
        finally:
            events.append("return")

    engine = QueryEngine(settings(), _builder(), Gen([draft(sql="SELECT 1")]), connect=connect)
    engine.ask("How many orders?")
    assert events == ["llm", "borrow", "return"]


def test_api_maps_database_outage_to_503_with_retry_after() -> None:
    c, _ = client(engine=FakeEngine(status="failed", error_kind="db"))
    with c:
        r = ask(c)
    assert r.status_code == 503 and r.headers["retry-after"] == "5"
