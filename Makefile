SHELL := /bin/bash
PYTHON := $(shell if [ -x .venv/bin/python ]; then echo .venv/bin/python; else echo /usr/bin/python3.12; fi)
PYTEST := $(shell if [ -x .venv/bin/pytest ]; then echo .venv/bin/pytest; else echo pytest; fi)
RUFF := $(shell if [ -x .venv/bin/ruff ]; then echo .venv/bin/ruff; else echo ruff; fi)
MYPY := $(shell if [ -x .venv/bin/mypy ]; then echo .venv/bin/mypy; else echo mypy; fi)

DB_CONTAINER := neton-geo-postgres
POSTGRES_USER ?= neton
POSTGRES_DB ?= neton_geo
POSTGRES_PORT ?= 5434
NETON_TEST_DSN ?= postgresql://$(POSTGRES_USER):neton_local_dev@127.0.0.1:$(POSTGRES_PORT)/$(POSTGRES_DB)

.PHONY: help up down db-logs migrate lint typecheck test-phase0

help:
	@echo "Neton Phase 0 targets:"
	@echo "  up          Start isolated pgvector/pg16 container (port $(POSTGRES_PORT))"
	@echo "  down        Stop neton-geo compose services (preserves volume)"
	@echo "  migrate     Apply db/migrations/0001_neton_core.sql inside container"
	@echo "  lint        Run ruff lint & format check"
	@echo "  typecheck   Run mypy on contracts/ and lake/"
	@echo "  test-phase0 Run Phase 0 test suite against real Postgres"

up:
	docker compose --profile core up -d postgres
	@until docker exec $(DB_CONTAINER) pg_isready -U $(POSTGRES_USER) -d $(POSTGRES_DB) >/dev/null 2>&1; do sleep 1; done
	@echo "Postgres ready on 127.0.0.1:$(POSTGRES_PORT)"

down:
	docker compose --profile core down

db-logs:
	docker compose --profile core logs -f postgres

migrate:
	docker exec -i $(DB_CONTAINER) psql -v ON_ERROR_STOP=1 -U $(POSTGRES_USER) -d $(POSTGRES_DB) < db/migrations/0001_neton_core.sql

lint:
	$(RUFF) check contracts lake tests/phase0
	$(RUFF) format --check contracts lake tests/phase0

typecheck:
	$(MYPY) contracts lake

test-phase0:
	NETON_TEST_DSN="$(NETON_TEST_DSN)" $(PYTEST) -v tests/phase0
