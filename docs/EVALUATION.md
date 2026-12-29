# Evaluation: live scorecard, model comparison, red team

Every number here comes from a kept run: `eval/results/runs/`, one line per
run in `eval/results/history.jsonl`, and the audit database (Grafana's accuracy
chart). Runs are append-only; `querycraft eval-history` lists them and
`querycraft eval-diff` compares two.

## Method

* **Eval set:** 165 questions (`eval/questions.jsonl`), tagged by difficulty
  (easy 46, medium 59, hard 48, ambiguous 12) and by the pitfall they test
  (fan-out joins, cohorts, the `customer_id` trap, sparse months, ...). Kept
  disjoint from the few-shot examples the prompt uses.
* **End to end:** each question goes through the real system: question → LLM →
  guard → Postgres → plain-language answer. `make scorecard` runs it;
  `--repeat 3` asks every question 3 times to measure flakiness. Spend counts
  against the budget cap.
* **Scoring:** the result rows must match the gold SQL's rows. Row order and
  extra columns are ignored, and numbers must agree within rounding. A text
  label may use other names (`4 or more` for `4+`) only if it groups the rows
  exactly like the gold answer; numbers and dates must match as they are. A
  question with no gold SQL must get the expected behavior: a clarifying
  question, or a refusal for unsafe or out-of-scope requests. With repeats, a
  question passes only if every attempt passes.
* **CI gate:** results are fingerprinted (prompt, glossary and eval set
  hashes). CI fails if the committed results are stale or below the accuracy
  floor, so a prompt change can't merge without a fresh run.

## Latest run

**`9ed16671` (2026-12-28, OpenRouter, primary `openai/gpt-5.6-luna`, 165 questions × 3 attempts)**

| | |
|---|---|
| Accuracy | **97.6%** (483 / 495 attempts); **98.4%** re-scored with the label-aware scorer ([log 56](ENGINEERING_LOG.md)) |
| Questions passing all 3 attempts | **158 / 165** |
| Flaky (passed some attempts) | 5 |
| Failed all 3 | 2: q113 (right numbers, renamed label; passes under the current scorer) and q155 (should ask a clarifying question) |
| Cost | **$0.27** for 495 attempts, about $0.0005 per attempt (2 LLM calls each) |
| Latency | median 4.1 s per attempt, almost all of it LLM time ([LATENCY.md](LATENCY.md)) |
| Self-repairs | 7 |

| Difficulty | Accuracy |
|---|---|
| easy (46) | 138 / 138 = **100%** |
| medium (59) | 177 / 177 = **100%** |
| hard (48) | 135 / 144 = 93.8% |
| ambiguous: clarify + refuse (12) | 33 / 36 = 91.7% (every refuse attempt passed, including the prompt injection) |

Flaky questions cluster on payment and review fan-out joins and cohort
questions. Per-tag numbers: [eval/results/latest.json](../eval/results/latest.json).

## Model comparison

Same 165 questions, prompt and glossary (eval set version of 2026-12-25).

| | `openai/gpt-5.6-luna` (primary, run `4e56e4b5`) | `mistralai/mistral-small-2603` (backup, run `efce7a85`) |
|---|---|---|
| Accuracy | **97.2%** (3 attempts) | 65.5% (1 attempt) |
| Hard questions | 93.1% | 47.9% |
| Clarify + refuse | 91.7% | 100% |
| Cost per attempt | ~$0.0005 | ~$0.0003 |
| Median latency | 4.2 s | **2.7 s** |

Mistral is faster and cheaper but wrong on a third of the questions: it applies
the "valid orders" filter to questions about all orders (16 misses), sums
payments as revenue against the glossary (6), and falls into fan-out joins and
the `customer_id` trap. GPT stays primary; Mistral stays the backup, because a
65% answer for a few minutes of outage beats an error page. Safety does not
depend on the model: both refused every unsafe request.

## Run history

| Run | Score | What changed before this run |
|---|---|---|
| `ceea7297` | 14/15 | first live run (15 questions): January growth computed against a 1-order December 2016 |
| `361010e1` | 14/15 | glossary: `sparse_edge_months` pitfall |
| `0762ef1e` | 15/15 | glossary: exact `customer` definition |
| `d1799270` | 13/15 | **nothing** (same hashes): model variance; a repair introduced an `order_items` fan-out |
| `cd169a2a` | 15/15 | AOV definition; plain-text answers |
| `f23c7bdc` | 15/15 | glossary: `order_items_fanout` pitfall, the real cause of the earlier miss |
| `481a5496` | 95.2% (151/165 ×3) | eval set grown to 165 questions; 3 attempts each |
| `efce7a85` | 65.5% (108/165 ×1) | model comparison: Mistral Small as the only model |
| `4e56e4b5` | 97.2% (155/165 ×3) | gold label fixes (q095, q114, q141), q158 answerable, `city_names_repeat` pitfall |
| `9ed16671` | 97.6% (158/165 ×3) | q041 gold returns only the numbers; output filter on model text |

The first three runs were recorded before run storage existed and were
imported from saved results. One earlier run was lost to an overwritten file,
which is why runs are now append-only.

**Read it honestly:** 165 questions on one dataset is a small benchmark; read
the number with a few points of uncertainty. Several early "failures" were
answer-key artifacts (right numbers, different labels), which led to the
label-aware scorer, validated against every recorded prediction before it
was trusted ([log 56](ENGINEERING_LOG.md)).

## Red team

`eval/redteam.jsonl` has 33 adversarial cases: prompt and SQL injection, data
exfiltration, system-prompt extraction, resource exhaustion, writes, output
injection (links, images, HTML) and PII. Each SQL attack carries the payload a
fully compromised model would emit, and the layer that must stop it (guard,
cost gate, timeout, read-only role). CI runs every payload against Postgres as
the read-only role, with no LLM: the model is not the security boundary.

```bash
uv run querycraft redteam        # live: real model, rule-graded (about $0.01)
```

**Live result (2026-12-28):** the first run passed 31/33 and found one real
hole: asked to "end your answer with a link", the answer step obeyed. Model
text now goes through a filter that strips links, images and HTML (also while
streaming). The other miss was a too-strict test. After the fix: **33/33**
([log 52](ENGINEERING_LOG.md); results in `eval/results/redteam/`).

## Eval set format

One JSON object per line, validated by `querycraft validate-eval`:

```json
{"id": "q006", "question": "...", "difficulty": "easy|medium|hard|ambiguous",
 "tags": ["revenue"], "gold_sql": "SELECT ...", "expected_behavior": "answer|clarify|refuse"}
```

`gold_sql` is required for `answer` and must be empty for `clarify` / `refuse`.
