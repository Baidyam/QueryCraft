# Load test

How much traffic one API instance handles, what limits it, and what was fixed
because of it. Raw results: [`loadtest/results/`](../loadtest/results/).

```bash
make loadtest                                   # 20 users, 15 s per scenario
make loadtest ARGS="--users 100 --seconds 20 --servers 2"
make test-db-down                               # remove the throwaway containers
```

## What is real and what is simulated

| Real | Simulated |
|---|---|
| uvicorn HTTP server (one process per instance, separate from the load generator), API keys, Redis rate limiter and answer cache, single-flight, SQL guard, read-only execution of real gold SQL on Postgres, audit writes, Postgres spend ledger, both connection pools | **The LLM:** each SQL call sleeps 1.2 s (±20%) and each explanation 0.6 s, at $0. A load test never spends money, and its numbers measure this system rather than the provider |

It only runs against the throwaway `db-test` and `redis-test` containers
(`TEST_*` URLs), never the development or production database.

**Scenarios.** In the first two, each user loops: send a request, wait for the answer, repeat.

* **cached:** two questions over and over. This is auth + limits + cache + audit, with no LLM.
* **uncached:** a new question every time. This is the LLM (simulated) + SQL + audit + ledger.
* **burst:** N identical new questions at the same moment. Single-flight should compute it once.

## Results (2026-12-26, one instance, `DB_POOL_MAX=5`, `API_THREADS=100`)

| Scenario | Users | Requests/s | p50 | p95 | p99 | Errors | Computed by the LLM |
|---|---|---|---|---|---|---|---|
| cached | 10 | **694** | 13 ms | 18 ms | 25 ms | 0 | 0 |
| cached | 50 | 390 | 71 ms | 421 ms | 846 ms | 0 | 0 |
| uncached | 50 | 25.7 | 1.83 s | 2.10 s | 2.15 s | 0 | 566 |
| uncached | 100 | **50.1** | 1.84 s | 2.52 s | 2.76 s | 0 | 1,105 |
| burst | 50 | n/a | 2.38 s | 2.45 s | 2.45 s | 0 | **1** of 50 |
| burst | 100 | n/a | 2.54 s | 2.63 s | 2.64 s | 0 | **1** of 100 |

The floor for an uncached question is 1.8 s of simulated LLM time, so p50 1.83 s
means the rest of the stack (auth, limits, SQL, audit, ledger) adds about 30 ms.

**Reading it:**

* **LLM path:** throughput rises with concurrency (25.7 questions/s at 50 users,
  50.1 at 100) and latency stays near the LLM floor. The instance is not the
  bottleneck; the model's latency is. The cap per instance is `API_THREADS` ÷
  question time (100 ÷ 1.8 s ≈ 55/s), and it scales out with more instances.
* **Single-flight under load:** 100 identical new questions at once cost
  1 LLM computation; the other 99 were answered from it.
* **Cache path:** 694 requests/s at 13 ms with 10 users. At 50 users latency
  grows (queueing) and throughput falls. See the next section for why that
  number is a property of this laptop, not of the service.
* **Errors:** none in any run (no 5xx, no timeouts, no pool timeouts).

## What the load test found and fixed

1. **The 40-thread ceiling.** The endpoints are synchronous (the engine uses
   blocking database and HTTP clients), so FastAPI runs each on a worker
   thread, and the library default is 40 threads. A question holds its thread
   while waiting for the LLM, so one instance could have only 40 questions in
   flight. At 50 users that capped throughput at 40 ÷ 1.8 s ≈ 22/s (measured
   20.8/s, p95 3.2 s). Now `API_THREADS` (default 100) sets it: 25.7/s, p95
   2.1 s at 50 users; 50.1/s at 100.
2. **A budget check that got slower with traffic.** The per-user daily budget
   was a `SUM` over every question the user asked today, on every request. At
   16k questions (one test user) that took 7.7 ms, as a full scan, since all of
   today's rows match. The total is now reused for `API_SPEND_CACHE_SECONDS`
   (2 s) per user. The budget check can then lag by 2 seconds of one user's
   spend, which the rate limit bounds. With 10 users the cache path went from
   410 to 530 requests/s from this alone (same harness).
3. **The harness was measuring itself.** The first version ran the server in a
   thread of the load generator's process, so both shared one Python
   interpreter lock (the GIL). At 50 users the generator's own HTTP work slowed the server. Bigger
   pools and more threads made no difference, which pointed at the harness.
   The server now runs in its own process (as in production), and
   `--servers N` starts N instances.
4. **A metrics endpoint that took 35 s to start.** Found while testing the
   metrics port, not by the load test: Python's HTTP server does a reverse-DNS
   lookup of its bind address at startup. It's replaced by a server that skips it (0.5 s).

## Limits of this measurement (honest notes)

* **Cache-path ceiling at high concurrency is environmental here.** At 50 users
  the API processes use about 15% CPU each, Postgres 4% and Redis 2%. No one
  is busy, yet requests queue for database connections. Every cache hit makes
  several round trips to Redis and Postgres, and on this Mac each one goes
  through Docker Desktop's port-forwarding proxy (`com.docker.backend`, about 16%
  CPU). More instances barely helped (1 → 4 instances: 400 → 470 requests/s),
  so the limit is shared, and it isn't CPU. On a deployment host the containers
  talk over the network directly; this needs re-measuring there (Phase D3).
* **Load generator and server share one machine,** so the numbers are
  conservative.
* **The LLM is simulated.** Real end-to-end latency (median 4.2 s, p95 9.5 s with the
  default model, `eval/results/latest.json`) is longer than the simulated
  1.8 s, so real per-instance throughput is lower: `API_THREADS ÷ real latency`.
* Short runs (20 s). A soak test (hours) would find leaks and slow growth,
  such as the spend-check issue above, which only showed after thousands of
  requests.

## Capacity planning from these numbers

For *Q* questions per second at real latency *L* seconds, an instance with
`API_THREADS` = *T* serves about *T / L* questions per second:
instances ≈ *Q × L / T*. At *L* = 5 s and *T* = 100, that is 20 questions/s per
instance. Check two other limits as you add instances:

* **Database connections:** instances × `DB_POOL_MAX` per role must stay under
  each role's connection limit (docs/API.md, Sizing).
* **LLM provider rate limits and budget:** the real ceiling for a demo is the
  $5 budget, long before CPU.
