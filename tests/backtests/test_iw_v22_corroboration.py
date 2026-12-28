"""Unit tests for v2.2 dual-channel L4_CONFIRMED vs L4_UNCORROBORATED gating."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pipeline.iw import FamilySignal, StateMachineConfig, run_state_machine


def test_v22_single_channel_gdelt_caps_at_l4_uncorroborated() -> None:
    t0 = datetime(2026, 2, 1, 12, 0, tzinfo=UTC)
    sigs = [
        FamilySignal(
            "F_narrative",
            "narrative_confirm_v2",
            t0,
            3.6,
            "confirmation",
            "single-channel GDELT spike",
        )
    ]
    cfg = StateMachineConfig(l4_require_corroboration=True)
    tr, _ = run_state_machine("IR", sigs, [t0], cfg=cfg)
    assert tr and tr[-1].to_level == "L4_UNCORROBORATED"

    # Adding a second independent family promotes to L4_CONFIRMED!
    sigs2 = [
        *sigs,
        FamilySignal(
            "F_crowd",
            "crowd_ramp_v2",
            t0 - timedelta(hours=2),
            1.6,
            "precursor",
            "corroborating Polymarket ramp",
        ),
    ]
    tr2, _ = run_state_machine("IR", sigs2, [t0], cfg=cfg)
    assert tr2 and tr2[-1].to_level == "L4_CONFIRMED"


def test_v22_vertical_polymarket_shock_self_corroborates() -> None:
    t0 = datetime(2026, 12, 28, 7, 10, tzinfo=UTC)
    sigs = [
        FamilySignal(
            "F_crowd",
            "crowd_confirm_shock_v2",
            t0,
            3.6,
            "confirmation",
            "vertical shock 12.8% -> 97.8%",
        )
    ]
    tr, _ = run_state_machine(
        "CU", sigs, [t0], cfg=StateMachineConfig(l4_require_corroboration=True)
    )
    assert tr and tr[-1].to_level == "L4_CONFIRMED"
