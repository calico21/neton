-- Neton Migration 0011: Dual-axis verdict columns & AND-gate category/tag support.
-- Leaves 0001..0010 completely untouched (SHA-256 immutable).

ALTER TABLE verdicts
    ADD COLUMN IF NOT EXISTS rhetoric_score double precision NOT NULL DEFAULT 0.0,
    ADD COLUMN IF NOT EXISTS physical_commitment_score double precision NOT NULL DEFAULT 0.0,
    ADD COLUMN IF NOT EXISTS active_physical_families jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS counter_indicators jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS prediction_market_signal text NOT NULL DEFAULT 'UNAVAILABLE';

ALTER TABLE verdicts DROP CONSTRAINT IF EXISTS verdicts_category_check;
ALTER TABLE verdicts ADD CONSTRAINT verdicts_category_check CHECK (category IN (
    'MIL_ACTIVITY',
    'MARITIME_SANCTION',
    'AIRSPACE_CLOSURE',
    'EW_INTERFERENCE',
    'INFRA_OUTAGE',
    'DIPLOMATIC_SIGNAL',
    'DEADLINE_NO_EXECUTION',
    'STAND_DOWN',
    'ROUTINE_NOISE',
    'LIKELY_SPIN_OR_FAKE'
));

ALTER TABLE verdicts DROP CONSTRAINT IF EXISTS verdicts_signal_vs_noise_check;
ALTER TABLE verdicts ADD CONSTRAINT verdicts_signal_vs_noise_check CHECK (signal_vs_noise IN (
    'CONFIRMED_PHYSICAL',
    'MIXED',
    'NARRATIVE_ONLY',
    'DEADLINE_NO_EXECUTION',
    'LIKELY_NOISE'
));
