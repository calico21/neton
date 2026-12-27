-- Neton Migration 0003: Schema Migrations Ledger, Cluster Metadata & event_entity_links
-- Idempotent migration applied after 0001_neton_core.sql and 0002_bitemporal_hardening.sql.

-- ---------------------------------------------------------------------------
-- 1. Schema Migrations Tracking Table
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS schema_migrations (
    version     text PRIMARY KEY CHECK (btrim(version) <> ''),
    sha256      char(64) NOT NULL CHECK (sha256 ~ '^[0-9a-f]{64}$'),
    applied_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- ---------------------------------------------------------------------------
-- 2. Extend event_clusters with representative_event_id & 64-bit SimHash
-- ---------------------------------------------------------------------------
ALTER TABLE event_clusters
    ADD COLUMN IF NOT EXISTS representative_event_id uuid REFERENCES events(id);

ALTER TABLE event_clusters
    ADD COLUMN IF NOT EXISTS signature_simhash64 bigint;

CREATE INDEX IF NOT EXISTS idx_event_clusters_rep_event
    ON event_clusters (representative_event_id)
    WHERE representative_event_id IS NOT NULL;

CREATE INDEX IF NOT EXISTS idx_event_clusters_simhash
    ON event_clusters (h3_r5, signature_simhash64, ingested_at DESC)
    WHERE signature_simhash64 IS NOT NULL;

-- ---------------------------------------------------------------------------
-- 3. Immutable Bitemporal Event -> Entity Links (no entity UUID hacks in event_links)
-- ---------------------------------------------------------------------------
CREATE TABLE IF NOT EXISTS event_entity_links (
    id                  uuid PRIMARY KEY DEFAULT gen_random_uuid(),
    logical_key         text NOT NULL CHECK (btrim(logical_key) <> ''),
    revision_no         integer NOT NULL CHECK (revision_no >= 1),
    record_kind         text NOT NULL CHECK (record_kind IN ('assert', 'supersede', 'retract')),
    supersedes_id       uuid REFERENCES event_entity_links(id),
    event_id            uuid NOT NULL REFERENCES events(id),
    entity_id           uuid NOT NULL REFERENCES entities(entity_id),
    relation_type       text NOT NULL CHECK (relation_type IN (
                            'infrastructure_exposure',
                            'cyber_infra_overlap',
                            'vessel_match_sar',
                            'narrative_reference',
                            'downstream_disruption'
                        )),
    score               real NOT NULL CHECK (score >= 0.0 AND score <= 1.0),
    method_version      text NOT NULL CHECK (btrim(method_version) <> ''),
    valid_range         tstzrange NOT NULL,
    ingested_at         timestamptz NOT NULL DEFAULT clock_timestamp(),
    artifact_id         char(64) NOT NULL REFERENCES artifacts(artifact_id),
    evidence            jsonb NOT NULL CHECK (jsonb_typeof(evidence) = 'object' AND evidence <> '{}'::jsonb),
    UNIQUE (logical_key, revision_no),
    UNIQUE (logical_key, id),
    FOREIGN KEY (logical_key, supersedes_id) REFERENCES event_entity_links (logical_key, id),
    CHECK (neton_is_valid_half_open_range(valid_range)),
    CHECK (
        (record_kind = 'assert' AND revision_no = 1 AND supersedes_id IS NULL)
        OR (record_kind IN ('supersede', 'retract') AND revision_no >= 2 AND supersedes_id IS NOT NULL)
    ),
    CHECK (supersedes_id IS NULL OR supersedes_id <> id)
);

CREATE INDEX IF NOT EXISTS idx_event_entity_links_replay
    ON event_entity_links (logical_key, ingested_at DESC, revision_no DESC, id DESC);
CREATE INDEX IF NOT EXISTS idx_event_entity_links_event
    ON event_entity_links (event_id, ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_event_entity_links_entity
    ON event_entity_links (entity_id, ingested_at DESC);
CREATE INDEX IF NOT EXISTS idx_event_entity_links_valid_gist
    ON event_entity_links USING gist (valid_range);

DROP TRIGGER IF EXISTS trg_event_entity_links_immutable ON event_entity_links;
CREATE TRIGGER trg_event_entity_links_immutable
    BEFORE UPDATE OR DELETE ON event_entity_links
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

DROP TRIGGER IF EXISTS trg_event_entity_links_supersede_chain ON event_entity_links;
CREATE TRIGGER trg_event_entity_links_supersede_chain
    BEFORE INSERT ON event_entity_links
    FOR EACH ROW EXECUTE FUNCTION neton_enforce_supersede_chain();

-- ---------------------------------------------------------------------------
-- 4. Replay Functions for event_clusters and event_entity_links (ADR-0006 pinning)
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION neton_event_entity_links_at(
    p_tv timestamptz,
    p_tk timestamptz,
    p_aoi_id text DEFAULT NULL
)
RETURNS SETOF event_entity_links
LANGUAGE sql
STABLE
AS $$
    WITH active_events AS (
        SELECT ne.id
        FROM neton_events_at(p_tv, p_tk, p_aoi_id) ne
    ),
    latest_links AS (
        SELECT DISTINCT ON (el.logical_key) el.*
        FROM event_entity_links el
        WHERE el.ingested_at <= p_tk
        ORDER BY el.logical_key, el.ingested_at DESC, el.revision_no DESC, el.id DESC
    )
    SELECT ll.*
    FROM latest_links ll
    JOIN active_events ae ON ae.id = ll.event_id
    WHERE ll.record_kind <> 'retract'
      AND ll.valid_range @> p_tv
    ORDER BY ll.logical_key ASC, ll.id ASC;
$$;

CREATE OR REPLACE FUNCTION neton_event_clusters_at(
    p_tv timestamptz,
    p_tk timestamptz,
    p_aoi_id text DEFAULT NULL
)
RETURNS SETOF event_clusters
LANGUAGE sql
STABLE
AS $$
    WITH latest_clusters AS (
        SELECT DISTINCT ON (ec.logical_key) ec.*
        FROM event_clusters ec
        WHERE ec.ingested_at <= p_tk
        ORDER BY ec.logical_key, ec.ingested_at DESC, ec.revision_no DESC, ec.id DESC
    )
    SELECT lc.*
    FROM latest_clusters lc
    WHERE lc.record_kind <> 'retract'
      AND lc.valid_range @> p_tv
      AND (p_aoi_id IS NULL OR lc.aoi_id = p_aoi_id)
    ORDER BY lc.logical_key ASC, lc.id ASC;
$$;
