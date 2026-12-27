-- Neton Migration 0002: Bitemporal Chain Integrity & Link Endpoint Pinning
-- Idempotent migration applied after 0001_neton_core.sql.
-- Enforces:
--   1. Composite UNIQUE (logical_key, id) + composite FK (logical_key, supersedes_id)
--      on events, event_clusters, and event_links (blocks cross-key superseding).
--   2. BEFORE INSERT trigger enforcing monotonic ingested_at, contiguous revision_no,
--      and non-retracted predecessor.
--   3. Exact pinned endpoint revision match in neton_event_links_at(T_v, T_k, aoi_id)
--      per docs/adr/0006-link-endpoint-revision-semantics.md.

-- ---------------------------------------------------------------------------
-- 1. Composite Uniqueness & Same-Key Supersedes Foreign Keys
-- ---------------------------------------------------------------------------
DO $$
BEGIN
    -- events
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'uq_events_logical_key_id' AND conrelid = 'events'::regclass
    ) THEN
        ALTER TABLE events ADD CONSTRAINT uq_events_logical_key_id UNIQUE (logical_key, id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'fk_events_supersedes_same_key' AND conrelid = 'events'::regclass
    ) THEN
        ALTER TABLE events
            ADD CONSTRAINT fk_events_supersedes_same_key
            FOREIGN KEY (logical_key, supersedes_id)
            REFERENCES events (logical_key, id);
    END IF;

    -- event_clusters
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'uq_event_clusters_logical_key_id' AND conrelid = 'event_clusters'::regclass
    ) THEN
        ALTER TABLE event_clusters
            ADD CONSTRAINT uq_event_clusters_logical_key_id UNIQUE (logical_key, id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'fk_event_clusters_supersedes_same_key' AND conrelid = 'event_clusters'::regclass
    ) THEN
        ALTER TABLE event_clusters
            ADD CONSTRAINT fk_event_clusters_supersedes_same_key
            FOREIGN KEY (logical_key, supersedes_id)
            REFERENCES event_clusters (logical_key, id);
    END IF;

    -- event_links
    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'uq_event_links_logical_key_id' AND conrelid = 'event_links'::regclass
    ) THEN
        ALTER TABLE event_links
            ADD CONSTRAINT uq_event_links_logical_key_id UNIQUE (logical_key, id);
    END IF;

    IF NOT EXISTS (
        SELECT 1 FROM pg_constraint
        WHERE conname = 'fk_event_links_supersedes_same_key' AND conrelid = 'event_links'::regclass
    ) THEN
        ALTER TABLE event_links
            ADD CONSTRAINT fk_event_links_supersedes_same_key
            FOREIGN KEY (logical_key, supersedes_id)
            REFERENCES event_links (logical_key, id);
    END IF;
END
$$;

-- ---------------------------------------------------------------------------
-- 2. Monotonic Knowledge-Time & Contiguous Revision Trigger
-- ---------------------------------------------------------------------------
CREATE OR REPLACE FUNCTION neton_enforce_supersede_chain()
RETURNS trigger
LANGUAGE plpgsql
AS $$
DECLARE
    prev_key text;
    prev_rev integer;
    prev_ingested_at timestamptz;
    prev_kind text;
BEGIN
    IF NEW.supersedes_id IS NULL THEN
        RETURN NEW;
    END IF;

    EXECUTE format(
        'SELECT logical_key, revision_no, ingested_at, record_kind FROM %I.%I WHERE id = $1',
        TG_TABLE_SCHEMA,
        TG_TABLE_NAME
    )
    INTO prev_key, prev_rev, prev_ingested_at, prev_kind
    USING NEW.supersedes_id;

    IF prev_key IS NULL THEN
        RAISE EXCEPTION 'Predecessor row % not found in %.%',
            NEW.supersedes_id, TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = 'foreign_key_violation';
    END IF;

    IF prev_key <> NEW.logical_key THEN
        RAISE EXCEPTION 'Cross-key supersede forbidden on %.%: % <> %',
            TG_TABLE_SCHEMA, TG_TABLE_NAME, NEW.logical_key, prev_key
            USING ERRCODE = 'check_violation';
    END IF;

    IF prev_rev <> NEW.revision_no - 1 THEN
        RAISE EXCEPTION 'Non-contiguous revision_no on %.%: prev=%, new=% (expected %)',
            TG_TABLE_SCHEMA, TG_TABLE_NAME, prev_rev, NEW.revision_no, prev_rev + 1
            USING ERRCODE = 'check_violation';
    END IF;

    IF prev_ingested_at > NEW.ingested_at THEN
        RAISE EXCEPTION 'Backdated revision forbidden on %.%: prev.ingested_at (%) > new.ingested_at (%)',
            TG_TABLE_SCHEMA, TG_TABLE_NAME, prev_ingested_at, NEW.ingested_at
            USING ERRCODE = 'check_violation';
    END IF;

    IF prev_kind = 'retract' THEN
        RAISE EXCEPTION 'Cannot supersede retracted tombstone % on %.%',
            NEW.supersedes_id, TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = 'check_violation';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_events_supersede_chain ON events;
CREATE TRIGGER trg_events_supersede_chain
    BEFORE INSERT ON events
    FOR EACH ROW EXECUTE FUNCTION neton_enforce_supersede_chain();

DROP TRIGGER IF EXISTS trg_event_clusters_supersede_chain ON event_clusters;
CREATE TRIGGER trg_event_clusters_supersede_chain
    BEFORE INSERT ON event_clusters
    FOR EACH ROW EXECUTE FUNCTION neton_enforce_supersede_chain();

DROP TRIGGER IF EXISTS trg_event_links_supersede_chain ON event_links;
CREATE TRIGGER trg_event_links_supersede_chain
    BEFORE INSERT ON event_links
    FOR EACH ROW EXECUTE FUNCTION neton_enforce_supersede_chain();

-- ---------------------------------------------------------------------------
-- 3. Strict Exact-Revision Endpoint Matching in neton_event_links_at (ADR-0006)
-- ---------------------------------------------------------------------------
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
        SELECT ne.id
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
    JOIN active_events ae_src ON ae_src.id = ll.src_event_id
    JOIN active_events ae_dst ON ae_dst.id = ll.dst_event_id
    WHERE ll.record_kind <> 'retract'
      AND ll.valid_range @> p_tv
    ORDER BY ll.logical_key ASC, ll.id ASC;
$$;
