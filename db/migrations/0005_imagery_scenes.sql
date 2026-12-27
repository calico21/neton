-- Neton Migration 0005: Immutable Optical Satellite Imagery Scenes Registry (Sentinel-2 L2A)
-- Separate from `sar_scenes` so Sentinel-1 SAR physics constraints remain clean.

CREATE TABLE IF NOT EXISTS imagery_scenes (
    scene_id             text PRIMARY KEY CHECK (btrim(scene_id) <> ''),
    source_id            text NOT NULL REFERENCES sources(source_id),
    aoi_id               text NOT NULL REFERENCES aois(aoi_id),
    collection           text NOT NULL CHECK (btrim(collection) <> ''),
    platform             text NOT NULL CHECK (btrim(platform) <> ''),
    acquisition_time     timestamptz NOT NULL,
    cloud_cover_pct      real CHECK (cloud_cover_pct IS NULL OR (cloud_cover_pct >= 0.0 AND cloud_cover_pct <= 100.0)),
    bbox_min_lon         double precision NOT NULL CHECK (bbox_min_lon >= -180.0 AND bbox_min_lon <= 180.0),
    bbox_min_lat         double precision NOT NULL CHECK (bbox_min_lat >= -90.0 AND bbox_min_lat <= 90.0),
    bbox_max_lon         double precision NOT NULL CHECK (bbox_max_lon >= -180.0 AND bbox_max_lon <= 180.0),
    bbox_max_lat         double precision NOT NULL CHECK (bbox_max_lat >= -90.0 AND bbox_max_lat <= 90.0),
    content_type         text NOT NULL CHECK (content_type IN ('image/jpeg', 'image/png', 'image/webp')),
    byte_size            bigint NOT NULL CHECK (byte_size > 0),
    artifact_id          char(64) NOT NULL REFERENCES artifacts(artifact_id),
    metadata_artifact_id char(64) NOT NULL REFERENCES artifacts(artifact_id),
    ingested_at          timestamptz NOT NULL DEFAULT clock_timestamp(),
    CHECK (bbox_min_lon < bbox_max_lon),
    CHECK (bbox_min_lat < bbox_max_lat)
);

CREATE INDEX IF NOT EXISTS idx_imagery_scenes_aoi_tk
    ON imagery_scenes (aoi_id, acquisition_time DESC, ingested_at DESC);

DROP TRIGGER IF EXISTS trg_imagery_scenes_immutable ON imagery_scenes;
CREATE TRIGGER trg_imagery_scenes_immutable
    BEFORE UPDATE OR DELETE ON imagery_scenes
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();
