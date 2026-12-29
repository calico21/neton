"""Adversarial mathematical verification of significance, HAC, DeLong, calibration & DSR."""

from __future__ import annotations

import itertools
import math
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pytest

from pipeline.contracts_v4 import ExperimentRecord, ExperimentStatus
from pipeline.quant.dsr_registry import append_experiment_record, compute_dsr
from pipeline.quant.significance import (
    calibration_diagnostics,
    cumulative_dsr_from_registry,
    delong_roc_variance,
    diebold_mariano_hac_test,
    effective_sample_size,
    newey_west_lrv,
    newey_west_variance,
    paired_block_bootstrap_delta_auc,
    spearman_ic_with_nw_tstat,
)

LIVE_REGISTRY_PATH = Path("data/backtests/experiment_registry.parquet")


def _reference_newey_west_variance(x: np.ndarray, max_lag: int) -> float:
    """Independent hand-coded Bartlett-kernel Newey-West variance of the sample mean."""
    n = int(x.size)
    if n <= 1:
        return 0.0
    xc = x - float(np.mean(x))
    gamma0 = sum(float(xc[t] * xc[t]) for t in range(n)) / float(n)
    lrv = gamma0
    lag_cap = min(max_lag, n - 1)
    for k in range(1, lag_cap + 1):
        weight = 1.0 - float(k) / float(lag_cap + 1)
        gamma_k = sum(float(xc[t] * xc[t - k]) for t in range(k, n)) / float(n)
        lrv += 2.0 * weight * gamma_k
    return max(0.0, lrv) / float(n)


def _naive_delong_auc_and_var(
    y_bin: np.ndarray,
    scores: np.ndarray,
) -> tuple[float, float]:
    """Independent O(m*n) tie-aware DeLong (1988) structural-component reference."""
    pos = scores[y_bin == 1.0]
    neg = scores[y_bin == 0.0]
    m = int(pos.size)
    n = int(neg.size)
    psi = np.empty((m, n), dtype=np.float64)
    for i in range(m):
        for j in range(n):
            if pos[i] > neg[j]:
                psi[i, j] = 1.0
            elif pos[i] == neg[j]:
                psi[i, j] = 0.5
            else:
                psi[i, j] = 0.0
    v10 = np.mean(psi, axis=1)
    v01 = np.mean(psi, axis=0)
    auc = float(np.mean(v10))
    s10 = float(np.sum((v10 - auc) ** 2) / float(m - 1)) if m > 1 else 0.0
    s01 = float(np.sum((v01 - auc) ** 2) / float(n - 1)) if n > 1 else 0.0
    return auc, s10 / float(m) + s01 / float(n)


def _simulate_ar1(n: int, phi: float, seed: int) -> np.ndarray:
    rng = np.random.default_rng(seed)
    eps = rng.standard_normal(n)
    out = np.empty(n, dtype=np.float64)
    scale = math.sqrt(max(1e-12, 1.0 - phi * phi))
    out[0] = eps[0]
    for t in range(1, n):
        out[t] = phi * out[t - 1] + scale * eps[t]
    return out


@pytest.mark.parametrize("max_lag", [0, 1, 5, 12])
def test_newey_west_variance_matches_hand_coded_bartlett_exact(max_lag: int) -> None:
    """newey_west_variance MUST match independent Bartlett formula to < 1e-12."""
    x = _simulate_ar1(250, phi=0.7, seed=123)
    got = newey_west_variance(x, max_lag=max_lag)
    ref = _reference_newey_west_variance(x, max_lag=max_lag)
    assert got == pytest.approx(ref, abs=1e-12, rel=1e-12)
    assert newey_west_lrv(x, max_lag=max_lag) == pytest.approx(
        got * float(x.size), abs=1e-12, rel=1e-12
    )


def test_newey_west_edge_cases_and_auto_bandwidth() -> None:
    assert newey_west_variance([]) == 0.0
    assert newey_west_variance([5.0]) == 0.0
    assert newey_west_variance([3.0, 3.0, 3.0, 3.0], max_lag=2) == 0.0

    x = _simulate_ar1(100, phi=0.5, seed=7)
    # floor(4 * (100/100)^(2/9)) = 4
    assert newey_west_variance(x, max_lag=None) == pytest.approx(
        _reference_newey_west_variance(x, max_lag=4), abs=1e-12, rel=1e-12
    )


def test_paired_block_bootstrap_widens_ci_under_ar1_autocorrelation() -> None:
    """Block bootstrap MUST produce a materially wider CI than IID under AR(1) phi=0.85."""
    n = 600
    rng = np.random.default_rng(2026)
    z = _simulate_ar1(n, phi=0.85, seed=99)
    # Strongly persistent binary labels & correlated score edge in contiguous blocks.
    y = (z > 0.0).astype(np.float64)
    p_base = 1.0 / (1.0 + np.exp(-(0.5 * z + 0.6 * rng.standard_normal(n))))
    ar_edge = _simulate_ar1(n, phi=0.85, seed=101)
    p_model = np.clip(p_base + 0.25 * ar_edge, 1e-4, 1.0 - 1e-4)

    iid_blocks = np.arange(n)
    month_blocks = np.arange(n) // 20  # 30 contiguous blocks of length 20

    res_iid = paired_block_bootstrap_delta_auc(
        y, p_model, p_base, iid_blocks, n_boot=600, seed=42
    )
    res_blk = paired_block_bootstrap_delta_auc(
        y, p_model, p_base, month_blocks, n_boot=600, seed=42
    )

    assert res_iid["ci_high"] is not None and res_iid["ci_low"] is not None
    assert res_blk["ci_high"] is not None and res_blk["ci_low"] is not None
    width_iid = res_iid["ci_high"] - res_iid["ci_low"]
    width_blk = res_blk["ci_high"] - res_blk["ci_low"]
    assert width_blk > width_iid * 1.4, (
        f"Expected block CI width ({width_blk:.4f}) >> IID CI width ({width_iid:.4f})"
    )


def test_effective_sample_size_ar1_vs_iid() -> None:
    n = 800
    iid = np.random.default_rng(11).standard_normal(n)
    ar1 = _simulate_ar1(n, phi=0.85, seed=11)

    neff_iid = effective_sample_size(iid, max_lag=20)
    neff_ar1 = effective_sample_size(ar1, max_lag=20)

    assert 1.0 <= neff_ar1 <= float(n)
    assert 1.0 <= neff_iid <= float(n)
    # Note: truncating negative sample autocorrelations at 0 gives ~0.69*n on n=800, max_lag=20
    assert neff_iid > 0.65 * n
    assert neff_ar1 < 0.20 * n
    assert neff_ar1 < 0.30 * neff_iid
    # Constant series returns conservative 1.0
    assert effective_sample_size(np.ones(50)) == 1.0
    assert effective_sample_size([]) == 0.0


def test_delong_roc_variance_matches_naive_omn_with_and_without_ties() -> None:
    rng = np.random.default_rng(31415)
    # 1) Continuous tie-free scores
    y1 = rng.integers(0, 2, size=80).astype(np.float64)
    s1 = rng.standard_normal(80) + 0.8 * y1
    auc_got, var_got = delong_roc_variance(y1, s1)
    auc_ref, var_ref = _naive_delong_auc_and_var(y1, s1)
    assert auc_got == pytest.approx(auc_ref, abs=1e-12)
    assert var_got == pytest.approx(var_ref, abs=1e-10)

    # 2) Heavy discrete ties
    y2 = rng.integers(0, 2, size=90).astype(np.float64)
    s2 = rng.choice([0.0, 0.25, 0.5, 0.75, 1.0], size=90)
    auc_t, var_t = delong_roc_variance(y2, s2)
    auc_t_ref, var_t_ref = _naive_delong_auc_and_var(y2, s2)
    assert auc_t == pytest.approx(auc_t_ref, abs=1e-12)
    assert var_t == pytest.approx(var_t_ref, abs=1e-10)

    # Single-class edge case returns (nan, nan)
    a_nan, v_nan = delong_roc_variance(np.zeros(10), np.linspace(0.0, 1.0, 10))
    assert math.isnan(a_nan) and math.isnan(v_nan)


def test_calibration_diagnostics_murphy_exact_identity() -> None:
    rng = np.random.default_rng(55)
    n = 1000
    x = rng.standard_normal(n)
    p_true = 1.0 / (1.0 + np.exp(-1.2 * x))
    y = rng.binomial(1, p_true).astype(np.float64)
    # Slightly miscalibrated forecast
    p_pred = np.clip(1.0 / (1.0 + np.exp(-1.6 * x + 0.2)), 1e-4, 1.0 - 1e-4)

    diag = calibration_diagnostics(y, p_pred, n_bins=10)
    brier = diag["brier_score"]
    murphy_rhs = diag["reliability"] - diag["resolution"] + diag["uncertainty"]
    assert abs(brier - murphy_rhs) < 1e-2
    assert 0.0 <= diag["ece"] <= 1.0
    assert diag["cox_intercept"] is not None and diag["cox_slope"] is not None
    # Overconfident logits -> Cox recalibration slope < 1.0
    assert diag["cox_slope"] < 1.0

    # Exact identity (< 1e-12) when forecasts sit strictly at each bin midpoint
    p_disc = (np.clip(np.floor(p_pred * 10.0), 0.0, 9.0) + 0.5) / 10.0
    diag_disc = calibration_diagnostics(y, p_disc, n_bins=10)
    rhs_disc = diag_disc["reliability"] - diag_disc["resolution"] + diag_disc["uncertainty"]
    assert diag_disc["brier_score"] == pytest.approx(rhs_disc, abs=1e-12)


def test_cumulative_dsr_strictly_monotone_decreasing_with_trials(tmp_path: Path) -> None:
    """DSR MUST drop strictly monotonically as cumulative n_trials grows (never resets)."""
    trial_counts = [1, 9, 20, 50, 200]
    dsr_direct = [
        compute_dsr(sr_hat=0.55, n_obs=120, n_trials=n_t, trial_sr_std=0.25)
        for n_t in trial_counts
    ]
    for prev_v, next_v in itertools.pairwise(dsr_direct):
        assert next_v < prev_v, f"DSR did not strictly decrease: {dsr_direct}"

    # Verify cumulative_dsr_from_registry reads Parquet ledger and increments properly.
    reg_pq = tmp_path / "experiment_registry.parquet"
    rec = ExperimentRecord(
        experiment_id="exp_qa_009",
        created_at_utc=datetime(2026, 12, 29, 17, 0, tzinfo=UTC),
        git_hash="e3c7a26",
        arm_name="test_arm",
        model_family="M1",
        target_name="onset_next_7d",
        feature_list=["ovx_vix_z60"],
        hyperparams_json={"C": 0.1},
        n_folds=5,
        n_episodes=88,
        n_trials_cumulative=9,
        status=ExperimentStatus.BENCHMARK_ARM,
    )
    append_experiment_record(rec, parquet_path=reg_pq)

    dsr_from_reg = cumulative_dsr_from_registry(
        sr_hat=0.55, n_obs=120, extra_trials=1, registry_parquet=reg_pq
    )
    assert dsr_from_reg["prior_n_trials"] == 9
    assert dsr_from_reg["total_n_trials"] == 10
    assert dsr_from_reg["dsr"] < dsr_direct[1]  # 10 trials < 9 trials DSR

    # Explicit prior_n_trials sweep matches strictly monotone decay
    reg_sweep = [
        cumulative_dsr_from_registry(
            sr_hat=0.55, n_obs=120, prior_n_trials=p, extra_trials=0, registry_parquet=reg_pq
        )["dsr"]
        for p in trial_counts
    ]
    assert reg_sweep == pytest.approx(dsr_direct, abs=1e-12)


@pytest.mark.skipif(
    not LIVE_REGISTRY_PATH.exists(),
    reason="live experiment_registry.parquet not present",
)
def test_live_experiment_registry_has_monotone_cumulative_trials() -> None:
    res = cumulative_dsr_from_registry(
        sr_hat=0.40, n_obs=200, extra_trials=1, registry_parquet=LIVE_REGISTRY_PATH
    )
    assert res["prior_n_trials"] >= 9
    assert res["total_n_trials"] == res["prior_n_trials"] + 1
    assert 0.0 <= res["dsr"] <= res["psr"] <= 1.0


def test_diebold_mariano_and_spearman_ic_directionality() -> None:
    rng = np.random.default_rng(77)
    loss_base = 0.5 + 0.05 * rng.standard_normal(200)
    loss_better = loss_base - 0.10 + 0.02 * rng.standard_normal(200)
    dm = diebold_mariano_hac_test(loss_better, loss_base, max_lag=5)
    assert dm["delta_loss"] is not None and dm["delta_loss"] < 0.0
    assert dm["dm_stat"] is not None and dm["dm_stat"] < -3.0
    assert dm["p_value_one_sided_improve"] is not None and dm["p_value_one_sided_improve"] < 1e-3

    x = np.linspace(-2.0, 2.0, 200)
    y = 2.0 * x + 0.3 * rng.standard_normal(200)
    sp = spearman_ic_with_nw_tstat(y, x, max_lag=5)
    assert sp["ic"] is not None and sp["ic"] > 0.90
    assert sp["nw_tstat"] is not None and sp["nw_tstat"] > 5.0
    assert sp["p_value_two_sided"] is not None and sp["p_value_two_sided"] < 1e-6
