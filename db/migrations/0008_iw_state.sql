-- Neton Migration 0008: Additive bitemporal I&W L0->L4 live theater state & transitions.
-- Leaves 0001..0007 completely untouched (SHA-256 immutable).

CREATE TABLE IF NOT EXISTS iw_state (
    theater_id text NOT NULL,
    t_k timestamptz NOT NULL,
    t_v timestamptz NOT NULL,
    level text NOT NULL CHECK (level IN (
        'L0_NORMAL', 'L1_WATCH', 'L2_ELEVATED', 'L3_HIGH', 'L4_UNCORROBORATED', 'L4_CONFIRMED'
    )),
    horizon_class text NOT NULL CHECK (horizon_class IN (
        'precursor', 'confirmation', 'continuation', 'decay', 'baseline'
    )),
    p_calibrated double precision NOT NULL,
    total_llr double precision NOT NULL,
    warmup_baseline boolean NOT NULL DEFAULT true,
    active_families text[] NOT NULL DEFAULT ARRAY[]::text[],
    escalation_families text[] NOT NULL DEFAULT ARRAY[]::text[],
    physical_families text[] NOT NULL DEFAULT ARRAY[]::text[],
    family_llrs jsonb NOT NULL DEFAULT '{}'::jsonb,
    baseline_days jsonb NOT NULL DEFAULT '{}'::jsonb,
    top_evidence jsonb NOT NULL DEFAULT '[]'::jsonb,
    engine_version text NOT NULL DEFAULT 'v2.2',
    PRIMARY KEY (theater_id, t_k)
);

CREATE INDEX IF NOT EXISTS idx_iw_state_tk ON iw_state (t_k DESC);

CREATE TABLE IF NOT EXISTS iw_transitions (
    id bigserial PRIMARY KEY,
    theater_id text NOT NULL,
    t_v timestamptz NOT NULL,
    t_k timestamptz NOT NULL,
    from_level text NOT NULL,
    to_level text NOT NULL,
    horizon_class text NOT NULL,
    campaign_locked boolean NOT NULL DEFAULT false,
    p_calibrated double precision NOT NULL,
    total_llr double precision NOT NULL,
    active_families text[] NOT NULL DEFAULT ARRAY[]::text[],
    physical_families text[] NOT NULL DEFAULT ARRAY[]::text[],
    family_llrs jsonb NOT NULL DEFAULT '{}'::jsonb,
    UNIQUE (theater_id, t_k, from_level, to_level)
);

CREATE INDEX IF NOT EXISTS idx_iw_transitions_theater_tk
    ON iw_transitions (theater_id, t_k DESC);
