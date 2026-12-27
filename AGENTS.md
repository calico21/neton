# Neton — Repository Operating Rules (`AGENTS.md`)

## Scope & Mission
`Neton` is a **\$0-budget, open-source Global Intelligence & World-Monitoring Terminal** (geospatial multi-signal fusion, dual-time replay, cross-domain relationship discovery, and chronological event-chain ML).

**Explicit Non-Goals (Forbidden in code, schemas, and docs):**
- No live order execution, broker APIs, paper-trading ledgers, or paid market-data terminals.
- No paid APIs, paid satellite tasking, SaaS landing pages, or physical hardware prototyping.

> **Scope update (2026-12-27):** Per user approval for the Mega-Phase Multi-Domain `$0` Intelligence Network, Domain H (`sec_edgar`, `gleif`, `fred_alfred`, `cftc_cot`, `market_eod`) is included strictly as read-only corporate/supply-chain/macro intelligence context (`EOD_DELAYED`, zero trading execution).

## Hard Resource & Architecture Constraints
1. **Single-workstation envelope:** i7-13620H, 23 GiB RAM visible in WSL2 (apply explicit Docker memory limits), RTX 4060 Laptop GPU (**8 GB VRAM**).
2. **Banned infrastructure:** No Kafka, Spark, Flink, Elasticsearch, or mandatory Neo4j dual-writes. Graph compute uses in-memory `rustworkx` / `scipy.sparse` CSR loaded from PostgreSQL.
3. **GPU mutex:** Never run local quantized LLMs concurrently with PyTorch/vision/graph training (`keep_alive=0` after LLM batches; enforce explicit DB/file mutex).
4. **SAR disk discipline:** Never bulk-download full `Sentinel-1 SLC` archives. Clip strictly to registered AOIs in `configs/aois.yaml`; store AOI-clipped `COG` tiles + detection metadata only.
5. **Dual-time invariant:** Never `UPDATE` or `DELETE` append-only history (`artifacts`, `events`, `event_clusters`, `event_links`, `sar_detections`, `experiments`). Corrections use `supersede`; removals use `retract`. Every replay and ML feature query at `(T_v, T_k)` MUST select latest version with `ingested_at <= T_k` *before* dropping `retract` rows and *before* filtering `valid_range`.
6. **Full provenance:** Every event, link arc, cluster, and SAR detection references `artifacts(artifact_id)` (`SHA-256`) plus an explicit locator (JSON path, byte span, or pixel bbox).
7. **Spatial join discipline:** All point/area records store WGS-84-derived H3 `BIGINT` indices (`r3`–`r7`) plus `geo_precision`. Never join cross-domain events with bare H3 equality; use `grid_disk(cell, k)` and block fine-resolution links on `country`/`centroid_fallback` geocodes.
8. **Zero fake data & zero silent TODOs:** No synthetic/mock datasets in production paths. Test fixtures live strictly under `tests/fixtures/`. Deferred modules stay gated by phase without silent stubs.
9. **Host isolation:** Do NOT touch `/home/alexr/neton` (lowercase), container `neton-postgres-1` (`127.0.0.1:5433`), or `ouroboros_db` (`0.0.0.0:5432`). This project uses Compose name `neton-geo` and default port `5434`.

## Verification Commands
- Lint: `make lint`
- Migrate: `make migrate`
- Phase 0 tests: `make test-phase0`
- Note: Activate `.venv` or invoke `.venv/bin/python` / `.venv/bin/pytest`. Do NOT pollute `/home/alexr/project_gp_env`.

## Phase Gates
- **Phase 0:** Dual-time no-lookahead test, Bronze SHA-256+Zstd immutability/tamper test, PG16 DDL up/clean, `outbox_jobs` `SKIP LOCKED` concurrency.
- **Phase 1A/1B:** Idempotent, rate-limited collectors (`USGS`, `FIRMS`, `GDELT`, static OSM infra, then `AIS`, `OpenSky`, `CISA KEV`).
- **Phase 2:** Anti-echo clustering, quote-grounded LLM extraction (optional, zero tools), AOI-clipped `Sentinel-1 GRD` CFAR + AIS match.
- **Phase 3:** `FastAPI` + WebSockets + `React`/`Deck.gl` `GlobeView` synchronized dual-time terminal.
- **Phase 4:** Purged & embargoed walk-forward CV beating Baselines A and B before promoting Model C (or gated Model D).
