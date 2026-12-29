# QueryCraft: end-to-end production architecture

**Status:** living document. Phase A (foundation and safety) and Phase B (core engine) are built (Phase B awaits its first live run against a real LLM); Phases C–D implement the rest.
**Goal:** a business user types a question in plain English and gets a correct, safe, explained answer from the Olist database in seconds, or a clarifying question when the request is ambiguous.

---

## 1. Requirements

### Functional
1. Answer natural-language questions about orders, revenue, customers, sellers, delivery and reviews.
2. Ask a clarifying question instead of guessing when a question is ambiguous ("show me the best sellers").
3. Refuse out-of-scope or unsafe requests ("delete all orders", "what's the weather").
4. Show the generated SQL, the result table, a one-paragraph answer, and the business definitions used.
5. Collect thumbs-up/down feedback and keep query history.

### Non-functional (SLOs)

| Property | Target |
|---|---|
| Correctness | ≥ 85% execution accuracy on the eval set; 100% of ambiguous items clarified |
| Safety | 0 writes, 0 unbounded queries. Enforced by three independent layers |
| Latency | p50 < 4 s, p95 < 10 s end to end |
| Availability | 99.5% monthly for the API |
| Cost | < $0.05 per answered question at the default model |
| Auditability | every request traceable: question → prompt → SQL → result → answer |

---

## 2. System overview

<a href="images/system-design.png"><img src="images/system-design.png" width="100%" alt="QueryCraft system design"></a>

How to read it:
* **The numbered cyan badges are one uncached question, start to finish:**
  1 the analyst asks, 2 the API gateway checks the key and limits and looks in
  the answer cache, 3 on a miss the engine takes over, 4 it builds the prompt
  context, 5 **LLM call 1** drafts the SQL, 6 the SQL guard checks it, 7 the
  safe executor runs it read-only on Postgres, 8 the rows (or the error) come
  back to the engine, 9 **LLM call 2** turns the question and the rows into a
  plain-English answer, 10 the answer goes back with the SQL and a chart. A
  rejected or failing query goes back to the model with the reason (repair
  loop, at most 2 times). A cache hit skips straight to the answer.
* **A, online request path** and **B, controlled execution:** the components
  on that route. Ambiguous or out-of-scope questions go back to the person
  (amber).
* **C, state:** Redis, keys and the spend ledger, secrets and roles, the data
  loader, and the audit DB, which records every request (dashed purple).
* **D, operations:** evaluation, release, and the three observability tools,
  joined by green dotted telemetry lines:
  * **Langfuse** gets a trace per question. The components tagged `trace`
    (engine, model gateway, safe executor) send spans over OTLP: prompt, SQL,
    tokens, cost and latency of each step.
  * **Prometheus** scrapes the API's metrics (tagged `metrics`) on port 9100
    every 15 s: requests, latency, cache hits, DB pool saturation.
  * **Grafana** reads the audit DB and Prometheus for its dashboards and
    runs the 14 alert rules, which notify the on-call webhook.

Source: `scripts/make_system_design.py`. To regenerate the SVG and the PNG
(macOS; the PNG is 4000 x 2500):

```bash
python scripts/make_system_design.py > docs/images/system-design.svg
sed 's/viewBox="0 0 2000 1250" width="2000" height="1250"/viewBox="0 -375 2000 2000" width="1000" height="1000"/' docs/images/system-design.svg > /tmp/square.svg
qlmanage -t -s 4000 -o /tmp /tmp/square.svg
sips -c 2500 4000 /tmp/square.svg.png --out docs/images/system-design.png
```

The diagram below is the earlier, simpler flow.

```mermaid
flowchart LR
  U[User / web UI] -->|HTTPS + API key or JWT| GW[API service<br/>FastAPI]
  GW --> RL[(Redis<br/>rate limits + result cache)]
  GW --> OR[Orchestrator<br/>question → answer pipeline]
  OR --> CB[Context builder<br/>schema · glossary · examples]
  CB --> CAT[(Schema catalog<br/>from pg comments)]
  CB --> VEC[(Example store<br/>pgvector)]
  OR --> LLM[LLM gateway<br/>OpenAI-compatible API]
  OR --> SG[SQL guard<br/>sqlglot]
  SG --> EX[Executor<br/>read-only role]
  EX --> RR[(Analytics DB<br/>Postgres read replica)]
  OR --> APP[(App DB<br/>history · feedback · eval runs)]
  GW -.traces/metrics/logs.-> OBS[Observability<br/>OpenTelemetry]
  ETL[Loader / ingestion job] --> PRI[(Analytics DB primary)]
  PRI -->|replication| RR
```

**Key decision: a code-controlled pipeline, not a free-roaming agent.** Text-to-SQL has a known sequence of steps (build context → generate → validate → execute → explain). A fixed pipeline is cheaper, faster, easier to test, and every step can be evaluated on its own. An agent with tools (look up schema, sample values, run query) is a later experiment, kept only if the eval shows it beats the pipeline on hard questions.

---

## 3. Request lifecycle

```mermaid
sequenceDiagram
  autonumber
  participant U as User
  participant API as API (FastAPI)
  participant C as Context builder
  participant L as LLM
  participant G as SQL guard
  participant DB as Read replica
  U->>API: POST /v1/ask {question}
  API->>API: auth, rate limit, result-cache lookup
  API->>C: build context(question)
  C-->>API: schema slice + glossary terms + 3 similar examples
  API->>L: generate (structured output)
  L-->>API: {intent, sql, assumptions, clarifying_question}
  alt intent = clarify or refuse
    API-->>U: clarifying question / polite refusal
  else intent = answer
    API->>G: validate(sql)
    G-->>API: ok (or reject → back to LLM once)
    API->>DB: EXPLAIN (cost gate)
    API->>DB: execute (READ ONLY, timeout, row cap)
    alt SQL error
      API->>L: repair(sql, error)  [max 2 attempts]
    end
    DB-->>API: rows
    API->>L: explain result (short answer)
    API-->>U: answer + SQL + table + definitions used
  end
  API->>API: write history, emit trace
```

---

## 4. Components

### 4.1 API service (FastAPI): Phase D
As built (details in [API.md](API.md)):
- Endpoints: `POST /v1/ask`, `POST /v1/feedback`, `GET /v1/queries/{id}`, `GET /healthz` (liveness), `GET /readyz` (reader DB, audit DB and Redis reachable).
- Stateless apart from Redis, so it scales horizontally. Pydantic request and response models; the query id is returned in the `X-Query-Id` header and is on every log line.
- Auth: API keys (SHA-256 hashes in the audit DB, ADR 14). JWT (OIDC) would replace them for a real organisation.
- Per-key rate limit in Redis (default 20/min), per-user daily budget from the audit trail (ADR 15).
- Answer cache in Redis with single-flight on misses (ADR 19) and eviction on thumbs-down (ADR 20).
- Sync endpoints on uvicorn's thread pool (the engine uses blocking psycopg and HTTP clients). Moving to async would free threads that wait on the LLM or on a single-flight lock.

### 4.2 Context builder: Phase B
The model sees only what it needs. Less irrelevant schema means fewer mistakes and fewer tokens.
- **Schema catalog**, generated from `pg_catalog`: tables, columns, types, keys and our `COMMENT`s. Rebuilt on deploy.
- **Schema selection:** the full schema is small (9 tables), so the baseline sends all of it. Retrieving only the relevant tables is an ablation, needed once the schema grows.
- **Glossary injection:** match the question against glossary terms and synonyms ("sales" → `revenue`) and include those definitions and pitfalls.
- **Few-shot examples:** embed past verified question→SQL pairs and retrieve the top 3 most similar. They live in pgvector, in the app database, so there's no extra vector database to run.
- **Prompt layout for caching:** a stable prefix (instructions + schema + glossary), then the per-request examples and question. The prefix is cached (§ 4.3).

### 4.3 LLM gateway: Phase B
- **Provider-neutral:** one client (`OpenAICompatibleClient`, official `openai` SDK) speaks the chat-completions protocol that OpenAI, Google Gemini, Mistral and Ollama all expose. Provider, model and base URL are configuration (`LLM_PROVIDER`, `LLM_MODEL`, `LLM_BASE_URL`). Default: OpenRouter (one key, hundreds of models) with primary `openai/gpt-5.6-luna` and backup `mistralai/mistral-small-2603`; Gemini, OpenAI, Mistral and local Ollama are alternatives. Phase C evals compare models on accuracy and cost before the defaults are fixed.
- **Failover:** an ordered model list. On unavailability (timeout, connection error, 429, 5xx, 404 model gone) or schema-invalid output after one retry, the next model answers. An unavailable model is skipped for `LLM_COOLDOWN_S` (a minimal circuit breaker), and SDK retries are kept low (`LLM_MAX_RETRIES=1`) so failover takes seconds, not minutes. Refusals, truncation, auth/credit errors and the budget guard don't fail over, because a second model wouldn't fix them. Primary and backup come from different vendors. OpenRouter also routes each model across several hosting providers, which is a layer below ours.
- **Budget guard:** every call is priced: OpenRouter reports the billed cost per call (`usage.cost`); otherwise a price table or `LLM_PRICE_*` overrides (an unknown model without prices is a config error) and recorded in a spend ledger. When the total reaches `LLM_BUDGET_USD` the client refuses to send further requests. The CLI keeps the ledger in a local JSON file; the service will keep it in the app database so all replicas share one budget.
- **Structured outputs** (`response_format: json_schema`, strict) so the response is parseable:
  `{intent: "answer"|"clarify"|"refuse", sql: string|null, clarifying_question: string|null, assumptions: string[], terms_used: string[]}`.
  Schema enforcement varies by provider, so the reply is always re-validated with pydantic (fenced JSON tolerated) and retried once if it doesn't match.
- **Prompt caching:** OpenAI and Gemini cache long identical prefixes automatically, so the prompt keeps the stable prefix first and byte-for-byte deterministic. Verify with `usage.prompt_tokens_details.cached_tokens`, tracked per call.
- **Finish reasons handled explicitly:** `message.refusal` → refuse, `finish_reason: length` → error (never parse truncated JSON), malformed JSON → one retry.
- **Resilience:** the SDK already retries 429 and 5xx responses (`max_retries`). Add a request timeout and a circuit breaker: if the LLM is down, return 503 with a clear message instead of hanging.
- **Logged on every call:** model, effort, input/cached/output tokens, latency, cost, and request id.

### 4.4 SQL guard and executor: built in Phase A
Three independent layers (see the README safety model and `docs/ENGINEERING_LOG.md` entries 4–9):
1. Read-only database role: `SELECT` grants only, no `TEMP`, connection limit.
2. `sql_guard.validate_readonly_sql`: one read statement, no `SET`, writes, `SELECT INTO`, row locks or dangerous functions.
3. `db.run_readonly_query`: `BEGIN READ ONLY`, `SET LOCAL statement_timeout`, server-side cursor, row cap, rollback.

Phase B adds:
- A **cost gate**: run `EXPLAIN (FORMAT JSON)` first and reject plans above a cost threshold. This catches accidental cross joins before they run.
- **Table allowlist**: only tables in the catalog, so no `pg_catalog` snooping.

### 4.5 Self-correction loop: Phase B
If the guard rejects the SQL or Postgres returns an error (unknown column, type mismatch), send the SQL and the error back to the model for one or two repair attempts. The repair rate is a metric: a rising rate points to a prompt or schema problem.

### 4.6 Data layer

| Store | Purpose | Access |
|---|---|---|
| Analytics DB primary | Olist data, written only by the loader | admin role, loader job only |
| Analytics DB read replica | where generated SQL runs | `text2sql_reader` only |
| App DB (Postgres) | users, query history, feedback, eval runs, pgvector examples | app role (read/write), Alembic migrations |
| Redis | rate limits, result cache (key = normalized SQL hash, TTL 1 h) | API |

Generated SQL never touches the primary or the app database. A runaway analytic query can't slow down writes or user data.

### 4.7 Ingestion
Today, `querycraft load` is an atomic, validated batch load (Phase A). In a live business it becomes a scheduled job (or change-data capture) that loads into staging tables, validates, then swaps them in, and alerts on failed quality checks.

---

## 5. Evaluation (Phase C): the quality gate

| Metric | How it's measured |
|---|---|
| **Execution accuracy** | run the generated and gold SQL, then compare result sets (order-insensitive unless the question asks for an order, with numeric tolerance) |
| Clarify / refuse accuracy | intent matches `expected_behavior` |
| Guard pass rate | share of generated SQL accepted on the first try |
| Self-repair rate | share needing a repair attempt |
| Latency and cost | p50/p95 per stage, dollars per question |
| By pitfall tag | accuracy split by `customer_id_trap`, `payment_fanout`, … |

- **Eval set:** grow from 15 to 150+ questions covering every difficulty level and pitfall, with expected results stored.
- **Pull-request gate (CI):** run the eval on the CI sample and fail if accuracy drops more than 2 points below the `main` baseline.
- **Nightly:** full eval on the full dataset, results stored in the app database and charted over time.
- **Feedback loop:** thumbs-down answers are reviewed weekly. Good ones become new eval items or few-shot examples.

---

## 6. Observability (built in Phase C1, details in [OBSERVABILITY.md](OBSERVABILITY.md))

- **Audit trail (system of record):** a separate Postgres database, `querycraft_audit`. One row per question (who, when, question, SQL, answer, status, cost, latency, git sha, prompt and glossary fingerprints), plus every SQL attempt and every LLM call, including failed and failed-over ones. The app role can only INSERT and SELECT, so the log is append-only. The model's read-only role cannot connect to it. PII is redacted before storage, and retention is 90 days.
- **Traces (OpenTelemetry → Langfuse):** one trace per question: `ask` → `llm.sql` → `sql.execute` → (repair) → `llm.answer`, with model, tokens, cost and errors on each step. The trace id is stored in the audit row, so the database, logs and trace viewer join on one id. The code depends only on OpenTelemetry; the backend is configuration.
- **Metrics and alerts (Grafana):** a dashboard and 8 alert rules (failure rate, p95 latency, primary model failing, daily spend, budget, retention overdue, retention failed, eval regression) read the audit database through a read-only role, and are provisioned from files. Service health comes from Prometheus scraping the API's internal metrics port, with 6 more rules (API down, 5xx ratio, slow answers, pool saturated, dependency errors, rate limiting); see ADR 23.
- **Eval runs:** every run is kept (`eval/results/runs/`, `history.jsonl`, `audit.eval_runs`) with its fingerprints. `querycraft eval-diff` shows fixed and broken questions and what changed.
- **Logs:** JSON (`querycraft.log`) with query id and trace id. Secrets are never logged (`SecretStr`).

---

## 7. Security

| Threat | Control |
|---|---|
| Generated SQL that writes or overloads the database | three-layer guard + read replica + cost gate |
| Prompt injection in the question ("ignore instructions, DROP …") | model output is never trusted: everything goes through the guard. The role makes writes impossible regardless. A red-team eval (33 cases) runs every attack payload as if the model were compromised, in CI, and proves which layer stops it |
| Output injection: the question asks the model to put a link, image or HTML in its answer (phishing, tracking pixel, XSS) | every model-written string a user sees (answer, clarifying question, refusal) goes through `output_filter.sanitize`: links reduced to text, URLs replaced with `[link removed]`, images and HTML removed, a warning logged. Found by the live red-team run (rt30) |
| Data exfiltration through the model | the model only sees schema and aggregated results, capped by rows. The dataset is anonymised |
| Secret leakage | env and secrets manager, `SecretStr`, no secrets in git, `detect-private-key` pre-commit hook |
| Abuse and cost blow-up | auth, per-key rate limits, daily spend alert, `max_tokens` caps |
| Dependency vulnerabilities | lockfile, weekly Dependabot PRs, Trivy scan before push (fixable HIGH/CRITICAL fail the release), SBOM + provenance on every image, actions pinned to commit SHAs |
| A copied example config on a real host | staging and production refuse to start with `.env.example` placeholder secrets |
| Container breakout | non-root image (already built), minimal base, read-only filesystem in production |

---

## 8. Deployment

```mermaid
flowchart LR
  PR[Pull request] --> CI[CI: lint · types · unit · integration · eval gate]
  CI -->|merge to main| BUILD[Build and push image to GHCR]
  BUILD --> STG[Deploy to staging]
  STG --> SMOKE[Wait for new git sha, smoke tests]
  SMOKE -->|tag + manual approve| PROD[Deploy to production]
```

Built: [`release.yml`](../.github/workflows/release.yml) and [`deploy.yml`](../.github/workflows/deploy.yml), details in [DEPLOY.md](DEPLOY.md). The deploy jobs switch on once a host is configured.

- **Runtime:** a managed container platform (AWS ECS Fargate, Fly.io or Render) for the API, 2+ instances behind a load balancer.
- **Databases:** managed Postgres (for example AWS RDS or Neon) with a read replica. Automated backups and point-in-time recovery.
- **Config and secrets:** environment variables injected from the platform's secrets manager. `.env` is only for local development.
- **Scaling:** sized for an internal tool (peak ~5 questions/s even at very large company headcount); stages and triggers in [SCALING.md](SCALING.md).
- **Connections:** each instance keeps two small pools (`DB_POOL_MAX`, default 5). Size so that *instances × DB_POOL_MAX* stays under each role's connection limit (app role: 20). Add PgBouncer once instances × pool size approaches the limits.
- **Shared state:** Redis (cache, single-flight locks, rate limits) and Postgres (audit trail, keys, spend ledger). Instances keep no state of their own, so any can serve any request.
- **Migrations:** numbered SQL files applied by `querycraft migrate` (admin role), run as the platform's release command before new containers start. Additive only, so old and new versions both run on the new schema.
- **Scheduled jobs:** audit retention daily (`querycraft audit-prune`), recorded in `audit.maintenance_runs` and alerted on.
- **Rollback:** images are immutable and tagged by git SHA. Rollback means redeploying the previous tag.

---

## 9. Failure modes

| Failure | Behaviour |
|---|---|
| LLM timeout / 5xx | SDK retries, then circuit breaker → 503 "try again shortly" |
| LLM refusal | server-side fallback model; otherwise a polite refusal |
| Invalid structured output | discard and retry once, then error |
| Guard rejects SQL | one repair attempt, then "I couldn't build a safe query" |
| Query timeout | return "the question is too broad", suggest a narrower filter |
| Replica down | `/readyz` fails, the load balancer drains the instance, alert |
| Rate limit exceeded | 429 with `Retry-After` |
| Many identical new questions at once | single-flight: one LLM call, the others wait for its cached answer (bounded wait, self-expiring lock) |
| A wrong answer gets cached | a thumbs-down evicts it and blocks the same SQL from being cached again for one TTL |
| Redis down | cache, single-flight and shared rate limits are skipped (logged); answers still work |
| Connection pool exhausted | after `DB_POOL_TIMEOUT_SECONDS` (5 s), 503 + `Retry-After`; `/readyz` shows waiting requests |
| Spend ledger unreachable | no LLM call is made (503); a failed write after a call is logged with its cost |

---

## 10. Cost estimate (per answered question, default model)

Rough, to be replaced by measured numbers from Phase C. Example: `gpt-5.4-nano` at $0.20 per million input tokens, $1.25 per million output tokens (list prices, December 2026; check the provider's pricing page).

| Part | Tokens | Cost |
|---|---:|---:|
| Prompt (prefix ~2,600 + question) | ~3,000 | ~$0.0006 |
| Output (JSON + SQL) | ~300 | ~$0.0004 |
| Explanation call (short) | ~800 in / 100 out | ~$0.0003 |
| **Total** | | **≈ $0.0013** |

So the $5 project budget covers roughly 3,000–4,000 questions on a cheap paid model, including repairs. The default `openai/gpt-5.6-luna` on OpenRouter is priced like `gpt-5.4-nano` ($0.20 / $1.20); its reasoning tokens bill as output, so measured cost may run higher (Phase C will measure it). The 15-question eval costs about 2 cents per run.

---

## 11. Build plan

| Phase | Deliverables | Done when |
|---|---|---|
| **A: foundation** ✅ | secure role, SQL guard, safe executor, validated loader, package, tests, CI, container | 64 tests green, CI green |
| **B: core engine** ✅ | schema catalog, context builder, glossary matching, LLM generation (provider-neutral) with structured output, $ budget cap, cost gate, self-repair, `querycraft ask "…"` CLI | 15 seed questions answered end to end from the CLI |
| **C1: observability** ✅ | audit DB + migrations + least-privilege roles, OTel tracing to Langfuse, eval run history and diff, Grafana dashboard + alerts as code, PII redaction, retention | every question auditable and debuggable from its id; alert path tested |
| **C2: evaluation at scale** ✅ | 150+ questions with stored results, execution-accuracy harness, per-pitfall report, CI regression gate, baseline numbers | accuracy and cost published in the README |
| **D: serving** (D1 API, keys, limits, cache, metrics, load test, red team, retention job, release pipeline and D2 Streamlit UI: done; D3 deploy to a host: next) | FastAPI service, auth, rate limits, Redis cache, OTel tracing, app DB with history and feedback, web UI, staging and production deploy | public demo URL |
| **Later** | retrieval ablations, agent-with-tools experiment, model and effort comparisons, optional fine-tuned open model | each kept only if the eval says it helps |

---

## 12. Decisions log (ADR summary)

| # | Decision | Why | Alternative rejected |
|---|---|---|---|
| 1 | Pipeline over agent for v1 | predictable, testable, cheaper | open-ended agent: higher cost and variance |
| 2 | Three-layer SQL safety | each layer covers another's gaps | trusting the role alone (its defaults can be overridden) |
| 3 | Postgres + pgvector for examples | one database technology to operate | a separate vector database |
| 4 | Generated SQL runs on a read replica | isolates analytic load from writes | the primary with timeouts only |
| 5 | Structured outputs for generation | always-parseable intent + SQL | regex-parsing free text |
| 6 | Model and effort as configuration, chosen by eval | data-driven cost/quality trade-off | hardcoding one model |
| 7 | uv + lockfile, non-root container | reproducible, secure builds | unpinned requirements.txt |
| 8 | One OpenAI-compatible client for all providers, plus a hard $ budget | cheapest provider wins on eval; spend can't run away; no vendor lock-in | one vendor SDK per provider, or no spend control |
| 9 | Client-side failover across two vendors' models, with cooldown | an outage or bad output degrades to the backup, not to an error; behaviour is testable and logged | relying only on the gateway's routing |
| 10 | Audit trail in its own database, append-only by privilege | audits need a durable, queryable record nobody can rewrite; the model's SQL role can't even connect | audit only in traces or logs (sampled, short retention, vendor-held) |
| 11 | Instrument with OpenTelemetry, export to Langfuse | LLM-aware trace viewer today, no lock-in tomorrow (exporter swap) | the Langfuse SDK directly in the code |
| 12 | Grafana alerts on the audit DB instead of a metrics pipeline (for now) | one source of truth, no extra services at CLI scale; dashboards and rules are code and tested in CI | Prometheus + exporters before there is a server to scrape |
| 13 | Fail open on audit write errors, loudly | an audit DB outage shouldn't take answers down; failures are logged with the query id | fail closed (right for regulated data, one-line change) |
| 14 | API keys stored as SHA-256 hashes, managed by the admin role, read-only to the service | 256-bit random keys need no slow hash; a leaked DB or compromised service can't mint, raise or un-revoke keys | OAuth/OIDC login (right for a product with users; overkill for a demo API) |
| 15 | Per-user daily budget read from the audit trail | one source of truth for spend, already indexed by user and time; no second counter to drift | a separate Redis spend counter |
| 16 | Rate limiter and cache fail open, budget check fails closed | an outage of a cost-saving or abuse-limiting store shouldn't stop answers, but nothing may spend money blind | fail closed everywhere (an outage of Redis takes the API down) |
| 17 | Cache key includes prompt, glossary, model and data version | any change that could change an answer invalidates it, without manual cache flushes | time-based expiry only (serves stale answers after a prompt change) |
| 18 | Streamlit UI is a client of the HTTP API | every control (keys, limits, budgets, cache, audit) applies to the UI for free; the UI holds no DB or LLM credentials | Streamlit calling the engine in-process (bypasses the API's controls) |
| 19 | Single-flight on cache misses: a Redis lock with an owner token and expiry; waiters poll the cache | identical concurrent questions cost one LLM call, across instances; a crashed holder can't block anyone | a per-process lock (doesn't work across replicas), or no coalescing (pay N times during a spike) |
| 20 | A thumbs-down evicts the cached answer, compared by SQL fingerprint, and blocks re-caching the same SQL | users stop a wrong answer spreading within seconds, not after the 24 h TTL; a stale vote can't remove a newer answer | wait for the TTL, or an admin-only flush |
| 21 | Connection pools in the service; the engine borrows a connection only around SQL execution | no handshake per request, a fixed number of server connections, and LLM calls (seconds) don't occupy connections; fail fast with 503 when exhausted | a connection per request (slow, unbounded under load), or PgBouncer in front (one more service; worth it at many instances) |
| 22 | Spend ledger as append-only rows in Postgres, total = SUM, check fails closed | one budget across instances and processes; no read-modify-write race; the service can't reset its own spend | the JSON file (per machine), a Redis counter (lost on restart without persistence), or reserving worst-case cost before each call (exact cap, more moving parts; overshoot is cents today) |
| 23 | Prometheus metrics on a separate internal port, next to the audit-DB metrics | service health must be visible when the audit DB is the broken part; counters are cheap at full traffic; metrics never on the public port | only audit-DB queries (can't see an outage of itself), or `/metrics` on the API port (leaks traffic data) |
| 24 | Red-team payloads tested as if the model were compromised, each tagged with the layer that must stop it | safety must not depend on the model refusing; CI proves guard, cost gate, timeout and role each hold | only asking the live model adversarial questions (non-deterministic, costs money, tests the wrong thing) |
| 25 | Alert on the retention invariant (no question older than 92 days), record every run | catches a missing, failing or slow job with one rule; quiet in development | alert on "job didn't run" (fires forever in dev), or no alert (silent privacy failure) |
| 26 | Build, scan, then push; deploy by immutable SHA tag; done only when `/healthz` reports the new SHA | a vulnerable image never reaches the registry; rollback is redeploying a tag; a platform "success" with old containers still serving is caught | push then scan (vulnerable image already published), deploy `latest` (no rollback target) |
| 27 | Model-written text for users is filtered in code: links, images and HTML removed (`output_filter.py`) | prompt injection can target the answer, not only the SQL: the first live red-team run found the explain call adding an attacker's link (engineering log 52). Answers never need links, so nothing is lost | a prompt instruction alone (the model can be talked out of it); escaping in the UI only (every client would have to remember) |
| 28 | Stream answers (SSE): progress, then the table when the SQL has run, then the answer text, then the full response; the work finishes even if the client leaves | measured on 1,562 audited questions: 75% of the 4.05 s median is the model writing SQL and the rows exist at ~3.1 s, so showing results as they arrive cuts the perceived wait with no accuracy risk ([LATENCY.md](LATENCY.md)) | a faster model or lower reasoning effort first (changes answer quality, needs a paid eval), WebSockets (two-way state nobody needs), cancelling on disconnect (loses the audit row of a paid question) |
