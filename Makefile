.PHONY: setup check lint types test db data verify-data measure measure-check load api up

UV := uv run --locked

setup:
	uv sync --locked

## check: everything a pull request must pass
check: lint types verify-data measure-check test

lint:
	$(UV) ruff check .
	$(UV) ruff format --check .

types:
	$(UV) pyright

## db: start Postgres in Docker (left running)
db:
	docker compose up -d --wait db

test: db
	$(UV) pytest

## data: regenerate the synthetic dataset
data:
	$(UV) reconcile generate

verify-data:
	$(UV) reconcile verify

## measure: score the rules and rewrite reports/
measure:
	$(UV) reconcile measure

measure-check:
	$(UV) reconcile measure --check

load: db
	$(UV) reconcile load

api: load
	$(UV) uvicorn reconciliation.api:app --reload

## up: the API and Postgres in Docker, on http://127.0.0.1:8000
up:
	docker compose up -d --build --wait
	docker compose exec api /app/.venv/bin/reconcile load
