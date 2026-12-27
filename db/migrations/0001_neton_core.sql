-- Neton Phase 0 Core Schema (PostgreSQL 16+ with pgvector and btree_gist)
-- Strictly append-only bitemporal history for Dual-Time Replay G(T_v, T_k).
-- Zero financial/trading concepts. All timestamps stored and interpreted in UTC.

CREATE EXTENSION IF NOT EXISTS pgcrypto;
CREATE EXTENSION IF NOT EXISTS btree_gist;
CREATE EXTENSION IF NOT EXISTS vector;

-- ---------------------------------------------------------------------------
-- 1. Immutability Guard Trigger Function
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION neton_forbid_mutation()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'Table %.% is immutable append-only (attempted %); use supersede/retract records instead.',
        TG_TABLE_SCHEMA, TG_TABLE_NAME, TG_OP
        USING ERRCODE = 'restrict_violation';
END;
$$;

-- Helper: validate strict canonical half-open tstzrange [valid_from, valid_to)
-- Unbounded upper bound (ongoing event) uses NULL upper bound, never fake years.
CREATE OR REPLACE FUNCTION neton_is_valid_half_open_range(r tstzrange)
RETURNS boolean
LANGUAGE sql
IMMUTABLE
STRICT
AS $$
    SELECT NOT isempty(r)
       AND lower(r) IS NOT NULL
       AND NOT lower_inf(r)
       AND lower_inc(r)
       AND NOT upper_inc(r);
$$;

-- ---------------------------------------------------------------------------
-- 2. Registry Tables (Mutable config metadata with explicit timestamps)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sources (
    source_id           text PRIMARY KEY CHECK (source_id ~ '^[a-z0-9][a-z0-9_-]{1,63}$'),
    display_name        text NOT NULL CHECK (btrim(display_name) <> ''),
    domain              text NOT NULL CHECK (domain IN (
                            'transponder', 'earth_sensor', 'satellite_sar',
                            'satellite_eo', 'event_stream', 'cyber_infra',
                            'static_infra', 'weather_grid', 'internal_fusion'
                        )),
    license_tier        text NOT NULL DEFAULT 'free_public' CHECK (license_tier IN ('free_public', 'free_key_gated', 'open_sample', 'internal')),
    base_url            text,
    rate_limit_rpm      integer CHECK (rate_limit_rpm IS NULL OR rate_limit_rpm > 0),
    requires_api_key    boolean NOT NULL DEFAULT false,
    enabled             boolean NOT NULL DEFAULT false,
    schema_version      text NOT NULL DEFAULT 'v1',
    metadata            jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    created_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at          timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE TABLE IF NOT EXISTS aois (
    aoi_id              text PRIMARY KEY CHECK (aoi_id ~ '^[a-z0-9][a-z0-9_-]{1,63}$'),
    name                text NOT NULL CHECK (btrim(name) <> ''),
    status              text NOT NULL CHECK (status IN ('active', 'planned', 'archived')),
    priority            smallint NOT NULL DEFAULT 10 CHECK (priority >= 1),
    min_lon             double precision NOT NULL CHECK (min_lon >= -180.0 AND min_lon <= 180.0),
    min_lat             double precision NOT NULL CHECK (min_lat >= -90.0 AND min_lat <= 90.0),
    max_lon             double precision NOT NULL CHECK (max_lon >= -180.0 AND max_lon <= 180.0),
    max_lat             double precision NOT NULL CHECK (max_lat >= -90.0 AND max_lat <= 90.0),
    h3_cover_res        smallint NOT NULL DEFAULT 5 CHECK (h3_cover_res BETWEEN 3 AND 7),
    max_sar_tile_mb     integer NOT NULL DEFAULT 256 CHECK (max_sar_tile_mb > 0 AND max_sar_tile_mb <= 1024),
    sar_enabled         boolean NOT NULL DEFAULT false,
    enabled_layers      text[] NOT NULL DEFAULT ARRAY[]::text[],
    metadata            jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    created_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (min_lon < max_lon),
    CHECK (min_lat < max_lat)
);

-- ---------------------------------------------------------------------------
-- 3. Immutable Bronze Artifact Ledger
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS artifacts (
    artifact_id         char(64) PRIMARY KEY CHECK (artifact_id ~ '^[0-9a-f]{64}$'),
    source_id           text NOT NULL REFERENCES sources(source_id),
    uri                 text NOT NULL CHECK (btrim(uri) <> ''),
    storage_relpath     text NOT NULL UNIQUE CHECK (btrim(storage_relpath) <> ''),
    compression         text NOT NULL DEFAULT 'zstd' CHECK (compression IN ('zstd', 'none')),
    content_type        text NOT NULL CHECK (btrim(content_type) <> ''),
    raw_size_bytes      bigint NOT NULL CHECK (raw_size_bytes >= 0),
    stored_size_bytes   bigint NOT NULL CHECK (stored_size_bytes >= 0),
    stored_sha256       char(64) NOT NULL CHECK (stored_sha256 ~ '^[0-9a-f]{64}$'),
    fetch_headers       jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(fetch_headers) = 'object'),
    fetched_at          timestamptz NOT NULL,
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    knowledge_mode      text NOT NULL DEFAULT 'live' CHECK (knowledge_mode IN ('live', 'backfill_synthetic_tk', 'static_reference'))
);

CREATE INDEX IF NOT EXISTS idx_artifacts_source_fetched
    ON artifacts (source_id, fetched_at DESC);

DROP TRIGGER IF EXISTS trg_artifacts_immutable ON artifacts;
CREATE TRIGGER trg_artifacts_immutable
    BEFORE UPDATE OR DELETE ON artifacts
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 4. Canonical Infrastructure & Platform Entities
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS entities (
    entity_id           uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    entity_type         text NOT NULL CHECK (entity_type IN (
                            'port', 'chokepoint', 'airport', 'power_plant',
                            'substation', 'refinery', 'pipeline_node', 'anchorage',
                            'vessel', 'aircraft', 'satellite', 'asn',
                            'cyber_asset', 'admin_region', 'facility'
                        )),
    canonical_name      text NOT NULL CHECK (btrim(canonical_name) <> ''),
    aoi_id              text REFERENCES aois(aoi_id),
    lat                 double precision CHECK (lat IS NULL OR (lat >= -90.0 AND lat <= 90.0)),
    lon                 double precision CHECK (lon IS NULL OR (lon >= -180.0 AND lon <= 180.0)),
    h3_r3               bigint CHECK (h3_r3 IS NULL OR h3_r3 > 0),
    h3_r5               bigint CHECK (h3_r5 IS NULL OR h3_r5 > 0),
    h3_r7               bigint CHECK (h3_r7 IS NULL OR h3_r7 > 0),
    geo_precision       text NOT NULL DEFAULT 'unknown' CHECK (geo_precision IN (
                            'point', 'admin2', 'admin1', 'country', 'centroid_fallback', 'unknown'
                        )),
    source_artifact_id  char(64) REFERENCES artifacts(artifact_id),
    attributes          jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(attributes) = 'object'),
    created_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK ((lat IS NULL) = (lon IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_entities_type ON entities (entity_type);
CREATE INDEX IF NOT EXISTS idx_entities_h3_r5 ON entities (h3_r5) WHERE h3_r5 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_entities_h3_r7 ON entities (h3_r7) WHERE h3_r7 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_entities_aoi ON entities (aoi_id) WHERE aoi_id IS NOT NULL;

CREATE TABLE IF NOT EXISTS entity_identifiers (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    entity_id           uuid NOT NULL REFERENCES entities(entity_id) ON DELETE CASCADE,
    id_scheme           text NOT NULL CHECK (id_scheme IN (
                            'IMO', 'MMSI', 'ICAO24', 'UNLOCODE', 'ICAO', 'IATA',
                            'QID', 'OSM_ID', 'ASN', 'CVE', 'CISA_KEV', 'NORAD', 'CUSTOM'
                        )),
    id_value            text NOT NULL CHECK (btrim(id_value) <> ''),
    valid_range         tstzrange NOT NULL DEFAULT tstzrange(clock_timestamp(), NULL, '[)'),
    source_artifact_id  char(64) REFERENCES artifacts(artifact_id),
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (neton_is_valid_half_open_range(valid_range)),
    -- Prevent overlapping active assignments of the same hard identifier to different entities
    EXCLUDE USING gist (
        id_scheme WITH =,
        id_value WITH =,
        valid_range WITH &&
    )
);

CREATE INDEX IF NOT EXISTS idx_entity_identifiers_entity ON entity_identifiers (entity_id);

-- ---------------------------------------------------------------------------
-- 5. Anti-Echo Event Clusters (Append-Only Bitemporal)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS event_clusters (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    logical_key         text NOT NULL CHECK (btrim(logical_key) <> ''),
    revision_no         integer NOT NULL CHECK (revision_no >= 1),
    record_kind         text NOT NULL CHECK (record_kind IN ('assert', 'supersede', 'retract')),
    supersedes_id       uuid REFERENCES event_clusters(id),
    aoi_id              text REFERENCES aois(aoi_id),
    cluster_title       text NOT NULL CHECK (btrim(cluster_title) <> ''),
    method_version      text NOT NULL CHECK (btrim(method_version) <> ''),
    member_count        integer NOT NULL DEFAULT 1 CHECK (member_count >= 0),
    unique_source_count integer NOT NULL DEFAULT 1 CHECK (unique_source_count >= 0),
    representative_lat  double precision CHECK (representative_lat IS NULL OR (representative_lat >= -90.0 AND representative_lat <= 90.0)),
    representative_lon  double precision CHECK (representative_lon IS NULL OR (representative_lon >= -180.0 AND representative_lon <= 180.0)),
    h3_r3               bigint CHECK (h3_r3 IS NULL OR h3_r3 > 0),
    h3_r5               bigint CHECK (h3_r5 IS NULL OR h3_r5 > 0),
    valid_range         tstzrange NOT NULL,
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    provenance_locator  jsonb NOT NULL CHECK (jsonb_typeof(provenance_locator) = 'object' AND provenance_locator <> '{}'::jsonb),
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (logical_key, revision_no),
    CHECK (neton_is_valid_half_open_range(valid_range)),
    CHECK ((representative_lat IS NULL) = (representative_lon IS NULL)),
    CHECK (
        (record_kind = 'assert' AND revision_no = 1 AND supersedes_id IS NULL)
        OR (record_kind IN ('supersede', 'retract') AND revision_no >= 2 AND supersedes_id IS NOT NULL)
    ),
    CHECK (supersedes_id IS NULL OR supersedes_id <> id),
    CHECK (unique_source_count <= member_count)
);

CREATE INDEX IF NOT EXISTS idx_event_clusters_replay
    ON event_clusters (logical_key, ingested_at DESC, revision_no DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_event_clusters_valid_gist
    ON event_clusters USING gist (valid_range);
CREATE INDEX IF NOT EXISTS idx_event_clusters_h3_r5
    ON event_clusters (h3_r5, ingested_at DESC) WHERE h3_r5 IS NOT NULL;

DROP TRIGGER IF EXISTS trg_event_clusters_immutable ON event_clusters;
CREATE TRIGGER trg_event_clusters_immutable
    BEFORE UPDATE OR DELETE ON event_clusters
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 6. Normalized World Events (Append-Only Bitemporal)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS events (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    logical_key         text NOT NULL CHECK (btrim(logical_key) <> ''),
    revision_no         integer NOT NULL CHECK (revision_no >= 1),
    record_kind         text NOT NULL CHECK (record_kind IN ('assert', 'supersede', 'retract')),
    supersedes_id       uuid REFERENCES events(id),
    source_id           text NOT NULL REFERENCES sources(source_id),
    source_record_id    text NOT NULL CHECK (btrim(source_record_id) <> ''),
    aoi_id              text REFERENCES aois(aoi_id),
    entity_id           uuid REFERENCES entities(entity_id),
    cluster_key         text,
    event_type          text NOT NULL CHECK (event_type IN (
                            'earthquake', 'thermal_anomaly', 'wildfire', 'weather_alert',
                            'grid_outage', 'news_incident', 'conflict_event', 'advisory',
                            'ais_anomaly', 'adsb_anomaly', 'vessel_detection_sar',
                            'dark_vessel_candidate', 'spill_candidate_sar', 'ccd_change_sar',
                            'cyber_kev', 'internet_outage', 'port_congestion', 'sanctions_notice'
                        )),
    severity            smallint CHECK (severity IS NULL OR severity BETWEEN 0 AND 100),
    confidence          real CHECK (confidence IS NULL OR (confidence >= 0.0 AND confidence <= 1.0)),
    -- Explicit event time vs source timestamp vs knowledge time
    event_time          timestamptz NOT NULL,
    source_event_time   text,
    time_precision      text NOT NULL DEFAULT 'unknown' CHECK (time_precision IN (
                            'exact', 'minute', 'hour', 'day', 'unknown'
                        )),
    valid_range         tstzrange NOT NULL,
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    knowledge_mode      text NOT NULL DEFAULT 'live' CHECK (knowledge_mode IN ('live', 'backfill_synthetic_tk')),
    -- WGS-84 & Multi-resolution Uber H3 BIGINT (r3..r7)
    lat                 double precision CHECK (lat IS NULL OR (lat >= -90.0 AND lat <= 90.0)),
    lon                 double precision CHECK (lon IS NULL OR (lon >= -180.0 AND lon <= 180.0)),
    geo_precision       text NOT NULL DEFAULT 'unknown' CHECK (geo_precision IN (
                            'point', 'admin2', 'admin1', 'country', 'centroid_fallback', 'unknown'
                        )),
    geo_radius_m        real CHECK (geo_radius_m IS NULL OR geo_radius_m >= 0.0),
    h3_r3               bigint CHECK (h3_r3 IS NULL OR h3_r3 > 0),
    h3_r4               bigint CHECK (h3_r4 IS NULL OR h3_r4 > 0),
    h3_r5               bigint CHECK (h3_r5 IS NULL OR h3_r5 > 0),
    h3_r6               bigint CHECK (h3_r6 IS NULL OR h3_r6 > 0),
    h3_r7               bigint CHECK (h3_r7 IS NULL OR h3_r7 > 0),
    summary             text,
    payload             jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload) = 'object'),
    -- Strict Bronze provenance
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    provenance_locator  jsonb NOT NULL CHECK (jsonb_typeof(provenance_locator) = 'object' AND provenance_locator <> '{}'::jsonb),
    UNIQUE (logical_key, revision_no),
    CHECK (neton_is_valid_half_open_range(valid_range)),
    CHECK ((lat IS NULL) = (lon IS NULL)),
    CHECK (
        (record_kind = 'assert' AND revision_no = 1 AND supersedes_id IS NULL)
        OR (record_kind IN ('supersede', 'retract') AND revision_no >= 2 AND supersedes_id IS NOT NULL)
    ),
    CHECK (supersedes_id IS NULL OR supersedes_id <> id),
    -- Prevent fine-grained H3 claims without coordinates
    CHECK (lat IS NOT NULL OR (h3_r3 IS NULL AND h3_r4 IS NULL AND h3_r5 IS NULL AND h3_r6 IS NULL AND h3_r7 IS NULL))
);

CREATE INDEX IF NOT EXISTS idx_events_replay_key
    ON events (logical_key, ingested_at DESC, revision_no DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_events_tk_valid
    ON events USING gist (valid_range, ingested_at);
CREATE INDEX IF NOT EXISTS idx_events_aoi_tk
    ON events (aoi_id, ingested_at DESC) WHERE aoi_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_type_tk
    ON events (event_type, ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_events_h3_r3 ON events (h3_r3, ingested_at DESC) WHERE h3_r3 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_h3_r5 ON events (h3_r5, ingested_at DESC) WHERE h3_r5 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_h3_r7 ON events (h3_r7, ingested_at DESC) WHERE h3_r7 IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_cluster_key ON events (cluster_key) WHERE cluster_key IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_events_artifact ON events (artifact_id);

DROP TRIGGER IF EXISTS trg_events_immutable ON events;
CREATE TRIGGER trg_events_immutable
    BEFORE UPDATE OR DELETE ON events
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 7. Typed Cross-Domain Event Links (Append-Only Bitemporal; NO generic RELATED_TO)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS event_links (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    logical_key         text NOT NULL CHECK (btrim(logical_key) <> ''),
    revision_no         integer NOT NULL CHECK (revision_no >= 1),
    record_kind         text NOT NULL CHECK (record_kind IN ('assert', 'supersede', 'retract')),
    supersedes_id       uuid REFERENCES event_links(id),
    src_event_id        uuid NOT NULL REFERENCES events(id),
    dst_event_id        uuid NOT NULL REFERENCES events(id),
    relation_type       text NOT NULL CHECK (relation_type IN (
                            'spatiotemporal_cooccurrence',
                            'corroborates',
                            'contradicts',
                            'same_incident_cluster',
                            'vessel_match_sar',
                            'dark_vessel_candidate',
                            'infrastructure_exposure',
                            'downstream_disruption',
                            'narrative_reference',
                            'cyber_infra_overlap'
                        )),
    score               real NOT NULL CHECK (score >= 0.0 AND score <= 1.0),
    method_version      text NOT NULL CHECK (btrim(method_version) <> ''),
    valid_range         tstzrange NOT NULL,
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    evidence            jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object' AND evidence <> '{}'::jsonb),
    UNIQUE (logical_key, revision_no),
    CHECK (src_event_id <> dst_event_id),
    CHECK (neton_is_valid_half_open_range(valid_range)),
    CHECK (
        (record_kind = 'assert' AND revision_no = 1 AND supersedes_id IS NULL)
        OR (record_kind IN ('supersede', 'retract') AND revision_no >= 2 AND supersedes_id IS NOT NULL)
    ),
    CHECK (supersedes_id IS NULL OR supersedes_id <> id)
);

CREATE INDEX IF NOT EXISTS idx_event_links_replay
    ON event_links (logical_key, ingested_at DESC, revision_no DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_event_links_src ON event_links (src_event_id, ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_event_links_dst ON event_links (dst_event_id, ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_event_links_type ON event_links (relation_type, ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_event_links_valid_gist ON event_links USING gist (valid_range);

DROP TRIGGER IF EXISTS trg_event_links_immutable ON event_links;
CREATE TRIGGER trg_event_links_immutable
    BEFORE UPDATE OR DELETE ON event_links
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 8. Sentinel-1 SAR Registry & Detections (AOI-clipped COG only)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sar_scenes (
    scene_id            text PRIMARY KEY CHECK (btrim(scene_id) <> ''),
    source_id           text NOT NULL REFERENCES sources(source_id),
    aoi_id              text NOT NULL REFERENCES aois(aoi_id),
    platform            text NOT NULL CHECK (platform IN ('S1A', 'S1B', 'S1C', 'S1D', 'UMBRA_SAMPLE', 'CAPELLA_SAMPLE', 'ICEYE_SAMPLE')),
    product_type        text NOT NULL CHECK (product_type IN ('GRD', 'SLC', 'OPEN_SAMPLE')),
    acquisition_mode    text NOT NULL CHECK (acquisition_mode IN ('IW', 'EW', 'SM', 'SAMPLE')),
    orbit_direction     text NOT NULL CHECK (orbit_direction IN ('ASCENDING', 'DESCENDING', 'UNKNOWN')),
    relative_orbit      integer CHECK (relative_orbit IS NULL OR relative_orbit > 0),
    polarization        text[] NOT NULL CHECK (cardinality(polarization) >= 1),
    acquired_at         timestamptz NOT NULL,
    available_at        timestamptz NOT NULL,
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    bbox_min_lon        double precision NOT NULL CHECK (bbox_min_lon >= -180.0 AND bbox_min_lon <= 180.0),
    bbox_min_lat        double precision NOT NULL CHECK (bbox_min_lat >= -90.0 AND bbox_min_lat <= 90.0),
    bbox_max_lon        double precision NOT NULL CHECK (bbox_max_lon >= -180.0 AND bbox_max_lon <= 180.0),
    bbox_max_lat        double precision NOT NULL CHECK (bbox_max_lat >= -90.0 AND bbox_max_lat <= 90.0),
    cog_relpath         text,
    cog_size_bytes      bigint CHECK (cog_size_bytes IS NULL OR cog_size_bytes >= 0),
    pixel_spacing_m     real CHECK (pixel_spacing_m IS NULL OR pixel_spacing_m > 0.0),
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    status              text NOT NULL DEFAULT 'registered' CHECK (status IN ('registered', 'clipped', 'processed', 'skipped', 'failed')),
    CHECK (bbox_min_lon < bbox_max_lon),
    CHECK (bbox_min_lat < bbox_max_lat),
    CHECK (available_at >= acquired_at)
);

CREATE INDEX IF NOT EXISTS idx_sar_scenes_aoi_acq ON sar_scenes (aoi_id, acquired_at DESC);

CREATE TABLE IF NOT EXISTS sar_detections (
    detection_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    scene_id            text NOT NULL REFERENCES sar_scenes(scene_id),
    event_id            uuid REFERENCES events(id),
    detector_version    text NOT NULL CHECK (btrim(detector_version) <> ''),
    detection_kind      text NOT NULL CHECK (detection_kind IN (
                            'ship_cfar', 'dark_vessel_candidate', 'aircraft_indicator',
                            'spill_slick', 'coherence_change'
                        )),
    lat                 double precision NOT NULL CHECK (lat >= -90.0 AND lat <= 90.0),
    lon                 double precision NOT NULL CHECK (lon >= -180.0 AND lon <= 180.0),
    h3_r5               bigint NOT NULL CHECK (h3_r5 > 0),
    h3_r7               bigint NOT NULL CHECK (h3_r7 > 0),
    est_length_m        real CHECK (est_length_m IS NULL OR est_length_m >= 0.0),
    est_width_m         real CHECK (est_width_m IS NULL OR est_width_m >= 0.0),
    snr_db              real,
    score               real NOT NULL CHECK (score >= 0.0 AND score <= 1.0),
    matched_entity_id   uuid REFERENCES entities(entity_id),
    pixel_bbox          int4range[] NOT NULL CHECK (cardinality(pixel_bbox) = 2),
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_sar_detections_scene ON sar_detections (scene_id);
CREATE INDEX IF NOT EXISTS idx_sar_detections_h3_r7 ON sar_detections (h3_r7, ingested_at DESC);

DROP TRIGGER IF EXISTS trg_sar_detections_immutable ON sar_detections;
CREATE TRIGGER trg_sar_detections_immutable
    BEFORE UPDATE OR DELETE ON sar_detections
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 9. Embeddings (Append-Only; Dimension-Checked for pgvector Compatibility)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS embeddings (
    embedding_id        uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    target_kind         text NOT NULL CHECK (target_kind IN ('event', 'event_cluster', 'entity', 'artifact')),
    target_id           text NOT NULL CHECK (btrim(target_id) <> ''),
    model_version       text NOT NULL CHECK (btrim(model_version) <> ''),
    dim                 integer NOT NULL CHECK (dim > 0 AND dim <= 4096),
    embedding           vector NOT NULL,
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    created_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (target_kind, target_id, model_version),
    CHECK (vector_dims(embedding) = dim)
);

CREATE INDEX IF NOT EXISTS idx_embeddings_target ON embeddings (target_kind, target_id);
CREATE INDEX IF NOT EXISTS idx_embeddings_model_created ON embeddings (model_version, created_at DESC);

DROP TRIGGER IF EXISTS trg_embeddings_immutable ON embeddings;
CREATE TRIGGER trg_embeddings_immutable
    BEFORE UPDATE OR DELETE ON embeddings
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 10. Transactional Outbox Queue (SKIP LOCKED Concurrency) & DLQ
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS outbox_jobs (
    id                  bigserial PRIMARY KEY,
    job_type            text NOT NULL CHECK (btrim(job_type) <> ''),
    idempotency_key     text NOT NULL UNIQUE CHECK (btrim(idempotency_key) <> ''),
    payload             jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(payload) = 'object'),
    status              text NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'processing', 'succeeded', 'failed', 'dead')),
    priority            smallint NOT NULL DEFAULT 100 CHECK (priority >= 0),
    attempts            integer NOT NULL DEFAULT 0 CHECK (attempts >= 0),
    max_attempts        integer NOT NULL DEFAULT 5 CHECK (max_attempts >= 1),
    available_at        timestamptz NOT NULL DEFAULT clock_timestamp(),
    locked_by           text,
    locked_at           timestamptz,
    completed_at        timestamptz,
    last_error          text,
    created_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    updated_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (attempts <= max_attempts + 1)
);

CREATE INDEX IF NOT EXISTS idx_outbox_pending
    ON outbox_jobs (priority ASC, available_at ASC, id ASC)
    WHERE status = 'pending';

CREATE TABLE IF NOT EXISTS dlq_events (
    id                  bigserial PRIMARY KEY,
    outbox_job_id       bigint REFERENCES outbox_jobs(id),
    source_id           text REFERENCES sources(source_id),
    artifact_id         char(64) REFERENCES artifacts(artifact_id),
    error_class         text NOT NULL CHECK (btrim(error_class) <> ''),
    error_message       text NOT NULL,
    retryable           boolean NOT NULL DEFAULT false,
    raw_snippet         text,
    context             jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(context) = 'object'),
    resolved_at         timestamptz,
    created_at          timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_dlq_unresolved
    ON dlq_events (created_at DESC) WHERE resolved_at IS NULL;

-- ---------------------------------------------------------------------------
-- 11. ML Experiments Ledger (Append-Only; Guards Against Trivial Train/Eval Overlap)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS experiments (
    experiment_id       uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    run_name            text NOT NULL CHECK (btrim(run_name) <> ''),
    model_family        text NOT NULL CHECK (btrim(model_family) <> ''),
    baseline_tier       text NOT NULL CHECK (baseline_tier IN ('baseline_a', 'baseline_b', 'model_c', 'model_d')),
    target_definition   text NOT NULL CHECK (btrim(target_definition) <> ''),
    horizon             text NOT NULL CHECK (horizon IN ('6h', '24h', '3d', '7d', '14d')),
    cv_scheme           text NOT NULL CHECK (btrim(cv_scheme) <> ''),
    fold_index          integer NOT NULL CHECK (fold_index >= 0),
    train_window        tstzrange NOT NULL,
    eval_window         tstzrange NOT NULL,
    purge_gap           interval NOT NULL CHECK (purge_gap >= interval '0'),
    embargo_gap         interval NOT NULL CHECK (embargo_gap >= interval '0'),
    pr_auc              double precision CHECK (pr_auc IS NULL OR (pr_auc >= 0.0 AND pr_auc <= 1.0)),
    brier_score         double precision CHECK (brier_score IS NULL OR (brier_score >= 0.0 AND brier_score <= 1.0)),
    log_loss            double precision CHECK (log_loss IS NULL OR log_loss >= 0.0),
    false_alarms_per_day double precision CHECK (false_alarms_per_day IS NULL OR false_alarms_per_day >= 0.0),
    calibration_summary jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(calibration_summary) = 'object'),
    feature_set         jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(feature_set) = 'object'),
    config_json         jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(config_json) = 'object'),
    git_commit          text,
    created_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (neton_is_valid_half_open_range(train_window)),
    CHECK (neton_is_valid_half_open_range(eval_window)),
    CHECK (NOT upper_inf(train_window) AND NOT upper_inf(eval_window)),
    CHECK (upper(train_window) <= lower(eval_window))
);

CREATE INDEX IF NOT EXISTS idx_experiments_horizon_tier
    ON experiments (horizon, baseline_tier, created_at DESC);

DROP TRIGGER IF EXISTS trg_experiments_immutable ON experiments;
CREATE TRIGGER trg_experiments_immutable
    BEFORE UPDATE OR DELETE ON experiments
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 12. Canonical Dual-Time Replay Functions: G(T_v, T_k)
-- ---------------------------------------------------------------------------
-- Anti-resurrection ordering:
--   1. Filter ingested_at <= p_tk
--   2. DISTINCT ON (logical_key) ORDER BY (ingested_at DESC, revision_no DESC, id DESC)
--   3. Exclude record_kind = 'retract'
--   4. Filter valid_range @> p_tv (or overlaps [p_tv_start, p_tv_end))

CREATE OR REPLACE FUNCTION neton_events_at(
    p_tv timestamptz,
    p_tk timestamptz,
    p_aoi_id text DEFAULT NULL
)
RETURNS SETOF events
LANGUAGE sql
STABLE
AS $$
    WITH latest_known AS (
        SELECT DISTINCT ON (e.logical_key) e.*
        FROM events e
        WHERE e.ingested_at <= p_tk
        ORDER BY e.logical_key, e.ingested_at DESC, e.revision_no DESC, e.id DESC
    )
    SELECT lk.*
    FROM latest_known lk
    WHERE lk.record_kind <> 'retract'
      AND lk.valid_range @> p_tv
      AND (p_aoi_id IS NULL OR lk.aoi_id = p_aoi_id)
    ORDER BY lk.event_time ASC, lk.logical_key ASC, lk.id ASC;
$$;

CREATE OR REPLACE FUNCTION neton_events_window(
    p_tv_start timestamptz,
    p_tv_end timestamptz,
    p_tk timestamptz,
    p_aoi_id text DEFAULT NULL
)
RETURNS SETOF events
LANGUAGE sql
STABLE
AS $$
    WITH latest_known AS (
        SELECT DISTINCT ON (e.logical_key) e.*
        FROM events e
        WHERE e.ingested_at <= p_tk
        ORDER BY e.logical_key, e.ingested_at DESC, e.revision_no DESC, e.id DESC
    )
    SELECT lk.*
    FROM latest_known lk
    WHERE lk.record_kind <> 'retract'
      AND lk.valid_range && tstzrange(p_tv_start, p_tv_end, '[)')
      AND (p_aoi_id IS NULL OR lk.aoi_id = p_aoi_id)
    ORDER BY lk.event_time ASC, lk.logical_key ASC, lk.id ASC;
$$;

CREATE OR REPLACE FUNCTION neton_event_links_at(
    p_tv timestamptz,
    p_tk timestamptz,
    p_aoi_id text DEFAULT NULL
)
RETURNS SETOF event_links
LANGUAGE sql
STABLE
AS $$
    WITH active_events AS (
        SELECT ne.logical_key, ne.id
        FROM neton_events_at(p_tv, p_tk, p_aoi_id) ne
    ),
    latest_links AS (
        SELECT DISTINCT ON (el.logical_key) el.*
        FROM event_links el
        WHERE el.ingested_at <= p_tk
        ORDER BY el.logical_key, el.ingested_at DESC, el.revision_no DESC, el.id DESC
    )
    SELECT ll.*
    FROM latest_links ll
    JOIN events src_ev ON src_ev.id = ll.src_event_id AND src_ev.ingested_at <= p_tk
    JOIN events dst_ev ON dst_ev.id = ll.dst_event_id AND dst_ev.ingested_at <= p_tk
    JOIN active_events ae_src ON ae_src.logical_key = src_ev.logical_key
    JOIN active_events ae_dst ON ae_dst.logical_key = dst_ev.logical_key
    WHERE ll.record_kind <> 'retract'
      AND ll.valid_range @> p_tv
    ORDER BY ll.logical_key ASC, ll.id ASC;
$$;
