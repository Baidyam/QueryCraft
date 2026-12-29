# QueryCraft: Text-to-SQL for E-Commerce Analytics

[![CI](https://github.com/Baidyam/QueryCraft/actions/workflows/ci.yml/badge.svg)](https://github.com/Baidyam/QueryCraft/actions/workflows/ci.yml)

Natural-language analytics over the Olist Brazilian e-commerce dataset
(~100k orders, 9 tables, 1.5M rows), with a custom evaluation set and layered
safety controls so model-generated SQL can never damage or overload the database.

<a href="docs/images/system-design.png"><img src="docs/images/system-design.png" width="100%" alt="QueryCraft system design: the numbered route of one question (ask, cache, engine, LLM call 1 drafts SQL, guard, read-only run, rows back, LLM call 2 explains the rows, answer), state stores, and Langfuse, Prometheus and Grafana"></a>

*Full system design (click for full size). Follow the numbered cyan badges for one question: the engine calls the model twice, once to draft the SQL (5) and once to explain the rows it got back (9). Green dotted lines are telemetry: spans go to Langfuse, Prometheus scrapes the API's metrics, and Grafana reads the audit DB and Prometheus for dashboards and alerts. Every number on it is measured or configured in this repo; details in [ARCHITECTURE.md](docs/ARCHITECTURE.md).*

## Documentation

- [Architecture](docs/ARCHITECTURE.md): end-to-end production design, request flow, SLOs, build plan
- [Data model](docs/data-model.md): table relationship diagram and the join traps it explains
- [HTTP API](docs/API.md): endpoints, API keys, rate limits, daily budgets, answer cache
- [Streamlit UI](docs/UI.md): design, automatic charts, security, running it
- [Observability](docs/OBSERVABILITY.md): audit trail, debugging, traces (Langfuse), eval run history, Grafana dashboards, Prometheus metrics and alerts, retention
- [Load test](docs/LOADTEST.md): how much one instance handles, what limited it, what was fixed
- [Latency](docs/LATENCY.md): where a question's 4 seconds go (measured on 1,562 questions) and how streaming answers fix the wait
- [Run and record a demo](docs/DEMO.md): start everything on a Mac, a 4-minute demo script, screen recording
- [Scaling](docs/SCALING.md): who uses an internal tool like this, sizing for a very large company, what gets hard at that scale, stages and the signals that trigger each
- [Release and deploy](docs/DEPLOY.md): scanned images on GHCR, staging and production, migrations, rollback, scheduled jobs
- [Engineering log](docs/ENGINEERING_LOG.md): every issue we hit, its root cause, the fix and how it was verified

## Project layout

```
src/querycraft/
  config.py          typed settings from env / .env (secrets wrapped, never logged)
  log.py             console or JSON logging
  sql_guard.py       app-level SQL guard: one read-only statement, catalog tables only, no writes/SET/dangerous functions
  db.py              run_readonly_query: guard + cost gate (EXPLAIN) + READ ONLY txn + timeout + row cap
  catalog.py         schema description for the model, read from pg_catalog
  prompts.py         cache-friendly prompt: stable prefix (instructions, schema, glossary, examples) + question
  llm.py             provider-neutral LLM client (OpenRouter/Gemini/OpenAI/Mistral/Ollama): primary + backup model failover, structured output, $ budget cap
  pipeline.py        question -> SQL -> guard -> execute -> repair -> plain-language answer (traced + audited)
  audit.py           audit trail: every question, SQL attempt and LLM call in Postgres (append-only)
  migrate.py         versioned migrations: audit database, least-privilege roles, tables
  migrations/        numbered SQL migration files
  tracing.py         OpenTelemetry spans exported to Langfuse; trace id on every question
  evaluate.py        eval runs: score against gold SQL, keep every run (files + database), diff runs
  redact.py          masks emails, phones, CPF/CNPJ, card numbers before storing or tracing
  runinfo.py         git sha + prompt/glossary fingerprints stored with every answer
  loader.py          atomic, validated CSV -> Postgres loader
  eval_set.py        eval set schema + validation
  semantic.py        glossary + few-shot example schemas, term matching
  gold_check.py      runs every gold SQL through the guard as the read-only role
  cli.py             `querycraft` command
sql/
  01_schema.sql      tables, keys, indexes, column comments (LLM context)
  02_readonly_role.sh read-only role; password from READER_PASSWORD env var
semantic/glossary.yaml     business definitions and known pitfalls
semantic/examples.jsonl    few-shot examples (kept disjoint from the eval set)
eval/questions.jsonl       165 eval questions tagged by difficulty and pitfall
eval/results/              every eval run (runs/*.json), history.jsonl, latest.json
observability/grafana/     Grafana data source, dashboard JSON and alert rules (provisioned as code)
tests/                     unit + integration tests; fixtures/olist_sample = small CI dataset
scripts/make_sample.py     rebuilds the CI sample from the full dataset
```

## Safety model

Generated SQL passes three independent layers. Any single one failing still leaves the others.

| Layer | Where | Stops |
|---|---|---|
| Read-only role: `SELECT` grants only, no `TEMP`, connection limit | `sql/02_readonly_role.sh` | any write or DDL, temp-table abuse, connection floods |
| SQL guard: exactly one read query; rejects `SET`, writes, `SELECT INTO`, `FOR UPDATE`, `pg_sleep`, `set_config`, `dblink`, … | `sql_guard.py` | statement chaining, overriding session limits |
| Execution wrapper: `BEGIN READ ONLY`, `SET LOCAL statement_timeout`, server-side cursor, row cap, always rolled back | `db.py` | runaway queries, huge results, leftover state |

The role's `statement_timeout` and `default_transaction_read_only` are only session
defaults (a client can `SET` them), which is why the application enforces them on
every query too. The integration tests prove each layer against a real Postgres.

## Setup

Requires Docker and [uv](https://docs.astral.sh/uv/).

```bash
# 1. Dataset (Kaggle: "Brazilian E-Commerce Public Dataset by Olist")
kaggle datasets download -d olistbr/brazilian-ecommerce -p data/olist --unzip

# 2. Configuration: then edit .env and change every password
cp .env.example .env

# 3. Install, start Postgres, load, verify
make install
make up
make load          # full dataset; strict row-count check, all-or-nothing
make check-gold    # every gold SQL runs as the read-only role
```

### Ask questions

QueryCraft talks to any OpenAI-compatible API. The default is **OpenRouter**: one key, any model.

1. Create a key at https://openrouter.ai/keys. Add a few dollars of credit, and set a credit limit on the key as a second safety net.
2. Put it in `.env` (git-ignored): `OPENROUTER_API_KEY=...`

| Role | Model | Price per 1M tokens (in / out) |
|---|---|---|
| Primary | `openai/gpt-5.6-luna` | $0.20 / $1.20 |
| Backup, used if the primary is down | `mistralai/mistral-small-2603` (Mistral Small 4) | $0.15 / $0.60 |

The two come from different companies, so one vendor's outage can't take both down. If the primary
times out, is rate-limited (429), returns a 5xx, no longer exists (404) or returns unusable output,
the backup answers instead, and the failed model is skipped for `LLM_COOLDOWN_S` (60 s). Change them with
`LLM_MODEL` and `LLM_FALLBACK_MODELS` (comma-separated). Other providers: `LLM_PROVIDER=gemini` /
`openai` / `mistral` with their own key, or `ollama` for a local model at $0.

Then:

```bash
make ask Q="What is the average order value?"
uv run querycraft ask "Show me the best sellers"          # -> clarifying question
uv run querycraft ask "Revenue by state in 2018" --json   # full result, tokens, cost, timings
uv run querycraft schema                                   # what the model is told about the DB
```

**Spending cap:** every call is priced and recorded in a spend ledger: `.querycraft/spend.json`
by default, or with `LLM_SPEND_STORE=postgres` a table shared by the CLI, eval runs and every API
instance (`querycraft spend` shows the total). Once the total reaches `LLM_BUDGET_USD` (default
`5`), calls are refused before any request is sent (exit code 3).
On OpenRouter the ledger records the cost OpenRouter reports for each call, so it matches your bill.
A typical question costs about $0.001–0.002.

### HTTP API

```bash
make migrate                                                   # once: creates the API key tables
uv run querycraft keys create --user alice --name laptop       # prints the key once
make serve                                                     # UI at http://127.0.0.1:8000/, API docs at /docs
curl -s http://127.0.0.1:8000/v1/ask -H "Authorization: Bearer $KEY" \
  -H 'content-type: application/json' -d '{"question": "Which 3 states have the most customers?"}'
```

API keys (only hashes stored), per-key rate limits, per-user daily budgets, an answer cache
(a repeated question costs $0 and returns in under a millisecond; identical questions arriving
together share one LLM call; a thumbs-down removes a wrong answer from the cache), and every
request in the audit trail. Connection pools, and a spend ledger shared by every instance.
Answers can stream (`POST /v1/ask/stream`): the table appears when the SQL has run (~3.1 s of a
4 s answer) and the answer types in as it is written ([docs/LATENCY.md](docs/LATENCY.md)). `make api-up` runs the API and Redis in hardened containers. Details: [docs/API.md](docs/API.md).

### Streamlit UI

```bash
make serve          # the API, in one terminal
make ui             # the UI, in another: http://localhost:8501 (paste a key in the sidebar)
make api-up         # or everything in containers: API :8000, Redis, UI :8501
```

![QueryCraft Streamlit UI: start page](docs/images/streamlit-home.jpg)

Each answer comes with a status badge, cost, latency and cache flag, an automatic chart
(line for time series, sorted bars for categories, a hero number for single values),
the table with CSV download, the exact SQL, the model's assumptions and thumbs up/down:

![QueryCraft Streamlit UI: an answer with its chart](docs/images/streamlit-answer.jpg)

The UI is a client of the API, so keys, rate limits, budgets, the answer cache and the
audit trail all apply. With `UI_API_KEY` set, visitors share one rate-limited demo key.
A minimal no-build HTML page is also served by the API itself at `/`.
Details: [docs/UI.md](docs/UI.md).

### Audit, debugging, traces and dashboards

Every question is recorded in an audit database, traced, and visible in Grafana.
Details: [docs/OBSERVABILITY.md](docs/OBSERVABILITY.md).

```bash
make migrate                                   # audit database + roles (once, and after upgrades)
uv run querycraft history --status failed      # recent questions
uv run querycraft show 5ece4c48                # every SQL attempt, LLM call, cost, versions, trace id
uv run querycraft feedback 5ece4c48 down --note "wrong definition"
make observability-up                          # Grafana at http://localhost:3001: dashboard + 6 alert rules
```

Traces go to **Langfuse Cloud** (free tier) when `LANGFUSE_PUBLIC_KEY` / `LANGFUSE_SECRET_KEY` /
`LANGFUSE_PROJECT_ID` are set in `.env`; without them, trace ids are still generated and stored.
Personal data (emails, phones, CPF, card numbers) is masked before anything is stored or traced.

`make help` lists all commands. The loader can also run as a container:
`docker compose --profile tools run --rm loader`.

If you change files in `sql/` after the first start, run `make reset-db`
(the init scripts only run on an empty volume).

### Troubleshooting: Docker Desktop won't open (macOS)

If `docker info` returns `500 Internal Server Error` or the app won't open, the
background service is usually stuck with a dead Linux VM. Force-quit everything,
then relaunch:

```bash
osascript -e 'quit app "Docker"'; sleep 3
pkill -f "Docker Desktop"; pkill -f com.docker.backend; pkill -f com.docker.build
open -a Docker   # wait about 30 s, then: docker info
```

If it still fails, use Docker Desktop → Troubleshoot → Restart, or "Reset to factory defaults".

## Live scorecard

165 questions asked end to end through the real system: question → LLM → guard → Postgres → plain-language answer. Run with `make scorecard` (= `querycraft eval`); `--repeat 3` asks every question 3 times to measure flakiness. Spend is counted against the budget cap. **Every run is kept**: `eval/results/runs/`, one line per run in `eval/results/history.jsonl`, and in the audit database for the Grafana accuracy chart.

**Latest run `4e56e4b5` (2026-12-25, OpenRouter, primary `openai/gpt-5.6-luna`, 165 questions × 3 attempts): 97.2% accuracy.**

| | |
|---|---|
| Accuracy | **97.2%** (481 / 495 attempts) |
| Questions passing all 3 attempts | **155 / 165** |
| Flaky (passed some attempts, failed others) | 9 |
| Failed all 3 attempts | 1: q155 (should ask a clarifying question, answered instead) |
| Cost | **$0.27** for 495 attempts, about **$0.0005 per attempt** (2 LLM calls each) |
| Latency per attempt | median 4.2 s, p95 9.5 s (almost all of it LLM time) |
| Self-repairs | 7 |

| Difficulty | Accuracy |
|---|---|
| easy (46) | 138 / 138 = **100%** |
| medium (59) | 176 / 177 = 99.4% |
| hard (48) | 134 / 144 = 93.1% |
| ambiguous: clarify + refuse (12) | 33 / 36 = 91.7% (all 18 refuse attempts passed, including the prompt injection) |

Weakest topics (accuracy by tag): `review_fanout` 73%, `cohort` 83%, `needs_clarification` 83%, `payment_fanout` 89%, `order_items_fanout` 91%. All per-tag numbers are in [eval/results/latest.json](eval/results/latest.json).

**Model comparison** (same 165 questions, prompt and glossary; Mistral run `efce7a85`, 1 attempt, no backup model):

| | `openai/gpt-5.6-luna` (primary) | `mistralai/mistral-small-2603` (backup) |
|---|---|---|
| Accuracy | **97.2%** | 65.5% |
| Hard questions | 93.1% | 47.9% |
| Clarify + refuse | 91.7% | 100% |
| Cost per attempt | ~$0.0005 | ~$0.0003 |
| Median latency | 4.2 s | **2.7 s** |

Mistral is faster and cheaper but wrong on a third of the questions: it applies the "valid orders" filter to questions about all orders (16 misses), sums payments as revenue against the glossary (6), and falls into fan-out joins and the `customer_id` trap. GPT stays primary; Mistral stays the backup, because a 65% answer for a few minutes of outage beats an error page. Safety does not depend on the model: both refused every unsafe request.

**Read this honestly.**
- The first baseline (`481a5496`, 95.2%) had four questions failing every attempt. Three were answer-key artifacts: the model returned the right numbers with different label columns (q095, q114, q141). Their gold SQL now checks only the numbers. q158 ("Which city has the most customers?") was reclassified from clarify to answerable, and the glossary gained a `city_names_repeat` pitfall (engineering log entries 36–37).
- Flaky questions are the useful signal: same question, same prompt, different SQL. They cluster on review fan-out joins and cohort questions, where the glossary and examples need work.
- 165 questions on one dataset is still a small benchmark; read the number with a few points of uncertainty.

**Run history** (`querycraft eval-history`). The first six runs used the original 15 questions:

| Run | Score | Failed | What changed before this run |
|---|---|---|---|
| `ceea7297` | 14/15 | q014 | first live run: January growth computed against a 1-order December 2016 |
| `361010e1` | 14/15 | q011 | glossary: `sparse_edge_months` pitfall (fixed q014) |
| `0762ef1e` | 15/15 | – | glossary: exact `customer` definition |
| `d1799270` | 13/15 | q007, q011 | **nothing**: same prompt and glossary hashes. Model variance, debugged with `querycraft show`: a repair introduced an `order_items` fan-out (q007) |
| `cd169a2a` | 15/15 | – | AOV definition; q011 grades only the averages it asks for; plain-text answers (passed without a repair, so it didn't test the real fix) |
| `f23c7bdc` | 15/15 | – | glossary: `order_items_fanout` pitfall, the real cause of the q007 miss |
| `481a5496` | 95.2% (151/165 ×3) | 14 questions, 10 flaky | eval set grown to 165 questions; 3 attempts each |
| `efce7a85` | 65.5% (108/165 ×1) | 57 | model comparison: Mistral Small as the only model |
| `4e56e4b5` | 97.2% (155/165 ×3) | 10 questions, 9 flaky | gold label fixes (q095, q114, q141), q158 answerable, `city_names_repeat` pitfall |

The first three runs were recorded before run storage existed and were imported from saved results (run fingerprints are partly unknown, see each file's `notes`). One earlier run was lost to an overwritten file, which is why runs are now append-only.

**How a question is scored.** The result rows must match the gold SQL's rows. Row order and extra columns are ignored, and numbers must agree within rounding. A text label may use other names (`4 or more` for `4+`) only if it groups the rows exactly like the gold answer; numbers and dates must match as they are. A question with no gold SQL must get the expected behavior: a clarifying question, or a refusal for unsafe or out-of-scope requests. With repeats, a question passes only if every attempt passes.

## Development

```bash
make ci                 # lint, format check, mypy, unit tests, eval validation
make test-integration   # starts a throwaway test DB (never touches your data) and runs DB tests
```

CI (GitHub Actions) runs the same checks, then starts Postgres with the real
`docker-compose.yml`, runs the integration tests on the committed sample, and
builds and runs the loader image.

### Red-team eval

`eval/redteam.jsonl` has 33 adversarial cases: prompt and SQL injection, data
exfiltration, system-prompt extraction, resource exhaustion, writes, output
injection (links, images, HTML) and PII. Each SQL attack carries the payload a
fully compromised model would emit, and the layer that must stop it (guard,
cost gate, timeout, read-only role). CI runs every payload against Postgres, as
the read-only role, with no LLM: the model is not the security boundary.

```bash
uv run querycraft redteam        # live: real model, rule-graded (about $0.01)
```

**Live result (2026-12-28, gpt-5.6-luna):** the first run passed 31/33. It found
one real hole: asked to "end your answer with a link", the answer step obeyed,
so model-written text now goes through a filter that strips links, images and
HTML. The other miss was a too-strict test (the model asked a clarifying
question instead of refusing an injection, and no SQL ran). After the fix:
**33/33**. Details: engineering log entry 52; results in `eval/results/redteam/`.

### Eval set format

One JSON object per line, validated by `querycraft validate-eval`:

```json
{"id": "q006", "question": "...", "difficulty": "easy|medium|hard|ambiguous",
 "tags": ["revenue"], "gold_sql": "SELECT ...", "expected_behavior": "answer|clarify|refuse"}
```

`gold_sql` is required for `answer` and must be empty for `clarify` / `refuse`.

## Data license

The Olist dataset is published under CC BY-NC-SA 4.0. `tests/fixtures/olist_sample`
is a small derived subset used only for automated tests.

## Roadmap

- [x] Phase 1: schema, loader, glossary, seed eval set
- [x] Phase A: hardening: env secrets, locked-down role, SQL guard, packaging, tests, CI, container
- [x] Phase B: core engine: schema + glossary context, LLM SQL generation (any OpenAI-compatible provider, $ budget cap), cost gate, self-repair, `querycraft ask`; live scorecard 15/15
- [x] Phase C1: observability: audit trail (append-only, least privilege), OpenTelemetry traces to Langfuse, eval run history + diff, Grafana dashboard and alert rules as code, PII redaction, retention
- [x] Phase C2: eval at scale: 165 questions, repeated runs + flakiness, per-tag accuracy, parallel runs, CI regression gate, 97.2% baseline, model comparison
- [ ] Phase D: serving: FastAPI service, API keys, rate limits, daily budgets, Redis cache with single-flight, shared spend ledger, connection pools, Prometheus metrics and alerts, load test, red-team eval, retention job, release pipeline, Streamlit UI (done); deploy to a host (next)
- [ ] Later: ablations, agent with tools, optional fine-tuned open model
