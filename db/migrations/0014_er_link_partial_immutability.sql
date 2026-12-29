-- Neton Migration 0014: Partial Immutability Guard on v4_entity_resolution_links.
-- Strictly additive: leaves migrations 0001..0013 and all live rows untouched.
--
-- Forbids DELETE and forbids mutating any identity/scoring/evidence column on
-- v4_entity_resolution_links. ONLY reversible split metadata (`split_at`,
-- `retracted_at`, `split_reason`) may transition from NULL to a value.

CREATE OR REPLACE FUNCTION neton_v4_er_links_partial_immutable()
RETURNS trigger
LANGUAGE plpgsql
AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        RAISE EXCEPTION 'Table %.% is append-only (DELETE forbidden); retract via split_at/retracted_at instead.',
            TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;

    IF NEW.link_id IS DISTINCT FROM OLD.link_id
       OR NEW.member_id IS DISTINCT FROM OLD.member_id
       OR NEW.canonical_id IS DISTINCT FROM OLD.canonical_id
       OR NEW.relation_kind IS DISTINCT FROM OLD.relation_kind
       OR NEW.stage IS DISTINCT FROM OLD.stage
       OR NEW.llr_score IS DISTINCT FROM OLD.llr_score
       OR NEW.merged_at IS DISTINCT FROM OLD.merged_at
       OR NEW.evidence_json IS DISTINCT FROM OLD.evidence_json THEN
        RAISE EXCEPTION 'Table %.% forbids mutating identity/scoring/evidence columns (only split_at, retracted_at, split_reason may be set).',
            TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;

    IF OLD.split_at IS NOT NULL AND NEW.split_at IS DISTINCT FROM OLD.split_at THEN
        RAISE EXCEPTION 'Table %.% forbids overwriting an already-set split_at timestamp.',
            TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;

    IF OLD.retracted_at IS NOT NULL AND NEW.retracted_at IS DISTINCT FROM OLD.retracted_at THEN
        RAISE EXCEPTION 'Table %.% forbids overwriting an already-set retracted_at timestamp.',
            TG_TABLE_SCHEMA, TG_TABLE_NAME
            USING ERRCODE = 'restrict_violation';
    END IF;

    RETURN NEW;
END;
$$;

DROP TRIGGER IF EXISTS trg_v4_er_links_partial_immutable ON v4_entity_resolution_links;
CREATE TRIGGER trg_v4_er_links_partial_immutable
    BEFORE UPDATE OR DELETE ON v4_entity_resolution_links
    FOR EACH ROW EXECUTE FUNCTION neton_v4_er_links_partial_immutable();
