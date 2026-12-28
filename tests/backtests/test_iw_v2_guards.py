"""Unit tests covering strict causality, correlation cap, EOD guard, hysteresis & FAA diff."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pipeline.iw import (
    FamilySignal,
    StateMachineConfig,
    evaluate_eod_market_stress,
    evaluate_faa_novelty_v2,
    evaluate_gnss_jamming,
    fuse_signals_at,
    run_state_machine,
)


def test_tk_zero_lookahead_byte_identical() -> None:
    t0 = datetime(2026, 2, 28, 0, 0, tzinfo=UTC)
    base_sigs = [
        FamilySignal(
            "F_narrative", "narrative_surge_v2", t0 + timedelta(hours=2), 1.8, "precursor", "n1"
        ),
        FamilySignal("F_crowd", "crowd_ramp_v2", t0 + timedelta(hours=4), 1.9, "precursor", "c1"),
    ]
    evals = [t0 + timedelta(hours=h) for h in range(0, 8)]
    tk = t0 + timedelta(hours=6)
    with_future = [
        *base_sigs,
        FamilySignal(
            "F_cyber_infra",
            "cyber_outage_drop",
            tk + timedelta(seconds=1),
            2.5,
            "confirmation",
            "x1",
        ),
        FamilySignal(
            "F_crowd",
            "crowd_confirm_shock_v2",
            tk + timedelta(minutes=5),
            3.6,
            "confirmation",
            "x2",
        ),
    ]
    e_cut = [e for e in evals if e <= tk]
    tr1, s1 = run_state_machine("IR", base_sigs, e_cut)
    tr2, s2 = run_state_machine("IR", with_future, e_cut)
    assert tr1 == tr2
    assert s1 == s2


def test_polymarket_correlation_cap_cannot_force_l3() -> None:
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    # 4 simultaneous Polymarket contracts on same theater MUST cap inside ONE family (F_crowd)
    sigs = [
        FamilySignal("F_crowd", f"crowd_ramp_{i}", t0, 2.5, "precursor", f"m{i}") for i in range(4)
    ]
    snap = fuse_signals_at(sigs, t_eval=t0)
    assert snap.active_families == ("F_crowd",)
    assert snap.family_llrs["F_crowd"] <= 2.8  # strict family cap
    tr, _ = run_state_machine("CU", sigs, [t0])
    assert all(x.to_level in ("L0_NORMAL", "L1_WATCH") for x in tr)


def test_eod_weekend_leakage_guard() -> None:
    # Friday close visible Saturday 06:00Z; Monday post-strike close MUST NOT leak!
    bars = [
        {"close_utc": "2026-12-24T21:00:00Z", "close": 70.0},
        {"close_utc": "2026-12-25T21:00:00Z", "close": 70.5},
        {"close_utc": "2026-12-28T21:00:00Z", "close": 82.0},  # +16% AFTER Monday close
    ]
    sat_tk = datetime(2026, 12, 26, 6, 0, tzinfo=UTC)
    mon_post = datetime(2026, 12, 28, 22, 0, tzinfo=UTC)
    assert evaluate_eod_market_stress(bars, as_of_tk=sat_tk, symbol="CL=F") == []
    assert len(evaluate_eod_market_stress(bars, as_of_tk=mon_post, symbol="CL=F")) == 1


def test_campaign_lock_classifies_continuation() -> None:
    t0 = datetime(2026, 2, 28, 6, 15, tzinfo=UTC)
    t_wave2 = datetime(2026, 3, 15, 10, 0, tzinfo=UTC)  # inside 30d lock
    sigs = [
        FamilySignal("F_crowd", "crowd_confirm_shock_v2", t0, 3.6, "confirmation", "onset"),
        FamilySignal(
            "F_narrative", "narrative_surge_v2", t0 + timedelta(days=5), 1.5, "precursor", "keep"
        ),
        FamilySignal(
            "F_narrative", "narrative_surge_v2", t0 + timedelta(days=10), 1.5, "precursor", "keep"
        ),
        FamilySignal(
            "F_narrative", "narrative_surge_v2", t0 + timedelta(days=14), 1.5, "precursor", "keep"
        ),
        FamilySignal("F_crowd", "crowd_confirm_shock_v2", t_wave2, 3.6, "confirmation", "wave2"),
    ]
    evals = [t0, t0 + timedelta(days=2), t0 + timedelta(days=14), t_wave2]
    tr, _ = run_state_machine("IR", sigs, evals)
    onset_tr = [x for x in tr if x.ts == t0]
    wave2_tr = [x for x in tr if x.ts == t_wave2]
    assert onset_tr and onset_tr[0].horizon_class == "confirmation"
    assert wave2_tr and wave2_tr[0].horizon_class == "continuation"
    assert wave2_tr[0].campaign_locked is True


def test_hysteresis_and_kp_suppression() -> None:
    t0 = datetime(2026, 12, 24, 12, 0, tzinfo=UTC)
    gnss = evaluate_gnss_jamming(
        [{"date": "2026-12-24", "max_score": 0.65}],
        {"2026-12-24": 5.67},
        as_of_tk=datetime(2026, 12, 25, 0, 0, tzinfo=UTC),
    )
    assert len(gnss) == 1 and gnss[0].suppressed_reason is not None and gnss[0].llr == 0.0

    # Hysteresis: signal between tau_down (0.8) and tau_up (1.4) stays in L1_WATCH once entered
    cfg = StateMachineConfig(tau_up_l1=1.4, tau_down_l1=0.8)
    sigs = [
        FamilySignal("F_narrative", "narrative_surge_v2", t0, 1.8, "precursor", "up"),
        FamilySignal(
            "F_narrative", "narrative_surge_v2", t0 + timedelta(hours=40), 1.1, "precursor", "hold"
        ),
    ]
    tr, _ = run_state_machine("CU", sigs, [t0, t0 + timedelta(hours=40)], cfg=cfg)
    assert len(tr) == 1 and tr[0].to_level == "L1_WATCH"


def test_faa_template_diff_suppresses_boilerplate_fca022() -> None:
    advs = [
        {
            "date": f"12{d:02d}2026",
            "advn": 19,
            "header": f"ATCSCC ADVZY 019 DCC 12/{d:02d}/2026 FCA RQD",
            "remarks": (
                "NAME: FCA022:MIA_AND_SATS_VIA_DEEP_WATER IMPLEMENTED DUE TO "
                "SPECIAL OPERATIONS MAPYL GRATX CNNOR"
            ),
            "matched_kws": ["SPECIAL OPERATIONS", "DEEP WATER", "FCA022"],
        }
        for d in range(20, 27)
    ]
    out = evaluate_faa_novelty_v2(advs, as_of_tk=datetime(2026, 12, 27, 0, 0, tzinfo=UTC))
    assert out == []
