"""Integrity tests for Neton v4.3 fixes.

Covers:
1. Notional spread PnL math vs raw dollar-clip distortion (plus exact cost/roll deductions).
2. Homogeneous period-space DSR math vs analytical ``expected_max_sharpe_null_iid(42, 366)``.
3. Causal Volatility-Scaled ACI adaptation under an injected 3x volatility jump (and zero peek).
4. All 3 ``hazard_panel.py`` wiring fixes (``alfred_obs_by_series``, top-level S1 ``rows``,
   and single-lag ``t - 1`` Wikimedia alignment with no ``t - 2`` double-lag).
"""

from __future__ import annotations

import json
import math
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from pipeline.contracts_v4 import ExperimentRecord, ExperimentStatus
from pipeline.quant.dsr_registry import (
    append_experiment_record,
    compute_homogeneous_dsr,
    expected_max_sharpe_null_iid,
    null_iid_period_sr_std,
)
from pipeline.quant.hazard_panel import (
    _load_event_linked_firms_and_s1,
    _load_wiki_burst_cache,
    _try_highsnr_cross_asset,
)
from pipeline.quant.models_v4_2 import apply_causal_vol_scaled_aci
from pipeline.quant.significance import homogeneous_dsr_from_registry
from scripts.audit_v4_3_integrity import (
    _compute_forward_spread_returns,
    evaluate_notional_spread_pnl,
)


def test_notional_spread_pnl_eliminates_dollar_scale_distortion() -> None:
    dates = [f"2024-01-{d:02d}" for d in range(1, 21)]
    # Brent = 80, WTI = 75 -> gross notional = 155 $/bbl.
    # A $1.55 widening is exactly +1.0% notional spread return, NOT +50%!
    bz = {d: 80.0 for d in dates}
    cl = {d: 75.0 for d in dates}
    bz[dates[5]] = 81.55
    ret_not, _ = _compute_forward_spread_returns(dates, bz, cl, mode="notional_spread", horizon=5)
    ret_dol, _ = _compute_forward_spread_returns(dates, bz, cl, mode="dollar_diff_raw", horizon=5)
    assert math.isclose(ret_not[dates[0]], 1.55 / 155.0, rel_tol=1e-9)
    assert math.isclose(ret_dol[dates[0]], 1.55, rel_tol=1e-9)

    # Check exact cost + monthly roll deduction on a 2-period deterministic series
    y_ret = np.array([0.01, 0.01], dtype=np.float64)
    y_pred = np.array([1.0, 1.0], dtype=np.float64)
    ds = ["2024-01-10", "2024-02-10"]  # 1 initial turnover + 1 month roll
    out = evaluate_notional_spread_pnl(
        y_ret, y_pred, ds, stride=1, cost_bps=25.0, extra_roll_bps_per_month=10.0
    )
    assert out["n_turnovers"] == 1
    assert out["n_rolls_charged"] == 1
    # Period 1 net: 0.0100 - 0.0025 = 0.0075; Period 2 net: 0.0100 - 0.0010 = 0.0090
    expected_cum = (1.0 + 0.0075) * (1.0 + 0.0090) - 1.0
    assert math.isclose(out["naive_1x_notional"]["cum_return"], expected_cum, abs_tol=1e-6)


def test_homogeneous_period_space_dsr_matches_analytical_null_iid(tmp_path: Path) -> None:
    std_366 = null_iid_period_sr_std(366)
    assert math.isclose(std_366, 1.0 / math.sqrt(365.0), rel_tol=1e-12)
    assert math.isclose(std_366, 0.052342, abs_tol=1e-4)

    sr_star_42 = expected_max_sharpe_null_iid(42, 366)
    # Analytical Bailey & Lopez de Prado Euler-Mascheroni bound at N=42, T=366 is ~0.1156
    assert 0.110 <= sr_star_42 <= 0.122

    # Direct homogeneous computation must remain invariant to external heterogeneous units
    hom = compute_homogeneous_dsr(
        sr_hat_period=0.14,
        n_obs=366,
        homogeneous_srs_period=[0.08, 0.12, 0.14],
        total_n_trials=42,
    )
    assert hom["n_homogeneous_trials"] == 3
    assert hom["expected_max_sr_null_iid"] == pytest.approx(sr_star_42, rel=1e-6)
    assert hom["dsr_null_iid"] > 0.60
    assert hom["dsr_homogeneous_trials"] > 0.90

    # Registry loader must strictly exclude heterogeneous unit tags & annualized event rows
    from datetime import UTC, datetime

    reg = tmp_path / "reg.parquet"
    now = datetime.now(UTC)
    rows = [
        ExperimentRecord(
            experiment_id="e1",
            created_at_utc=now,
            git_hash="abc1234",
            arm_name="bad_event",
            model_family="test",
            target_name="label_escalation_binary",
            n_folds=5,
            n_episodes=88,
            n_trials_cumulative=1,
            net_sharpe=5.0,
            status=ExperimentStatus.BENCHMARK_ARM,
        ),
        ExperimentRecord(
            experiment_id="e2",
            created_at_utc=now,
            git_hash="abc1234",
            arm_name="bad_ann_same_tgt",
            model_family="test",
            target_name="brent_wti_spread_chg_5d",
            n_folds=5,
            n_episodes=366,
            n_trials_cumulative=2,
            net_sharpe=3.5,
            hyperparams_json={"sr_unit": "annualized_legacy", "sr_period": 0.99},
            status=ExperimentStatus.BENCHMARK_ARM,
        ),
        ExperimentRecord(
            experiment_id="e3",
            created_at_utc=now,
            git_hash="abc1234",
            arm_name="hom_1",
            model_family="test",
            target_name="brent_wti_spread_chg_5d",
            n_folds=5,
            n_episodes=366,
            n_trials_cumulative=3,
            net_sharpe=0.80,
            hyperparams_json={"sr_unit": "notional_5d_period_sr", "sr_period": 0.11},
            status=ExperimentStatus.BENCHMARK_ARM,
        ),
        ExperimentRecord(
            experiment_id="e4",
            created_at_utc=now,
            git_hash="abc1234",
            arm_name="hom_2",
            model_family="test",
            target_name="brent_wti_spread_chg_5d",
            n_folds=5,
            n_episodes=366,
            n_trials_cumulative=4,
            net_sharpe=0.90,
            hyperparams_json={"sr_unit": "notional_5d_period_sr", "sr_period": 0.13},
            status=ExperimentStatus.BENCHMARK_ARM,
        ),
    ]
    for r in rows:
        append_experiment_record(r, parquet_path=reg)

    res = homogeneous_dsr_from_registry(
        sr_hat_period=0.13,
        n_obs=366,
        target_name="brent_wti_spread_chg_5d",
        sr_unit_tag="notional_5d_period_sr",
        registry_parquet=reg,
    )
    assert res["n_homogeneous_trials"] == 2
    assert res["total_n_trials"] == 4
    # Empirical std([0.11, 0.13]) = 0.01414 (NOT polluted by 0.99 or 5.0!)
    assert res["trial_sr_std_homogeneous"] < 0.02


def test_causal_vol_scaled_aci_recovers_coverage_on_3x_vol_jump() -> None:
    rng = np.random.default_rng(7)
    n_cal = 120
    n_val = 240
    y_cal = rng.normal(0.0, 1.0, size=n_cal)
    qlo_cal = np.full(n_cal, -0.5)
    qhi_cal = np.full(n_cal, 0.5)

    # Validation regime jumps 3x in volatility immediately
    y_val = rng.normal(0.0, 3.0, size=n_val)
    qlo_val = np.full(n_val, -0.5)
    qhi_val = np.full(n_val, 0.5)

    # Static split CQR reference
    scores = np.maximum(qlo_cal - y_cal, y_cal - qhi_cal)
    q_static = float(np.sort(scores)[math.ceil(0.80 * (n_cal + 1)) - 1])
    cov_static = float(np.mean((y_val >= qlo_val - q_static) & (y_val <= qhi_val + q_static)))

    aci = apply_causal_vol_scaled_aci(
        y_cal, qlo_cal, qhi_cal, y_val, qlo_val, qhi_val,
        cqr_alpha=0.20, aci_gamma=0.05, vol_window=20, label_lag=1,
    )
    cov_aci = float(np.mean((y_val >= aci["aci_low"]) & (y_val <= aci["aci_high"])))

    assert cov_static < 0.45
    assert cov_aci >= 0.72
    assert cov_aci > cov_static + 0.30

    # Strict causality check: mutating future y_val[t:] MUST NOT alter intervals at [:t]
    y_val_mut = y_val.copy()
    y_val_mut[120:] = 999.0
    aci_mut = apply_causal_vol_scaled_aci(
        y_cal, qlo_cal, qhi_cal, y_val_mut, qlo_val, qhi_val,
        cqr_alpha=0.20, aci_gamma=0.05, vol_window=20, label_lag=5,
    )
    aci_orig5 = apply_causal_vol_scaled_aci(
        y_cal, qlo_cal, qhi_cal, y_val, qlo_val, qhi_val,
        cqr_alpha=0.20, aci_gamma=0.05, vol_window=20, label_lag=5,
    )
    assert np.allclose(aci_orig5["aci_low"][:125], aci_mut["aci_low"][:125], equal_nan=True)
    assert np.allclose(aci_orig5["aci_high"][:125], aci_mut["aci_high"][:125], equal_nan=True)


def test_hazard_panel_three_wiring_fixes(tmp_path: Path) -> None:
    # 1. _try_highsnr_cross_asset invokes highsnr_v4_2 with alfred_obs_by_series=
    dates = [f"2024-02-{d:02d}" for d in range(1, 25)]
    bars = [
        {"date": d, "close": 80.0 + i * 0.2, "adjclose": 80.0 + i * 0.2}
        for i, d in enumerate(dates)
    ]
    yahoo = {"^OVX": bars, "^VIX": bars, "BZ=F": bars, "CL=F": bars, "GC=F": bars}
    alfred_dgs = [("2024-02-01", dates[:10], [4.0 + 0.01 * i for i in range(10)])]
    res_ca, src = _try_highsnr_cross_asset(yahoo, alfred_dgs, dates)
    assert src == "highsnr_v4_2"
    assert res_ca is not None
    assert len(res_ca) == len(dates)

    # 2. _load_event_linked_firms_and_s1 reads top-level s1_probe["rows"]
    hcache = tmp_path / "hazard_cache"
    hcache.mkdir(parents=True)
    probe_doc: dict[str, Any] = {
        "source": "cdse_s1",
        "rows": [
            {
                "aoi_id": "middle_east_hormuz",
                "event_time": "2026-12-15T00:00:00Z",
                "vv_tail_contrast_db": 21.3297,
            }
        ],
    }
    (hcache / "s1_tail_probe.json").write_text(json.dumps(probe_doc), encoding="utf-8")
    _, s1_map = _load_event_linked_firms_and_s1(
        panel_v4_path=tmp_path / "missing.parquet",
        corpus_cache_dir=tmp_path / "corpus_cache",
        hazard_cache_dir=hcache,
    )
    assert s1_map == {("middle_east_hormuz", "2026-12-15"): pytest.approx(21.3297)}

    # 3. _load_wiki_burst_cache stores z-score on obs date itself (NO t-2 double-lag)
    from pipeline.telemetry.highsnr_v4_2 import CURATED_WIKI_ARTICLES

    wiki_dir = hcache / "wikimedia"
    wiki_dir.mkdir()
    sample_art = CURATED_WIKI_ARTICLES["middle_east_hormuz"][0]
    items = []
    for i in range(15):
        views = 100 if i < 14 else 10000  # massive spike on day 15 (2024-01-15)
        items.append({"timestamp": f"202401{i + 1:02d}00", "views": views})
    (wiki_dir / f"{sample_art}.json").write_text(json.dumps({"items": items}), encoding="utf-8")
    wiki_out = _load_wiki_burst_cache(hcache)
    # Spike happened on 2024-01-15, so it MUST sit at key "2024-01-15" (so .get(prev_d) at
    # 2024-01-16 sees it at strict t-1, NOT delayed until 2024-01-17!).
    assert wiki_out["middle_east_hormuz"].get("2024-01-15") is not None
    assert float(wiki_out["middle_east_hormuz"]["2024-01-15"] or 0.0) > 5.0
    assert "2024-01-16" not in wiki_out["middle_east_hormuz"]
