# VoltGrid BI assistant. `make help` lists the targets.
# Settings come from .env (copy .env.example); BACKEND=postgres is the default.

# Load .env into every command when it exists (uv's --env-file fails on a missing file).
ENV_FILE := $(if $(wildcard .env),--env-file .env,)
RUN := uv run $(ENV_FILE)

.PHONY: help setup db seed workload run test test-bq eval lint stats

help:
	@echo "setup     install dependencies, create .env from .env.example"
	@echo "db        start Postgres in Docker (waits until healthy)"
	@echo "seed      load synthetic data into BACKEND (postgres | bigquery)"
	@echo "workload  run good and bad queries to fill the job history"
	@echo "run       start the ADK web UI on http://localhost:8000"
	@echo "test      offline tests (Postgres tests skip if it is not running)"
	@echo "test-bq   BigQuery integration tests (real credentials, bills a little)"
	@echo "eval      adk eval on evals/evalset.json (needs GOOGLE_API_KEY)"
	@echo "lint      ruff check, ruff format --check, mypy"
	@echo "stats     summary of logs/requests.jsonl and logs/audit.jsonl"

setup:
	uv sync
	@test -f .env || (cp .env.example .env && echo "Created .env: add GOOGLE_API_KEY")

db:
	docker compose up -d --wait db

seed:
	$(RUN) python data/seed.py

workload:
	$(RUN) python data/workload.py

run:
	$(RUN) adk web src/bi_assistant

test:
	$(RUN) pytest

test-bq:
	$(RUN) pytest -m bigquery

eval:
	$(RUN) --group eval adk eval src/bi_assistant evals/evalset.json --print_detailed_results

lint:
	uv run ruff check src tests data
	uv run ruff format --check src tests data
	uv run mypy

stats:
	$(RUN) python -c "from bi_assistant.observability import main; main()"
