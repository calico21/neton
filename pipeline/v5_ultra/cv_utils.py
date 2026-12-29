"""Date-based purged & embargoed CV, right-censoring & causal ACI utilities for v5 ULTRA.

Strictly self-contained inside ``pipeline/v5_ultra/`` so frozen ``v4.4-freeze-2027``
modules remain 100% untouched.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, date, timedelta
from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray
from scipy.stats import norm

FloatArray = NDArray[np.float64]


def to_utc_day_array(dates: Sequence[Any] | NDArray[Any]) -> NDArray[Any]:
    """Normalize ISO strings, dates, or tz-aware datetimes safely to ``datetime64[D]``."""
    out: list[str] = []
    for raw in dates:
        if isinstance(raw, np.datetime64):
            out.append(str(np.datetime_as_string(raw, unit="D"))[:10])
        elif hasattr(raw, "astimezone") and hasattr(raw, "utcoffset"):
            try:
                dt_utc = raw.astimezone(UTC) if raw.utcoffset() is not None else raw
                out.append(dt_utc.strftime("%Y-%m-%d"))
            except Exception:
                out.append(str(raw)[:10])
        else:
            out.append(str(raw)[:10])
    return np.asarray(out, dtype="datetime64[D]")


def v5_purged_date_splits(
    dates: Sequence[Any] | NDArray[Any],
    *,
    n_splits: int = 5,
    horizon_days: int = 5,
    embargo_days: int = 20,
    expanding: bool = True,
) -> list[tuple[NDArray[np.int64], NDArray[np.int64]]]:
    """Strict calendar-date purged & embargoed walk-forward CV splits.

    Enforces ``purge = max(2 * horizon_days, 10)`` and ``embargo >= embargo_days``
    around every validation window. Never splits by row position.
    """
    day_arr = to_utc_day_array(dates)
    uniq = np.unique(day_arr)
    if uniq.size < n_splits + 2:
        return []
    purge = np.timedelta64(max(2 * int(horizon_days), 10), "D")
    embargo = np.timedelta64(max(0, int(embargo_days)), "D")
    chunks = np.array_split(uniq, n_splits + (1 if expanding else 0))

    splits: list[tuple[NDArray[np.int64], NDArray[np.int64]]] = []
    start_i = 1 if expanding else 0
    for i in range(start_i, len(chunks)):
        val_chunk = chunks[i]
        if val_chunk.size == 0:
            continue
        v_start, v_end = val_chunk[0], val_chunk[-1]
        va_mask = (day_arr >= v_start) & (day_arr <= v_end)
        if expanding:
            tr_mask = day_arr < (v_start - purge)
        else:
            tr_mask = (day_arr < (v_start - purge)) | (day_arr > (v_end + embargo))
        tr_idx = np.flatnonzero(tr_mask).astype(np.int64)
        va_idx = np.flatnonzero(va_mask).astype(np.int64)
        if tr_idx.size >= 20 and va_idx.size >= 5:
            splits.append((tr_idx, va_idx))
    return splits


def right_censor_targets(
    dates: Sequence[str | date],
    values: Sequence[float | int | None],
    *,
    horizon_days: int,
    observed_through: date,
) -> list[float | None]:
    """Set any target whose forward window ``[d, d + horizon_days]`` passes cutoff to ``None``.

    Explicitly censors incomplete ``1``s as well as ``0``s to eliminate right-censoring bias.
    """
    h = max(0, int(horizon_days))
    out: list[float | None] = []
    for d_raw, v in zip(dates, values, strict=True):
        d_obj = d_raw if isinstance(d_raw, date) else date.fromisoformat(str(d_raw)[:10])
        if (
            d_obj + timedelta(days=h) > observed_through
            or v is None
            or (isinstance(v, float) and math.isnan(v))
        ):
            out.append(None)
        else:
            out.append(float(v))
    return out


def causal_vol_scaled_aci(
    y_cal: ArrayLike,
    y_pred_cal: ArrayLike,
    y_val: ArrayLike,
    y_pred_val: ArrayLike,
    *,
    alpha: float = 0.20,
    gamma: float = 0.05,
    vol_window: int = 20,
    label_lag: int = 5,
    alpha_min: float = 0.01,
    alpha_max: float = 0.50,
) -> dict[str, FloatArray]:
    """Causal rolling-vol-normalized Adaptive Conformal Inference (Gibbs & Candes 2021)."""
    yc = np.asarray(y_cal, dtype=np.float64).reshape(-1)
    pc = np.asarray(y_pred_cal, dtype=np.float64).reshape(-1)
    yv = np.asarray(y_val, dtype=np.float64).reshape(-1)
    pv = np.asarray(y_pred_val, dtype=np.float64).reshape(-1)
    n_val = int(yv.size)
    if n_val == 0:
        e = np.empty(0, dtype=np.float64)
        return {"low": e, "high": e, "width": e, "alpha_trace": e, "sigma_trace": e}

    fin_c = np.isfinite(yc) & np.isfinite(pc)
    err_c = np.abs(yc[fin_c] - pc[fin_c])
    base_sig = float(max(1e-6, np.median(err_c) * 1.4826)) if err_c.size > 0 else 1.0
    sig_floor = max(1e-6, 0.15 * base_sig)

    hist: list[float] = [float(x) for x in err_c[-vol_window:]]
    norm_scores: list[float] = []
    cal_hist: list[float] = []
    for e_val in err_c:
        sig_i = (
            float(max(sig_floor, math.sqrt(float(np.mean(np.square(cal_hist[-vol_window:]))))))
            if len(cal_hist) >= 5
            else base_sig
        )
        norm_scores.append(float(e_val / sig_i))
        cal_hist.append(float(e_val))
    if not norm_scores:
        norm_scores = [1.0]

    avail = list(norm_scores)
    low = np.zeros(n_val, dtype=np.float64)
    high = np.zeros(n_val, dtype=np.float64)
    alpha_tr = np.zeros(n_val, dtype=np.float64)
    sigma_tr = np.zeros(n_val, dtype=np.float64)

    alpha_t = float(alpha)
    revealed = -1
    for t in range(n_val):
        while revealed + 1 <= t - label_lag:
            revealed += 1
            r = revealed
            if math.isfinite(yv[r]) and math.isfinite(pv[r]):
                miss = 1.0 if (yv[r] < low[r] or yv[r] > high[r]) else 0.0
                alpha_t = float(np.clip(alpha_t + gamma * (alpha - miss), alpha_min, alpha_max))
                ae = abs(float(yv[r] - pv[r]))
                hist.append(ae)
                avail.append(ae / max(sig_floor, float(sigma_tr[r])))

        if len(hist) >= 5:
            tail = np.asarray(hist[-vol_window:], dtype=np.float64)
            sig_t = float(max(sig_floor, math.sqrt(float(np.mean(tail * tail)))))
        else:
            sig_t = base_sig

        win = np.sort(np.asarray(avail[-max(200, len(norm_scores)) :], dtype=np.float64))
        m = int(win.size)
        k = math.ceil((1.0 - alpha_t) * float(m + 1))
        if k > m:
            q_t = float(win[-1]) * 1.10
        elif k < 1:
            q_t = float(win[0])
        else:
            q_t = float(win[k - 1])
        half_w = q_t * sig_t
        low[t] = float(pv[t]) - half_w
        high[t] = float(pv[t]) + half_w
        alpha_tr[t] = alpha_t
        sigma_tr[t] = sig_t

    return {
        "low": low,
        "high": high,
        "width": high - low,
        "alpha_trace": alpha_tr,
        "sigma_trace": sigma_tr,
    }


def v5_cumulative_dsr(
    sr_hat_period: float,
    n_obs: int,
    n_trials_cum: int,
    *,
    n_eff: float | None = None,
    skew: float = 0.0,
    kurtosis: float = 3.0,
) -> dict[str, float]:
    """Analytical period-space PSR & cumulative DSR using ``std_null = 1/sqrt(n_eff - 1)``."""
    n_e = (
        max(2, round(float(n_eff)))
        if (n_eff is not None and math.isfinite(n_eff))
        else max(2, int(n_obs))
    )
    n_t = max(1, int(n_trials_cum))
    std_null = 1.0 / math.sqrt(float(n_e - 1))
    euler = 0.5772156649015329
    if n_t == 1:
        sr_star = 0.0
    else:
        z1 = float(norm.ppf(1.0 - 1.0 / float(n_t)))
        z2 = float(norm.ppf(1.0 - 1.0 / (float(n_t) * math.e)))
        sr_star = max(0.0, std_null * ((1.0 - euler) * z1 + euler * z2))

    def _psr(bench: float) -> float:
        denom_sq = 1.0 - skew * sr_hat_period + ((kurtosis - 1.0) / 4.0) * (sr_hat_period**2)
        z = (sr_hat_period - bench) * math.sqrt(float(n_e - 1)) / math.sqrt(max(denom_sq, 1e-12))
        return float(min(1.0, max(0.0, float(norm.cdf(z)))))

    return {
        "sr_hat_period": float(sr_hat_period),
        "n_eff": float(n_e),
        "n_trials_cum": float(n_t),
        "std_null": float(std_null),
        "expected_max_sr": float(sr_star),
        "psr": _psr(0.0),
        "dsr": _psr(sr_star),
    }


def quantile_align_nrt_to_sp(
    sp_ref: ArrayLike,
    nrt_vals: ArrayLike,
) -> FloatArray:
    """Empirically map NRT FIRMS FRP values onto the SP reference quantile distribution."""
    sp = np.sort(np.asarray(sp_ref, dtype=np.float64).reshape(-1))
    sp = sp[np.isfinite(sp)]
    nrt = np.asarray(nrt_vals, dtype=np.float64).reshape(-1)
    if sp.size < 10 or nrt.size == 0:
        return nrt.copy()
    fin = np.isfinite(nrt)
    out = nrt.copy()
    nrt_f = np.sort(nrt[fin])
    if nrt_f.size < 10:
        return out
    ranks = np.searchsorted(nrt_f, nrt[fin], side="right") / float(nrt_f.size)
    ranks = np.clip(ranks, 0.0, 1.0)
    out[fin] = np.quantile(sp, ranks)
    return out


__all__ = [
    "causal_vol_scaled_aci",
    "quantile_align_nrt_to_sp",
    "right_censor_targets",
    "to_utc_day_array",
    "v5_cumulative_dsr",
    "v5_purged_date_splits",
]
