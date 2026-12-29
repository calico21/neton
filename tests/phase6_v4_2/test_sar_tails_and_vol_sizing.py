"""Adversarial tests for SAR tail contrast, orbit separation, 429 handling, & vol Kelly."""

from __future__ import annotations

from datetime import UTC, datetime
from typing import Any

import httpx
import numpy as np
import pytest

from pipeline.shadow_eval import (
    check_vol_regime_long_eligibility,
    compute_net_trade_return,
    volatility_targeted_kelly_size,
)
from pipeline.signals.connectors import _common
from pipeline.telemetry.highsnr_v4_2 import (
    compute_sar_tail_contrast,
    fetch_s1_tail_statistics,
)


def _clear_cb(name: str) -> None:
    _common.cb_record_ok(name)


def test_sar_tail_contrast_spikes_on_sparse_tanker_while_mean_barely_moves() -> None:
    """A 200 m steel tanker in open-water clutter must spike p99-p50 (>10 dB), mean <0.5 dB."""
    rng = np.random.default_rng(202612)
    # 100x100 open-water sea clutter centered at -20 dB (std ~0.6 dB)
    clutter = -20.0 + 0.6 * rng.standard_normal((100, 100))
    tanker = clutter.copy()
    # Sparse 1.5% bright pixels (~150 pixels) representing a massive 200m steel tanker (+6 dB)
    # Shift mean by ~0.015 * 26 dB = 0.39 dB (< 0.5 dB), while p99 spikes > +20 dB!
    tanker[45:55, 40:55] = 6.0

    base_stats = compute_sar_tail_contrast(clutter)
    tank_stats = compute_sar_tail_contrast(tanker)

    assert base_stats["vv_mean_db"] is not None and tank_stats["vv_mean_db"] is not None
    assert (
        base_stats["vv_tail_contrast_db"] is not None
        and tank_stats["vv_tail_contrast_db"] is not None
    )

    mean_shift = abs(tank_stats["vv_mean_db"] - base_stats["vv_mean_db"])
    tail_shift = tank_stats["vv_tail_contrast_db"] - base_stats["vv_tail_contrast_db"]
    assert mean_shift < 0.5, f"Mean shifted too much ({mean_shift:.3f} dB) for sparse tanker"
    assert tail_shift > 10.0, f"Tail contrast failed to spike ({tail_shift:.3f} dB)"
    assert tank_stats["vv_tail_contrast_db"] > 20.0

    # Water mask excluding tanker region must recover baseline clutter stats cleanly.
    mask = np.ones((100, 100), dtype=bool)
    mask[45:55, 40:55] = False
    masked = compute_sar_tail_contrast(tanker, water_mask=mask)
    assert masked["vv_tail_contrast_db"] is not None
    assert masked["vv_tail_contrast_db"] < 3.0

    # Edge cases: empty / all-NaN and shape mismatch
    all_nan = compute_sar_tail_contrast(np.full((4, 4), np.nan))
    assert all_nan["vv_mean_db"] is None and all_nan["vv_tail_contrast_db"] is None
    with pytest.raises(ValueError, match="water_mask shape"):
        compute_sar_tail_contrast(np.zeros((4, 4)), water_mask=np.ones((3, 4), dtype=bool))


def test_fetch_s1_tail_statistics_tags_orbits_distinctly_without_mixing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Ascending & descending Sentinel-1 passes MUST carry distinct orbit_key tags."""
    _clear_cb("cdse_stat_tail")

    fake_payload: dict[str, Any] = {
        "data": [
            {
                "interval": {"from": "2026-12-20T00:00:00Z", "to": "2026-12-21T00:00:00Z"},
                "outputs": {
                    "data": {
                        "bands": {
                            "B0": {
                                "stats": {
                                    "sampleCount": 1000,
                                    "noDataCount": 0,
                                    "mean": -19.5,
                                    "stDev": 1.8,
                                    "percentiles": {
                                        "50.0": -20.0,
                                        "90.0": -17.0,
                                        "95.0": -14.5,
                                        "99.0": -6.0,
                                    },
                                }
                            },
                            "B1": {"stats": {"mean": -26.0}},
                        }
                    }
                },
            },
            {
                "interval": {"from": "2026-12-23T00:00:00Z", "to": "2026-12-24T00:00:00Z"},
                "outputs": {
                    "data": {
                        "bands": {
                            "B0": {
                                "stats": {
                                    "sampleCount": 1000,
                                    "noDataCount": 0,
                                    "mean": -18.2,
                                    "stDev": 1.6,
                                    "percentiles": {
                                        "50.0": -18.6,
                                        "90.0": -16.1,
                                        "95.0": -13.9,
                                        "99.0": -5.2,
                                    },
                                }
                            },
                            "B1": {"stats": {"mean": -24.5}},
                        }
                    }
                },
            },
        ]
    }

    def _mock_post(*_args: Any, **_kwargs: Any) -> httpx.Response:
        return httpx.Response(200, json=fake_payload, request=httpx.Request("POST", "https://x"))

    monkeypatch.setattr(httpx, "post", _mock_post)
    scenes = [
        {"datetime": "2026-12-20T05:10:00Z", "orbit_state": "ASCENDING", "relative_orbit": 42},
        {"datetime": "2026-12-23T17:45:00Z", "orbit_state": "DESCENDING", "relative_orbit": 115},
    ]
    status, rows = fetch_s1_tail_statistics(
        "middle_east_hormuz",
        [55.75, 25.80, 57.25, 27.10],
        datetime(2026, 12, 19, tzinfo=UTC),
        datetime(2026, 12, 25, tzinfo=UTC),
        access_token="dummy_token_not_secret",
        scenes=scenes,
    )
    assert status == "OK"
    assert len(rows) == 2
    assert rows[0]["orbit_state"] == "ascending"
    assert rows[0]["relative_orbit"] == 42
    assert rows[0]["orbit_key"] == "ascending:42"
    assert rows[1]["orbit_state"] == "descending"
    assert rows[1]["relative_orbit"] == 115
    assert rows[1]["orbit_key"] == "descending:115"
    assert rows[0]["orbit_key"] != rows[1]["orbit_key"]
    assert rows[0]["vv_tail_contrast_db"] == pytest.approx(14.0, abs=1e-6)
    _clear_cb("cdse_stat_tail")


def test_fetch_s1_tail_statistics_handles_429_as_degraded(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _clear_cb("cdse_stat_tail")

    def _mock_429(*_args: Any, **_kwargs: Any) -> httpx.Response:
        return httpx.Response(429, text="rate limited", request=httpx.Request("POST", "https://x"))

    monkeypatch.setattr(httpx, "post", _mock_429)
    status, rows = fetch_s1_tail_statistics(
        "red_sea_suez",
        [42.6, 12.1, 44.1, 13.4],
        datetime(2026, 12, 19, tzinfo=UTC),
        datetime(2026, 12, 25, tzinfo=UTC),
        access_token="dummy_token_not_secret",
    )
    assert status == "DEGRADED"
    assert rows == []

    # Clean up circuit breaker so subsequent tests are unaffected
    _clear_cb("cdse_stat_tail")

    # Missing token & invalid bbox
    assert (
        fetch_s1_tail_statistics(
            "x",
            [0.0, 0.0, 1.0, 1.0],
            datetime(2026, 12, 19, tzinfo=UTC),
            datetime(2026, 12, 20, tzinfo=UTC),
            access_token="",
        )[0]
        == "AUTH_MISSING"
    )
    assert (
        fetch_s1_tail_statistics(
            "x",
            [0.0, 0.0],
            datetime(2026, 12, 19, tzinfo=UTC),
            datetime(2026, 12, 20, tzinfo=UTC),
            access_token="tok",
        )[0]
        == "INVALID_BBOX"
    )


def test_volatility_targeted_kelly_size_and_hard_loss_cap() -> None:
    # Negative edge -> strictly 0.0
    assert volatility_targeted_kelly_size(0.30, win_loss_ratio=1.0, realized_vol_ann=0.20) == 0.0
    # Zero / negative risk budget or invalid inputs -> 0.0
    assert (
        volatility_targeted_kelly_size(
            0.70, win_loss_ratio=2.0, realized_vol_ann=0.20, max_loss_cap=0.0
        )
        == 0.0
    )
    assert volatility_targeted_kelly_size(float("nan"), 2.0, 0.20) == 0.0

    # Inverse volatility scaling when uncapped
    w_low_vol = volatility_targeted_kelly_size(
        0.60, win_loss_ratio=1.5, realized_vol_ann=0.15, target_vol_ann=0.10, max_weight=0.50
    )
    w_high_vol = volatility_targeted_kelly_size(
        0.60, win_loss_ratio=1.5, realized_vol_ann=0.30, target_vol_ann=0.10, max_weight=0.50
    )
    assert w_low_vol > 0.0 and w_high_vol > 0.0
    assert w_low_vol == pytest.approx(2.0 * w_high_vol, abs=1e-5)

    # Hard cap at max_weight
    w_capped = volatility_targeted_kelly_size(
        0.95, win_loss_ratio=5.0, realized_vol_ann=0.05, target_vol_ann=0.20, max_weight=0.25
    )
    assert w_capped == 0.25

    # compute_net_trade_return hard-caps loss at -max_loss_pct / 100
    r_capped = compute_net_trade_return(
        entry_price=100.0,
        exit_price=40.0,
        direction=1,
        cost_bps=25.0,
        max_loss_pct=2.0,
    )
    assert r_capped == pytest.approx(-0.02, abs=1e-9)

    r_short_cap = compute_net_trade_return(
        entry_price=100.0,
        exit_price=180.0,
        direction=-1,
        cost_bps=20.0,
        max_loss_pct=3.5,
    )
    assert r_short_cap == pytest.approx(-0.035, abs=1e-9)


def test_check_vol_regime_long_eligibility_gates() -> None:
    snap_ok = {"data_coverage_tag": "SUFFICIENT"}
    snap_bad = {"data_coverage_tag": "INSUFFICIENT_PHYSICAL_DATA"}

    ok1, reason1 = check_vol_regime_long_eligibility(
        snap_ok, ovx_expansion_pred=0.50, ovx_model_promoted=False
    )
    assert not ok1 and reason1 == "MODEL_NOT_PROMOTED"

    ok2, reason2 = check_vol_regime_long_eligibility(
        snap_bad, ovx_expansion_pred=0.50, ovx_model_promoted=True
    )
    assert not ok2 and reason2 == "BLOCKED_INSUFFICIENT_PHYSICAL_DATA"

    ok3, reason3 = check_vol_regime_long_eligibility(
        snap_ok, ovx_expansion_pred=0.10, ovx_model_promoted=True, threshold=0.25
    )
    assert not ok3 and reason3 == "PREDICTION_BELOW_THRESHOLD"

    ok4, reason4 = check_vol_regime_long_eligibility(
        snap_ok, ovx_expansion_pred=float("nan"), ovx_model_promoted=True
    )
    assert not ok4 and reason4 == "NON_FINITE_PREDICTION"

    ok5, reason5 = check_vol_regime_long_eligibility(
        snap_ok, ovx_expansion_pred=0.35, ovx_model_promoted=True, threshold=0.25
    )
    assert ok5 and reason5 == "ELIGIBLE"
