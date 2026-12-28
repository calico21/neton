-- Neton Migration 0012: Escalation ladder & fast/slow physical family horizons.
-- Leaves 0001..0011 completely untouched (SHA-256 immutable).

ALTER TABLE verdicts
    ADD COLUMN IF NOT EXISTS escalation_level text NOT NULL DEFAULT 'L1_WATCH',
    ADD COLUMN IF NOT EXISTS fast_physical_families jsonb NOT NULL DEFAULT '[]'::jsonb,
    ADD COLUMN IF NOT EXISTS slow_physical_families jsonb NOT NULL DEFAULT '[]'::jsonb;
