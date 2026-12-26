.PHONY: help install up down reset-db load load-sample check-gold lint format typecheck test test-integration loadtest test-db-down ask ci sample scorecard migrate observability-up observability-down retention serve ui api-up api-down

# `uv run` when uv is installed; otherwise the project's .venv (created by
# `uv sync` or `python -m venv .venv && .venv/bin/pip install -e .[dev]`).
# (`env PATH=...` rather than `export PATH`: macOS's make 3.81 looks commands
# up on the original PATH.)
RUN := $(shell command -v uv >/dev/null 2>&1 && echo "uv run" || echo 'env PATH="$(CURDIR)/.venv/bin:$$PATH"')

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-18s %s\n", $$1, $$2}'

install:  ## Install dependencies and git hooks
	uv sync
	$(RUN) pre-commit install

up:  ## Start Postgres (creates schema + read-only role on first start)
	docker compose up -d --wait db

down:  ## Stop Postgres (data is kept)
	docker compose down

reset-db:  ## Wipe the database volume and re-run the init scripts
	docker compose down -v
	docker compose up -d --wait db

load:  ## Load the full Kaggle dataset from data/olist
	$(RUN) querycraft load --data-dir data/olist

load-sample:  ## Load the small CI sample
	$(RUN) querycraft load --data-dir tests/fixtures/olist_sample

check-gold:  ## Verify every gold SQL runs as the read-only role
	$(RUN) querycraft check-gold

lint:  ## Lint and check formatting
	$(RUN) ruff check .
	$(RUN) ruff format --check .

format:  ## Auto-fix lint issues and format
	$(RUN) ruff check --fix .
	$(RUN) ruff format .

typecheck:  ## Static type check
	$(RUN) mypy

scorecard:  ## Run the eval set live, score it and keep the run (spends ~$0.01)
	$(RUN) querycraft eval

migrate:  ## Create/upgrade the audit database, roles and tables
	$(RUN) querycraft db migrate

OBS = docker compose -f docker-compose.yml -f serving/compose.yaml -f observability/compose.yaml

retention:  ## Apply audit retention once (dry run: make retention ARGS=--dry-run)
	$(RUN) querycraft audit-prune $(ARGS)

observability-up:  ## Start Grafana + Prometheus (dashboards, alerts, live API metrics)
	$(OBS) up -d --wait grafana prometheus

observability-down:  ## Stop Grafana and Prometheus
	$(OBS) stop grafana prometheus

serve:  ## Run the HTTP API locally (http://127.0.0.1:8000/docs)
	$(RUN) querycraft serve

ui:  ## Run the Streamlit UI locally against the API (http://localhost:8501)
	$(RUN) streamlit run src/querycraft/ui/streamlit_app.py

api-up:  ## Build and start the API, Redis and the Streamlit UI in containers
	GIT_SHA=$$(git rev-parse --short=12 HEAD) docker compose -f docker-compose.yml -f serving/compose.yaml up -d --build --wait api ui

api-down:  ## Stop the API, Redis and UI containers
	docker compose -f docker-compose.yml -f serving/compose.yaml stop ui api redis

test:  ## Unit tests (no database needed)
	$(RUN) pytest -m "not integration"

TEST_DB_ENV = TEST_ADMIN_DATABASE_URL=postgresql://admin:test-admin-pw@localhost:55432/olist \
              TEST_READER_DATABASE_URL=postgresql://text2sql_reader:test-reader-pw@localhost:55432/olist \
              TEST_REDIS_URL=redis://localhost:56379/0

test-integration:  ## Integration tests on a throwaway database (never touches `db`)
	docker compose --profile test up -d --wait db-test redis-test
	$(TEST_DB_ENV) $(RUN) pytest -m integration

loadtest:  ## Load test on the throwaway DB + Redis, LLM simulated ($0): make loadtest ARGS="--users 50"
	docker compose --profile test up -d --wait db-test redis-test
	$(TEST_DB_ENV) $(RUN) python scripts/loadtest.py $(ARGS)

test-db-down:  ## Remove the throwaway test database and Redis
	docker compose --profile test rm -sf db-test redis-test

ask:  ## Ask a question: make ask Q="What is the average order value?"
	$(RUN) querycraft ask "$(Q)"

ci: lint typecheck test  ## Run the same checks as CI's first job
	$(RUN) querycraft validate-eval

sample:  ## Rebuild the CI sample from data/olist
	$(RUN) python scripts/make_sample.py --src data/olist --out tests/fixtures/olist_sample
