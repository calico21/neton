-- Neton Migration 0007: Full 8-Domain Registry, Sanctions, Intel Feed, Fusion Alerts & Corporate/Macro Silver Support
-- Note: 0006_multidomain_vectors_and_orbits.sql is already applied (SHA-256 immutable).
-- This migration is idempotent and leaves 0001..0006 completely untouched.

-- ---------------------------------------------------------------------------
-- 1. Extend `sources` registry with licensing, lag, auth, ring & status metadata
-- ---------------------------------------------------------------------------
ALTER TABLE sources
    ADD COLUMN IF NOT EXISTS ring text NOT NULL DEFAULT 'ring1_core',
    ADD COLUMN IF NOT EXISTS license_spdx text NOT NULL DEFAULT 'UNSPECIFIED',
    ADD COLUMN IF NOT EXISTS non_commercial_only boolean NOT NULL DEFAULT false,
    ADD COLUMN IF NOT EXISTS redistribution_allowed boolean NOT NULL DEFAULT true,
    ADD COLUMN IF NOT EXISTS expected_lag_sec integer NOT NULL DEFAULT 0,
    ADD COLUMN IF NOT EXISTS auth_env_vars text[] NOT NULL DEFAULT ARRAY[]::text[],
    ADD COLUMN IF NOT EXISTS operational_status text NOT NULL DEFAULT 'active',
    ADD COLUMN IF NOT EXISTS notes text;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'sources_domain_check' AND conrelid = 'sources'::regclass
    ) THEN
        ALTER TABLE sources DROP CONSTRAINT sources_domain_check;
    END IF;
    ALTER TABLE sources
        ADD CONSTRAINT sources_domain_check CHECK (
            domain IN (
                -- legacy domain labels kept for 0001..0006 compatibility
                'transponder', 'earth_sensor', 'satellite_sar', 'satellite_eo',
                'event_stream', 'cyber_infra', 'static_infra', 'weather_grid',
                'internal_fusion',
                -- 8-domain mega-phase taxonomy
                'maritime', 'aviation', 'space', 'earth',
                'infra', 'geopolitics', 'cyber', 'macro'
            )
        );

    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'sources_operational_status_check' AND conrelid = 'sources'::regclass
    ) THEN
        ALTER TABLE sources DROP CONSTRAINT sources_operational_status_check;
    END IF;
    ALTER TABLE sources
        ADD CONSTRAINT sources_operational_status_check CHECK (
            operational_status IN (
                'active', 'auth_gated', 'sunset', 'maintenance', 'blocked', 'rate_limited', 'unconfirmed'
            )
        );

    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'sources_license_tier_check' AND conrelid = 'sources'::regclass
    ) THEN
        ALTER TABLE sources DROP CONSTRAINT sources_license_tier_check;
    END IF;
    ALTER TABLE sources
        ADD CONSTRAINT sources_license_tier_check CHECK (
            license_tier IN (
                'free_public', 'free_key_gated', 'non_commercial', 'open_sample', 'internal', 'mixed'
            )
        );
END
$$;

-- ---------------------------------------------------------------------------
-- 2. Extend `infra_geometries` and `satellite_tles` additively (safe for existing rows)
-- ---------------------------------------------------------------------------
ALTER TABLE infra_geometries
    ADD COLUMN IF NOT EXISTS h3_cells bigint[] NOT NULL DEFAULT ARRAY[]::bigint[],
    ADD COLUMN IF NOT EXISTS valid_range tstzrange;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'infra_geometries_layer_type_check' AND conrelid = 'infra_geometries'::regclass
    ) THEN
        ALTER TABLE infra_geometries DROP CONSTRAINT infra_geometries_layer_type_check;
    END IF;
    ALTER TABLE infra_geometries
        ADD CONSTRAINT infra_geometries_layer_type_check CHECK (
            layer_type IN (
                'power_line', 'pipeline', 'submarine_cable', 'rail',
                'highway', 'anchorage', 'military_zone', 'shipping_lane',
                'comms_line', 'waterway_dock', 'lng_terminal', 'power_plant_zone',
                'frontline', 'weather_alert_zone', 'landing_point', 'bathymetry_meta'
            )
        );
END
$$;

ALTER TABLE satellite_tles
    ADD COLUMN IF NOT EXISTS metadata jsonb NOT NULL DEFAULT '{}'::jsonb;

-- ---------------------------------------------------------------------------
-- 3. Expand `entities.entity_type` & `entity_identifiers.id_scheme`
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'entities_entity_type_check' AND conrelid = 'entities'::regclass
    ) THEN
        ALTER TABLE entities DROP CONSTRAINT entities_entity_type_check;
    END IF;
    ALTER TABLE entities
        ADD CONSTRAINT entities_entity_type_check CHECK (
            entity_type IN (
                'port', 'chokepoint', 'airport', 'power_plant',
                'substation', 'refinery', 'pipeline_node', 'anchorage',
                'vessel', 'aircraft', 'satellite', 'asn',
                'cyber_asset', 'admin_region', 'facility',
                'company', 'person', 'organization', 'lng_terminal',
                'landing_point', 'camera', 'sdr_receiver', 'military_zone',
                'helipad', 'shipyard', 'dock', 'country', 'energy_plant'
            )
        );

    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'entity_identifiers_id_scheme_check' AND conrelid = 'entity_identifiers'::regclass
    ) THEN
        ALTER TABLE entity_identifiers DROP CONSTRAINT entity_identifiers_id_scheme_check;
    END IF;
    ALTER TABLE entity_identifiers
        ADD CONSTRAINT entity_identifiers_id_scheme_check CHECK (
            id_scheme IN (
                'IMO', 'MMSI', 'ICAO24', 'UNLOCODE', 'ICAO', 'IATA',
                'QID', 'OSM_ID', 'ASN', 'CVE', 'CISA_KEV', 'NORAD', 'CUSTOM',
                'LEI', 'CIK', 'TICKER', 'ISIN', 'CUSIP', 'OFAC_ID',
                'OPENSANCTIONS_ID', 'PORTWATCH_ID', 'SATNOGS_ID', 'CAMERA_ID', 'SDR_ID'
            )
        );
END
$$;

-- ---------------------------------------------------------------------------
-- 4. Corporate / Ownership / Alias Assertions (Append-Only Bitemporal)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS corporate_edges (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    logical_key         text NOT NULL CHECK (btrim(logical_key) <> ''),
    src_entity_id       uuid NOT NULL REFERENCES entities(entity_id),
    dst_entity_id       uuid REFERENCES entities(entity_id),
    relation_type       text NOT NULL CHECK (relation_type IN (
                            'TRADED_AS', 'DIRECT_PARENT', 'ULTIMATE_PARENT',
                            'OPERATES', 'SANCTIONED_ALIAS', 'LANDING_POINT_OF', 'SUBSIDIARY_OF'
                        )),
    label_value         text,
    valid_range         tstzrange NOT NULL DEFAULT tstzrange(clock_timestamp(), NULL, '[)'),
    properties          jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(properties) = 'object'),
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (logical_key, ingested_at)
);

CREATE INDEX IF NOT EXISTS idx_corporate_edges_src
    ON corporate_edges (src_entity_id, ingested_at DESC);

DROP TRIGGER IF EXISTS trg_corporate_edges_immutable ON corporate_edges;
CREATE TRIGGER trg_corporate_edges_immutable
    BEFORE UPDATE OR DELETE ON corporate_edges
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 5. Sanction Entries (OpenSanctions / OFAC SDN — Append-Only Bitemporal)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS sanction_entries (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    entry_key           text NOT NULL CHECK (btrim(entry_key) <> ''),
    entity_id           uuid REFERENCES entities(entity_id),
    dataset             text NOT NULL CHECK (btrim(dataset) <> ''),
    authority           text,
    schema_type         text NOT NULL DEFAULT 'LegalEntity',
    caption             text NOT NULL CHECK (btrim(caption) <> ''),
    programs            text[] NOT NULL DEFAULT ARRAY[]::text[],
    countries           text[] NOT NULL DEFAULT ARRAY[]::text[],
    identifiers         jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(identifiers) = 'object'),
    raw_id              text NOT NULL CHECK (btrim(raw_id) <> ''),
    valid_range         tstzrange NOT NULL DEFAULT tstzrange(clock_timestamp(), NULL, '[)'),
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (entry_key)
);

CREATE INDEX IF NOT EXISTS idx_sanction_entries_tk
    ON sanction_entries (dataset, ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_sanction_entries_entity
    ON sanction_entries (entity_id) WHERE entity_id IS NOT NULL;
CREATE INDEX IF NOT EXISTS idx_sanction_entries_ids_gin
    ON sanction_entries USING gin (identifiers);

DROP TRIGGER IF EXISTS trg_sanction_entries_immutable ON sanction_entries;
CREATE TRIGGER trg_sanction_entries_immutable
    BEFORE UPDATE OR DELETE ON sanction_entries
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 6. Unified Non-Point Global Intel Feed Items (Append-Only Bitemporal)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS feed_items (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    logical_key         text NOT NULL UNIQUE CHECK (btrim(logical_key) <> ''),
    source_id           text NOT NULL REFERENCES sources(source_id),
    domain              text NOT NULL CHECK (btrim(domain) <> ''),
    severity            text NOT NULL DEFAULT 'info' CHECK (severity IN ('info', 'low', 'medium', 'high', 'critical')),
    title               text NOT NULL CHECK (btrim(title) <> ''),
    summary             text,
    url                 text,
    tags                text[] NOT NULL DEFAULT ARRAY[]::text[],
    related_entity_ids  uuid[] NOT NULL DEFAULT ARRAY[]::uuid[],
    source_event_time   timestamptz NOT NULL,
    metadata            jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_feed_items_time_tk
    ON feed_items (source_event_time DESC, ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_feed_items_domain_tk
    ON feed_items (domain, ingested_at DESC);

DROP TRIGGER IF EXISTS trg_feed_items_immutable ON feed_items;
CREATE TRIGGER trg_feed_items_immutable
    BEFORE UPDATE OR DELETE ON feed_items
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 7. Deterministic Cross-Domain Fusion Alerts (Append-Only Bitemporal)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS fusion_alerts (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    alert_key           text NOT NULL UNIQUE CHECK (btrim(alert_key) <> ''),
    alert_type          text NOT NULL CHECK (alert_type IN (
                            'tanker_racetrack_orbit', 'isr_awacs_loiter', 'emergency_squawk',
                            'ew_jamming_candidate', 'cable_exposure_alert',
                            'sanctioned_or_dark_vessel', 'energy_stress_signal', 'h3_convergence'
                        )),
    severity            text NOT NULL CHECK (severity IN ('info', 'low', 'medium', 'high', 'critical')),
    score               real NOT NULL CHECK (score >= 0.0 AND score <= 100.0),
    title               text NOT NULL CHECK (btrim(title) <> ''),
    summary             text,
    aoi_id              text REFERENCES aois(aoi_id),
    h3_r5               bigint CHECK (h3_r5 IS NULL OR h3_r5 > 0),
    lat                 double precision CHECK (lat IS NULL OR (lat >= -90.0 AND lat <= 90.0)),
    lon                 double precision CHECK (lon IS NULL OR (lon >= -180.0 AND lon <= 180.0)),
    valid_range         tstzrange NOT NULL,
    evidence            jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(evidence) = 'object'),
    suppressed_reason   text,
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (neton_is_valid_half_open_range(valid_range))
);

CREATE INDEX IF NOT EXISTS idx_fusion_alerts_tk
    ON fusion_alerts (ingested_at DESC, severity);
CREATE INDEX IF NOT EXISTS idx_fusion_alerts_h3
    ON fusion_alerts (h3_r5, ingested_at DESC) WHERE h3_r5 IS NOT NULL;

DROP TRIGGER IF EXISTS trg_fusion_alerts_immutable ON fusion_alerts;
CREATE TRIGGER trg_fusion_alerts_immutable
    BEFORE UPDATE OR DELETE ON fusion_alerts
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 8. Scheduler / Collector Run Observability Log (Append-Only)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS collector_runs (
    id                  bigserial PRIMARY KEY,
    source_id           text NOT NULL REFERENCES sources(source_id),
    status              text NOT NULL CHECK (status IN (
                            'ok', 'skipped_auth', 'skipped_blocked', 'skipped_sunset',
                            'skipped_maintenance', 'skipped_commercial', 'rate_limited', 'error'
                        )),
    http_status         integer,
    rows_in             integer NOT NULL DEFAULT 0,
    rows_written        integer NOT NULL DEFAULT 0,
    duration_ms         integer NOT NULL DEFAULT 0,
    error_msg           text,
    started_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    finished_at         timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_collector_runs_source_finished
    ON collector_runs (source_id, finished_at DESC);

-- ---------------------------------------------------------------------------
-- 9. Expand Allowed Silver Datasets & Event Types
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'silver_partitions_dataset_check' AND conrelid = 'silver_partitions'::regclass
    ) THEN
        ALTER TABLE silver_partitions DROP CONSTRAINT silver_partitions_dataset_check;
    END IF;
    ALTER TABLE silver_partitions
        ADD CONSTRAINT silver_partitions_dataset_check CHECK (
            dataset IN (
                'opensky_states', 'ais_positions', 'ais_static',
                'digitraffic_ais', 'adsb_states', 'adsb_datalink',
                'gpsjam_h3', 'space_weather', 'weather_grid',
                'air_quality_grid', 'energy_grid', 'macro_vintages',
                'market_ohlcv', 'cftc_cot', 'cyber_outages',
                'sar_detections_silver'
            )
        );

    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'events_event_type_check' AND conrelid = 'events'::regclass
    ) THEN
        ALTER TABLE events DROP CONSTRAINT events_event_type_check;
    END IF;
    ALTER TABLE events
        ADD CONSTRAINT events_event_type_check CHECK (
            event_type IN (
                'earthquake', 'thermal_anomaly', 'wildfire', 'weather_alert',
                'grid_outage', 'news_incident', 'conflict_event', 'advisory',
                'ais_anomaly', 'adsb_anomaly', 'vessel_detection_sar',
                'dark_vessel_candidate', 'spill_candidate_sar', 'ccd_change_sar',
                'cyber_kev', 'cyber_outage', 'internet_outage',
                'port_congestion', 'sanctions_notice',
                'geomagnetic_storm', 'disaster_alert', 'natural_event',
                'gnss_jamming', 'military_flight_anomaly', 'radiation_sample',
                'energy_stress', 'corporate_filing', 'macro_release'
            )
        );
END
$$;
