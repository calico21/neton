-- Neton v6 TITAN — Strictly additive immutable experiment registry.
-- Preserves all v4.4-freeze-2027 & v5_ultra tables, migrations 0001-0016,
-- v4_experiment_registry (61 rows), and v5_experiment_registry (42 rows) untouched.

CREATE TABLE IF NOT EXISTS v6_experiment_registry (
    trial_id          BIGSERIAL PRIMARY KEY,
    experiment_key    TEXT        NOT NULL UNIQUE,
    engine            TEXT        NOT NULL CHECK (
        engine IN (
            'ENGINE_A_PORTFOLIO',
            'ENGINE_B_LEONTIEF',
            'ENGINE_C_PORTWATCH_KF',
            'ENGINE_D_ROUGH_HAR_ACI'
        )
    ),
    tier              TEXT        NOT NULL,
    hypothesis_hash   TEXT        NOT NULL,
    git_commit        TEXT        NOT NULL,
    split             TEXT        NOT NULL CHECK (
        split IN (
            'DEV_TRAIN_CV',
            'LOCKED_VAL_2023_2024',
            'LOCKED_VAL_2024',
            'DEV_VAL_ESCALATION',
            'SEALED_TEST_2025_2026',
            'STITCHED_OOF_2010_2026',
            'GAUNTLET'
        )
    ),
    n_obs             INTEGER          NOT NULL CHECK (n_obs >= 0),
    n_eff             DOUBLE PRECISION NOT NULL CHECK (n_eff >= 0.0),
    n_trials_cum      INTEGER          NOT NULL CHECK (n_trials_cum >= 1),
    metrics_json      JSONB            NOT NULL DEFAULT '{}'::jsonb,
    passed_9_of_10    BOOLEAN          NOT NULL DEFAULT FALSE,
    status            TEXT             NOT NULL DEFAULT 'EVALUATED',
    created_at_utc    TIMESTAMPTZ      NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_v6_exp_reg_engine_split
    ON v6_experiment_registry (engine, split, created_at_utc DESC);

CREATE INDEX IF NOT EXISTS idx_v6_exp_reg_created
    ON v6_experiment_registry (created_at_utc DESC);

CREATE OR REPLACE FUNCTION fn_v6_experiment_registry_immutable()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'v6_experiment_registry is append-only (UPDATE/DELETE forbidden)';
END;
$$;

DROP TRIGGER IF EXISTS trg_v6_experiment_registry_immutable ON v6_experiment_registry;
CREATE TRIGGER trg_v6_experiment_registry_immutable
    BEFORE UPDATE OR DELETE ON v6_experiment_registry
    FOR EACH ROW EXECUTE FUNCTION fn_v6_experiment_registry_immutable();
