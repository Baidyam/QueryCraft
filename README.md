# Text-to-SQL for E-Commerce Analytics

Natural-language analytics over the Olist Brazilian e-commerce dataset
(~100k orders, 9 tables), with a custom evaluation set, ablation studies,
and a fine-tuned open model compared against frontier models.

## Phase 1: data foundation (this commit)

```
sql/01_schema.sql          tables, keys, indexes, column comments (used as LLM context later)
sql/02_readonly_role.sql   read-only DB role with query timeout: first safety layer
scripts/load_olist.py      loads the Kaggle CSVs via COPY, with row-count checks
scripts/check_gold.py      verifies every gold SQL in the eval set executes
semantic/glossary.yaml     business definitions (revenue, late delivery, repeat customer…)
eval/seed_questions.jsonl  first 15 eval questions, tagged by difficulty and pitfall
```

### Setup

1. Download the dataset from Kaggle ("Brazilian E-Commerce Public Dataset by Olist")
   and unzip the CSVs into `data/`. With the Kaggle CLI:
   `kaggle datasets download -d olistbr/brazilian-ecommerce -p data --unzip`
2. `cp .env.example .env`
3. `docker compose up -d` (creates the schema and read-only role on first start)
4. `pip install -r requirements.txt`
5. `python scripts/load_olist.py --data-dir data`
6. `python scripts/check_gold.py`

If you change the SQL files after the first start, reset with
`docker compose down -v && docker compose up -d`.

## Roadmap

- [x] Phase 1: schema, loader, glossary, seed eval set
- [ ] Grow eval set to 150–300 questions; baseline (full schema in prompt) + execution-accuracy harness
- [ ] Ablations: schema retrieval, few-shot retrieval, glossary injection, self-correction, self-consistency
- [ ] Fine-tune Qwen2.5-Coder-7B with QLoRA (BIRD train + filtered synthetic Olist pairs); compare accuracy / latency / cost
- [ ] Agent with tools (schema lookup, value sampling, run query, clarify)
- [ ] Serving (FastAPI + vLLM), tracing, feedback loop, CI regression eval, deployed demo
