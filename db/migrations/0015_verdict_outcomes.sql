-- Neton v4.4 — Strictly additive live verdict outcome resolution table.
-- Never mutates append-only `verdicts`; scores post-patch L1/L3/L4 verdicts honestly.

CREATE TABLE IF NOT EXISTS verdict_outcomes (
    outcome_id        BIGSERIAL PRIMARY KEY,
    verdict_id        TEXT        NOT NULL,
    verdict_t_k       TIMESTAMPTZ NOT NULL,
    horizon_hours     INTEGER     NOT NULL CHECK (horizon_hours > 0),
    resolved_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    outcome_y         SMALLINT    NULL CHECK (outcome_y IS NULL OR outcome_y IN (0, 1)),
    resolution_method TEXT        NOT NULL,
    evidence_ref      TEXT        NULL,
    notes             TEXT        NULL,
    CONSTRAINT fk_verdict_outcomes_verdict
        FOREIGN KEY (verdict_id, verdict_t_k)
        REFERENCES verdicts (verdict_id, t_k)
        ON DELETE RESTRICT,
    CONSTRAINT uq_verdict_outcome_horizon
        UNIQUE (verdict_id, verdict_t_k, horizon_hours)
);

CREATE INDEX IF NOT EXISTS idx_verdict_outcomes_resolved_at
    ON verdict_outcomes (resolved_at DESC);

CREATE INDEX IF NOT EXISTS idx_verdict_outcomes_outcome_y
    ON verdict_outcomes (outcome_y)
    WHERE outcome_y IS NOT NULL;
