"""Tests for I&W v2.1 bug fixes and Polymarket Data API v2 parser."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from collectors.geopolitics.polymarket import infer_theater, parse_polymarket_prices_v2
from pipeline.iw import (
    FamilySignal,
    evaluate_narrative_v2,
    fuse_signals_at,
    run_state_machine,
)


def test_v21_rhetoric_only_burst_cannot_trigger_l4() -> None:
    """High-volume rhetoric spike (strike_n=120, active_hits=0) MUST NOT confirm L4 in v2.1."""
    t0 = datetime(2026, 1, 1, 0, 0, tzinfo=UTC)
    slices = [
        {
            "ts": (t0 + timedelta(hours=6 * i)).isoformat(),
            "http": 200,
            "strike_n": 3,
            "kinetic_weighted": 3.0,
            "active_ops_hits": 0,
            "rhetoric_hits": 2,
            "n_eff": 1,
        }
        for i in range(12)
    ]
    # Huge rhetoric-only spike (no active operational hit!)
    slices.append(
        {
            "ts": (t0 + timedelta(hours=72)).isoformat(),
            "http": 200,
            "strike_n": 120,
            "kinetic_weighted": 120.0,
            "active_ops_hits": 0,
            "rhetoric_hits": 10,
            "n_eff": 15,
        }
    )
    sigs = evaluate_narrative_v2(slices, as_of_tk=t0 + timedelta(hours=80), min_warmup_pts=8)
    assert all(s.horizon_class != "confirmation" for s in sigs)

    # Same volume WITH active operational hits MUST confirm L4!
    slices[-1]["active_ops_hits"] = 4
    sigs_real = evaluate_narrative_v2(slices, as_of_tk=t0 + timedelta(hours=80), min_warmup_pts=8)
    assert any(s.horizon_class == "confirmation" for s in sigs_real)


def test_v21_macro_ctx_cannot_promote_l1_to_l2() -> None:
    """F_macro_ctx is context-only and MUST NOT pair with F_narrative to enter L2_ELEVATED."""
    t0 = datetime(2026, 5, 10, 12, 0, tzinfo=UTC)
    sigs = [
        FamilySignal("F_narrative", "narrative_surge_v2", t0, 2.5, "precursor", "narr"),
        FamilySignal("F_macro_ctx", "eod_market_stress", t0, 0.8, "precursor", "CL=F +4%"),
    ]
    snap = fuse_signals_at(sigs, t_eval=t0)
    assert "F_macro_ctx" in snap.active_families
    assert snap.escalation_families == ("F_narrative",)
    tr, _ = run_state_machine("IR", sigs, [t0])
    assert all(t.to_level in ("L0_NORMAL", "L1_WATCH") for t in tr)


def test_polymarket_v2_parser_and_theater_inference() -> None:
    assert infer_theater("US strike on Cuba by December 31?") == "CU"
    assert infer_theater("US strikes Iran by March 31?") == "IR"
    assert infer_theater("Another US strike on Venezuela?") == "VE"
    doc = {
        "data": [
            {"timestamp": 1798441500, "price": 0.1285, "resolution_seconds": 300},
            {"timestamp": 1798441800, "price": 0.9775, "resolution_seconds": 300},
        ]
    }
    rows = parse_polymarket_prices_v2(
        doc,
        slug="us-strike-on-cuba-by",
        theater="CU",
        artifact_id="a" * 64,
        ingested_at=datetime(2026, 12, 28, 8, 0, tzinfo=UTC),
    )
    assert len(rows) == 2
    assert rows[0]["series_id"] == "polymarket:us-strike-on-cuba-by:CU"
    assert rows[1]["value"] == 0.9775
