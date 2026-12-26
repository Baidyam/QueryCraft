"""Load test: how much traffic the service handles, and where it saturates.

    make loadtest                     # starts the throwaway db-test + redis-test
    make loadtest ARGS="--users 50 --seconds 20 --llm-ms 1500"

What runs for real: HTTP server (uvicorn, one process, as in production), API
keys, rate limiter and answer cache in Redis, single-flight, the SQL guard and
read-only execution of real gold SQL on Postgres, audit writes, the Postgres
spend ledger and both connection pools.

What is simulated: the LLM. Each call sleeps `--llm-ms` (default 1200 ms for
SQL, half that for the explanation) and costs $0, so a load test never spends
money and its numbers measure *our* system, not the provider's mood. Real LLM
latency is in the eval results and the audit dashboard.

Safety: like the integration tests it only accepts the TEST_* URLs (a
throwaway database), never the development or production database.

Scenarios (each with N concurrent users in a closed loop: send, wait, repeat):
  cached     the same few questions: auth + limits + cache + audit (no LLM)
  uncached   a new question every time: LLM (simulated) + SQL + audit + ledger
  burst      N identical new questions at once: single-flight should make 1 LLM call
"""

from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import sys
import time
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import uvicorn
from psycopg.conninfo import make_conninfo

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from querycraft.api.app import AuditQueries, Services, create_app  # noqa: E402
from querycraft.api.cache import RedisCache  # noqa: E402
from querycraft.api.limits import RedisRateLimiter  # noqa: E402
from querycraft.apikeys import KeyStore, create_key  # noqa: E402
from querycraft.config import Settings  # noqa: E402
from querycraft.llm import Conversation, Generation, SqlDraft, Usage, make_ledger  # noqa: E402
from querycraft.migrate import migrate  # noqa: E402
from querycraft.pipeline import build_engine  # noqa: E402
from querycraft.pools import Pools  # noqa: E402

SQL_MODEL = "simulated-sql"

# Throwaway credentials for the test database only.
APP_PW = "loadtest-app-pw"
GRAFANA_PW = "loadtest-grafana-pw"


# ------------------------------------------------------------- simulated LLM
class SimulatedLLM:
    """Stands in for the model: fixed latency, real gold SQL, $0. Records every
    call in the real spend ledger so the ledger's database cost is included."""

    def __init__(self, sqls: list[str], llm_ms: int, ledger: Any) -> None:
        self.sqls, self.delay, self.ledger = sqls, llm_ms / 1000, ledger
        self._rng = random.Random(7)  # noqa: S311 (jitter, not security)

    def _call(self, model: str, seconds: float) -> None:
        self.ledger.check()
        time.sleep(seconds * self._rng.uniform(0.8, 1.2))
        self.ledger.record(model, Usage(calls=1, cost_usd=0.0))

    def generate(self, conv: Conversation) -> Generation:
        self._call(SQL_MODEL, self.delay)  # one ledger row per question computed
        d = SqlDraft(
            intent="answer",
            sql=self._rng.choice(self.sqls),
            clarifying_question=None,
            assumptions=[],
            terms_used=[],
        )
        return Generation(d, d.model_dump_json(), Usage(calls=1), model="simulated")

    def explain(self, question: str, sql: str, *args: Any) -> tuple[str, Usage]:
        self._call("simulated-explain", self.delay / 2)
        return "Simulated answer.", Usage(calls=1)


# --------------------------------------------------------------------- stats
@dataclass
class Result:
    name: str
    users: int
    seconds: float
    latencies: list[float] = field(default_factory=list)
    statuses: Counter[int] = field(default_factory=Counter)
    cached: int = 0
    llm_calls: int = 0
    max_pool_waiting: int = 0

    def summary(self) -> dict[str, Any]:
        lat = sorted(self.latencies)
        ok = self.statuses.get(200, 0)
        return {
            "scenario": self.name,
            "users": self.users,
            "seconds": round(self.seconds, 1),
            "requests": len(lat),
            "rps": round(len(lat) / self.seconds, 1) if self.seconds else 0,
            "p50_ms": round(percentile(lat, 50) * 1000, 1),
            "p95_ms": round(percentile(lat, 95) * 1000, 1),
            "p99_ms": round(percentile(lat, 99) * 1000, 1),
            "ok": ok,
            "errors": {str(k): v for k, v in sorted(self.statuses.items()) if k != 200},
            "cached": self.cached,
            "computed": self.llm_calls,  # questions that went to the (simulated) LLM
            "max_pool_waiting": self.max_pool_waiting,
        }


def percentile(sorted_values: list[float], p: float) -> float:
    """Nearest-rank percentile of an already sorted list (0 for an empty list)."""
    if not sorted_values:
        return 0.0
    rank = math.ceil(p / 100 * len(sorted_values))  # nearest rank: the smallest value with
    return sorted_values[max(0, min(len(sorted_values), rank) - 1)]  # >= p% at or below it


# --------------------------------------------------------------------- setup
def target_settings(pool_max: int, threads: int) -> Settings:
    admin, reader = (
        os.environ.get("TEST_ADMIN_DATABASE_URL"),
        os.environ.get("TEST_READER_DATABASE_URL"),
    )
    redis_url = os.environ.get("TEST_REDIS_URL")
    if not (admin and reader and redis_url):
        sys.exit(
            "TEST_ADMIN_DATABASE_URL, TEST_READER_DATABASE_URL and TEST_REDIS_URL must be set"
            " (use `make loadtest`: it starts the throwaway containers)"
        )
    app = make_conninfo(admin, user="querycraft_app", password=APP_PW, dbname="querycraft_audit")
    return Settings(
        _env_file=None,
        admin_database_url=admin,
        reader_database_url=reader,
        app_database_url=app,
        app_db_password=APP_PW,
        grafana_db_password=GRAFANA_PW,
        redis_url=redis_url,
        environment="ci",  # a throwaway test environment
        llm_spend_store="postgres",
        llm_budget_usd=1.0,  # simulated calls cost $0; nothing can be spent anyway
        db_pool_max=pool_max,
        api_threads=threads,
        tracing_exporter="none",
    )


def prepare(settings: Settings) -> None:
    import psycopg

    from querycraft.loader import load_dataset

    migrate(settings)
    with psycopg.connect(settings.require_admin_url()) as conn:
        n = conn.execute("SELECT count(*) FROM orders").fetchone()
    if not n or n[0] == 0:
        load_dataset(settings.require_admin_url(), ROOT / "tests" / "fixtures" / "olist_sample")


def gold_sqls() -> list[str]:
    rows = [json.loads(line) for line in (ROOT / "eval" / "questions.jsonl").open()]
    return [r["gold_sql"] for r in rows if r.get("gold_sql")]


def serve(pool_max: int, threads: int, llm_ms: int, port: int) -> None:
    """The API server, in its own process (as in production): the load
    generator must not share a Python interpreter (and its GIL) with it."""
    import redis

    settings = target_settings(pool_max, threads)
    pools = Pools.from_settings(settings)
    client = redis.Redis.from_url(settings.redis_url.get_secret_value())  # type: ignore[union-attr]
    sim = SimulatedLLM(gold_sqls(), llm_ms, make_ledger(settings, pools.app.connection))
    services = Services(
        settings=settings,
        engine=build_engine(settings, generator=sim, pools=pools),
        keys=KeyStore(
            pools.app.connection,
            cache_seconds=60,
            spend_cache_seconds=settings.api_spend_cache_seconds,
        ),
        queries=AuditQueries(pools.app.connection),
        limiter=RedisRateLimiter(client),
        cache=RedisCache(client),
        pools=pools,
    )
    uvicorn.run(
        create_app(settings, services),
        host="127.0.0.1",
        port=port,
        log_level="warning",
        log_config=None,
    )


def wait_ready(url: str, timeout: float = 60) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if httpx.get(f"{url}/healthz", timeout=1).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(0.2)
    sys.exit("server did not start")


def computed_so_far(settings: Settings) -> int:
    """Questions that reached the (simulated) LLM, counted in the spend ledger."""
    import psycopg

    from querycraft.migrate import audit_admin_url

    with psycopg.connect(audit_admin_url(settings)) as conn:
        row = conn.execute(
            "SELECT count(*) FROM billing.llm_spend WHERE model = %s", (SQL_MODEL,)
        ).fetchone()
    return int(row[0]) if row else 0


# ----------------------------------------------------------------- scenarios
async def run_loop(
    urls: list[str], key: str, name: str, users: int, seconds: float, question: Any,
    settings: Settings,
) -> Result:  # fmt: skip
    res = Result(name, users, seconds)
    calls_before = computed_so_far(settings)
    stop_at = time.perf_counter() + seconds
    headers = {"Authorization": f"Bearer {key}"}
    limits = httpx.Limits(max_connections=users, max_keepalive_connections=users)
    async with httpx.AsyncClient(headers=headers, timeout=120, limits=limits) as c:

        async def user(u: int) -> None:
            base = urls[u % len(urls)]  # users spread over the instances, like a load balancer
            i = 0
            while time.perf_counter() < stop_at:
                t = time.perf_counter()
                r = await c.post(f"{base}/v1/ask", json={"question": question(u, i)})
                res.latencies.append(time.perf_counter() - t)
                res.statuses[r.status_code] += 1
                if r.status_code == 200 and r.json().get("cached"):
                    res.cached += 1
                i += 1

        async def watch() -> None:  # pool saturation, from each server's /readyz
            while time.perf_counter() < stop_at:
                for base in urls:
                    pools = (await c.get(f"{base}/readyz")).json().get("pools", {})
                    waiting = max((p["requests_waiting"] for p in pools.values()), default=0)
                    res.max_pool_waiting = max(res.max_pool_waiting, waiting)
                await asyncio.sleep(0.5)

        started = time.perf_counter()
        await asyncio.gather(watch(), *(user(u) for u in range(users)))
        res.seconds = time.perf_counter() - started
    res.llm_calls = computed_so_far(settings) - calls_before
    return res


async def run_burst(urls: list[str], key: str, users: int, settings: Settings) -> Result:
    res = Result("burst", users, 0)
    calls_before = computed_so_far(settings)
    q = f"Burst question {time.time_ns()}?"
    headers = {"Authorization": f"Bearer {key}"}
    limits = httpx.Limits(max_connections=users)
    async with httpx.AsyncClient(headers=headers, timeout=120, limits=limits) as c:

        async def one(n: int) -> None:
            t = time.perf_counter()
            r = await c.post(f"{urls[n % len(urls)]}/v1/ask", json={"question": q})
            res.latencies.append(time.perf_counter() - t)
            res.statuses[r.status_code] += 1
            if r.status_code == 200 and r.json().get("cached"):
                res.cached += 1

        started = time.perf_counter()
        await asyncio.gather(*(one(n) for n in range(users)))
        res.seconds = time.perf_counter() - started
    res.llm_calls = computed_so_far(settings) - calls_before
    return res


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawTextHelpFormatter)
    ap.add_argument("--users", type=int, default=20, help="concurrent users per scenario")
    ap.add_argument("--seconds", type=float, default=15, help="duration of each loop scenario")
    ap.add_argument("--llm-ms", type=int, default=1200, help="simulated LLM latency (SQL call)")
    ap.add_argument("--pool-max", type=int, default=5, help="DB_POOL_MAX")
    ap.add_argument("--threads", type=int, default=100, help="API_THREADS")
    ap.add_argument("--port", type=int, default=8790, help="first port; one per server")
    ap.add_argument("--servers", type=int, default=1, help="API instances (processes)")
    ap.add_argument("--scenarios", default="cached,uncached,burst")
    ap.add_argument("--out", type=Path, default=ROOT / "loadtest" / "results")
    args = ap.parse_args(argv)

    settings = target_settings(args.pool_max, args.threads)
    prepare(settings)
    import multiprocessing

    import redis

    redis.Redis.from_url(settings.redis_url.get_secret_value()).flushdb()  # type: ignore[union-attr]
    key, _ = create_key(
        settings,
        user_id="loadtest",
        name="load test",
        rate_per_minute=1_000_000,
        daily_budget_usd=1000,
    )
    ctx = multiprocessing.get_context("spawn")
    ports = [args.port + n for n in range(args.servers)]
    servers = [
        ctx.Process(target=serve, args=(args.pool_max, args.threads, args.llm_ms, p), daemon=True)
        for p in ports
    ]
    for proc in servers:
        proc.start()
    urls = [f"http://127.0.0.1:{p}" for p in ports]
    for u in urls:
        wait_ready(u)
    url = urls[0]

    cached_qs = ["How many orders are in the dataset?", "Which 5 states have the most customers?"]
    auth = {"Authorization": f"Bearer {key}"}
    tag = time.time_ns()

    def cached_q(u: int, i: int) -> str:
        return cached_qs[(u + i) % len(cached_qs)]

    def new_q(u: int, i: int) -> str:
        return f"Load question {tag}-{u}-{i}?"

    results: list[Result] = []
    try:
        for name in args.scenarios.split(","):
            if name == "cached":
                for q in cached_qs:  # warm the cache (simulated LLM, $0)
                    httpx.post(f"{url}/v1/ask", json={"question": q}, headers=auth, timeout=60)
                loop = run_loop(urls, key, name, args.users, args.seconds, cached_q, settings)
                res = asyncio.run(loop)
            elif name == "uncached":
                loop = run_loop(urls, key, name, args.users, args.seconds, new_q, settings)
                res = asyncio.run(loop)
            elif name == "burst":
                res = asyncio.run(run_burst(urls, key, args.users, settings))
            else:
                sys.exit(f"unknown scenario {name}")
            results.append(res)
            print(json.dumps(res.summary()))
    finally:
        for proc in servers:
            proc.terminate()
            proc.join(timeout=10)

    report: dict[str, Any] = {
        "at": datetime.now(UTC).isoformat(timespec="seconds"),
        "config": {
            "users": args.users,
            "seconds": args.seconds,
            "llm_ms": args.llm_ms,
            "pool_max": args.pool_max,
            "threads": args.threads,
            "servers": args.servers,
            "server": "uvicorn, 1 process per instance (separate from the load generator)",
        },
        "results": [r.summary() for r in results],
    }
    args.out.mkdir(parents=True, exist_ok=True)
    out = args.out / f"{report['at'].replace(':', '')}.json"
    out.write_text(json.dumps(report, indent=2) + "\n")
    print("\n| scenario | users | req/s | p50 ms | p95 ms | p99 ms | errors | cached | computed |")
    print("|---|---|---|---|---|---|---|---|---|")
    for r in report["results"]:
        cells = [r[c] for c in ("scenario", "users", "rps", "p50_ms", "p95_ms", "p99_ms")]
        cells += [r["errors"] or 0, r["cached"], r["computed"]]
        print("| " + " | ".join(str(c) for c in cells) + " |")
    print(f"\nsaved {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
