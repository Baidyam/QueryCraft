.PHONY: help install up down reset-db load load-sample check-gold lint format typecheck test test-integration loadtest test-db-down ask ci sample scorecard migrate observability-up observability-down retention serve ui api-up api-down

help:  ## Show this help
	@grep -E '^[a-zA-Z_-]+:.*## ' $(MAKEFILE_LIST) | awk 'BEGIN {FS = ":.*## "}; {printf "  %-18s %s\n", $$1, $$2}'

install:  ## Install dependencies and git hooks
	uv sync
	uv run pre-commit install

up:  ## Start Postgres (creates schema + read-only role on first start)
	docker compose up -d --wait db

down:  ## Stop Postgres (data is kept)
	docker compose down

reset-db:  ## Wipe the database volume and re-run the init scripts
	docker compose down -v
	docker compose up -d --wait db

load:  ## Load the full Kaggle dataset from data/olist
	uv run querycraft load --data-dir data/olist

load-sample:  ## Load the small CI sample
	uv run querycraft load --data-dir tests/fixtures/olist_sample

check-gold:  ## Verify every gold SQL runs as the read-only role
	uv run querycraft check-gold

lint:  ## Lint and check formatting
	uv run ruff check .
	uv run ruff format --check .

format:  ## Auto-fix lint issues and format
	uv run ruff check --fix .
	uv run ruff format .

typecheck:  ## Static type check
	uv run mypy

scorecard:  ## Run the eval set live, score it and keep the run (spends ~$0.01)
	uv run querycraft eval

migrate:  ## Create/upgrade the audit database, roles and tables
	uv run querycraft db migrate

OBS = docker compose -f docker-compose.yml -f serving/compose.yaml -f observability/compose.yaml

retention:  ## Apply audit retention once (dry run: make retention ARGS=--dry-run)
	uv run querycraft audit-prune $(ARGS)

observability-up:  ## Start Grafana + Prometheus (dashboards, alerts, live API metrics)
	$(OBS) up -d --wait grafana prometheus

observability-down:  ## Stop Grafana and Prometheus
	$(OBS) stop grafana prometheus

serve:  ## Run the HTTP API locally (http://127.0.0.1:8000/docs)
	uv run querycraft serve

ui:  ## Run the Streamlit UI locally against the API (http://localhost:8501)
	uv run streamlit run src/querycraft/ui/streamlit_app.py

api-up:  ## Build and start the API, Redis and the Streamlit UI in containers
	GIT_SHA=$$(git rev-parse --short=12 HEAD) docker compose -f docker-compose.yml -f serving/compose.yaml up -d --build --wait api ui

api-down:  ## Stop the API, Redis and UI containers
	docker compose -f docker-compose.yml -f serving/compose.yaml stop ui api redis

test:  ## Unit tests (no database needed)
	uv run pytest -m "not integration"

TEST_DB_ENV = TEST_ADMIN_DATABASE_URL=postgresql://admin:test-admin-pw@localhost:55432/olist \
              TEST_READER_DATABASE_URL=postgresql://text2sql_reader:test-reader-pw@localhost:55432/olist \
              TEST_REDIS_URL=redis://localhost:56379/0

test-integration:  ## Integration tests on a throwaway database (never touches `db`)
	docker compose --profile test up -d --wait db-test redis-test
	$(TEST_DB_ENV) uv run pytest -m integration

loadtest:  ## Load test on the throwaway DB + Redis, LLM simulated ($0): make loadtest ARGS="--users 50"
	docker compose --profile test up -d --wait db-test redis-test
	$(TEST_DB_ENV) uv run python scripts/loadtest.py $(ARGS)

test-db-down:  ## Remove the throwaway test database and Redis
	docker compose --profile test rm -sf db-test redis-test

ask:  ## Ask a question: make ask Q="What is the average order value?"
	uv run querycraft ask "$(Q)"

ci: lint typecheck test  ## Run the same checks as CI's first job
	uv run querycraft validate-eval

sample:  ## Rebuild the CI sample from data/olist
	uv run python scripts/make_sample.py --src data/olist --out tests/fixtures/olist_sample
