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

.PHONY: help up down db-logs migrate verify-bronze verify-lake lint typecheck test-phase0 test-phase1 test-phase1b test-phase1c test-phase1d test-phase3 ingest-usgs ingest-firms ingest-gdelt ingest-opensky ingest-ais ingest-sentinel2 seed-infra run-worker probe-sources fusion-once poll-once poll-live api web build-web

help:
	@echo "Neton targets:"
	@echo "  up            Start isolated pgvector/pg16 container (port $(POSTGRES_PORT))"
	@echo "  down          Stop neton-geo compose services (preserves volume)"
	@echo "  migrate       Apply pending SQL migrations via db.migrate (SHA-256 checked)"
	@echo "  verify-bronze Cross-check PostgreSQL artifacts against Bronze files on disk"
	@echo "  ingest-usgs   Fetch USGS earthquakes for active Gibraltar AOI"
	@echo "  ingest-firms  Fetch NASA FIRMS active fires (env-gated FIRMS_MAP_KEY)"
	@echo "  ingest-gdelt  Fetch GDELT 2.0 15-min slices filtered to Gibraltar AOI"
	@echo "  seed-infra    Seed static Gibraltar infrastructure from Overpass + aois.yaml"
	@echo "  run-worker    Drain pending outbox_jobs (clustering + infra/co-occurrence links)"
	@echo "  lint          Run ruff lint & format check"
	@echo "  typecheck     Run mypy on core packages"
	@echo "  test-phase0   Run Phase 0 test suite against real Postgres"
	@echo "  test-phase1   Run Phase 1A test suite against real Postgres"
	@echo "  test-phase1b  Run Phase 1B test suite against real Postgres"

up:
	docker compose --profile core up -d postgres
	@until docker exec $(DB_CONTAINER) pg_isready -U $(POSTGRES_USER) -d $(POSTGRES_DB) >/dev/null 2>&1; do sleep 1; done
	@echo "Postgres ready on 127.0.0.1:$(POSTGRES_PORT)"

down:
	docker compose --profile core down

db-logs:
	docker compose --profile core logs -f postgres

migrate:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m db.migrate

verify-bronze:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m lake.verify --strict

ingest-usgs:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli usgs

ingest-firms:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli firms

ingest-gdelt:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli gdelt --slices 96

ingest-opensky:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli opensky --snapshots 2 --interval-sec 20

ingest-ais:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli ais --duration-sec 30

ingest-sentinel2:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli sentinel2 --max-cloud 25

verify-lake: verify-bronze

seed-infra:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m collectors.cli infra

run-worker:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m pipeline.worker --once

probe-sources:
	$(PYTHON) -m collectors.probe

fusion-once:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m pipeline.fusion --once

poll-once:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m pipeline.scheduler --once

poll-live:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m pipeline.scheduler

test-phase1d:
	NETON_TEST_DSN="$(NETON_TEST_DSN)" $(PYTEST) -v tests/phase1d

lint:
	$(RUFF) check db contracts lake pipeline collectors api tests/phase0 tests/phase1 tests/phase1b tests/phase1c tests/phase3
	$(RUFF) format --check db contracts lake pipeline collectors api tests/phase0 tests/phase1 tests/phase1b tests/phase1c tests/phase3

typecheck:
	$(MYPY) db contracts lake pipeline collectors api

test-phase0:
	NETON_TEST_DSN="$(NETON_TEST_DSN)" $(PYTEST) -v tests/phase0

test-phase1:
	NETON_TEST_DSN="$(NETON_TEST_DSN)" $(PYTEST) -v tests/phase1

test-phase1b:
	NETON_TEST_DSN="$(NETON_TEST_DSN)" $(PYTEST) -v tests/phase1b

test-phase1c:
	NETON_TEST_DSN="$(NETON_TEST_DSN)" $(PYTEST) -v tests/phase1c

test-phase3:
	NETON_TEST_DSN="$(NETON_TEST_DSN)" $(PYTEST) -v tests/phase3

api:
	NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m api

web:
	cd web && npm run dev

build-web:
	cd web && npm run build
