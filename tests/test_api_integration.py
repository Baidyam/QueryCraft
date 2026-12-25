"""HTTP service against a real Postgres: API keys, privileges, audit rows.

Run with:  make test-integration
"""

from __future__ import annotations

from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from querycraft.api.app import AuditQueries, Services, create_app
from querycraft.api.cache import MemoryCache
from querycraft.api.limits import MemoryRateLimiter
from querycraft.apikeys import KeyStore, create_key, list_keys, revoke_key
from querycraft.audit import get_query
from querycraft.config import Settings
from tests import test_audit_integration as audit_tests
from tests.fakes import ScriptedGenerator, draft
from tests.test_audit_integration import GRAFANA_PW, _can

pytestmark = pytest.mark.integration

# Shared fixtures: a migrated audit database and an engine factory.
audit_settings = audit_tests.audit_settings
engine = audit_tests.engine

SQL = "SELECT COUNT(*) AS orders FROM orders"


def _client(settings: Settings, eng: Any) -> TestClient:
    app_url = settings.require_app_url()
    svc = Services(
        settings=settings,
        engine=eng,
        keys=KeyStore(app_url, cache_seconds=0),  # no caching: revocation is immediate
        queries=AuditQueries(app_url),
        limiter=MemoryRateLimiter(),
        cache=MemoryCache(),
    )
    return TestClient(create_app(settings, svc))


def test_key_lifecycle(audit_settings: Settings) -> None:
    store = KeyStore(audit_settings.require_app_url(), cache_seconds=0)
    key, prefix = create_key(audit_settings, user_id="carol", name="lifecycle", rate_per_minute=5)
    found = store.lookup(key)
    assert found is not None and found.user_id == "carol" and found.rate_per_minute == 5
    assert store.lookup(key[:-1] + ("A" if key[-1] != "A" else "B")) is None
    assert any(k["prefix"] == prefix and k["revoked_at"] is None for k in list_keys(audit_settings))
    revoke_key(audit_settings, prefix, "test")
    revoke_key(audit_settings, prefix, "twice is fine")
    assert store.lookup(key) is None
    # Only the hash is stored.
    with psycopg.connect(audit_settings.require_app_url()) as c:
        stored = c.execute("SELECT key_hash FROM auth.api_keys WHERE prefix = %s", (prefix,))
        assert stored.fetchone()[0] != key  # type: ignore[index]


def test_service_role_cannot_mint_or_unrevoke_keys(audit_settings: Settings) -> None:
    app = audit_settings.require_app_url()
    grafana = make_conninfo(app, user="grafana_reader", password=GRAFANA_PW)
    assert _can(app, "SELECT count(*) FROM auth.api_keys")
    assert not _can(
        app,
        "INSERT INTO auth.api_keys (prefix, key_hash, user_id, name) VALUES ('x', 'y', 'z', 'n')",
    )
    assert not _can(app, "DELETE FROM auth.api_key_revocations")
    assert not _can(app, "UPDATE auth.api_keys SET daily_budget_usd = 1000")
    assert not _can(grafana, "SELECT key_hash FROM auth.api_keys")


def test_http_ask_is_audited_with_the_key_user(engine: Any, audit_settings: Settings) -> None:
    key, _ = create_key(audit_settings, user_id="dave", name="http", rate_per_minute=10)
    gen = ScriptedGenerator([draft(sql=SQL)], answer="There are N orders.")
    auth = {"Authorization": f"Bearer {key}"}
    with _client(audit_settings, engine(gen)) as c:
        first = c.post("/v1/ask", json={"question": "How many orders?"}, headers=auth).json()
        second = c.post("/v1/ask", json={"question": "how many orders"}, headers=auth).json()
        assert first["status"] == "answered" and second["cached"] is True
        mine = c.get(f"/v1/queries/{first['query_id']}", headers=auth)
        assert mine.status_code == 200 and mine.json()["final_sql"].startswith("SELECT")
        fb = {"query_id": first["query_id"], "rating": 1, "note": "right"}
        assert c.post("/v1/feedback", json=fb, headers=auth).status_code == 201

        other, _ = create_key(audit_settings, user_id="eve", name="other")
        r = c.get(f"/v1/queries/{first['query_id']}", headers={"Authorization": f"Bearer {other}"})
        assert r.status_code == 404

    app_url = audit_settings.require_app_url()
    for qid in (first["query_id"], second["query_id"]):  # the cache hit is audited too
        row = get_query(app_url, qid)
        assert row is not None and row["user_id"] == "dave" and row["source"] == "api"
    cached_row = get_query(app_url, second["query_id"])
    assert cached_row is not None and cached_row["timings"].get("cache_hit") == 1.0
    first_row = get_query(app_url, first["query_id"])
    assert first_row is not None and first_row["feedback"][0]["rating"] == 1


def test_daily_budget_is_read_from_the_audit_trail(engine: Any, audit_settings: Settings) -> None:
    key, _ = create_key(audit_settings, user_id="frank", name="budget", daily_budget_usd=0)
    with _client(audit_settings, engine(ScriptedGenerator([]))) as c:
        r = c.post("/v1/ask", json={"question": "x?"}, headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 429 and "daily budget" in r.json()["detail"]
