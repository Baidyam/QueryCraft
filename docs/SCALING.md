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

## 2. What the current build already handles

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

## 3. Stages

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

## 4. Triggers: the signal that says "do the next step"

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

## 5. What we deliberately don't build now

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
