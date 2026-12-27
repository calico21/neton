# ADR-0002: Bronze / Silver / Operational Truth & DuckDB↔PostgreSQL Consistency

## Status
Accepted (2026-12-27)

## Context
Running Kafka, Spark, Elasticsearch, or dual-writing Postgres + Neo4j exhausts a single 32 GB RAM workstation (23 GiB visible inside WSL2). Conversely, storing millions of AIS/ADS-B pings in PostgreSQL bloats B-tree/GiST indexes and WAL.

## Decision
1. **Bronze Lake (`data/bronze/`):** Raw upstream payloads stored verbatim as Zstd-compressed blobs addressed by SHA-256 hex digest (`sha256[:2]/sha256[2:4]/<sha256>.zst`) with an adjacent immutable JSON sidecar recording UTC `fetched_at`, source ID, content type, uncompressed byte length, and compressed SHA-256. Reads verify the uncompressed SHA-256 and reject tampered bytes.
2. **Silver Lake (`data/silver/`):** High-volume tracks (`AIS`/`ADS-B`), time series, and tabular exports stored as partitioned immutable Parquet files queried via **DuckDB** (`SET TimeZone = 'UTC'`). Every row carries `artifact_id` (`SHA-256`), `batch_id`, and UTC `ingested_at`.
3. **Operational Truth (`PostgreSQL 16 + pgvector + btree_gist`):** Holds registries (`sources`, `aois`, `entities`, `entity_identifiers`), immutable `artifacts` ledger, normalized `events`, `event_clusters`, `event_links`, `sar_scenes`, `sar_detections`, `embeddings`, `outbox_jobs`, `dlq_events`, and `experiments`.
4. **Graph Compute:** In-memory `rustworkx` / `scipy.sparse` CSR projections built on demand from point-in-time PostgreSQL exports. No Neo4j.
5. **Cross-Store Join Rule:** DuckDB reads only committed partition paths (never in-flight `.tmp` files) and filters `ingested_at <= T_k` in UTC *before* joining to PostgreSQL snapshots exported at the exact same `(T_v, T_k)`.

## Consequences
- No distributed consensus layer is required; a single host filesystem + Postgres ACID transaction covers metadata and outbox jobs.
- Future compaction jobs MUST write new versioned Parquet files and flip a manifest row rather than overwriting active partitions mid-query.
