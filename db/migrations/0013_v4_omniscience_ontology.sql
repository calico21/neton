-- Neton Migration 0013: v4 OMNISCIENCE Bitemporal Ontology, Reversible ER,
-- Multi-Channel Causal Graph, Scenario Branches, Posteriors, ACH Dossiers & DSR Registry.
-- Strictly additive: leaves migrations 0001..0012 and all live tables untouched.

CREATE EXTENSION IF NOT EXISTS pg_trgm;

-- 1. Immutable v4 Bronze Artifact Index
CREATE TABLE IF NOT EXISTS v4_bronze_artifacts (
    artifact_id     char(64) PRIMARY KEY CHECK (artifact_id ~ '^[0-9a-f]{64}$'),
    source_id       text NOT NULL CHECK (btrim(source_id) <> ''),
    uri             text NOT NULL CHECK (btrim(uri) <> ''),
    fetched_at_utc  timestamptz NOT NULL,
    content_type    text NOT NULL DEFAULT 'application/octet-stream',
    zstd_path       text NOT NULL CHECK (btrim(zstd_path) <> ''),
    byte_len        bigint NOT NULL CHECK (byte_len >= 0),
    headers_json    jsonb NOT NULL DEFAULT '{}'::jsonb,
    backfill_mode   text NOT NULL DEFAULT 'LIVE'
                        CHECK (backfill_mode IN ('LIVE', 'RETROSPECTIVE_WARMUP')),
    indexed_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);

DROP TRIGGER IF EXISTS trg_v4_bronze_artifacts_immutable ON v4_bronze_artifacts;
CREATE TRIGGER trg_v4_bronze_artifacts_immutable
    BEFORE UPDATE OR DELETE ON v4_bronze_artifacts
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- 2. Canonical Entities (bitemporal, hard IDs, H3 res3..7, pg_trgm blocking)
CREATE TABLE IF NOT EXISTS v4_entities (
    entity_id               text NOT NULL CHECK (btrim(entity_id) <> ''),
    version_seq             bigserial PRIMARY KEY,
    object_type             text NOT NULL CHECK (object_type IN (
                                'Vessel', 'Aircraft', 'Facility', 'Chokepoint', 'ASN',
                                'Satellite', 'Organization', 'MarketInstrument', 'Event', 'Hypothesis'
                            )),
    canonical_name          text NOT NULL CHECK (btrim(canonical_name) <> ''),
    hard_ids                jsonb NOT NULL DEFAULT '{}'::jsonb,
    lat                     double precision CHECK (lat IS NULL OR (lat >= -90 AND lat <= 90)),
    lon                     double precision CHECK (lon IS NULL OR (lon >= -180 AND lon <= 180)),
    h3_res3                 bigint,
    h3_res4                 bigint,
    h3_res5                 bigint,
    h3_res6                 bigint,
    h3_res7                 bigint,
    geo_precision           text NOT NULL DEFAULT 'unknown',
    valid_from              timestamptz NOT NULL,
    valid_to                timestamptz,
    ingested_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
    retracted_at            timestamptz,
    provenance_artifact_id  char(64) NOT NULL REFERENCES v4_bronze_artifacts(artifact_id),
    provenance_span_hash    text NOT NULL DEFAULT '',
    attributes              jsonb NOT NULL DEFAULT '{}'::jsonb,
    CHECK (valid_to IS NULL OR valid_to > valid_from),
    CHECK (retracted_at IS NULL OR retracted_at >= ingested_at)
);

CREATE INDEX IF NOT EXISTS idx_v4_entities_id_bt
    ON v4_entities (entity_id, ingested_at DESC, valid_from DESC);
CREATE INDEX IF NOT EXISTS idx_v4_entities_name_trgm
    ON v4_entities USING gin (canonical_name gin_trgm_ops);
CREATE INDEX IF NOT EXISTS idx_v4_entities_hard_ids_gin
    ON v4_entities USING gin (hard_ids jsonb_path_ops);
CREATE INDEX IF NOT EXISTS idx_v4_entities_active
    ON v4_entities (object_type, valid_from, valid_to)
    WHERE retracted_at IS NULL;

-- 3. Time-Bounded Survivorship-Free Entity Aliases (TRADED_AS)
CREATE TABLE IF NOT EXISTS v4_entity_aliases (
    alias_id        bigserial PRIMARY KEY,
    entity_id       text NOT NULL CHECK (btrim(entity_id) <> ''),
    relation_kind   text NOT NULL DEFAULT 'TRADED_AS' CHECK (btrim(relation_kind) <> ''),
    symbol          text NOT NULL CHECK (btrim(symbol) <> ''),
    exchange        text NOT NULL DEFAULT '',
    figi            text,
    valid_from      timestamptz NOT NULL,
    valid_to        timestamptz,
    ingested_at     timestamptz NOT NULL DEFAULT clock_timestamp(),
    retracted_at    timestamptz,
    artifact_id     char(64) REFERENCES v4_bronze_artifacts(artifact_id),
    CHECK (valid_to IS NULL OR valid_to > valid_from),
    CHECK (retracted_at IS NULL OR retracted_at >= ingested_at)
);

CREATE INDEX IF NOT EXISTS idx_v4_entity_aliases_sym
    ON v4_entity_aliases (symbol, valid_from, valid_to)
    WHERE retracted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_v4_entity_aliases_ent
    ON v4_entity_aliases (entity_id, ingested_at DESC);

-- 4. Audited Reversible Entity Resolution Links (Union-Find CANONICAL_OF)
CREATE TABLE IF NOT EXISTS v4_entity_resolution_links (
    link_id         text PRIMARY KEY CHECK (btrim(link_id) <> ''),
    member_id       text NOT NULL CHECK (btrim(member_id) <> ''),
    canonical_id    text NOT NULL CHECK (btrim(canonical_id) <> ''),
    relation_kind   text NOT NULL DEFAULT 'CANONICAL_OF' CHECK (relation_kind = 'CANONICAL_OF'),
    stage           text NOT NULL CHECK (stage IN ('hard_id', 'blocking_fs', 'manual_audit')),
    llr_score       double precision NOT NULL DEFAULT 0.0,
    merged_at       timestamptz NOT NULL,
    split_at        timestamptz,
    retracted_at    timestamptz,
    split_reason    text,
    evidence_json   jsonb NOT NULL DEFAULT '{}'::jsonb,
    CHECK (split_at IS NULL OR split_at >= merged_at),
    CHECK (retracted_at IS NULL OR retracted_at >= merged_at)
);

CREATE INDEX IF NOT EXISTS idx_v4_er_links_active
    ON v4_entity_resolution_links (member_id, canonical_id)
    WHERE retracted_at IS NULL AND split_at IS NULL;

-- 5. Bitemporal Assertions with Provenance Span Verification
CREATE TABLE IF NOT EXISTS v4_assertions (
    assertion_id            text NOT NULL CHECK (btrim(assertion_id) <> ''),
    version_seq             bigserial PRIMARY KEY,
    subject_entity_id       text NOT NULL CHECK (btrim(subject_entity_id) <> ''),
    predicate               text NOT NULL CHECK (btrim(predicate) <> ''),
    object_value            text,
    object_entity_id        text,
    confidence              double precision NOT NULL CHECK (confidence >= 0.0 AND confidence <= 1.0),
    valid_from              timestamptz NOT NULL,
    valid_to                timestamptz,
    valid_range             tstzrange GENERATED ALWAYS AS (tstzrange(valid_from, valid_to, '[)')) STORED,
    ingested_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
    retracted_at            timestamptz,
    artifact_id             char(64) NOT NULL REFERENCES v4_bronze_artifacts(artifact_id),
    provenance_span_hash    text NOT NULL CHECK (length(provenance_span_hash) >= 8),
    verbatim_quote          text NOT NULL DEFAULT '',
    h3_res3                 bigint,
    h3_res4                 bigint,
    h3_res5                 bigint,
    h3_res6                 bigint,
    h3_res7                 bigint,
    backfill_mode           text NOT NULL DEFAULT 'LIVE'
                                CHECK (backfill_mode IN ('LIVE', 'RETROSPECTIVE_WARMUP')),
    CHECK (valid_to IS NULL OR valid_to > valid_from),
    CHECK (retracted_at IS NULL OR retracted_at >= ingested_at),
    CHECK (object_value IS NOT NULL OR object_entity_id IS NOT NULL)
);

CREATE INDEX IF NOT EXISTS idx_v4_assertions_bt
    ON v4_assertions (subject_entity_id, ingested_at DESC, valid_from DESC);
CREATE INDEX IF NOT EXISTS idx_v4_assertions_valid_gist
    ON v4_assertions USING gist (valid_range);
CREATE INDEX IF NOT EXISTS idx_v4_assertions_active
    ON v4_assertions (assertion_id, valid_from, valid_to)
    WHERE retracted_at IS NULL;

-- 6. Copy-on-Write Counterfactual Scenario Branches
CREATE TABLE IF NOT EXISTS v4_scenario_branches (
    branch_id       text PRIMARY KEY CHECK (btrim(branch_id) <> ''),
    name            text NOT NULL CHECK (btrim(name) <> ''),
    description     text NOT NULL DEFAULT '',
    base_t_v        timestamptz NOT NULL,
    base_t_k        timestamptz NOT NULL,
    shocks_json     jsonb NOT NULL DEFAULT '{}'::jsonb,
    created_at      timestamptz NOT NULL DEFAULT clock_timestamp()
);

-- 7. Typed Multi-Channel Causal Edges (forbids generic RELATED_TO)
CREATE TABLE IF NOT EXISTS v4_causal_edges (
    edge_id                 text NOT NULL CHECK (btrim(edge_id) <> ''),
    version_seq             bigserial PRIMARY KEY,
    src_entity_id           text NOT NULL CHECK (btrim(src_entity_id) <> ''),
    dst_entity_id           text NOT NULL CHECK (btrim(dst_entity_id) <> ''),
    channel                 text NOT NULL CHECK (channel IN (
                                'supply_volume', 'input_cost', 'revenue_demand',
                                'regulatory_access', 'liquidity_funding',
                                'physical_proximity', 'epistemic', 'CONTRADICTS'
                            )),
    weight                  double precision NOT NULL,
    slack_buffer_b          double precision NOT NULL DEFAULT 0.0 CHECK (slack_buffer_b >= 0.0),
    substitutability_sigma  double precision NOT NULL DEFAULT 0.5
                                CHECK (substitutability_sigma >= 0.0 AND substitutability_sigma <= 1.0),
    half_life_hours         double precision NOT NULL DEFAULT 168.0 CHECK (half_life_hours > 0.0),
    branch_id               text REFERENCES v4_scenario_branches(branch_id),
    valid_from              timestamptz NOT NULL,
    valid_to                timestamptz,
    ingested_at             timestamptz NOT NULL DEFAULT clock_timestamp(),
    retracted_at            timestamptz,
    artifact_id             char(64) NOT NULL REFERENCES v4_bronze_artifacts(artifact_id),
    provenance_span_hash    text NOT NULL DEFAULT '',
    CHECK (valid_to IS NULL OR valid_to > valid_from),
    CHECK (retracted_at IS NULL OR retracted_at >= ingested_at)
);

CREATE INDEX IF NOT EXISTS idx_v4_causal_edges_live
    ON v4_causal_edges (channel, src_entity_id, dst_entity_id)
    WHERE branch_id IS NULL AND retracted_at IS NULL;
CREATE INDEX IF NOT EXISTS idx_v4_causal_edges_branch
    ON v4_causal_edges (branch_id, ingested_at DESC)
    WHERE branch_id IS NOT NULL;

-- 8. Continuous-Time Stochastic State-Space Posteriors
CREATE TABLE IF NOT EXISTS v4_state_posteriors (
    posterior_id            text PRIMARY KEY CHECK (btrim(posterior_id) <> ''),
    aoi_id                  text NOT NULL CHECK (btrim(aoi_id) <> ''),
    t_v                     timestamptz NOT NULL,
    t_k                     timestamptz NOT NULL,
    bocpd_cp_prob           double precision NOT NULL CHECK (bocpd_cp_prob >= 0.0 AND bocpd_cp_prob <= 1.0),
    bocpd_run_length_map    integer NOT NULL CHECK (bocpd_run_length_map >= 0),
    hawkes_intensity        double precision NOT NULL CHECK (hawkes_intensity >= 0.0),
    hawkes_branching_ratio  double precision NOT NULL CHECK (hawkes_branching_ratio >= 0.0),
    hmm_state_probs         jsonb NOT NULL,
    dominant_state          text NOT NULL CHECK (dominant_state IN (
                                'S0_PEACE_BASELINE', 'S1_LOGISTICS_STAGING',
                                'S2_SHAPING_EW_ISR', 'S3_IMMINENT_EXECUTION',
                                'S4_BLUFF_DEESCALATION'
                            )),
    p_point                 double precision NOT NULL CHECK (p_point >= 0.0 AND p_point <= 1.0),
    conformal_interval_low  double precision NOT NULL CHECK (conformal_interval_low >= 0.0 AND conformal_interval_low <= 1.0),
    conformal_interval_high double precision NOT NULL CHECK (conformal_interval_high >= conformal_interval_low AND conformal_interval_high <= 1.0),
    contradiction_entropy_h double precision NOT NULL CHECK (contradiction_entropy_h >= 0.0),
    voting_domains_active   integer NOT NULL CHECK (voting_domains_active >= 0),
    data_coverage_tag       text NOT NULL,
    evidence_ids            jsonb NOT NULL DEFAULT '[]'::jsonb,
    created_at              timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_v4_posteriors_aoi_tk
    ON v4_state_posteriors (aoi_id, t_k DESC, t_v DESC);

-- 9. Quote-Verified Red-Team ACH Hypothesis Dossiers
CREATE TABLE IF NOT EXISTS v4_hypothesis_dossiers (
    dossier_id                      text PRIMARY KEY CHECK (btrim(dossier_id) <> ''),
    aoi_id                          text NOT NULL CHECK (btrim(aoi_id) <> ''),
    t_v                             timestamptz NOT NULL,
    t_k                             timestamptz NOT NULL,
    posterior_id                    text REFERENCES v4_state_posteriors(posterior_id),
    hypotheses_json                 jsonb NOT NULL,
    strongest_benign_counterarg     text NOT NULL,
    verified_evidence_ids           jsonb NOT NULL DEFAULT '[]'::jsonb,
    verified_quotes                 jsonb NOT NULL DEFAULT '[]'::jsonb,
    disconfirming_observables       jsonb NOT NULL DEFAULT '[]'::jsonb,
    model_id                        text NOT NULL,
    grounding_rejection_rate        double precision NOT NULL DEFAULT 0.0
                                        CHECK (grounding_rejection_rate >= 0.0 AND grounding_rejection_rate <= 1.0),
    created_at                      timestamptz NOT NULL DEFAULT clock_timestamp()
);

CREATE INDEX IF NOT EXISTS idx_v4_dossiers_aoi_tk
    ON v4_hypothesis_dossiers (aoi_id, t_k DESC);

-- 10. Immutable Experiment Registry (PSR / DSR Trial Accounting)
CREATE TABLE IF NOT EXISTS v4_experiment_registry (
    experiment_id       text PRIMARY KEY CHECK (btrim(experiment_id) <> ''),
    created_at_utc      timestamptz NOT NULL,
    git_hash            text NOT NULL,
    arm_name            text NOT NULL,
    model_family        text NOT NULL,
    target_name         text NOT NULL,
    feature_list        jsonb NOT NULL DEFAULT '[]'::jsonb,
    hyperparams_json    jsonb NOT NULL DEFAULT '{}'::jsonb,
    n_folds             integer NOT NULL CHECK (n_folds >= 0),
    n_episodes          integer NOT NULL CHECK (n_episodes >= 0),
    n_trials_cumulative integer NOT NULL CHECK (n_trials_cumulative >= 1),
    roc_auc             double precision,
    pr_auc              double precision,
    brier_score         double precision,
    bss                 double precision,
    log_loss            double precision,
    conformal_coverage  double precision,
    net_sharpe          double precision,
    sortino             double precision,
    calmar              double precision,
    max_drawdown        double precision,
    psr                 double precision,
    dsr                 double precision,
    status              text NOT NULL CHECK (status IN (
                            'PROMOTED_DEFAULT', 'BENCHMARK_ARM',
                            'REJECTED_BY_ABLATION', 'INSUFFICIENT_SAMPLE'
                        )),
    notes               text NOT NULL DEFAULT ''
);

DROP TRIGGER IF EXISTS trg_v4_experiment_registry_immutable ON v4_experiment_registry;
CREATE TRIGGER trg_v4_experiment_registry_immutable
    BEFORE UPDATE OR DELETE ON v4_experiment_registry
    FOR EACH ROW EXECUTE FUNCTION neton_forbid_mutation();

-- 11. Closed-Loop Source Reliability History (Rolling BSS)
CREATE TABLE IF NOT EXISTS v4_source_reliability_history (
    record_id       bigserial PRIMARY KEY,
    source_id       text NOT NULL CHECK (btrim(source_id) <> ''),
    evaluated_at    timestamptz NOT NULL,
    n_resolved      integer NOT NULL CHECK (n_resolved >= 0),
    brier_score     double precision,
    brier_skill     double precision,
    reliability_r_s double precision NOT NULL CHECK (reliability_r_s >= 0.0 AND reliability_r_s <= 1.0),
    window_days     integer NOT NULL DEFAULT 90 CHECK (window_days >= 1),
    notes           text NOT NULL DEFAULT ''
);

CREATE INDEX IF NOT EXISTS idx_v4_source_rel_sid
    ON v4_source_reliability_history (source_id, evaluated_at DESC);
