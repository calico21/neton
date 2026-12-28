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

.PHONY: help up down db-logs migrate verify-bronze verify-lake lint typecheck test-phase0 test-phase1 test-phase1b test-phase1c test-phase1d test-phase3 ingest-usgs ingest-firms ingest-gdelt ingest-opensky ingest-ais ingest-sentinel2 seed-infra run-worker probe-sources fusion-once poll-once poll-live api api-start api-stop api-restart api-status scheduler-start scheduler-stop scheduler-status scheduler-logs web build-web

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
	@if ss -ltnp 2>/dev/null | grep -q ':8000 '; then \
		owner=$$(ss -ltnp 2>/dev/null | awk '/:8000 /{print $$NF}' | head -n1); \
		echo "Port 8000 is already in use ($${owner:-unknown}). Run 'make api-restart' to restart cleanly."; \
		exit 0; \
	else \
		NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m api; \
	fi

API_PID_FILE := /tmp/neton_api.pid
API_LOG_FILE := /tmp/neton_api.log
API_HEALTH_URL := http://127.0.0.1:8000/api/health

api-stop:
	@stopped=0; \
	if [ -f "$(API_PID_FILE)" ]; then \
		pid=$$(cat "$(API_PID_FILE)" 2>/dev/null || true); \
		if [ -n "$$pid" ] && kill -0 "$$pid" 2>/dev/null; then \
			echo "Stopping Neton API (PID $$pid)..."; \
			kill "$$pid" 2>/dev/null || true; \
			for i in $$(seq 1 20); do \
				kill -0 "$$pid" 2>/dev/null || break; \
				sleep 0.2; \
			done; \
			if kill -0 "$$pid" 2>/dev/null; then \
				echo "Force-killing stuck Neton API (PID $$pid)..."; \
				kill -9 "$$pid" 2>/dev/null || true; \
			fi; \
			stopped=1; \
		fi; \
		rm -f "$(API_PID_FILE)"; \
	fi; \
	stale_pids=$$(ps -eo pid=,comm=,args= 2>/dev/null | awk '$$2 ~ /python/ && $$0 ~ /-m api($$| )/ {print $$1}' || true); \
	if [ -n "$$stale_pids" ]; then \
		for sp in $$stale_pids; do \
			echo "Stopping stale Neton API (PID $$sp)..."; \
			kill "$$sp" 2>/dev/null || true; \
			for i in $$(seq 1 15); do \
				kill -0 "$$sp" 2>/dev/null || break; \
				sleep 0.2; \
			done; \
			kill -9 "$$sp" 2>/dev/null || true; \
			stopped=1; \
		done; \
	fi
	@for i in $$(seq 1 15); do \
		if ! ss -ltn 2>/dev/null | grep -q ':8000 '; then break; fi; \
		sleep 0.2; \
	done
	@if ss -ltn 2>/dev/null | grep -q ':8000 '; then \
		owner=$$(ss -ltnp 2>/dev/null | awk '/:8000 /{print $$NF}' | head -n1); \
		echo "Port 8000 still in use by non-Neton process ($${owner:-unknown})." >&2; \
		exit 1; \
	fi
	@echo "Neton API stopped (port 8000 free)."

api-start:
	@if [ -f "$(API_PID_FILE)" ] && kill -0 "$$(cat "$(API_PID_FILE)" 2>/dev/null)" 2>/dev/null; then \
		echo "Neton API already running (PID $$(cat "$(API_PID_FILE)"))."; \
		exit 0; \
	fi
	@setsid env NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m api </dev/null >"$(API_LOG_FILE)" 2>&1 & \
		echo $$! > "$(API_PID_FILE)"
	@pid=$$(cat "$(API_PID_FILE)"); \
	for i in $$(seq 1 30); do \
		if curl -fsS --max-time 2 "$(API_HEALTH_URL)" >/dev/null 2>&1; then \
			echo "Neton API healthy (PID $$pid) on http://127.0.0.1:8000"; \
			exit 0; \
		fi; \
		if ! kill -0 "$$pid" 2>/dev/null; then \
			echo "Neton API exited early (PID $$pid):" >&2; \
			tail -n 40 "$(API_LOG_FILE)" >&2 || true; \
			rm -f "$(API_PID_FILE)"; \
			exit 1; \
		fi; \
		sleep 0.5; \
	done; \
	echo "Timed out waiting for Neton API health (PID $$pid):" >&2; \
	tail -n 40 "$(API_LOG_FILE)" >&2 || true; \
	exit 1

api-restart: api-stop api-start

api-status:
	@if [ -f "$(API_PID_FILE)" ] && kill -0 "$$(cat "$(API_PID_FILE)" 2>/dev/null)" 2>/dev/null; then \
		echo "PID: $$(cat "$(API_PID_FILE)") (running)"; \
	else \
		echo "PID: none/stopped"; \
	fi
	@curl -fsS --max-time 2 "$(API_HEALTH_URL)" && echo "" || (echo "Health check failed" >&2; exit 1)

SCHED_PID_FILE := /tmp/neton_scheduler.pid
SCHED_LOG_FILE := /tmp/neton_scheduler.log

scheduler-start:
	@if [ -f "$(SCHED_PID_FILE)" ] && kill -0 "$$(cat "$(SCHED_PID_FILE)" 2>/dev/null)" 2>/dev/null; then \
		echo "Neton scheduler already running (PID $$(cat "$(SCHED_PID_FILE)"))."; \
		exit 0; \
	fi
	@setsid env NETON_DATABASE_URL="$(NETON_TEST_DSN)" $(PYTHON) -m pipeline.scheduler </dev/null >"$(SCHED_LOG_FILE)" 2>&1 & \
		echo $$! > "$(SCHED_PID_FILE)"
	@sleep 1; pid=$$(cat "$(SCHED_PID_FILE)"); \
	if kill -0 "$$pid" 2>/dev/null; then \
		echo "Neton scheduler running (PID $$pid) — log: $(SCHED_LOG_FILE)"; \
		exit 0; \
	else \
		echo "Neton scheduler exited early:" >&2; \
		tail -n 30 "$(SCHED_LOG_FILE)" >&2 || true; \
		rm -f "$(SCHED_PID_FILE)"; \
		exit 1; \
	fi

scheduler-stop:
	@if [ -f "$(SCHED_PID_FILE)" ]; then \
		pid=$$(cat "$(SCHED_PID_FILE)" 2>/dev/null || true); \
		if [ -n "$$pid" ] && kill -0 "$$pid" 2>/dev/null; then \
			echo "Stopping Neton scheduler (PID $$pid)..."; \
			kill "$$pid" 2>/dev/null || true; \
			for i in $$(seq 1 20); do \
				kill -0 "$$pid" 2>/dev/null || break; \
				sleep 0.2; \
			done; \
			if kill -0 "$$pid" 2>/dev/null; then kill -9 "$$pid" 2>/dev/null || true; fi; \
		fi; \
		rm -f "$(SCHED_PID_FILE)"; \
	fi
	@echo "Neton scheduler stopped."

scheduler-status:
	@if [ -f "$(SCHED_PID_FILE)" ] && kill -0 "$$(cat "$(SCHED_PID_FILE)" 2>/dev/null)" 2>/dev/null; then \
		pid=$$(cat "$(SCHED_PID_FILE)"); \
		rss=$$(ps -o rss= -p "$$pid" 2>/dev/null | tr -d ' '); \
		echo "Scheduler PID $$pid running (RSS=$${rss:-?} KB)"; \
		tail -n 5 "$(SCHED_LOG_FILE)" 2>/dev/null || true; \
	else \
		echo "Scheduler stopped."; \
	fi

scheduler-logs:
	@tail -n 40 "$(SCHED_LOG_FILE)" 2>/dev/null || echo "No scheduler log yet."

web:
	cd web && npm run dev

build-web:
	cd web && npm run build
