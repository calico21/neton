# ADR-0005: H3 Multi-Resolution Spatial Indexing & GDELT Noise Discipline

## Status
Accepted (2026-12-27)

## Context
Two major failure modes corrupt multi-source geospatial fusion:
1. Naive H3 equality joins (`a.h3_r5 = b.h3_r5`) drop events sitting tens of meters apart across a hex boundary.
2. News feeds (`GDELT`, RSS) emit duplicate rewrites ("echo storms"), mix publication timestamps (`SQLDATE` midnight UTC, `DATEADDED` 15-min crawl batch) with actual event time, and fall back to country capitals when text lacks precise coordinates.

## Decision
1. Store deterministic WGS-84-derived `BIGINT` Uber H3 cell IDs across resolutions `3..7` (`h3_r3`, `h3_r4`, `h3_r5`, `h3_r6`, `h3_r7`) computed by `h3.latlng_to_cell` (stored as signed 64-bit integer compatible with PostgreSQL `BIGINT` and DuckDB `BIGINT`).
2. Always include `geo_precision` (`point`, `admin2`, `admin1`, `country`, `centroid_fallback`, `unknown`) and `geo_radius_m`, plus `time_precision` (`exact`, `minute`, `hour`, `day`, `unknown`).
3. Spatial cross-domain joins MUST use `h3.grid_disk(cell, k)` (or equivalent precomputed ring set) rather than bare cell equality, and MUST refuse fine-resolution (`r6`/`r7`) co-occurrence links involving `country` or `centroid_fallback` locations.
4. Preserve raw upstream timestamp (`source_event_time`) independently from normalized `valid_range` and Neton UTC receipt (`ingested_at`). Deduplicate news/advisory echoes in `event_clusters` before feeding downstream link scores or ML features.
