"""Neton v6 TITAN (Wave 2A): Institutional Macro, Volatility & Crisis-Alpha Sleeves (E1, E4, E5).

All features on row ``(date=t, symbol=s)`` come strictly from ``t-1`` (``prev_bar_date < t``).
Weights ``W[t, s]`` decided after ``t-1`` close earn ``sum_s W[t, s] * ret_close_t[t, s]``
and pay exact one-way transaction cost ``0.5 * rt_bps * 1e-4 * sum_s |W[t, s] - W[t-1, s]|``.

Key institutional engineering choices (designed strictly on DEV 2010-2022, zero VAL peeking):
- **Garleanu-Pedersen (2013) partial adjustment** on a weekly cadence (``rebal_k=5``) with small
  no-trade band so turnover stays low (~4-10x/yr) and ``SR(50 bps)`` stays close to ``SR(25 bps)``.
- **Slow causal EMA volatility** (``span=42d``) with a cost-aware vol floor so ultra-low-vol
  cash-proxies (e.g. ``SHY``) are not massively levered and churned against 25-50 bps RT costs.
- **Orthogonal economic baskets** minimizing overlap across ``E1`` (vol-surface dispersion),
  ``E4`` (63-ETF trend/XSMOM/parity/COT/ALFRED), and ``E5`` (macro crisis-alpha tail shield).

ZERO 2025-2026 ACCESS:
Whenever ``split`` is not ``"SEALED_TEST_2025_2026"`` or ``"STITCHED_OOF_2010_2026"``,
rows with ``date >= "2025-01-01"`` are pushed down at PyArrow read time AND guarded by
``assert_no_sealed_access(...)``.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray

from pipeline.v6_titan.contracts import (
    DEV_END_DATE,
    SEALED_START_DATE,
    V6_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    assert_no_sealed_access,
)
from pipeline.v6_titan.metrics import (
    annualized_sharpe,
    annualized_sortino,
    annualized_vol,
    calmar_ratio,
    capm_alpha_beta,
    max_drawdown,
    portfolio_summary,
    sample_skew_kurt,
)

FloatArray = NDArray[np.float64]
BoolArray = NDArray[np.bool_]
StrArray = NDArray[np.str_]

E4Tier = Literal["T1", "T2", "T3", "T4"]

MACRO_PARQUET_PATH = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
OUT_NPZ_PATH = V6_DATA_DIR / "sleeves_e1_e4_e5_dev_val.npz"
OUT_SUMMARY_PATH = V6_DATA_DIR / "sleeves_e1_e4_e5_summary.json"

_SEALED_SPLITS = frozenset({"SEALED_TEST_2025_2026", "STITCHED_OOF_2010_2026"})

# Fixed economic baskets (zero post-hoc ticker picking)
E1_DEFENSIVE_BASKET: tuple[str, ...] = ("XLP", "XLU", "XLV", "GLD", "IEF", "TLT", "SHY")
E1_CYCLICAL_BASKET: tuple[str, ...] = ("IWM", "XLY", "JETS", "XOP", "HYG", "EEM")
E1_CARRY_LONG_BASKET: tuple[str, ...] = ("QQQ", "XLK", "XLF", "LQD", "SPY")
E1_CARRY_SHORT_BASKET: tuple[str, ...] = ("SHY", "TLT", "XLU")
E1_ENERGY_OIL_BASKET: tuple[str, ...] = ("USO", "BNO", "XLE")
E1_ENERGY_HEDGE_BASKET: tuple[str, ...] = ("GLD", "UUP")

# Non-equity macro safe-havens / crisis-alpha assets (orthogonal to E1 equity defensives)
E5_MACRO_HEDGE_BASKET: tuple[str, ...] = (
    "TLT",
    "IEF",
    "GLD",
    "SLV",
    "UUP",
    "FXF",
    "FXY",
    "USO",
    "UNG",
    "ITA",
)
E5_BREAKDOWN_SHORT_BASKET: tuple[str, ...] = ("IWM", "JETS", "HYG", "EEM", "XLY", "XOP")

ASSET_CLASS_ORDER: tuple[str, ...] = (
    "rates",
    "credit",
    "fx",
    "commodities",
    "equities_broad",
    "equities_sector",
)

# Macro regime baskets for E4 T3 ALFRED overlay
E4_DURATION_SAFE_BASKET: tuple[str, ...] = ("TLT", "IEF", "SHY", "GLD", "UUP", "FXF", "FXY")
E4_CREDIT_CYCLICAL_BASKET: tuple[str, ...] = (
    "HYG",
    "JNK",
    "BKLN",
    "IWM",
    "XLY",
    "XLF",
    "XLI",
    "EEM",
)

_REQUIRED_COLUMNS: tuple[str, ...] = (
    "date",
    "symbol",
    "asset_class",
    "is_investable",
    "ret_1d",
    "ret_5d",
    "ret_10d",
    "ret_20d",
    "ret_60d",
    "ret_120d",
    "ret_252d",
    "rv_5d",
    "rv_22d",
    "downside_semivar_22d",
    "vix_term_slope",
    "vvix_level",
    "skew_level",
    "ovx_vix_ratio",
    "vrp_vix",
    "vrp_ovx",
    "rv5_rv22_ratio",
    "sector_dispersion",
    "cot_first_tradable_date",
    "cot_pctl_52w",
    "cot_flow_4w",
    "alfred_t10y2y",
    "credit_stress_proxy",
    "ret_close_t",
)


@dataclass(frozen=True)
class MacroPanel:
    """Aligned ``(T, N)`` panel of strictly causal ``t-1`` features and ``t`` bar returns."""

    dates: StrArray
    symbols: StrArray
    asset_classes: StrArray
    sym_to_idx: dict[str, int]
    spy_idx: int
    is_investable: BoolArray
    ret_matrix: FloatArray
    ret_1d_lag: FloatArray
    ret_5d: FloatArray
    ret_10d: FloatArray
    ret_20d: FloatArray
    ret_60d: FloatArray
    ret_120d: FloatArray
    ret_252d: FloatArray
    rv_5d: FloatArray
    rv_22d: FloatArray
    downside_semivar_22d: FloatArray
    vix_term_slope: FloatArray
    vvix_level: FloatArray
    skew_level: FloatArray
    ovx_vix_ratio: FloatArray
    vrp_vix: FloatArray
    vrp_ovx: FloatArray
    rv5_rv22_ratio_spy: FloatArray
    sector_dispersion: FloatArray
    cot_pctl_52w: FloatArray
    cot_flow_4w: FloatArray
    cot_valid_mask: BoolArray
    alfred_t10y2y: FloatArray
    credit_stress_proxy: FloatArray


def _safe_float_col(table: Any, name: str) -> FloatArray:
    arr = np.asarray(table[name].to_numpy(zero_copy_only=False), dtype=np.float64)
    return np.where(np.isfinite(arr), arr, np.nan)


def _ffill_1d(x: FloatArray) -> FloatArray:
    out = x.copy()
    last = np.nan
    for i in range(out.size):
        if np.isfinite(out[i]):
            last = float(out[i])
        elif np.isfinite(last):
            out[i] = last
    return out


def _slow_vol_2d(rv: FloatArray, *, span: float = 42.0) -> FloatArray:
    """Strictly causal EMA of annualized vol per asset to dampen sizing turnover."""
    n_t, n_s = rv.shape
    out = np.full((n_t, n_s), np.nan, dtype=np.float64)
    alpha = 2.0 / (span + 1.0)
    cur = np.full(n_s, np.nan, dtype=np.float64)
    for t in range(n_t):
        row = rv[t]
        ok = np.isfinite(row) & (row > 1e-6)
        init = ok & (~np.isfinite(cur))
        cur = np.where(init, row, np.where(ok, (1.0 - alpha) * cur + alpha * row, cur))
        out[t] = cur
    return out


def load_macro_panel(
    *,
    split: str = "DEV_VAL",
    parquet_path: Path = MACRO_PARQUET_PATH,
) -> MacroPanel:
    """Load the macro ETF panel with strict PyArrow pushdown against sealed dates."""
    filters: list[tuple[str, str, str]] | None = None
    if split not in _SEALED_SPLITS:
        filters = [("date", "<", SEALED_START_DATE.isoformat())]

    tbl = pq.read_table(parquet_path, columns=list(_REQUIRED_COLUMNS), filters=filters)
    raw_dates: list[str] = [str(d)[:10] for d in tbl["date"].to_pylist()]
    uniq_dates = sorted(set(raw_dates))
    assert_no_sealed_access(uniq_dates, split=split)

    raw_syms: list[str] = [str(s) for s in tbl["symbol"].to_pylist()]
    uniq_syms = sorted(set(raw_syms))
    n_t = len(uniq_dates)
    n_s = len(uniq_syms)

    date_to_i = {d: i for i, d in enumerate(uniq_dates)}
    sym_to_i = {s: i for i, s in enumerate(uniq_syms)}

    t_idx = np.fromiter((date_to_i[d] for d in raw_dates), dtype=np.int64, count=len(raw_dates))
    s_idx = np.fromiter((sym_to_i[s] for s in raw_syms), dtype=np.int64, count=len(raw_syms))

    def _scatter_float(col_name: str) -> FloatArray:
        mat = np.full((n_t, n_s), np.nan, dtype=np.float64)
        mat[t_idx, s_idx] = _safe_float_col(tbl, col_name)
        return mat

    is_inv = np.zeros((n_t, n_s), dtype=bool)
    is_inv[t_idx, s_idx] = np.asarray(
        tbl["is_investable"].to_numpy(zero_copy_only=False), dtype=bool
    )

    raw_ac = tbl["asset_class"].to_pylist()
    sym_ac: dict[str, str] = {}
    for s_val, ac_val in zip(raw_syms, raw_ac, strict=True):
        if s_val not in sym_ac:
            sym_ac[s_val] = str(ac_val)
    asset_classes = np.asarray([sym_ac[s] for s in uniq_syms], dtype=str)

    # Strictly enforce cot_first_tradable_date <= date (Monday-lagged bitemporal guard)
    cot_ftd_raw = tbl["cot_first_tradable_date"].to_pylist()
    cot_valid = np.zeros((n_t, n_s), dtype=bool)
    cot_ok_list = [
        (ftd is not None) and (str(ftd)[:10] <= d_str)
        for ftd, d_str in zip(cot_ftd_raw, raw_dates, strict=True)
    ]
    cot_valid[t_idx, s_idx] = np.asarray(cot_ok_list, dtype=bool)

    cot_pctl = np.where(cot_valid, _scatter_float("cot_pctl_52w"), np.nan)
    cot_flow = np.where(cot_valid, _scatter_float("cot_flow_4w"), np.nan)

    ret_raw = _scatter_float("ret_close_t")
    ret_matrix = np.where(np.isfinite(ret_raw), ret_raw, 0.0)

    def _market_series(col_name: str, sym_fallback: int) -> FloatArray:
        mat = _scatter_float(col_name)
        s_col = mat[:, sym_fallback].copy()
        row_miss = ~np.isfinite(s_col)
        if np.any(row_miss):
            for ti in np.flatnonzero(row_miss):
                row = mat[ti]
                fin = row[np.isfinite(row)]
                if fin.size > 0:
                    s_col[ti] = float(np.median(fin))
        return _ffill_1d(s_col)

    spy_idx = sym_to_i["SPY"]
    return MacroPanel(
        dates=np.asarray(uniq_dates, dtype=str),
        symbols=np.asarray(uniq_syms, dtype=str),
        asset_classes=asset_classes,
        sym_to_idx=sym_to_i,
        spy_idx=spy_idx,
        is_investable=is_inv,
        ret_matrix=ret_matrix,
        ret_1d_lag=_scatter_float("ret_1d"),
        ret_5d=_scatter_float("ret_5d"),
        ret_10d=_scatter_float("ret_10d"),
        ret_20d=_scatter_float("ret_20d"),
        ret_60d=_scatter_float("ret_60d"),
        ret_120d=_scatter_float("ret_120d"),
        ret_252d=_scatter_float("ret_252d"),
        rv_5d=_scatter_float("rv_5d"),
        rv_22d=_scatter_float("rv_22d"),
        downside_semivar_22d=_scatter_float("downside_semivar_22d"),
        vix_term_slope=_market_series("vix_term_slope", spy_idx),
        vvix_level=_market_series("vvix_level", spy_idx),
        skew_level=_market_series("skew_level", spy_idx),
        ovx_vix_ratio=_market_series("ovx_vix_ratio", spy_idx),
        vrp_vix=_market_series("vrp_vix", spy_idx),
        vrp_ovx=_market_series("vrp_ovx", spy_idx),
        rv5_rv22_ratio_spy=_market_series("rv5_rv22_ratio", spy_idx),
        sector_dispersion=_market_series("sector_dispersion", spy_idx),
        cot_pctl_52w=cot_pctl,
        cot_flow_4w=cot_flow,
        cot_valid_mask=cot_valid,
        alfred_t10y2y=_market_series("alfred_t10y2y", spy_idx),
        credit_stress_proxy=_market_series("credit_stress_proxy", spy_idx),
    )


def _causal_rolling_zscore_1d(
    x: FloatArray,
    *,
    window: int = 252,
    min_periods: int = 63,
    clip: float = 3.0,
) -> FloatArray:
    n = x.size
    out = np.zeros(n, dtype=np.float64)
    for t in range(n):
        lo = max(0, t - window + 1)
        seg = x[lo : t + 1]
        fin = seg[np.isfinite(seg)]
        if fin.size < min_periods or not np.isfinite(x[t]):
            continue
        sd = float(np.std(fin, ddof=1))
        if sd > 1e-12:
            out[t] = float(np.clip((x[t] - float(np.mean(fin))) / sd, -clip, clip))
    return out


def _causal_rolling_zscore_2d(
    x: FloatArray,
    *,
    window: int = 252,
    min_periods: int = 63,
    clip: float = 3.0,
) -> FloatArray:
    n_t, n_s = x.shape
    out = np.zeros((n_t, n_s), dtype=np.float64)
    for j in range(n_s):
        out[:, j] = _causal_rolling_zscore_1d(
            x[:, j], window=window, min_periods=min_periods, clip=clip
        )
    return out


def _ema_1d(x: FloatArray, span: float) -> FloatArray:
    if span <= 1.0 or x.size == 0:
        return x.copy()
    alpha = 2.0 / (span + 1.0)
    out = np.zeros_like(x, dtype=np.float64)
    cur = 0.0
    for i in range(x.size):
        v = float(x[i]) if np.isfinite(x[i]) else 0.0
        cur = (1.0 - alpha) * cur + alpha * v
        out[i] = cur
    return out


def _ema_2d(x: FloatArray, span: float) -> FloatArray:
    if span <= 1.0 or x.shape[0] == 0:
        return x.copy()
    alpha = 2.0 / (span + 1.0)
    out = np.zeros_like(x, dtype=np.float64)
    cur = np.zeros(x.shape[1], dtype=np.float64)
    for t in range(x.shape[0]):
        row = np.where(np.isfinite(x[t]), x[t], 0.0)
        cur = (1.0 - alpha) * cur + alpha * row
        out[t] = cur
    return out


def compute_rolling_spy_beta(
    ret_1d_lag: FloatArray,
    spy_idx: int,
    *,
    window: int = 126,
    min_periods: int = 42,
    clip: float = 3.0,
) -> FloatArray:
    """Strictly causal rolling CAPM beta vs SPY using lagged ``ret_1d`` (returns up to ``t-1``)."""
    n_t, n_s = ret_1d_lag.shape
    beta = np.zeros((n_t, n_s), dtype=np.float64)
    spy_r = ret_1d_lag[:, spy_idx]
    for t in range(n_t):
        lo = max(0, t - window + 1)
        x = spy_r[lo : t + 1]
        fx = np.isfinite(x)
        if int(np.sum(fx)) < min_periods:
            continue
        xv = x[fx]
        xc = xv - float(np.mean(xv))
        var_x = float(np.dot(xc, xc))
        if var_x <= 1e-12:
            continue
        y_blk = ret_1d_lag[lo : t + 1, :][fx, :]
        valid_y = np.isfinite(y_blk)
        counts = np.sum(valid_y, axis=0)
        full_cols = counts == xv.size
        if np.any(full_cols):
            yc = y_blk[:, full_cols] - np.mean(y_blk[:, full_cols], axis=0, keepdims=True)
            beta[t, full_cols] = np.clip((xc @ yc) / var_x, -clip, clip)
        part_cols = (~full_cols) & (counts >= min_periods)
        if np.any(part_cols):
            for j in np.flatnonzero(part_cols):
                m = valid_y[:, j]
                xm = xv[m]
                ym = y_blk[m, j]
                xmc = xm - float(np.mean(xm))
                vx = float(np.dot(xmc, xmc))
                if vx > 1e-12:
                    b = float(np.dot(xmc, ym - float(np.mean(ym))) / vx)
                    beta[t, j] = float(np.clip(b, -clip, clip))
    beta[:, spy_idx] = 1.0
    return beta


def _basket_inv_vol_weights(
    panel: MacroPanel,
    basket: tuple[str, ...],
    rv_slow: FloatArray,
    *,
    vol_floor: float = 0.08,
    vol_cap: float = 1.50,
) -> FloatArray:
    """Strictly causal inverse-slow-volatility normalized weights over an investable basket."""
    n_t, n_s = panel.ret_matrix.shape
    w = np.zeros((n_t, n_s), dtype=np.float64)
    idxs = [panel.sym_to_idx[s] for s in basket if s in panel.sym_to_idx]
    if not idxs:
        return w
    idx_arr = np.asarray(idxs, dtype=np.int64)
    inv_mask = panel.is_investable[:, idx_arr]
    rv_blk = rv_slow[:, idx_arr]
    rv_ok = np.where(
        np.isfinite(rv_blk) & (rv_blk > 1e-6), np.clip(rv_blk, vol_floor, vol_cap), np.nan
    )
    inv_vol = np.where(inv_mask & np.isfinite(rv_ok), 1.0 / rv_ok, 0.0)
    row_sum = np.sum(inv_vol, axis=1, keepdims=True)
    norm_iv = np.divide(inv_vol, row_sum, out=np.zeros_like(inv_vol), where=row_sum > 1e-12)
    w[:, idx_arr] = norm_iv
    return w


def _neutralize_spy_beta(
    w: FloatArray,
    beta_spy: FloatArray,
    is_investable: BoolArray,
    spy_idx: int,
    *,
    max_hedge: float = 1.2,
) -> FloatArray:
    """Residualize portfolio SPY beta using SPY overlay (strictly causal ``beta_spy``)."""
    out = np.where(is_investable, w, 0.0)
    port_beta = np.sum(out * beta_spy, axis=1)
    hedge = np.clip(-port_beta, -max_hedge, max_hedge)
    hedge = np.where(is_investable[:, spy_idx], hedge, 0.0)
    out[:, spy_idx] += hedge
    return out


def _estimate_ex_ante_vol(
    w: FloatArray,
    ret_1d_lag: FloatArray,
    *,
    cov_window: int = 126,
    min_periods: int = 21,
    shrink: float = 0.25,
) -> FloatArray:
    """Causal rolling portfolio annualized volatility estimate from lagged returns."""
    n_t, _n_s = w.shape
    port_vol = np.full(n_t, np.nan, dtype=np.float64)
    r_clean = np.where(np.isfinite(ret_1d_lag), ret_1d_lag, 0.0)
    ann_scale = math.sqrt(252.0)
    for t in range(n_t):
        wt = w[t]
        if float(np.sum(np.abs(wt))) <= 1e-10:
            continue
        lo = max(0, t - cov_window + 1)
        win = r_clean[lo : t + 1]
        if win.shape[0] < min_periods:
            continue
        p_ts = win @ wt
        sd_full = float(np.std(p_ts, ddof=1)) * ann_scale
        asset_vars = np.var(win, axis=0, ddof=1)
        sd_diag = math.sqrt(max(float(np.dot(wt * wt, asset_vars)), 0.0)) * ann_scale
        port_vol[t] = math.sqrt((1.0 - shrink) * sd_full * sd_full + shrink * sd_diag * sd_diag)
    return port_vol


def _vol_target(
    w: FloatArray,
    ret_1d_lag: FloatArray,
    is_investable: BoolArray,
    *,
    target_vol: float = 0.10,
    vol_floor: float = 0.03,
    max_gross: float = 2.4,
    cov_window: int = 126,
    scale_ema_span: float = 25.0,
) -> FloatArray:
    """Scale weights to causal ex-ante volatility target with smoothed leverage multiplier."""
    w_clean = np.where(is_investable & np.isfinite(w), w, 0.0)
    est_vol = _estimate_ex_ante_vol(w_clean, ret_1d_lag, cov_window=cov_window)
    n_t = w_clean.shape[0]
    raw_mult = np.zeros(n_t, dtype=np.float64)
    for t in range(n_t):
        gross = float(np.sum(np.abs(w_clean[t])))
        if gross <= 1e-10 or not np.isfinite(est_vol[t]):
            continue
        mult = float(target_vol) / max(float(est_vol[t]), vol_floor)
        if gross * mult > max_gross:
            mult = max_gross / gross
        raw_mult[t] = mult
    smooth_mult = _ema_1d(raw_mult, scale_ema_span)
    out = w_clean * smooth_mult[:, None]
    gross_out = np.sum(np.abs(out), axis=1, keepdims=True)
    cap_factor = np.where(gross_out > max_gross, max_gross / np.maximum(gross_out, 1e-12), 1.0)
    return out * cap_factor


def _gp_execute(
    w: FloatArray,
    is_investable: BoolArray,
    *,
    rebal_k: int = 5,
    gp_lam: float = 0.35,
    min_delta: float = 0.005,
) -> FloatArray:
    """Garleanu-Pedersen partial-adjustment execution on cadence ``rebal_k`` with no-trade band."""
    n_t, n_s = w.shape
    out = np.zeros((n_t, n_s), dtype=np.float64)
    cur = np.zeros(n_s, dtype=np.float64)
    for t in range(n_t):
        inv_t = is_investable[t]
        if t % rebal_k == 0:
            target = np.where(inv_t & np.isfinite(w[t]), w[t], 0.0)
            cand = (1.0 - gp_lam) * cur + gp_lam * target
            delta = np.abs(cand - cur)
            update = (
                (~inv_t) | (delta > min_delta) | ((np.abs(target) <= 1e-10) & (np.abs(cur) > 1e-10))
            )
            cur = np.where(update, cand, cur)
        cur = np.where(inv_t, cur, 0.0)
        out[t] = cur
    return out


def _cross_sectional_zscore(
    mat: FloatArray,
    mask: BoolArray,
    *,
    clip: float = 2.5,
) -> FloatArray:
    n_t, n_s = mat.shape
    out = np.zeros((n_t, n_s), dtype=np.float64)
    for t in range(n_t):
        m = mask[t] & np.isfinite(mat[t])
        if int(np.sum(m)) < 3:
            continue
        vals = mat[t, m]
        sd = float(np.std(vals, ddof=1))
        if sd > 1e-12:
            out[t, m] = np.clip((vals - float(np.mean(vals))) / sd, -clip, clip)
    return out


def build_e1_weights(
    panel: MacroPanel,
    beta_spy: FloatArray,
    *,
    target_vol: float = 0.08,
    max_gross: float = 2.5,
    signal_ema_span: float = 15.0,
    rebal_k: int = 5,
    gp_lam: float = 0.35,
    min_delta: float = 0.008,
) -> FloatArray:
    """E1: Volatility Surface, VRP & Sector Dispersion Sleeve (beta-neutral, low turnover).

    Combines:
    1. Structural Quality/Defensive vs High-Beta/Cyclical dispersion pair smoothly modulated
       by causal vol-surface fear (``+skew``, ``+vvix``, ``-vix_term_slope``).
    2. Calm-contango Carry/Quality vs Defensive tilt active only when contango is steep and
       VVIX is low.
    3. Energy vol/VRP stress tilt (safe-haven ``GLD/UUP`` vs crude ``USO/BNO/XLE``) when
       ``ovx_vix_ratio`` rises relative to ``vrp_ovx``.
    """
    rv_slow = _slow_vol_2d(panel.rv_22d, span=42.0)

    def_w = _basket_inv_vol_weights(panel, E1_DEFENSIVE_BASKET, rv_slow, vol_floor=0.08)
    cyc_w = _basket_inv_vol_weights(panel, E1_CYCLICAL_BASKET, rv_slow, vol_floor=0.08)
    car_l = _basket_inv_vol_weights(panel, E1_CARRY_LONG_BASKET, rv_slow, vol_floor=0.08)
    car_s = _basket_inv_vol_weights(panel, E1_CARRY_SHORT_BASKET, rv_slow, vol_floor=0.08)
    oil_w = _basket_inv_vol_weights(panel, E1_ENERGY_OIL_BASKET, rv_slow, vol_floor=0.10)
    hdg_w = _basket_inv_vol_weights(panel, E1_ENERGY_HEDGE_BASKET, rv_slow, vol_floor=0.10)

    z_vts = _causal_rolling_zscore_1d(panel.vix_term_slope, window=252, min_periods=63)
    z_vvix = _causal_rolling_zscore_1d(panel.vvix_level, window=252, min_periods=63)
    z_skew = _causal_rolling_zscore_1d(panel.skew_level, window=252, min_periods=63)
    z_ovx_r = _causal_rolling_zscore_1d(panel.ovx_vix_ratio, window=252, min_periods=63)
    z_vrp_ovx = _causal_rolling_zscore_1d(panel.vrp_ovx, window=252, min_periods=63)

    fear = _ema_1d(0.35 * z_skew + 0.35 * z_vvix - 0.30 * z_vts, signal_ema_span)
    dc_scale = np.clip(0.80 + 0.45 * np.tanh(fear), 0.30, 1.35)

    carry_raw = _ema_1d(z_vts - 0.5 * z_vvix, signal_ema_span)
    carry_scale = np.clip(0.30 * np.tanh(np.maximum(carry_raw, 0.0)), 0.0, 0.30)

    energy_raw = _ema_1d(0.50 * z_ovx_r - 0.50 * z_vrp_ovx, signal_ema_span)
    energy_scale = np.clip(0.18 * np.tanh(np.maximum(energy_raw + 0.30, 0.0)), 0.0, 0.20)

    w_raw = (
        dc_scale[:, None] * (def_w - cyc_w)
        + carry_scale[:, None] * (car_l - car_s)
        + energy_scale[:, None] * (hdg_w - oil_w)
    )
    w_bn = _neutralize_spy_beta(w_raw, beta_spy, panel.is_investable, panel.spy_idx)
    w_vt = _vol_target(
        w_bn,
        panel.ret_1d_lag,
        panel.is_investable,
        target_vol=target_vol,
        max_gross=max_gross,
        cov_window=126,
        scale_ema_span=25.0,
    )
    w_bn2 = _neutralize_spy_beta(w_vt, beta_spy, panel.is_investable, panel.spy_idx)
    return _gp_execute(
        w_bn2,
        panel.is_investable,
        rebal_k=rebal_k,
        gp_lam=gp_lam,
        min_delta=min_delta,
    )


def _tsmom_signal(
    panel: MacroPanel,
    rv_ref: FloatArray,
    *,
    weights: tuple[float, float, float, float] = (0.25, 0.25, 0.25, 0.25),
) -> FloatArray:
    """Multi-horizon vol-normalized TSMOM across 20d, 60d, 120d, 252d."""
    horizons: tuple[tuple[FloatArray, float, float], ...] = (
        (panel.ret_20d, 20.0, weights[0]),
        (panel.ret_60d, 60.0, weights[1]),
        (panel.ret_120d, 120.0, weights[2]),
        (panel.ret_252d, 252.0, weights[3]),
    )
    num = np.zeros_like(panel.ret_matrix, dtype=np.float64)
    den = np.zeros_like(panel.ret_matrix, dtype=np.float64)
    for ret_h, h_days, w_h in horizons:
        scale = rv_ref * math.sqrt(h_days / 252.0)
        z = np.divide(ret_h, scale, out=np.full_like(ret_h, np.nan), where=np.isfinite(scale))
        ok = np.isfinite(z)
        num += w_h * np.where(ok, np.tanh(z / 1.5), 0.0)
        den += w_h * ok.astype(np.float64)
    out = np.divide(num, den, out=np.zeros_like(num), where=den > 0.0)
    return np.where(panel.is_investable, out, 0.0)


def _balance_asset_classes(
    w: FloatArray,
    asset_classes: StrArray,
    rv_ref: FloatArray,
    is_investable: BoolArray,
) -> FloatArray:
    """Equalize risk budget across the 6 asset classes so equities do not drown out rates/FX/cmd."""
    n_t, n_s = w.shape
    out = np.zeros((n_t, n_s), dtype=np.float64)
    ac_indices: list[NDArray[np.int64]] = [
        np.flatnonzero(asset_classes == ac).astype(np.int64)
        for ac in ASSET_CLASS_ORDER
        if np.any(asset_classes == ac)
    ]
    n_ac = float(len(ac_indices))
    if n_ac <= 0.0:
        return w
    target_risk = 1.0 / n_ac
    rv_fill = np.where(np.isfinite(rv_ref), rv_ref, 0.15)
    for cols in ac_indices:
        blk = np.where(is_investable[:, cols], w[:, cols], 0.0)
        risk_proxy = np.sum(np.abs(blk) * rv_fill[:, cols], axis=1, keepdims=True)
        scale = np.where(
            risk_proxy > 1e-6,
            np.clip(target_risk / np.maximum(risk_proxy, 1e-6), 0.0, 2.5),
            0.0,
        )
        out[:, cols] = blk * scale
    return out


def _alfred_macro_overlay(panel: MacroPanel, rv_slow: FloatArray) -> FloatArray:
    """ALFRED yield-curve slope + credit-stress tilt (duration/safe-haven vs credit/cyclicals)."""
    z_slope = _causal_rolling_zscore_1d(panel.alfred_t10y2y, window=504, min_periods=126)
    z_cred = _causal_rolling_zscore_1d(panel.credit_stress_proxy, window=252, min_periods=63)
    raw_def = 0.60 * z_cred - 0.40 * z_slope
    tilt = np.tanh(_ema_1d(raw_def, 10.0) * 0.70)
    safe_w = _basket_inv_vol_weights(panel, E4_DURATION_SAFE_BASKET, rv_slow, vol_floor=0.08)
    cyc_w = _basket_inv_vol_weights(panel, E4_CREDIT_CYCLICAL_BASKET, rv_slow, vol_floor=0.08)
    return _ema_2d(tilt[:, None] * (safe_w - cyc_w), 25.0)


def _cot_signal_matrix(panel: MacroPanel) -> FloatArray:
    """Strictly Monday-lagged CFTC COT positioning signal (smoothed to prevent jump turnover).

    - Commodities: contrarian crowding ``-zscore(cot_pctl_52w)``
    - Equities / Rates / FX: institutional flow momentum ``+zscore(cot_flow_4w)``
    """
    n_t, n_s = panel.ret_matrix.shape
    sig = np.zeros((n_t, n_s), dtype=np.float64)
    z_flow = _causal_rolling_zscore_2d(panel.cot_flow_4w, window=252, min_periods=63, clip=2.5)
    for j in range(n_s):
        if panel.asset_classes[j] == "commodities":
            centered = (panel.cot_pctl_52w[:, j] - 0.5) * 3.464
            valid = panel.cot_valid_mask[:, j] & np.isfinite(centered)
            sig[:, j] = np.where(valid, -np.tanh(centered * 0.8), 0.0)
        else:
            valid = panel.cot_valid_mask[:, j] & np.isfinite(panel.cot_flow_4w[:, j])
            sig[:, j] = np.where(valid, np.tanh(z_flow[:, j] * 0.8), 0.0)
    return _ema_2d(np.where(panel.is_investable, sig, 0.0), 30.0)


def build_e4_weights(
    panel: MacroPanel,
    beta_spy: FloatArray,
    *,
    tier: E4Tier = "T3",
    target_vol: float = 0.10,
    max_gross: float = 2.2,
    signal_ema_span: float = 20.0,
    rebal_k: int = 5,
    gp_lam: float = 0.35,
    min_delta: float = 0.005,
) -> FloatArray:
    """E4: 63-ETF Asymmetric-Vol Trend, XSMOM, Asset-Class Parity, COT & ALFRED (20-120d).

    Tiers:
      - ``T1``: Pure multi-horizon TSMOM (20/60/120/252d) with symmetric cost-aware vol scaling.
      - ``T2``: ``T1`` + within-class & cross-asset XSMOM (60/120d) + asymmetric downside
                semivariance scaling + 6-asset-class risk-parity balancing + SPY beta neutrality.
      - ``T3``: ``T2`` + Monday-lagged CFTC COT contrarian/flow tilt + ALFRED macro regime overlay.
      - ``T4``: Low-turnover 6-asset-class risk-balanced TSMOM (0.15/0.25/0.30/0.30) with
                downside semivariance scaling + gentle COT & ALFRED tilts, NO forced XS-shorting
                or internal SPY-beta residualization, slow GP execution (``rebal_k=5,
                gp_lam=0.15``), target vol ~8%.
    """
    rv_slow = _slow_vol_2d(panel.rv_22d, span=42.0)
    # Cost-aware vol floor (0.10) avoids excessive leverage/turnover drag on 1.5% vol cash proxies
    rv_c = np.clip(rv_slow, 0.10, 1.50)
    inv_vol = np.where(panel.is_investable & np.isfinite(rv_c), 1.0 / rv_c, 0.0)
    if tier == "T4":
        tsmom_t4 = _tsmom_signal(panel, rv_c, weights=(0.15, 0.25, 0.30, 0.30))
        dsv = panel.downside_semivar_22d
        dsv_raw = np.where(np.isfinite(dsv) & (dsv > 0.0), np.sqrt(np.maximum(dsv, 0.0)), np.nan)
        dsv_slow = _slow_vol_2d(dsv_raw, span=42.0)
        asym_floor = np.where(np.isfinite(rv_c), np.maximum(0.08, 0.60 * rv_c), 0.10)
        asym_vol = np.where(np.isfinite(dsv_slow), np.maximum(dsv_slow, asym_floor), rv_c)
        inv_asym = np.where(panel.is_investable & np.isfinite(asym_vol), 1.0 / asym_vol, 0.0)

        cot_sig = _cot_signal_matrix(panel)
        comb_t4 = tsmom_t4 + 0.15 * cot_sig
        w_bal = _balance_asset_classes(
            comb_t4 * inv_asym, panel.asset_classes, rv_c, panel.is_investable
        )

        alfred_overlay = _alfred_macro_overlay(panel, rv_slow)
        row_gross = np.sum(np.abs(w_bal), axis=1)
        pos_gross = row_gross[row_gross > 1e-6]
        med_gross = float(np.median(pos_gross)) if pos_gross.size > 0 else 1.0
        w_bal = w_bal + (0.20 * med_gross) * alfred_overlay

        w_smooth = _ema_2d(w_bal, signal_ema_span)
        t4_vol = 0.08 if target_vol == 0.10 else target_vol
        t4_lam = 0.15 if gp_lam == 0.35 else gp_lam
        w_vt = _vol_target(
            w_smooth,
            panel.ret_1d_lag,
            panel.is_investable,
            target_vol=t4_vol,
            max_gross=min(max_gross, 2.0),
            cov_window=126,
            scale_ema_span=25.0,
        )
        return _gp_execute(
            w_vt,
            panel.is_investable,
            rebal_k=rebal_k,
            gp_lam=t4_lam,
            min_delta=min_delta,
        )

    tsmom = _tsmom_signal(panel, rv_c)

    if tier == "T1":
        w_sig = _ema_2d(tsmom * inv_vol, signal_ema_span)
        w_vt = _vol_target(
            w_sig,
            panel.ret_1d_lag,
            panel.is_investable,
            target_vol=target_vol,
            max_gross=max_gross,
            cov_window=126,
            scale_ema_span=25.0,
        )
        return _gp_execute(
            w_vt,
            panel.is_investable,
            rebal_k=rebal_k,
            gp_lam=gp_lam,
            min_delta=min_delta,
        )

    # T2 & T3: Asymmetric downside semivariance scaling (annualized downside deviation)
    dsv = panel.downside_semivar_22d
    dsv_raw = np.where(np.isfinite(dsv) & (dsv > 0.0), np.sqrt(np.maximum(dsv, 0.0)), np.nan)
    dsv_slow = _slow_vol_2d(dsv_raw, span=42.0)
    asym_floor = np.where(np.isfinite(rv_c), np.maximum(0.08, 0.60 * rv_c), 0.10)
    asym_vol = np.where(np.isfinite(dsv_slow), np.maximum(dsv_slow, asym_floor), rv_c)
    inv_asym = np.where(panel.is_investable & np.isfinite(asym_vol), 1.0 / asym_vol, 0.0)

    raw_xsmom = 0.5 * (
        np.divide(panel.ret_60d, rv_c, out=np.full_like(rv_c, np.nan), where=np.isfinite(rv_c))
        + np.divide(panel.ret_120d, rv_c, out=np.full_like(rv_c, np.nan), where=np.isfinite(rv_c))
    )
    xs_global = _cross_sectional_zscore(raw_xsmom, panel.is_investable)
    xs_within = np.zeros_like(raw_xsmom, dtype=np.float64)
    for ac in ASSET_CLASS_ORDER:
        cols = np.flatnonzero(panel.asset_classes == ac)
        if cols.size < 3:
            continue
        xs_within[:, cols] = _cross_sectional_zscore(
            raw_xsmom[:, cols], panel.is_investable[:, cols]
        )
    xs_sig = np.tanh((0.55 * xs_within + 0.45 * xs_global) * 0.75)

    if tier == "T2":
        comb_sig = 0.50 * tsmom + 0.50 * xs_sig
    else:
        cot_sig = _cot_signal_matrix(panel)
        comb_sig = 0.48 * tsmom + 0.36 * xs_sig + 0.24 * cot_sig

    w_bal = _balance_asset_classes(
        comb_sig * inv_asym, panel.asset_classes, rv_c, panel.is_investable
    )

    if tier == "T3":
        alfred_overlay = _alfred_macro_overlay(panel, rv_slow)
        row_gross = np.sum(np.abs(w_bal), axis=1)
        pos_gross = row_gross[row_gross > 1e-6]
        med_gross = float(np.median(pos_gross)) if pos_gross.size > 0 else 1.0
        w_bal = w_bal + (0.30 * med_gross) * alfred_overlay

    w_smooth = _ema_2d(w_bal, signal_ema_span)
    w_bn = _neutralize_spy_beta(
        w_smooth, beta_spy, panel.is_investable, panel.spy_idx, max_hedge=1.0
    )
    w_vt = _vol_target(
        w_bn,
        panel.ret_1d_lag,
        panel.is_investable,
        target_vol=target_vol,
        max_gross=max_gross,
        cov_window=126,
        scale_ema_span=25.0,
    )
    w_bn2 = _neutralize_spy_beta(w_vt, beta_spy, panel.is_investable, panel.spy_idx, max_hedge=1.0)
    w_exec = _gp_execute(
        w_bn2,
        panel.is_investable,
        rebal_k=rebal_k,
        gp_lam=gp_lam,
        min_delta=min_delta,
    )
    # Soft SPY-beta clamp if executed portfolio beta drifts outside [-0.08, +0.08]
    port_beta = np.sum(w_exec * beta_spy, axis=1)
    excess = np.where(np.abs(port_beta) > 0.08, -(port_beta - np.sign(port_beta) * 0.04), 0.0)
    hedge_adj = np.where(panel.is_investable[:, panel.spy_idx], np.clip(excess, -0.5, 0.5), 0.0)
    w_exec[:, panel.spy_idx] += hedge_adj
    return w_exec


def _hysteresis_gate(
    stress: FloatArray,
    *,
    enter: float = 0.45,
    decay: float = 0.94,
    floor_off: float = 0.05,
    max_scale: float = 1.20,
) -> FloatArray:
    """Fast-entry / slow-decay hysteresis gate to avoid calm-regime whipsaw turnover."""
    gate = np.zeros_like(stress, dtype=np.float64)
    cur = 0.0
    for t in range(stress.size):
        s_val = float(stress[t]) if np.isfinite(stress[t]) else 0.0
        if s_val >= enter:
            cur = max(cur, min(max_scale, (s_val - 0.15) / 0.70))
        else:
            cur *= decay
            if cur < floor_off:
                cur = 0.0
        gate[t] = cur
    return gate


def build_e5_weights(
    panel: MacroPanel,
    beta_spy: FloatArray,
    *,
    aci_width_ratio_mkt: FloatArray | None = None,
    hedge_weight: float = 0.75,
    short_weight: float = 0.25,
    enter_threshold: float = 0.45,
    decay: float = 0.94,
    rebal_k: int = 5,
    gp_lam: float = 0.35,
    min_delta: float = 0.005,
) -> FloatArray:
    """E5: Crisis-Alpha & ACI-Guided Convex Tail Shield (orthogonal to E1 & E4).

    Uses a fast-entry / slow-decay hysteresis stress gate driven by Engine D ACI width ratio
    (falling back strictly causally to SPY ``rv_5d / rv_22d``), VIX term-structure inversion,
    10-day SPY drawdown, and credit-stress widening. Longs non-equity macro safe-havens with
    positive breakout trend (adapting across both deflationary and inflationary crashes) and
    shorts confirmed breakdown risk assets during acute stress.
    """
    _ = beta_spy  # retained in signature for uniform sleeve API
    n_t, n_s = panel.ret_matrix.shape
    if aci_width_ratio_mkt is not None:
        if aci_width_ratio_mkt.shape[0] != n_t:
            raise ValueError(
                f"aci_width_ratio_mkt length {aci_width_ratio_mkt.shape[0]} != dates length {n_t}"
            )
        aci_ratio = np.where(np.isfinite(aci_width_ratio_mkt), aci_width_ratio_mkt, 1.0)
    else:
        aci_ratio = np.where(np.isfinite(panel.rv5_rv22_ratio_spy), panel.rv5_rv22_ratio_spy, 1.0)

    spy_ret_10d = np.where(
        np.isfinite(panel.ret_10d[:, panel.spy_idx]), panel.ret_10d[:, panel.spy_idx], 0.0
    )
    s_vol = np.clip((aci_ratio - 1.05) / 0.35, 0.0, 1.5)
    s_vts = np.clip((1.01 - panel.vix_term_slope) / 0.10, 0.0, 1.5)
    s_dd = np.clip((-spy_ret_10d - 0.025) / 0.045, 0.0, 1.5)
    s_cred = np.clip(
        _causal_rolling_zscore_1d(panel.credit_stress_proxy, window=252, min_periods=63) / 2.0,
        0.0,
        1.5,
    )
    raw_stress = np.clip(
        0.65 * np.maximum(np.maximum(s_vol, s_vts), s_dd) + 0.35 * s_cred, 0.0, 1.5
    )
    gate = _hysteresis_gate(raw_stress, enter=enter_threshold, decay=decay)

    rv_slow = _slow_vol_2d(panel.rv_22d, span=42.0)
    w_raw = np.zeros((n_t, n_s), dtype=np.float64)

    # Long leg: non-equity macro crisis hedges with positive 20d/60d breakout momentum
    mcols = np.asarray(
        [panel.sym_to_idx[s] for s in E5_MACRO_HEDGE_BASKET if s in panel.sym_to_idx],
        dtype=np.int64,
    )
    if mcols.size > 0:
        rv_m = np.clip(rv_slow[:, mcols], 0.08, 1.50)
        mv = np.where(panel.is_investable[:, mcols] & np.isfinite(rv_m), 1.0 / rv_m, 0.0)
        z20 = np.divide(
            panel.ret_20d[:, mcols],
            rv_m * math.sqrt(20.0 / 252.0),
            out=np.zeros_like(rv_m),
            where=np.isfinite(rv_m),
        )
        z60 = np.divide(
            panel.ret_60d[:, mcols],
            rv_m * math.sqrt(60.0 / 252.0),
            out=np.zeros_like(rv_m),
            where=np.isfinite(rv_m),
        )
        trend_pos = np.tanh(np.maximum(0.0, z20) + np.maximum(0.0, z60))
        m_score = mv * trend_pos
        m_norm = np.sum(m_score, axis=1, keepdims=True)
        m_w = np.divide(m_score, m_norm, out=np.zeros_like(m_score), where=m_norm > 1e-8)
        w_raw[:, mcols] += hedge_weight * gate[:, None] * m_w

    # Short leg: confirmed breakdown risk assets strictly during acute stress
    scols = np.asarray(
        [panel.sym_to_idx[s] for s in E5_BREAKDOWN_SHORT_BASKET if s in panel.sym_to_idx],
        dtype=np.int64,
    )
    if scols.size > 0:
        acute = (panel.vix_term_slope < 1.00) | (spy_ret_10d < -0.035)
        rv_sh = np.clip(rv_slow[:, scols], 0.10, 1.50)
        sv = np.where(panel.is_investable[:, scols] & np.isfinite(rv_sh), 1.0 / rv_sh, 0.0)
        r5 = panel.ret_5d[:, scols]
        r20 = panel.ret_20d[:, scols]
        brk = acute[:, None] & np.isfinite(r5) & np.isfinite(r20) & (r5 < 0.0) & (r20 < 0.0)
        s_score = np.where(brk, sv, 0.0)
        s_norm = np.sum(s_score, axis=1, keepdims=True)
        s_w = np.divide(s_score, s_norm, out=np.zeros_like(s_score), where=s_norm > 1e-8)
        w_raw[:, scols] -= short_weight * gate[:, None] * s_w

    w_smooth = _ema_2d(w_raw, 6.0)
    return _gp_execute(
        w_smooth,
        panel.is_investable,
        rebal_k=rebal_k,
        gp_lam=gp_lam,
        min_delta=min_delta,
    )


def sleeve_daily_returns(
    weights: FloatArray,
    ret_matrix: FloatArray,
    *,
    rt_bps: float = 0.0,
) -> tuple[FloatArray, FloatArray]:
    """Compute net daily returns and daily L1 turnover for round-trip cost ``rt_bps``."""
    gross = np.sum(weights * ret_matrix, axis=1)
    prev_w = np.vstack([np.zeros((1, weights.shape[1]), dtype=np.float64), weights[:-1]])
    turnover = np.sum(np.abs(weights - prev_w), axis=1)
    cost = 0.5 * float(rt_bps) * 1e-4 * turnover
    return gross - cost, turnover


def evaluate_sleeve(
    weights: FloatArray,
    panel: MacroPanel,
    *,
    name: str,
    rt_bps_list: tuple[float, ...] = (0.0, 25.0, 50.0),
) -> dict[str, Any]:
    """Compute DEV (2010-2022) and VAL (2023-2024) standalone metrics for a sleeve."""
    dev_mask = panel.dates <= DEV_END_DATE.isoformat()
    val_mask = (panel.dates >= VAL_START_DATE.isoformat()) & (
        panel.dates <= VAL_END_DATE.isoformat()
    )
    spy_r = panel.ret_matrix[:, panel.spy_idx]

    out: dict[str, Any] = {"name": name}
    for split_label, mask in (("DEV", dev_mask), ("VAL", val_mask)):
        if not np.any(mask):
            continue
        split_res: dict[str, Any] = {}
        d_sub = panel.dates[mask]
        spy_sub = spy_r[mask]
        for bps in rt_bps_list:
            net_r, to = sleeve_daily_returns(weights, panel.ret_matrix, rt_bps=bps)
            r_sub = net_r[mask]
            to_sub = to[mask]
            capm = capm_alpha_beta(r_sub, spy_sub)
            skew, kurt = sample_skew_kurt(r_sub)
            split_res[f"bps_{int(bps)}"] = {
                "sharpe": annualized_sharpe(r_sub),
                "sortino": annualized_sortino(r_sub),
                "calmar": calmar_ratio(r_sub),
                "max_dd": max_drawdown(r_sub),
                "vol": annualized_vol(r_sub),
                "cagr": portfolio_summary(r_sub, d_sub)["cagr"],
                "skew": skew,
                "kurt": kurt,
                "capm_alpha_ann": capm["alpha_ann"],
                "capm_beta": capm["beta"],
                "capm_alpha_tstat": capm["alpha_tstat"],
                "ann_turnover": float(np.mean(to_sub) * 252.0),
                "avg_gross": float(np.mean(np.sum(np.abs(weights[mask]), axis=1))),
            }
        out[split_label] = split_res
    return out


def compute_corr_matrix(
    returns_by_name: dict[str, FloatArray],
    mask: BoolArray,
) -> dict[str, dict[str, float]]:
    names = list(returns_by_name.keys())
    mat = np.column_stack([returns_by_name[k][mask] for k in names])
    corr: FloatArray = np.asarray(np.corrcoef(mat, rowvar=False), dtype=np.float64)
    out: dict[str, dict[str, float]] = {}
    for i, ni in enumerate(names):
        out[ni] = {nj: float(corr[i, j]) for j, nj in enumerate(names)}
    return out


def compute_all_sleeves(
    *,
    split: str = "DEV_VAL",
    aci_width_ratio_mkt: FloatArray | None = None,
    parquet_path: Path = MACRO_PARQUET_PATH,
) -> tuple[MacroPanel, FloatArray, dict[str, FloatArray]]:
    """Compute E1, E4 (T1/T2/T3/T4), and E5 weight matrices cleanly for any authorized split."""
    panel = load_macro_panel(split=split, parquet_path=parquet_path)
    beta_spy = compute_rolling_spy_beta(panel.ret_1d_lag, panel.spy_idx)

    weights = {
        "E1": build_e1_weights(panel, beta_spy),
        "E4_T1": build_e4_weights(panel, beta_spy, tier="T1"),
        "E4_T2": build_e4_weights(panel, beta_spy, tier="T2"),
        "E4_T3": build_e4_weights(panel, beta_spy, tier="T3"),
        "E4_T4": build_e4_weights(panel, beta_spy, tier="T4"),
        "E5": build_e5_weights(panel, beta_spy, aci_width_ratio_mkt=aci_width_ratio_mkt),
    }
    return panel, beta_spy, weights


def _fmt_row(label: str, m: dict[str, Any]) -> str:
    return (
        f"  {label:12s} | SR={m['sharpe']:+6.3f} | Sort={m['sortino']:+6.3f} | "
        f"Cal={m['calmar']:+6.3f} | MDD={m['max_dd'] * 100:5.2f}% | "
        f"Vol={m['vol'] * 100:5.2f}% | Beta={m['capm_beta']:+5.2f} | "
        f"Skew={m['skew']:+5.2f} | Alpha={m['capm_alpha_ann'] * 100:+5.2f}% | "
        f"TO={m['ann_turnover']:4.1f}x"
    )


def main() -> None:
    V6_DATA_DIR.mkdir(parents=True, exist_ok=True)
    panel, beta_spy, weights = compute_all_sleeves(split="DEV_VAL")
    assert_no_sealed_access(panel.dates, split="DEV_VAL")

    np.savez_compressed(
        OUT_NPZ_PATH,
        dates=panel.dates.astype("U10"),
        symbols=panel.symbols.astype("U16"),
        ret_matrix=panel.ret_matrix.astype(np.float64),
        is_investable=panel.is_investable.astype(bool),
        beta_spy_matrix=beta_spy.astype(np.float64),
        weights_e1=weights["E1"].astype(np.float64),
        weights_e4_t1=weights["E4_T1"].astype(np.float64),
        weights_e4_t2=weights["E4_T2"].astype(np.float64),
        weights_e4_t3=weights["E4_T3"].astype(np.float64),
        weights_e4_t4=weights["E4_T4"].astype(np.float64),
        weights_e5=weights["E5"].astype(np.float64),
    )

    scorecards: dict[str, Any] = {}
    ret_25: dict[str, FloatArray] = {}
    for name, w in weights.items():
        scorecards[name] = evaluate_sleeve(w, panel, name=name)
        r25, _ = sleeve_daily_returns(w, panel.ret_matrix, rt_bps=25.0)
        ret_25[name] = r25

    dev_mask = panel.dates <= DEV_END_DATE.isoformat()
    val_mask = (panel.dates >= VAL_START_DATE.isoformat()) & (
        panel.dates <= VAL_END_DATE.isoformat()
    )
    corr_keys = {k: ret_25[k] for k in ("E1", "E4_T3", "E5")}
    corr_dev = compute_corr_matrix(corr_keys, dev_mask)
    corr_val = compute_corr_matrix(corr_keys, val_mask)
    corr_keys_t4 = {k: ret_25[k] for k in ("E1", "E4_T4", "E5")}
    corr_dev_t4 = compute_corr_matrix(corr_keys_t4, dev_mask)
    corr_val_t4 = compute_corr_matrix(corr_keys_t4, val_mask)

    summary = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "split": "DEV_VAL",
        "date_min": str(panel.dates[0]),
        "date_max": str(panel.dates[-1]),
        "n_days": int(panel.dates.size),
        "n_etfs": int(panel.symbols.size),
        "n_dev_days": int(np.sum(dev_mask)),
        "n_val_days": int(np.sum(val_mask)),
        "scorecards": scorecards,
        "corr_25bps_dev": corr_dev,
        "corr_25bps_val": corr_val,
        "corr_25bps_dev_t4": corr_dev_t4,
        "corr_25bps_val_t4": corr_val_t4,
    }
    OUT_SUMMARY_PATH.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    print(
        f"Saved {OUT_NPZ_PATH} and {OUT_SUMMARY_PATH} "
        f"({panel.dates.size} days: {panel.dates[0]} .. {panel.dates[-1]}, "
        f"{panel.symbols.size} ETFs)"
    )
    for split_label in ("DEV", "VAL"):
        print(f"\n=== {split_label} (0 / 25 / 50 bps) ===")
        for name in ("E1", "E4_T1", "E4_T2", "E4_T3", "E4_T4", "E5"):
            print(_fmt_row(f"{name}@0", scorecards[name][split_label]["bps_0"]))
            print(_fmt_row(f"{name}@25", scorecards[name][split_label]["bps_25"]))
            print(_fmt_row(f"{name}@50", scorecards[name][split_label]["bps_50"]))
    print("\n=== Correlation Matrix (25 bps, DEV, E4_T3) ===")
    for k, row in corr_dev.items():
        print(f"  {k:6s}: " + "  ".join(f"{j}={v:+.3f}" for j, v in row.items()))
    print("\n=== Correlation Matrix (25 bps, VAL, E4_T3) ===")
    for k, row in corr_val.items():
        print(f"  {k:6s}: " + "  ".join(f"{j}={v:+.3f}" for j, v in row.items()))
    print("\n=== Correlation Matrix (25 bps, DEV, E4_T4) ===")
    for k, row in corr_dev_t4.items():
        print(f"  {k:6s}: " + "  ".join(f"{j}={v:+.3f}" for j, v in row.items()))
    print("\n=== Correlation Matrix (25 bps, VAL, E4_T4) ===")
    for k, row in corr_val_t4.items():
        print(f"  {k:6s}: " + "  ".join(f"{j}={v:+.3f}" for j, v in row.items()))


if __name__ == "__main__":
    main()
