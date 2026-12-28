-- Neton Migration 0009: Additive bitemporal global hotspots, quote-verified claims & conclusions.
-- Leaves 0001..0008 completely untouched (SHA-256 immutable).

CREATE TABLE IF NOT EXISTS hotspots (
    hotspot_id text NOT NULL,
    t_k timestamptz NOT NULL,
    t_v timestamptz NOT NULL,
    kind text NOT NULL CHECK (kind IN ('theater', 'dynamic')),
    name text NOT NULL,
    country_iso2 text,
    h3_r4 bigint,
    h3_r3 bigint,
    lat double precision NOT NULL,
    lon double precision NOT NULL,
    bbox double precision[] NOT NULL DEFAULT ARRAY[]::double precision[],
    level text NOT NULL CHECK (level IN (
        'L0_NORMAL', 'L1_WATCH', 'L2_ELEVATED', 'L3_HIGH', 'L4_UNCORROBORATED', 'L4_CONFIRMED'
    )),
    score double precision NOT NULL DEFAULT 0.0,
    signal_domains text[] NOT NULL DEFAULT ARRAY[]::text[],
    event_count integer NOT NULL DEFAULT 0,
    gpsjam_cells integer NOT NULL DEFAULT 0,
    mil_aircraft_count integer NOT NULL DEFAULT 0,
    alert_count integer NOT NULL DEFAULT 0,
    warmup_baseline boolean NOT NULL DEFAULT true,
    evidence jsonb NOT NULL DEFAULT '{}'::jsonb,
    artifact_ids text[] NOT NULL DEFAULT ARRAY[]::text[],
    PRIMARY KEY (hotspot_id, t_k)
);

CREATE INDEX IF NOT EXISTS idx_hotspots_tk_score ON hotspots (t_k DESC, score DESC);
CREATE INDEX IF NOT EXISTS idx_hotspots_kind_tk ON hotspots (kind, t_k DESC);

CREATE TABLE IF NOT EXISTS extracted_claims (
    id bigserial PRIMARY KEY,
    logical_key text NOT NULL,
    t_k timestamptz NOT NULL,
    t_v timestamptz NOT NULL,
    artifact_id text NOT NULL,
    source_id text NOT NULL,
    extractor text NOT NULL,
    subject text NOT NULL,
    predicate text NOT NULL,
    object text NOT NULL,
    location text,
    event_time timestamptz,
    quote text NOT NULL,
    quote_verified boolean NOT NULL DEFAULT false,
    match_locator jsonb NOT NULL DEFAULT '{}'::jsonb,
    confidence double precision NOT NULL DEFAULT 0.5,
    UNIQUE (logical_key, t_k)
);

CREATE INDEX IF NOT EXISTS idx_extracted_claims_tk ON extracted_claims (t_k DESC);
CREATE INDEX IF NOT EXISTS idx_extracted_claims_artifact ON extracted_claims (artifact_id);

CREATE TABLE IF NOT EXISTS conclusions (
    conclusion_id text NOT NULL,
    t_k timestamptz NOT NULL,
    t_v timestamptz NOT NULL,
    hotspot_id text,
    headline text NOT NULL,
    confidence_tier text NOT NULL CHECK (confidence_tier IN (
        'L1_WATCH', 'L2_ELEVATED', 'L3_HIGH', 'L4_UNCORROBORATED', 'L4_CONFIRMED'
    )),
    supporting_signals jsonb NOT NULL DEFAULT '[]'::jsonb,
    contradicting_or_missing_signals jsonb NOT NULL DEFAULT '[]'::jsonb,
    linked_entities jsonb NOT NULL DEFAULT '[]'::jsonb,
    exposed_infrastructure jsonb NOT NULL DEFAULT '[]'::jsonb,
    verified_claims jsonb NOT NULL DEFAULT '[]'::jsonb,
    downstream_impact_hypothesis text NOT NULL,
    artifact_ids text[] NOT NULL DEFAULT ARRAY[]::text[],
    engine_version text NOT NULL DEFAULT 'phase6-v1',
    PRIMARY KEY (conclusion_id, t_k)
);

CREATE INDEX IF NOT EXISTS idx_conclusions_tk ON conclusions (t_k DESC);
CREATE INDEX IF NOT EXISTS idx_conclusions_hotspot ON conclusions (hotspot_id, t_k DESC);
