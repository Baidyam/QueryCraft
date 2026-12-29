# QueryCraft

**A production-oriented text-to-SQL system: business users ask questions in plain English and get a checked SQL query, the result table, a chart and a short answer, over a real 1.5M-row e-commerce database.**

[![CI](https://github.com/Baidyam/QueryCraft-Text-to-SQL-Ecommerce/actions/workflows/ci.yml/badge.svg)](https://github.com/Baidyam/QueryCraft-Text-to-SQL-Ecommerce/actions/workflows/ci.yml)
![Python](https://img.shields.io/badge/Python-3.11%2B-3776AB?logo=python&logoColor=white)
![FastAPI](https://img.shields.io/badge/FastAPI-API-009688?logo=fastapi&logoColor=white)
![PostgreSQL](https://img.shields.io/badge/PostgreSQL-16-4169E1?logo=postgresql&logoColor=white)
![Redis](https://img.shields.io/badge/Redis-cache-DC382D?logo=redis&logoColor=white)
![OpenTelemetry](https://img.shields.io/badge/OpenTelemetry-Langfuse-425CC7?logo=opentelemetry&logoColor=white)
![Prometheus](https://img.shields.io/badge/Prometheus-metrics-E6522C?logo=prometheus&logoColor=white)
![Grafana](https://img.shields.io/badge/Grafana-dashboards%20%26%20alerts-F46800?logo=grafana&logoColor=white)
![Docker](https://img.shields.io/badge/Docker-compose-2496ED?logo=docker&logoColor=white)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)

**Docs:** [Architecture](docs/ARCHITECTURE.md) · [Evaluation](docs/EVALUATION.md) · [API](docs/API.md) · [Latency](docs/LATENCY.md) · [Observability](docs/OBSERVABILITY.md) · [Scaling](docs/SCALING.md) · [Data model](docs/data-model.md) · [UI](docs/UI.md) · [Demo script](docs/DEMO.md) · [Engineering log](docs/ENGINEERING_LOG.md)

| 97.6% | 33 / 33 | ~$0.0005 | ~3.1 s |
|:---:|:---:|:---:|:---:|
| accuracy on a 165-question eval, 3 attempts each | red-team attacks stopped with the live model | LLM cost per question | until the result table shows (streamed) |

---

## 1. Overview

### The problem
Analysts spend their days writing one-off SQL for questions like *"what share of orders arrived late?"*. Handing that to an LLM is easy to demo and hard to trust: generated SQL can be wrong without looking wrong (double-counting across joins, the wrong definition of "revenue"), it can be dangerous (writes, runaway queries), and its cost and quality usually go unmeasured.

### The solution
QueryCraft treats the LLM as an untrusted component inside an engineered system:

- **Grounded generation:** the prompt carries the schema, a glossary of business definitions and known join pitfalls; the model returns structured output with an intent (`answer`, `clarify` or `refuse`).
- **Defense in depth:** a SQL guard, an `EXPLAIN` cost gate, a read-only transaction with timeouts, and a database role that cannot write. Safety holds even if the model is fully compromised.
- **Measured quality:** a 165-question eval run end to end, every run kept, and a CI gate that blocks stale or regressed results.
- **Run like a service:** API keys, rate limits, per-user budgets, a cache with single-flight, model failover, tracing, an audit trail, dashboards and alerts.

### Key results
- **97.6% accuracy** (483/495 attempts) on 165 questions × 3 attempts: 100% on easy and medium, 93.8% on hard. The cheaper backup model scores 65.5% on the same eval. [Details](docs/EVALUATION.md)
- **33/33 red-team cases stopped** with the live model. The first run found a real hole (the answer step obeyed an injected link), now closed by an output filter.
- **~$0.0005 per question** (two LLM calls), with a hard budget cap that refuses calls before they are sent.
- **One instance serves 50 uncached questions/s** with ~30 ms of overhead beyond the LLM, and **694 cached requests/s** (load test with a simulated LLM). [Details](docs/LOADTEST.md)
- **Measured before optimizing:** 75% of the 4 s median is the model writing SQL; the database is 72 ms. Streaming now shows the table at ~3.1 s. [Details](docs/LATENCY.md)

**Target users:** business and operations teams who need answers from a warehouse without writing SQL, and the platform team that must keep that safe, cheap and auditable.

---

## 2. System architecture

<a href="docs/images/system-design.png"><img src="docs/images/system-design.png" width="100%" alt="QueryCraft system design: the numbered route of one question through cache, engine, two LLM calls, SQL guard and read-only database, with Langfuse, Prometheus and Grafana for observability"></a>

*Follow the numbered badges for one question (click for full size). Green dotted lines are telemetry.*

| Layer | What happens |
|---|---|
| **Input** | Streamlit UI, HTTP API (`/v1/ask`, `/v1/ask/stream`) or CLI. API key auth, per-key rate limit, per-user daily budget, then the answer cache (identical concurrent questions share one LLM call). |
| **Context** | A cache-friendly prompt: a stable prefix (instructions, schema read from `pg_catalog`, glossary definitions and pitfalls, few-shot examples) plus the question, wrapped as data. |
| **Intelligence** | **LLM call 1** returns strict JSON: intent, SQL, assumptions. The SQL passes the guard and cost gate and runs read-only; on an error the model sees it and repairs (up to 2 times). **LLM call 2** explains the rows in plain language. Primary and backup models come from different vendors, with failover and cooldown. |
| **Storage** | Olist data in Postgres (read-only role) · audit DB with every question, SQL attempt and LLM call (append-only, PII masked) · Redis cache · shared spend ledger. |
| **Output** | Answer, table, automatic chart, the exact SQL and the model's assumptions, streamed as server-sent events. |
| **Observability** | OpenTelemetry traces to Langfuse · Prometheus metrics · Grafana dashboards and alerts (email and webhook). |

### Design decisions

| Decision | Why | Rejected alternative |
|---|---|---|
| Three independent safety layers (guard, read-only transaction, read-only role) | any one layer can have a bug; the role is enforced by Postgres itself | trusting the prompt or the model to refuse |
| Business glossary in the prompt | most wrong answers were wrong *definitions* and join fan-out, not SQL syntax | more few-shot examples only |
| Structured output with a `clarify` intent | ambiguous questions get a question back instead of a confident guess | always answering |
| Backup model from another vendor | one provider's outage can't take the service down | retries on a single provider |
| Eval results fingerprinted and gated in CI | a prompt change can't merge without a fresh, passing run | evaluating by hand |
| Stream answers before trying a faster model | 75% of latency is the SQL step the eval measures; streaming cuts the perceived wait with no accuracy risk | lower reasoning effort first (needs its own paid eval) |
| Filter model text in code (links, images, HTML) | prompt injection can target the answer, not only the SQL | a prompt instruction alone |

All 28 decisions: [ARCHITECTURE.md, decisions log](docs/ARCHITECTURE.md).

---

## 3. Technology stack

| Category | Technology | Purpose |
|---|---|---|
| Language | Python 3.11+ | core implementation, typed (mypy strict) |
| LLM | OpenRouter (any OpenAI-compatible API): `openai/gpt-5.6-luna` primary, `mistralai/mistral-small-2603` backup | SQL generation and answers; Gemini, OpenAI, Mistral or local Ollama by config |
| Backend | FastAPI, Uvicorn, Pydantic | HTTP API, SSE streaming, validation |
| Database | PostgreSQL 16, psycopg 3 with connection pools | analytics data (read-only), audit trail, spend ledger, API keys |
| Cache | Redis 7 | answer cache, single-flight locks, rate limits |
| UI | Streamlit, Altair | chat UI with automatic charts |
| LLM tracing | OpenTelemetry + Langfuse | one trace per question: prompts, model outputs, SQL, tokens, cost |
| Metrics | Prometheus | API traffic, error rates, latency, cache, DB pool saturation, time-to-content |
| System health | Grafana | health dashboards and 14 alert rules (email and webhook), provisioned as code |
| Infrastructure | Docker Compose, GitHub Actions, GHCR | hardened containers, CI, scanned images |
| Quality | pytest, ruff, mypy, custom eval harness | ~300 unit and ~110 integration tests, eval gate |

---

## 4. Technical implementation

**Text-to-SQL engine** (`pipeline.py`, `prompts.py`, `llm.py`)
- Provider-neutral client with structured JSON output and primary/backup failover on 429, 5xx, timeouts, a missing model or unusable output, with a per-model cooldown.
- Self-repair loop: guard, cost and execution errors go back to the model as an append-only turn.
- Every call is priced and recorded in a spend ledger shared by all instances; the budget is checked before each request.

**Safety layers** (`sql_guard.py`, `db.py`, `sql/02_readonly_role.sh`)

| Layer | Stops |
|---|---|
| SQL guard: exactly one read statement on catalog tables; no `SET`, writes, `SELECT INTO`, `pg_sleep`, `dblink`, … | statement chaining, overriding session limits |
| Cost gate: Postgres's `EXPLAIN` cost estimate must be under a limit before anything runs | queries too expensive to run, such as accidental cartesian joins |
| Execution: `BEGIN READ ONLY`, `SET LOCAL statement_timeout`, server-side cursor, row cap, always rolled back | runaway queries, huge results, leftover state |
| Role: `SELECT` grants only, no `TEMP`, connection limit | any write or DDL, even if every layer above failed |

**Serving** (`api/`)
- Hashed API keys, per-key rate limits (fail open), per-user daily budgets (fail closed).
- Redis answer cache keyed on the question plus prompt, glossary, model and data versions. Single-flight means a burst of 100 identical questions makes **1** LLM call. A thumbs-down evicts the answer.
- `POST /v1/ask/stream`: progress, the table as soon as the SQL has run, then the answer as it is written, through a streaming-safe output filter so a link split across chunks never shows.

**Observability** (`audit.py`, `tracing.py`, `api/metrics.py`)
- **Grafana system-health dashboard** (provisioned as code): questions answered, p95 latency, LLM cost and budget used, calls served by the backup model, latency trends, failed or repaired questions, rejected SQL by reason, negative feedback and eval accuracy per run. **14 alert rules** (API down, 5xx ratio, slow answers, DB pool saturation, Redis/DB errors, primary model failing, spend, retention, eval accuracy) notify by email and webhook.
- Every question is stored with its SQL attempts, LLM calls, tokens, cost, per-step timings, git SHA and prompt hashes; `querycraft show <id>` reconstructs any answer.
- PII (emails, phones, CPF/CNPJ, card numbers) is masked before storing or tracing; a 92-day retention job has an alert if it stops running.

---

## 5. Evaluation & results

165 hand-written questions, tagged by difficulty and by the pitfall they test. Each runs end to end through the real system and is scored by comparing its result rows with gold SQL (order-insensitive, rounding-tolerant). Ambiguous and unsafe questions must get a clarifying question or a refusal. Every run is kept, and CI rejects stale or regressed results.

| Metric | Result | Method |
|---|---|---|
| Accuracy | **97.6%** (483/495) | 165 questions × 3 attempts, run `9ed16671` |
| Consistently correct | 158 / 165 | passed all 3 attempts |
| Hard questions | 93.8% | 48 multi-join, cohort and fan-out questions |
| Clarify and refuse | 91.7%; every refusal passed | 12 ambiguous or unsafe questions |
| Red team | **33 / 33** | injection, exfiltration, resource exhaustion, output injection; live model, plus CI with a "compromised model" |
| Cost | $0.27 per full run | ~$0.0005 per question |
| Latency | median 4.1 s; table shown at ~3.1 s | audit-trail timings over 1,562 questions |

**Baseline comparison:** on the same questions the cheaper backup model (Mistral Small) scored **65.5%** against **97.2%** for the primary. It was faster (2.7 s vs 4.2 s) but applied the wrong business definitions and fell into fan-out joins. The first primary-model baseline was 95.2%; the gains came from glossary pitfalls and fixing answer-key artifacts, not from prompt tweaks.

**Key findings**
- Most errors were **definitions and join fan-out**, not syntax, so the glossary moved accuracy more than examples did.
- **Same prompt, different SQL** is real: one run lost 2 of 15 with nothing changed. Repeated attempts and flakiness tracking are part of the metric.
- 165 questions on one dataset is a small benchmark; read the number as ± a few points. [Full scorecard, run history and scoring rules](docs/EVALUATION.md)

---

## 6. Demo

![QueryCraft Streamlit UI: an answer with its chart](docs/images/streamlit-answer.jpg)

**Input**
```text
What percentage of valid orders contain items from more than one seller?
```

**Output** (live eval run `9ed16671`: 5.6 s, $0.00067)
```sql
WITH seller_counts AS (
  SELECT order_id, COUNT(DISTINCT seller_id) AS seller_count
  FROM order_items GROUP BY order_id)
SELECT ROUND(100.0 * COUNT(*) FILTER (WHERE sc.seller_count > 1) / NULLIF(COUNT(*), 0), 2)
       AS percentage_multi_seller_orders
FROM orders o LEFT JOIN seller_counts sc ON sc.order_id = o.order_id
WHERE o.order_status NOT IN ('canceled', 'unavailable');
```
> 1.30% of valid orders contain items from more than one seller.

**Why it's right:** "valid orders" comes from the glossary (it excludes canceled and unavailable orders), and sellers are counted per order *before* the join, avoiding the `order_items` fan-out that inflates naive queries. Ask *"Show me the best sellers"* and it asks what "best" means; ask it to drop a table and it refuses, and the guard and role would block it anyway.

A 4-minute demo script with screen-recording steps: [docs/DEMO.md](docs/DEMO.md).

---

## 7. Project structure

```
src/querycraft/
├── pipeline.py       question → SQL → guard → execute → repair → answer (events for streaming)
├── llm.py            provider-neutral LLM client: structured output, failover, budget cap, streaming
├── prompts.py        cache-friendly prompt: schema + glossary + examples + question
├── sql_guard.py      one read-only statement, allowed tables, banned functions
├── db.py             cost gate + read-only transaction + timeout + row cap
├── output_filter.py  strips links, images and HTML from model text (also while streaming)
├── audit.py          append-only audit trail (migrations/ holds the versioned schema)
├── tracing.py        OpenTelemetry → Langfuse
├── evaluate.py       eval runs, scoring, history, diff, CI gate
├── api/              FastAPI service: keys, limits, cache, single-flight, SSE, metrics
└── ui/               Streamlit app, API client, automatic charts
semantic/             glossary.yaml (business definitions, pitfalls), examples.jsonl
eval/                 questions.jsonl (165), redteam.jsonl (33), results/ (every run)
sql/                  schema with column comments, read-only role
observability/        Grafana dashboards and alert rules, Prometheus config (as code)
serving/              hardened API, Redis and UI containers
tests/                unit and integration tests (real Postgres and Redis)
docs/                 architecture, evaluation, API, latency, scaling, deploy, engineering log
```

---

## 8. Installation & setup

**Prerequisites:** Python 3.11+, Docker, [uv](https://docs.astral.sh/uv/), an [OpenRouter](https://openrouter.ai/keys) API key (or another provider, or Ollama locally for $0), and the [Olist dataset](https://www.kaggle.com/datasets/olistbr/brazilian-ecommerce).

```bash
git clone https://github.com/Baidyam/QueryCraft-Text-to-SQL-Ecommerce.git
cd QueryCraft-Text-to-SQL-Ecommerce
kaggle datasets download -d olistbr/brazilian-ecommerce -p data/olist --unzip

cp .env.example .env      # add OPENROUTER_API_KEY, change every password; never commit .env
make install              # dependencies and git hooks
make up                   # Postgres with the schema and read-only role
make load                 # load the dataset (strict row counts, all-or-nothing)
make migrate              # audit database, roles, API key tables
```

**Ask from the command line**
```bash
make ask Q="What is the average order value?"
uv run querycraft ask "Revenue by state in 2018" --json   # SQL, rows, tokens, cost, timings
```

**Run the API and UI**
```bash
uv run querycraft keys create --user alice --name laptop   # prints the key once
make serve                                                 # API on :8000, OpenAPI docs at /docs
make ui                                                    # Streamlit on :8501
make api-up                                                # or: API, Redis and UI in containers
make observability-up                                      # Grafana on :3001, Prometheus on :9090
```

**API usage**
```bash
curl -s http://127.0.0.1:8000/v1/ask \
  -H "Authorization: Bearer $QUERYCRAFT_API_KEY" -H "Content-Type: application/json" \
  -d '{"question": "Which 3 states have the most customers?"}'
```

The same request to `/v1/ask/stream` (with `curl -N`) returns server-sent events. Spend is capped by `LLM_BUDGET_USD` (default $5). `make help` lists every command.

---

## 9. Testing & code quality

```bash
make ci                  # ruff, format check, mypy, unit tests, eval-set validation
make test-integration    # throwaway Postgres and Redis containers; never touches your data
make scorecard           # live eval (about $0.09 per pass)
```

- **CI (GitHub Actions):** lint, types and unit tests; integration tests against Postgres from the real compose file, including every red-team payload run as the read-only role; the eval gate (fresh, accurate, no regression).
- **Release pipeline:** images are built, scanned, then pushed to GHCR and deployed by immutable SHA tag. [docs/DEPLOY.md](docs/DEPLOY.md)
- **Engineering log:** 57 entries, each with symptom, root cause, fix and how it was verified. [docs/ENGINEERING_LOG.md](docs/ENGINEERING_LOG.md)

---

## 10. Engineering considerations

| Area | What is in place |
|---|---|
| **Error handling** | provider failover with cooldown; SQL self-repair; the cache fails open, the budget check fails closed; database outages return 503 with `Retry-After` |
| **Security** | three SQL safety layers; the question is passed as data, not instructions; model output filtered; hashed API keys; secrets only in the environment; strict CSP; least-privilege database roles |
| **Privacy** | PII masked before storage and tracing; 92-day retention with an alert on it; users can read only their own history |
| **Scalability** | stateless API; connection pools; shared Redis cache and spend ledger; capacity model and growth stages in [docs/SCALING.md](docs/SCALING.md) |
| **Monitoring** | a Langfuse trace per question; Prometheus metrics including time-to-content; Grafana dashboards; 14 alert rules covering errors, latency, spend, failover, retention and eval accuracy |

### Known limitations
- Evaluated on one dataset and 165 questions; generalization to other schemas isn't measured yet.
- About 1 in 40 attempts is still wrong, mostly on payment/review fan-out and cohort questions. Every answer shows its SQL and assumptions so users can check.
- Not yet deployed to a public host; it runs locally or in containers.
- The load test simulates the LLM, so it measures the service, not the provider.

---

## 11. Roadmap

- [x] Schema, loader, glossary, eval set
- [x] Safety layers, packaging, tests, CI
- [x] Core engine with failover, budget cap and self-repair
- [x] Audit trail, tracing, eval history, dashboards and alerts
- [x] 165-question eval with a CI gate; model comparison
- [x] API, cache, limits, metrics, load test, red team, release pipeline, UI, streaming
- [ ] Deploy to a public host with a recorded demo
- [ ] Lower reasoning effort on SQL generation, verified by a paid eval run
- [ ] Ablations (glossary on/off, examples on/off) and a second dataset
- [ ] Agent with tools (schema exploration, multi-step analysis)

---

## 12. Responsible AI

- The model is never the security boundary: everything it writes is checked, run read-only, and capped in time, cost and rows.
- Ambiguous questions get a clarifying question rather than a confident guess, and every answer shows its SQL and assumptions.
- Every answer is auditable afterwards (question, SQL, model, prompt version, cost), and users can flag wrong answers, which removes them from the cache.
- Spend is bounded per user and in total.

---

## Author

**Moumita Baidya**, focused on AI engineering and building reliable LLM systems.

[LinkedIn](https://www.linkedin.com/in/moumita-baidya-5746661a5/) · [GitHub](https://github.com/Baidyam)

## License

The code is released under the [MIT License](LICENSE). The Olist dataset is published under [CC BY-NC-SA 4.0](https://creativecommons.org/licenses/by-nc-sa/4.0/); `tests/fixtures/olist_sample` is a small derived subset used only for tests.
