"""Shared spend ledger and connection pools against a real Postgres.

Run with:  make test-integration
"""

from __future__ import annotations

import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo
from pydantic import SecretStr

from querycraft.api.app import Services, create_app
from querycraft.config import Settings
from querycraft.llm import BudgetExceededError, PostgresSpendLedger, Usage
from querycraft.migrate import audit_admin_url
from querycraft.pipeline import build_engine
from querycraft.pools import Pools, direct
from tests import test_audit_integration as audit_tests
from tests.fakes import ScriptedGenerator, draft
from tests.test_audit_integration import GRAFANA_PW, _can

pytestmark = pytest.mark.integration

audit_settings = audit_tests.audit_settings
SQL = "SELECT COUNT(*) AS orders FROM orders"


@pytest.fixture
def clean_ledger(audit_settings: Settings) -> Settings:
    """Each test starts from an empty ledger (deleted as admin: the app can't)."""
    with psycopg.connect(audit_admin_url(audit_settings)) as conn:
        conn.execute("TRUNCATE billing.llm_spend")
    return audit_settings


def _ledger(s: Settings, budget: float = 5.0) -> PostgresSpendLedger:
    return PostgresSpendLedger(direct(s.require_app_url()), budget)


# ------------------------------------------------------------------ ledger
def test_concurrent_writers_lose_nothing(clean_ledger: Settings) -> None:
    ledger = _ledger(clean_ledger)
    with ThreadPoolExecutor(max_workers=10) as pool:
        list(pool.map(lambda _: ledger.record("m", Usage(calls=1, cost_usd=0.001)), range(50)))
    assert ledger.total() == pytest.approx(0.05)


def test_two_instances_share_one_budget(clean_ledger: Settings) -> None:
    """The point of the move: what instance A spends counts against instance B."""
    a, b = _ledger(clean_ledger, budget=0.01), _ledger(clean_ledger, budget=0.01)
    b.check()
    a.record("m", Usage(calls=1, cost_usd=0.01))
    with pytest.raises(BudgetExceededError, match="budget reached"):
        b.check()


def test_ledger_is_append_only_for_the_service(clean_ledger: Settings) -> None:
    app = clean_ledger.require_app_url()
    grafana = make_conninfo(app, user="grafana_reader", password=GRAFANA_PW)
    _ledger(clean_ledger).record("m", Usage(calls=1, cost_usd=0.5))
    assert _can(app, "SELECT sum(cost_usd) FROM billing.llm_spend")
    assert not _can(app, "DELETE FROM billing.llm_spend")
    assert not _can(app, "UPDATE billing.llm_spend SET cost_usd = 0")
    assert not _can(app, "TRUNCATE billing.llm_spend")
    assert _can(grafana, "SELECT sum(cost_usd) FROM billing.llm_spend")
    assert not _can(grafana, "INSERT INTO billing.llm_spend (model, cost_usd) VALUES ('x', 0)")


def test_spend_file_is_imported_once(clean_ledger: Settings, tmp_path: Path) -> None:
    f = tmp_path / "spend.json"
    f.write_text(json.dumps({"total_usd": 0.3, "calls": 7, "by_model": {"a": 0.2, "b": 0.1}}))
    ledger = _ledger(clean_ledger)
    assert ledger.import_file(f) == pytest.approx(0.3)
    assert ledger.import_file(f) == 0.0  # idempotent
    assert ledger.import_file(tmp_path / "missing.json") == 0.0
    assert ledger.total() == pytest.approx(0.3)
    with psycopg.connect(clean_ledger.require_app_url()) as conn:
        calls = conn.execute("SELECT sum(calls) FROM billing.llm_spend").fetchone()
    assert calls is not None and calls[0] == 7


# ------------------------------------------------------------------- pools
class SlowGenerator(ScriptedGenerator):
    def __init__(self, n: int, delay: float) -> None:
        super().__init__([draft(sql=SQL) for _ in range(n)], answer="N orders.")
        self.delay = delay
        self._lock = threading.Lock()

    def generate(self, conv: Any) -> Any:
        time.sleep(self.delay)  # the "LLM call": no connection should be held now
        with self._lock:
            return super().generate(conv)

    def explain(self, *args: Any) -> Any:
        time.sleep(self.delay)
        return super().explain(*args)


def _pooled_settings(s: Settings, **kw: Any) -> Settings:
    return s.model_copy(update={"llm_spend_store": "postgres", **kw})


def test_six_questions_run_at_once_on_a_pool_of_one(
    clean_ledger: Settings, loaded_sample: dict[str, int]
) -> None:
    """Connections are borrowed only while SQL runs, so a 1-connection pool
    serves 6 concurrent questions whose LLM calls take 0.3 s each."""
    s = _pooled_settings(clean_ledger, db_pool_min=1, db_pool_max=1, db_pool_timeout_seconds=5)
    pools = Pools.from_settings(s)
    try:
        engine = build_engine(s, generator=SlowGenerator(6, 0.3), pools=pools)
        started = time.perf_counter()
        with ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(lambda i: engine.ask(f"How many orders? #{i}"), range(6)))
        elapsed = time.perf_counter() - started
        stats = pools.stats()
    finally:
        pools.close()
    assert [r.status for r in results] == ["answered"] * 6
    assert all(r.audited for r in results)  # the audit writes went through the app pool
    assert elapsed < 6 * 0.6  # concurrent, not one at a time
    assert stats["reader"]["pool_size"] == 1 and stats["reader"]["requests_errors"] == 0


def test_exhausted_pool_fails_fast_as_db_error(
    clean_ledger: Settings, loaded_sample: dict[str, int]
) -> None:
    s = _pooled_settings(clean_ledger, db_pool_min=1, db_pool_max=1, db_pool_timeout_seconds=0.5)
    pools = Pools.from_settings(s)
    try:
        engine = build_engine(s, generator=ScriptedGenerator([draft(sql=SQL)]), pools=pools)
        with pools.reader.connection():  # someone else holds the only connection
            t = time.perf_counter()
            result = engine.ask("How many orders?")
            waited = time.perf_counter() - t
    finally:
        pools.close()
    assert result.status == "failed" and result.error_kind == "db"
    assert 0.4 < waited < 3  # waited DB_POOL_TIMEOUT_SECONDS, then gave up


def test_api_ready_check_reports_pool_stats(
    clean_ledger: Settings, loaded_sample: dict[str, int]
) -> None:
    # A placeholder key: the client is built but this test never calls the LLM.
    s = _pooled_settings(
        clean_ledger, redis_url=None, openrouter_api_key=SecretStr("unused-in-test")
    )
    with TestClient(create_app(s)) as c:  # builds real Services, pools included
        r = c.get("/readyz")
        services: Services = c.app.state.services  # type: ignore[attr-defined]
        assert services.pools is not None
    body = r.json()
    assert r.status_code == 200 and body["checks"] == {"reader_db": "ok", "audit_db": "ok"}
    assert set(body["pools"]) == {"reader", "app"} and body["pools"]["app"]["pool_size"] >= 1
    assert services.pools.reader.closed and services.pools.app.closed  # closed on shutdown
