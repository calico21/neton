-- Neton v5 ULTRA OMNISCIENCE — Strictly additive v5 experiment registry & PortWatch vintages.
-- Preserves all v4.4-freeze-2027 tables, migrations 0001-0015, and 61 v4_experiment_registry rows untouched.

CREATE TABLE IF NOT EXISTS v5_experiment_registry (
    trial_id          BIGSERIAL PRIMARY KEY,
    experiment_key    TEXT        NOT NULL UNIQUE,
    pillar            TEXT        NOT NULL,
    tier              TEXT        NOT NULL,
    hypothesis_hash   TEXT        NOT NULL,
    git_commit        TEXT        NOT NULL,
    split             TEXT        NOT NULL CHECK (
        split IN ('DEV_TRAIN_CV', 'LOCKED_VAL_2025', 'SEALED_HOLDOUT_2026', 'GAUNTLET')
    ),
    n_obs             INTEGER     NOT NULL CHECK (n_obs >= 0),
    n_eff             DOUBLE PRECISION NOT NULL CHECK (n_eff >= 0.0),
    n_trials_cum      INTEGER     NOT NULL CHECK (n_trials_cum >= 1),
    metrics_json      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    passed_9_of_10    BOOLEAN     NOT NULL DEFAULT FALSE,
    status            TEXT        NOT NULL DEFAULT 'EVALUATED',
    created_at_utc    TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_v5_exp_reg_pillar_split
    ON v5_experiment_registry (pillar, split, created_at_utc DESC);

CREATE INDEX IF NOT EXISTS idx_v5_exp_reg_created
    ON v5_experiment_registry (created_at_utc DESC);

CREATE OR REPLACE FUNCTION fn_v5_experiment_registry_immutable()
RETURNS TRIGGER
LANGUAGE plpgsql
AS $$
BEGIN
    RAISE EXCEPTION 'v5_experiment_registry is append-only (UPDATE/DELETE forbidden)';
END;
$$;

DROP TRIGGER IF EXISTS trg_v5_experiment_registry_immutable ON v5_experiment_registry;
CREATE TRIGGER trg_v5_experiment_registry_immutable
    BEFORE UPDATE OR DELETE ON v5_experiment_registry
    FOR EACH ROW EXECUTE FUNCTION fn_v5_experiment_registry_immutable();

CREATE TABLE IF NOT EXISTS v5_portwatch_vintages (
    vintage_id        BIGSERIAL PRIMARY KEY,
    entity_kind       TEXT        NOT NULL CHECK (entity_kind IN ('chokepoint', 'port')),
    entity_id         TEXT        NOT NULL,
    entity_name       TEXT        NOT NULL,
    obs_date          DATE        NOT NULL,
    published_t_k     TIMESTAMPTZ NOT NULL,
    ingested_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    n_total           DOUBLE PRECISION NULL,
    n_tanker          DOUBLE PRECISION NULL,
    n_container       DOUBLE PRECISION NULL,
    n_dry_bulk        DOUBLE PRECISION NULL,
    capacity_total    DOUBLE PRECISION NULL,
    payload_json      JSONB       NOT NULL DEFAULT '{}'::jsonb,
    source_sha256     TEXT        NOT NULL,
    CONSTRAINT uq_v5_pw_vintage
        UNIQUE (entity_kind, entity_id, obs_date, published_t_k, source_sha256)
);

CREATE INDEX IF NOT EXISTS idx_v5_pw_entity_obs_tk
    ON v5_portwatch_vintages (entity_kind, entity_id, obs_date, published_t_k DESC);
