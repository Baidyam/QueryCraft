# Latency: where a question's 4 seconds go, and streaming answers

A typical answered question took about **4 seconds** before the user saw
anything. This page is the full story: how we found where the time goes, what
the options were, why we streamed instead of making the model faster, how
streaming works, what went wrong while building it, and how to measure it.
The short version is in the [engineering log, entry 57](ENGINEERING_LOG.md).

## 1. The question

"The UI feels slow" isn't something you can fix. You need a breakdown: which step
takes the time, on real traffic, and how much it varies. Guessing is
expensive here, because the obvious guesses point at different fixes:

| Guess | Fix it would lead to |
|---|---|
| "Postgres is slow" | indexes, a bigger database, caching results |
| "The model is slow" | a faster model, lower reasoning effort, shorter prompts |
| "Our own code is slow" | profiling Python, connection pools |
| "It's the network" | moving closer to the provider |

## 2. How we measured it (no new tooling needed)

The engine already timed every step of every question and saved the timings
in the audit trail (`audit.queries.timings`, a JSON column), as part of the
rule that every question is stored. The timer wraps each step in `pipeline.py` (`self._timing(result, name, t)`):

| Key | What it covers |
|---|---|
| `llm_generate` | LLM call 1: the model reads the question, schema and glossary and drafts SQL (structured JSON output) |
| `db` | the guard check, the cost check (`EXPLAIN`) and running the query as the read-only role |
| `llm_explain` | LLM call 2: the model turns the rows into 1–3 plain sentences |
| `total` | the whole `ask()`, end to end |

So finding where the time goes was one SQL query over questions we had already
answered: the eval runs, the red-team runs and manual use. To compare like
with like, it keeps only questions that:

* were **answered** (clarify and refuse stop after call 1, so they are faster and would skew the numbers),
* were **not cache hits** (a hit takes milliseconds and skips everything),
* needed **no SQL repair** (a repair adds a whole second `llm_generate` call; repairs are rare and are their own problem).

```sql
WITH a AS (
  SELECT (timings->>'total')::float        AS total,
         (timings->>'llm_generate')::float AS generate,
         (timings->>'db')::float           AS db,
         (timings->>'llm_explain')::float  AS explain
  FROM audit.queries q
  WHERE status = 'answered'
    AND timings ? 'llm_generate' AND timings ? 'llm_explain'
    AND NOT COALESCE((timings->>'cache_hit')::float = 1, false)
    AND (SELECT count(*) FROM audit.sql_attempts s WHERE s.query_id = q.id) = 1
)
SELECT count(*),
       percentile_cont(ARRAY[0.5, 0.9]) WITHIN GROUP (ORDER BY total),
       percentile_cont(ARRAY[0.5, 0.9]) WITHIN GROUP (ORDER BY generate),
       percentile_cont(ARRAY[0.5, 0.9]) WITHIN GROUP (ORDER BY db),
       percentile_cont(ARRAY[0.5, 0.9]) WITHIN GROUP (ORDER BY explain),
       percentile_cont(0.5)             WITHIN GROUP (ORDER BY generate / total)
FROM a;
```

## 3. What it showed

**1,562 questions**, default model (`openai/gpt-5.6-luna` via OpenRouter):

| Step | Median | p90 | Share of the median total |
|---|---:|---:|---:|
| LLM call 1: write the SQL | **3,035 ms** | 5,830 ms | **75%** |
| Database: guard, cost check, query | 72 ms | 173 ms | 2% |
| LLM call 2: explain the rows | 864 ms | 2,074 ms | 21% |
| Everything else (our code, audit row) | 13 ms | – | <1% |
| **Total** | **4,054 ms** | **7,622 ms** | |

What it means:

1. **The database is not the problem.** 72 ms median. Indexes or a bigger
   Postgres would save at most 2%.
2. **Our own code is not the problem.** 13 ms of overhead.
3. **Writing the SQL is three-quarters of the wait.** That call is the
   *quality* step: it reasons over the schema, the glossary's business
   definitions and the join traps. It's also what the eval set measures
   (97.6%).
4. **The table is ready long before the answer is.** The rows exist after
   `generate + db`, median **3.1 s**, but the user saw nothing until the
   explanation was done at 4.05 s. Every user waited for the slowest step
   to finish, even though the data they asked for was already there.

## 4. Options we considered

| Option | Effect on wait | Cost / risk | Decision |
|---|---|---|---|
| Faster or smaller model for call 1 | real time saved | accuracy risk on the step that matters; needs a paid 3-pass eval | not now |
| Lower reasoning effort on call 1 | real time saved, maybe 30–50% of call 1 | same accuracy risk; needs a paid eval to prove it holds | a good **next** step, measured separately |
| Answer cache | 0 ms for repeats | already built (Redis, single-flight); does nothing for new questions | done earlier |
| Run call 2 in parallel with something | nothing to run in parallel: call 2 needs the rows, the rows need call 1 | – | not possible |
| Skip call 2 (`explain: false`) | −0.9 s | the user loses the plain-language answer | already an API option |
| **Stream: show progress, then the table, then the answer as it's written** | total unchanged; **perceived** wait drops sharply | no accuracy risk, no extra model calls, ~no extra cost | **chosen** |

Streaming doesn't make the work faster. It changes **when the user sees
each part**: something within a fraction of a second, the data at ~3.1 s,
the answer being written from about then on, instead of a blank screen for
4 s and then everything at once. This is the standard approach for LLM
products, because it fixes how slow the product feels without touching
answer quality. A faster model is a separate trade-off and needs its own
paid eval to prove it.

## 5. What we built

```
UI (Streamlit)          API (FastAPI)                 Engine (pipeline.py)         LLM client (llm.py)
──────────────          ─────────────                 ───────────────────          ───────────────────
POST /v1/ask/stream ──> auth, validation, limits
                        (normal 401/422/429 errors)
                        worker thread ───────────────> ask(on_event=...)
  "Writing the SQL…" <── event: status  <──────────── status drafting_sql
                                                      LLM call 1 (not streamed:
                                                       structured JSON, all or nothing)
  "Running it…"      <── event: status  <──────────── status running_sql
  table appears      <── event: result  <──────────── rows ready (~3.1 s)
  "Writing answer…"  <── event: status  <──────────── status explaining
  text types in      <── event: answer_delta <─────── SafeStream <── explain_stream() <── stream=True,
                                                                                      include_usage
  final render       <── event: done (full /v1/ask response)
```

### Engine: progress events (`pipeline.py`)

`QueryEngine.ask(..., on_event=callback)` calls back at each step:

| Event | When | Data |
|---|---|---|
| `status` | before each step | `drafting_sql`, `repairing_sql`, `running_sql`, `explaining` (the API adds `waiting` for single-flight) |
| `result` | the SQL ran | sql, columns, rows, row_count, truncated, assumptions |
| `answer_delta` | more answer text is safe to show | text |
| `answer_restart` | the model failed mid-answer and the backup starts over | – |

Design rules:

* **A listener can never break an answer.** `_Emitter` catches and logs
  anything the callback raises. A disconnected client must not fail a
  question that is already paid for.
* **No listener, no streaming.** The CLI, the eval and `/v1/ask` call the
  model exactly as before.
* **Generators that can't stream still work.** If the generator has no
  `explain_stream`, the whole answer is sent as one `answer_delta`. Tests'
  fakes, the load-test simulator and any future provider keep working.
* **The stored answer doesn't change.** It is still `sanitize(full text)`.
  The streamed pieces are only for display, and the final `done` event
  replaces them.
* **Two new timings are saved**: `result_ready` (ms until the table existed)
  and `answer_first_text` (ms until the first answer text). Both are in every
  audit row, streamed or not, so the before/after can be measured from the
  audit trail with the same kind of query as section 2.

### LLM client: a streamed call 2 (`llm.py`)

* `explain_stream()` sends the same prompt as `explain()` with `stream=True`
  and `stream_options={"include_usage": true}`, so the provider reports token
  usage in the last chunk.
* **Spend is always recorded.** If a provider streams without usage, tokens
  are estimated (about 4 characters per token) and a warning is logged,
  instead of the call being recorded as free. If the stream breaks part-way,
  the partial output is still recorded in the spend ledger: those tokens were
  generated and are billed.
* **Failover still works mid-stream.** A model that fails after it started
  writing triggers `on_restart()`, the UI clears the partial text, and the
  backup model starts again. A dropped connection during the stream comes up
  as a raw `httpx2` error, not an `openai` one, so it is caught explicitly and
  treated like any connection failure.
* **Call 1 is not streamed.** It returns strict JSON (intent, SQL,
  assumptions) that is only usable once complete, and its SQL must pass the
  guard before anything runs. Showing half-written SQL would add risk and
  give the user nothing useful.

### Safety: streaming without leaking links (`output_filter.py`)

Every answer goes through the output filter, which removes links, images and
HTML (red-team finding, entry 52). Streaming adds a new way around it: a link
can arrive split across pieces, `http://exa` + `mple.com`, or
`See [the ` + `report](http://…)`. A filter that checks each piece on its
own lets both through.

`SafeStream` filters **all the text received so far** and sends only the
part that can't change any more: it holds back the last unfinished word, any
`[` or `![` that might still turn into a link, and any `<` that might be a
tag. Already-shown text is never rewritten. The tests check this against the
red-team grader under 1,000 random splittings of five attack strings: nothing
unsafe is ever visible mid-stream, and the final text always equals
`sanitize()` of the full answer.

### API: `POST /v1/ask/stream` (`api/app.py`)

* **Server-sent events (SSE).** One-way, plain HTTP, works through proxies,
  and browsers and `httpx` read it easily. WebSockets would add two-way
  connection state the API doesn't need.
* **Same flow as `/v1/ask`.** The cache, single-flight, engine and cache-write
  code was moved into one function, `_serve()`, that both endpoints call, so
  they can't drift apart. A cache hit streams as a single `done` event.
* **Failures before the stream are ordinary HTTP errors.** Authentication,
  question validation, the rate limit and the daily budget are all checked
  before the stream opens, so clients get the same 401/422/429/503 as
  `/v1/ask`. Failures during the answer (provider down, database busy) come
  as an `error` event with the status code `/v1/ask` would have returned.
* **The work runs in its own thread and finishes even if the client leaves.**
  By the time the client could disconnect, the model call is already paid
  for. Finishing keeps the audit row (every question is stored) and the cache
  entry (the next person gets it free). Remaining events are dropped.
* **Load shedding.** Stream workers run outside the request thread pool, so
  they get their own cap (`API_THREADS`). Past it, the API answers 503 with
  `Retry-After` instead of piling up threads.
* **Proxy-safe.** `X-Accel-Buffering: no` stops nginx-style proxies from
  buffering the events into one late burst; a `: keepalive` comment every 15 s
  keeps idle connections open.

### UI (`ui/client.py`, `ui/streamlit_app.py`)

`QueryCraftClient.ask_stream()` parses the events. It raises the same friendly
errors as `ask()`, and falls back to `/v1/ask` against an older API that has
no stream endpoint (HTTP 404). The chat shows a status line that changes per
step, the table as soon as `result` arrives, the answer typing in with a
cursor, and on `done` the normal full rendering (chart, table, SQL, feedback).

## 6. Problems found while building it

| Problem | How it showed up | Fix |
|---|---|---|
| SafeStream showed a half-link: `See [the ` | a fuzz test splitting attack strings at random points | hold back text from any unsettled `[`; re-check the shortened text until the cut point stops moving |
| A broken stream raised an exception "from itself" | review of the error-mapping helper | `_provider_error()` returns `None` for errors it doesn't map, and the caller re-raises the original |
| A dropped connection mid-stream bypassed failover | the openai SDK is built on `httpx2`, not `httpx`, so `except httpx.HTTPError` would never match | catch `httpx2.HTTPError` and map it to "provider unavailable"; covered by a test |
| The first refactor of `/v1/ask` corrupted the file | text inserted before slicing by old offsets | restored the untouched file from git and redid the edit in the right order; the full API test suite passed unchanged afterwards |
| The UI smoke test stopped answering | it mocked `ask()`, which the UI no longer calls | it now mocks `ask_stream()` with a realistic event sequence, failover restart included |

## 7. How to measure it

* **Prometheus:** `querycraft_time_to_content_seconds{endpoint="ask"|"stream"}`
  is a histogram of the time until the user has something to read: the whole
  answer on `/v1/ask`, the first table, answer text or final response on
  `/v1/ask/stream`. The p50 by endpoint is the before/after:

  ```promql
  histogram_quantile(0.5, sum by (le, endpoint) (rate(querycraft_time_to_content_seconds_bucket[1h])))
  ```

* **Audit trail:** `timings.result_ready` and `timings.answer_first_text`
  sit next to `total` on every new question. Section 2's query with
  `(timings->>'result_ready')::float` gives the table-ready time on real
  traffic.

## 8. Expected result (from the 1,562-question breakdown; checked live in section 9)

| What the user sees | Before (`/v1/ask`) | With streaming |
|---|---|---|
| First sign of life | 4.05 s (everything at once) | right away (status line) |
| The data (table) | 4.05 s | **~3.1 s** (median `generate + db`) |
| Answer starts | 4.05 s | ~3.1 s + the model's first-token time |
| Answer complete | 4.05 s | ~4.05 s (unchanged: the same work) |

## 9. Measured live (3 real questions, $0.0015)

Run on 2026-12-28 through `POST /v1/ask/stream` against the real model
(`openai/gpt-5.6-luna`), timed in the client, i.e. what a user would see:

| Question | Status | Progress shown | Table shown | Answer starts | Done | Cost |
|---|---|---:|---:|---:|---:|---:|
| Average review score by month in 2018 | answered (8 rows) | 0.01 s | **2.95 s** | 3.46 s | 3.94 s | $0.00046 |
| How many orders were delivered late in total? | answered (6,534) | 0.01 s | **1.43 s** | 1.92 s | 2.05 s | $0.00021 |
| Which 5 states had the most delivered orders in 2017? | clarify | 0.02 s | – | – | 2.91 s | $0.00084 |

What it confirms:

* **Progress appears at once** (13–18 ms) instead of after 2–4 s of nothing.
* **The table arrives at `generate + db`**, about 1 s before the answer is
  complete. The audit rows agree with the client: `result_ready` 2,935 ms and
  1,416 ms, against totals of 3,914 ms and 2,030 ms.
* **The answer starts about 0.5 s after the table** (the model's first-token
  time on the explain call) and then types in.
* **Spend was recorded exactly:** OpenRouter sent token usage in the last
  chunk of both streamed calls; the server logged no "tokens estimated"
  warning, and the audit trail has all 5 calls with real token counts.
* The third question got a **clarifying question** rather than SQL ("delivered
  orders in 2017" can mean ordered or delivered in 2017). That is the designed
  behaviour: it finishes after call 1, so streaming has no table to show, and
  the clarifying question arrives in the `done` event.

## 10. What's next

* **Lower reasoning effort on call 1**, measured with a paid 3-pass eval run:
  the only change that shortens the real wait, as long as accuracy holds.
* Stream the table progressively for very large results (today the result is
  capped at `QUERY_MAX_ROWS`, so one event is fine).
