# Scaling: who uses this, how big it gets, and what to change when

QueryCraft is an **internal analytics tool**: employees ask questions about
company data in plain language instead of writing SQL or waiting for an
analyst. It is not customer facing. That decides how far it needs to scale,
and it means the hard problems at a large company are **data access, schema
size and cost**, not raw request volume.

This page sizes the system for a large company, says what the current build
handles, and lists what to change, in order, with the metric that tells you
it's time. Build for the stage you are at; this page is the plan for the next ones.

## 1. How many users? A sizing estimate for a very large company

Estimates for a company with Amazon-like headcount. Replace them with real
numbers when you have them; the method is what matters.

| Step | Assumption | Result |
|---|---|---|
| Employees | very large retailer, most in operations | ~1,500,000 |
| Corporate / office staff | roughly 20–25% | ~350,000 |
| Work with data (PMs, analysts, ops managers, finance, category managers) | ~15% of corporate | ~50,000 eligible |
| Monthly active | ~30% of eligible | ~15,000 |
| Daily active | ~1/3 of monthly | ~5,000 |
| Questions per active user per day | follow-ups included | ~10 |
| **Questions per day** | | **~50,000** |
| Average rate over an 8-hour workday | 50,000 ÷ 28,800 s | ~1.7 questions/s |
| **Peak rate** | ~3× average (Monday mornings, quarter close) | **~5 questions/s** |
| **In flight at peak** | rate × real latency (p50 4.2 s, p95 9.5 s) | **~25–50 questions** |

In practice, a company that size runs one deployment per business unit or
data domain (retail, ads, devices, logistics). Each sees a fraction of these
numbers, with its own data and its own permissions.

**Compare with what one instance handles today** (from [LOADTEST.md](LOADTEST.md)):

* About 25 questions/s with the real model's latency: 100 worker threads ÷ ~4 s
  per question. The load test measured 25.7/s at 50 users and 50/s at 100
  users with a simulated 1.8 s model.
* Cached answers: hundreds per second.

So **two instances** (two for redundancy, not capacity) cover the whole-company
peak with room to spare. Request volume is not the problem. These are:

| Real limit at company scale | Why |
|---|---|
| **Who may see which data** | One shared read-only role sees everything. At a real company, finance data, HR data and seller data have different audiences. |
| **Schema size** | Olist has 9 tables. A real warehouse has thousands; they don't fit in a prompt. |
| **The warehouse** | Generated queries run on Redshift, Snowflake or BigQuery, against terabytes. That cluster's capacity and cost matter more than ours. |
| **LLM cost and provider rate limits** | At the measured **$0.00055 per question** (gpt-5.6-luna, eval run of 495 questions, repairs included), 50,000 questions/day ≈ **$27/day, ~$600/month**, less with cache hits. That's cheap next to analyst time, but providers cap tokens per minute. |
| **Trust** | At thousands of users, wrong answers spread. Feedback, eval and review processes matter more than throughput. |

Each of these is explained in §2, with what to build for it.

## 2. What actually gets hard at a big company

At company scale the API is the easy part. These are the problems that decide
whether an internal text-to-SQL tool succeeds, roughly in the order you hit them.
For each: what it looks like, why it's hard, what to build, and how to know it works.

### 2.1 Who may see which data
* **Looks like:** a category manager asks about seller margins, which only
  finance may see. Or an HR table sits in the same warehouse as sales data.
* **Why it's hard:** today one shared read-only role reads all 9 tables, which
  is honest for a public, anonymised dataset. At a company, permissions live in
  the warehouse and in the identity system, and they differ per person, team,
  row (region, seller) and column (salary, personal data). A prompt saying
  "don't show salaries" is not a control: the model is not the security boundary.
* **Build:** SSO login; every query runs *as the user* (OAuth token passthrough
  or assuming a per-user role), so the warehouse's own row- and column-level
  security applies. Show the model only the tables and columns the user may
  read. Cache answers per permission scope, never globally.
* **Know it works:** red-team cases per sensitive table (asked by a user
  without access must fail at the warehouse, not at the prompt), and an
  audit query: "every answered question ran with the asker's identity".

### 2.2 Schema size
* **Looks like:** thousands of tables, many with similar names
  (`orders`, `orders_v2`, `orders_daily_snapshot`), deprecated ones nobody
  removed, and columns named `amt2`.
* **Why it's hard:** the whole Olist schema fits in a ~2,600-token prompt. A
  real warehouse doesn't fit, and when the model sees the wrong candidate
  tables, it writes confident, valid, wrong SQL.
* **Build:** a searchable catalog of tables, columns, descriptions, owners and
  example questions (embeddings + keyword search); send the model the few
  relevant tables per question. Prefer curated, documented tables (a semantic
  layer or "gold" marts) over raw ones. Table owners maintain descriptions.
* **Know it works:** the eval set per domain; track "right tables retrieved"
  separately from "right answer", so a retrieval miss isn't mistaken for a model error.

### 2.3 What a metric means
* **Looks like:** "revenue" means gross merchandise value to one team, net of
  returns to another, and excludes taxes for finance. "Active customer" has
  three definitions.
* **Why it's hard:** the SQL can be perfect and the answer still wrong for the
  asker. This is the most common real failure, and the hardest to see.
* **Build:** the glossary (already here: 9 terms, 8 pitfalls) grows into owned,
  versioned metric definitions per domain, or reads from the company's
  semantic layer (dbt metrics, LookML, Cube). The answer states which
  definition it used. Ambiguous questions get a clarifying question (already
  built) instead of a guess.
* **Know it works:** eval questions for each definition; the clarify rate per
  domain in Grafana.

### 2.4 The warehouse's capacity and cost
* **Looks like:** a question scans 4 TB, costs real money on BigQuery or
  Snowflake, and slows dashboards everyone else depends on.
* **Why it's hard:** our cost gate uses Postgres's planner estimate. Each
  warehouse has its own estimate (bytes scanned, credits), and queries over
  big tables take minutes, not milliseconds.
* **Build:** a dry-run cost check per warehouse (bytes-scanned limit), a
  separate warehouse/queue for this tool with its own quota, partition filters
  required on big tables (e.g. a date range), result caching, and a job queue
  for long queries (submit, then get notified).
* **Know it works:** warehouse cost per question and per team, reported from
  the audit trail; queries refused by the cost check, visible on a dashboard.

### 2.5 Trust and correctness at scale
* **Looks like:** a wrong number ends up in a business review deck. People stop
  trusting the tool after one bad answer, or worse, keep trusting it.
* **Why it's hard:** at 50,000 questions a day, even 97% accuracy is 1,500
  wrong answers a day, and most are never reported.
* **Build:** always show the SQL and the tables used (built); thumbs-down
  evicts the cached answer (built); reviewed thumbs-down answers become eval
  questions; "verified" answers for common questions, marked by a domain
  owner; confidence signals (repairs needed, clarifications skipped); clear
  wording that results are a starting point for decisions above a threshold.
* **Know it works:** eval accuracy per domain over time (Grafana alert
  exists), negative-feedback rate per domain, time from report to fix.

### 2.6 Compliance, privacy and audit
* **Looks like:** questions themselves contain personal data ("orders for
  customer jane@…"), legal asks who saw a dataset last March, a data
  deletion request arrives.
* **Why it's hard:** an audit trail is also a store of personal data.
* **Build:** already here: PII redaction before storage, append-only audit,
  90-day retention with alerts. Next: retention set per data classification,
  audit export to the company's security tooling (SIEM), access reviews of
  who may use which domain, and data-deletion handling for the audit store.
* **Know it works:** the retention alerts (built), periodic access reviews,
  a documented answer to "who saw X" from the audit trail.

### 2.7 LLM cost, rate limits and vendor risk
* **Looks like:** the provider's tokens-per-minute cap hits during quarter
  close; a model update changes behavior; a vendor outage stops the tool.
* **Why it's hard:** cost per question is low ($0.00055 measured), so the
  risk is limits and changes, not the bill.
* **Build:** provider failover (built), a second provider with headroom,
  per-team budgets (the ledger already records each call), pin model versions
  and re-run the eval before any model change (the CI gate does this), and a
  cheaper model for easy questions only where the eval says it holds.
* **Know it works:** failover rate and spend in Grafana (built); eval run
  before and after every model change.

### 2.8 Ownership and operations
* **Looks like:** ten teams want their data added; nobody owns the glossary;
  questions about the tool land on one engineer.
* **Why it's hard:** an internal tool used by thousands is a product, with
  on-call, onboarding and roadmap, not a side project.
* **Build:** a domain onboarding checklist (tables, descriptions, glossary,
  eval questions, owner, permission model); on-call using the alerts and
  runbooks that already exist; usage and accuracy reports per domain.
* **Know it works:** a domain isn't launched until its eval set passes the gate.

## 3. What the current build already handles

| Concern | Built | Good up to |
|---|---|---|
| Throughput | Stateless API, 100 threads per instance, any instance serves any request | many instances behind a load balancer |
| Repeated questions | Redis answer cache, single-flight (100 identical → 1 LLM call), thumbs-down eviction | well past company scale |
| Database connections | Two small pools per instance, connection held only during SQL | instances × `DB_POOL_MAX` below the role limits (app role: 20) |
| Budget across instances | Shared spend ledger in Postgres | any number of instances |
| Abuse | Per-key rate limits and daily spend limits | fine; replace keys with SSO (stage 2) |
| Safety | SQL guard, read-only role, cost gate, timeouts, red-team eval | independent of scale |
| Visibility | Audit trail, Langfuse traces, Grafana on the audit DB, Prometheus service metrics, 14 alerts | tens of millions of audit rows (see triggers) |
| Retention | Daily batched prune, recorded and alerted | fine |

## 4. Stages

### Stage 0: demo / one team (now)
One host, Docker Compose, Postgres + Redis in containers, API keys. Fine for a
team of tens and for a portfolio demo.

### Stage 1: one department (hundreds of users)
* Managed Postgres (backups, point-in-time recovery) and managed Redis.
* 2 API instances behind the platform's load balancer; the UI as its own service.
* **SSO login (OIDC: Okta, Azure AD, AWS IAM Identity Center)** instead of API
  keys for people; keys stay for scripts. The audit trail then records real
  identities automatically.
* Ship logs to a log service (Loki, CloudWatch, Elasticsearch), joined to
  traces by trace id.
* Run `release.yml` with real staging and production.

### Stage 2: company-wide, one business unit (thousands of daily users)
The real work is here, and it's about data, not traffic:
* **Warehouse connector.** Replace the Postgres reader with Redshift,
  Snowflake, BigQuery or Athena. The guard is built on sqlglot, which parses
  those dialects: switch its dialect and review the function denylist for the
  warehouse's own functions. The cost gate becomes the warehouse's own estimate or a bytes-scanned limit.
* **Per-user data permissions.** Run each query *as the user* (OAuth token
  passthrough or role assumption) so warehouse permissions, row-level and
  column-level security apply. Filter the schema the model sees to what the
  user may read. This is the single biggest change from the demo.
* **Schema retrieval.** Index table and column descriptions, glossary terms
  and example questions; send the model only the relevant few tables per
  question (embeddings + keyword search). Measure it with the eval set:
  retrieval misses show up as accuracy drops.
* **Semantic cache.** Reuse answers for reworded questions ("2017 revenue" vs
  "total sales in 2017"), keyed per permission scope so it never serves
  data a user can't see.
* **PgBouncer** in front of Postgres once instances × pool size nears the
  role's connection limit.
* **Per-team budgets and cost reports** from the audit trail (cost is already
  recorded per question and user).
* **Feedback loop:** thumbs-down answers reviewed weekly and turned into
  eval questions; glossary owners per domain.

### Stage 3: many business units / very large
* One deployment per domain (separate data, glossary, eval set, budget),
  sharing the code and the platform.
* Audit tables partitioned by month (drop old partitions instead of
  deleting rows); a read replica for Grafana and history queries.
* Long-running questions through a queue (submit, then poll or get a
  notification) instead of holding an HTTP request.
* Several LLM providers or a self-hosted model behind the existing
  provider-neutral client, routed by cost, latency and rate-limit headroom.
* Multi-region only if users or data residency require it; an internal tool
  usually lives in one region.

## 5. Triggers: the signal that says "do the next step"

| Signal (where you see it) | Threshold | Action |
|---|---|---|
| `querycraft_db_pool_requests_waiting` > 0 (Prometheus alert) | sustained 2 min | raise `DB_POOL_MAX` or add an instance |
| instances × `DB_POOL_MAX` vs role connection limit | > 70% | PgBouncer, or raise the role limit |
| p95 of `/v1/ask` well above the LLM's own latency | sustained | more instances or `API_THREADS` (load test first) |
| Many 429s on `/v1/ask` from real users | daily | revisit per-key limits; move people to SSO with per-user limits |
| Cache hit rate (`querycraft_cache_events_total`) | low, yet the audit trail shows many near-duplicate questions | semantic cache |
| LLM spend (Grafana) | budget alerts firing | per-team budgets; cheaper model for easy questions, measured by the eval |
| Provider 429s / failovers (Grafana "primary model failing") | frequent | second provider, or a higher rate-limit tier |
| `audit.queries` row count | ~50M rows, or retention deletes slow | monthly partitions |
| Eval accuracy (Grafana) | drops as tables are added | schema retrieval, glossary work |
| A team needs data others mustn't see | first such request | per-user permissions (stage 2); don't fake it with prompts |

## 6. What we deliberately don't build now

| Not now | Why it's fine | Built when |
|---|---|---|
| Kubernetes | 1–2 containers; a managed platform or one VM is simpler and cheaper | many services or teams share a cluster |
| Multi-region, HA Redis | internal tool, one region; cache and audit already fail open | data residency or an availability SLO requires it |
| Message queue | questions finish in seconds | warehouse queries that take minutes |
| Microservices | one deployable is easier to reason about and to test | separate teams own separate parts |
| Per-user data permissions | the Olist data is public and anonymised; one role is honest here | first real, non-public dataset |
| Semantic cache | exact-match cache plus single-flight covers repeats; reworded questions cost $0.0005 | triggers above |

The guiding rule: **every component should earn its place with a measured
number**, the way the load test justified `API_THREADS` and the eval
justifies model choice.
