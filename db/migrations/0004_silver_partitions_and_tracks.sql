-- Neton Migration 0004: Immutable Silver Parquet Partition Manifest (ADR-0002)
-- Idempotent migration applied after 0001..0003 via db.migrate.

CREATE TABLE IF NOT EXISTS silver_partitions (
    id              uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    dataset         text NOT NULL CHECK (dataset IN ('opensky_states', 'ais_positions', 'ais_static')),
    source_id       text NOT NULL REFERENCES sources(source_id),
    artifact_id     char(64) NOT NULL REFERENCES artifacts(artifact_id),
    aoi_id          text NOT NULL REFERENCES aois(aoi_id),
    relpath         text NOT NULL UNIQUE CHECK (btrim(relpath) <> ''),
    sha256          char(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    byte_size       bigint NOT NULL CHECK (byte_size > 0),
    row_count       integer NOT NULL CHECK (row_count >= 0),
    min_event_time  timestamptz,
    max_event_time  timestamptz,
    ingested_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    schema_version  text NOT NULL DEFAULT 'v1' CHECK (btrim(schema_version) <> ''),
    metadata        jsonb NOT NULL DEFAULT '{}'::jsonb CHECK (jsonb_typeof(metadata) = 'object'),
    UNIQUE (dataset, artifact_id, schema_version),
    CHECK (
        (min_event_time IS NULL AND max_event_time IS NULL)
        OR (min_event_time IS NOT NULL AND max_event_time IS NOT NULL AND min_event_time <= max_event_time)
    )
);

CREATE INDEX IF NOT EXISTS idx_silver_partitions_replay
    ON silver_partitions (dataset, aoi_id, ingested_at DESC, min_event_time, max_event_time);

CREATE INDEX IF NOT EXISTS idx_silver_partitions_artifact
    ON silver_partitions (artifact_id);

DROP TRIGGER IF EXISTS trg_silver_partitions_immutable ON silver_partitions;
CREATE TRIGGER trg_silver_partitions_immutable
    BEFORE UPDATE OR DELETE ON silver_partitions
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- Canonical Dual-Time Partition Manifest Lookup (prevents reading future or uncommitted Parquet)
CREATE OR REPLACE FUNCTION neton_silver_partitions_at(
    p_dataset text,
    p_tk timestamptz,
    p_tv_start timestamptz DEFAULT NULL,
    p_tv_end timestamptz DEFAULT NULL,
    p_aoi_id text DEFAULT NULL
)
RETURNS SETOF silver_partitions
LANGUAGE sql
STABLE
AS $$
    SELECT sp.*
    FROM silver_partitions sp
    WHERE sp.dataset = p_dataset
      AND sp.ingested_at <= p_tk
      AND (p_aoi_id IS NULL OR sp.aoi_id = p_aoi_id)
      AND (
          p_tv_start IS NULL
          OR sp.max_event_time IS NULL
          OR sp.max_event_time >= p_tv_start
      )
      AND (
          p_tv_end IS NULL
          OR sp.min_event_time IS NULL
          OR sp.min_event_time < p_tv_end
      )
    ORDER BY sp.ingested_at ASC, sp.relpath ASC;
$$;
