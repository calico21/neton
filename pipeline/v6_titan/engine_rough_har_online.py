"""Engine D: Adaptive Online Rough-HAR Volatility + Causal Vol-Scaled ACI (Neton v6 TITAN).

Core liquid volatility panel (11 ETFs):
    ("USO", "BNO", "UNG", "XLE", "SMH", "JETS", "SPY", "QQQ", "TLT", "GLD", "BDRY")

Pre-registered escalation ladder:
  - B0: Classic HAR-RV (log_rv_1d, log_rv_5d, log_rv_22d clipped safely at -5.0 to
        prevent zero-volume log(1e-8) = -18.42 artifacts in early BDRY + per-symbol intercept).
  - T1: Rough-HAR power-law kernels (alpha=1.4 rough & alpha=0.8 medium over 44
        trading days) on range-based Garman-Klass, Parkinson, and realized vol +
        leverage downside semivariance + bipower jump proxy + centered sym*gk5 slopes.
  - T2: T1 + clean stationary t-1 implied vol surface (log VIX, VIX term slope,
        log VVIX, log OVX) + cross-asset vol spillover (cross-sectional median
        log_rv_5d & log_gk_vol_5d). Poison/non-stationary cols (vrp_ovx, vrp_vix,
        ovx_vix_ratio, stitched credit_stress_proxy) are excluded after DEV ablation.
  - T3: Online Recursive Ridge RLS with exponential forgetting strictly at
        label_lag = 5 trading days (grouped by calendar trading date for guaranteed
        zero look-ahead) + per-symbol causal_vol_scaled_aci(alpha=0.20, gamma=0.05,
        vol_window=20, label_lag=5).

Zero 2025-2026 sealed-test access: whenever split not in
{"SEALED_TEST_2025_2026", "STITCHED_OOF_2010_2026"}, PyArrow pushdown filters out
all date >= "2025-01-01" AND assert_no_sealed_access(...) is invoked.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from numpy.typing import NDArray
from sklearn.linear_model import Ridge
from sklearn.metrics import roc_auc_score
from sklearn.preprocessing import StandardScaler

from pipeline.v6_titan.contracts import (
    DEV_END_DATE,
    DEV_START_DATE,
    SEALED_END_DATE,
    SEALED_START_DATE,
    V6_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    assert_no_sealed_access,
    compute_hypothesis_hash,
    purged_date_splits,
)
from pipeline.v6_titan.metrics import causal_vol_scaled_aci, panel_dm

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.int64]

MACRO_PARQUET_PATH = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
RESULTS_JSON_PATH = V6_DATA_DIR / "engine_d_dev_val_results.json"
ACI_EXPORT_PARQUET_PATH = V6_DATA_DIR / "engine_d_aci_dev_val.parquet"

ENGINE_NAME = "ENGINE_D_ROUGH_HAR_ACI"
CORE_SYMBOLS: tuple[str, ...] = (
    "USO",
    "BNO",
    "UNG",
    "XLE",
    "SMH",
    "JETS",
    "SPY",
    "QQQ",
    "TLT",
    "GLD",
    "BDRY",
)
ENERGY_SYMBOLS: frozenset[str] = frozenset({"USO", "BNO", "UNG", "XLE"})

HORIZON_DAYS = 5
LABEL_LAG_TRADING_DAYS = 5
RIGHT_CENSOR_CALENDAR_DAYS = 7
N_CV_SPLITS = 5
EMBARGO_DAYS = 20
ROUGH_WINDOW = 44
LOG_RV_FLOOR = -5.0

# Target gates
GATE_DELTA_R2 = 0.04
GATE_QLIKE_PVAL = 0.01
GATE_JUMP_AUC = 0.80
GATE_ACI_COV_LOW = 0.77
GATE_ACI_COV_HIGH = 0.83
GATE_ACI_WIDTH_RATIO_MAX = 1.60


@dataclass(frozen=True)
class VolPanel:
    """Sorted flat panel of investable ETF volatility observations."""

    dates: list[str]
    symbols: list[str]
    sym_idx: IntArray
    y_true: FloatArray
    x_b0: FloatArray
    x_t1: FloatArray
    x_t2: FloatArray
    b0_names: list[str]
    t1_names: list[str]
    t2_names: list[str]
    n_dropped_zero_rv: int


def _power_law_weights(window: int, alpha: float) -> FloatArray:
    """Normalized power-law kernel weights w_k proportional to (k+1)^(-alpha)."""
    ks = np.arange(1, window + 1, dtype=np.float64)
    w = ks ** (-float(alpha))
    return w / float(np.sum(w))


def _causal_weighted_lag_avg(series: FloatArray, weights: FloatArray) -> FloatArray:
    """Strictly causal convolution: sum_{j=0..W-1} w[j] * series[t - j]."""
    n = int(series.size)
    w_len = int(weights.size)
    out = np.empty(n, dtype=np.float64)
    for t in range(n):
        k = min(t + 1, w_len)
        seg = series[t - k + 1 : t + 1][::-1]
        wk = weights[:k]
        out[t] = float(np.dot(seg, wk) / float(np.sum(wk)))
    return out


def _causal_rolling_mean(series: FloatArray, window: int) -> FloatArray:
    """Strictly causal rolling mean of series[max(0, t-window+1)..t]."""
    n = int(series.size)
    cs = np.concatenate(([0.0], np.cumsum(series)))
    out = np.empty(n, dtype=np.float64)
    for t in range(n):
        start = max(0, t + 1 - window)
        out[t] = (cs[t + 1] - cs[start]) / float(t + 1 - start)
    return out


def _causal_rolling_median(series: FloatArray, window: int = 252) -> FloatArray:
    """Strictly causal rolling median of finite positive values in series[max(0,t-window+1)..t]."""
    n = int(series.size)
    out = np.full(n, np.nan, dtype=np.float64)
    for t in range(n):
        start = max(0, t + 1 - window)
        seg = series[start : t + 1]
        seg = seg[np.isfinite(seg) & (seg > 0.0)]
        if seg.size > 0:
            out[t] = float(np.median(seg))
    return out


def _load_vol_panel(
    *,
    split: str,
    parquet_path: Path = MACRO_PARQUET_PATH,
) -> VolPanel:
    """Load macro_etfs panel with fail-closed sealed-test pushdown filter."""
    cols = [
        "date",
        "symbol",
        "is_investable",
        "log_rv_1d",
        "log_rv_5d",
        "log_rv_22d",
        "gk_var",
        "parkinson_var",
        "downside_r",
        "downside_semivar_5d",
        "downside_semivar_22d",
        "jump_proxy_5d",
        "vol_shock_20d",
        "rv5_rv22_ratio",
        "vix_level",
        "vix_term_slope",
        "vvix_level",
        "ovx_level",
        "rv_next_5d",
        "log_rv_next_5d",
    ]
    if split in ("SEALED_TEST_2025_2026", "STITCHED_OOF_2010_2026"):
        table = pq.read_table(parquet_path, columns=cols)
    else:
        table = pq.read_table(
            parquet_path,
            columns=cols,
            filters=[("date", "<", SEALED_START_DATE.isoformat())],
        )

    sym_mask = pc.is_in(table["symbol"], value_set=pa.array(CORE_SYMBOLS, type=pa.string()))
    inv_mask = pc.equal(table["is_investable"], True)
    sub = table.filter(pc.and_(sym_mask, inv_mask))

    raw_dates: list[str] = sub["date"].to_pylist()
    assert_no_sealed_access(raw_dates, split=split, sealed_start=SEALED_START_DATE)

    raw_syms: list[str] = sub["symbol"].to_pylist()
    n_raw = len(raw_dates)

    def _col(name: str) -> FloatArray:
        return np.asarray(sub[name].to_numpy(zero_copy_only=False), dtype=np.float64)

    log_rv_1d = np.maximum(_col("log_rv_1d"), LOG_RV_FLOOR)
    log_rv_5d = np.maximum(_col("log_rv_5d"), LOG_RV_FLOOR)
    log_rv_22d = np.maximum(_col("log_rv_22d"), LOG_RV_FLOOR)
    gk_var = _col("gk_var")
    park_var = _col("parkinson_var")
    downside_r = _col("downside_r")
    ds5 = _col("downside_semivar_5d")
    ds22 = _col("downside_semivar_22d")
    jump5 = _col("jump_proxy_5d")
    vol_shock20 = _col("vol_shock_20d")
    rv5_rv22 = _col("rv5_rv22_ratio")
    vix = _col("vix_level")
    vix_slope = _col("vix_term_slope")
    vvix = _col("vvix_level")
    ovx = _col("ovx_level")
    rv_next = _col("rv_next_5d")
    y_all = _col("log_rv_next_5d")

    sym_to_i = {s: i for i, s in enumerate(CORE_SYMBOLS)}
    w_rough = _power_law_weights(ROUGH_WINDOW, 1.4)
    w_med = _power_law_weights(ROUGH_WINDOW, 0.8)

    gk_log_vol = 0.5 * np.log(np.maximum(gk_var * 252.0, 1e-4))
    pk_log_vol = 0.5 * np.log(np.maximum(park_var * 252.0, 1e-4))
    ds5_log = 0.5 * np.log(np.maximum(ds5, 1e-6))
    ds22_log = 0.5 * np.log(np.maximum(ds22, 1e-6))
    jump5_log = np.log(np.maximum(jump5 * 252.0, 1e-5))

    gk_r14 = np.zeros(n_raw, dtype=np.float64)
    gk_r08 = np.zeros(n_raw, dtype=np.float64)
    pk_r14 = np.zeros(n_raw, dtype=np.float64)
    rv_r14 = np.zeros(n_raw, dtype=np.float64)
    rv_r08 = np.zeros(n_raw, dtype=np.float64)
    gk_5d = np.zeros(n_raw, dtype=np.float64)
    gk_22d = np.zeros(n_raw, dtype=np.float64)
    pk_5d = np.zeros(n_raw, dtype=np.float64)
    pk_22d = np.zeros(n_raw, dtype=np.float64)

    sym_arr = np.asarray(raw_syms, dtype=object)
    date_arr = np.asarray(raw_dates, dtype=object)
    for sym in CORE_SYMBOLS:
        idx = np.flatnonzero(sym_arr == sym)
        if idx.size == 0:
            continue
        order = np.argsort(date_arr[idx])
        s_idx = idx[order]
        gk_s = gk_log_vol[s_idx]
        pk_s = pk_log_vol[s_idx]
        rv_s = log_rv_1d[s_idx]
        gk_r14[s_idx] = _causal_weighted_lag_avg(gk_s, w_rough)
        gk_r08[s_idx] = _causal_weighted_lag_avg(gk_s, w_med)
        pk_r14[s_idx] = _causal_weighted_lag_avg(pk_s, w_rough)
        rv_r14[s_idx] = _causal_weighted_lag_avg(rv_s, w_rough)
        rv_r08[s_idx] = _causal_weighted_lag_avg(rv_s, w_med)
        gk_5d[s_idx] = _causal_rolling_mean(gk_s, 5)
        gk_22d[s_idx] = _causal_rolling_mean(gk_s, 22)
        pk_5d[s_idx] = _causal_rolling_mean(pk_s, 5)
        pk_22d[s_idx] = _causal_rolling_mean(pk_s, 22)

    xs_med_lrv5 = np.zeros(n_raw, dtype=np.float64)
    xs_med_gk5 = np.zeros(n_raw, dtype=np.float64)
    date_buckets: dict[str, list[int]] = {}
    for i, d_str in enumerate(raw_dates):
        date_buckets.setdefault(d_str, []).append(i)
    for idxs in date_buckets.values():
        ia = np.asarray(idxs, dtype=np.int64)
        xs_med_lrv5[ia] = float(np.nanmedian(log_rv_5d[ia]))
        xs_med_gk5[ia] = float(np.nanmedian(gk_5d[ia]))

    # Drop non-finite targets and the 5 exact-zero rv_next_5d flat-bar anomalies
    valid_mask = np.isfinite(y_all) & np.isfinite(rv_next) & (rv_next > 1e-4)
    n_dropped_zero = int(np.sum(np.isfinite(rv_next) & (rv_next <= 1e-4)))
    keep_idx = np.flatnonzero(valid_mask)
    sort_keys = [(raw_dates[int(i)], raw_syms[int(i)]) for i in keep_idx]
    keep_order = sorted(range(len(keep_idx)), key=lambda k: sort_keys[k])
    sel = keep_idx[np.asarray(keep_order, dtype=np.int64)]

    dates_k = [raw_dates[int(i)] for i in sel]
    syms_k = [raw_syms[int(i)] for i in sel]
    sym_idx_k = np.asarray([sym_to_i[s] for s in syms_k], dtype=np.int64)
    n_k = len(dates_k)
    n_sym = len(CORE_SYMBOLS)

    sym_oh = np.zeros((n_k, n_sym), dtype=np.float64)
    sym_oh[np.arange(n_k), sym_idx_k] = 1.0
    oh_names = [f"sym_{s}" for s in CORE_SYMBOLS]

    # B0: Fair classic HAR-RV (floored at -5.0 against zero-volume log(1e-8) artifacts) + intercepts
    x_b0 = np.hstack([np.column_stack([log_rv_1d[sel], log_rv_5d[sel], log_rv_22d[sel]]), sym_oh])
    b0_names = ["log_rv_1d", "log_rv_5d", "log_rv_22d", *oh_names]

    # T1: Rough-HAR power-law kernels + range microstructure + leverage + jump
    t1_core = np.column_stack(
        [
            log_rv_1d[sel],
            log_rv_5d[sel],
            log_rv_22d[sel],
            gk_log_vol[sel],
            gk_5d[sel],
            gk_22d[sel],
            pk_log_vol[sel],
            pk_5d[sel],
            pk_22d[sel],
            gk_r14[sel],
            gk_r08[sel],
            pk_r14[sel],
            rv_r14[sel],
            rv_r08[sel],
            downside_r[sel],
            ds5_log[sel],
            ds22_log[sel],
            jump5_log[sel],
            vol_shock20[sel],
            rv5_rv22[sel],
        ]
    )
    t1_core_names = [
        "log_rv_1d",
        "log_rv_5d",
        "log_rv_22d",
        "gk_log_vol_1d",
        "gk_log_vol_5d",
        "gk_log_vol_22d",
        "pk_log_vol_1d",
        "pk_log_vol_5d",
        "pk_log_vol_22d",
        "gk_rough_a1.4",
        "gk_rough_a0.8",
        "pk_rough_a1.4",
        "rv_rough_a1.4",
        "rv_rough_a0.8",
        "downside_r",
        "ds5_log",
        "ds22_log",
        "jump5_log",
        "vol_shock_20d",
        "rv5_rv22_ratio",
    ]
    # Center gk_5d strictly on DEV dates when forming interactions (zero look-ahead)
    gk5_sel = gk_5d[sel]
    x_t1 = np.hstack([t1_core, sym_oh, sym_oh * gk5_sel[:, None]])
    t1_names = [*t1_core_names, *oh_names, *[f"gk5_x_{s}" for s in CORE_SYMBOLS]]

    # T2: Clean stationary IV surface + cross-asset vol spillover (validated in DEV ablation)
    log_vix = np.log(np.maximum(vix[sel], 1.0))
    log_vvix = np.log(np.maximum(vvix[sel], 1.0))
    log_ovx = np.log(np.maximum(ovx[sel], 1.0))
    iv_core = np.column_stack(
        [
            log_vix,
            vix_slope[sel],
            log_vvix,
            log_ovx,
            xs_med_gk5[sel],
            xs_med_lrv5[sel],
        ]
    )
    iv_core_names = [
        "log_vix",
        "vix_term_slope",
        "log_vvix",
        "log_ovx",
        "xs_med_gk5",
        "xs_med_lrv5",
    ]
    x_t2 = np.hstack([x_t1, iv_core])
    t2_names = [*t1_names, *iv_core_names]

    x_b0 = np.nan_to_num(x_b0, nan=0.0, posinf=0.0, neginf=0.0)
    x_t1 = np.nan_to_num(x_t1, nan=0.0, posinf=0.0, neginf=0.0)
    x_t2 = np.nan_to_num(x_t2, nan=0.0, posinf=0.0, neginf=0.0)

    return VolPanel(
        dates=dates_k,
        symbols=syms_k,
        sym_idx=sym_idx_k,
        y_true=y_all[sel],
        x_b0=x_b0,
        x_t1=x_t1,
        x_t2=x_t2,
        b0_names=b0_names,
        t1_names=t1_names,
        t2_names=t2_names,
        n_dropped_zero_rv=n_dropped_zero,
    )


def _center_gk5_interactions(
    x_mat: FloatArray,
    sym_slice: slice,
    gk5_col_idx: int,
    ref_train_idx: NDArray[np.int64],
    inter_start_col: int,
) -> FloatArray:
    """Re-center sym_oh * gk5 interactions using reference training fold mean ONLY."""
    out = x_mat.copy()
    mu = float(np.mean(x_mat[ref_train_idx, gk5_col_idx]))
    sym_oh = x_mat[:, sym_slice]
    gk5_c = x_mat[:, gk5_col_idx] - mu
    n_sym = sym_oh.shape[1]
    out[:, inter_start_col : inter_start_col + n_sym] = sym_oh * gk5_c[:, None]
    return out


def _fit_ridge_prior(
    x_tr: FloatArray,
    y_tr: FloatArray,
    *,
    alpha: float,
) -> tuple[StandardScaler, FloatArray, FloatArray]:
    """Fit standardized Ridge prior returning (scaler, theta0_with_intercept, P0)."""
    scaler = StandardScaler()
    xs = scaler.fit_transform(x_tr)
    reg = Ridge(alpha=alpha, fit_intercept=True)
    reg.fit(xs, y_tr)
    n_p = x_tr.shape[1] + 1
    theta0 = np.empty(n_p, dtype=np.float64)
    theta0[0] = float(reg.intercept_)
    theta0[1:] = np.asarray(reg.coef_, dtype=np.float64)
    x_aug = np.hstack([np.ones((xs.shape[0], 1), dtype=np.float64), xs])
    resid = y_tr - (x_aug @ theta0)
    sig2 = max(1e-4, float(np.var(resid)))
    gram = x_aug.T @ x_aug + float(alpha) * np.eye(n_p, dtype=np.float64)
    gram[0, 0] = max(1.0, float(xs.shape[0]))
    p0 = sig2 * np.linalg.inv(gram)
    return scaler, theta0, p0


def online_rls_predict_update(
    x_aug: FloatArray,
    y_obs: FloatArray,
    dates: list[str] | NDArray[Any],
    *,
    theta0: FloatArray,
    p0: FloatArray,
    lam: float = 0.992,
    label_lag: int = LABEL_LAG_TRADING_DAYS,
    prior_blend: float = 0.0,
    max_p_diag: float = 0.25,
    huber_k: float | None = None,
    init_sigma: float = 0.30,
    sigma_window: int = 60,
) -> FloatArray:
    """Strictly causal date-grouped online Recursive Least Squares (RLS) with forgetting.

    Guarantees EXACT ``label_lag`` mutation invariance:
        On unique sorted trading date index ``d_i``, predictions for ALL rows on
        date ``d_i`` are produced BEFORE updating ``(theta, P)`` — and the update
        ONLY reveals observations from date index ``d_i - label_lag`` (strictly
        ``>= label_lag`` trading days earlier). Mutating ``y_obs`` on any date
        ``>= d_i - (label_lag - 1)`` produces ``0.0`` change in predictions on ``d_i``.

    When ``huber_k`` is set (e.g. ``3.0`` in T4), residuals are clipped to
    ``[-huber_k * sigma_t, +huber_k * sigma_t]`` using causal rolling revealed
    residual scale ``sigma_t`` (updated strictly at ``label_lag``).
    """
    n_rows = x_aug.shape[0]
    preds = np.full(n_rows, np.nan, dtype=np.float64)
    if n_rows == 0:
        return preds

    theta = np.asarray(theta0, dtype=np.float64).copy()
    p_mat = np.asarray(p0, dtype=np.float64).copy()
    t_anchor = np.asarray(theta0, dtype=np.float64)
    lam_f = float(np.clip(lam, 0.90, 0.9999))
    inv_lam = 1.0 / lam_f
    lag = max(1, int(label_lag))
    err_hist: list[float] = []
    sig_floor = 0.05

    date_groups: list[NDArray[np.int64]] = []
    cur_list: list[int] = [0]
    cur_d = str(dates[0])[:10]
    for i in range(1, n_rows):
        d_s = str(dates[i])[:10]
        if d_s != cur_d:
            date_groups.append(np.asarray(cur_list, dtype=np.int64))
            cur_list = [i]
            cur_d = d_s
        else:
            cur_list.append(i)
    date_groups.append(np.asarray(cur_list, dtype=np.int64))

    revealed_group = -1
    for g_i, g_rows in enumerate(date_groups):
        while revealed_group + 1 <= g_i - lag:
            revealed_group += 1
            r_rows = date_groups[revealed_group]
            p_mat = p_mat * inv_lam
            diag = np.diag(p_mat)
            max_d = float(np.max(diag))
            if max_d > max_p_diag:
                p_mat = p_mat * (max_p_diag / max_d)

            for r_i in r_rows:
                y_r = float(y_obs[r_i])
                if not math.isfinite(y_r):
                    continue
                x_r = x_aug[r_i]
                px = p_mat @ x_r
                denom = 1.0 + float(np.dot(x_r, px))
                if denom <= 1e-12:
                    continue
                k_gain = px / denom
                err_raw = y_r - float(np.dot(x_r, theta))
                if huber_k is not None:
                    if len(err_hist) >= 10:
                        tail = np.asarray(err_hist[-sigma_window:], dtype=np.float64)
                        sig_t = float(max(sig_floor, np.median(np.abs(tail)) * 1.4826))
                    else:
                        sig_t = max(sig_floor, float(init_sigma))
                    clip_lim = float(huber_k) * sig_t
                    err_upd = float(np.clip(err_raw, -clip_lim, clip_lim))
                    err_hist.append(err_raw)
                else:
                    err_upd = err_raw
                theta = theta + k_gain * err_upd
                p_mat = p_mat - np.outer(k_gain, px)
            p_mat = 0.5 * (p_mat + p_mat.T)
            if prior_blend > 0.0:
                theta = (1.0 - prior_blend) * theta + prior_blend * t_anchor

        preds[g_rows] = x_aug[g_rows] @ theta

    return preds


def _symbol_t4_feature_cols(t2_names: list[str], symbol: str) -> list[int]:
    """Select per-symbol T4 features: Rough-HAR + range + leverage + jump + xs_med + own IV."""
    base_names = {
        "log_rv_1d",
        "log_rv_5d",
        "log_rv_22d",
        "gk_log_vol_1d",
        "gk_log_vol_5d",
        "gk_log_vol_22d",
        "pk_log_vol_1d",
        "pk_log_vol_5d",
        "pk_log_vol_22d",
        "gk_rough_a1.4",
        "gk_rough_a0.8",
        "pk_rough_a1.4",
        "rv_rough_a1.4",
        "rv_rough_a0.8",
        "downside_r",
        "ds5_log",
        "ds22_log",
        "jump5_log",
        "vol_shock_20d",
        "rv5_rv22_ratio",
        "log_vix",
        "vix_term_slope",
        "log_vvix",
        "xs_med_gk5",
        "xs_med_lrv5",
    }
    if symbol in ENERGY_SYMBOLS:
        base_names.add("log_ovx")
    return [i for i, nm in enumerate(t2_names) if nm in base_names]


def _run_per_symbol_t4_huber_rls(
    panel: VolPanel,
    tr_idx: NDArray[np.int64],
    ev_idx: NDArray[np.int64],
    *,
    alpha_sym: float = 150.0,
    lam: float = 0.992,
    huber_k: float = 3.0,
    label_lag: int = LABEL_LAG_TRADING_DAYS,
    max_p_diag: float = 0.25,
) -> FloatArray:
    """Independent per-symbol Bayesian-anchored Online Huber-RLS (label_lag=5)."""
    preds_ev = np.full(ev_idx.size, np.nan, dtype=np.float64)
    if ev_idx.size == 0:
        return preds_ev

    for s_i, sym in enumerate(CORE_SYMBOLS):
        col_idx = _symbol_t4_feature_cols(panel.t2_names, sym)
        tr_s = tr_idx[panel.sym_idx[tr_idx] == s_i]
        ev_pos = np.flatnonzero(panel.sym_idx[ev_idx] == s_i)
        if ev_pos.size == 0:
            continue
        ev_s = ev_idx[ev_pos]

        # Graceful Bayesian fallback to pooled DEV prior for newly launched ETFs (e.g. early BDRY)
        if tr_s.size >= 80:
            x_prior = panel.x_t2[tr_s][:, col_idx]
            y_prior = panel.y_true[tr_s]
            a_use = alpha_sym
        else:
            x_prior = panel.x_t2[tr_idx][:, col_idx]
            y_prior = panel.y_true[tr_idx]
            a_use = alpha_sym * 3.0

        sc, th0, p0 = _fit_ridge_prior(x_prior, y_prior, alpha=a_use)
        resid_prior = y_prior - (
            np.hstack([np.ones((x_prior.shape[0], 1), dtype=np.float64), sc.transform(x_prior)])
            @ th0
        )
        init_sig = float(max(0.05, np.median(np.abs(resid_prior)) * 1.4826))

        x_ev_s = sc.transform(panel.x_t2[ev_s][:, col_idx])
        x_ev_aug = np.hstack([np.ones((ev_s.size, 1), dtype=np.float64), x_ev_s])
        ev_dates = [panel.dates[int(i)] for i in ev_s]
        preds_ev[ev_pos] = online_rls_predict_update(
            x_ev_aug,
            panel.y_true[ev_s],
            ev_dates,
            theta0=th0,
            p0=p0,
            lam=lam,
            label_lag=label_lag,
            max_p_diag=max_p_diag,
            huber_k=huber_k,
            init_sigma=init_sig,
        )
    return preds_ev


def _qlike_loss(y_true: FloatArray, y_pred: FloatArray) -> FloatArray:
    """Patton (2011) QLIKE loss for variance forecast v_hat=exp(2*y_pred) vs v=exp(2*y_true)."""
    diff = np.clip(2.0 * (y_true - y_pred), -20.0, 20.0)
    return np.exp(diff) - diff - 1.0


def _paired_block_bootstrap_auc(
    y_true: FloatArray,
    score_m: FloatArray,
    score_b: FloatArray,
    dates: list[str],
    *,
    q90_threshold: float,
    block_days: int = 10,
    n_boot: int = 1000,
    seed: int = 42,
) -> dict[str, float]:
    """Top-decile jump ROC-AUC and paired calendar-date block-bootstrap delta p-value."""
    y_bin = (y_true >= q90_threshold).astype(np.int64)
    if int(np.sum(y_bin)) < 5 or int(np.sum(1 - y_bin)) < 5:
        return {"auc_model": 0.5, "auc_bench": 0.5, "delta_auc": 0.0, "p_one_sided": 1.0}

    auc_m = float(roc_auc_score(y_bin, score_m))
    auc_b = float(roc_auc_score(y_bin, score_b))
    delta_obs = auc_m - auc_b

    uniq_dates = sorted(set(dates))
    d_to_rows: dict[str, list[int]] = {d: [] for d in uniq_dates}
    for i, d in enumerate(dates):
        d_to_rows[d].append(i)
    n_d = len(uniq_dates)
    if n_d < block_days + 2:
        return {"auc_model": auc_m, "auc_bench": auc_b, "delta_auc": delta_obs, "p_one_sided": 1.0}

    n_blocks = math.ceil(float(n_d) / float(block_days))
    rng = np.random.default_rng(seed)
    deltas = np.empty(n_boot, dtype=np.float64)
    valid_b = 0
    for _ in range(n_boot):
        starts = rng.integers(0, n_d - block_days + 1, size=n_blocks)
        idx_list: list[int] = []
        for st in starts:
            for off in range(block_days):
                idx_list.extend(d_to_rows[uniq_dates[int(st) + off]])
        ia = np.asarray(idx_list, dtype=np.int64)
        yb = y_bin[ia]
        s_pos = int(np.sum(yb))
        if s_pos < 3 or s_pos > ia.size - 3:
            continue
        deltas[valid_b] = float(roc_auc_score(yb, score_m[ia]) - roc_auc_score(yb, score_b[ia]))
        valid_b += 1

    if valid_b < 50:
        return {"auc_model": auc_m, "auc_bench": auc_b, "delta_auc": delta_obs, "p_one_sided": 1.0}
    return {
        "auc_model": auc_m,
        "auc_bench": auc_b,
        "delta_auc": delta_obs,
        "p_one_sided": float(np.mean(deltas[:valid_b] <= 0.0)),
    }


def _eval_vol_tier(
    y_true: FloatArray,
    y_pred: FloatArray,
    y_b0: FloatArray,
    dates: list[str],
    *,
    q90_threshold: float,
    aci_coverage: float | None = None,
    aci_median_width_ratio: float | None = None,
) -> dict[str, Any]:
    """Standardized Engine D metrics: R2_OOS, delta R2, QLIKE, panel_dm, Jump AUC + bootstrap."""
    sse = float(np.sum((y_true - y_pred) ** 2))
    sst = float(np.sum((y_true - float(np.mean(y_true))) ** 2))
    r2 = 1.0 - sse / max(sst, 1e-12)
    sse_b = float(np.sum((y_true - y_b0) ** 2))
    r2_b = 1.0 - sse_b / max(sst, 1e-12)

    ql_m = _qlike_loss(y_true, y_pred)
    ql_b = _qlike_loss(y_true, y_b0)
    dm14 = panel_dm(ql_m, ql_b, dates, hac_lag=14)
    dm21 = panel_dm(ql_m, ql_b, dates, hac_lag=21)

    auc_stats = _paired_block_bootstrap_auc(
        y_true,
        y_pred,
        y_b0,
        dates,
        q90_threshold=q90_threshold,
        block_days=10,
        n_boot=1000,
        seed=42,
    )

    out: dict[str, Any] = {
        "n_obs": int(y_true.size),
        "r2_oos": float(r2),
        "delta_r2_oos": float(r2 - r2_b),
        "rmse": float(math.sqrt(sse / max(1, y_true.size))),
        "qlike": float(np.mean(ql_m)),
        "qlike_b0": float(np.mean(ql_b)),
        "delta_qlike": float(np.mean(ql_m) - np.mean(ql_b)),
        "dm_qlike_lag14_stat": dm14["dm_stat"],
        "dm_qlike_lag14_p": dm14["p_one_sided"],
        "dm_qlike_lag21_stat": dm21["dm_stat"],
        "dm_qlike_lag21_p": dm21["p_one_sided"],
        "jump_q90_threshold": float(q90_threshold),
        "jump_roc_auc": auc_stats["auc_model"],
        "delta_jump_auc": auc_stats["delta_auc"],
        "jump_auc_boot_p": auc_stats["p_one_sided"],
    }
    if aci_coverage is not None:
        out["aci_coverage"] = float(aci_coverage)
    if aci_median_width_ratio is not None:
        out["aci_median_width_ratio"] = float(aci_median_width_ratio)
    return out


def _compute_per_symbol_aci(
    panel: VolPanel,
    cal_mask: NDArray[np.bool_],
    eval_mask: NDArray[np.bool_],
    y_pred_cal_full: FloatArray,
    y_pred_eval_full: FloatArray,
) -> dict[str, Any]:
    """Run causal_vol_scaled_aci per symbol and compute strictly causal width ratios."""
    eval_idx = np.flatnonzero(eval_mask)
    n_ev = int(eval_idx.size)
    low_out = np.full(n_ev, np.nan, dtype=np.float64)
    high_out = np.full(n_ev, np.nan, dtype=np.float64)
    width_out = np.full(n_ev, np.nan, dtype=np.float64)
    ratio_sym_out = np.full(n_ev, np.nan, dtype=np.float64)
    g2e = {int(g): k for k, g in enumerate(eval_idx)}

    for s_i in range(len(CORE_SYMBOLS)):
        c_idx = np.flatnonzero(cal_mask & (panel.sym_idx == s_i) & np.isfinite(y_pred_cal_full))
        e_idx = np.flatnonzero(eval_mask & (panel.sym_idx == s_i) & np.isfinite(y_pred_eval_full))
        if e_idx.size == 0:
            continue
        aci = causal_vol_scaled_aci(
            panel.y_true[c_idx],
            y_pred_cal_full[c_idx],
            panel.y_true[e_idx],
            y_pred_eval_full[e_idx],
            alpha=0.20,
            gamma=0.05,
            vol_window=20,
            label_lag=LABEL_LAG_TRADING_DAYS,
        )
        w_e = aci["width"]
        rmed = _causal_rolling_median(w_e, window=252)
        ratio = np.where(np.isfinite(rmed) & (rmed > 1e-8), w_e / rmed, 1.0)
        for k, g in enumerate(e_idx):
            pos = g2e[int(g)]
            low_out[pos] = aci["low"][k]
            high_out[pos] = aci["high"][k]
            width_out[pos] = w_e[k]
            ratio_sym_out[pos] = ratio[k]

    dates_ev = [panel.dates[int(g)] for g in eval_idx]
    date_buckets: dict[str, list[int]] = {}
    for k, d in enumerate(dates_ev):
        date_buckets.setdefault(d, []).append(k)
    ratio_mkt_out = np.full(n_ev, 1.0, dtype=np.float64)
    for idxs in date_buckets.values():
        ia = np.asarray(idxs, dtype=np.int64)
        vals = ratio_sym_out[ia]
        vals = vals[np.isfinite(vals)]
        if vals.size > 0:
            ratio_mkt_out[ia] = float(np.median(vals))

    y_ev = panel.y_true[eval_idx]
    cov_ok = np.isfinite(low_out) & np.isfinite(high_out) & np.isfinite(y_ev)
    inside = (y_ev[cov_ok] >= low_out[cov_ok]) & (y_ev[cov_ok] <= high_out[cov_ok])
    coverage = float(np.mean(inside))
    med_ratio = float(np.median(ratio_sym_out[cov_ok]))
    return {
        "eval_idx": eval_idx,
        "low": low_out,
        "high": high_out,
        "width": width_out,
        "ratio_sym": ratio_sym_out,
        "ratio_mkt": ratio_mkt_out,
        "coverage": coverage,
        "median_width_ratio": med_ratio,
        "p90_width_ratio": float(np.percentile(ratio_sym_out[cov_ok], 90.0)),
    }


def _check_gate(metrics: dict[str, Any], *, require_aci: bool) -> bool:
    base = (
        float(metrics["delta_r2_oos"]) >= GATE_DELTA_R2
        and float(metrics["dm_qlike_lag14_p"]) < GATE_QLIKE_PVAL
        and float(metrics["dm_qlike_lag21_p"]) < GATE_QLIKE_PVAL
        and float(metrics["jump_roc_auc"]) >= GATE_JUMP_AUC
        and float(metrics["jump_auc_boot_p"]) < GATE_QLIKE_PVAL
    )
    if not require_aci:
        return base
    cov = float(metrics.get("aci_coverage", 0.0))
    wr = float(metrics.get("aci_median_width_ratio", 99.0))
    return (
        base and (GATE_ACI_COV_LOW <= cov <= GATE_ACI_COV_HIGH) and (wr <= GATE_ACI_WIDTH_RATIO_MAX)
    )


def run_engine_d(
    *,
    split: str = "DEV_VAL_ESCALATION",
    parquet_path: Path = MACRO_PARQUET_PATH,
    export_aci_path: Path | None = ACI_EXPORT_PARQUET_PATH,
) -> dict[str, Any]:
    """Run Engine D on DEV + VAL (or single-shot SEALED_TEST_2025_2026)."""
    panel = _load_vol_panel(split=split, parquet_path=parquet_path)
    dates_arr = np.asarray(panel.dates, dtype=object)

    dev_cutoff = (DEV_END_DATE - timedelta(days=RIGHT_CENSOR_CALENDAR_DAYS)).isoformat()
    val_cutoff = (VAL_END_DATE - timedelta(days=RIGHT_CENSOR_CALENDAR_DAYS)).isoformat()
    sealed_cutoff = (SEALED_END_DATE - timedelta(days=RIGHT_CENSOR_CALENDAR_DAYS)).isoformat()

    dev_mask = (dates_arr >= DEV_START_DATE.isoformat()) & (dates_arr <= dev_cutoff)
    val_mask = (dates_arr >= VAL_START_DATE.isoformat()) & (dates_arr <= val_cutoff)
    sealed_mask = (dates_arr >= SEALED_START_DATE.isoformat()) & (dates_arr <= sealed_cutoff)

    n_all = panel.y_true.size
    cv_splits = purged_date_splits(
        [panel.dates[int(i)] for i in np.flatnonzero(dev_mask)],
        n_splits=N_CV_SPLITS,
        horizon_days=HORIZON_DAYS,
        embargo_days=EMBARGO_DAYS,
        expanding=True,
    )
    dev_idx = np.flatnonzero(dev_mask)

    lam_grid = (0.990, 0.992, 0.994, 0.996)
    alpha_b0 = 10.0
    alpha_t1 = 300.0
    alpha_t2 = 300.0

    # --- 1. DEV Purged Walk-Forward CV ---
    oof_b0 = np.full(n_all, np.nan, dtype=np.float64)
    oof_t1 = np.full(n_all, np.nan, dtype=np.float64)
    oof_t2 = np.full(n_all, np.nan, dtype=np.float64)
    oof_t4 = np.full(n_all, np.nan, dtype=np.float64)
    oof_t3_by_lam: dict[float, FloatArray] = {
        lam: np.full(n_all, np.nan, dtype=np.float64) for lam in lam_grid
    }
    oof_eval_mask = np.zeros(n_all, dtype=bool)
    sym_slice = slice(20, 31)
    t4_lam = 0.992
    t4_huber_k = 3.0
    t4_alpha_sym = 150.0

    for tr_loc, va_loc in cv_splits:
        tr_g = dev_idx[tr_loc]
        va_g = dev_idx[va_loc]
        oof_eval_mask[va_g] = True

        # B0: Fair HAR-RV
        sc0 = StandardScaler()
        reg0 = Ridge(alpha=alpha_b0)
        reg0.fit(sc0.fit_transform(panel.x_b0[tr_g]), panel.y_true[tr_g])
        oof_b0[va_g] = reg0.predict(sc0.transform(panel.x_b0[va_g]))

        # Fold-centered gk5 interactions (strictly zero leakage)
        x1_f = _center_gk5_interactions(panel.x_t1, sym_slice, 4, tr_g, 31)
        x2_f = _center_gk5_interactions(panel.x_t2, sym_slice, 4, tr_g, 31)

        # T1: Rough-HAR
        sc1 = StandardScaler()
        reg1 = Ridge(alpha=alpha_t1)
        reg1.fit(sc1.fit_transform(x1_f[tr_g]), panel.y_true[tr_g])
        oof_t1[va_g] = reg1.predict(sc1.transform(x1_f[va_g]))

        # T2: T1 + Clean IV Surface + Cross-Asset Spillover
        sc2, theta0, p0 = _fit_ridge_prior(x2_f[tr_g], panel.y_true[tr_g], alpha=alpha_t2)
        x2_va_s = sc2.transform(x2_f[va_g])
        x2_va_aug = np.hstack([np.ones((va_g.size, 1), dtype=np.float64), x2_va_s])
        oof_t2[va_g] = x2_va_aug @ theta0

        # T3: Pooled Online RLS with exponential forgetting strictly at label_lag = 5
        va_dates = [panel.dates[int(i)] for i in va_g]
        for lam in lam_grid:
            oof_t3_by_lam[lam][va_g] = online_rls_predict_update(
                x2_va_aug,
                panel.y_true[va_g],
                va_dates,
                theta0=theta0,
                p0=p0,
                lam=lam,
                label_lag=LABEL_LAG_TRADING_DAYS,
                prior_blend=0.0,
                max_p_diag=0.25,
            )

        # T4: Independent Per-Symbol Bayesian-Anchored Online Huber-RLS (label_lag = 5)
        oof_t4[va_g] = _run_per_symbol_t4_huber_rls(
            panel,
            tr_g,
            va_g,
            alpha_sym=t4_alpha_sym,
            lam=t4_lam,
            huber_k=t4_huber_k,
            label_lag=LABEL_LAG_TRADING_DAYS,
            max_p_diag=0.25,
        )

    best_lam = min(
        lam_grid,
        key=lambda lam: float(
            np.mean((panel.y_true[oof_eval_mask] - oof_t3_by_lam[lam][oof_eval_mask]) ** 2)
        ),
    )
    oof_t3 = oof_t3_by_lam[best_lam]

    dev_oof_idx = np.flatnonzero(oof_eval_mask)
    dev_dates_oof = [panel.dates[int(i)] for i in dev_oof_idx]
    dev_q90_global = float(np.percentile(panel.y_true[dev_idx], 90.0))

    uniq_dev_oof_d = sorted(set(dev_dates_oof))
    aci_cal_cut = uniq_dev_oof_d[max(20, len(uniq_dev_oof_d) // 5)]
    dev_aci_cal = oof_eval_mask & (dates_arr < aci_cal_cut)
    dev_aci_ev = oof_eval_mask & (dates_arr >= aci_cal_cut)
    aci_dev_t3 = _compute_per_symbol_aci(panel, dev_aci_cal, dev_aci_ev, oof_t3, oof_t3)
    aci_dev_t4 = _compute_per_symbol_aci(panel, dev_aci_cal, dev_aci_ev, oof_t4, oof_t4)

    # Fit full-DEV priors for VAL (and SEALED)
    x1_dev = _center_gk5_interactions(panel.x_t1, sym_slice, 4, dev_idx, 31)
    x2_dev = _center_gk5_interactions(panel.x_t2, sym_slice, 4, dev_idx, 31)

    sc0_f = StandardScaler()
    reg0_f = Ridge(alpha=alpha_b0)
    reg0_f.fit(sc0_f.fit_transform(panel.x_b0[dev_idx]), panel.y_true[dev_idx])

    sc1_f = StandardScaler()
    reg1_f = Ridge(alpha=alpha_t1)
    reg1_f.fit(sc1_f.fit_transform(x1_dev[dev_idx]), panel.y_true[dev_idx])

    sc2_f, theta0_f, p0_f = _fit_ridge_prior(x2_dev[dev_idx], panel.y_true[dev_idx], alpha=alpha_t2)

    spec_payload = {
        "engine": ENGINE_NAME,
        "version": "v6.2",
        "symbols": list(CORE_SYMBOLS),
        "log_rv_floor": LOG_RV_FLOOR,
        "b0": "har_rv_1d_5d_22d_floor_neg5_ridge_a10",
        "t1": "rough_har_a1.4_a0.8_w44_gk_park_ds_jump_centered_gk5_ridge_a300",
        "t2": "t1_plus_clean_iv_vix_slope_vvix_ovx_xs_med_gk5_lrv5_ridge_a300",
        "t3": "online_rls_date_grouped_lag5_plus_vol_scaled_aci",
        "t4": "per_symbol_bayesian_rls_lam0.992_huber3.0_lag5_own_iv_plus_aci",
        "lambda_rls_grid": list(lam_grid),
        "lambda_rls_selected_on_dev": best_lam,
        "t4_lambda_rls": t4_lam,
        "t4_huber_k": t4_huber_k,
        "t4_alpha_sym": t4_alpha_sym,
        "label_lag_trading_days": LABEL_LAG_TRADING_DAYS,
        "aci_alpha": 0.20,
        "aci_gamma": 0.05,
        "aci_vol_window": 20,
        "dev_range": [DEV_START_DATE.isoformat(), DEV_END_DATE.isoformat()],
        "val_range": [VAL_START_DATE.isoformat(), VAL_END_DATE.isoformat()],
    }
    hypothesis_hash = compute_hypothesis_hash(spec_payload)

    if split == "SEALED_TEST_2025_2026":
        val_plus_sealed = val_mask | sealed_mask
        vs_idx = np.flatnonzero(val_plus_sealed)
        vs_dates = [panel.dates[int(i)] for i in vs_idx]
        x2_vs_s = sc2_f.transform(x2_dev[vs_idx])
        x2_vs_aug = np.hstack([np.ones((vs_idx.size, 1), dtype=np.float64), x2_vs_s])
        p_t3_vs = np.full(n_all, np.nan, dtype=np.float64)
        p_t3_vs[vs_idx] = online_rls_predict_update(
            x2_vs_aug,
            panel.y_true[vs_idx],
            vs_dates,
            theta0=theta0_f,
            p0=p0_f,
            lam=best_lam,
            label_lag=LABEL_LAG_TRADING_DAYS,
            max_p_diag=0.25,
        )
        p_t4_vs = np.full(n_all, np.nan, dtype=np.float64)
        p_t4_vs[vs_idx] = _run_per_symbol_t4_huber_rls(
            panel,
            dev_idx,
            vs_idx,
            alpha_sym=t4_alpha_sym,
            lam=t4_lam,
            huber_k=t4_huber_k,
            label_lag=LABEL_LAG_TRADING_DAYS,
            max_p_diag=0.25,
        )
        p_b0_s = reg0_f.predict(sc0_f.transform(panel.x_b0[sealed_mask]))
        p_t1_s = reg1_f.predict(sc1_f.transform(x1_dev[sealed_mask]))
        p_t2_s = (
            np.hstack(
                [np.ones((int(np.sum(sealed_mask)), 1)), sc2_f.transform(x2_dev[sealed_mask])]
            )
            @ theta0_f
        )
        q90_dv = float(np.percentile(panel.y_true[dev_mask | val_mask], 90.0))
        aci_s_t3 = _compute_per_symbol_aci(
            panel, dev_mask | val_mask, sealed_mask, p_t3_vs, p_t3_vs
        )
        aci_s_t4 = _compute_per_symbol_aci(
            panel, dev_mask | val_mask, sealed_mask, p_t4_vs, p_t4_vs
        )
        s_idx = np.flatnonzero(sealed_mask)
        s_dates = [panel.dates[int(i)] for i in s_idx]
        ys = panel.y_true[s_idx]
        sealed_metrics = {
            "B0": _eval_vol_tier(ys, p_b0_s, p_b0_s, s_dates, q90_threshold=q90_dv),
            "T1": _eval_vol_tier(ys, p_t1_s, p_b0_s, s_dates, q90_threshold=q90_dv),
            "T2": _eval_vol_tier(ys, p_t2_s, p_b0_s, s_dates, q90_threshold=q90_dv),
            "T3": _eval_vol_tier(
                ys,
                p_t3_vs[s_idx],
                p_b0_s,
                s_dates,
                q90_threshold=q90_dv,
                aci_coverage=aci_s_t3["coverage"],
                aci_median_width_ratio=aci_s_t3["median_width_ratio"],
            ),
            "T4": _eval_vol_tier(
                ys,
                p_t4_vs[s_idx],
                p_b0_s,
                s_dates,
                q90_threshold=q90_dv,
                aci_coverage=aci_s_t4["coverage"],
                aci_median_width_ratio=aci_s_t4["median_width_ratio"],
            ),
        }
        if export_aci_path is not None:
            ex_idx = aci_s_t4["eval_idx"]
            tbl_s = pa.table(
                {
                    "date": pa.array([panel.dates[int(g)] for g in ex_idx], type=pa.string()),
                    "symbol": pa.array([panel.symbols[int(g)] for g in ex_idx], type=pa.string()),
                    "y_true": pa.array(panel.y_true[ex_idx], type=pa.float64()),
                    "y_pred_b0": pa.array(p_b0_s, type=pa.float64()),
                    "y_pred_t3": pa.array(p_t4_vs[ex_idx], type=pa.float64()),
                    "aci_low": pa.array(aci_s_t4["low"], type=pa.float64()),
                    "aci_high": pa.array(aci_s_t4["high"], type=pa.float64()),
                    "aci_width": pa.array(aci_s_t4["width"], type=pa.float64()),
                    "aci_width_ratio_symbol": pa.array(aci_s_t4["ratio_sym"], type=pa.float64()),
                    "aci_width_ratio_mkt": pa.array(aci_s_t4["ratio_mkt"], type=pa.float64()),
                }
            )
            export_aci_path.parent.mkdir(parents=True, exist_ok=True)
            pq.write_table(tbl_s, export_aci_path)
        return {
            "engine": ENGINE_NAME,
            "split": split,
            "hypothesis_hash": hypothesis_hash,
            "sealed_metrics": sealed_metrics,
        }

    # --- 2. VAL (2023-01-01 .. 2024-12-31) Locked Holdout ---
    val_idx = np.flatnonzero(val_mask)
    val_dates = [panel.dates[int(i)] for i in val_idx]
    val_b0 = reg0_f.predict(sc0_f.transform(panel.x_b0[val_idx]))
    val_t1 = reg1_f.predict(sc1_f.transform(x1_dev[val_idx]))
    x2_val_s = sc2_f.transform(x2_dev[val_idx])
    x2_val_aug = np.hstack([np.ones((val_idx.size, 1), dtype=np.float64), x2_val_s])
    val_t2 = x2_val_aug @ theta0_f
    val_t3 = online_rls_predict_update(
        x2_val_aug,
        panel.y_true[val_idx],
        val_dates,
        theta0=theta0_f,
        p0=p0_f,
        lam=best_lam,
        label_lag=LABEL_LAG_TRADING_DAYS,
        prior_blend=0.0,
        max_p_diag=0.25,
    )
    val_t4 = _run_per_symbol_t4_huber_rls(
        panel,
        dev_idx,
        val_idx,
        alpha_sym=t4_alpha_sym,
        lam=t4_lam,
        huber_k=t4_huber_k,
        label_lag=LABEL_LAG_TRADING_DAYS,
        max_p_diag=0.25,
    )

    full_pred_b0 = oof_b0.copy()
    full_pred_b0[val_idx] = val_b0
    full_pred_t3 = oof_t3.copy()
    full_pred_t3[val_idx] = val_t3
    full_pred_t4 = oof_t4.copy()
    full_pred_t4[val_idx] = val_t4

    aci_val_t3 = _compute_per_symbol_aci(panel, oof_eval_mask, val_mask, oof_t3, full_pred_t3)
    aci_val_t4 = _compute_per_symbol_aci(panel, oof_eval_mask, val_mask, oof_t4, full_pred_t4)

    dev_metrics = {
        "B0": _eval_vol_tier(
            panel.y_true[dev_oof_idx],
            oof_b0[dev_oof_idx],
            oof_b0[dev_oof_idx],
            dev_dates_oof,
            q90_threshold=dev_q90_global,
        ),
        "T1": _eval_vol_tier(
            panel.y_true[dev_oof_idx],
            oof_t1[dev_oof_idx],
            oof_b0[dev_oof_idx],
            dev_dates_oof,
            q90_threshold=dev_q90_global,
        ),
        "T2": _eval_vol_tier(
            panel.y_true[dev_oof_idx],
            oof_t2[dev_oof_idx],
            oof_b0[dev_oof_idx],
            dev_dates_oof,
            q90_threshold=dev_q90_global,
        ),
        "T3": _eval_vol_tier(
            panel.y_true[dev_oof_idx],
            oof_t3[dev_oof_idx],
            oof_b0[dev_oof_idx],
            dev_dates_oof,
            q90_threshold=dev_q90_global,
            aci_coverage=aci_dev_t3["coverage"],
            aci_median_width_ratio=aci_dev_t3["median_width_ratio"],
        ),
        "T4": _eval_vol_tier(
            panel.y_true[dev_oof_idx],
            oof_t4[dev_oof_idx],
            oof_b0[dev_oof_idx],
            dev_dates_oof,
            q90_threshold=dev_q90_global,
            aci_coverage=aci_dev_t4["coverage"],
            aci_median_width_ratio=aci_dev_t4["median_width_ratio"],
        ),
    }
    val_metrics = {
        "B0": _eval_vol_tier(
            panel.y_true[val_idx], val_b0, val_b0, val_dates, q90_threshold=dev_q90_global
        ),
        "T1": _eval_vol_tier(
            panel.y_true[val_idx], val_t1, val_b0, val_dates, q90_threshold=dev_q90_global
        ),
        "T2": _eval_vol_tier(
            panel.y_true[val_idx], val_t2, val_b0, val_dates, q90_threshold=dev_q90_global
        ),
        "T3": _eval_vol_tier(
            panel.y_true[val_idx],
            val_t3,
            val_b0,
            val_dates,
            q90_threshold=dev_q90_global,
            aci_coverage=aci_val_t3["coverage"],
            aci_median_width_ratio=aci_val_t3["median_width_ratio"],
        ),
        "T4": _eval_vol_tier(
            panel.y_true[val_idx],
            val_t4,
            val_b0,
            val_dates,
            q90_threshold=dev_q90_global,
            aci_coverage=aci_val_t4["coverage"],
            aci_median_width_ratio=aci_val_t4["median_width_ratio"],
        ),
    }
    for t in ("B0", "T1", "T2", "T3", "T4"):
        req_aci = t in ("T3", "T4")
        dev_metrics[t]["gate_pass"] = (
            _check_gate(dev_metrics[t], require_aci=req_aci) if t != "B0" else False
        )
        val_metrics[t]["gate_pass"] = (
            _check_gate(val_metrics[t], require_aci=req_aci) if t != "B0" else False
        )

    passing_both = [
        t
        for t in ("T4", "T3", "T2", "T1")
        if dev_metrics[t]["gate_pass"] and val_metrics[t]["gate_pass"]
    ]
    if passing_both:
        winning_tier = passing_both[0]
    else:
        winning_tier = max(
            ("T1", "T2", "T3", "T4"),
            key=lambda t: 0.5 * (dev_metrics[t]["r2_oos"] + val_metrics[t]["r2_oos"]),
        )

    # Export ACI parquet from the winning tier (T4 vs T3)
    if winning_tier == "T4":
        aci_dev_win, aci_val_win, full_win = aci_dev_t4, aci_val_t4, full_pred_t4
    else:
        aci_dev_win, aci_val_win, full_win = aci_dev_t3, aci_val_t3, full_pred_t3

    if export_aci_path is not None:
        export_idx = np.concatenate([aci_dev_win["eval_idx"], aci_val_win["eval_idx"]])
        low_cat = np.concatenate([aci_dev_win["low"], aci_val_win["low"]])
        high_cat = np.concatenate([aci_dev_win["high"], aci_val_win["high"]])
        width_cat = np.concatenate([aci_dev_win["width"], aci_val_win["width"]])
        rsym_cat = np.concatenate([aci_dev_win["ratio_sym"], aci_val_win["ratio_sym"]])
        rmkt_cat = np.concatenate([aci_dev_win["ratio_mkt"], aci_val_win["ratio_mkt"]])

        order = np.argsort([f"{panel.dates[int(g)]}|{panel.symbols[int(g)]}" for g in export_idx])
        ex_g = export_idx[order]
        tbl = pa.table(
            {
                "date": pa.array([panel.dates[int(g)] for g in ex_g], type=pa.string()),
                "symbol": pa.array([panel.symbols[int(g)] for g in ex_g], type=pa.string()),
                "y_true": pa.array(panel.y_true[ex_g], type=pa.float64()),
                "y_pred_b0": pa.array(full_pred_b0[ex_g], type=pa.float64()),
                "y_pred_t3": pa.array(full_win[ex_g], type=pa.float64()),
                "aci_low": pa.array(low_cat[order], type=pa.float64()),
                "aci_high": pa.array(high_cat[order], type=pa.float64()),
                "aci_width": pa.array(width_cat[order], type=pa.float64()),
                "aci_width_ratio_symbol": pa.array(rsym_cat[order], type=pa.float64()),
                "aci_width_ratio_mkt": pa.array(rmkt_cat[order], type=pa.float64()),
            }
        )
        export_aci_path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(tbl, export_aci_path)

    y_oof = panel.y_true[dev_oof_idx]
    sst_oof = max(1e-12, float(np.sum((y_oof - float(np.mean(y_oof))) ** 2)))
    dev_lam_table = {
        f"{lam:.3f}": {
            "r2_oos": float(1.0 - np.sum((y_oof - oof_t3_by_lam[lam][dev_oof_idx]) ** 2) / sst_oof),
            "qlike": float(np.mean(_qlike_loss(y_oof, oof_t3_by_lam[lam][dev_oof_idx]))),
        }
        for lam in lam_grid
    }

    return {
        "engine": ENGINE_NAME,
        "split": split,
        "hypothesis_hash": hypothesis_hash,
        "spec": spec_payload,
        "winning_tier": winning_tier,
        "passed_both_dev_val_gate": bool(passing_both),
        "n_cv_splits": len(cv_splits),
        "n_symbols": len(CORE_SYMBOLS),
        "n_dropped_zero_rv_rows": panel.n_dropped_zero_rv,
        "lambda_rls_selected_on_dev": best_lam,
        "lambda_rls_dev_grid": dev_lam_table,
        "aci_export_path": str(export_aci_path) if export_aci_path is not None else None,
        "aci_export_tier": winning_tier,
        "aci_export_rows": int(aci_dev_win["eval_idx"].size + aci_val_win["eval_idx"].size),
        "aci_dev_p90_width_ratio": aci_dev_win["p90_width_ratio"],
        "aci_val_p90_width_ratio": aci_val_win["p90_width_ratio"],
        "dev_metrics": dev_metrics,
        "val_metrics": val_metrics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Run Neton v6 TITAN Engine D (Rough-HAR + Online RLS + ACI)."
    )
    parser.add_argument("--split", default="DEV_VAL_ESCALATION")
    parser.add_argument("--out", type=Path, default=RESULTS_JSON_PATH)
    parser.add_argument("--aci-out", type=Path, default=ACI_EXPORT_PARQUET_PATH)
    args = parser.parse_args()

    res = run_engine_d(split=str(args.split), export_aci_path=args.aci_out)
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, indent=2), encoding="utf-8")

    print(f"=== Engine D ({res['engine']}) hash={res['hypothesis_hash']} ===")
    print(
        f"symbols={res['n_symbols']}, dropped_zero_rv={res['n_dropped_zero_rv_rows']}, "
        f"selected_lambda_rls={res['lambda_rls_selected_on_dev']}, "
        f"aci_export_rows={res['aci_export_rows']}"
    )
    print("DEV lambda_rls grid:", res["lambda_rls_dev_grid"])
    for label, key in (("DEV OOF (2010-2022)", "dev_metrics"), ("VAL (2023-2024)", "val_metrics")):
        print(f"\n--- {label} ---")
        print(
            f"{'Tier':4s} {'R2':>7s} {'dR2':>7s} {'QLIKE':>7s} {'DM14p':>10s} "
            f"{'DM21p':>10s} {'AUC':>7s} {'AUCp':>8s} {'ACICov':>7s} {'ACIRat':>7s} {'Gate':>5s}"
        )
        for t in ("B0", "T1", "T2", "T3", "T4"):
            m = res[key][t]
            ac = f"{m['aci_coverage']:.3f}" if "aci_coverage" in m else "-"
            ar = f"{m['aci_median_width_ratio']:.3f}" if "aci_median_width_ratio" in m else "-"
            print(
                f"{t:4s} {m['r2_oos']:7.4f} {m['delta_r2_oos']:+7.4f} "
                f"{m['qlike']:7.4f} {m['dm_qlike_lag14_p']:10.2e} {m['dm_qlike_lag21_p']:10.2e} "
                f"{m['jump_roc_auc']:7.4f} {m['jump_auc_boot_p']:8.4f} "
                f"{ac:>7s} {ar:>7s} {m['gate_pass']!s:>5s}"
            )
    print(
        f"\nWinning tier: {res['winning_tier']} "
        f"(passed_both_dev_val_gate={res['passed_both_dev_val_gate']})"
    )


if __name__ == "__main__":
    main()
