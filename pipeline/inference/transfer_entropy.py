"""Cross-domain directed Transfer Entropy and lag-matched Granger F-test.

Implements finite-sample shuffle-bias-corrected Transfer Entropy ``T_{X -> Y}(k, l)``
in nats and OLS restricted-vs-unrestricted Granger causality corroboration.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy.stats import f as f_dist


@dataclass(frozen=True)
class TransferEntropyResult:
    """Directed Transfer Entropy estimate with shuffle bias correction."""

    te_nats: float
    te_bias_corrected_nats: float
    shuffle_mean_nats: float
    p_value: float
    lag: int
    history_k: int


def _to_float_array(seq: Sequence[float | None] | NDArray[np.floating[Any]]) -> NDArray[np.float64]:
    arr = np.empty(len(seq), dtype=np.float64)
    for i, val in enumerate(seq):
        if val is None:
            arr[i] = np.nan
        else:
            vf = float(val)
            arr[i] = vf if math.isfinite(vf) else np.nan
    return arr


def _quantile_bin(values: NDArray[np.float64], n_bins: int) -> NDArray[np.int64]:
    """Discretize finite 1D values into up to ``n_bins`` quantile bins."""
    if values.size == 0 or n_bins <= 1:
        return np.zeros(values.shape[0], dtype=np.int64)
    vmin = float(np.min(values))
    vmax = float(np.max(values))
    if vmax <= vmin:
        return np.zeros(values.shape[0], dtype=np.int64)
    qs = np.linspace(0.0, 1.0, n_bins + 1)[1:-1]
    edges = np.unique(np.quantile(values, qs))
    if edges.size == 0:
        return np.zeros(values.shape[0], dtype=np.int64)
    binned: NDArray[np.int64] = np.digitize(values, edges, right=False).astype(np.int64)
    return binned


def _plugin_te_nats(
    y_curr: NDArray[np.int64],
    y_hist: NDArray[np.int64],
    x_lag: NDArray[np.int64],
    base: int,
) -> float:
    """Exact empirical plugin Transfer Entropy in nats from discrete integer bins."""
    n = y_curr.shape[0]
    if n == 0:
        return 0.0

    # Encode y_hist (shape (n, k)) into a single integer key.
    hist_code = np.zeros(n, dtype=np.int64)
    for j in range(y_hist.shape[1]):
        hist_code = hist_code * base + y_hist[:, j]

    # Map distinct hist_code values compactly to 0..H-1.
    _, h_idx = np.unique(hist_code, return_inverse=True)
    n_h = int(np.max(h_idx)) + 1

    # Conditional entropy helper: H(Y_curr | Z) = H(Y_curr, Z) - H(Z).
    def _entropy_from_counts(counts: NDArray[np.int64]) -> float:
        p = counts.astype(np.float64) / float(n)
        return float(-np.sum(p * np.log(p)))

    _, c_h = np.unique(h_idx, return_counts=True)
    yh_key = h_idx * base + y_curr
    _, c_yh = np.unique(yh_key, return_counts=True)

    hx_code = x_lag * n_h + h_idx
    _, c_hx = np.unique(hx_code, return_counts=True)
    yhx_key = hx_code * base + y_curr
    _, c_yhx = np.unique(yhx_key, return_counts=True)

    h_y_given_h = _entropy_from_counts(c_yh) - _entropy_from_counts(c_h)
    h_y_given_hx = _entropy_from_counts(c_yhx) - _entropy_from_counts(c_hx)
    return max(0.0, h_y_given_h - h_y_given_hx)


def compute_transfer_entropy(
    x: Sequence[float | None] | NDArray[np.floating[Any]],
    y: Sequence[float | None] | NDArray[np.floating[Any]],
    *,
    k: int = 1,
    lag: int = 1,
    n_bins: int = 4,
    n_shuffles: int = 50,
    seed: int = 42,
) -> TransferEntropyResult:
    """Compute shuffle-bias-corrected directed Transfer Entropy ``T_{X -> Y}(k, l)`` in nats."""
    if k < 1:
        raise ValueError(f"history_k must be >= 1, got {k!r}")
    if lag < 1:
        raise ValueError(f"lag must be >= 1, got {lag!r}")
    if n_bins < 2:
        raise ValueError(f"n_bins must be >= 2, got {n_bins!r}")
    if n_shuffles < 0:
        raise ValueError(f"n_shuffles must be >= 0, got {n_shuffles!r}")

    xa = _to_float_array(x)
    ya = _to_float_array(y)
    if xa.shape[0] != ya.shape[0]:
        raise ValueError(f"Series lengths must match: len(x)={xa.shape[0]} != len(y)={ya.shape[0]}")

    start = max(k, lag)
    n_total = xa.shape[0]
    if n_total - start < 5:
        return TransferEntropyResult(
            te_nats=0.0,
            te_bias_corrected_nats=0.0,
            shuffle_mean_nats=0.0,
            p_value=1.0,
            lag=lag,
            history_k=k,
        )

    y_curr_raw = ya[start:]
    y_hist_raw = np.column_stack([ya[start - j : n_total - j] for j in range(1, k + 1)])
    x_lag_raw = xa[start - lag : n_total - lag]

    valid = (
        np.isfinite(y_curr_raw)
        & np.isfinite(x_lag_raw)
        & np.all(np.isfinite(y_hist_raw), axis=1)
    )
    if int(np.sum(valid)) < 5:
        return TransferEntropyResult(
            te_nats=0.0,
            te_bias_corrected_nats=0.0,
            shuffle_mean_nats=0.0,
            p_value=1.0,
            lag=lag,
            history_k=k,
        )

    y_curr_v = y_curr_raw[valid]
    y_hist_v = y_hist_raw[valid]
    x_lag_v = x_lag_raw[valid]

    y_curr_b = _quantile_bin(y_curr_v, n_bins)
    y_hist_b = np.column_stack([_quantile_bin(y_hist_v[:, j], n_bins) for j in range(k)])
    x_lag_b = _quantile_bin(x_lag_v, n_bins)

    if np.all(x_lag_b == x_lag_b[0]) or np.all(y_curr_b == y_curr_b[0]):
        return TransferEntropyResult(
            te_nats=0.0,
            te_bias_corrected_nats=0.0,
            shuffle_mean_nats=0.0,
            p_value=1.0,
            lag=lag,
            history_k=k,
        )

    te_raw = _plugin_te_nats(y_curr_b, y_hist_b, x_lag_b, n_bins)

    if n_shuffles == 0:
        return TransferEntropyResult(
            te_nats=te_raw,
            te_bias_corrected_nats=te_raw,
            shuffle_mean_nats=0.0,
            p_value=1.0,
            lag=lag,
            history_k=k,
        )

    rng = np.random.default_rng(seed)
    shuffle_vals = np.empty(n_shuffles, dtype=np.float64)
    for s in range(n_shuffles):
        x_perm = rng.permutation(x_lag_b)
        shuffle_vals[s] = _plugin_te_nats(y_curr_b, y_hist_b, x_perm, n_bins)

    shuffle_mean = float(np.mean(shuffle_vals))
    te_bc = float(te_raw - shuffle_mean)
    exceed = int(np.sum(shuffle_vals >= te_raw - 1e-12))
    p_val = float((1 + exceed) / (n_shuffles + 1))

    return TransferEntropyResult(
        te_nats=te_raw,
        te_bias_corrected_nats=te_bc,
        shuffle_mean_nats=shuffle_mean,
        p_value=p_val,
        lag=lag,
        history_k=k,
    )


def compute_granger_f_test(
    x: Sequence[float | None] | NDArray[np.floating[Any]],
    y: Sequence[float | None] | NDArray[np.floating[Any]],
    *,
    max_lag: int = 3,
) -> dict[str, Any]:
    """OLS restricted vs unrestricted Granger causality F-test (``X -> Y``)."""
    if max_lag < 1:
        raise ValueError(f"max_lag must be >= 1, got {max_lag!r}")

    xa = _to_float_array(x)
    ya = _to_float_array(y)
    if xa.shape[0] != ya.shape[0]:
        raise ValueError(f"Series lengths must match: len(x)={xa.shape[0]} != len(y)={ya.shape[0]}")

    n_total = xa.shape[0]
    p = int(max_lag)
    k_u = 1 + 2 * p
    if n_total <= p + k_u + 1:
        return {"f_stat": 0.0, "p_value": 1.0, "lag": p, "n_obs": max(0, n_total - p)}

    target = ya[p:]
    y_lags = np.column_stack([ya[p - j : n_total - j] for j in range(1, p + 1)])
    x_lags = np.column_stack([xa[p - j : n_total - j] for j in range(1, p + 1)])

    valid = (
        np.isfinite(target)
        & np.all(np.isfinite(y_lags), axis=1)
        & np.all(np.isfinite(x_lags), axis=1)
    )
    n_obs = int(np.sum(valid))
    df2 = n_obs - k_u
    if df2 <= 1:
        return {"f_stat": 0.0, "p_value": 1.0, "lag": p, "n_obs": n_obs}

    yv = target[valid]
    ones = np.ones((n_obs, 1), dtype=np.float64)
    xr = np.hstack([ones, y_lags[valid]])
    xu = np.hstack([xr, x_lags[valid]])

    coef_r, _, _, _ = np.linalg.lstsq(xr, yv, rcond=None)
    coef_u, _, _, _ = np.linalg.lstsq(xu, yv, rcond=None)

    rss_r = float(np.sum(np.square(yv - xr @ coef_r)))
    rss_u = float(np.sum(np.square(yv - xu @ coef_u)))

    if rss_u <= 1e-15:
        if rss_r > rss_u + 1e-15:
            return {"f_stat": float("inf"), "p_value": 0.0, "lag": p, "n_obs": n_obs}
        return {"f_stat": 0.0, "p_value": 1.0, "lag": p, "n_obs": n_obs}

    num = max(0.0, (rss_r - rss_u) / float(p))
    den = rss_u / float(df2)
    f_stat = float(num / den)
    p_val = float(f_dist.sf(f_stat, p, df2))
    if not math.isfinite(p_val):
        p_val = 1.0

    return {
        "f_stat": f_stat,
        "p_value": p_val,
        "lag": p,
        "n_obs": n_obs,
        "rss_restricted": rss_r,
        "rss_unrestricted": rss_u,
    }
