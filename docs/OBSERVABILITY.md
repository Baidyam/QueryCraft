# Observability: audit trail, traces, eval runs, dashboards and alerts

Every question is stored so it can be audited and debugged later, every eval run
is kept, and the system's health is visible on a dashboard with alerts. This
page explains what is recorded, where, and how to use it.

```mermaid
flowchart LR
  Q[Question] --> E[QueryEngine.ask]
  E -->|one transaction| A[(Audit DB<br/>querycraft_audit)]
  E -->|OpenTelemetry spans, OTLP| L[Langfuse Cloud<br/>traces]
  E -->|JSON log lines| G[stderr / log shipper]
  A -->|SELECT-only role| GF[Grafana<br/>dashboard + alerts]
  EV[querycraft eval] --> E
  EV --> F[eval/results/<br/>runs + history.jsonl]
  EV --> A
```

One id ties everything together: each question gets a **query id** (audit row)
and a **trace id** (Langfuse). Both are printed by `querycraft ask`, stored in
the audit row, and included in the `ask finished` log line.

## 1. What each tool is for

| Need | Where | Why there |
|---|---|---|
| **Audit**: who asked what, when, what SQL ran, what answer they got | Postgres `audit` schema (`querycraft_audit` database) | Durable, queryable with SQL, append-only by privilege, under our control. The system of record. |
| **Debugging one question**: every SQL attempt, rejection reason, LLM call, tokens, cost, timings | `querycraft show <id>` (audit DB) + the Langfuse trace | `show` works offline; Langfuse adds the full prompts and model outputs on a timeline. |
| **Traces**: step-by-step timing of each question | Langfuse (via OpenTelemetry) | Purpose-built LLM trace viewer: generations with model, tokens, cost; filter by user, session, release, prompt version. |
| **Question metrics and alerts**: answer rates, latency, cost, failover, eval accuracy | Grafana on the audit DB | Exact, per question, joinable with everything else in the audit trail. Dashboards and alert rules are code in this repo. |
| **Service metrics and alerts**: is the API up, HTTP errors and latency, cache, pool saturation, Redis and DB errors | Prometheus scraping the API, alerts in Grafana | Cheap counters at full traffic, and they still work when the audit DB is the thing that's broken (§7). |
| **Eval history**: did a change make things better or worse? | `eval/results/` (in git) + `audit.eval_runs` | Files are reviewable in pull requests; the database feeds the Grafana accuracy chart. |
| **Logs**: what the process did | JSON lines on stderr (`LOG_FORMAT=json`) | Ship to any aggregator; each line carries query and trace ids. |

## 2. The audit trail

Created by `querycraft db migrate` (`make migrate`), which is safe to run any
number of times. Migrations are numbered SQL files in
`src/querycraft/migrations/`, applied in order and recorded in
`public.schema_migrations`.

| Table | One row per | Key columns |
|---|---|---|
| `audit.queries` | question | id, trace_id, created_at, source (cli / eval / api), user_id, session_id, question, status, answer, final_sql, error, columns, result_preview (first 50 rows), row_count, repairs, tokens, cost_usd, models, latency_ms, timings, **app_version, git_sha, primary_model, prompt_hash, glossary_hash** |
| `audit.sql_attempts` | SQL draft | n, sql, stage (guard / cost / execute, NULL = ran), error |
| `audit.llm_calls` | HTTP call to a model, including failed and failed-over calls | kind (sql / answer), model, ok, error, finish_reason, tokens, cost_usd, latency_ms |
| `audit.feedback` | thumbs up/down | rating (+1 / -1), note, user_id |
| `audit.eval_runs`, `audit.eval_results` | eval run, question in a run | score, cost, fingerprints; link to the question's `audit.queries` row |

**Reproducibility.** `git_sha`, `prompt_hash` (instructions, schema, glossary,
examples and the answer prompt), `glossary_hash` and `primary_model` are stored
with every row. For any answer you can tell exactly which code, prompt and
business definitions produced it.

### Who can do what (least privilege)

| Role | Audit database | Olist data |
|---|---|---|
| `text2sql_reader` (runs model-written SQL) | **cannot connect** | SELECT only |
| `querycraft_app` (the application) | INSERT + SELECT only: **append-only**, no UPDATE, DELETE or DDL | cannot connect |
| `grafana_reader` | SELECT only, read-only transactions, 10 s timeout | cannot connect |
| admin | migrations, retention (`querycraft audit-prune`) | loader |

A model-written query can never read other people's questions: the guard only
allows the 9 data tables, *and* the role it runs as cannot even connect to the
audit database. Feedback goes in its own table, so question rows are never
modified. Integration tests check every one of these walls.

### Privacy and retention

* `AUDIT_REDACT_PII=true` (default) masks emails, phone numbers, CPF/CNPJ and
  card-like numbers in questions, SQL, answers and errors **before** they are
  stored or sent to Langfuse. The question still goes to the LLM as typed.
* `querycraft audit-prune` (admin) deletes questions older than
  `AUDIT_RETENTION_DAYS` (default 90); attempts, calls and feedback cascade.
  * **Scheduled daily** as a one-shot job (`docker compose --profile tools run
    --rm retention`, a platform cron or a Kubernetes CronJob: [DEPLOY.md](DEPLOY.md#scheduled-jobs)).
  * **Batched:** 5,000 rows per transaction (`--batch-size`), cutoff fixed at
    the start, so a large backlog never holds long locks and the loop ends
    while new questions keep arriving. `--dry-run` only counts.
  * **Recorded:** every run, failed ones too, appends a row to
    `audit.maintenance_runs` (cutoff, rows deleted, error). Only the admin role
    writes it; the service role can't fake a run; Grafana reads it.
  * **Alerted:** *Audit rows past retention* (critical) fires when the oldest
    question is more than 92 days old, which is what actually matters, whether
    the job is missing, failing or too slow. *Audit retention job failed*
    (warning) fires on a failed last run.
  * **Kept on purpose:** eval runs (small, the accuracy history) and the spend
    ledger (`billing.llm_spend`): the budget is the sum of its rows, so
    deleting old rows would hand spent money back.
* Secrets are never logged (`SecretStr`), and Langfuse receives no API keys or
  database URLs.

### Failure policy: fail open, loudly

If the audit database is down, the user still gets the answer. The write
failure is logged as `audit write failed` with the query id, and
`querycraft ask` prints `NOT recorded`. A system that must never answer
unrecorded (for example, regulated data) would switch this to fail closed: one
`if` in `QueryEngine._audit`.

## 3. Debugging a question

```bash
uv run querycraft history                     # recent questions
uv run querycraft history --status failed     # only failures
uv run querycraft show 5ece4c48               # id prefix, like git
uv run querycraft show 5ece4c48 --json        # everything, machine-readable
uv run querycraft feedback 5ece4c48 down --note "should exclude orders without items"
```

`show` prints the question, answer, status, cost, timings, versions, the trace
id (with a Langfuse link when `LANGFUSE_PROJECT_ID` is set), **every SQL attempt
with the reason it was rejected**, and every LLM call with model, tokens, cost
and latency. Example, from a real eval run (ENGINEERING_LOG entry 32):

```
question  What is the average order value?
status    answered  repairs=1  rows=1
-- SQL attempt 1 (REJECTED at execute: column "r.total_revenue" must appear in the GROUP BY clause ...)
-- SQL attempt 2 (ok)
-- LLM calls
  1. sql    openai/gpt-5.6-luna   ok   in=2566 out=321 $0.000443 2983.4 ms
  2. sql    openai/gpt-5.6-luna   ok   in=2798 out=224 $0.000379 2287.8 ms   <- repair turn
  3. answer openai/gpt-5.6-luna   ok   in=102  out=18  $0.000042  742.1 ms
```

## 4. Traces (OpenTelemetry → Langfuse)

```
ask                     question in; status, answer, SQL out
├─ llm.sql              generation: model, messages, tokens (incl. cached), cost
├─ sql.execute          the SQL; rows returned, or rejected by guard / cost / Postgres
├─ llm.sql              repair turn (only if the SQL failed)
├─ sql.execute
└─ llm.answer           generation: rows -> plain-language answer
```

* The code speaks only **OpenTelemetry**. Langfuse is just the OTLP endpoint
  (`{LANGFUSE_HOST}/api/public/otel/v1/traces`). Moving to Grafana Tempo,
  Honeycomb or Datadog means changing the exporter, not the instrumentation.
* User, session, tags (source, provider), environment, release (git sha) and
  version (prompt hash) are copied onto **every** span, so Langfuse can filter
  on them.
* Failed model calls and rejected SQL are spans with level `ERROR`, so failover
  and repairs are visible on the timeline.
* Spans are exported in the background (batched) and flushed when the CLI exits.
  A tracing outage never slows down or breaks an answer.
* With no Langfuse keys, traces stay local: trace ids are still generated and
  stored, so nothing else changes.
* **One trace per question, nothing else.** FastAPI (0.168+) has built-in
  OpenTelemetry that turns itself on once a tracer exists: a span per HTTP
  request, the 10-second health check included, plus dependency, endpoint
  and serialization spans. It's switched off (`telemetry=` in `create_app`),
  so the `ask` span is the root of every trace. HTTP traffic and latency are
  in Prometheus instead (§7). A unit test fails if any `fastapi.*` or
  `GET/POST` span is exported again.
* **Finding a question in Langfuse:** Tracing → filter *Name* = `ask`, or
  search by user (the API key's user, e.g. `streamlit-demo`). Each trace
  shows the question, the generated SQL, each model call with tokens and
  cost, and the answer. `querycraft show <id>` prints the direct link.
  Answers served from the cache have no trace: the model never ran.

**Setup (Langfuse Cloud, free tier):** sign up at https://cloud.langfuse.com
(EU) or https://us.cloud.langfuse.com (US; keys only work in their own region),
open *Project Settings → API Keys → Create new API key*, and choose the
**Application** permission (send traces, nothing else: a leaked key cannot read
traces). Put the values in `.env`, with no space after `=`:

```
LANGFUSE_HOST=https://us.cloud.langfuse.com   # or https://cloud.langfuse.com (EU)
LANGFUSE_PUBLIC_KEY=pk-lf-...   # leave empty if Langfuse gave you only a secret key
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_PROJECT_ID=...        # from the project URL; enables trace links
```

Questions, SQL and answers (after redaction) are then stored on Langfuse's
servers. To keep everything local, self-host Langfuse with its Docker Compose
file and point `LANGFUSE_HOST` at it: no code changes.

## 5. Eval runs: every run is kept

```bash
make scorecard                          # = querycraft eval: 165 questions, 4 in parallel
uv run querycraft eval --notes "new AOV definition"
uv run querycraft eval --repeat 3       # every question 3 times: measures flakiness
uv run querycraft eval --only q007,q014 # a subset, for debugging (ignored by the gate)
uv run querycraft eval-history          # one line per run
uv run querycraft eval-diff             # previous vs latest: fixed / broken, what changed
uv run querycraft eval-diff ceea7297 cd169a2a
```

| File | Content |
|---|---|
| `eval/results/runs/<time>_<id>.json` | the full run: fingerprints (git sha, prompt, glossary, questions file), and every question's status, SQL, answer, cost, latency, query id and trace id |
| `eval/results/history.jsonl` | one summary line per run, append-only: score, by difficulty, failed ids, cost, latency |
| `eval/results/latest.json` | copy of the newest run |

Runs are committed with the change they measure, so a pull request shows its
effect on accuracy. `eval-diff` exits with 1 if any question broke.

**Metrics.** With `--repeat N` each question is asked N times. *Accuracy* is passed
attempts / all attempts; a question *passes* only if every attempt passed; it is
*flaky* if some attempts passed and some failed. Each run also breaks accuracy down
by difficulty and by tag (pitfall), so a regression points at a topic.

**CI regression gate** (`querycraft eval-gate`, no LLM calls, so CI needs no API key):
1. The latest committed full run must match the current code: prompt, glossary and
   question-file fingerprints. Change any of them and CI fails until you run
   `make scorecard` and commit `eval/results/`.
2. Its accuracy must be at least 80% (`--min-accuracy`).
3. It may not drop more than 3 points below the latest run on `main` with the same
   question set (`--max-drop`). Scores on different question sets are not comparable,
   so a changed eval set skips this check; the change is reviewed in the PR.

## 6. Grafana: dashboard and alerts

```bash
make migrate              # once: audit database + grafana_reader role
make observability-up     # http://localhost:3001  (admin / GRAFANA_ADMIN_PASSWORD in .env)
```

Everything is provisioned from `observability/grafana/`. There is no clicking:
the data source, the dashboard JSON and the alert rules are files reviewed like
code, and the UI cannot edit them.

**Dashboard "QueryCraft: questions, latency, cost, failures"**
* **Source** filter (top left, multi-select): `api` (UI and API users, the
  default), `cli`, `eval`, or All. Eval runs ask hundreds of questions at
  once, so they're kept out of the default view.
* Health: questions, answered rate, p95 latency, LLM cost, budget used, calls on
  backup or failed
* Over time: questions by status, latency p50/p95, cost per interval, LLM calls
  by model and outcome (failover shows up here)
* Debugging: recent failed, refused or repaired questions (with ids and trace
  ids), why SQL drafts were rejected, negative feedback
* Evaluation: accuracy per run, run table with fingerprints

**Alert rules** (`provisioning/alerting/querycraft-rules.yaml`, evaluated every minute):

| Alert | Fires when | Severity |
|---|---|---|
| High failure rate | > 20% of questions failed in 15 min (min 5) for 5 min | critical |
| Slow answers | p95 latency > 20 s over 15 min, for 10 min | warning |
| Primary model failing | > 30% of LLM calls failed or used the backup in 15 min (min 5) | warning |
| LLM spend above 1 USD in 24 h | recorded spend in the last 24 h > 1 USD | warning |
| LLM budget 80% used | all-time recorded spend > 4 USD (of 5) | critical |
| Audit rows past retention | oldest stored question > 92 days old | critical |
| Audit retention job failed | latest `audit-prune` run recorded an error | warning |
| Eval accuracy below 90% | latest eval run < 90% | warning |

Each alert has a runbook annotation that says what to check first. Firing alerts
show under *Alerting → Alert rules*. Notifications go to the provisioned contact
point `querycraft-oncall` (`provisioning/alerting/contact-points.yaml`),
grouped by alert, repeated every 4 h while firing. It has two receivers, and
every alert goes to both:

* **webhook** to `ALERT_WEBHOOK_URL` (an incident tool, a chat bridge);
* **email** to `ALERT_EMAILS`, addresses separated by `;`, sent as one email.
  Grafana sends mail through an SMTP server: set `SMTP_ENABLED=true`,
  `SMTP_HOST`, `SMTP_USER`, `SMTP_PASSWORD` and `SMTP_FROM` in `.env` (for
  Gmail, an app password, not the account password). Real addresses live
  only in `.env`; git has the variable names.

Unconfigured, alerts still fire in Grafana and failed deliveries are logged.
To test delivery: *Alerting → Contact points → querycraft-oncall → Test*.

**Tested in CI:** every dashboard and alert query runs against a freshly
migrated audit database as `grafana_reader`, so a broken panel query fails the
build. The alert path was also tested end to end: 6 synthetic failures took the
failure-rate rule to `pending` within 20 seconds.

## 7. Prometheus: service metrics and API alerts

The audit DB answers "how good are the answers". It can't answer "is the
service up" when the audit DB itself is down, and querying it per request
doesn't scale. So the API also exports Prometheus metrics.

```bash
make api-up observability-up   # Prometheus on http://localhost:9090, scraping api:9100
```

**Where:** a separate port (`METRICS_PORT`, 9100 in the containers) on the
private network only, never the public API port: metrics reveal traffic,
routes and error rates. With `METRICS_PORT=0` (the default outside
containers), nothing is exported. The server starts in about 0.5 s; Python's
standard one did a reverse DNS lookup at startup that took 35 s here
([log 43](ENGINEERING_LOG.md)).

| Metric | Labels | What for |
|---|---|---|
| `querycraft_http_requests_total` | route, method, status | traffic, 5xx ratio, 429s |
| `querycraft_http_request_duration_seconds` | route | latency histograms (p50/p95) |
| `querycraft_ask_total` | status, source (llm, cache, coalesced) | answer outcomes, cache share |
| `querycraft_cache_events_total` | event (hit, miss, coalesced, stored, evicted, …) | cache health, single-flight |
| `querycraft_llm_cost_usd_total` | | spend rate |
| `querycraft_time_to_content_seconds` | endpoint (ask, stream) | time until the user has something to read: the whole answer on `/v1/ask`, the first table or text on `/v1/ask/stream` ([LATENCY.md](LATENCY.md)) |
| `querycraft_dependency_errors_total` | dependency (redis, audit_db, reader_db) | failing-open events that users don't see |
| `querycraft_db_pool_size`, `_available`, `_requests_waiting` | pool (reader, app) | saturation |

Labels use the **route template** (`/v1/queries/{query_id}`), never the raw
path, so ids can't blow up the number of time series; unknown paths are
labelled `unmatched`.

**API alert rules** (`provisioning/alerting/querycraft-api-rules.yaml`, on the
Prometheus data source):

| Alert | Fires when | For | Severity |
|---|---|---|---|
| API down or not scraped | `up` is 0 | 1 min | critical |
| API 5xx ratio above 5% | over 5 min, with at least 10 requests | 5 min | critical |
| Slow /v1/ask | p95 > 30 s over 10 min | 10 min | warning |
| Database pool saturated | requests waiting for a connection | 2 min | warning |
| Redis or database errors | any dependency error in 5 min | 5 min | warning |
| Many requests rate-limited | > 50 429s on /v1/ask in 10 min | at once | warning |

Thresholds come from the load test ([LOADTEST.md](LOADTEST.md)): one instance
handles about 25 uncached questions/s with p95 under 3 s (simulated LLM), and
real-model p95 is 9.5 s, so 30 s means something is wrong, not just busy.
Unit tests check that metrics are not served on the public port, that labels
use route templates, that every alert rule only uses metrics the API exports,
and that the contact point reads its URL and email addresses from the environment.

## 8. What a larger deployment would add

* A **separate audit cluster** (or managed database) with backups and
  point-in-time recovery; here it is a separate database in the same container.
* **Log shipping** (Loki, Elasticsearch or a cloud logging service) for the
  JSON logs, joined to traces by trace id.
* **Production feedback → eval set**: thumbs-down answers reviewed weekly and
  added to the eval questions.
