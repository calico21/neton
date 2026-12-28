"""Tests for Verdict Engine guardrails, CAMEO translation, scoring, and zero lookahead."""

from __future__ import annotations

import hashlib
import math
import os
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest

from pipeline.backtest_verdicts import (
    classify_error,
    classify_outcome_status,
    compute_brier,
    compute_log_loss,
)
from pipeline.signal_connectors import (
    _cb_is_open,
    _cb_record_fail,
    _cb_record_ok,
    compute_ew_and_infra_signals,
    query_cdse_sentinel1_scenes,
)
from pipeline.verdict import (
    VerdictModel,
    apply_verdict_guardrails,
    apply_warmup_shrinkage,
    build_verdict_context,
    compute_escalation_level,
    deterministic_verdict_fallback,
    extract_counter_indicators,
    format_gdelt_narrative,
    split_family_horizons,
)

DEFAULT_DSN = os.environ.get(
    "NETON_TEST_DSN",
    "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo",
)


def test_format_gdelt_narrative_strips_pipes_and_translates_cameo() -> None:
    label, is_official, ckey = format_gdelt_narrative(
        {
            "event_code": "043",
            "event_root_code": "04",
            "actor1_code": "GOV",
            "actor1_name": "MINISTRY",
            "actor2_name": "NAVY",
            "action_geo_fullname": "Gibraltar, Gibraltar",
        },
        "MINISTRY | 043 | NAVY | Gibraltar",
    )
    assert "|" not in label
    assert "host visit" in label
    assert is_official is True
    assert ckey == "04:gibraltar:host visit"


def test_guardrail_invalid_evidence_id_downgrades_to_likely_noise() -> None:
    raw = VerdictModel(
        verdict="Active military strike imminent",
        category="MIL_ACTIVITY",
        signal_vs_noise="CONFIRMED_PHYSICAL",
        predicted_next="Strikes expand across corridor next 48h",
        p_materialize=0.92,
        p_noise_or_spin=0.05,
        horizon_hours=72,
        lead_indicators=["MIL track", "fake tag"],
        disqualifiers=[],
        evidence_ids=["alert:real-1", "alert:hallucinated-99"],
    )
    ctx = {
        "physical_signals": [{"id": "alert:real-1", "domain": "ADS-B/MIL"}],
        "narrative_claims": [],
        "contradictions_or_missing": [],
    }
    checked, flags = apply_verdict_guardrails(raw, ctx, {"alert:real-1"})
    assert checked.evidence_ids == ["alert:real-1"]
    assert checked.signal_vs_noise == "LIKELY_NOISE"
    assert checked.p_materialize <= 0.25
    assert checked.p_noise_or_spin >= 0.70
    assert any("invalid_evidence_id_downgrade" in f for f in flags)


def test_guardrail_narrative_only_caps_p_materialize_035() -> None:
    raw = VerdictModel(
        verdict="Major naval blockade expected",
        category="DIPLOMATIC_SIGNAL",
        signal_vs_noise="CONFIRMED_PHYSICAL",
        predicted_next="Blockade begins within 48 hours",
        p_materialize=0.88,
        p_noise_or_spin=0.10,
        horizon_hours=72,
        lead_indicators=["headline spike"],
        disqualifiers=[],
        evidence_ids=["ev:gdelt-1"],
    )
    ctx = {
        "physical_signals": [],
        "narrative_claims": [{"id": "ev:gdelt-1", "source_count": 1, "official_or_gov": True}],
        "contradictions_or_missing": ["NO_PHYSICAL_CORROBORATION", "SINGLE_SOURCE_NARRATIVE"],
    }
    checked, flags = apply_verdict_guardrails(raw, ctx, {"ev:gdelt-1"})
    assert checked.p_materialize <= 0.35
    assert checked.signal_vs_noise == "NARRATIVE_ONLY"
    assert checked.p_noise_or_spin >= 0.65
    assert "and_gate_0_families_cap_035" in flags


def test_scoring_metrics_and_error_classification() -> None:
    brier = compute_brier([0.8, 0.2], [1, 0])
    assert brier is not None and math.isclose(brier, 0.04, rel_tol=1e-6)
    ll = compute_log_loss([0.8, 0.2], [1, 0])
    assert ll is not None and math.isclose(ll, -math.log(0.8), rel_tol=1e-6)

    assert (
        classify_error(
            p_materialize=0.20,
            p_noise_or_spin=0.70,
            category="ROUTINE_NOISE",
            materialized=1,
            noise_or_spin=0,
            lead_hours=24.0,
        )
        == "MISSED_EARLY"
    )
    assert (
        classify_error(
            p_materialize=0.72,
            p_noise_or_spin=0.20,
            category="MIL_ACTIVITY",
            materialized=0,
            noise_or_spin=1,
            lead_hours=12.0,
        )
        == "FALLEN_FOR_SPIN"
    )
    assert (
        classify_error(
            p_materialize=0.75,
            p_noise_or_spin=0.15,
            category="AIRSPACE_CLOSURE",
            materialized=1,
            noise_or_spin=0,
            lead_hours=48.0,
        )
        == "NARROW_HIT_EARLY"
    )
    assert (
        classify_error(
            p_materialize=0.18,
            p_noise_or_spin=0.80,
            category="LIKELY_SPIN_OR_FAKE",
            materialized=0,
            noise_or_spin=1,
            lead_hours=24.0,
        )
        == "CORRECT_SPIN_REJECT"
    )


def test_right_censored_pending_horizon_and_clean_fallback_name() -> None:
    anchor = datetime(2026, 12, 28, 18, 0, tzinfo=UTC)
    assert (
        classify_outcome_status(
            anchor_utc=anchor,
            t_c=anchor - timedelta(hours=2),
            horizon_hours=72,
            materialized=0,
            is_pre_ingest=False,
        )
        == "PENDING_HORIZON"
    )
    assert (
        classify_outcome_status(
            anchor_utc=anchor,
            t_c=anchor - timedelta(hours=2),
            horizon_hours=72,
            materialized=1,
            is_pre_ingest=False,
        )
        == "RESOLVED"
    )
    assert (
        classify_outcome_status(
            anchor_utc=anchor,
            t_c=anchor - timedelta(hours=72),
            horizon_hours=72,
            materialized=0,
            is_pre_ingest=False,
        )
        == "RESOLVED"
    )

    v_ofac, _ = deterministic_verdict_fallback(
        {
            "name": "GAZPROMNEFT NORDWEST (MMSI 273355640)",
            "physical_signals": [{"id": "alert:ofac-1", "domain": "AIS/OFAC"}],
            "narrative_claims": [],
            "contradictions_or_missing": [],
            "counts": {"ais_ofac_alerts": 1},
        },
        {"alert:ofac-1"},
    )
    assert v_ofac.verdict == "Sanctioned vessel active near GAZPROMNEFT NORDWEST"
    assert "(" not in v_ofac.verdict


def test_and_gate_family_caps_and_counter_indicator_deduction() -> None:
    # 0 physical families -> hard cap <= 0.35 + counter-indicator deduction
    counters, ratios = extract_counter_indicators(
        narrative_claims=[
            {
                "claim": "Officials announce postponed deadline amid mediation talks",
                "root_code": "04",
            },
            {"claim": "Threat warning repeated without strike action", "root_code": "13"},
            {"claim": "Threat warning repeated", "root_code": "13"},
            {"claim": "Diplomatic consult continues", "root_code": "04"},
        ],
        cameo_threat_count=4,
        cameo_action_count=1,
        cameo_deesc_count=3,
        cameo_total_count=8,
    )
    assert any(c.startswith("DIPLO_STAND_DOWN_TERMS:") for c in counters)
    assert ratios["cameo_deescalation_ratio"] >= 0.30

    raw_high = VerdictModel(
        verdict="High strike risk reported across corridor",
        category="MIL_ACTIVITY",
        signal_vs_noise="CONFIRMED_PHYSICAL",
        predicted_next="Strikes expected within the next 48 hours",
        p_materialize=0.85,
        p_noise_or_spin=0.10,
        evidence_ids=["ev:1"],
    )
    v0, f0 = apply_verdict_guardrails(
        raw_high,
        {
            "physical_signals": [],
            "active_physical_families": [],
            "counter_indicators": counters,
        },
        {"ev:1"},
    )
    assert v0.p_materialize <= 0.35
    assert v0.p_materialize < 0.35  # deducted further by counter-indicators
    assert v0.signal_vs_noise == "DEADLINE_NO_EXECUTION"
    assert v0.category == "DEADLINE_NO_EXECUTION"
    assert "and_gate_0_families_cap_035" in f0
    assert "counter_indicator_deduction" in f0

    # 1 physical family -> capped <= 0.55 and downgraded to MIXED
    v1, f1 = apply_verdict_guardrails(
        raw_high.model_copy(update={"evidence_ids": ["alert:mil-1"]}),
        {
            "physical_signals": [{"id": "alert:mil-1", "domain": "ADS-B/MIL"}],
            "active_physical_families": ["AIR_TANKER_ISR"],
            "counter_indicators": [],
        },
        {"alert:mil-1"},
    )
    assert v1.p_materialize == 0.55
    assert v1.signal_vs_noise == "MIXED"
    assert "and_gate_1_family_cap_055" in f1

    # >= 2 independent physical domains -> allowed >= 0.60 & CONFIRMED_PHYSICAL
    v2, f2 = apply_verdict_guardrails(
        raw_high.model_copy(update={"evidence_ids": ["alert:mil-1", "alert:ais-1"]}),
        {
            "physical_signals": [
                {"id": "alert:mil-1", "domain": "ADS-B/MIL"},
                {"id": "alert:ais-1", "domain": "AIS/OFAC"},
            ],
            "active_physical_families": ["AIR", "MARITIME"],
            "counter_indicators": [],
        },
        {"alert:mil-1", "alert:ais-1"},
    )
    assert v2.p_materialize == 0.85
    assert v2.signal_vs_noise == "CONFIRMED_PHYSICAL"
    assert not any("and_gate_" in x for x in f2)

    # Anti-double-counting: two sub-signals inside AIR collapse to 1 vote (cap 0.55)
    v_air_dup, f_air_dup = apply_verdict_guardrails(
        raw_high.model_copy(update={"evidence_ids": ["alert:mil-1", "feed:czib-1"]}),
        {
            "physical_signals": [
                {"id": "alert:mil-1", "domain": "ADS-B/MIL"},
                {"id": "feed:czib-1", "domain": "CZIB/NOTAM"},
            ],
            "active_physical_families": ["AIR_TANKER_ISR", "AIRSPACE_ADVISORY"],
            "counter_indicators": [],
        },
        {"alert:mil-1", "feed:czib-1"},
    )
    assert v_air_dup.active_physical_families == ["AIR"]
    assert v_air_dup.p_materialize == 0.55
    assert v_air_dup.signal_vs_noise == "MIXED"
    assert "and_gate_1_family_cap_055" in f_air_dup


def test_warmup_shrinkage_escalation_ladder_and_connectors(monkeypatch: pytest.MonkeyPatch) -> None:
    # Warmup shrinkage pulls 1-2d baseline spike ratios conservatively toward 1.0
    assert apply_warmup_shrinkage(4.0, baseline_days=0.0, maturity_days=7.0) == 1.0
    assert apply_warmup_shrinkage(4.0, baseline_days=7.0, maturity_days=7.0) == 4.0
    shrunk = apply_warmup_shrinkage(4.0, baseline_days=1.0, maturity_days=7.0)
    assert 1.0 < shrunk < 2.0

    # Escalation ladder & fast/slow horizon split
    fast, slow = split_family_horizons(
        ["AIR_TANKER_ISR", "AIRSPACE_ADVISORY", "MARITIME_EVASIVE", "SAR_OPTICAL"]
    )
    assert fast == ["AIRSPACE_ADVISORY", "AIR_TANKER_ISR"]
    assert slow == ["MARITIME_EVASIVE", "SAR_OPTICAL"]

    assert (
        compute_escalation_level(
            active_physical_families=[],
            rhetoric_score=0.2,
            counter_indicators=[],
        )
        == "L1_WATCH"
    )
    assert (
        compute_escalation_level(
            active_physical_families=[],
            rhetoric_score=0.65,
            counter_indicators=["DIPLO_COOP_RATIO:0.40"],
        )
        == "DEADLINE_NO_EXECUTION"
    )
    assert (
        compute_escalation_level(
            active_physical_families=[],
            rhetoric_score=0.65,
            counter_indicators=[],
            prediction_market_signal="CONFIRMING",
        )
        == "L2_ELEVATED"
    )
    assert (
        compute_escalation_level(
            active_physical_families=["AIRSPACE_ADVISORY"],
            rhetoric_score=0.5,
            counter_indicators=[],
            compound_closure_confirmed=True,
        )
        == "L3_HIGH"
    )
    assert (
        compute_escalation_level(
            active_physical_families=["AIR", "MARITIME", "EW_NET"],
            rhetoric_score=0.5,
            counter_indicators=[],
        )
        == "L4_CONFIRMED"
    )

    # Circuit breaker opens after 3 consecutive failures and resets on ok
    cb_key = f"test_cb_{uuid.uuid4().hex[:8]}"
    assert _cb_is_open(cb_key) is False
    for _ in range(3):
        _cb_record_fail(cb_key, cooldown_s=60.0)
    assert _cb_is_open(cb_key) is True
    _cb_record_ok(cb_key)
    assert _cb_is_open(cb_key) is False

    # CDSE auth status honesty when env vars absent
    monkeypatch.delenv("CDSE_CLIENT_ID", raising=False)
    monkeypatch.delenv("CDSE_CLIENT_SECRET", raising=False)
    cdse_skip = query_cdse_sentinel1_scenes(
        [-85.5, 19.5, -73.8, 24.5],
        datetime(2026, 12, 20, tzinfo=UTC),
        datetime(2026, 12, 28, tzinfo=UTC),
        rhetoric_score=0.10,
    )
    assert cdse_skip["status"] == "SKIPPED_LOW_RHETORIC"
    assert cdse_skip["auth_status"] == "CDSE_AUTH_MISSING"

    # High Kp >= 5.0 strictly suppresses EW_GNSS_CLEAN
    ew_sup = compute_ew_and_infra_signals(
        None,  # type: ignore[arg-type]
        bbox=[-85.5, 19.5, -73.8, 24.5],
        country_iso2=None,
        t_v=datetime(2026, 12, 28, tzinfo=UTC),
        t_k=datetime(2026, 12, 28, tzinfo=UTC),
        kp_index=6.0,
    )
    assert ew_sup["kp_suppressed"] is True
    assert ew_sup["ew_clean_active"] is False


def test_zero_lookahead_leakage_bitemporal_context() -> None:
    """Inserting/modifying records with ingested_at > t_c MUST NOT change t_c verdict input."""
    t_c = datetime(2026, 12, 28, 15, 0, tzinfo=UTC)
    future_tk = t_c + timedelta(hours=2)
    past_tv = t_c - timedelta(hours=1)
    target = {
        "verdict_id": "test:zero_lookahead",
        "name": "Havana FIR (MUFH)",
        "lat": 23.13,
        "lon": -82.38,
        "bbox": [-85.5, 19.5, -73.8, 24.5],
        "radius_km": 400.0,
        "keywords": ["mufh", "czib", "havana"],
        "warmup_baseline": False,
    }

    try:
        conn = psycopg.connect(DEFAULT_DSN)
    except psycopg.OperationalError:
        pytest.skip("Postgres unavailable")

    with conn, conn.transaction():
        ctx_before, ids_before, hash_before = build_verdict_context(
            conn, target=target, t_v=t_c, t_k=t_c
        )
        fb_before, _ = deterministic_verdict_fallback(ctx_before, ids_before)

        # Inject a FUTURE-ingested alert AND a retroactive event (event_time <= t_c,
        # ingested_at > t_c) inside the exact target bbox — classic bitemporal leak trap.
        unique_key = f"leak-test-{uuid.uuid4().hex[:10]}"
        with conn.cursor() as cur:
            cur.execute(
                """
                INSERT INTO fusion_alerts (
                    id, alert_key, alert_type, severity, score, title, summary,
                    lat, lon, valid_range, evidence, ingested_at
                ) VALUES (
                    %s, %s, 'sanctioned_or_dark_vessel', 'critical', 99.0,
                    'FUTURE LEAK VESSEL', 'Should never appear at t_c',
                    23.13, -82.38, tstzrange(%s, %s, '[)'), '{}'::jsonb, %s
                )
                """,
                (
                    str(uuid.uuid4()),
                    unique_key,
                    past_tv,
                    future_tk,
                    future_tk,
                ),
            )
            art_id = hashlib.sha256(unique_key.encode()).hexdigest()
            cur.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, source_id, uri, content_type,
                    raw_size_bytes, stored_size_bytes, stored_sha256,
                    compression, storage_relpath,
                    fetched_at, ingested_at, knowledge_mode
                ) VALUES (
                    %s, 'gdelt_events', %s, 'application/json',
                    12, 12, %s, 'zstd', %s,
                    %s, %s, 'live'
                )
                """,
                (
                    art_id,
                    f"test://{unique_key}",
                    art_id,
                    f"test/{unique_key}.zst",
                    future_tk,
                    future_tk,
                ),
            )
            cur.execute(
                """
                INSERT INTO events (
                    id, logical_key, revision_no, record_kind, source_id,
                    source_record_id, event_type, severity, confidence,
                    event_time, source_event_time, time_precision,
                    valid_range, ingested_at, knowledge_mode,
                    lat, lon, geo_precision, summary, payload,
                    artifact_id, provenance_locator
                ) VALUES (
                    %s, %s, 1, 'assert', 'gdelt_events',
                    %s, 'news_incident', 95, 0.9,
                    %s, %s, 'hour',
                    tstzrange(%s, %s, '[)'), %s, 'live',
                    23.13, -82.38, 'point', 'FUTURE LEAK | 195 | HAVANA',
                    '{"event_code":"195","event_root_code":"19","num_sources":5}'::jsonb,
                    %s, '{"kind":"json_path","path":"$.test"}'::jsonb
                )
                """,
                (
                    str(uuid.uuid4()),
                    unique_key,
                    unique_key,
                    past_tv,
                    past_tv.isoformat(),
                    past_tv,
                    future_tk,
                    future_tk,
                    art_id,
                ),
            )

        ctx_after, ids_after, hash_after = build_verdict_context(
            conn, target=target, t_v=t_c, t_k=t_c
        )
        fb_after, _ = deterministic_verdict_fallback(ctx_after, ids_after)

        # Force rollback so test never pollutes the live DB
        raise psycopg.Rollback()

    assert hash_before == hash_after
    assert ctx_before == ctx_after
    assert ids_before == ids_after
    assert fb_before.model_dump() == fb_after.model_dump()
