"""HTTP service without databases: auth, limits, cache and error mapping."""

from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import date
from decimal import Decimal
from typing import Any

import pytest
from fastapi.testclient import TestClient

from querycraft.api.app import Services, _json_value, create_app
from querycraft.api.cache import (
    MemoryCache,
    answer_fingerprint,
    cache_key,
    lock_key,
    normalize_question,
)
from querycraft.api.limits import MemoryRateLimiter
from querycraft.apikeys import ApiKey, generate_key, hash_key
from querycraft.audit import RequestContext, RunInfo
from querycraft.config import Settings
from querycraft.pipeline import AskResult

GOOD = "qc_" + "a" * 43
KEY = ApiKey(
    id="k1", prefix="qc_aaaaaaa", user_id="alice", name="t", rate_per_minute=3,
    daily_budget_usd=1.0,
)  # fmt: skip


class FakeKeys:
    def __init__(self, spent: float = 0.0, fail_spend: bool = False) -> None:
        self.spent, self.fail_spend = spent, fail_spend

    def lookup(self, key: str) -> ApiKey | None:
        return KEY if key == GOOD else None

    def spent_today(self, user_id: str) -> float:
        if self.fail_spend:
            raise RuntimeError("db down")
        return self.spent


@dataclass
class FakeQueries:
    rows: dict[str, dict[str, Any]] = field(default_factory=dict)
    feedback: list[tuple[str, str, int]] = field(default_factory=list)

    def get(self, query_id: str) -> dict[str, Any] | None:
        return self.rows.get(query_id)

    def add_feedback(self, query_id: str, *, user_id: str, rating: int, note: str | None) -> None:
        self.feedback.append((query_id, user_id, rating))


@dataclass
class FakeEngine:
    status: str = "answered"
    error_kind: str | None = None
    sql: str = "SELECT 42"
    delay: float = 0.0  # seconds an LLM call takes
    asked: list[RequestContext] = field(default_factory=list)
    external: list[AskResult] = field(default_factory=list)
    info: RunInfo = field(
        default_factory=lambda: RunInfo(
            app_version="t",
            git_sha="t",
            llm_provider="t",
            primary_model="m",
            prompt_hash="p",
            glossary_hash="g",
        )
    )

    def ask(
        self, question: str, *, explain: bool = True, ctx: Any = None, on_event: Any = None
    ) -> AskResult:
        emit = on_event or (lambda kind, data: None)
        self.asked.append(ctx)
        emit("status", {"step": "drafting_sql"})
        time.sleep(self.delay)
        r = AskResult(question=question, status=self.status)  # type: ignore[arg-type]
        r.error_kind = self.error_kind
        if self.status == "answered":
            r.answer, r.sql = "42 orders.", self.sql
            r.columns, r.rows = ["n"], [(Decimal("42.5"), date(2017, 1, 1))]
            emit("status", {"step": "running_sql"})
            emit("result", {"sql": r.sql, "columns": r.columns, "rows": r.rows})
            emit("status", {"step": "explaining"})
            for piece in ("42 ", "orders."):
                emit("answer_delta", {"text": piece})
        r.usage.cost_usd = 0.001
        r.timings_ms["total"] = 12.0
        return r

    def record_external(self, result: AskResult, ctx: Any, *, cache_hit: bool = False) -> None:
        self.external.append(result)


class Broken:
    def get(self, key: str) -> None:
        raise RuntimeError("redis down")

    def set(self, key: str, value: Any, ttl: int) -> None:
        raise RuntimeError("redis down")

    def hit(self, key_id: str, limit: int) -> tuple[bool, int]:
        raise RuntimeError("redis down")


class AllowAll:
    def hit(self, key_id: str, limit: int) -> tuple[bool, int]:
        return True, 0


class AnyQuery(FakeQueries):
    """Every query id exists and belongs to alice (feedback tests)."""

    def get(self, query_id: str) -> dict[str, Any] | None:
        return {"id": query_id, "user_id": "alice", "question": "q", "feedback": []}


def client(**kw: Any) -> tuple[TestClient, Services]:
    settings = kw.get("settings") or Settings(_env_file=None)  # type: ignore[call-arg]
    svc = Services(
        settings=settings,
        engine=kw.get("engine") or FakeEngine(),  # type: ignore[arg-type]
        keys=kw.get("keys") or FakeKeys(),
        queries=kw.get("queries") or FakeQueries(),
        limiter=kw.get("limiter") or MemoryRateLimiter(),
        cache=kw.get("cache", MemoryCache()),
    )
    return TestClient(create_app(settings, svc)), svc


AUTH = {"Authorization": f"Bearer {GOOD}"}


def ask(c: TestClient, q: str = "How many orders?", **kw: Any) -> Any:
    return c.post("/v1/ask", json={"question": q}, headers=kw.get("headers", AUTH))


# ------------------------------------------------------------------- auth
def test_health_needs_no_key() -> None:
    c, _ = client()
    with c:
        assert c.get("/healthz").json()["status"] == "ok"
        assert c.get("/readyz").status_code == 200


def test_missing_or_wrong_key_is_401() -> None:
    c, _ = client()
    with c:
        assert ask(c, headers={}).status_code == 401
        r = ask(c, headers={"Authorization": "Bearer qc_nope"})
        assert r.status_code == 401 and r.headers["www-authenticate"] == "Bearer"


def test_keys_are_random_and_only_hashes_compare() -> None:
    a, b = generate_key(), generate_key()
    assert a != b and a.startswith("qc_") and len(a) > 40
    assert hash_key(a) != a and len(hash_key(a)) == 64


# ------------------------------------------------------------------- ask
def test_answer_is_json_safe_and_audited_with_the_key_user() -> None:
    c, svc = client()
    with c:
        r = ask(c)
    body = r.json()
    assert r.status_code == 200 and body["status"] == "answered"
    assert body["rows"] == [[42.5, "2017-01-01"]] and body["cached"] is False
    assert r.headers["x-query-id"] == body["query_id"]
    ctx = svc.engine.asked[0]  # type: ignore[attr-defined]
    assert ctx.user_id == "alice" and ctx.source == "api"


def test_repeat_question_is_served_from_cache_and_still_audited() -> None:
    c, svc = client()
    with c:
        first = ask(c, "How many orders?").json()
        second = ask(c, "  how many ORDERS  ").json()
    assert second["cached"] is True and second["cost_usd"] == 0.0
    assert second["answer"] == first["answer"] and second["query_id"] != first["query_id"]
    assert len(svc.engine.asked) == 1  # type: ignore[attr-defined]
    assert len(svc.engine.external) == 1  # type: ignore[attr-defined]


def test_failures_are_not_cached() -> None:
    c, svc = client(engine=FakeEngine(status="failed"))
    with c:
        r1, r2 = ask(c).json(), ask(c).json()
    assert r1["status"] == r2["status"] == "failed" and not r2["cached"]
    assert "query id" in r1["error"]  # internal details stay in the audit trail
    assert len(svc.engine.asked) == 2  # type: ignore[attr-defined]


@pytest.mark.parametrize(("kind", "code"), [("budget", 503), ("llm", 502)])
def test_budget_and_provider_errors_map_to_status_codes(kind: str, code: int) -> None:
    c, _ = client(engine=FakeEngine(status="failed", error_kind=kind))
    with c:
        assert ask(c).status_code == code


def test_question_length_is_limited() -> None:
    c, _ = client()
    with c:
        assert ask(c, "x" * 501).status_code == 422
        assert ask(c, "   ").status_code == 422


# ------------------------------------------------------------------ limits
def test_rate_limit_returns_429_with_retry_after() -> None:
    c, _ = client(cache=None)
    with c:
        codes = [ask(c).status_code for _ in range(4)]
        last = ask(c)
    assert codes == [200, 200, 200, 429]
    assert 0 < int(last.headers["retry-after"]) <= 60


def test_daily_budget_returns_429() -> None:
    c, _ = client(keys=FakeKeys(spent=1.0))
    with c:
        r = ask(c)
    assert r.status_code == 429 and "daily budget" in r.json()["detail"]


def test_cache_and_limiter_outages_fail_open_but_spend_check_fails_closed() -> None:
    c, _ = client(cache=Broken(), limiter=Broken())
    with c:
        assert ask(c).status_code == 200
    c, _ = client(keys=FakeKeys(fail_spend=True))
    with c:
        assert ask(c).status_code == 503


def test_memory_limiter_counts_per_key() -> None:
    lim = MemoryRateLimiter()
    assert [lim.hit("a", 2)[0] for _ in range(3)] == [True, True, False]
    assert lim.hit("b", 2)[0] is True


# ------------------------------------------------------------- queries
def test_only_your_own_questions_are_visible() -> None:
    mine, theirs = "11111111-1111-1111-1111-111111111111", "22222222-2222-2222-2222-222222222222"
    q = FakeQueries(
        rows={
            mine: {"id": mine, "user_id": "alice", "question": "q", "feedback": []},
            theirs: {"id": theirs, "user_id": "bob", "question": "secret"},
        }
    )
    c, _ = client(queries=q)
    with c:
        assert c.get(f"/v1/queries/{mine}", headers=AUTH).json()["question"] == "q"
        assert c.get(f"/v1/queries/{theirs}", headers=AUTH).status_code == 404
        fb = {"query_id": theirs, "rating": 1}
        assert c.post("/v1/feedback", json=fb, headers=AUTH).status_code == 404
        fb["query_id"] = mine
        assert c.post("/v1/feedback", json=fb, headers=AUTH).status_code == 201
        assert c.post("/v1/feedback", json={**fb, "rating": 5}, headers=AUTH).status_code == 422
    assert q.feedback == [(mine, "alice", 1)]


# ------------------------------------------------------------------ cache
def test_cache_key_covers_everything_that_changes_the_answer() -> None:
    base = {"prompt_hash": "p", "glossary_hash": "g", "model": "m", "data": "d"}
    k = cache_key("How many orders?", **base)
    assert k == cache_key("  how many   orders ", **base)
    for field_name in base:
        assert k != cache_key("How many orders?", **{**base, field_name: "other"})
    assert normalize_question(" A  b? ") == "a b"


def test_memory_cache_expires_and_is_bounded() -> None:
    c = MemoryCache(max_items=2)
    c.set("a", {"v": 1}, ttl=60)
    c.set("b", {"v": 2}, ttl=60)
    c.set("c", {"v": 3}, ttl=60)
    assert c.get("a") is None and c.get("c") == {"v": 3}
    c.set("d", {"v": 4}, ttl=0)
    time.sleep(0.01)
    assert c.get("d") is None


def test_json_values() -> None:
    assert _json_value(Decimal("1.5")) == 1.5
    assert _json_value(date(2018, 1, 2)) == "2018-01-02"
    assert _json_value(b"\x01") == "01"


# ---------------------------------------------------------------------- UI
def test_ui_is_served_with_a_strict_content_security_policy() -> None:
    c, _ = client()
    with c:
        page = c.get("/")
        js = c.get("/static/app.js")
        assert c.head("/").status_code == 200
        health = c.get("/healthz")
    assert page.status_code == 200 and "QueryCraft" in page.text
    csp = page.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp
    assert "unsafe-inline" not in csp
    assert page.headers["x-frame-options"] == "DENY"
    assert js.status_code == 200 and "content-security-policy" in js.headers
    assert "content-security-policy" not in health.headers  # /docs needs its CDN
    assert health.headers["x-content-type-options"] == "nosniff"


def test_ui_never_writes_untrusted_text_as_html() -> None:
    from querycraft.api.app import STATIC_DIR

    js = (STATIC_DIR / "app.js").read_text()
    html = (STATIC_DIR / "index.html").read_text()
    for sink in ("innerHTML", "outerHTML", "insertAdjacentHTML", "document.write", "eval("):
        assert sink not in js, sink
    assert "<script>" not in html and "style=" not in html  # CSP blocks inline code


def test_answers_are_not_cached_by_browsers_or_proxies() -> None:
    c, _ = client()
    with c:
        assert ask(c).headers["cache-control"] == "no-store"


# ------------------------------------------------- feedback evicts the cache
def thumbs(c: TestClient, query_id: str, rating: int) -> Any:
    return c.post("/v1/feedback", json={"query_id": query_id, "rating": rating}, headers=AUTH)


def test_thumbs_down_removes_the_answer_from_the_cache() -> None:
    c, svc = client(queries=AnyQuery(), engine=FakeEngine(), limiter=AllowAll())
    with c:
        first = ask(c).json()
        assert ask(c).json()["cached"] is True
        r = thumbs(c, first["query_id"], -1)
        assert r.status_code == 201 and r.json() == {"status": "recorded", "cache_evicted": True}
        svc.engine.sql = "SELECT 43"  # type: ignore[attr-defined]  # a different answer
        fresh = ask(c).json()
        assert fresh["cached"] is False and fresh["sql"] == "SELECT 43"
        assert ask(c).json()["cached"] is True  # the new answer is cached normally
    assert len(svc.engine.asked) == 2  # type: ignore[attr-defined]


def test_thumbs_down_on_a_cache_hit_also_evicts() -> None:
    c, _ = client(queries=AnyQuery(), limiter=AllowAll())
    with c:
        ask(c)
        hit = ask(c).json()
        assert hit["cached"] is True
        assert thumbs(c, hit["query_id"], -1).json()["cache_evicted"] is True
        assert ask(c).json()["cached"] is False


def test_rejected_sql_is_not_cached_again() -> None:
    c, svc = client(queries=AnyQuery(), limiter=AllowAll())
    with c:
        first = ask(c).json()
        thumbs(c, first["query_id"], -1)
        again = ask(c).json()  # the model writes the same SQL again
        assert again["cached"] is False and again["sql"] == first["sql"]
        assert ask(c).json()["cached"] is False  # still answered, never cached
    assert len(svc.engine.asked) == 3  # type: ignore[attr-defined]


def test_thumbs_up_and_unknown_or_stale_ids_change_nothing() -> None:
    cache = MemoryCache()
    c, svc = client(queries=AnyQuery(), cache=cache, limiter=AllowAll())
    with c:
        first = ask(c).json()
        assert thumbs(c, first["query_id"], 1).json()["cache_evicted"] is False
        unknown = "33333333-3333-3333-3333-333333333333"
        assert thumbs(c, unknown, -1).json()["cache_evicted"] is False
        # Someone else already replaced the entry with a newer answer: a late
        # thumbs-down on the old answer must not remove the new one.
        info = svc.engine.info
        ck = cache_key("How many orders?", prompt_hash=info.prompt_hash,
                       glossary_hash=info.glossary_hash, model=info.primary_model,
                       data=svc.settings.data_version)  # fmt: skip
        newer = {**cache.get(ck), "sql": "SELECT 44"}  # type: ignore[dict-item]
        cache.set(ck, newer, 60)
        assert thumbs(c, first["query_id"], -1).json()["cache_evicted"] is False
        assert ask(c).json()["cached"] is True
    assert len(svc.engine.asked) == 1  # type: ignore[attr-defined]


def test_answer_fingerprint_ignores_rewording() -> None:
    a = {"status": "answered", "sql": "SELECT 1", "answer": "One."}
    assert answer_fingerprint(a) == answer_fingerprint({**a, "answer": "It is one."})
    assert answer_fingerprint(a) != answer_fingerprint({**a, "sql": "SELECT 2"})


# ----------------------------------------------------------- single-flight
def concurrent_asks(c: TestClient, n: int, stagger: float = 0.02) -> list[Any]:
    def one(i: int) -> Any:
        time.sleep(i * stagger)  # the first request takes the lock
        return ask(c).json()

    with ThreadPoolExecutor(max_workers=n) as pool:
        return list(pool.map(one, range(n)))


def test_identical_concurrent_questions_share_one_llm_call() -> None:
    c, svc = client(engine=FakeEngine(delay=0.4), limiter=AllowAll())
    with c:
        out = concurrent_asks(c, 5)
    assert len(svc.engine.asked) == 1  # type: ignore[attr-defined]
    assert [o["status"] for o in out] == ["answered"] * 5
    assert sum(o["cached"] for o in out) == 4 and all(
        o["cost_usd"] == 0 for o in out if o["cached"]
    )
    waits = [r.timings_ms.get("singleflight_wait") for r in svc.engine.external]  # type: ignore[attr-defined]
    assert len(waits) == 4 and all(w is not None and w > 0 for w in waits)
    assert len({o["query_id"] for o in out}) == 5  # each request is its own audited query


def test_waiters_take_over_when_the_leader_fails() -> None:
    # Failures are not cached, so each waiter in turn takes the lock and tries.
    c, svc = client(engine=FakeEngine(status="failed", delay=0.1), limiter=AllowAll())
    with c:
        out = concurrent_asks(c, 3)
    assert [o["status"] for o in out] == ["failed"] * 3
    assert len(svc.engine.asked) == 3  # type: ignore[attr-defined]


def test_waiting_is_bounded_when_the_lock_is_never_released() -> None:
    settings = Settings(_env_file=None, api_singleflight_wait_seconds=0.3)  # type: ignore[call-arg]
    cache = MemoryCache()
    c, svc = client(settings=settings, cache=cache)
    info = svc.engine.info
    ck = cache_key("How many orders?", prompt_hash=info.prompt_hash,
                   glossary_hash=info.glossary_hash, model=info.primary_model,
                   data=settings.data_version)  # fmt: skip
    assert cache.acquire(lock_key(ck), ttl=60) is not None  # a stuck request holds it
    with c:
        t = time.perf_counter()
        r = ask(c).json()
    assert r["status"] == "answered" and 0.3 <= time.perf_counter() - t < 2
    assert len(svc.engine.asked) == 1  # type: ignore[attr-defined]


def test_single_flight_can_be_turned_off() -> None:
    settings = Settings(_env_file=None, api_singleflight_wait_seconds=0)  # type: ignore[call-arg]
    c, svc = client(settings=settings, engine=FakeEngine(delay=0.3), limiter=AllowAll())
    with c:
        concurrent_asks(c, 3)
    assert len(svc.engine.asked) == 3  # type: ignore[attr-defined]


def test_memory_lock_is_exclusive_owned_and_expires() -> None:
    cache = MemoryCache()
    token = cache.acquire("L", ttl=0.05)
    assert token is not None and cache.acquire("L", ttl=1) is None
    cache.release("L", "not-the-owner")
    assert cache.acquire("L", ttl=1) is None  # a stranger can't release it
    time.sleep(0.06)
    late = cache.acquire("L", ttl=1)  # expired: someone else may take it
    assert late is not None
    cache.release("L", token)  # the old owner's release doesn't steal it back
    assert cache.acquire("L", ttl=1) is None
    cache.release("L", late)
    assert cache.acquire("L", ttl=1) is not None


def test_memory_cache_delete() -> None:
    cache = MemoryCache()
    cache.set("a", {"v": 1}, 60)
    cache.delete("a")
    cache.delete("missing")
    assert cache.get("a") is None


def test_lock_is_thread_safe() -> None:
    cache = MemoryCache()
    winners: list[str] = []
    barrier = threading.Barrier(8)

    def grab() -> None:
        barrier.wait()
        if (t := cache.acquire("L", ttl=5)) is not None:
            winners.append(t)

    threads = [threading.Thread(target=grab) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert len(winners) == 1
