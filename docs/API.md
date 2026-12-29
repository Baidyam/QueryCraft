# HTTP API

The same engine as the CLI (`querycraft ask`), served over HTTP with API keys,
per-key rate limits, a per-user daily budget and an answer cache. Every request
is recorded in the audit trail (docs/OBSERVABILITY.md) with the key's user id.

```mermaid
flowchart LR
  C[client] -->|Bearer key| A[FastAPI]
  A --> K{key valid?<br/>auth.api_keys}
  K -->|no| E401[401]
  K --> L{rate limit<br/>Redis}
  L -->|over| E429[429 + Retry-After]
  L --> B{daily budget<br/>audit.queries}
  B -->|spent| E429b[429]
  B --> H{answer cache<br/>Redis}
  H -->|hit| R[answer, cost 0]
  H -->|miss| Q[engine: LLM → guard → Postgres → LLM]
  Q --> R
  R --> AU[(audit trail)]
```

## Run it

```bash
make migrate                      # creates auth.api_keys (migration 003)
uv run querycraft keys create --user alice --name laptop    # prints the key ONCE
make serve                        # http://127.0.0.1:8000/docs  (in-process cache + limits)
make api-up                       # or: API + Redis in containers (serving/compose.yaml)
```

```bash
curl -s http://127.0.0.1:8000/v1/ask \
  -H "Authorization: Bearer $QUERYCRAFT_KEY" -H 'content-type: application/json' \
  -d '{"question": "Which 3 states have the most customers?"}'
```

```json
{
  "query_id": "12c5ffd9-ca07-4fa6-b08d-5a1ded93024f",
  "status": "answered",
  "answer": "The three states with the most customers are São Paulo (40,302), Rio de Janeiro (12,384), and Minas Gerais (11,259).",
  "sql": "SELECT customer_state AS state, COUNT(DISTINCT customer_unique_id) AS customers FROM customers GROUP BY customer_state ORDER BY customers DESC, state LIMIT 3;",
  "columns": ["state", "customers"],
  "rows": [["SP", 40302], ["RJ", 12384], ["MG", 11259]],
  "cached": false,
  "cost_usd": 0.000306,
  "latency_ms": 4966.5,
  "trace_id": "6d9532c24302dc65997781a737748fea"
}
```

Asking the same question again (case, spacing and trailing `?` ignored) returns
`"cached": true`, `"cost_usd": 0.0` in under a millisecond, and is still audited.

## Streaming

`POST /v1/ask/stream` runs exactly the same flow as `/v1/ask` (limits, cache,
single-flight, audit) and sends it as `text/event-stream`. Most of a question's
~4 s is the model writing SQL; streaming shows progress at once, the table at
~3.1 s and the answer as it is written. Why and how: [LATENCY.md](LATENCY.md).

```text
event: status        data: {"step": "drafting_sql"}      also repairing_sql, running_sql, explaining, waiting
event: result        data: {"sql", "columns", "rows", "row_count", "truncated", "assumptions"}
event: answer_delta  data: {"text": "Revenue in 2017 was "}   already passed through the output filter
event: answer_restart data: {}                           the provider failed over mid-answer: clear the text
event: done          data: { ...the complete /v1/ask response... }   the answer to keep
event: error         data: {"status_code": 502, "detail": "..."}     what /v1/ask would have returned
```

```bash
curl -N -X POST http://127.0.0.1:8000/v1/ask/stream \
  -H "Authorization: Bearer $QUERYCRAFT_API_KEY" -H "Content-Type: application/json" \
  -d '{"question": "How many orders were delivered late?"}'
```

* Authentication, validation, the rate limit and the daily budget are checked
  **before** the stream opens: those failures are ordinary 401/422/429/503 responses.
* A cache hit is a single `done` event.
* If the client disconnects, the question still finishes in the background:
  it is already paid for, and finishing keeps its audit row and cache entry.
* Stream workers have their own cap (`API_THREADS`); past it the API answers
  503 with `Retry-After: 2`.
* `X-Accel-Buffering: no` and a `: keepalive` comment every 15 s keep proxies
  from buffering or closing the stream.
* The built-in web UI at `/` still uses `/v1/ask`; the Streamlit UI streams.

## Web UI

`http://127.0.0.1:8000/` serves a small web app from the same process: ask box,
example questions, the answer, the result table, the SQL (with copy), the
assumptions the model made, thumbs up/down, and this session's questions.

![QueryCraft web UI](images/web-ui.jpg)

* Plain HTML, CSS and JavaScript in `src/querycraft/api/static/`: no build step, no dependencies.
* The API key is entered once and kept in the tab's `sessionStorage` (gone when the tab closes).
* Model and database output is untrusted: it is only written with `textContent`, never
  parsed as HTML. A unit test fails if `innerHTML`, `insertAdjacentHTML`, `document.write`
  or `eval(` appear in the script.
* The page is served with a strict Content-Security-Policy (`script-src 'self'`, no inline
  code, nothing from other origins, `frame-ancestors 'none'`), so even an injection could
  not run a script or be framed for clickjacking.
* Light and dark themes follow the system setting; the layout works on phones.

## Endpoints

| Method | Path | Auth | What it does |
|---|---|---|---|
| POST | `/v1/ask` | key | `{"question", "session_id"?, "explain"?}` → answer, SQL, rows, query id. Header `X-Query-Id`. |
| POST | `/v1/ask/stream` | key | same body; the answer as server-sent events: progress, the table as soon as the SQL has run, the answer text as it is written, then the full `/v1/ask` response. See [Streaming](#streaming). |
| POST | `/v1/feedback` | key | `{"query_id", "rating": 1 or -1, "note"?}` on one of **your own** questions → 201 `{"status": "recorded", "cache_evicted": bool}` (a thumbs-down removes the answer from the cache, see [Answer cache](#answer-cache)) |
| GET | `/v1/queries/{id}` | key | one of **your own** past questions from the audit trail (others' are 404, not 403: no id probing) |
| GET | `/healthz` | none | the process is up (for liveness probes); reports `version` and the `git_sha` it was built from, which the deploy pipeline waits for |
| GET | `/readyz` | none | reader DB, audit DB and Redis reachable, else 503 (for readiness probes) |
| GET | `/` | none | the web UI (it asks for a key) |
| GET | `/docs` | none | OpenAPI UI |

`status` is `answered`, `clarify` (see `clarifying_question`), `refused` (unsafe
or out of scope, see `error`) or `failed` (no working SQL; details stay in the
audit trail, look them up with `querycraft show <query_id>`).

| HTTP code | When |
|---|---|
| 401 | missing, unknown, expired or revoked key |
| 422 | invalid body, or question longer than `API_MAX_QUESTION_CHARS` (500) |
| 429 | rate limit (`Retry-After` header) or the user's daily budget reached |
| 502 | the LLM provider failed on every model in the failover chain |
| 503 | the service's total LLM budget is used up, the budget check or spend ledger is unavailable, or no database connection was free within `DB_POOL_TIMEOUT_SECONDS` (`Retry-After: 5`) |

## Keys

```bash
uv run querycraft keys create --user alice --name laptop --rate 20 --daily-budget 0.50
uv run querycraft keys list          # prefixes, owners, limits, revoked or not
uv run querycraft keys revoke qc_5RtIMuB --reason "laptop lost"
```

* A key is `qc_` + 256 random bits. Only its SHA-256 hash is stored; the key is printed once.
* Keys are managed with the **admin** role. The service's role can only **read**
  `auth.api_keys`: a compromised service cannot mint keys, raise limits or un-revoke.
  The API container is never given the admin URL.
* Revocation is an insert into `auth.api_key_revocations` (append-only history)
  and applies within `API_KEY_CACHE_SECONDS` (60 s), the key lookup cache.

## Limits and failure policy

| Control | Where | If its store is down |
|---|---|---|
| Rate limit (per key, per minute) | Redis `INCR` with expiry, or in-process | **fail open**: logged; the daily budget still caps spend |
| Daily budget (per user, USD, resets 00:00 UTC) | sum of `cost_usd` in `audit.queries` | **fail closed** (503): without the figure, don't spend |
| Service budget (`LLM_BUDGET_USD`) | spend ledger: `billing.llm_spend` in Postgres, shared by every instance | **fail closed** (503): no LLM call without the total |
| Answer cache | Redis with TTL, or in-process LRU | **fail open**: answers cost money but still work |

Limits run before the cache, so a user over their rate limit or daily budget
is refused even for an answer that is cached. That is deliberate: one rule, and
a cache hit is still a request someone can flood.

## Answer cache

```mermaid
flowchart TD
  Q[question] --> K["key = hash(normalized question, prompt, glossary, model, DATA_VERSION)"]
  K --> H{cached?}
  H -- yes --> R1["answer, $0, ~1 ms<br/>audited with timings.cache_hit"]
  H -- no --> L{take lock<br/>qc:lock:key}
  L -- got it --> E[engine: LLM + database] --> S{answered or clarify,<br/>and not rejected?}
  S -- yes --> W[store qc:ans:key + qc:qid:query_id] --> R2[answer]
  S -- no --> R2
  L -- held by another request --> P[poll the cache every 0.2 s] --> H2{answer arrived?}
  H2 -- yes --> R3["answer, $0<br/>timings.singleflight_wait"]
  H2 -- "lock freed, no answer" --> L
  H2 -- "waited 30 s" --> E
```

**What is cached.** The key is the normalized question (case, spacing and
trailing punctuation ignored) plus the prompt and glossary fingerprints, the
primary model and `DATA_VERSION`, so any change that could change an answer
starts a fresh cache without a manual flush. Only `answered` and `clarify` are
cached; failures are always retried. Entries live `API_CACHE_TTL_SECONDS` (24 h).

**Single-flight (many identical new questions at once).** Without it, 50 people
asking the same new question in the same second all miss the cache and make 50
LLM calls. Now the first request takes a lock in Redis (`SET NX` with an expiry)
and computes; the others poll the cache and get its answer for $0. Each waiter
is still its own audited query, with `timings.singleflight_wait` (ms) showing
how long it waited. Guard rails:

* The lock expires by itself (`API_SINGLEFLIGHT_LOCK_SECONDS`, 90 s, longer
  than the LLM timeout), so a crashed request can't block a question.
* Release deletes the lock only if it still holds the request's own random
  token (a small Lua script), so a slow request whose lock expired can't remove
  the next holder's lock.
* If the leader's result isn't cacheable (it failed), the lock is freed and the
  next waiter takes it and tries itself.
* Waiting is bounded (`API_SINGLEFLIGHT_WAIT_SECONDS`, 30 s); after that a
  waiter computes on its own. `0` turns single-flight off.
* With Redis it works across API instances; without Redis, within one process.

**Thumbs-down evicts.** A wrong answer in the cache would otherwise be served
to everyone for a day. Every answer the API returns (computed or cached)
records which cache entry it came from, under `qc:qid:<query id>`. A `-1`
rating then:

1. removes the cache entry, but only if it still holds the answer that was
   rated (compared by fingerprint), so a late thumbs-down can't remove a newer,
   different answer;
2. stores a rejection marker (`qc:rej:<key>`) for one TTL, so if the model
   produces the same SQL again it is returned but not cached again.

The fingerprint is status + SQL + clarifying question, not the prose
explanation, which the model rewords on every call. The response's
`cache_evicted` says whether an entry was removed; both UIs tell the user.
Anyone with a key can evict an answer they were given. The worst case is that
the next asker pays for one fresh LLM call, within their own rate limit and
daily budget.

**When Redis is down** every cache step is skipped and logged (fail open):
answers still work, they just cost money, and single-flight is off.

| Redis key | Holds | Expires |
|---|---|---|
| `qc:ans:<sha256>` | the cached answer (status, answer, SQL, columns, rows, assumptions) | cache TTL |
| `qc:qid:<query id>` | which cache entry and answer fingerprint this query was given | cache TTL |
| `qc:rej:<sha256>` | fingerprint of an answer users rejected | cache TTL |
| `qc:lock:<sha256>` | single-flight lock, random owner token | lock TTL |
| `qc:rl:<key id>:<minute>` | rate-limit counter | 120 s |

## Spend ledger and connection pools

**Spend ledger.** Every LLM call appends one row (model, calls, cost) to
`billing.llm_spend` in the audit database (migration 004); the total is a
`SUM`. Every API instance, the CLI and eval runs read the same total, so the
$5 budget means $5 overall, not $5 per instance. The service role can insert
and read but not update or delete, so nothing in the app can reset its own
spend. Before each call the total is checked; if it can't be read, the call
is not made. If recording fails after a call (the money is already spent), it
is logged as an error with the amount, and the cost is still in
`audit.llm_calls`.

Calls that pass the check at the same moment can each go ahead, so the budget
can be overshot by at most *(calls in flight) × (one call's cost)*, a few
cents at this scale. Moving from the old file: `querycraft spend import-file`
(once, idempotent); `querycraft spend` shows the total.

**Connection pools.** The service keeps two pools (psycopg_pool): the
read-only data role and the app role. A request borrows a connection that is
already open instead of making a new TCP + authentication handshake, which
also keeps the number of server connections fixed under load. Details:

* The engine borrows a reader connection only while SQL runs, not during the
  LLM calls (seconds each), so a pool of 5 serves many more than 5 concurrent
  questions.
* Connections are checked before being handed out, recycled every 30 minutes
  and closed after 5 idle minutes (down to `DB_POOL_MIN`).
* If no connection is free within `DB_POOL_TIMEOUT_SECONDS`, the request
  fails fast with 503 + `Retry-After` instead of piling up.
* `/readyz` checks both databases through the pools and reports their size,
  idle connections, waiting requests and errors.
* Pools are closed on shutdown. The CLI doesn't use them (one connection per
  command).

**Sizing.** Each instance holds up to `DB_POOL_MAX` connections per pool. The
roles have connection limits: `querycraft_app` 20, `text2sql_reader`
`READER_CONNECTION_LIMIT`. Keep *instances × DB_POOL_MAX* under each, with
room for the CLI and Grafana. Example: 3 instances × 5 = 15 app connections, under 20.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `REDIS_URL` | unset | shared cache and rate limits; unset = per process |
| `API_CACHE_TTL_SECONDS` | 86400 | 0 disables the answer cache |
| `DATA_VERSION` | `olist-2018` | bump after reloading data |
| `API_KEY_CACHE_SECONDS` | 60 | how quickly a revocation applies |
| `API_MAX_QUESTION_CHARS` | 500 | longer questions are rejected |
| `API_SINGLEFLIGHT_WAIT_SECONDS` | 30 | how long identical questions wait for the first one's answer; 0 = off |
| `API_SINGLEFLIGHT_LOCK_SECONDS` | 90 | the single-flight lock expires after this, even if its holder crashed |
| `LLM_SPEND_STORE` | `file` | `postgres`: shared ledger in `billing.llm_spend` (the containers use this); `file`: `LLM_SPEND_FILE`, one process only |
| `DB_POOL_MIN` / `DB_POOL_MAX` | 1 / 5 | connections per pool, per instance |
| `DB_POOL_TIMEOUT_SECONDS` | 5 | wait this long for a free connection, then 503 |

## Container hardening (serving/compose.yaml)

Non-root user, read-only root filesystem, all Linux capabilities dropped,
`no-new-privileges`, ports bound to localhost, only the read-only SQL role, the
append-only audit role and the LLM key in its environment; no volumes (the
spend ledger is in Postgres). Redis has no
persistence and evicts least-recently-used keys when full.

## Not done yet (rest of Phase D)

* Deploy to a host with staging and production, secrets in the platform's store.
* Cache, later: a semantic cache (reuse answers to reworded questions, behind
  strict tests: "top 5" and "top 10" read alike but differ), and a separate
  question → SQL layer so a data refresh re-runs stored SQL instead of calling
  the LLM. Single-flight waiters hold a worker thread while they wait (bounded
  at 30 s); an async endpoint would free it.
