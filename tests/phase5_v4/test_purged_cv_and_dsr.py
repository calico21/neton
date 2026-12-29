"""Adversarial Suite 6: Purged/embargoed CV, DSR monotonicity, cooldown & neutral spread."""

from __future__ import annotations

import itertools
from datetime import UTC, datetime, timedelta

import pytest

from pipeline.quant.dsr_registry import compute_dsr
from pipeline.quant.walkforward_ml import PurgedEmbargoedWalkForwardSplit
from pipeline.shadow_eval import (
    build_leontief_spread_basket,
    check_fade_bluff_eligibility,
    compute_shadow_summary_stats,
    deduplicate_episodes,
    round_trip_cost_bps,
    select_delayed_fill_bar,
)


def test_purged_embargoed_walkforward_zero_overlap_and_gaps() -> None:
    t0 = datetime(2020, 1, 1, tzinfo=UTC)
    timestamps = [t0 + timedelta(days=i * 5) for i in range(120)]
    total_span_s = (timestamps[-1] - timestamps[0]).total_seconds()
    purge_days = 20
    embargo_pct = 0.05
    min_embargo_s = total_span_s * embargo_pct

    splitter = PurgedEmbargoedWalkForwardSplit(
        n_splits=5, purge_days=purge_days, embargo_pct=embargo_pct
    )
    folds = list(splitter.split(timestamps))
    assert len(folds) == 5

    for train_idx, val_idx in folds:
        train_set = set(train_idx.tolist())
        val_set = set(val_idx.tolist())
        assert train_set.isdisjoint(val_set)

        t_val_min = timestamps[int(val_idx.min())]
        t_val_max = timestamps[int(val_idx.max())]
        for j in train_set:
            tj = timestamps[j]
            if tj < t_val_min:
                assert (t_val_min - tj).total_seconds() >= purge_days * 86400.0
            else:
                assert (tj - t_val_max).total_seconds() >= min_embargo_s


def test_dsr_strictly_decreases_as_n_trials_increases() -> None:
    trial_counts = [1, 2, 5, 10, 50, 200, 1000]
    dsr_vals = [
        compute_dsr(sr_hat=0.35, n_obs=60, n_trials=n, trial_sr_std=0.25)
        for n in trial_counts
    ]
    for prev, curr in itertools.pairwise(dsr_vals):
        assert curr < prev, f"Expected DSR to strictly decrease: {dsr_vals}"


def test_deduplicate_episodes_72h_cooldown() -> None:
    t0 = datetime(2026, 12, 1, 0, 0, tzinfo=UTC)
    snapshots = [
        {
            "snapshot_id": "s1",
            "aoi_id": "hormuz_gulf",
            "book": "BUILDUP_LONG",
            "t_k": t0.isoformat(),
        },
        {
            "snapshot_id": "s2",
            "aoi_id": "hormuz_gulf",
            "book": "BUILDUP_LONG",
            "t_k": (t0 + timedelta(hours=12)).isoformat(),
        },
        {
            "snapshot_id": "s3",
            "aoi_id": "hormuz_gulf",
            "book": "BUILDUP_LONG",
            "t_k": (t0 + timedelta(hours=71, minutes=59)).isoformat(),
        },
        # Exactly 72h later -> new distinct episode
        {
            "snapshot_id": "s4",
            "aoi_id": "hormuz_gulf",
            "book": "BUILDUP_LONG",
            "t_k": (t0 + timedelta(hours=72)).isoformat(),
        },
        # Different AOI inside cooldown -> kept
        {
            "snapshot_id": "s5",
            "aoi_id": "taiwan_strait",
            "book": "BUILDUP_LONG",
            "t_k": (t0 + timedelta(hours=6)).isoformat(),
        },
    ]
    deduped = deduplicate_episodes(snapshots, cooldown_hours=72.0)
    kept_ids = [s["snapshot_id"] for s in deduped]
    assert kept_ids == ["s1", "s5", "s4"]
    assert all(str(s["episode_id"]).startswith("ep_") for s in deduped)


def test_shadow_cost_fill_lag_bluff_block_sample_gate_and_neutral_basket() -> None:
    assumptions = {"spread_bps": 8.0, "fee_bps": 5.0, "slippage_bps": 7.0}
    assert round_trip_cost_bps(assumptions) == pytest.approx(20.0)
    assert round_trip_cost_bps(assumptions, futures_roll_bps=6.5) == pytest.approx(26.5)

    t_k = datetime(2026, 12, 5, 10, 0, tzinfo=UTC)
    bars = [
        {"bar_time": (t_k + timedelta(minutes=10)).isoformat(), "close": 100.0, "status": "OK"},
        {"bar_time": (t_k + timedelta(minutes=15)).isoformat(), "close": 101.0, "status": "OK"},
    ]
    fill = select_delayed_fill_bar(bars, t_k=t_k, latency_minutes=15)
    assert fill is not None and fill["close"] == 101.0

    # INSUFFICIENT_PHYSICAL_DATA MUST block FADE_BLUFF
    ok, reason = check_fade_bluff_eligibility(
        {
            "escalation_level": "DEADLINE_NO_EXECUTION",
            "data_coverage_tag": "INSUFFICIENT_PHYSICAL_DATA",
            "rhetoric_score": 0.90,
            "anti_echo_entropy": 0.20,
            "edge_vs_market": 0.25,
        },
        assumptions,
    )
    assert ok is False
    assert reason == "BLOCKED_INSUFFICIENT_PHYSICAL_DATA"

    # n_resolved < 30 MUST gate Sharpe/Sortino with INSUFFICIENT_SAMPLE
    trades_small = [
        {
            "status": "RESOLVED",
            "net_return": 0.01,
            "outcome_label": 1,
            "p_materialize": 0.7,
            "polymarket_implied_p": 0.5,
        }
        for _ in range(29)
    ]
    stats = compute_shadow_summary_stats(trades_small, min_resolved_for_stats=30)
    assert stats["sample_status"] == "INSUFFICIENT_SAMPLE"
    assert stats["sharpe"] is None
    assert stats["sortino"] is None

    # Market-neutral relative value basket MUST have net_exposure == 0.0
    delta_x = {
        "BRENT_CRUDE": 0.92,
        "LNG_CARGO": 0.74,
        "XOM": 0.45,
        "AIRLINES_JETS": -0.35,
        "TSMC": -0.52,
        "SPY": -0.18,
    }
    basket = build_leontief_spread_basket(
        delta_x, top_k=2, kelly_fraction=0.25, realized_vol=0.25, target_vol=0.10
    )
    assert basket["status"] == "OK"
    assert basket["net_exposure"] == 0.0
    assert basket["gross_exposure"] > 0.0
    assert set(basket["long_legs"]).isdisjoint(set(basket["short_legs"]))
