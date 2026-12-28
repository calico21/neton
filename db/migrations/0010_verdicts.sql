-- Neton Migration 0010: Additive bitemporal Situation Verdict Engine table.
-- Leaves 0001..0009 completely untouched (SHA-256 immutable).

CREATE TABLE IF NOT EXISTS verdicts (
    verdict_id text NOT NULL,
    t_k timestamptz NOT NULL,
    t_v timestamptz NOT NULL,
    hotspot_id text,
    name text NOT NULL,
    lat double precision,
    lon double precision,
    verdict text NOT NULL,
    category text NOT NULL CHECK (category IN (
        'MIL_ACTIVITY',
        'MARITIME_SANCTION',
        'AIRSPACE_CLOSURE',
        'EW_INTERFERENCE',
        'INFRA_OUTAGE',
        'DIPLOMATIC_SIGNAL',
        'ROUTINE_NOISE',
        'LIKELY_SPIN_OR_FAKE'
    )),
    signal_vs_noise text NOT NULL CHECK (signal_vs_noise IN (
        'CONFIRMED_PHYSICAL',
        'MIXED',
        'NARRATIVE_ONLY',
        'LIKELY_NOISE'
    )),
    predicted_next text NOT NULL,
    p_materialize double precision NOT NULL CHECK (p_materialize >= 0.0 AND p_materialize <= 1.0),
    p_noise_or_spin double precision NOT NULL CHECK (
        p_noise_or_spin >= 0.0 AND p_noise_or_spin <= 1.0
    ),
    horizon_hours integer NOT NULL DEFAULT 72,
    lead_indicators jsonb NOT NULL DEFAULT '[]'::jsonb,
    disqualifiers jsonb NOT NULL DEFAULT '[]'::jsonb,
    evidence_ids jsonb NOT NULL DEFAULT '[]'::jsonb,
    engine_mode text NOT NULL,
    guardrail_flags jsonb NOT NULL DEFAULT '[]'::jsonb,
    input_hash text NOT NULL,
    context_summary jsonb NOT NULL DEFAULT '{}'::jsonb,
    PRIMARY KEY (verdict_id, t_k)
);

CREATE INDEX IF NOT EXISTS idx_verdicts_tk_prob ON verdicts (t_k DESC, p_materialize DESC);
CREATE INDEX IF NOT EXISTS idx_verdicts_hotspot_tk ON verdicts (hotspot_id, t_k DESC);
