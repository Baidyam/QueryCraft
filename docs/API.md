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

## Endpoints

| Method | Path | Auth | What it does |
|---|---|---|---|
| POST | `/v1/ask` | key | `{"question", "session_id"?, "explain"?}` → answer, SQL, rows, query id. Header `X-Query-Id`. |
| POST | `/v1/feedback` | key | `{"query_id", "rating": 1 or -1, "note"?}` on one of **your own** questions → 201 |
| GET | `/v1/queries/{id}` | key | one of **your own** past questions from the audit trail (others' are 404, not 403: no id probing) |
| GET | `/healthz` | none | the process is up (for liveness probes) |
| GET | `/readyz` | none | reader DB, audit DB and Redis reachable, else 503 (for readiness probes) |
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
| 503 | the service's total LLM budget is used up, or the budget check is unavailable |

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
| Service budget (`LLM_BUDGET_USD`) | spend ledger | 503 once reached |
| Answer cache | Redis with TTL, or in-process LRU | **fail open**: answers cost money but still work |

The cache key is the normalized question plus the prompt and glossary
fingerprints, the primary model and `DATA_VERSION`, so any change that could
change an answer invalidates it. Only `answered` and `clarify` are cached.

## Settings

| Variable | Default | Meaning |
|---|---|---|
| `REDIS_URL` | unset | shared cache and rate limits; unset = per process |
| `API_CACHE_TTL_SECONDS` | 86400 | 0 disables the answer cache |
| `DATA_VERSION` | `olist-2018` | bump after reloading data |
| `API_KEY_CACHE_SECONDS` | 60 | how quickly a revocation applies |
| `API_MAX_QUESTION_CHARS` | 500 | longer questions are rejected |

## Container hardening (serving/compose.yaml)

Non-root user, read-only root filesystem, all Linux capabilities dropped,
`no-new-privileges`, ports bound to localhost, only the read-only SQL role, the
append-only audit role and the LLM key in its environment. Redis has no
persistence and evicts least-recently-used keys when full.

## Not done yet (rest of Phase D)

* Web UI.
* Deploy to a host with staging and production, secrets in the platform's store.
* Spend ledger in the database instead of a file, so several instances share one budget.
* Connection pooling (each request opens its connections today; fine at demo scale).
