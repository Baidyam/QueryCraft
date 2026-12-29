"""HTTP service: the same engine as the CLI, behind API keys, rate limits, a
per-user daily budget and an answer cache.

    querycraft serve                      # http://127.0.0.1:8000, docs at /docs

Endpoints:
    POST /v1/ask            question -> answer, SQL, result rows, query id
    POST /v1/ask/stream     the same, as server-sent events: progress, then the
                            table as soon as the SQL has run, then the answer
                            text as it is written, then the full response
    POST /v1/feedback       thumbs up/down on one of your own answers
    GET  /v1/queries/{id}   one of your own past questions, from the audit trail
    GET  /healthz           process is up (no dependencies checked)
    GET  /readyz            databases (and Redis, if configured) reachable

Every request to /v1/ask is recorded in the audit trail with the key's user id,
including cache hits, so "every question is stored" holds for the API too.

Cache behaviour (details in querycraft.api.cache and docs/API.md):
    * a repeat question is answered from the cache, for free
    * identical new questions arriving together share one LLM call (single-flight)
    * a thumbs-down removes the rated answer from the cache and stops the same
      SQL being cached again for one TTL
"""

from __future__ import annotations

import json
import logging
import queue
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Any, Literal, Protocol

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from querycraft import __version__
from querycraft.api import metrics
from querycraft.api.cache import (
    CACHEABLE,
    AnswerCache,
    MemoryCache,
    RedisCache,
    answer_fingerprint,
    cache_key,
    lock_key,
    rejected_key,
    served_key,
)
from querycraft.api.limits import MemoryRateLimiter, RateLimiter, RedisRateLimiter
from querycraft.apikeys import ApiKey, KeyStore
from querycraft.audit import RequestContext
from querycraft.config import Settings
from querycraft.pipeline import AskResult, EventSink, QueryEngine
from querycraft.pools import Connector, Pools
from querycraft.runinfo import git_sha

log = logging.getLogger(__name__)

STATIC_DIR = Path(__file__).parent / "static"

# The UI's pages: no inline scripts or styles, nothing loaded from other
# origins, not frameable. (Not applied to /docs, which loads Swagger from a CDN.)
UI_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; "
        "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'"
    ),
    "X-Frame-Options": "DENY",
}
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
}


# ------------------------------------------------------------------ schemas


class AskRequest(BaseModel):
    question: str = Field(min_length=1, max_length=5_000)
    session_id: str | None = Field(default=None, max_length=100)
    explain: bool = True  # False: skip the plain-language answer (one LLM call fewer)


class AskResponse(BaseModel):
    query_id: str
    status: str  # answered | clarify | refused | failed
    answer: str | None = None
    clarifying_question: str | None = None
    sql: str | None = None
    columns: list[str] = []
    rows: list[list[Any]] = []
    row_count: int = 0
    truncated: bool = False
    assumptions: list[str] = []
    error: str | None = None
    cached: bool = False
    cost_usd: float = 0.0
    latency_ms: float = 0.0
    trace_id: str | None = None


class FeedbackRequest(BaseModel):
    query_id: uuid.UUID
    rating: Literal[-1, 1]
    note: str | None = Field(default=None, max_length=1_000)


class FeedbackResponse(BaseModel):
    status: Literal["recorded"] = "recorded"
    # True when a thumbs-down removed the answer from the shared cache, so the
    # next person asking gets a freshly generated answer.
    cache_evicted: bool = False


# ----------------------------------------------------------------- services


class Keys(Protocol):
    def lookup(self, key: str) -> ApiKey | None: ...
    def spent_today(self, user_id: str) -> float: ...


class Queries(Protocol):
    def get(self, query_id: str) -> dict[str, Any] | None: ...
    def add_feedback(
        self, query_id: str, *, user_id: str, rating: int, note: str | None
    ) -> None: ...


class AuditQueries:
    def __init__(self, target: str | Connector) -> None:
        self.target = target  # app-role URL, or the app pool's connector

    def get(self, query_id: str) -> dict[str, Any] | None:
        from querycraft.audit import get_query

        return get_query(self.target, query_id)

    def add_feedback(self, query_id: str, *, user_id: str, rating: int, note: str | None) -> None:
        from querycraft.audit import add_feedback

        add_feedback(self.target, query_id, user_id=user_id, rating=rating, note=note)


@dataclass
class Services:
    settings: Settings
    engine: QueryEngine
    keys: Keys
    queries: Queries
    limiter: RateLimiter
    cache: AnswerCache | None
    checks: dict[str, Callable[[], None]] = field(default_factory=dict)
    pools: Pools | None = None  # closed on shutdown

    @classmethod
    def from_settings(cls, settings: Settings) -> Services:
        from querycraft.pipeline import build_engine

        settings.require_app_url()  # keys, the audit trail and the spend ledger live there
        pools = Pools.from_settings(settings)
        try:
            engine = build_engine(settings, pools=pools)
        except Exception:
            pools.close()
            raise

        def db_check(connector: Connector) -> Callable[[], None]:
            # Through the pool: proves the database is reachable AND that this
            # instance can still get a connection (a saturated pool is not ready).
            def check() -> None:
                with connector() as conn:
                    conn.execute("SELECT 1")

            return check

        checks = {
            "reader_db": db_check(pools.reader.connection),
            "audit_db": db_check(pools.app.connection),
        }
        limiter: RateLimiter
        cache: AnswerCache | None
        if settings.redis_url is not None:
            import redis

            client = redis.Redis.from_url(
                settings.redis_url.get_secret_value(),
                socket_timeout=1,
                socket_connect_timeout=1,
            )
            limiter, cache = RedisRateLimiter(client), RedisCache(client)

            def redis_check() -> None:
                client.ping()

            checks["redis"] = redis_check
        else:
            log.warning("REDIS_URL not set: rate limits and cache are per process")
            limiter, cache = MemoryRateLimiter(), MemoryCache()
        return cls(
            settings=settings,
            engine=engine,
            keys=KeyStore(
                pools.app.connection,
                cache_seconds=settings.api_key_cache_seconds,
                spend_cache_seconds=settings.api_spend_cache_seconds,
            ),
            queries=AuditQueries(pools.app.connection),
            limiter=limiter,
            cache=cache if settings.api_cache_ttl_seconds > 0 else None,
            checks=checks,
            pools=pools,
        )


# ------------------------------------------------------------------ helpers


def _json_value(v: Any) -> Any:
    if isinstance(v, Decimal):
        return float(v)
    if isinstance(v, datetime | date):
        return v.isoformat()
    if isinstance(v, uuid.UUID):
        return str(v)
    if isinstance(v, bytes | memoryview):
        return bytes(v).hex()
    return v


def _public_error(result: AskResult) -> str | None:
    """What the caller sees. Full details stay in the audit trail (by query id)."""
    if result.status == "refused":
        return result.error or "This request was refused."
    if result.status == "failed":
        return "Could not answer this question. Use the query id to look up details."
    return None


def to_response(result: AskResult, *, cached: bool = False) -> AskResponse:
    return AskResponse(
        query_id=str(result.query_id),
        status=result.status,
        answer=result.answer,
        clarifying_question=result.clarifying_question,
        sql=result.sql,
        columns=list(result.columns),
        rows=[[_json_value(v) for v in r] for r in result.rows],
        row_count=len(result.rows),
        truncated=result.truncated,
        assumptions=list(result.assumptions),
        error=_public_error(result),
        cached=cached,
        cost_usd=round(result.usage.cost_usd, 6),
        latency_ms=result.timings_ms.get("total", 0.0),
        trace_id=result.trace_id,
    )


def _from_cache(question: str, payload: dict[str, Any]) -> AskResult:
    """A fresh result (new query id, zero cost) carrying a cached answer."""
    return AskResult(
        question=question,
        status=payload["status"],
        answer=payload.get("answer"),
        clarifying_question=payload.get("clarifying_question"),
        sql=payload.get("sql"),
        columns=payload.get("columns", []),
        rows=[tuple(r) for r in payload.get("rows", [])],
        truncated=payload.get("truncated", False),
        assumptions=payload.get("assumptions", []),
    )


CACHED_FIELDS = {
    "status",
    "answer",
    "clarifying_question",
    "sql",
    "columns",
    "rows",
    "truncated",
    "assumptions",
}
POLL_SECONDS = 0.2  # how often a single-flight waiter checks for the leader's answer
KEEPALIVE_SECONDS = 15.0  # an SSE comment this often keeps proxies from closing a quiet stream
# Events after which the user has something to read (the time-to-content metric).
CONTENT_EVENTS = frozenset({"result", "answer_delta", "done"})

_FAILED = object()


def _cache_op(what: str, fn: Callable[[], Any]) -> Any:
    """Run one cache operation; on any error log it and return _FAILED.
    The cache only ever saves money, so its outages never fail a request."""
    try:
        return fn()
    except Exception as e:
        log.error(f"cache {what} failed", extra={"error": f"{type(e).__name__}: {e}"})
        metrics.DEPENDENCY_ERRORS.labels("redis").inc()
        return _FAILED


def _services(request: Request) -> Services:
    svc: Services = request.app.state.services
    return svc


_bearer = HTTPBearer(auto_error=False)


def authenticate(
    request: Request,
    creds: Annotated[HTTPAuthorizationCredentials | None, Depends(_bearer)],
) -> ApiKey:
    if creds is None:
        raise HTTPException(401, "missing API key", headers={"WWW-Authenticate": "Bearer"})
    try:
        key = _services(request).keys.lookup(creds.credentials)
    except Exception as e:
        log.error("key lookup failed", extra={"error": f"{type(e).__name__}: {e}"})
        metrics.DEPENDENCY_ERRORS.labels("audit_db").inc()
        raise HTTPException(503, "authentication backend unavailable") from e
    if key is None:
        raise HTTPException(
            401, "invalid, expired or revoked API key", headers={"WWW-Authenticate": "Bearer"}
        )
    return key


AuthKey = Annotated[ApiKey, Depends(authenticate)]


def _valid_question(svc: Services, raw: str) -> str:
    question = raw.strip()
    if not question or len(question) > svc.settings.api_max_question_chars:
        raise HTTPException(
            422, f"question must be 1 to {svc.settings.api_max_question_chars} characters"
        )
    return question


def _enforce_limits(svc: Services, key: ApiKey) -> None:
    try:
        allowed, reset = svc.limiter.hit(key.id, key.rate_per_minute)
    except Exception as e:  # fail open: the daily budget still caps spend
        log.error("rate limiter unavailable", extra={"error": f"{type(e).__name__}: {e}"})
        metrics.DEPENDENCY_ERRORS.labels("redis").inc()
        allowed, reset = True, 0
    if not allowed:
        raise HTTPException(
            429,
            f"rate limit: {key.rate_per_minute} questions per minute",
            headers={"Retry-After": str(reset)},
        )
    try:
        spent = svc.keys.spent_today(key.user_id)
    except Exception as e:  # fail closed: without the spend figure, don't spend
        log.error("spend lookup failed", extra={"error": f"{type(e).__name__}: {e}"})
        metrics.DEPENDENCY_ERRORS.labels("audit_db").inc()
        raise HTTPException(503, "budget check unavailable") from e
    if spent >= key.daily_budget_usd:
        raise HTTPException(
            429, f"daily budget of ${key.daily_budget_usd:.2f} reached; resets at 00:00 UTC"
        )


def _answer(
    svc: Services,
    question: str,
    explain: bool,
    ctx: RequestContext,
    response: Response,
    key: ApiKey,
    on_event: EventSink | None = None,
) -> AskResponse:
    """Run the engine (LLM + database) and map provider failures to status codes."""
    result = svc.engine.ask(question, explain=explain, ctx=ctx, on_event=on_event)
    metrics.ASK_OUTCOMES.labels(result.status, "llm").inc()
    metrics.LLM_COST.inc(max(result.usage.cost_usd, 0.0))
    if result.error_kind == "db":
        metrics.DEPENDENCY_ERRORS.labels("reader_db").inc()
    response.headers["X-Query-Id"] = str(result.query_id)
    log.info(
        "api ask",
        extra={"query_id": str(result.query_id), "user": key.user_id, "status": result.status},
    )
    if result.error_kind == "budget":
        raise HTTPException(503, "the service's LLM budget is used up; try again later")
    if result.error_kind == "llm":
        raise HTTPException(502, "the language model provider is unavailable; try again")
    if result.error_kind == "db":
        raise HTTPException(
            503, "the database is busy or unavailable; try again", headers={"Retry-After": "5"}
        )
    return to_response(result)


def _remember_served(
    cache: AnswerCache, ttl: int, query_id: uuid.UUID, ck: str, payload: dict[str, Any]
) -> None:
    """Note which cache entry (and which answer) a query id was given, so a
    thumbs-down on that id can find the entry later."""
    entry = {"key": ck, "fp": answer_fingerprint(payload)}
    _cache_op("write", lambda: cache.set(served_key(str(query_id)), entry, ttl))


def _store(cache: AnswerCache, ttl: int, ck: str, out: AskResponse) -> None:
    payload = out.model_dump(include=CACHED_FIELDS)
    fp = answer_fingerprint(payload)
    rejected = _cache_op("read", lambda: cache.get(rejected_key(ck)))
    if isinstance(rejected, dict) and rejected.get("fp") == fp:
        # Users thumbs-downed exactly this SQL: answer, but don't cache it again.
        log.info("not caching a rejected answer", extra={"query_id": out.query_id})
        metrics.CACHE_EVENTS.labels("rejected_not_stored").inc()
        return
    if _cache_op("write", lambda: cache.set(ck, payload, ttl)) is not _FAILED:
        metrics.CACHE_EVENTS.labels("stored").inc()
    _remember_served(cache, ttl, uuid.UUID(out.query_id), ck, payload)


def _evict(cache: AnswerCache, ttl: int, query_id: str) -> bool:
    """Thumbs-down: drop the cached answer this query id was served, if the
    cache still holds that same answer (not a newer one), and block it from
    being cached again for one TTL. Returns whether an entry was removed."""
    served = _cache_op("read", lambda: cache.get(served_key(query_id)))
    if not isinstance(served, dict):
        return False
    ck, fp = served.get("key"), served.get("fp")
    if not isinstance(ck, str) or not isinstance(fp, str):
        return False
    _cache_op("write", lambda: cache.set(rejected_key(ck), {"fp": fp}, ttl))
    current = _cache_op("read", lambda: cache.get(ck))
    if not isinstance(current, dict) or answer_fingerprint(current) != fp:
        return False
    evicted = _cache_op("delete", lambda: cache.delete(ck)) is not _FAILED
    if evicted:
        metrics.CACHE_EVENTS.labels("evicted").inc()
    return evicted


def _serve(
    svc: Services,
    question: str,
    explain: bool,
    ctx: RequestContext,
    response: Response,
    key: ApiKey,
    on_event: EventSink | None = None,
) -> AskResponse:
    """The whole /v1/ask flow after validation and limits: cache, single-flight,
    the engine, and storing the answer. Shared by /v1/ask and /v1/ask/stream;
    `on_event` receives the engine's progress events (streaming only)."""
    t0 = time.perf_counter()

    def emit(kind: str, data: dict[str, Any]) -> None:
        if on_event is not None:
            on_event(kind, data)

    cache, settings = svc.cache, svc.settings
    if cache is None:
        return _answer(svc, question, explain, ctx, response, key, on_event)

    info = svc.engine.info
    ck = cache_key(
        question,
        prompt_hash=info.prompt_hash,
        glossary_hash=info.glossary_hash,
        model=info.primary_model,
        data=settings.data_version,
    )

    def serve_hit(hit: dict[str, Any], waited_ms: float | None = None) -> AskResponse:
        result = _from_cache(question, hit)
        result.timings_ms = {"total": round((time.perf_counter() - t0) * 1000, 1)}
        if waited_ms is not None:  # answered by another request's LLM call
            result.timings_ms["singleflight_wait"] = round(waited_ms, 1)
        svc.engine.record_external(result, ctx, cache_hit=True)
        source = "cache" if waited_ms is None else "coalesced"
        metrics.ASK_OUTCOMES.labels(result.status, source).inc()
        metrics.CACHE_EVENTS.labels("hit" if waited_ms is None else "coalesced").inc()
        _remember_served(cache, settings.api_cache_ttl_seconds, result.query_id, ck, hit)
        response.headers["X-Query-Id"] = str(result.query_id)
        log.info(
            "api ask",
            extra={
                "query_id": str(result.query_id),
                "user": key.user_id,
                "cached": True,
                "coalesced": waited_ms is not None,
            },
        )
        return to_response(result, cached=True)

    hit = _cache_op("read", lambda: cache.get(ck))
    if hit not in (None, _FAILED):
        return serve_hit(hit)
    metrics.CACHE_EVENTS.labels("miss").inc()

    # Single-flight: one request per question computes; identical ones wait.
    token: str | None = None
    lk = lock_key(ck)
    wait = settings.api_singleflight_wait_seconds
    if wait > 0 and hit is not _FAILED:
        started = time.monotonic()
        told_waiting = False
        while True:
            got = _cache_op(
                "lock", lambda: cache.acquire(lk, settings.api_singleflight_lock_seconds)
            )
            if got is _FAILED:
                break  # fail open: compute without the lock
            if got is not None:
                token = got
                break
            if time.monotonic() - started >= wait:
                log.warning("single-flight wait timed out", extra={"user": key.user_id})
                metrics.CACHE_EVENTS.labels("wait_timeout").inc()
                break
            if not told_waiting:
                told_waiting = True
                emit("status", {"step": "waiting"})
            time.sleep(POLL_SECONDS)
            waiting = _cache_op("read", lambda: cache.get(ck))
            if waiting not in (None, _FAILED):
                return serve_hit(waiting, waited_ms=(time.monotonic() - started) * 1000)

    try:
        if token is not None:
            # The previous holder may have finished between our first read
            # and taking the lock: check once more before paying for the LLM.
            again = _cache_op("read", lambda: cache.get(ck))
            if again not in (None, _FAILED):
                return serve_hit(again)
        out = _answer(svc, question, explain, ctx, response, key, on_event)
        if out.status in CACHEABLE:
            _store(cache, settings.api_cache_ttl_seconds, ck, out)
        return out
    finally:
        if token is not None:
            held = token
            _cache_op("unlock", lambda: cache.release(lk, held))


# ---------------------------------------------------------------------- app


def create_app(settings: Settings | None = None, services: Services | None = None) -> FastAPI:
    """`services` is injected by tests; otherwise built from settings at startup."""

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if services is not None:
            app.state.services = services
        else:
            app.state.services = Services.from_settings(settings or Settings())
        svc: Services = app.state.services
        import anyio.to_thread

        anyio.to_thread.current_default_thread_limiter().total_tokens = svc.settings.api_threads
        metrics.POOLS.pools = svc.pools
        # Each streamed answer runs in its own thread, outside the request
        # thread pool, so they get their own cap of the same size.
        app.state.stream_slots = threading.BoundedSemaphore(svc.settings.api_threads)
        stop_metrics = (
            metrics.serve(svc.settings.metrics_port) if svc.settings.metrics_port else None
        )
        yield
        if stop_metrics is not None:
            stop_metrics()
        metrics.POOLS.pools = None
        if svc.pools is not None:
            svc.pools.close()  # graceful shutdown: return connections

    app = FastAPI(
        title="QueryCraft",
        version=__version__,
        description="Ask questions about the Olist e-commerce data in plain language.",
        lifespan=lifespan,
        # FastAPI's built-in OpenTelemetry switches itself on once a tracer is
        # configured: a span for every request (the 10 s health check
        # included) plus spans for dependencies, endpoint and serialization.
        # In Langfuse that buried each question under ~5 noise spans. The
        # trace is ours instead: one `ask` span per question as the root,
        # with SQL and LLM children. HTTP-level numbers come from Prometheus.
        # (No `logs` either: exception messages can carry question text.)
        telemetry={"tracing": False, "metrics": False, "logs": False},
    )

    app.middleware("http")(metrics.track)

    @app.middleware("http")
    async def security_headers(request: Request, call_next: Any) -> Any:
        response = await call_next(request)
        response.headers.update(SECURITY_HEADERS)
        path = request.url.path
        if path == "/" or path.startswith("/static/"):
            response.headers.update(UI_HEADERS)
        if path.startswith("/v1/"):
            response.headers["Cache-Control"] = "no-store"  # answers are per user
        return response

    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")

    @app.api_route("/", methods=["GET", "HEAD"], include_in_schema=False)
    def ui() -> FileResponse:
        return FileResponse(STATIC_DIR / "index.html")

    build_sha = git_sha()  # the deploy pipeline waits until this matches what it shipped

    @app.get("/healthz")
    def healthz() -> dict[str, str]:
        return {"status": "ok", "version": __version__, "git_sha": build_sha}

    @app.get("/readyz")
    def readyz(request: Request) -> JSONResponse:
        results: dict[str, str] = {}
        for name, check in _services(request).checks.items():
            try:
                check()
                results[name] = "ok"
            except Exception as e:
                results[name] = f"error: {type(e).__name__}"
        ready = all(v == "ok" for v in results.values())
        body: dict[str, Any] = {"status": "ready" if ready else "not ready", "checks": results}
        pools = _services(request).pools
        if pools is not None:
            body["pools"] = pools.stats()  # size, idle, waiting: a saturation signal
        return JSONResponse(
            body,
            status_code=200 if ready else 503,
        )

    @app.post("/v1/ask")
    def ask(body: AskRequest, request: Request, response: Response, key: AuthKey) -> AskResponse:
        svc = _services(request)
        question = _valid_question(svc, body.question)
        _enforce_limits(svc, key)
        ctx = RequestContext(source="api", user_id=key.user_id, session_id=body.session_id)
        t0 = time.perf_counter()
        out = _serve(svc, question, body.explain, ctx, response, key)
        metrics.TIME_TO_CONTENT.labels("ask").observe(time.perf_counter() - t0)
        return out

    @app.post("/v1/ask/stream", response_class=StreamingResponse)
    def ask_stream(body: AskRequest, request: Request, key: AuthKey) -> StreamingResponse:
        """Same flow as /v1/ask, sent as server-sent events (docs/API.md):

            status         {"step": "drafting_sql" | "repairing_sql" | "running_sql"
                                    | "explaining" | "waiting"}
            result         {"sql", "columns", "rows", "row_count", "truncated", "assumptions"}
            answer_delta   {"text"}   more of the answer, already passed through the output filter
            answer_restart {}         the provider failed over mid-answer: clear the text so far
            done           the complete /v1/ask response body (the answer to keep)
            error          {"status_code", "detail"}  what /v1/ask would have returned as an error

        Authentication, validation and the rate/budget limits run before the
        stream opens, so their failures are ordinary HTTP 401/422/429/503s."""
        svc = _services(request)
        question = _valid_question(svc, body.question)
        _enforce_limits(svc, key)
        slots: threading.BoundedSemaphore = request.app.state.stream_slots
        if not slots.acquire(blocking=False):
            raise HTTPException(503, "too many answers streaming; try again", {"Retry-After": "2"})
        ctx = RequestContext(source="api", user_id=key.user_id, session_id=body.session_id)
        t0 = time.perf_counter()
        events: queue.Queue[tuple[str, Any] | None] = queue.Queue()

        def work() -> None:
            # Runs to the end even if the client goes away: the question is
            # paid for by then, and the audit row and cache entry are written
            # here. Its remaining events go nowhere.
            try:
                out = _serve(
                    svc,
                    question,
                    body.explain,
                    ctx,
                    Response(),
                    key,
                    on_event=lambda k, d: events.put((k, d)),
                )
                events.put(("done", out.model_dump()))
            except HTTPException as e:
                events.put(("error", {"status_code": e.status_code, "detail": e.detail}))
            except Exception as e:
                log.error("stream failed", extra={"error": f"{type(e).__name__}: {e}"})
                events.put(("error", {"status_code": 500, "detail": "internal error"}))
            finally:
                slots.release()
                events.put(None)

        threading.Thread(target=work, name="ask-stream", daemon=True).start()

        def frames() -> Iterator[str]:
            measured = False
            while True:
                try:
                    item = events.get(timeout=KEEPALIVE_SECONDS)
                except queue.Empty:
                    yield ": keepalive\n\n"
                    continue
                if item is None:
                    return
                kind, data = item
                if not measured and kind in CONTENT_EVENTS:
                    measured = True
                    metrics.TIME_TO_CONTENT.labels("stream").observe(time.perf_counter() - t0)
                yield f"event: {kind}\ndata: {json.dumps(data, default=_json_value)}\n\n"

        return StreamingResponse(
            frames(),
            media_type="text/event-stream",
            # no-store comes from the /v1/ middleware; this stops nginx-style
            # proxies from buffering the events into one late burst.
            headers={"X-Accel-Buffering": "no"},
        )

    def _own_query(svc: Services, query_id: uuid.UUID, key: ApiKey) -> dict[str, Any]:
        q = svc.queries.get(str(query_id))
        # Someone else's question is reported as missing, not forbidden: no id probing.
        if q is None or q.get("user_id") != key.user_id:
            raise HTTPException(404, "no such question")
        return q

    @app.get("/v1/queries/{query_id}")
    def get_query(query_id: uuid.UUID, request: Request, key: AuthKey) -> dict[str, Any]:
        q = _own_query(_services(request), query_id, key)
        fields = (
            "id",
            "created_at",
            "question",
            "status",
            "answer",
            "final_sql",
            "row_count",
            "repairs",
            "cost_usd",
            "latency_ms",
            "trace_id",
        )
        out = {k: _json_value(q.get(k)) for k in fields}
        out["feedback"] = [
            {k: _json_value(v) for k, v in f.items() if k != "user_id"}
            for f in q.get("feedback", [])
        ]
        return out

    @app.post("/v1/feedback", status_code=201)
    def feedback(body: FeedbackRequest, request: Request, key: AuthKey) -> FeedbackResponse:
        svc = _services(request)
        _own_query(svc, body.query_id, key)
        svc.queries.add_feedback(
            str(body.query_id), user_id=key.user_id, rating=body.rating, note=body.note
        )
        evicted = False
        if body.rating == -1 and svc.cache is not None:
            evicted = _evict(svc.cache, svc.settings.api_cache_ttl_seconds, str(body.query_id))
            log.info(
                "negative feedback",
                extra={"query_id": str(body.query_id), "user": key.user_id, "evicted": evicted},
            )
        return FeedbackResponse(cache_evicted=evicted)

    return app
