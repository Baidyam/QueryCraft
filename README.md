# QueryCraft: Text-to-SQL for E-Commerce Analytics

[![CI](https://github.com/Baidyam/QueryCraft/actions/workflows/ci.yml/badge.svg)](https://github.com/Baidyam/QueryCraft/actions/workflows/ci.yml)

Natural-language analytics over the Olist Brazilian e-commerce dataset
(~100k orders, 9 tables, 1.5M rows), with a custom evaluation set and layered
safety controls so model-generated SQL can never damage or overload the database.

## Documentation

- [Architecture](docs/ARCHITECTURE.md): end-to-end production design, request flow, SLOs, build plan
- [Data model](docs/data-model.md): table relationship diagram and the join traps it explains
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
  pipeline.py        question -> SQL -> guard -> execute -> repair -> plain-language answer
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
eval/seed_questions.jsonl  eval questions tagged by difficulty and pitfall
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

**Spending cap:** every call is priced and added to `.querycraft/spend.json`. Once the total
reaches `LLM_BUDGET_USD` (default `5`), calls are refused before any request is sent (exit code 3).
On OpenRouter the ledger records the cost OpenRouter reports for each call, so it matches your bill.
A typical question costs about $0.001–0.002.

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

## Development

```bash
make ci                 # lint, format check, mypy, unit tests, eval validation
make test-integration   # starts a throwaway test DB (never touches your data) and runs DB tests
```

CI (GitHub Actions) runs the same checks, then starts Postgres with the real
`docker-compose.yml`, runs the integration tests on the committed sample, and
builds and runs the loader image.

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
- [x] Phase B: core engine: schema + glossary context, LLM SQL generation (any OpenAI-compatible provider, $ budget cap), cost gate, self-repair, `querycraft ask`
- [ ] Phase C: eval harness: stored expected results, execution accuracy, CI regression gate; grow eval set to 150+
- [ ] Phase D: serving: FastAPI, auth, rate limiting, tracing, deployed demo
- [ ] Later: ablations, agent with tools, optional fine-tuned open model
