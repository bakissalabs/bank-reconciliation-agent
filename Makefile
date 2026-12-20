.PHONY: setup check lint types test db data verify-data measure measure-check bench bench-check \
	web web-check load api up tracing

UV := uv run --locked
NPM := npm --prefix web

setup:
	uv sync --locked
	$(NPM) ci

## check: everything a pull request must pass; models are replayed, never called
check: lint types verify-data measure-check bench-check web-check test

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

## measure: score the rules and rewrite reports/rules.md
measure:
	$(UV) reconcile measure

measure-check:
	$(UV) reconcile measure --check

## bench: rewrite reports/llm.md from the recorded answers in replays/ (no model, no key)
bench:
	$(UV) reconcile bench

bench-check:
	$(UV) reconcile bench --check

## web: build the review front into web/dist, served by the API
web:
	$(NPM) ci
	$(NPM) run build

web-check:
	$(NPM) ci
	$(NPM) run lint
	$(NPM) run build

load: db
	$(UV) reconcile load

api: load web
	$(UV) uvicorn reconciliation.api:app --reload

## up: the API, the review front and Postgres in Docker, on http://127.0.0.1:8000
up:
	docker compose up -d --build --wait
	docker compose exec api /app/.venv/bin/reconcile load

## tracing: self-hosted Langfuse on http://127.0.0.1:3000 (left running)
tracing:
	docker compose --profile tracing up -d --wait langfuse-web langfuse-worker
