# ADR-0001: Append-Only Bitemporal Retraction & Superseding Semantics

## Status
Accepted (2026-12-27)

## Context
A global monitoring terminal must support Dual-Time Replay `G(T_v, T_k)` — showing strictly what had physically occurred at valid time `T_v` AND had been ingested by `Neton` at knowledge time `T_k`. In-place `UPDATE` or `DELETE` destroys prior knowledge states and leaks future revisions/retractions into historical replays and ML training folds.

## Decision
1. Every historical fact table (`events`, `event_clusters`, `event_links`) is **strictly append-only**. Database `BEFORE UPDATE OR DELETE` triggers raise an exception on destructive mutation.
2. Valid time uses PostgreSQL `tstzrange` in canonical half-open form `[valid_from, valid_to)`, enforcing `NOT isempty(valid_range)` and `lower(valid_range) IS NOT NULL` (unbounded ongoing intervals use `NULL` upper bound, never fake distant timestamps like `2999-12-31`).
3. Knowledge time uses `ingested_at timestamptz NOT NULL DEFAULT now()` paired with:
   - `logical_key text NOT NULL` (stable identity across revisions of the same upstream event/cluster/link)
   - `revision_no integer NOT NULL CHECK (revision_no >= 1)`
   - `record_kind text NOT NULL CHECK (record_kind IN ('assert', 'supersede', 'retract'))`
   - `supersedes_id uuid` referencing the prior immutable row of the same table (`CHECK (supersedes_id IS NULL OR record_kind IN ('supersede', 'retract'))`).
4. **Canonical replay query ordering (anti-resurrection rule):**
   - Step 1: Filter `ingested_at <= T_k`.
   - Step 2: Select the single latest row per `logical_key` ordered by `(ingested_at DESC, revision_no DESC, id DESC)`.
   - Step 3: Exclude rows whose winning version has `record_kind = 'retract'`.
   - Step 4: Filter `valid_range @> T_v` (point) or `valid_range && tstzrange(T_v_start, T_v_end, '[)')` (window).
5. `artifacts`, `sar_detections`, and `experiments` are also immutable append-only tables.

## Consequences & Subtle Failure Modes
- **Clock skew / equal `ingested_at`:** Two rapid revisions committed within the same microsecond break ties deterministically via `revision_no DESC, id DESC`. Note: `UNIQUE (logical_key, revision_no)` prevents ambiguous concurrent duplicate revision numbers; callers must handle `23505` contention cleanly.
- **No silent backdating:** Live ingest sets `ingested_at = clock_timestamp()` / UTC receipt time. Historical backfills MUST explicitly tag `knowledge_mode = 'backfill_synthetic_tk'` so ML training never mistakes synthetic timestamps for real latency.
- **Write amplification:** Every correction adds a row; mitigated by keeping high-volume transponder tracks (`AIS`/`ADS-B`) in Silver Parquet rather than PostgreSQL.
