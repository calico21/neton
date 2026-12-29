"""Unit tests for Neton v4.4 integrity patches."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta

import numpy as np
import pytest

from pipeline.quant.hazard_panel import censor_labels
from pipeline.quant.models_v4_2 import (
    MACRO_CROSS_ASSET_FEATURES,
    oof_probs,
    purged_date_splits,
)
from pipeline.quant.significance import diebold_mariano_hac_test, panel_dm
from pipeline.shadow_eval import (
    check_buildup_cooldown,
    check_buildup_long_eligibility,
    resolve_canonical_theater,
)
from pipeline.verdict import deduct_with_floor


def test_deduct_with_floor_never_raises_p() -> None:
    # Classic bug guard: p=0.10 below floor=0.30 MUST stay 0.10, never jump to 0.30!
    assert deduct_with_floor(0.10, 0.30, 1) == pytest.approx(0.10)
    assert deduct_with_floor(0.10, 0.30, 2) == pytest.approx(0.10)
    # Zero counter indicators returns p untouched
    assert deduct_with_floor(0.45, 0.30, 0) == pytest.approx(0.45)
    # Normal deduction above floor clamps cleanly at floor
    assert deduct_with_floor(0.50, 0.30, 1, step=0.06) == pytest.approx(0.44)
    assert deduct_with_floor(0.32, 0.30, 2, step=0.06) == pytest.approx(0.30)


def test_purged_date_splits_bounds_tz_duplicates_and_single_class() -> None:
    # Build 60 days x 2 theaters with UTC tz-aware timestamps & non-sorted order
    base = datetime(2024, 1, 1, 0, 0, tzinfo=UTC)
    dates_tz = [base + timedelta(days=i) for i in range(60)] * 2
    splits = purged_date_splits(dates_tz, k=3, horizon=7, embargo=20)
    assert len(splits) >= 2
    day_arr = np.asarray([d.strftime("%Y-%m-%d") for d in dates_tz], dtype="datetime64[D]")
    for tr_idx, va_idx in splits:
        va_start = day_arr[va_idx].min()
        va_end = day_arr[va_idx].max()
        # No training row may sit inside [va_start - 10d, va_end + 20d]
        tr_days = day_arr[tr_idx]
        assert np.all(
            (tr_days < va_start - np.timedelta64(10, "D"))
            | (tr_days > va_end + np.timedelta64(20, "D"))
        )
        # Same calendar date must never appear in both train and val across duplicate theaters
        assert len(set(tr_days.tolist()) & set(day_arr[va_idx].tolist())) == 0

    # Also verify ISO strings with Z suffix work cleanly
    iso_dates = [f"2024-03-{d:02d}T00:00:00Z" for d in range(1, 31)] * 2
    splits_iso = purged_date_splits(iso_dates, k=3, horizon=5, embargo=5)
    assert len(splits_iso) >= 1


def test_oof_probs_strictly_out_of_fold_finite_clipped() -> None:
    rng = np.random.default_rng(123)
    n_days = 150
    dates = [f"{(date(2023, 1, 1) + timedelta(days=i)).isoformat()}" for i in range(n_days)]
    x = rng.normal(0.0, 1.0, size=(n_days, len(MACRO_CROSS_ASSET_FEATURES)))
    y = (rng.random(n_days) < 0.25).astype(np.int64)
    p_oof = oof_probs(
        x, y, dates, feature_names=MACRO_CROSS_ASSET_FEATURES, k=3, horizon=7, embargo=10
    )
    assert p_oof.shape == (n_days,)
    fin = np.isfinite(p_oof)
    assert int(fin.sum()) > 100
    assert float(np.min(p_oof[fin])) >= 1e-6
    assert float(np.max(p_oof[fin])) <= 1.0 - 1e-6


def test_panel_dm_matches_manual_daily_bincount_sum() -> None:
    rng = np.random.default_rng(9)
    n_days = 120
    n_theaters = 6
    dates = [
        (date(2024, 1, 1) + timedelta(days=d)).isoformat()
        for d in range(n_days)
        for _ in range(n_theaters)
    ]
    lm = rng.random(n_days * n_theaters) * 0.05
    lb = lm + rng.normal(0.002, 0.01, size=n_days * n_theaters)

    pdm = panel_dm(lm, lb, dates, max_lag=14)
    assert pdm["n_days"] == n_days
    assert pdm["min_theaters_per_day"] == 6
    assert pdm["max_theaters_per_day"] == 6
    assert pdm["non_uniform_theater_days"] is False
    assert math.isclose(pdm["row_mean_delta_loss"], float(np.mean(lm - lb)), rel_tol=1e-12)

    # Manual bincount cross-sectional daily SUM check
    _, inv = np.unique(np.asarray(dates, dtype=object), return_inverse=True)
    d_lm = np.bincount(inv, weights=lm, minlength=n_days)
    d_lb = np.bincount(inv, weights=lb, minlength=n_days)
    ref = diebold_mariano_hac_test(d_lm, d_lb, max_lag=14)
    assert ref["dm_stat"] is not None and ref["p_value_two_sided"] is not None
    assert math.isclose(float(pdm["dm_stat"]), float(ref["dm_stat"]), rel_tol=1e-12)
    assert math.isclose(
        float(pdm["p_value_two_sided"]), float(ref["p_value_two_sided"]), rel_tol=1e-12
    )

    # Also detect non-uniform theater counts per day
    pdm_nu = panel_dm(lm[:-1], lb[:-1], dates[:-1], max_lag=14)
    assert pdm_nu["non_uniform_theater_days"] is True
    assert pdm_nu["min_theaters_per_day"] == 5
    assert pdm_nu["max_theaters_per_day"] == 6


def test_censor_labels_censors_incomplete_ones_and_zeros() -> None:
    ds = [f"2026-12-{d:02d}" for d in range(20, 30)]
    raw = [0, 0, 1, 1, 1, 1, 1, 1, 1, 0]  # e.g., strike on Dec 28 -> 1s on Dec 22..28
    obs = date(2026, 12, 29)
    cens7 = censor_labels(ds, raw, horizon_days=7, observed_through=obs)
    # Dec 20,21,22 have d+7 <= Dec 29; Dec 23..29 MUST ALL be None (even the 1s!)
    assert cens7[:3] == [0, 0, 1]
    assert cens7[3:] == [None] * 7

    cens1 = censor_labels(ds, raw, horizon_days=1, observed_through=obs)
    assert cens1[-2] == 1  # Dec 28 + 1 == Dec 29
    assert cens1[-1] is None  # Dec 29 + 1 > Dec 29


def test_shadow_eval_theater_whitelist_cooldown_and_min_p() -> None:
    # Block CONUS US & Ireland dynamic H3 cells
    assert resolve_canonical_theater("dyn:83446cfffffffff", name="Houston, Texas, US") is None
    assert resolve_canonical_theater("dyn:83182efffffffff", name="Ireland") is None
    assert resolve_canonical_theater("theater:iran_hormuz", name="Iran & Hormuz") == (
        "middle_east_hormuz"
    )
    assert resolve_canonical_theater("feed:easa:czib:2026-10", name="Havana FIR (MUFH)") == (
        "latam_caribbean"
    )

    # min_p_materialize & canonical theater enforcement
    ok, reason = check_buildup_long_eligibility(
        {
            "aoi_id": "dyn:83446cfffffffff",
            "name": "Houston, Texas, US",
            "escalation_level": "L3_HIGH",
            "voting_domains_active": 2,
            "p_materialize": 0.65,
        },
        min_p_materialize=0.50,
        require_canonical_theater=True,
    )
    assert not ok
    assert reason == "NON_CANONICAL_THEATER"

    ok_lowp, reason_lowp = check_buildup_long_eligibility(
        {
            "aoi_id": "theater:iran_hormuz",
            "name": "Iran & Hormuz",
            "escalation_level": "L3_HIGH",
            "voting_domains_active": 2,
            "p_materialize": 0.35,
        },
        min_p_materialize=0.50,
        require_canonical_theater=True,
    )
    assert not ok_lowp
    assert reason_lowp == "P_MATERIALIZE_BELOW_THRESHOLD"

    # True >= 72h elapsed cooldown (NOT string hour truncation)
    t0 = datetime(2026, 12, 28, 19, 0, tzinfo=UTC)
    existing = [
        {
            "book": "BUILDUP_LONG",
            "canonical_theater": "middle_east_hormuz",
            "symbol": "BZ=F",
            "t_k": t0.isoformat(),
            "status": "PENDING_OPEN",
        }
    ]
    assert check_buildup_cooldown(
        "middle_east_hormuz", "BUILDUP_LONG", "BZ=F", t0 + timedelta(hours=71, minutes=59), existing
    ) == (False, "COOLDOWN_ACTIVE")
    assert check_buildup_cooldown(
        "middle_east_hormuz", "BUILDUP_LONG", "BZ=F", t0 + timedelta(hours=72), existing
    ) == (True, "OK")
