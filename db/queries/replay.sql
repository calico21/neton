-- Parameterized Dual-Time Replay Queries for Neton G(T_v, T_k)
-- Parameters: %(t_v)s, %(t_k)s, %(aoi_id)s (nullable), %(t_v_start)s, %(t_v_end)s

-- name: events_at_point
SELECT
    id,
    logical_key,
    revision_no,
    record_kind,
    supersedes_id,
    source_id,
    source_record_id,
    aoi_id,
    entity_id,
    cluster_key,
    event_type,
    severity,
    confidence,
    event_time,
    source_event_time,
    time_precision,
    valid_range,
    ingested_at,
    knowledge_mode,
    lat,
    lon,
    geo_precision,
    geo_radius_m,
    h3_r3,
    h3_r4,
    h3_r5,
    h3_r6,
    h3_r7,
    summary,
    payload,
    artifact_id,
    provenance_locator
FROM neton_events_at(%(t_v)s::timestamptz, %(t_k)s::timestamptz, %(aoi_id)s::text);

-- name: events_in_window
SELECT *
FROM neton_events_window(
    %(t_v_start)s::timestamptz,
    %(t_v_end)s::timestamptz,
    %(t_k)s::timestamptz,
    %(aoi_id)s::text
);

-- name: event_links_at_point
SELECT
    id,
    logical_key,
    revision_no,
    record_kind,
    supersedes_id,
    src_event_id,
    dst_event_id,
    relation_type,
    score,
    method_version,
    valid_range,
    ingested_at,
    artifact_id,
    evidence
FROM neton_event_links_at(%(t_v)s::timestamptz, %(t_k)s::timestamptz, %(aoi_id)s::text);

-- name: silver_partitions_at
SELECT relpath, sha256, byte_size, row_count, min_event_time, max_event_time, ingested_at
FROM neton_silver_partitions_at(
    %(dataset)s::text,
    %(t_k)s::timestamptz,
    %(t_v_start)s::timestamptz,
    %(t_v_end)s::timestamptz,
    %(aoi_id)s::text
);
