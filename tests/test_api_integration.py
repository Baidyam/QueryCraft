"""HTTP service against a real Postgres: API keys, privileges, audit rows.

Run with:  make test-integration
"""

from __future__ import annotations

import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import psycopg
import pytest
from fastapi.testclient import TestClient
from psycopg.conninfo import make_conninfo

from querycraft.api.app import AuditQueries, Services, create_app
from querycraft.api.cache import AnswerCache, MemoryCache, RedisCache, rejected_key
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


def _client(settings: Settings, eng: Any, cache: AnswerCache | None = None) -> TestClient:
    app_url = settings.require_app_url()
    svc = Services(
        settings=settings,
        engine=eng,
        keys=KeyStore(app_url, cache_seconds=0),  # no caching: revocation is immediate
        queries=AuditQueries(app_url),
        limiter=MemoryRateLimiter(),
        cache=cache if cache is not None else MemoryCache(),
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


def test_streamed_answer_runs_real_sql_and_is_audited(
    engine: Any, audit_settings: Settings
) -> None:
    from querycraft.ui.client import parse_sse

    key, _ = create_key(audit_settings, user_id="sam", name="stream", rate_per_minute=10)
    gen = ScriptedGenerator([draft(sql=SQL)], answer="There are N orders.")
    auth = {"Authorization": f"Bearer {key}"}
    with _client(audit_settings, engine(gen)) as c:
        r = c.post("/v1/ask/stream", json={"question": "How many orders?"}, headers=auth)
    events = list(parse_sse(iter(r.text.split("\n"))))
    kinds = [k for k, _ in events]
    assert kinds.index("result") < kinds.index("answer_delta") < kinds.index("done")
    result = dict(events)["result"]
    assert result["columns"] == ["orders"] and result["rows"][0][0] > 0  # the real sample
    done = dict(events)["done"]
    row = get_query(audit_settings.require_app_url(), done["query_id"])
    assert row is not None and row["user_id"] == "sam" and row["status"] == "answered"
    # When the table was ready vs the whole answer: what streaming saves.
    assert 0 < row["timings"]["result_ready"] <= row["timings"]["total"]


def test_daily_budget_is_read_from_the_audit_trail(engine: Any, audit_settings: Settings) -> None:
    key, _ = create_key(audit_settings, user_id="frank", name="budget", daily_budget_usd=0)
    with _client(audit_settings, engine(ScriptedGenerator([]))) as c:
        r = c.post("/v1/ask", json={"question": "x?"}, headers={"Authorization": f"Bearer {key}"})
    assert r.status_code == 429 and "daily budget" in r.json()["detail"]


# ------------------------------------------------------------------ Redis
@pytest.fixture
def redis_cache() -> Any:
    """The throwaway redis-test container (`make test-integration` starts it)."""
    url = os.environ.get("TEST_REDIS_URL")
    if not url:
        pytest.skip("TEST_REDIS_URL not set; run `make test-integration`")
    import redis

    client = redis.Redis.from_url(url, socket_timeout=2)
    client.flushdb()  # a dedicated test instance: safe to clear
    yield RedisCache(client)
    client.flushdb()


def test_redis_lock_is_exclusive_owned_and_expires(redis_cache: RedisCache) -> None:
    token = redis_cache.acquire("qc:lock:t", ttl=0.2)
    assert token is not None and redis_cache.acquire("qc:lock:t", ttl=1) is None
    redis_cache.release("qc:lock:t", "not-the-owner")
    assert redis_cache.acquire("qc:lock:t", ttl=1) is None
    time.sleep(0.3)
    late = redis_cache.acquire("qc:lock:t", ttl=5)
    assert late is not None
    redis_cache.release("qc:lock:t", token)  # expired owner can't delete the new lock
    assert redis_cache.client.get("qc:lock:t") == late.encode()
    redis_cache.release("qc:lock:t", late)
    assert redis_cache.client.get("qc:lock:t") is None


class SlowGenerator(ScriptedGenerator):
    """An LLM that takes a while, so concurrent requests overlap."""

    def __init__(self, n: int, delay: float) -> None:
        super().__init__([draft(sql=SQL) for _ in range(n)], answer="There are N orders.")
        self.delay, self.calls = delay, 0
        self._lock = threading.Lock()

    def generate(self, conv: Any) -> Any:
        with self._lock:
            self.calls += 1
        time.sleep(self.delay)
        with self._lock:
            return super().generate(conv)


def test_two_api_instances_share_one_llm_call_through_redis(
    engine: Any, audit_settings: Settings, redis_cache: RedisCache
) -> None:
    """Two replicas behind a load balancer, one Redis: the same new question
    arriving at both at once costs one LLM call, and every request is audited."""
    key, _ = create_key(audit_settings, user_id="grace", name="sf", rate_per_minute=100)
    auth = {"Authorization": f"Bearer {key}"}
    gen = SlowGenerator(n=6, delay=0.5)
    eng = engine(gen)
    a, b = _client(audit_settings, eng, redis_cache), _client(audit_settings, eng, redis_cache)
    with a, b:

        def one(i: int) -> Any:
            time.sleep(i * 0.05)
            c = a if i % 2 == 0 else b
            return c.post("/v1/ask", json={"question": "How many orders now?"}, headers=auth).json()

        with ThreadPoolExecutor(max_workers=6) as pool:
            out = list(pool.map(one, range(6)))
    assert gen.calls == 1
    assert [o["status"] for o in out] == ["answered"] * 6 and sum(o["cached"] for o in out) == 5
    app_url = audit_settings.require_app_url()
    waited = [get_query(app_url, o["query_id"]) for o in out if o["cached"]]
    assert all(r is not None and r["timings"].get("singleflight_wait", 0) > 0 for r in waited)


def test_thumbs_down_evicts_from_redis_and_blocks_the_same_sql(
    engine: Any, audit_settings: Settings, redis_cache: RedisCache
) -> None:
    key, _ = create_key(audit_settings, user_id="heidi", name="evict", rate_per_minute=100)
    auth = {"Authorization": f"Bearer {key}"}
    gen = ScriptedGenerator([draft(sql=SQL) for _ in range(3)], answer="There are N orders.")
    with _client(audit_settings, engine(gen), redis_cache) as c:
        q = {"question": "How many orders in total?"}
        first = c.post("/v1/ask", json=q, headers=auth).json()
        keys = redis_cache.client.keys("qc:ans:*")
        assert len(keys) == 1 and redis_cache.client.exists(f"qc:qid:{first['query_id']}")

        fb = {"query_id": first["query_id"], "rating": -1, "note": "wrong"}
        r = c.post("/v1/feedback", json=fb, headers=auth)
        assert r.status_code == 201 and r.json()["cache_evicted"] is True
        assert redis_cache.client.keys("qc:ans:*") == []
        assert redis_cache.client.exists(rejected_key(keys[0].decode()))

        again = c.post("/v1/ask", json=q, headers=auth).json()  # same SQL from the model
        assert again["cached"] is False and redis_cache.client.keys("qc:ans:*") == []
    row = get_query(audit_settings.require_app_url(), first["query_id"])
    assert row is not None and row["feedback"][0]["rating"] == -1
