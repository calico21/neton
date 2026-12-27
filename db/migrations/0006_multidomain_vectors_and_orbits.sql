-- Neton Migration 0006: Multi-Domain Vector Geometries, Satellite Orbits, Cyber Advisories
-- Idempotent migration applied after 0001..0005 via db.migrate.

-- ---------------------------------------------------------------------------
-- 1. Vector Corridors & Zones (LineString / MultiLineString / Polygon GeoJSON)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS infra_geometries (
    geom_id         text PRIMARY KEY CHECK (btrim(geom_id) <> ''),
    source_id       text NOT NULL REFERENCES sources(source_id),
    aoi_id          text REFERENCES aois(aoi_id),
    layer_type      text NOT NULL CHECK (layer_type IN (
                        'power_line', 'pipeline', 'submarine_cable', 'rail',
                        'highway', 'anchorage', 'military_zone', 'shipping_lane',
                        'comms_line', 'waterway_dock'
                    )),
    name            text,
    geometry_json   jsonb NOT NULL CHECK (jsonb_typeof(geometry_json) = 'object'),
    properties      jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(properties) = 'object'),
    bbox_min_lon    double precision CHECK (bbox_min_lon IS NULL OR (bbox_min_lon >= -180.0 AND bbox_min_lon <= 180.0)),
    bbox_min_lat    double precision CHECK (bbox_min_lat IS NULL OR (bbox_min_lat >= -90.0 AND bbox_min_lat <= 90.0)),
    bbox_max_lon    double precision CHECK (bbox_max_lon IS NULL OR (bbox_max_lon >= -180.0 AND bbox_max_lon <= 180.0)),
    bbox_max_lat    double precision CHECK (bbox_max_lat IS NULL OR (bbox_max_lat >= -90.0 AND bbox_max_lat <= 90.0)),
    artifact_id     char(64) NOT NULL REFERENCES artifacts(artifact_id),
    ingested_at     timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_infra_geometries_layer_tk
    ON infra_geometries (layer_type, aoi_id, ingested_at DESC);

DROP TRIGGER IF EXISTS trg_infra_geometries_immutable ON infra_geometries;
CREATE TRIGGER trg_infra_geometries_immutable
    BEFORE UPDATE OR DELETE ON infra_geometries
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 2. Satellite Orbital TLEs (Immutable append-only; propagated via sgp4)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS satellite_tles (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    norad_id        integer NOT NULL CHECK (norad_id > 0),
    name            text NOT NULL CHECK (btrim(name) <> ''),
    constellation   text NOT NULL DEFAULT 'eo' CHECK (btrim(constellation) <> ''),
    line1           text NOT NULL CHECK (length(btrim(line1)) >= 60),
    line2           text NOT NULL CHECK (length(btrim(line2)) >= 60),
    epoch           timestamptz NOT NULL,
    artifact_id     char(64) NOT NULL REFERENCES artifacts(artifact_id),
    ingested_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    UNIQUE (norad_id, epoch)
);

CREATE INDEX IF NOT EXISTS idx_satellite_tles_lookup
    ON satellite_tles (norad_id, ingested_at DESC, epoch DESC);

DROP TRIGGER IF EXISTS trg_satellite_tles_immutable ON satellite_tles;
CREATE TRIGGER trg_satellite_tles_immutable
    BEFORE UPDATE OR DELETE ON satellite_tles
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 3. Global Cyber Advisories (CISA KEV / non-street-located intel)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS cyber_advisories (
    advisory_id     text PRIMARY KEY CHECK (btrim(advisory_id) <> ''),
    source_id       text NOT NULL REFERENCES sources(source_id),
    title           text NOT NULL CHECK (btrim(title) <> ''),
    vendor          text,
    product         text,
    date_added      date,
    due_date        date,
    ransomware_use  text,
    severity        text NOT NULL DEFAULT 'high',
    summary         text,
    metadata        jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    artifact_id     char(64) NOT NULL REFERENCES artifacts(artifact_id),
    ingested_at     timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_cyber_advisories_date_tk
    ON cyber_advisories (date_added DESC NULLS LAST, ingested_at DESC);

DROP TRIGGER IF EXISTS trg_cyber_advisories_immutable ON cyber_advisories;
CREATE TRIGGER trg_cyber_advisories_immutable
    BEFORE UPDATE OR DELETE ON cyber_advisories
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- ---------------------------------------------------------------------------
-- 4. Expand Allowed Silver Datasets & Event Types
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'silver_partitions_dataset_check'
          AND conrelid = 'silver_partitions'::regclass
    ) THEN
        ALTER TABLE silver_partitions DROP CONSTRAINT silver_partitions_dataset_check;
    END IF;
    ALTER TABLE silver_partitions
        ADD CONSTRAINT silver_partitions_dataset_check CHECK (
            dataset IN (
                'opensky_states', 'ais_positions', 'ais_static',
                'digitraffic_ais', 'weather_grid', 'air_quality_grid',
                'cyber_outages', 'sar_detections_silver'
            )
        );
END
$$;

DO $$
BEGIN
    IF EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'events_event_type_check'
          AND conrelid = 'events'::regclass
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
                'port_congestion', 'sanctions_notice'
            )
        );
END
$$;
