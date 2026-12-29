"""Formal statistical significance & calibration suite for Neton v4.2.

Pure ``numpy``/``scipy`` implementation covering:
- ``effective_sample_size``: autocorrelation-adjusted sample size.
- ``newey_west_lrv`` / ``newey_west_variance``: exact Bartlett kernel HAC variance.
- ``delong_roc_variance``: fast O((m+n) log(m+n)) structural-components DeLong AUC + variance.
- ``paired_block_bootstrap_delta_auc``: block-bootstrap delta-AUC grouped by calendar month
  or cluster ID (prevents autocorrelated days from producing spuriously tight p-values).
- ``diebold_mariano_hac_test``: HAC Diebold-Mariano loss-differential test.
- ``calibration_diagnostics``: ECE, Murphy (1973) Brier decomposition, Cox intercept/slope,
  and per-bin calibration reliability table.
- ``spearman_ic_with_nw_tstat``: Spearman rank IC with Newey-West HAC t-statistic.
- ``cumulative_dsr_from_registry``: PSR / DSR evaluated using true cumulative ``n_trials``
  read directly from ``experiment_registry.parquet`` (never resets).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray
from scipy.optimize import minimize
from scipy.special import expit
from scipy.stats import norm, rankdata

from pipeline.quant.dsr_registry import (
    DEFAULT_REGISTRY_PARQUET,
    compute_dsr,
    compute_homogeneous_dsr,
    compute_psr,
    expected_max_sharpe,
    load_experiment_registry,
)

FloatArray = NDArray[np.float64]


def _as_finite_1d(series: ArrayLike) -> FloatArray:
    arr = np.asarray(series, dtype=np.float64).reshape(-1)
    return arr[np.isfinite(arr)]


def _default_nw_lag(n: int) -> int:
    """Newey-West (1994) automatic Bartlett bandwidth floor(4 * (n / 100)^(2/9))."""
    if n <= 1:
        return 0
    raw = math.floor(4.0 * ((float(n) / 100.0) ** (2.0 / 9.0)))
    return max(0, min(n - 1, max(1, raw)))


def effective_sample_size(series: ArrayLike, *, max_lag: int = 20) -> float:
    """Compute autocorrelation-adjusted effective sample size ``n_eff``.

    Uses:
        n_eff = n / (1 + 2 * sum_{k=1}^{L} (1 - k / n) * max(0, rho_k))

    where ``rho_k`` is the biased sample autocorrelation at lag ``k`` and
    ``L = min(max(0, max_lag), n - 1)``. Output is clipped cleanly to
    ``[1.0, float(n)]`` for ``n >= 1`` (returns ``0.0`` when empty). Constant
    finite series return ``1.0`` conservatively.
    """
    x = _as_finite_1d(series)
    n = int(x.size)
    if n == 0:
        return 0.0
    if n == 1:
        return 1.0

    lag_limit = min(max(0, int(max_lag)), n - 1)
    if lag_limit == 0:
        return float(n)

    xc = x - float(np.mean(x))
    denom = float(np.dot(xc, xc))
    if denom <= 1e-18:
        return 1.0

    weighted_sum = 0.0
    n_f = float(n)
    for k in range(1, lag_limit + 1):
        rho_k = float(np.dot(xc[:-k], xc[k:])) / denom
        if rho_k > 0.0:
            weighted_sum += (1.0 - float(k) / n_f) * rho_k

    n_eff = n_f / (1.0 + 2.0 * weighted_sum)
    return float(min(n_f, max(1.0, n_eff)))


def newey_west_lrv(series: ArrayLike, *, max_lag: int | None = None) -> float:
    """Compute Bartlett-kernel Newey-West long-run variance (LRV).

    Formula:
        Omega_NW = gamma_0 + 2 * sum_{k=1}^{L} (1 - k / (L + 1)) * gamma_k

    where ``gamma_k = (1 / n) * sum_{t=k}^{n-1} (x_t - x_bar)(x_{t-k} - x_bar)``.
    The variance of the sample mean is ``Omega_NW / n`` (see
    :func:`newey_west_variance`).
    """
    x = _as_finite_1d(series)
    n = int(x.size)
    if n <= 1:
        return 0.0

    lag_limit = _default_nw_lag(n) if max_lag is None else max(0, min(int(max_lag), n - 1))
    xc = x - float(np.mean(x))
    n_f = float(n)
    gamma_0 = float(np.dot(xc, xc)) / n_f
    if gamma_0 <= 1e-18:
        return 0.0

    lrv = gamma_0
    denom_w = float(lag_limit + 1)
    for k in range(1, lag_limit + 1):
        weight = 1.0 - float(k) / denom_w
        gamma_k = float(np.dot(xc[k:], xc[:-k])) / n_f
        lrv += 2.0 * weight * gamma_k

    return float(max(0.0, lrv))


def newey_west_variance(series: ArrayLike, *, max_lag: int | None = None) -> float:
    """Compute Bartlett-kernel Newey-West HAC variance of the sample mean.

    Exact formula:
        sigma^2_NW = (1 / n) * (gamma_0 + 2 * sum_{k=1}^{L} (1 - k / (L + 1)) * gamma_k)

    where ``gamma_k = (1 / n) * sum_{t=k}^{n-1} (x_t - x_bar)(x_{t-k} - x_bar)``.
    """
    x = _as_finite_1d(series)
    n = int(x.size)
    if n <= 1:
        return 0.0
    return float(newey_west_lrv(x, max_lag=max_lag) / float(n))


def _fast_structural_delong(y_bin: FloatArray, scores: FloatArray) -> tuple[float, float]:
    """O((m + n) log(m + n)) tie-exact DeLong structural components AUC and variance."""
    pos_scores = scores[y_bin == 1.0]
    neg_scores = scores[y_bin == 0.0]
    m = int(pos_scores.size)
    n = int(neg_scores.size)
    if m == 0 or n == 0:
        return float("nan"), float("nan")

    neg_sorted = np.sort(neg_scores)
    pos_sorted = np.sort(pos_scores)

    left_neg = np.searchsorted(neg_sorted, pos_scores, side="left")
    right_neg = np.searchsorted(neg_sorted, pos_scores, side="right")
    v10 = (left_neg + 0.5 * (right_neg - left_neg)) / float(n)

    left_pos = np.searchsorted(pos_sorted, neg_scores, side="left")
    right_pos = np.searchsorted(pos_sorted, neg_scores, side="right")
    gt_pos = float(m) - right_pos
    v01 = (gt_pos + 0.5 * (right_pos - left_pos)) / float(m)

    auc = float(np.mean(v10))
    s10 = float(np.var(v10, ddof=1)) if m > 1 else 0.0
    s01 = float(np.var(v01, ddof=1)) if n > 1 else 0.0
    var = max(0.0, s10 / float(m) + s01 / float(n))
    return auc, float(var)


def _fast_auc(y_bin: FloatArray, scores: FloatArray) -> float:
    """Fast tie-exact ROC-AUC via ``searchsorted`` in O((m + n) log(m + n))."""
    pos_scores = scores[y_bin == 1.0]
    neg_scores = scores[y_bin == 0.0]
    m = int(pos_scores.size)
    n = int(neg_scores.size)
    if m == 0 or n == 0:
        return float("nan")
    neg_sorted = np.sort(neg_scores)
    left_neg = np.searchsorted(neg_sorted, pos_scores, side="left")
    right_neg = np.searchsorted(neg_sorted, pos_scores, side="right")
    return float(np.mean(left_neg + 0.5 * (right_neg - left_neg)) / float(n))


def delong_roc_variance(y_true: ArrayLike, scores: ArrayLike) -> tuple[float, float]:
    """Compute DeLong (1988) ROC-AUC and asymptotic sampling variance ``(auc, var)``.

    Filters non-finite pairs first. Returns ``(nan, nan)`` if only one class is present.
    """
    y = np.asarray(y_true, dtype=np.float64).reshape(-1)
    s = np.asarray(scores, dtype=np.float64).reshape(-1)
    if y.size != s.size:
        raise ValueError(f"y_true and scores length mismatch: {y.size} vs {s.size}")
    mask = np.isfinite(y) & np.isfinite(s)
    if not np.any(mask):
        return float("nan"), float("nan")
    y_bin = (y[mask] > 0.5).astype(np.float64)
    return _fast_structural_delong(y_bin, s[mask])


def paired_block_bootstrap_delta_auc(
    y_true: ArrayLike,
    p_model: ArrayLike,
    p_base: ArrayLike,
    block_ids: Sequence[Any] | NDArray[Any],
    *,
    n_boot: int = 1000,
    seed: int = 42,
) -> dict[str, float | None]:
    """Paired cluster/month block-bootstrap test for ``delta_auc = AUC_model - AUC_base``.

    Resamples strictly whole blocks defined by ``block_ids`` (e.g., calendar months or
    event clusters) with replacement so serial dependence within blocks is preserved and
    autocorrelated days never fake tight p-values.
    """
    y = np.asarray(y_true, dtype=np.float64).reshape(-1)
    pm = np.asarray(p_model, dtype=np.float64).reshape(-1)
    pb = np.asarray(p_base, dtype=np.float64).reshape(-1)
    blocks_arr = np.asarray(block_ids, dtype=object).reshape(-1)
    if not (y.size == pm.size == pb.size == blocks_arr.size):
        raise ValueError(
            "Input length mismatch in paired_block_bootstrap_delta_auc: "
            f"{y.size}, {pm.size}, {pb.size}, {blocks_arr.size}"
        )

    valid_block = np.array(
        [b is not None and not (isinstance(b, float) and math.isnan(b)) for b in blocks_arr],
        dtype=bool,
    )
    mask = np.isfinite(y) & np.isfinite(pm) & np.isfinite(pb) & valid_block
    if not np.any(mask):
        return {
            "auc_model": None,
            "auc_base": None,
            "delta_auc": None,
            "ci_low": None,
            "ci_high": None,
            "p_value_two_sided": None,
            "p_value_one_sided": None,
            "n_blocks": 0.0,
            "n_boot": 0.0,
        }

    yv = (y[mask] > 0.5).astype(np.float64)
    pmv = pm[mask]
    pbv = pb[mask]
    bv = blocks_arr[mask]

    auc_m = _fast_auc(yv, pmv)
    auc_b = _fast_auc(yv, pbv)
    delta_obs = auc_m - auc_b if (math.isfinite(auc_m) and math.isfinite(auc_b)) else float("nan")

    block_groups: dict[Any, list[int]] = {}
    for idx, b_id in enumerate(bv):
        block_groups.setdefault(b_id, []).append(idx)
    block_indices = [np.asarray(idxs, dtype=np.int64) for idxs in block_groups.values()]
    n_blocks = len(block_indices)

    if n_blocks == 0 or not math.isfinite(delta_obs):
        return {
            "auc_model": None if not math.isfinite(auc_m) else float(auc_m),
            "auc_base": None if not math.isfinite(auc_b) else float(auc_b),
            "delta_auc": None,
            "ci_low": None,
            "ci_high": None,
            "p_value_two_sided": None,
            "p_value_one_sided": None,
            "n_blocks": float(n_blocks),
            "n_boot": 0.0,
        }

    rng = np.random.default_rng(seed)
    boot_deltas: list[float] = []
    n_boot_int = max(1, int(n_boot))
    for _ in range(n_boot_int):
        sampled = rng.integers(0, n_blocks, size=n_blocks)
        idx_draw = np.concatenate([block_indices[int(s)] for s in sampled])
        y_draw = yv[idx_draw]
        if np.all(y_draw == y_draw[0]):
            continue
        am = _fast_auc(y_draw, pmv[idx_draw])
        ab = _fast_auc(y_draw, pbv[idx_draw])
        if math.isfinite(am) and math.isfinite(ab):
            boot_deltas.append(am - ab)

    if len(boot_deltas) < 10:
        return {
            "auc_model": float(auc_m),
            "auc_base": float(auc_b),
            "delta_auc": float(delta_obs),
            "ci_low": None,
            "ci_high": None,
            "p_value_two_sided": None,
            "p_value_one_sided": None,
            "n_blocks": float(n_blocks),
            "n_boot": float(len(boot_deltas)),
        }

    bd = np.asarray(boot_deltas, dtype=np.float64)
    n_valid = int(bd.size)
    ci_low, ci_high = np.quantile(bd, [0.025, 0.975])
    # One-sided H1: delta_auc > 0 (model beats baseline)
    p_le_zero = float(np.sum(bd <= 0.0) + 1) / float(n_valid + 1)
    p_ge_zero = float(np.sum(bd >= 0.0) + 1) / float(n_valid + 1)
    p_two = float(min(1.0, 2.0 * min(p_le_zero, p_ge_zero)))

    return {
        "auc_model": float(auc_m),
        "auc_base": float(auc_b),
        "delta_auc": float(delta_obs),
        "ci_low": float(ci_low),
        "ci_high": float(ci_high),
        "p_value_two_sided": p_two,
        "p_value_one_sided": p_le_zero,
        "n_blocks": float(n_blocks),
        "n_boot": float(n_valid),
    }


def diebold_mariano_hac_test(
    loss_model: ArrayLike,
    loss_base: ArrayLike,
    *,
    max_lag: int = 5,
) -> dict[str, float | None]:
    """Diebold-Mariano test using Bartlett Newey-West HAC variance.

    Loss differential is ``d_t = loss_model[t] - loss_base[t]``, so negative
    ``delta_loss`` indicates model improvement (lower loss).
    """
    lm = np.asarray(loss_model, dtype=np.float64).reshape(-1)
    lb = np.asarray(loss_base, dtype=np.float64).reshape(-1)
    if lm.size != lb.size:
        raise ValueError(f"loss_model and loss_base length mismatch: {lm.size} vs {lb.size}")

    mask = np.isfinite(lm) & np.isfinite(lb)
    n = int(np.sum(mask))
    if n == 0:
        return {
            "mean_loss_model": None,
            "mean_loss_base": None,
            "delta_loss": None,
            "dm_stat": None,
            "p_value_two_sided": None,
            "p_value_one_sided_improve": None,
            "max_lag": float(max(0, int(max_lag))),
            "n_obs": 0.0,
        }

    lmv = lm[mask]
    lbv = lb[mask]
    d = lmv - lbv
    mean_m = float(np.mean(lmv))
    mean_b = float(np.mean(lbv))
    mean_d = float(np.mean(d))
    eff_lag = max(0, min(int(max_lag), max(0, n - 1)))

    if n < 2:
        return {
            "mean_loss_model": mean_m,
            "mean_loss_base": mean_b,
            "delta_loss": mean_d,
            "dm_stat": None,
            "p_value_two_sided": None,
            "p_value_one_sided_improve": None,
            "max_lag": float(eff_lag),
            "n_obs": float(n),
        }

    var_mean = newey_west_variance(d, max_lag=eff_lag)
    if var_mean <= 1e-18:
        if abs(mean_d) <= 1e-18:
            dm_stat: float | None = 0.0
            p_two: float | None = 1.0
            p_imp: float | None = 0.5
        else:
            dm_stat = None
            p_two = None
            p_imp = None
    else:
        dm_stat = mean_d / math.sqrt(var_mean)
        p_two = float(2.0 * norm.sf(abs(dm_stat)))
        p_imp = float(norm.cdf(dm_stat))

    return {
        "mean_loss_model": mean_m,
        "mean_loss_base": mean_b,
        "delta_loss": mean_d,
        "dm_stat": dm_stat,
        "p_value_two_sided": p_two,
        "p_value_one_sided_improve": p_imp,
        "max_lag": float(eff_lag),
        "n_obs": float(n),
    }


def _fit_cox_recalibration(
    y_bin: FloatArray,
    probs: FloatArray,
) -> tuple[float | None, float | None]:
    """Fit Cox (1958) logistic recalibration ``logit P(Y=1) = a + b * logit(p)``."""
    if y_bin.size < 4:
        return None, None
    y_bar = float(np.mean(y_bin))
    if y_bar <= 0.0 or y_bar >= 1.0:
        return None, None

    p_clip = np.clip(probs, 1e-6, 1.0 - 1e-6)
    logits = np.log(p_clip / (1.0 - p_clip))
    if float(np.std(logits)) <= 1e-9:
        return None, None

    def nll_and_grad(params: FloatArray) -> tuple[float, FloatArray]:
        a, b = float(params[0]), float(params[1])
        eta = np.clip(a + b * logits, -30.0, 30.0)
        p_hat = expit(eta)
        # Numerically stable BCE + tiny L2 safeguard for complete separation
        reg = 1e-6 * (a * a + (b - 1.0) * (b - 1.0))
        loss = float(np.mean(np.logaddexp(0.0, eta) - y_bin * eta)) + reg
        diff = (p_hat - y_bin) / float(y_bin.size)
        ga = float(np.sum(diff)) + 2e-6 * a
        gb = float(np.sum(diff * logits)) + 2e-6 * (b - 1.0)
        return loss, np.array([ga, gb], dtype=np.float64)

    res = minimize(
        nll_and_grad,
        x0=np.array([0.0, 1.0], dtype=np.float64),
        jac=True,
        method="L-BFGS-B",
    )
    if not res.success or not np.all(np.isfinite(res.x)):
        return None, None
    return float(res.x[0]), float(res.x[1])


def calibration_diagnostics(
    y_true: ArrayLike,
    y_prob: ArrayLike,
    *,
    n_bins: int = 10,
) -> dict[str, Any]:
    """Compute ECE, Murphy (1973) Brier decomposition, Cox intercept/slope, and bin table.

    Satisfies the exact grouped Murphy identity::

        brier_score ≈ reliability - resolution + uncertainty

    up to tiny within-bin forecast variance.
    """
    y = np.asarray(y_true, dtype=np.float64).reshape(-1)
    p = np.asarray(y_prob, dtype=np.float64).reshape(-1)
    if y.size != p.size:
        raise ValueError(f"y_true and y_prob length mismatch: {y.size} vs {p.size}")

    mask = np.isfinite(y) & np.isfinite(p)
    n_bins_i = max(2, int(n_bins))
    if not np.any(mask):
        return {
            "ece": None,
            "brier_score": None,
            "reliability": None,
            "resolution": None,
            "uncertainty": None,
            "cox_intercept": None,
            "cox_slope": None,
            "bins": [],
            "n_obs": 0,
        }

    yv = (y[mask] > 0.5).astype(np.float64)
    pv = np.clip(p[mask], 0.0, 1.0)
    n = int(yv.size)
    y_bar = float(np.mean(yv))
    brier = float(np.mean((pv - yv) ** 2))
    uncertainty = float(y_bar * (1.0 - y_bar))

    edges = np.linspace(0.0, 1.0, n_bins_i + 1)
    ece = 0.0
    reliability = 0.0
    resolution = 0.0
    bins_out: list[dict[str, float | int]] = []

    for k in range(n_bins_i):
        lo = float(edges[k])
        hi = float(edges[k + 1])
        in_bin = (pv >= lo) & (pv <= hi) if k == n_bins_i - 1 else (pv >= lo) & (pv < hi)
        cnt = int(np.sum(in_bin))
        if cnt == 0:
            continue
        w = float(cnt) / float(n)
        mean_pred = float(np.mean(pv[in_bin]))
        mean_obs = float(np.mean(yv[in_bin]))
        abs_gap = abs(mean_obs - mean_pred)
        ece += w * abs_gap
        reliability += w * ((mean_pred - mean_obs) ** 2)
        resolution += w * ((mean_obs - y_bar) ** 2)
        bins_out.append(
            {
                "bin_idx": k,
                "lower": lo,
                "upper": hi,
                "count": cnt,
                "mean_pred": mean_pred,
                "mean_obs": mean_obs,
                "abs_gap": float(abs_gap),
            }
        )

    cox_intercept, cox_slope = _fit_cox_recalibration(yv, pv)
    return {
        "ece": float(ece),
        "brier_score": brier,
        "reliability": float(reliability),
        "resolution": float(resolution),
        "uncertainty": uncertainty,
        "cox_intercept": cox_intercept,
        "cox_slope": cox_slope,
        "bins": bins_out,
        "n_obs": n,
    }


def spearman_ic_with_nw_tstat(
    y_true: ArrayLike,
    y_pred: ArrayLike,
    *,
    max_lag: int = 5,
) -> dict[str, float | None]:
    """Spearman rank IC with Newey-West HAC t-stat on standardized rank cross-products."""
    y = np.asarray(y_true, dtype=np.float64).reshape(-1)
    p = np.asarray(y_pred, dtype=np.float64).reshape(-1)
    if y.size != p.size:
        raise ValueError(f"y_true and y_pred length mismatch: {y.size} vs {p.size}")

    mask = np.isfinite(y) & np.isfinite(p)
    n = int(np.sum(mask))
    eff_lag = max(0, min(int(max_lag), max(0, n - 1)))
    if n < 3:
        return {
            "ic": None,
            "nw_se": None,
            "nw_tstat": None,
            "p_value_two_sided": None,
            "n_eff": float(n),
            "max_lag": float(eff_lag),
            "n_obs": float(n),
        }

    ry = np.asarray(rankdata(y[mask], method="average"), dtype=np.float64)
    rp = np.asarray(rankdata(p[mask], method="average"), dtype=np.float64)
    std_y = float(np.std(ry))
    std_p = float(np.std(rp))
    if std_y <= 1e-18 or std_p <= 1e-18:
        return {
            "ic": None,
            "nw_se": None,
            "nw_tstat": None,
            "p_value_two_sided": None,
            "n_eff": 1.0,
            "max_lag": float(eff_lag),
            "n_obs": float(n),
        }

    zy = (ry - float(np.mean(ry))) / std_y
    zp = (rp - float(np.mean(rp))) / std_p
    cross = zy * zp
    ic = float(np.clip(np.mean(cross), -1.0, 1.0))

    var_mean = newey_west_variance(cross, max_lag=eff_lag)
    n_eff = effective_sample_size(cross, max_lag=max(1, eff_lag))
    if var_mean <= 1e-18:
        return {
            "ic": ic,
            "nw_se": 0.0,
            "nw_tstat": None,
            "p_value_two_sided": None,
            "n_eff": n_eff,
            "max_lag": float(eff_lag),
            "n_obs": float(n),
        }

    nw_se = math.sqrt(var_mean)
    tstat = ic / nw_se
    p_two = float(2.0 * norm.sf(abs(tstat)))
    return {
        "ic": ic,
        "nw_se": nw_se,
        "nw_tstat": tstat,
        "p_value_two_sided": p_two,
        "n_eff": n_eff,
        "max_lag": float(eff_lag),
        "n_obs": float(n),
    }


def cumulative_dsr_from_registry(
    sr_hat: float,
    n_obs: int,
    *,
    prior_n_trials: int | None = None,
    extra_trials: int = 1,
    trial_sr_std: float = 0.25,
    skew: float = 0.0,
    kurtosis: float = 3.0,
    registry_parquet: Path = DEFAULT_REGISTRY_PARQUET,
) -> dict[str, Any]:
    """Compute PSR & DSR using cumulative ``n_trials`` from ``experiment_registry.parquet``.

    Preserves explicit ``trial_sr_std`` default (``0.25``) for backward compatibility;
    for unit-safe period-space DSR use :func:`homogeneous_dsr_from_registry` instead.
    """
    if prior_n_trials is None:
        rows = load_experiment_registry(registry_parquet)
        prior = max((int(r.get("n_trials_cumulative") or 0) for r in rows), default=len(rows))
    else:
        prior = max(0, int(prior_n_trials))

    extra = max(0, int(extra_trials))
    total_n_trials = max(1, prior + extra)

    eff_std = float(trial_sr_std)
    psr = compute_psr(sr_hat, n_obs, sr_benchmark=0.0, skew=skew, kurtosis=kurtosis)
    sr_star = expected_max_sharpe(total_n_trials, trial_sr_std=eff_std)
    dsr = compute_dsr(
        sr_hat,
        n_obs,
        total_n_trials,
        trial_sr_std=eff_std,
        skew=skew,
        kurtosis=kurtosis,
    )
    return {
        "sr_hat": float(sr_hat),
        "n_obs": int(n_obs),
        "prior_n_trials": int(prior),
        "extra_trials": int(extra),
        "total_n_trials": int(total_n_trials),
        "trial_sr_std": float(eff_std),
        "sr_benchmark_expected_max": float(sr_star),
        "psr": float(psr),
        "dsr": float(dsr),
        "registry_parquet": str(registry_parquet),
    }


def homogeneous_dsr_from_registry(
    sr_hat_period: float,
    n_obs: int,
    *,
    target_name: str,
    sr_unit_tag: str = "notional_5d_period_sr",
    prior_n_trials: int | None = None,
    extra_trials: int = 0,
    n_eff: float | None = None,
    skew: float = 0.0,
    kurtosis: float = 3.0,
    registry_parquet: Path = DEFAULT_REGISTRY_PARQUET,
) -> dict[str, Any]:
    """Compute both homogeneous-trial DSR and null-IID DSR in period-space units.

    Reads ``experiment_registry.parquet`` and includes in ``homogeneous_srs_period``
    ONLY records that share the exact same ``target_name`` AND ``hyperparams_json.sr_unit``
    tag (using ``hyperparams_json.sr_period``), never mixing annualized Sharpes, event
    per-episode Sharpes, or unnormalized dollar-proxy trials into ``V[SR_hat]``.
    """
    rows = load_experiment_registry(registry_parquet)
    prior = (
        max((int(r.get("n_trials_cumulative") or 0) for r in rows), default=len(rows))
        if prior_n_trials is None
        else max(0, int(prior_n_trials))
    )
    total_n_trials = max(1, prior + max(0, int(extra_trials)))

    hom_srs: list[float] = []
    for r in rows:
        if str(r.get("target_name") or "") != target_name:
            continue
        hp = r.get("hyperparams_json")
        if not isinstance(hp, dict):
            continue
        if str(hp.get("sr_unit") or "") != sr_unit_tag:
            continue
        sr_p = hp.get("sr_period")
        if isinstance(sr_p, (int, float)) and math.isfinite(float(sr_p)):
            hom_srs.append(float(sr_p))

    res = compute_homogeneous_dsr(
        sr_hat_period,
        n_obs,
        homogeneous_srs_period=hom_srs,
        total_n_trials=total_n_trials,
        n_eff=n_eff,
        skew=skew,
        kurtosis=kurtosis,
    )
    return {
        **res,
        "target_name": target_name,
        "sr_unit_tag": sr_unit_tag,
        "registry_parquet": str(registry_parquet),
    }


def panel_dm(
    loss_model: ArrayLike,
    loss_base: ArrayLike,
    dates: Sequence[Any] | NDArray[Any],
    *,
    max_lag: int = 14,
) -> dict[str, Any]:
    """Panel Diebold-Mariano test aggregating loss differentials cross-sectionally by date.

    Sums ``d_{i,t} = loss_model[i,t] - loss_base[i,t]`` across all entities/theaters
    present on each calendar date ``t`` via ``np.bincount`` before applying Bartlett
    Newey-West HAC variance with ``max_lag`` calendar-date lags (default ``14``).
    Preserves the exact key schema of :func:`diebold_mariano_hac_test` plus panel
    diagnostics (``n_days``, ``row_mean_delta_loss``, ``min_theaters_per_day``,
    ``max_theaters_per_day``, ``non_uniform_theater_days``).
    """
    lm = np.asarray(loss_model, dtype=np.float64).reshape(-1)
    lb = np.asarray(loss_base, dtype=np.float64).reshape(-1)
    d_arr = np.asarray(dates, dtype=object).reshape(-1)
    if not (lm.size == lb.size == d_arr.size):
        raise ValueError(
            f"Length mismatch in panel_dm: lm={lm.size}, lb={lb.size}, dates={d_arr.size}"
        )

    valid_d = np.array(
        [dt is not None and not (isinstance(dt, float) and math.isnan(dt)) for dt in d_arr],
        dtype=bool,
    )
    mask = np.isfinite(lm) & np.isfinite(lb) & valid_d
    n_obs = int(np.sum(mask))
    if n_obs == 0:
        return {
            "mean_loss_model": None,
            "mean_loss_base": None,
            "delta_loss": None,
            "row_mean_delta_loss": None,
            "dm_stat": None,
            "p_value_two_sided": None,
            "p_value_one_sided_improve": None,
            "max_lag": float(max(0, int(max_lag))),
            "n_obs": 0.0,
            "n_days": 0,
            "min_theaters_per_day": 0,
            "max_theaters_per_day": 0,
            "non_uniform_theater_days": False,
        }

    lm_v = lm[mask]
    lb_v = lb[mask]
    diff_v = lm_v - lb_v
    day_keys = np.asarray([str(x)[:10] for x in d_arr[mask]], dtype=object)
    _, inv = np.unique(day_keys, return_inverse=True)
    # Sort unique calendar dates chronologically.
    uniq_days = np.unique(day_keys)
    n_days = int(uniq_days.size)

    daily_lm = np.bincount(inv, weights=lm_v, minlength=n_days)
    daily_lb = np.bincount(inv, weights=lb_v, minlength=n_days)
    daily_cnt = np.bincount(inv, minlength=n_days)
    min_cnt = int(np.min(daily_cnt))
    max_cnt = int(np.max(daily_cnt))

    dm = diebold_mariano_hac_test(daily_lm, daily_lb, max_lag=max_lag)
    return {
        **dm,
        "row_mean_delta_loss": float(np.mean(diff_v)),
        "n_obs": float(n_obs),
        "n_days": n_days,
        "min_theaters_per_day": min_cnt,
        "max_theaters_per_day": max_cnt,
        "non_uniform_theater_days": bool(min_cnt != max_cnt),
    }


__all__ = [
    "calibration_diagnostics",
    "cumulative_dsr_from_registry",
    "delong_roc_variance",
    "diebold_mariano_hac_test",
    "effective_sample_size",
    "homogeneous_dsr_from_registry",
    "newey_west_lrv",
    "newey_west_variance",
    "paired_block_bootstrap_delta_auc",
    "panel_dm",
    "spearman_ic_with_nw_tstat",
]
