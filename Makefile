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

.PHONY: help up down db-logs migrate verify-bronze lint typecheck test-phase0 test-phase1 ingest-usgs ingest-firms seed-infra

help:
	@echo "Neton targets:"
	@echo "  up            Start isolated pgvector/pg16 container (port $(POSTGRES_PORT))"
	@echo "  down          Stop neton-geo compose services (preserves volume)"
	@echo "  migrate       Apply 0001 and 0002 SQL migrations in sequence"
	@echo "  verify-bronze Cross-check PostgreSQL artifacts against Bronze files on disk"
	@echo "  ingest-usgs   Fetch USGS earthquakes for active Gibraltar AOI"
	@echo "  ingest-firms  Fetch NASA FIRMS active fires (env-gated FIRMS_MAP_KEY)"
	@echo "  seed-infra    Seed static Gibraltar infrastructure from Overpass + aois.yaml"
	@echo "  lint          Run ruff lint & format check"
	@echo "  typecheck     Run mypy on core packages"
	@echo "  test-phase0   Run Phase 0 test suite against real Postgres"
	@echo "  test-phase1   Run Phase 1A test suite against real Postgres"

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
	docker exec -i $(DB_CONTAINER) psql -v ON_ERROR_STOP=1 -U $(POSTGRES_USER) -d $(POSTGRES_DB) < db/migrations/0002_bitemporal_hardening.sql

verify-bronze:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m lake.verify --strict

ingest-usgs:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli usgs

ingest-firms:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli firms

seed-infra:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli infra

lint:
	$(RUFF) check contracts lake pipeline collectors tests/phase0 tests/phase1
	$(RUFF) format --check contracts lake pipeline collectors tests/phase0 tests/phase1

typecheck:
	$(MYPY) contracts lake pipeline collectors

test-phase0:
	NETON_TEST_DSN="$(NETON_TEST_DSN)" $(PYTEST) -v tests/phase0

test-phase1:
	NETON_TEST_DSN="$(NETON_TEST_DSN)" $(PYTEST) -v tests/phase1
