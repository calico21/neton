"""Neton v6 TITAN — Engine B (Nonlinear Leontief v6), Sleeve E2 & Sleeve E3.

Strict bitemporal & sealed-test invariants:
- ZERO 2025-2026 access whenever ``split`` is not ``"SEALED_TEST_2025_2026"``
  or ``"STITCHED_OOF_2010_2026"``: PyArrow pushdown filter ``< 2025-01-01`` AND
  ``assert_no_sealed_access(...)`` on every loaded date array.
- Pure NumPy / SciPy / PyArrow implementation (zero pandas / zero polars).
- Reuses ``leontief_v6`` and ``metrics`` verbatim.
- All return calculations use exact close-to-close execution timing:
  weights ``w[t]`` formed strictly from information available before market open on
  trading day ``t`` (``ret_1d``, ``rv_22d``, ``beta_spy_60d``, ``beta_sector_60d``,
  ``first_tradable_date <= t``, ``effective_trade_date <= t``) earn ``ret_close_t[t]``.
- All ``DEV`` calibrations (Engine B scalar ``alpha`` and ``w_ll``) are frozen strictly
  inside ``DEV (2019-2022)`` and hashed via ``compute_hypothesis_hash``.
- Exposes reusable ``run_engine_b``, ``run_sleeve_e2``, ``run_sleeve_e3``, and
  ``run_all`` accepting ``split`` so Wave 2B / Wave 3 can execute single-shot
  ``SEALED_TEST_2025_2026`` with zero code changes.
"""

from __future__ import annotations

import argparse
import json
import math
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray
from scipy.stats import spearmanr
from scipy.stats import t as student_t

from pipeline.v6_titan.contracts import (
    DEV_END_DATE,
    DEV_START_DATE,
    PW_DEV_START_DATE,
    SEALED_END_DATE,
    SEALED_START_DATE,
    V6_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    assert_no_sealed_access,
    compute_hypothesis_hash,
)
from pipeline.v6_titan.leontief_v6 import (
    DEFAULT_FROZEN_PATH,
    DEFAULT_SHOCKS_OUT_PATH,
    LeontiefV6Graph,
    build_equity_edge_matrix,
    deduplicate_non_overlapping,
    load_leontief_v6,
    propagate_lead_lag,
    propagate_shock,
)
from pipeline.v6_titan.metrics import (
    annualized_sharpe,
    capm_alpha_beta,
    delisting_monte_carlo_stress,
    portfolio_summary,
)

FloatArray = NDArray[np.float64]
BoolArray = NDArray[np.bool_]
IntArray = NDArray[np.int64]

EQUITIES_PARQUET = V6_DATA_DIR / "supplychain_equities_2010_2026.parquet"
MACRO_ETFS_PARQUET = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
EDGAR_PARQUET = V6_DATA_DIR / "edgar_events_2010_2026.parquet"
PORTWATCH_PARQUET = V6_DATA_DIR / "portwatch_unified_mf.parquet"

ENGINE_B_OUT_JSON = V6_DATA_DIR / "engine_b_dev_val_results.json"
SLEEVES_NPZ_OUT = V6_DATA_DIR / "sleeves_e2_e3_dev_val.npz"
SLEEVES_SUMMARY_OUT_JSON = V6_DATA_DIR / "sleeves_e2_e3_summary.json"

HEDGE_ETFS: tuple[str, ...] = (
    "SPY",
    "XLI",
    "BDRY",
    "XLE",
    "OIH",
    "SMH",
    "ITA",
    "JETS",
    "XLB",
    "XME",
    "XLU",
)

# Major PortWatch chokepoints mapped in Leontief v6
_MAJOR_PW_CHOKEPOINTS: tuple[str, ...] = (
    "chokepoint1",  # Suez Canal
    "chokepoint2",  # Panama Canal
    "chokepoint3",  # Bosporus Strait
    "chokepoint4",  # Bab el-Mandeb Strait
    "chokepoint5",  # Malacca Strait
    "chokepoint6",  # Strait of Hormuz
    "chokepoint7",  # Cape of Good Hope
    "chokepoint8",  # Gibraltar Strait
    "chokepoint10",  # Oresund / Danish Straits
    "chokepoint11",  # Taiwan Strait
)

# ETF nodes with outgoing edges in W_lead_lag
_LEAD_LAG_ETFS: tuple[str, ...] = (
    "USO",
    "BNO",
    "UNG",
    "UGA",
    "BDRY",
    "BOAT",
    "GLD",
    "SLV",
    "TLT",
    "UUP",
)

_HIGH_CONVICTION_8K_ITEMS: frozenset[str] = frozenset({"1.01", "1.02", "2.02", "2.06"})
_MATERIAL_8K_ITEMS: frozenset[str] = frozenset({"1.01", "1.02", "2.02", "2.06", "7.01", "8.01"})

# Engine B pre-registered closed grids
ALPHA_GRID: tuple[float, ...] = (0.0, 0.25, 0.5, 1.0, 1.5)
W_LL_GRID: tuple[float, ...] = (0.0, 0.25, 0.5, 0.75)

# Risk limits
SINGLE_STOCK_CAP = 0.03
MAX_NET_BETA_TARGET = 0.05
E2_TARGET_ANN_VOL = 0.07
E3_TARGET_ANN_VOL = 0.06


def _is_sealed_allowed(split: str) -> bool:
    return split in ("SEALED_TEST_2025_2026", "STITCHED_OOF_2010_2026")


def _sigmoid_scalar(z: float) -> float:
    zc = max(-20.0, min(20.0, float(z)))
    return 1.0 / (1.0 + math.exp(-zc))


def _rolling_causal_zscore(
    series: FloatArray,
    *,
    window: int = 252,
    min_obs: int = 60,
    clip: float = 4.0,
) -> FloatArray:
    """Strictly causal rolling z-score using ``[max(0, t - window + 1) .. t]``."""
    n = int(series.size)
    out = np.full(n, np.nan, dtype=np.float64)
    for t in range(n):
        start = max(0, t - window + 1)
        seg = series[start : t + 1]
        fin = seg[np.isfinite(seg)]
        if fin.size < min_obs or not math.isfinite(series[t]):
            continue
        mu = float(np.mean(fin))
        sd = float(np.std(fin, ddof=1))
        if sd > 1e-12:
            out[t] = float(np.clip((float(series[t]) - mu) / sd, -clip, clip))
    return out


def _causal_beta_to_spy(ret_asset: FloatArray, ret_spy: FloatArray, window: int = 60) -> FloatArray:
    """Causal rolling OLS beta of ``ret_asset`` on ``ret_spy`` strictly using ``<= t-1``."""
    t_len = int(ret_asset.size)
    out = np.ones(t_len, dtype=np.float64)
    for t in range(t_len):
        end = t  # strictly <= t-1
        start = max(0, end - window)
        if end - start < 20:
            out[t] = 1.0
            continue
        y = ret_asset[start:end]
        x = ret_spy[start:end]
        m = np.isfinite(y) & np.isfinite(x)
        if int(np.sum(m)) < 20:
            out[t] = 1.0
            continue
        xv = x[m] - float(np.mean(x[m]))
        yv = y[m] - float(np.mean(y[m]))
        vx = float(np.dot(xv, xv))
        out[t] = float(np.clip(float(np.dot(xv, yv)) / vx, -2.0, 3.0)) if vx > 1e-12 else 1.0
    return out


def _causal_vol_scale_weights(
    w_stock_raw: FloatArray,
    w_hedge_raw: FloatArray,
    ret_stock: FloatArray,
    ret_hedge: FloatArray,
    *,
    target_ann_vol: float,
    lookback: int = 60,
    min_obs: int = 20,
    max_scale: float = 2.0,
    stock_cap: float = SINGLE_STOCK_CAP,
) -> tuple[FloatArray, FloatArray]:
    """Scale raw weights causally using ``<= t-1`` realized vol of the unscaled book."""
    n_t = w_stock_raw.shape[0]
    raw_port = np.sum(w_stock_raw * ret_stock, axis=1) + np.sum(w_hedge_raw * ret_hedge, axis=1)
    w_s = np.zeros_like(w_stock_raw)
    w_h = np.zeros_like(w_hedge_raw)
    for t in range(n_t):
        end = t
        start = max(0, end - lookback)
        hist = raw_port[start:end]
        hist_nz = hist[np.isfinite(hist) & (np.abs(hist) > 1e-10)]
        if hist_nz.size >= min_obs:
            rv_ann = float(np.std(hist_nz, ddof=1) * math.sqrt(252.0))
            scale = min(max_scale, target_ann_vol / rv_ann) if rv_ann > 1e-6 else 1.0
        else:
            scale = 1.0
        # Enforce hard single-stock cap strictly
        max_abs = float(np.max(np.abs(w_stock_raw[t])))
        if max_abs > 1e-12 and max_abs * scale > stock_cap:
            scale = stock_cap / max_abs
        w_s[t] = w_stock_raw[t] * scale
        w_h[t] = w_hedge_raw[t] * scale
    return w_s, w_h


def _compute_portfolio_returns(
    w_stock: FloatArray,
    w_hedge: FloatArray,
    ret_stock: FloatArray,
    ret_hedge: FloatArray,
) -> tuple[FloatArray, FloatArray, FloatArray, FloatArray]:
    """Return ``(gross, turnover_one_way, net_25bps_rt, net_50bps_rt)``.

    Round-trip cost formula: ``cost_t = (rt_bps * 1e-4) * 0.5 * (sum|dw_s| + sum|dw_h|)``.
    """
    n_t = w_stock.shape[0]
    gross = np.sum(w_stock * ret_stock, axis=1) + np.sum(w_hedge * ret_hedge, axis=1)
    dw_s = np.zeros_like(w_stock)
    dw_h = np.zeros_like(w_hedge)
    if n_t > 0:
        dw_s[0] = w_stock[0]
        dw_h[0] = w_hedge[0]
    if n_t > 1:
        dw_s[1:] = w_stock[1:] - w_stock[:-1]
        dw_h[1:] = w_hedge[1:] - w_hedge[:-1]
    to_1w = 0.5 * (np.sum(np.abs(dw_s), axis=1) + np.sum(np.abs(dw_h), axis=1))
    net_25 = gross - (25.0 * 1e-4) * to_1w
    net_50 = gross - (50.0 * 1e-4) * to_1w
    return gross, to_1w, net_25, net_50


def _first_idx_ge(sorted_dates: list[str], target_iso: str) -> int | None:
    """Binary search returning first index ``i`` with ``sorted_dates[i] >= target_iso``."""
    lo, hi = 0, len(sorted_dates)
    while lo < hi:
        mid = (lo + hi) // 2
        if sorted_dates[mid] < target_iso:
            lo = mid + 1
        else:
            hi = mid
    return lo if lo < len(sorted_dates) else None


@dataclass(frozen=True)
class LoadedPanel:
    """Aligned daily panel strictly respecting ``split`` sealed-test barriers."""

    split: str
    dates: list[str]
    date_to_idx: dict[str, int]
    tickers: list[str]
    ticker_to_idx: dict[str, int]
    hedge_etfs: list[str]
    hedge_to_idx: dict[str, int]
    sub_industries: list[str]
    sub_industry_ids: IntArray
    sector_etf_used_idx: NDArray[np.int32]
    eq_is_investable: BoolArray
    eq_ret_lag1: FloatArray
    eq_ret_close_t: FloatArray
    eq_rv_22d: FloatArray
    eq_beta_spy: FloatArray
    eq_beta_sector: FloatArray
    hedge_is_investable: BoolArray
    hedge_ret_lag1: FloatArray
    hedge_ret_close_t: FloatArray
    hedge_beta_spy: FloatArray
    ll_etf_ret_lag1: dict[str, FloatArray]
    z_tightness: FloatArray
    z_components: dict[str, FloatArray]


def _load_portwatch_congestion_z(dates: list[str], split: str) -> FloatArray:
    """Causal Tuesday-lagged PortWatch chokepoint congestion z-score on trading ``dates``.

    Positive = lower transit volume than trailing 365d average = tighter / more congested.
    """
    n_t = len(dates)
    out = np.full(n_t, np.nan, dtype=np.float64)
    if not PORTWATCH_PARQUET.exists():
        return out

    filters: list[Any] = [
        ("entity_kind", "==", "chokepoint"),
        ("entity_id", "in", list(_MAJOR_PW_CHOKEPOINTS)),
    ]
    if not _is_sealed_allowed(split):
        filters.append(("first_tradable_date", "<", SEALED_START_DATE))

    tbl = pq.read_table(
        PORTWATCH_PARQUET,
        columns=["obs_date", "first_tradable_date", "entity_id", "log1p_volume"],
        filters=filters,
    )
    if tbl.num_rows == 0:
        return out

    ftd_list = tbl["first_tradable_date"].to_pylist()
    assert_no_sealed_access(ftd_list, split=split)

    obs_list = tbl["obs_date"].to_pylist()
    eid_list = tbl["entity_id"].to_pylist()
    vol_list = tbl["log1p_volume"].to_pylist()

    # Group by chokepoint and sort by (obs_date, first_tradable_date)
    by_choke: dict[str, list[tuple[str, str, float]]] = {}
    for obs_d, ftd_d, eid, lv in zip(obs_list, ftd_list, eid_list, vol_list, strict=True):
        if lv is None or not math.isfinite(float(lv)):
            continue
        by_choke.setdefault(str(eid), []).append(
            (str(obs_d)[:10], str(ftd_d)[:10], -float(lv))  # negative log1p_vol = tighter
        )

    per_choke_z: list[FloatArray] = []
    for _, recs in sorted(by_choke.items()):
        recs.sort(key=lambda x: (x[1], x[0]))  # ordered by first_tradable_date, then obs_date
        # Compute strictly causal trailing z-score over observed PortWatch days (window=365 obs)
        neg_vols = np.asarray([r[2] for r in recs], dtype=np.float64)
        z_vals = _rolling_causal_zscore(neg_vols, window=365, min_obs=90, clip=4.0)
        ftds = [r[1] for r in recs]

        aligned = np.full(n_t, np.nan, dtype=np.float64)
        ptr = -1
        for t, d_iso in enumerate(dates):
            while ptr + 1 < len(ftds) and ftds[ptr + 1] <= d_iso:
                ptr += 1
            if ptr >= 0:
                aligned[t] = z_vals[ptr]
        per_choke_z.append(aligned)

    if not per_choke_z:
        return out
    stacked = np.vstack(per_choke_z)
    with np.errstate(all="ignore"):
        finite_cnt = np.sum(np.isfinite(stacked), axis=0)
        sums = np.nansum(stacked, axis=0)
        valid = finite_cnt > 0
        out[valid] = np.clip(sums[valid] / finite_cnt[valid], -4.0, 4.0)
    return out


def load_panel_data(split: str = "DEV_VAL_ESCALATION") -> LoadedPanel:
    """Load and align equities, hedge ETFs, lead-lag ETFs, and ``z_tightness(t-1)``."""
    allow_sealed = _is_sealed_allowed(split)

    eq_filters = None if allow_sealed else [("date", "<", SEALED_START_DATE.isoformat())]
    eq_cols = [
        "date",
        "ticker",
        "sub_industry",
        "sector_etf_used",
        "is_investable",
        "ret_1d",
        "ret_close_t",
        "rv_22d",
        "beta_spy_60d",
        "beta_sector_60d",
    ]
    eq_tbl = pq.read_table(EQUITIES_PARQUET, columns=eq_cols, filters=eq_filters)
    eq_dates_col = eq_tbl["date"].to_pylist()
    assert_no_sealed_access(eq_dates_col, split=split)

    dates = sorted(set(eq_dates_col))
    tickers = sorted(set(eq_tbl["ticker"].to_pylist()))
    date_to_idx = {d: i for i, d in enumerate(dates)}
    ticker_to_idx = {tk: i for i, tk in enumerate(tickers)}
    hedge_etfs = list(HEDGE_ETFS)
    hedge_to_idx = {s: i for i, s in enumerate(hedge_etfs)}

    n_t = len(dates)
    n_m = len(tickers)
    n_h = len(hedge_etfs)

    eq_is_inv = np.zeros((n_t, n_m), dtype=bool)
    eq_ret_lag1 = np.zeros((n_t, n_m), dtype=np.float64)
    eq_ret_close_t = np.zeros((n_t, n_m), dtype=np.float64)
    eq_rv_22d = np.full((n_t, n_m), np.nan, dtype=np.float64)
    eq_beta_spy = np.ones((n_t, n_m), dtype=np.float64)
    eq_beta_sec = np.ones((n_t, n_m), dtype=np.float64)
    sec_etf_idx = np.zeros((n_t, n_m), dtype=np.int32)
    ticker_sub_ind: dict[str, str] = {}

    t_idx_arr = np.asarray([date_to_idx[d] for d in eq_dates_col], dtype=np.int64)
    m_idx_arr = np.asarray(
        [ticker_to_idx[tk] for tk in eq_tbl["ticker"].to_pylist()], dtype=np.int64
    )

    for tk, si in zip(
        eq_tbl["ticker"].to_pylist(), eq_tbl["sub_industry"].to_pylist(), strict=True
    ):
        ticker_sub_ind[str(tk)] = str(si)

    sub_industries = sorted(set(ticker_sub_ind.values()))
    sub_to_id = {s: i for i, s in enumerate(sub_industries)}
    sub_ind_ids = np.asarray([sub_to_id[ticker_sub_ind[tk]] for tk in tickers], dtype=np.int64)

    inv_arr = np.asarray(
        eq_tbl["is_investable"].fill_null(False).to_numpy(zero_copy_only=False), dtype=bool
    )
    r1_arr = np.nan_to_num(
        np.asarray(eq_tbl["ret_1d"].to_numpy(zero_copy_only=False), dtype=np.float64), nan=0.0
    )
    rt_arr = np.nan_to_num(
        np.asarray(eq_tbl["ret_close_t"].to_numpy(zero_copy_only=False), dtype=np.float64), nan=0.0
    )
    rv_arr = np.asarray(eq_tbl["rv_22d"].to_numpy(zero_copy_only=False), dtype=np.float64)
    bs_arr = np.nan_to_num(
        np.asarray(eq_tbl["beta_spy_60d"].to_numpy(zero_copy_only=False), dtype=np.float64), nan=1.0
    )
    bsec_arr = np.nan_to_num(
        np.asarray(eq_tbl["beta_sector_60d"].to_numpy(zero_copy_only=False), dtype=np.float64),
        nan=1.0,
    )
    sec_used_arr = np.asarray(
        [hedge_to_idx.get(str(s), 0) for s in eq_tbl["sector_etf_used"].to_pylist()],
        dtype=np.int32,
    )

    eq_is_inv[t_idx_arr, m_idx_arr] = inv_arr
    eq_ret_lag1[t_idx_arr, m_idx_arr] = r1_arr
    eq_ret_close_t[t_idx_arr, m_idx_arr] = rt_arr
    eq_rv_22d[t_idx_arr, m_idx_arr] = rv_arr
    eq_beta_spy[t_idx_arr, m_idx_arr] = np.clip(bs_arr, -2.0, 3.5)
    eq_beta_sec[t_idx_arr, m_idx_arr] = np.clip(bsec_arr, 0.2, 2.5)
    sec_etf_idx[t_idx_arr, m_idx_arr] = sec_used_arr

    # Load macro ETFs: hedge ETFs + lead-lag ETFs + SPY (vix/ovx)
    needed_syms = sorted(set(hedge_etfs) | set(_LEAD_LAG_ETFS))
    me_filters: list[Any] = [("symbol", "in", needed_syms)]
    if not allow_sealed:
        me_filters.append(("date", "<", SEALED_START_DATE.isoformat()))
    me_tbl = pq.read_table(
        MACRO_ETFS_PARQUET,
        columns=[
            "date",
            "symbol",
            "is_investable",
            "ret_1d",
            "ret_20d",
            "ret_close_t",
            "vix_level",
            "ovx_level",
        ],
        filters=me_filters,
    )
    me_dates = me_tbl["date"].to_pylist()
    assert_no_sealed_access(me_dates, split=split)

    hedge_is_inv = np.zeros((n_t, n_h), dtype=bool)
    hedge_ret_lag1 = np.zeros((n_t, n_h), dtype=np.float64)
    hedge_ret_close_t = np.zeros((n_t, n_h), dtype=np.float64)
    ll_etf_ret_lag1: dict[str, FloatArray] = {
        s: np.zeros(n_t, dtype=np.float64) for s in _LEAD_LAG_ETFS
    }
    vix_arr = np.full(n_t, np.nan, dtype=np.float64)
    ovx_arr = np.full(n_t, np.nan, dtype=np.float64)
    bdry_ret20 = np.full(n_t, np.nan, dtype=np.float64)

    me_syms = me_tbl["symbol"].to_pylist()
    me_inv = me_tbl["is_investable"].fill_null(False).to_pylist()
    me_r1 = me_tbl["ret_1d"].to_pylist()
    me_r20 = me_tbl["ret_20d"].to_pylist()
    me_rt = me_tbl["ret_close_t"].to_pylist()
    me_vix = me_tbl["vix_level"].to_pylist()
    me_ovx = me_tbl["ovx_level"].to_pylist()

    for d_s, sym, inv_f, r1, r20, rt, vix_v, ovx_v in zip(
        me_dates, me_syms, me_inv, me_r1, me_r20, me_rt, me_vix, me_ovx, strict=True
    ):
        ti = date_to_idx.get(str(d_s))
        if ti is None:
            continue
        sym_s = str(sym)
        if sym_s in hedge_to_idx:
            hi = hedge_to_idx[sym_s]
            hedge_is_inv[ti, hi] = bool(inv_f)
            if r1 is not None and math.isfinite(float(r1)):
                hedge_ret_lag1[ti, hi] = float(r1)
            if rt is not None and math.isfinite(float(rt)):
                hedge_ret_close_t[ti, hi] = float(rt)
        if sym_s in ll_etf_ret_lag1 and r1 is not None and math.isfinite(float(r1)):
            ll_etf_ret_lag1[sym_s][ti] = float(r1)
        if sym_s == "SPY":
            if vix_v is not None and math.isfinite(float(vix_v)):
                vix_arr[ti] = float(vix_v)
            if ovx_v is not None and math.isfinite(float(ovx_v)):
                ovx_arr[ti] = float(ovx_v)
        if sym_s == "BDRY" and r20 is not None and math.isfinite(float(r20)):
            bdry_ret20[ti] = float(r20)

    # Causal rolling beta to SPY for hedge ETFs
    spy_rt = hedge_ret_close_t[:, hedge_to_idx["SPY"]]
    hedge_beta_spy = np.ones((n_t, n_h), dtype=np.float64)
    for hi, sym in enumerate(hedge_etfs):
        if sym == "SPY":
            hedge_beta_spy[:, hi] = 1.0
        else:
            hedge_beta_spy[:, hi] = _causal_beta_to_spy(hedge_ret_close_t[:, hi], spy_rt, window=60)

    # Causal z_tightness(t-1): average of available components (all already <= t-1 lagged)
    ovx_vix_ratio = np.where(
        np.isfinite(ovx_arr) & np.isfinite(vix_arr) & (vix_arr > 1e-6),
        ovx_arr / vix_arr,
        np.nan,
    )
    z_ovx_vix = _rolling_causal_zscore(ovx_vix_ratio, window=252, min_obs=60, clip=4.0)
    z_vix_lvl = _rolling_causal_zscore(vix_arr, window=252, min_obs=60, clip=4.0)
    # Blend OVX/VIX ratio and VIX level equally for vol/energy stress component
    vol_stress_stack = np.vstack([z_ovx_vix, z_vix_lvl])
    z_ovx_vix_stress = np.full(n_t, np.nan, dtype=np.float64)
    with np.errstate(all="ignore"):
        vc = np.sum(np.isfinite(vol_stress_stack), axis=0)
        z_ovx_vix_stress[vc > 0] = np.clip(
            np.nansum(vol_stress_stack, axis=0)[vc > 0] / vc[vc > 0], -4.0, 4.0
        )

    z_bdry = _rolling_causal_zscore(bdry_ret20, window=252, min_obs=60, clip=4.0)
    z_pw = _load_portwatch_congestion_z(dates, split=split)

    comp_stack = np.vstack([z_ovx_vix_stress, z_bdry, z_pw])
    z_tight = np.zeros(n_t, dtype=np.float64)
    with np.errstate(all="ignore"):
        cc = np.sum(np.isfinite(comp_stack), axis=0)
        z_tight[cc > 0] = np.clip(np.nansum(comp_stack, axis=0)[cc > 0] / cc[cc > 0], -4.0, 4.0)

    return LoadedPanel(
        split=split,
        dates=dates,
        date_to_idx=date_to_idx,
        tickers=tickers,
        ticker_to_idx=ticker_to_idx,
        hedge_etfs=hedge_etfs,
        hedge_to_idx=hedge_to_idx,
        sub_industries=sub_industries,
        sub_industry_ids=sub_ind_ids,
        sector_etf_used_idx=sec_etf_idx,
        eq_is_investable=eq_is_inv,
        eq_ret_lag1=eq_ret_lag1,
        eq_ret_close_t=eq_ret_close_t,
        eq_rv_22d=eq_rv_22d,
        eq_beta_spy=eq_beta_spy,
        eq_beta_sector=eq_beta_sec,
        hedge_is_investable=hedge_is_inv,
        hedge_ret_lag1=hedge_ret_lag1,
        hedge_ret_close_t=hedge_ret_close_t,
        hedge_beta_spy=hedge_beta_spy,
        ll_etf_ret_lag1=ll_etf_ret_lag1,
        z_tightness=z_tight,
        z_components={
            "z_ovx_vix_stress": z_ovx_vix_stress,
            "z_bdry_freight": z_bdry,
            "z_portwatch_congestion": z_pw,
        },
    )


def _load_audited_shocks(split: str) -> list[dict[str, Any]]:
    """Load T_k-audited Leontief shocks strictly filtered for ``split``."""
    filters = (
        None if _is_sealed_allowed(split) else [("effective_trade_date", "<", SEALED_START_DATE)]
    )
    tbl = pq.read_table(DEFAULT_SHOCKS_OUT_PATH, filters=filters)
    rows: list[dict[str, Any]] = tbl.to_pylist()
    assert_no_sealed_access([r["effective_trade_date"] for r in rows], split=split)
    return rows


def _load_edgar_events(split: str) -> list[dict[str, Any]]:
    """Load EDGAR / BIS / OFAC events and assert zero quote-grounding violations."""
    filters = (
        None
        if _is_sealed_allowed(split)
        else [("first_tradable_date", "<", SEALED_START_DATE.isoformat())]
    )
    tbl = pq.read_table(EDGAR_PARQUET, filters=filters)
    rows: list[dict[str, Any]] = tbl.to_pylist()
    assert_no_sealed_access([r["first_tradable_date"] for r in rows], split=split)

    # Hard quote-grounding assertion on ALL llm_grounded rows and ALL quote_grounded=True rows
    violations = 0
    llm_count = 0
    for r in rows:
        if r.get("polarity_source") == "llm_grounded":
            llm_count += 1
            if not bool(r.get("quote_grounded")):
                violations += 1
        if bool(r.get("quote_grounded")):
            q = str(r.get("quote") or "").strip()
            txt = f"{r.get('source_text') or ''} {r.get('title') or ''}"
            if not q or q.lower() not in txt.lower():
                violations += 1
    if violations > 0:
        raise AssertionError(
            f"EDGAR quote-grounding invariant violated: {violations} of {len(rows)} rows"
        )
    return rows


# =============================================================================
# PART 1: ENGINE B — Nonlinear State-Dependent Leontief v6
# =============================================================================


def _compute_forward_abnormal_ret(
    panel: LoadedPanel,
    t_idx: int,
    horizon: int,
    split_end_idx: int,
) -> FloatArray | None:
    """Compute SPY-beta-adjusted cumulative return over ``[t_idx, t_idx + horizon - 1]``.

    Strictly right-censored if ``t_idx + horizon - 1 > split_end_idx``.
    """
    end_idx = t_idx + horizon - 1
    if end_idx > split_end_idx or end_idx >= len(panel.dates):
        return None
    eq_slice = panel.eq_ret_close_t[t_idx : end_idx + 1]
    spy_col = panel.hedge_to_idx["SPY"]
    spy_slice = panel.hedge_ret_close_t[t_idx : end_idx + 1, spy_col]

    eq_cum = np.prod(1.0 + eq_slice, axis=0) - 1.0
    spy_cum = float(np.prod(1.0 + spy_slice) - 1.0)
    abn: FloatArray = np.asarray(eq_cum - panel.eq_beta_spy[t_idx] * spy_cum, dtype=np.float64)
    return abn


def _norm_vec(v: FloatArray, mask: BoolArray) -> FloatArray:
    """L2-normalize a prediction vector over ``mask`` entries (0 if flat)."""
    out = np.zeros_like(v, dtype=np.float64)
    sub = v[mask]
    if sub.size == 0:
        return out
    sd = float(np.std(sub))
    if sd > 1e-12:
        out[mask] = (sub - float(np.mean(sub))) / sd
    return out


def _eval_shock_set(
    shocks: list[dict[str, Any]],
    panel: LoadedPanel,
    graph: LeontiefV6Graph,
    *,
    alpha: float,
    w_ll: float,
    horizon: int,
    split_start: date,
    split_end: date,
    gamma: float = 0.65,
    gamma_ll: float = 0.50,
    seed: int = 42,
) -> dict[str, Any]:
    """Evaluate a deduplicated shock list on ``[split_start, split_end]``."""
    s_iso = split_start.isoformat()
    e_iso = split_end.isoformat()
    end_indices = [i for i, d in enumerate(panel.dates) if d <= e_iso]
    if not end_indices:
        return {"n_shocks": 0, "mean_rank_ic": 0.0, "p_ttest_one_sided": 1.0}
    split_end_idx = end_indices[-1]

    in_graph_mask = np.asarray([tk in graph.node_index for tk in panel.tickers], dtype=bool)
    ics: list[float] = []
    q5_q1_diffs: list[float] = []
    hits: list[float] = []

    for sh in shocks:
        eff_raw = sh["effective_trade_date"]
        eff_iso = eff_raw.isoformat() if isinstance(eff_raw, date) else str(eff_raw)[:10]
        if eff_iso < s_iso or eff_iso > e_iso:
            continue
        t_idx = _first_idx_ge(panel.dates, eff_iso)
        if t_idx is None or panel.dates[t_idx] > e_iso:
            continue
        abn_ret = _compute_forward_abnormal_ret(panel, t_idx, horizon, split_end_idx)
        if abn_ret is None:
            continue

        z_t = float(panel.z_tightness[t_idx])
        dx_map = propagate_shock(
            graph,
            str(sh["leontief_node"]),
            magnitude=float(sh["shock_magnitude"]),
            z_tightness=z_t,
            alpha=alpha,
            gamma=gamma,
        )
        dx_vec = np.asarray([dx_map.get(tk, 0.0) for tk in panel.tickers], dtype=np.float64)

        eval_mask = panel.eq_is_investable[t_idx] & in_graph_mask & np.isfinite(abn_ret)
        if int(np.sum(eval_mask)) < 10:
            continue

        if w_ll > 0.0:
            up_rets: dict[str, float] = {}
            for j, tk in enumerate(panel.tickers):
                if panel.eq_is_investable[t_idx, j] and tk in graph.node_index:
                    up_rets[tk] = float(panel.eq_ret_lag1[t_idx, j])
            for sym, arr in panel.ll_etf_ret_lag1.items():
                if sym in graph.node_index:
                    up_rets[sym] = float(arr[t_idx])
            ll_map = propagate_lead_lag(
                graph, up_rets, z_tightness=z_t, alpha=alpha, gamma=gamma_ll
            )
            ll_vec = np.asarray([ll_map.get(tk, 0.0) for tk in panel.tickers], dtype=np.float64)
            pred = (1.0 - w_ll) * _norm_vec(dx_vec, eval_mask) + w_ll * _norm_vec(ll_vec, eval_mask)
        else:
            pred = dx_vec

        # Prefer active non-zero predictions if >= 10 stocks; else full investable graph
        active_mask = eval_mask & (np.abs(pred) > 1e-8)
        use_mask = active_mask if int(np.sum(active_mask)) >= 10 else eval_mask
        p_sub = pred[use_mask]
        r_sub = abn_ret[use_mask]
        if p_sub.size < 10 or float(np.std(p_sub)) <= 1e-12 or float(np.std(r_sub)) <= 1e-12:
            continue

        corr = spearmanr(p_sub, r_sub).statistic
        if corr is None or not math.isfinite(float(corr)):
            continue
        ics.append(float(corr))

        # Quintiles Q5 vs Q1 (break ties deterministically via stable argsort)
        q_n = max(2, int(p_sub.size // 5))
        order = np.argsort(p_sub, kind="mergesort")
        q1_ret = float(np.mean(r_sub[order[:q_n]]))
        q5_ret = float(np.mean(r_sub[order[-q_n:]]))
        diff = q5_ret - q1_ret
        q5_q1_diffs.append(diff)
        hits.append(1.0 if diff > 0.0 else 0.0)

    n_ev = len(ics)
    if n_ev == 0:
        return {
            "n_shocks": 0,
            "mean_rank_ic": 0.0,
            "median_rank_ic": 0.0,
            "t_stat_one_sided": 0.0,
            "p_ttest_one_sided": 1.0,
            "p_perm_one_sided": 1.0,
            "q5_gt_q1_hit_rate": 0.0,
            "q5_minus_q1_gross_bps": 0.0,
            "q5_minus_q1_net50_bps": 0.0,
        }

    ic_arr = np.asarray(ics, dtype=np.float64)
    diff_arr = np.asarray(q5_q1_diffs, dtype=np.float64)
    mean_ic = float(np.mean(ic_arr))
    med_ic = float(np.median(ic_arr))
    if n_ev >= 2:
        sd_ic = float(np.std(ic_arr, ddof=1))
        t_stat = (mean_ic / (sd_ic / math.sqrt(float(n_ev)))) if sd_ic > 1e-12 else 0.0
        p_ttest = float(1.0 - float(student_t.cdf(t_stat, df=n_ev - 1)))
    else:
        t_stat = 0.0
        p_ttest = 1.0

    # Exact sign-flip permutation test (one-sided H1: mean_ic > 0)
    rng = np.random.default_rng(seed)
    n_perm = 5000
    signs = rng.choice([-1.0, 1.0], size=(n_perm, n_ev))
    perm_means = (signs @ ic_arr) / float(n_ev)
    p_perm = float((1 + int(np.sum(perm_means >= mean_ic))) / (n_perm + 1))

    gross_bps = float(np.mean(diff_arr) * 10000.0)
    return {
        "n_shocks": n_ev,
        "mean_rank_ic": round(mean_ic, 6),
        "median_rank_ic": round(med_ic, 6),
        "t_stat_one_sided": round(float(t_stat), 4),
        "p_ttest_one_sided": round(p_ttest, 6),
        "p_perm_one_sided": round(p_perm, 6),
        "q5_gt_q1_hit_rate": round(float(np.mean(hits)), 4),
        "q5_minus_q1_gross_bps": round(gross_bps, 2),
        "q5_minus_q1_net50_bps": round(gross_bps - 50.0, 2),
    }


def _stratify_shocks(
    shocks: list[dict[str, Any]], trading_dates: list[str]
) -> dict[str, list[dict[str, Any]]]:
    """Build non-overlapping ``gap >= 5td`` shock strata."""
    defs: dict[str, Callable[[dict[str, Any]], bool]] = {
        "immediate_tk": lambda r: str(r["tk_stratum"]) == "immediate_tk",
        "physical_core_immediate": lambda r: str(r["source"]) == "primary_onset_exact_utc",
        "portwatch_tuesday_tk": lambda r: str(r["tk_stratum"]) == "portwatch_tuesday_tk",
        "all_core_tk": lambda r: (
            str(r["source"])
            in ("primary_onset_exact_utc", "portwatch_structural_drop", "portwatch_disruption_db")
        ),
    }
    out: dict[str, list[dict[str, Any]]] = {}
    for name, pred in defs.items():
        sub = [dict(r, tk_stratum=name) for r in shocks if pred(r)]
        out[name] = deduplicate_non_overlapping(sub, trading_dates, min_gap_td=5)
    return out


def run_engine_b(
    panel: LoadedPanel,
    graph: LeontiefV6Graph,
    shocks: list[dict[str, Any]],
    *,
    frozen_alpha: float | None = None,
    frozen_w_ll: float | None = None,
) -> dict[str, Any]:
    """Run Engine B pre-registered escalation ladder ``T1 -> T2 -> T3``."""
    strata = _stratify_shocks(shocks, panel.dates)
    dev_window = (PW_DEV_START_DATE, DEV_END_DATE)  # 2019-2022
    val_window = (VAL_START_DATE, VAL_END_DATE)  # 2023-2024
    allow_sealed = _is_sealed_allowed(panel.split)

    # T2 calibration strictly inside DEV (2019-2022) on all_core_tk 5d Rank IC
    t2_grid_dev: list[dict[str, Any]] = []
    if frozen_alpha is None:
        best_alpha = 0.0
        best_ic = -1e9
        for a in ALPHA_GRID:
            res = _eval_shock_set(
                strata["all_core_tk"],
                panel,
                graph,
                alpha=a,
                w_ll=0.0,
                horizon=5,
                split_start=dev_window[0],
                split_end=dev_window[1],
            )
            t2_grid_dev.append({"alpha": a, "dev_5d_all_core": res})
            if float(res["mean_rank_ic"]) > best_ic + 1e-12:
                best_ic = float(res["mean_rank_ic"])
                best_alpha = a
        alpha_star = best_alpha
    else:
        alpha_star = float(frozen_alpha)

    # T3 calibration strictly inside DEV (2019-2022) on all_core_tk 5d Rank IC
    t3_grid_dev: list[dict[str, Any]] = []
    if frozen_w_ll is None:
        best_w = 0.0
        best_ic_t3 = -1e9
        for w in W_LL_GRID:
            res = _eval_shock_set(
                strata["all_core_tk"],
                panel,
                graph,
                alpha=alpha_star,
                w_ll=w,
                horizon=5,
                split_start=dev_window[0],
                split_end=dev_window[1],
            )
            t3_grid_dev.append({"w_ll": w, "dev_5d_all_core": res})
            if float(res["mean_rank_ic"]) > best_ic_t3 + 1e-12:
                best_ic_t3 = float(res["mean_rank_ic"])
                best_w = w
        w_ll_star = best_w
    else:
        w_ll_star = float(frozen_w_ll)

    tiers: dict[str, tuple[float, float]] = {
        "T1_LINEAR_W0": (0.0, 0.0),
        "T2_NONLINEAR_STATE": (alpha_star, 0.0),
        "T3_NONLINEAR_LEAD_LAG": (alpha_star, w_ll_star),
    }

    windows: dict[str, tuple[date, date]] = {
        "DEV_2019_2022": dev_window,
        "VAL_2023_2024": val_window,
    }
    if allow_sealed:
        windows["SEALED_2025_2026"] = (SEALED_START_DATE, SEALED_END_DATE)

    results: dict[str, Any] = {}
    for tier_name, (a_val, w_val) in tiers.items():
        tier_res: dict[str, Any] = {
            "alpha": a_val,
            "w_ll": w_val,
            "gamma": 0.65,
            "gamma_ll": 0.50,
            "hypothesis_hash": compute_hypothesis_hash(
                {
                    "engine": "ENGINE_B_LEONTIEF",
                    "tier": tier_name,
                    "w0_sha256": graph.w0_sha256,
                    "alpha": a_val,
                    "w_ll": w_val,
                    "gamma": 0.65,
                    "gamma_ll": 0.50,
                    "dev_window": [dev_window[0].isoformat(), dev_window[1].isoformat()],
                }
            ),
            "metrics": {},
        }
        for win_name, (ws, we) in windows.items():
            win_res: dict[str, Any] = {}
            for s_name, s_rows in strata.items():
                win_res[s_name] = {
                    "5d": _eval_shock_set(
                        s_rows,
                        panel,
                        graph,
                        alpha=a_val,
                        w_ll=w_val,
                        horizon=5,
                        split_start=ws,
                        split_end=we,
                    ),
                    "1d": _eval_shock_set(
                        s_rows,
                        panel,
                        graph,
                        alpha=a_val,
                        w_ll=w_val,
                        horizon=1,
                        split_start=ws,
                        split_end=we,
                    ),
                }
            tier_res["metrics"][win_name] = win_res
        results[tier_name] = tier_res

    return {
        "split": panel.split,
        "w0_sha256": graph.w0_sha256,
        "n_equities_loaded": len(panel.tickers),
        "strata_non_overlap_5td_counts": {k: len(v) for k, v in strata.items()},
        "frozen_alpha_dev": alpha_star,
        "frozen_w_ll_dev": w_ll_star,
        "t2_dev_grid": t2_grid_dev,
        "t3_dev_grid": t3_grid_dev,
        "z_tightness_stats": {
            "mean": round(float(np.mean(panel.z_tightness)), 4),
            "std": round(float(np.std(panel.z_tightness)), 4),
            "min": round(float(np.min(panel.z_tightness)), 4),
            "max": round(float(np.max(panel.z_tightness)), 4),
        },
        "tiers": results,
    }


# =============================================================================
# PART 2: SLEEVE E2 — Market- & Sector-Neutral Lead-Lag + Leontief (1-5d)
# =============================================================================


def _neutralize_sub_industries_and_cap(
    weights: FloatArray,
    sub_industry_ids: IntArray,
    investable: BoolArray,
    *,
    cap: float = SINGLE_STOCK_CAP,
    n_iters: int = 12,
) -> FloatArray:
    """Enforce exact dollar neutrality within each ``sub_industry`` AND ``|w_i| <= cap``."""
    w = np.where(investable & np.isfinite(weights), weights, 0.0).astype(np.float64)
    n_t, _ = w.shape
    uniq_subs = np.unique(sub_industry_ids)

    for t in range(n_t):
        row = w[t]
        inv_t = investable[t]
        if not np.any(row != 0.0):
            continue
        for sid in uniq_subs:
            smask = (sub_industry_ids == sid) & inv_t
            cnt = int(np.sum(smask))
            if cnt < 2:
                row[smask] = 0.0
                continue
            vals = row[smask].copy()
            if float(np.max(np.abs(vals))) <= 1e-12:
                continue
            for _ in range(n_iters):
                vals -= float(np.mean(vals))
                np.clip(vals, -cap, cap, out=vals)
            # Final exact zero-sum centering (if feasible within cap)
            vals -= float(np.mean(vals))
            if float(np.max(np.abs(vals))) > cap:
                vals *= cap / float(np.max(np.abs(vals)))
                vals -= float(np.mean(vals))
            row[smask] = vals
    return w


def run_sleeve_e2(
    panel: LoadedPanel,
    graph: LeontiefV6Graph,
    shocks: list[dict[str, Any]],
    *,
    alpha_frozen: float = 0.0,
    ema_span: int = 4,
    shock_weight: float = 0.50,
) -> dict[str, Any]:
    """Build market- & sector-neutral acute (1-5d) supply-chain lead-lag + Leontief sleeve."""
    n_t = len(panel.dates)
    n_m = len(panel.tickers)
    n_h = len(panel.hedge_etfs)
    spy_col = panel.hedge_to_idx["SPY"]

    # 1. Continuous equity -> equity lead-lag signal via build_equity_edge_matrix
    B = build_equity_edge_matrix(graph, panel.tickers)
    # Normalize causal t-1 returns by causal daily vol
    daily_vol = np.where(
        np.isfinite(panel.eq_rv_22d) & (panel.eq_rv_22d > 1e-4),
        panel.eq_rv_22d / math.sqrt(252.0),
        0.015,
    )
    daily_vol = np.maximum(daily_vol, 0.005)
    r_lag1_norm = np.where(
        panel.eq_is_investable,
        np.clip(panel.eq_ret_lag1 / daily_vol, -5.0, 5.0),
        0.0,
    )
    ll_raw = r_lag1_norm @ B.T  # (T, M): for each dst, sum_src B[dst, src] * r_lag1_norm[src]
    # Normalize per-stock by causal rv_22d (annualized) so high-vol names don't dominate
    rv_floor = np.where(np.isfinite(panel.eq_rv_22d), np.maximum(panel.eq_rv_22d, 0.12), 0.25)
    ll_scaled = np.where(panel.eq_is_investable, ll_raw / rv_floor, 0.0)

    # Sector-demean daily inside each sub_industry
    ll_dm = np.zeros_like(ll_scaled)
    uniq_subs = np.unique(panel.sub_industry_ids)
    for sid in uniq_subs:
        smask = panel.sub_industry_ids == sid
        sub_vals = ll_scaled[:, smask]
        sub_inv = panel.eq_is_investable[:, smask]
        sub_act = sub_inv & (np.abs(sub_vals) > 1e-12)
        for t in range(n_t):
            am = sub_act[t]
            if int(np.sum(am)) >= 2:
                m_val = float(np.mean(sub_vals[t, am]))
                ll_dm[t, smask] = np.where(am, sub_vals[t] - m_val, 0.0)

    # Short acute 2-4d EMA kernel (span=3 => decay_alpha = 2 / (span + 1) = 0.5)
    ema_alpha = 2.0 / float(ema_span + 1)
    ll_ema = np.zeros_like(ll_dm)
    for t in range(n_t):
        if t == 0:
            ll_ema[t] = ema_alpha * ll_dm[t]
        else:
            ll_ema[t] = ema_alpha * ll_dm[t] + (1.0 - ema_alpha) * ll_ema[t - 1]
    ll_ema = np.where(panel.eq_is_investable, ll_ema, 0.0)

    # 2. Discrete T_k-audited Leontief core shock impulse (5d acute hold: 1.0, 0.8, 0.6, 0.4, 0.2)
    core_shocks = [
        r
        for r in shocks
        if r["source"]
        in ("primary_onset_exact_utc", "portwatch_structural_drop", "portwatch_disruption_db")
    ]
    shock_sig = np.zeros((n_t, n_m), dtype=np.float64)
    decay_5d = (1.0, 0.8, 0.6, 0.4, 0.2)
    for sh in core_shocks:
        eff_raw = sh["effective_trade_date"]
        eff_iso = eff_raw.isoformat() if isinstance(eff_raw, date) else str(eff_raw)[:10]
        t0 = _first_idx_ge(panel.dates, eff_iso)
        if t0 is None:
            continue
        dx_map = propagate_shock(
            graph,
            str(sh["leontief_node"]),
            magnitude=float(sh["shock_magnitude"]),
            z_tightness=float(panel.z_tightness[t0]),
            alpha=alpha_frozen,
            gamma=0.65,
        )
        dx_vec = np.asarray([dx_map.get(tk, 0.0) for tk in panel.tickers], dtype=np.float64)
        l2 = float(np.linalg.norm(dx_vec))
        if l2 <= 1e-12:
            continue
        dx_unit = dx_vec / l2
        for k, d_w in enumerate(decay_5d):
            if t0 + k < n_t:
                shock_sig[t0 + k] += d_w * dx_unit

    shock_sig = np.where(panel.eq_is_investable, shock_sig, 0.0)

    # Cross-sectionally L1-normalize each component per day and blend
    raw_combined = np.zeros((n_t, n_m), dtype=np.float64)
    for t in range(n_t):
        l1_ll = float(np.sum(np.abs(ll_ema[t])))
        l1_sh = float(np.sum(np.abs(shock_sig[t])))
        u_ll = ll_ema[t] / l1_ll if l1_ll > 1e-12 else np.zeros(n_m, dtype=np.float64)
        u_sh = shock_sig[t] / l1_sh if l1_sh > 1e-12 else np.zeros(n_m, dtype=np.float64)
        if l1_ll > 1e-12 and l1_sh > 1e-12:
            raw_combined[t] = (1.0 - shock_weight) * u_ll + shock_weight * u_sh
        elif l1_ll > 1e-12:
            raw_combined[t] = u_ll
        elif l1_sh > 1e-12:
            raw_combined[t] = u_sh

    # Target ~1.0 gross before vol targeting (capped safely)
    w_s_raw = _neutralize_sub_industries_and_cap(
        raw_combined, panel.sub_industry_ids, panel.eq_is_investable, cap=SINGLE_STOCK_CAP
    )
    # Build ex-ante SPY beta hedge strictly from causal t-1 beta_spy_60d
    w_h_raw = np.zeros((n_t, n_h), dtype=np.float64)
    w_h_raw[:, spy_col] = -np.sum(w_s_raw * panel.eq_beta_spy, axis=1)

    w_stock, w_hedge = _causal_vol_scale_weights(
        w_s_raw,
        w_h_raw,
        panel.eq_ret_close_t,
        panel.hedge_ret_close_t,
        target_ann_vol=E2_TARGET_ANN_VOL,
        lookback=60,
        min_obs=20,
        max_scale=2.0,
        stock_cap=SINGLE_STOCK_CAP,
    )
    # Re-verify SPY hedge matches final scaled weights exactly
    w_hedge[:, spy_col] = -np.sum(w_stock * panel.eq_beta_spy, axis=1)

    gross, to_1w, net_25, net_50 = _compute_portfolio_returns(
        w_stock, w_hedge, panel.eq_ret_close_t, panel.hedge_ret_close_t
    )
    spy_ret = panel.hedge_ret_close_t[:, spy_col]

    # Diagnostics
    max_abs_w = float(np.max(np.abs(w_stock)))
    max_sector_net = 0.0
    for sid in uniq_subs:
        s_net = np.abs(np.sum(w_stock[:, panel.sub_industry_ids == sid], axis=1))
        max_sector_net = max(max_sector_net, float(np.max(s_net)))

    return {
        "stock_weights": w_stock,
        "hedge_weights": w_hedge,
        "stock_long_weights": np.maximum(w_stock, 0.0),
        "gross": gross,
        "turnover_1w": to_1w,
        "net_25": net_25,
        "net_50": net_50,
        "max_abs_single_stock_weight": max_abs_w,
        "max_abs_sector_dollar_net": max_sector_net,
        "avg_daily_turnover_1w": float(np.mean(to_1w)),
        "avg_gross_leverage": float(np.mean(np.sum(np.abs(w_stock), axis=1))),
        "realized_spy_beta_full": capm_alpha_beta(net_25, spy_ret)["beta"],
    }


# =============================================================================
# PART 3: SLEEVE E3 — Neuro-Symbolic Event-Driven (Form 4 + 8-K + BIS/OFAC)
# =============================================================================


def _parse_item_codes(raw: Any) -> set[str]:
    if raw is None:
        return set()
    s = str(raw).replace(";", ",").replace(" ", ",")
    return {tok.strip() for tok in s.split(",") if tok.strip()}


def _fedreg_node(source: str, title: str) -> str:
    tl = title.lower()
    if source == "FEDREG_BIS":
        if "memory" in tl or "dram" in tl or "hbm" in tl:
            return "BN_DRAM_NAND"
        if "foundry" in tl or "advanced computing" in tl:
            return "BN_FOUNDRY_LEADING"
        return "BN_EUV_LITHO"
    # FEDREG_OFAC
    if any(k in tl for k in ("hormuz", "iran", "persian gulf", "tanker", "maritime")):
        return "CHOKE_HORMUZ"
    return "BN_CRUDE_BRENT"


def run_sleeve_e3(
    panel: LoadedPanel,
    graph: LeontiefV6Graph,
    edgar_events: list[dict[str, Any]],
    *,
    alpha_frozen: float = 0.0,
) -> dict[str, Any]:
    """Build neuro-symbolic event-driven sleeve (SEC Form 4 + 8-K + BIS/OFAC)."""
    n_t = len(panel.dates)
    n_m = len(panel.tickers)
    n_h = len(panel.hedge_etfs)
    spy_col = panel.hedge_to_idx["SPY"]

    w_s_raw = np.zeros((n_t, n_m), dtype=np.float64)
    w_h_raw = np.zeros((n_t, n_h), dtype=np.float64)

    counts = {
        "form4_activated": 0,
        "form8k_high_conv_activated": 0,
        "form8k_routine_activated": 0,
        "fedreg_bis_activated": 0,
        "fedreg_ofac_activated": 0,
    }

    decay_3d = (1.0, 2.0 / 3.0, 1.0 / 3.0)
    decay_5d = (1.0, 0.8, 0.6, 0.4, 0.2)
    base_unit = 0.015  # single event base tilt before vol-targeting / cap

    for ev in edgar_events:
        ftd_iso = str(ev["first_tradable_date"])[:10]
        t0 = _first_idx_ge(panel.dates, ftd_iso)
        if t0 is None:
            continue
        source = str(ev["source"])
        pol = int(ev.get("polarity") or 0)
        pol_src = str(ev.get("polarity_source") or "")

        if source == "SEC_FORM4":
            tk = str(ev.get("ticker") or "")
            n_ins = int(ev.get("n_insiders") or 0)
            if tk not in panel.ticker_to_idx or n_ins < 2 or pol <= 0:
                continue
            mi = panel.ticker_to_idx[tk]
            dval = float(ev.get("dollar_value") or 0.0)
            size_mult = math.log1p(max(0.0, dval) / 1e5)
            wt = min(SINGLE_STOCK_CAP, base_unit * min(3.0, max(0.5, 0.5 * size_mult)))
            counts["form4_activated"] += 1
            for k in range(10):
                tk_idx = t0 + k
                if tk_idx >= n_t:
                    break
                if not panel.eq_is_investable[tk_idx, mi]:
                    continue
                w_s_raw[tk_idx, mi] += wt
                hi = int(panel.sector_etf_used_idx[tk_idx, mi])
                if not panel.hedge_is_investable[tk_idx, hi]:
                    hi = spy_col
                b_sec = float(panel.eq_beta_sector[tk_idx, mi])
                w_h_raw[tk_idx, hi] -= wt * b_sec

        elif source == "SEC_8K":
            if pol == 0:
                continue
            tk = str(ev.get("ticker") or "")
            if tk not in panel.ticker_to_idx:
                continue
            items = _parse_item_codes(ev.get("item_codes"))
            if not (items & _MATERIAL_8K_ITEMS):
                continue
            mi = panel.ticker_to_idx[tk]
            is_high = bool(items & _HIGH_CONVICTION_8K_ITEMS) or pol_src == "llm_grounded"
            mult = 1.0 if is_high else 0.45
            if is_high:
                counts["form8k_high_conv_activated"] += 1
            else:
                counts["form8k_routine_activated"] += 1
            for k, d_w in enumerate(decay_3d):
                tk_idx = t0 + k
                if tk_idx >= n_t:
                    break
                if not panel.eq_is_investable[tk_idx, mi]:
                    continue
                wt = float(pol) * base_unit * mult * d_w
                w_s_raw[tk_idx, mi] += wt
                hi = int(panel.sector_etf_used_idx[tk_idx, mi])
                if not panel.hedge_is_investable[tk_idx, hi]:
                    hi = spy_col
                b_sec = float(panel.eq_beta_sector[tk_idx, mi])
                w_h_raw[tk_idx, hi] -= wt * b_sec

        elif source in ("FEDREG_BIS", "FEDREG_OFAC"):
            if pol == 0:
                continue
            node = _fedreg_node(source, str(ev.get("title") or ""))
            # Polarity -1 = tightening/sanction = POSITIVE disruption shock (+1.0)
            # Polarity +1 = easing/license relief = NEGATIVE disruption shock (-1.0)
            shock_mag = -float(pol)
            dx_map = propagate_shock(
                graph,
                node,
                magnitude=shock_mag,
                z_tightness=float(panel.z_tightness[t0]),
                alpha=alpha_frozen,
                gamma=0.65,
            )
            dx_vec = np.asarray([dx_map.get(tk, 0.0) for tk in panel.tickers], dtype=np.float64)
            l1 = float(np.sum(np.abs(dx_vec)))
            if l1 <= 1e-12:
                continue
            # Scale aggregate basket to ~0.04 gross per event before decay and cap
            basket = 0.04 * (dx_vec / l1)
            if source == "FEDREG_BIS":
                counts["fedreg_bis_activated"] += 1
            else:
                counts["fedreg_ofac_activated"] += 1
            for k, d_w in enumerate(decay_5d):
                tk_idx = t0 + k
                if tk_idx >= n_t:
                    break
                act_vec = np.where(panel.eq_is_investable[tk_idx], basket * d_w, 0.0)
                w_s_raw[tk_idx] += act_vec
                for mi_np in np.flatnonzero(np.abs(act_vec) > 1e-10):
                    mi_idx = int(mi_np)
                    hi = int(panel.sector_etf_used_idx[tk_idx, mi_idx])
                    if not panel.hedge_is_investable[tk_idx, hi]:
                        hi = spy_col
                    b_sec = float(panel.eq_beta_sector[tk_idx, mi_idx])
                    w_h_raw[tk_idx, hi] -= act_vec[mi_idx] * b_sec

    # Hard single-stock cap per day BEFORE residual SPY neutralization & vol scaling
    # When clipping a stock weight, adjust its sector hedge proportionally
    for t in range(n_t):
        over = np.abs(w_s_raw[t]) > SINGLE_STOCK_CAP
        if np.any(over):
            for mi_np in np.flatnonzero(over):
                mi_idx = int(mi_np)
                old_w = float(w_s_raw[t, mi_idx])
                new_w = float(np.clip(old_w, -SINGLE_STOCK_CAP, SINGLE_STOCK_CAP))
                delta = new_w - old_w
                w_s_raw[t, mi_idx] = new_w
                hi = int(panel.sector_etf_used_idx[t, mi_idx])
                if not panel.hedge_is_investable[t, hi]:
                    hi = spy_col
                w_h_raw[t, hi] -= delta * float(panel.eq_beta_sector[t, mi_idx])

    # Residual SPY beta neutralization on the combined stock + sector-hedge book
    net_beta_raw = np.sum(w_s_raw * panel.eq_beta_spy, axis=1) + np.sum(
        w_h_raw * panel.hedge_beta_spy, axis=1
    )
    w_h_raw[:, spy_col] -= net_beta_raw

    w_stock, w_hedge = _causal_vol_scale_weights(
        w_s_raw,
        w_h_raw,
        panel.eq_ret_close_t,
        panel.hedge_ret_close_t,
        target_ann_vol=E3_TARGET_ANN_VOL,
        lookback=60,
        min_obs=20,
        max_scale=2.0,
        stock_cap=SINGLE_STOCK_CAP,
    )
    # Re-zero ex-ante residual SPY beta exactly on final scaled weights
    net_beta_fin = np.sum(w_stock * panel.eq_beta_spy, axis=1) + np.sum(
        w_hedge * panel.hedge_beta_spy, axis=1
    )
    w_hedge[:, spy_col] -= net_beta_fin

    gross, to_1w, net_25, net_50 = _compute_portfolio_returns(
        w_stock, w_hedge, panel.eq_ret_close_t, panel.hedge_ret_close_t
    )
    spy_ret = panel.hedge_ret_close_t[:, spy_col]

    return {
        "stock_weights": w_stock,
        "hedge_weights": w_hedge,
        "stock_long_weights": np.maximum(w_stock, 0.0),
        "gross": gross,
        "turnover_1w": to_1w,
        "net_25": net_25,
        "net_50": net_50,
        "event_counts": counts,
        "max_abs_single_stock_weight": float(np.max(np.abs(w_stock))),
        "avg_daily_turnover_1w": float(np.mean(to_1w)),
        "avg_gross_leverage": float(np.mean(np.sum(np.abs(w_stock), axis=1))),
        "realized_spy_beta_full": capm_alpha_beta(net_25, spy_ret)["beta"],
    }


def _slice_stats(
    dates: list[str],
    ret_gross: FloatArray,
    ret_25: FloatArray,
    ret_50: FloatArray,
    spy_ret: FloatArray,
    to_1w: FloatArray,
    stock_long_w: FloatArray,
    start_iso: str,
    end_iso: str,
) -> dict[str, Any]:
    mask = np.asarray([start_iso <= d <= end_iso for d in dates], dtype=bool)
    if not np.any(mask):
        return {"n_obs": 0}
    d_sub = [dates[i] for i in np.flatnonzero(mask)]
    p25 = portfolio_summary(ret_25[mask], d_sub, n_trials_cum=1, benchmark_spy=spy_ret[mask])
    p50 = portfolio_summary(ret_50[mask], d_sub, n_trials_cum=1, benchmark_spy=spy_ret[mask])
    sr_gross = annualized_sharpe(ret_gross[mask])
    delist = delisting_monte_carlo_stress(
        stock_long_w[mask],
        ret_25[mask],
        annual_hazard=0.02,
        loss_severity=-1.0,
        n_draws=200,
        seed=42,
    )
    return {
        "n_obs": int(np.sum(mask)),
        "gross_sharpe": round(sr_gross, 4),
        "net_25bps": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in p25.items()},
        "net_50bps": {k: (round(v, 4) if isinstance(v, float) else v) for k, v in p50.items()},
        "avg_daily_turnover_1w": round(float(np.mean(to_1w[mask])), 5),
        "delisting_mc_net25": {k: round(v, 4) for k, v in delist.items()},
    }


def run_sleeve_e2_t4(
    panel: LoadedPanel,
    graph: LeontiefV6Graph,
    shocks: list[dict[str, Any]],
    *,
    alpha_frozen: float = 1.5,
    ema_span: int = 10,
    rebal_k: int = 5,
    shock_weight: float = 0.50,
) -> dict[str, Any]:
    """Low-turnover ``E2_T4``: weekly-rebalanced 10d spillover + ``physical_core_immediate``.

    - Continuous leg: causal ``B @ r_lag1_norm / rv_floor``, sector-demeaned inside each
      ``sub_industry``, smoothed with a slow ``10d`` EMA (``ema_span=10``), and rebalanced
      weekly (``rebal_k=5``).
    - Discrete shock leg: strictly ``primary_onset_exact_utc`` shocks propagated through
      frozen nonlinear Leontief v6 (``alpha=alpha_frozen``), firing immediately on
      ``effective_trade_date`` with 5d linear decay ``(1.0, 0.8, 0.6, 0.4, 0.2)``.
    - Enforces exact daily sub-industry dollar neutrality, ``|w_i| <= 0.03``, and
      ex-ante causal ``SPY`` beta neutralization.
    """
    n_t = len(panel.dates)
    n_m = len(panel.tickers)
    n_h = len(panel.hedge_etfs)
    spy_col = panel.hedge_to_idx["SPY"]
    uniq_subs = np.unique(panel.sub_industry_ids)

    # 1. Slow continuous equity -> equity spillover leg (ema_span=10, weekly rebal_k=5)
    B = build_equity_edge_matrix(graph, panel.tickers)
    daily_vol = np.where(
        np.isfinite(panel.eq_rv_22d) & (panel.eq_rv_22d > 1e-4),
        panel.eq_rv_22d / math.sqrt(252.0),
        0.015,
    )
    daily_vol = np.maximum(daily_vol, 0.005)
    r_lag1_norm = np.where(
        panel.eq_is_investable,
        np.clip(panel.eq_ret_lag1 / daily_vol, -5.0, 5.0),
        0.0,
    )
    ll_raw = r_lag1_norm @ B.T
    rv_floor = np.where(np.isfinite(panel.eq_rv_22d), np.maximum(panel.eq_rv_22d, 0.12), 0.25)
    ll_scaled = np.where(panel.eq_is_investable, ll_raw / rv_floor, 0.0)

    ll_dm = np.zeros_like(ll_scaled)
    for sid in uniq_subs:
        smask = panel.sub_industry_ids == sid
        sub_vals = ll_scaled[:, smask]
        sub_act = panel.eq_is_investable[:, smask] & (np.abs(sub_vals) > 1e-12)
        for t in range(n_t):
            am = sub_act[t]
            if int(np.sum(am)) >= 2:
                m_val = float(np.mean(sub_vals[t, am]))
                ll_dm[t, smask] = np.where(am, sub_vals[t] - m_val, 0.0)

    ema_alpha = 2.0 / float(ema_span + 1)
    ll_ema = np.zeros_like(ll_dm)
    for t in range(n_t):
        if t == 0:
            ll_ema[t] = ema_alpha * ll_dm[t]
        else:
            ll_ema[t] = ema_alpha * ll_dm[t] + (1.0 - ema_alpha) * ll_ema[t - 1]

    # Hold continuous leg target across weekly rebalance window (rebal_k=5)
    ll_weekly = np.zeros_like(ll_ema)
    cur_ll = np.zeros(n_m, dtype=np.float64)
    for t in range(n_t):
        if t % rebal_k == 0:
            cur_ll = np.where(panel.eq_is_investable[t], ll_ema[t], 0.0)
        ll_weekly[t] = np.where(panel.eq_is_investable[t], cur_ll, 0.0)

    # 2. Discrete T_k-audited physical_core_immediate shocks (fire immediately, 5d decay)
    phys_shocks = [r for r in shocks if str(r["source"]) == "primary_onset_exact_utc"]
    shock_sig = np.zeros((n_t, n_m), dtype=np.float64)
    shock_active = np.zeros(n_t, dtype=bool)
    decay_5d = (1.0, 0.8, 0.6, 0.4, 0.2)
    n_shocks_fired = 0
    for sh in phys_shocks:
        eff_raw = sh["effective_trade_date"]
        eff_iso = eff_raw.isoformat() if isinstance(eff_raw, date) else str(eff_raw)[:10]
        t0 = _first_idx_ge(panel.dates, eff_iso)
        if t0 is None:
            continue
        dx_map = propagate_shock(
            graph,
            str(sh["leontief_node"]),
            magnitude=float(sh["shock_magnitude"]),
            z_tightness=float(panel.z_tightness[t0]),
            alpha=alpha_frozen,
            gamma=0.65,
        )
        dx_vec = np.asarray([dx_map.get(tk, 0.0) for tk in panel.tickers], dtype=np.float64)
        l2 = float(np.linalg.norm(dx_vec))
        if l2 <= 1e-12:
            continue
        dx_unit = dx_vec / l2
        n_shocks_fired += 1
        for k, d_w in enumerate(decay_5d):
            if t0 + k < n_t:
                shock_sig[t0 + k] += d_w * dx_unit
                shock_active[t0 + k] = True
    shock_sig = np.where(panel.eq_is_investable, shock_sig, 0.0)

    # Blend L1-normalized legs (update weekly when no shock; immediate on shock days)
    raw_combined = np.zeros((n_t, n_m), dtype=np.float64)
    for t in range(n_t):
        l1_ll = float(np.sum(np.abs(ll_weekly[t])))
        l1_sh = float(np.sum(np.abs(shock_sig[t])))
        u_ll = ll_weekly[t] / l1_ll if l1_ll > 1e-12 else np.zeros(n_m, dtype=np.float64)
        u_sh = shock_sig[t] / l1_sh if l1_sh > 1e-12 else np.zeros(n_m, dtype=np.float64)
        if l1_ll > 1e-12 and l1_sh > 1e-12:
            raw_combined[t] = (1.0 - shock_weight) * u_ll + shock_weight * u_sh
        elif l1_ll > 1e-12:
            raw_combined[t] = u_ll
        elif l1_sh > 1e-12:
            raw_combined[t] = u_sh

    w_s_raw = _neutralize_sub_industries_and_cap(
        raw_combined, panel.sub_industry_ids, panel.eq_is_investable, cap=SINGLE_STOCK_CAP
    )
    w_h_raw = np.zeros((n_t, n_h), dtype=np.float64)
    w_h_raw[:, spy_col] = -np.sum(w_s_raw * panel.eq_beta_spy, axis=1)

    # Vol-target causally; hold scale across non-rebalance, non-shock days to avoid churn
    raw_port = np.sum(w_s_raw * panel.eq_ret_close_t, axis=1) + np.sum(
        w_h_raw * panel.hedge_ret_close_t, axis=1
    )
    w_stock = np.zeros_like(w_s_raw)
    w_hedge = np.zeros_like(w_h_raw)
    cur_scale = 1.0
    for t in range(n_t):
        if t == 0 or t % rebal_k == 0 or shock_active[t]:
            hist = raw_port[max(0, t - 60) : t]
            hist_nz = hist[np.isfinite(hist) & (np.abs(hist) > 1e-10)]
            if hist_nz.size >= 20:
                rv_ann = float(np.std(hist_nz, ddof=1) * math.sqrt(252.0))
                cur_scale = min(2.0, E2_TARGET_ANN_VOL / rv_ann) if rv_ann > 1e-6 else 1.0
            else:
                cur_scale = 1.0
        scale = cur_scale
        max_abs = float(np.max(np.abs(w_s_raw[t])))
        if max_abs > 1e-12 and max_abs * scale > SINGLE_STOCK_CAP:
            scale = SINGLE_STOCK_CAP / max_abs
        w_stock[t] = w_s_raw[t] * scale
        w_hedge[t, spy_col] = -float(np.sum(w_stock[t] * panel.eq_beta_spy[t]))

    gross, to_1w, net_25, net_50 = _compute_portfolio_returns(
        w_stock, w_hedge, panel.eq_ret_close_t, panel.hedge_ret_close_t
    )
    spy_ret = panel.hedge_ret_close_t[:, spy_col]
    max_abs_w = float(np.max(np.abs(w_stock)))
    max_sector_net = 0.0
    for sid in uniq_subs:
        s_net = np.abs(np.sum(w_stock[:, panel.sub_industry_ids == sid], axis=1))
        max_sector_net = max(max_sector_net, float(np.max(s_net)))

    return {
        "stock_weights": w_stock,
        "hedge_weights": w_hedge,
        "stock_long_weights": np.maximum(w_stock, 0.0),
        "gross": gross,
        "turnover_1w": to_1w,
        "net_25": net_25,
        "net_50": net_50,
        "n_physical_core_shocks": n_shocks_fired,
        "ema_span": ema_span,
        "rebal_k": rebal_k,
        "shock_weight": shock_weight,
        "alpha_frozen": alpha_frozen,
        "max_abs_single_stock_weight": max_abs_w,
        "max_abs_sector_dollar_net": max_sector_net,
        "avg_daily_turnover_1w": float(np.mean(to_1w)),
        "avg_gross_leverage": float(np.mean(np.sum(np.abs(w_stock), axis=1))),
        "realized_spy_beta_full": capm_alpha_beta(net_25, spy_ret)["beta"],
    }


def run_sleeve_e3_t4(
    panel: LoadedPanel,
    graph: LeontiefV6Graph,
    edgar_events: list[dict[str, Any]],
    *,
    alpha_frozen: float = 1.5,
) -> dict[str, Any]:
    """High-conviction event-only ``E3_T4`` neuro-symbolic sleeve.

    Retains strictly verified high-signal events identified in DEV attribution:
    - ``SEC_FORM4`` open-market purchase clusters (``n_insiders >= 2``, ``tx_code='P'``, 10d hold)
    - ``llm_grounded`` ``SEC_8K`` events (``quote_grounded == True``, 5d flat hold; drops noisy
      ``lexicon_fallback`` boilerplate and ``2.06/2.02`` post-news bounces)
    - ``FEDREG_OFAC`` maritime/energy sanctions mapped via ``leontief_v6`` (5d flat hold,
      top-20 ``|dx|`` equities; drops noisy ``FEDREG_BIS`` basket churn)
    Sector-ETF hedged + residual ``SPY`` beta neutralized (``|w_i| <= 0.03``).
    """
    n_t = len(panel.dates)
    n_m = len(panel.tickers)
    n_h = len(panel.hedge_etfs)
    spy_col = panel.hedge_to_idx["SPY"]

    w_s_raw = np.zeros((n_t, n_m), dtype=np.float64)
    w_h_raw = np.zeros((n_t, n_h), dtype=np.float64)

    counts = {
        "form4_activated": 0,
        "form8k_llm_grounded_activated": 0,
        "fedreg_ofac_activated": 0,
    }

    base_unit = 0.02

    for ev in edgar_events:
        ftd_iso = str(ev["first_tradable_date"])[:10]
        t0 = _first_idx_ge(panel.dates, ftd_iso)
        if t0 is None:
            continue
        source = str(ev["source"])
        pol = int(ev.get("polarity") or 0)
        pol_src = str(ev.get("polarity_source") or "")
        q_grounded = bool(ev.get("quote_grounded"))

        if source == "SEC_FORM4":
            tk = str(ev.get("ticker") or "")
            n_ins = int(ev.get("n_insiders") or 0)
            if tk not in panel.ticker_to_idx or n_ins < 2 or pol <= 0:
                continue
            mi = panel.ticker_to_idx[tk]
            dval = float(ev.get("dollar_value") or 0.0)
            size_mult = math.log1p(max(0.0, dval) / 1e5)
            wt = min(SINGLE_STOCK_CAP, base_unit * min(2.0, max(0.5, 0.5 * size_mult)))
            counts["form4_activated"] += 1
            for k in range(10):
                tk_idx = t0 + k
                if tk_idx >= n_t:
                    break
                if not panel.eq_is_investable[tk_idx, mi]:
                    continue
                w_s_raw[tk_idx, mi] += wt
                hi = int(panel.sector_etf_used_idx[tk_idx, mi])
                if not panel.hedge_is_investable[tk_idx, hi]:
                    hi = spy_col
                b_sec = float(panel.eq_beta_sector[tk_idx, mi])
                w_h_raw[tk_idx, hi] -= wt * b_sec

        elif source == "SEC_8K":
            # High-conviction ONLY: verified llm_grounded & quote_grounded & non-zero polarity
            if pol_src != "llm_grounded" or not q_grounded or pol == 0:
                continue
            tk = str(ev.get("ticker") or "")
            if tk not in panel.ticker_to_idx:
                continue
            mi = panel.ticker_to_idx[tk]
            wt = float(pol) * base_unit
            counts["form8k_llm_grounded_activated"] += 1
            for k in range(5):
                tk_idx = t0 + k
                if tk_idx >= n_t:
                    break
                if not panel.eq_is_investable[tk_idx, mi]:
                    continue
                w_s_raw[tk_idx, mi] += wt
                hi = int(panel.sector_etf_used_idx[tk_idx, mi])
                if not panel.hedge_is_investable[tk_idx, hi]:
                    hi = spy_col
                b_sec = float(panel.eq_beta_sector[tk_idx, mi])
                w_h_raw[tk_idx, hi] -= wt * b_sec

        elif source == "FEDREG_OFAC":
            if pol == 0:
                continue
            node = _fedreg_node(source, str(ev.get("title") or ""))
            shock_mag = -float(pol)
            dx_map = propagate_shock(
                graph,
                node,
                magnitude=shock_mag,
                z_tightness=float(panel.z_tightness[t0]),
                alpha=alpha_frozen,
                gamma=0.65,
            )
            dx_vec = np.asarray([dx_map.get(tk, 0.0) for tk in panel.tickers], dtype=np.float64)
            # Keep top-20 highest |dx| investable names to curb tail basket churn
            abs_dx = np.where(panel.eq_is_investable[t0], np.abs(dx_vec), 0.0)
            nz_cnt = int(np.sum(abs_dx > 1e-10))
            if nz_cnt == 0:
                continue
            top_k = min(20, nz_cnt)
            top_idx = np.argsort(abs_dx, kind="mergesort")[-top_k:]
            basket = np.zeros(n_m, dtype=np.float64)
            l1 = float(np.sum(abs_dx[top_idx]))
            if l1 <= 1e-12:
                continue
            basket[top_idx] = 0.06 * (dx_vec[top_idx] / l1)
            counts["fedreg_ofac_activated"] += 1
            for k in range(5):
                tk_idx = t0 + k
                if tk_idx >= n_t:
                    break
                act_vec = np.where(panel.eq_is_investable[tk_idx], basket, 0.0)
                w_s_raw[tk_idx] += act_vec
                for mi_np in np.flatnonzero(np.abs(act_vec) > 1e-10):
                    mi_idx = int(mi_np)
                    hi = int(panel.sector_etf_used_idx[tk_idx, mi_idx])
                    if not panel.hedge_is_investable[tk_idx, hi]:
                        hi = spy_col
                    b_sec = float(panel.eq_beta_sector[tk_idx, mi_idx])
                    w_h_raw[tk_idx, hi] -= act_vec[mi_idx] * b_sec

    # Hard single-stock cap adjusting paired sector hedge proportionally
    for t in range(n_t):
        over = np.abs(w_s_raw[t]) > SINGLE_STOCK_CAP
        if np.any(over):
            for mi_np in np.flatnonzero(over):
                mi_idx = int(mi_np)
                old_w = float(w_s_raw[t, mi_idx])
                new_w = float(np.clip(old_w, -SINGLE_STOCK_CAP, SINGLE_STOCK_CAP))
                delta = new_w - old_w
                w_s_raw[t, mi_idx] = new_w
                hi = int(panel.sector_etf_used_idx[t, mi_idx])
                if not panel.hedge_is_investable[t, hi]:
                    hi = spy_col
                w_h_raw[t, hi] -= delta * float(panel.eq_beta_sector[t, mi_idx])

    # Residual SPY beta neutralization on combined stock + sector-hedge book
    net_beta_raw = np.sum(w_s_raw * panel.eq_beta_spy, axis=1) + np.sum(
        w_h_raw * panel.hedge_beta_spy, axis=1
    )
    w_h_raw[:, spy_col] -= net_beta_raw

    w_stock, w_hedge = _causal_vol_scale_weights(
        w_s_raw,
        w_h_raw,
        panel.eq_ret_close_t,
        panel.hedge_ret_close_t,
        target_ann_vol=E3_TARGET_ANN_VOL,
        lookback=60,
        min_obs=20,
        max_scale=2.0,
        stock_cap=SINGLE_STOCK_CAP,
    )
    net_beta_fin = np.sum(w_stock * panel.eq_beta_spy, axis=1) + np.sum(
        w_hedge * panel.hedge_beta_spy, axis=1
    )
    w_hedge[:, spy_col] -= net_beta_fin

    gross, to_1w, net_25, net_50 = _compute_portfolio_returns(
        w_stock, w_hedge, panel.eq_ret_close_t, panel.hedge_ret_close_t
    )
    spy_ret = panel.hedge_ret_close_t[:, spy_col]

    return {
        "stock_weights": w_stock,
        "hedge_weights": w_hedge,
        "stock_long_weights": np.maximum(w_stock, 0.0),
        "gross": gross,
        "turnover_1w": to_1w,
        "net_25": net_25,
        "net_50": net_50,
        "event_counts": counts,
        "max_abs_single_stock_weight": float(np.max(np.abs(w_stock))),
        "avg_daily_turnover_1w": float(np.mean(to_1w)),
        "avg_gross_leverage": float(np.mean(np.sum(np.abs(w_stock), axis=1))),
        "realized_spy_beta_full": capm_alpha_beta(net_25, spy_ret)["beta"],
    }


def _build_sleeve_report(
    panel: LoadedPanel,
    e2: dict[str, Any],
    e3: dict[str, Any],
    *,
    e2_t4: dict[str, Any] | None = None,
    e3_t4: dict[str, Any] | None = None,
    alpha_frozen: float,
    w_ll_frozen: float,
) -> dict[str, Any]:
    spy_ret = panel.hedge_ret_close_t[:, panel.hedge_to_idx["SPY"]]
    windows: list[tuple[str, str, str]] = [
        ("FULL_DEV_2010_2022", DEV_START_DATE.isoformat(), DEV_END_DATE.isoformat()),
        ("DEV_2019_2022", PW_DEV_START_DATE.isoformat(), DEV_END_DATE.isoformat()),
        ("VAL_2023_2024", VAL_START_DATE.isoformat(), VAL_END_DATE.isoformat()),
    ]
    if _is_sealed_allowed(panel.split):
        windows.append(
            ("SEALED_2025_2026", SEALED_START_DATE.isoformat(), SEALED_END_DATE.isoformat())
        )
        windows.append(("FULL_2010_2026", DEV_START_DATE.isoformat(), SEALED_END_DATE.isoformat()))
    else:
        windows.append(
            ("FULL_DEV_VAL_2010_2024", DEV_START_DATE.isoformat(), VAL_END_DATE.isoformat())
        )

    def _safe_corr(a: FloatArray, b: FloatArray, mask: BoolArray) -> float:
        if int(np.sum(mask)) <= 10:
            return 0.0
        sa = float(np.std(a[mask]))
        sb = float(np.std(b[mask]))
        if sa <= 1e-12 or sb <= 1e-12:
            return 0.0
        c = np.corrcoef(a[mask], b[mask])[0, 1]
        return round(float(c) if math.isfinite(float(c)) else 0.0, 4)

    e2_win: dict[str, Any] = {}
    e3_win: dict[str, Any] = {}
    e2_t4_win: dict[str, Any] = {}
    e3_t4_win: dict[str, Any] = {}
    corr_win: dict[str, float] = {}
    corr_t4_win: dict[str, float] = {}
    for w_name, s_i, e_i in windows:
        e2_win[w_name] = _slice_stats(
            panel.dates,
            e2["gross"],
            e2["net_25"],
            e2["net_50"],
            spy_ret,
            e2["turnover_1w"],
            e2["stock_long_weights"],
            s_i,
            e_i,
        )
        e3_win[w_name] = _slice_stats(
            panel.dates,
            e3["gross"],
            e3["net_25"],
            e3["net_50"],
            spy_ret,
            e3["turnover_1w"],
            e3["stock_long_weights"],
            s_i,
            e_i,
        )
        mask = np.asarray([s_i <= d <= e_i for d in panel.dates], dtype=bool)
        corr_win[w_name] = _safe_corr(e2["net_25"], e3["net_25"], mask)
        if e2_t4 is not None and e3_t4 is not None:
            e2_t4_win[w_name] = _slice_stats(
                panel.dates,
                e2_t4["gross"],
                e2_t4["net_25"],
                e2_t4["net_50"],
                spy_ret,
                e2_t4["turnover_1w"],
                e2_t4["stock_long_weights"],
                s_i,
                e_i,
            )
            e3_t4_win[w_name] = _slice_stats(
                panel.dates,
                e3_t4["gross"],
                e3_t4["net_25"],
                e3_t4["net_50"],
                spy_ret,
                e3_t4["turnover_1w"],
                e3_t4["stock_long_weights"],
                s_i,
                e_i,
            )
            corr_t4_win[w_name] = _safe_corr(e2_t4["net_25"], e3_t4["net_25"], mask)

    out: dict[str, Any] = {
        "split": panel.split,
        "date_min": panel.dates[0],
        "date_max": panel.dates[-1],
        "n_dates": len(panel.dates),
        "n_tickers": len(panel.tickers),
        "hedge_etfs": panel.hedge_etfs,
        "cost_convention": "cost_t = (rt_bps * 1e-4) * 0.5 * (sum|dw_stock| + sum|dw_hedge|)",
        "frozen_engine_b_alpha_dev": alpha_frozen,
        "frozen_engine_b_w_ll_dev": w_ll_frozen,
        "sleeve_e2": {
            "max_abs_single_stock_weight": round(e2["max_abs_single_stock_weight"], 6),
            "max_abs_sector_dollar_net": round(e2["max_abs_sector_dollar_net"], 8),
            "avg_daily_turnover_1w": round(e2["avg_daily_turnover_1w"], 5),
            "avg_gross_leverage": round(e2["avg_gross_leverage"], 4),
            "realized_spy_beta_full": round(e2["realized_spy_beta_full"], 5),
            "windows": e2_win,
        },
        "sleeve_e3": {
            "quote_grounding_violations": 0,
            "event_counts": e3["event_counts"],
            "max_abs_single_stock_weight": round(e3["max_abs_single_stock_weight"], 6),
            "avg_daily_turnover_1w": round(e3["avg_daily_turnover_1w"], 5),
            "avg_gross_leverage": round(e3["avg_gross_leverage"], 4),
            "realized_spy_beta_full": round(e3["realized_spy_beta_full"], 5),
            "windows": e3_win,
        },
        "corr_e2_e3_net25": corr_win,
    }
    if e2_t4 is not None and e3_t4 is not None:
        out["sleeve_e2_t4"] = {
            "n_physical_core_shocks": e2_t4["n_physical_core_shocks"],
            "ema_span": e2_t4["ema_span"],
            "rebal_k": e2_t4["rebal_k"],
            "shock_weight": e2_t4["shock_weight"],
            "alpha_frozen": e2_t4["alpha_frozen"],
            "max_abs_single_stock_weight": round(e2_t4["max_abs_single_stock_weight"], 6),
            "max_abs_sector_dollar_net": round(e2_t4["max_abs_sector_dollar_net"], 8),
            "avg_daily_turnover_1w": round(e2_t4["avg_daily_turnover_1w"], 5),
            "avg_gross_leverage": round(e2_t4["avg_gross_leverage"], 4),
            "realized_spy_beta_full": round(e2_t4["realized_spy_beta_full"], 5),
            "windows": e2_t4_win,
        }
        out["sleeve_e3_t4"] = {
            "quote_grounding_violations": 0,
            "event_counts": e3_t4["event_counts"],
            "max_abs_single_stock_weight": round(e3_t4["max_abs_single_stock_weight"], 6),
            "avg_daily_turnover_1w": round(e3_t4["avg_daily_turnover_1w"], 5),
            "avg_gross_leverage": round(e3_t4["avg_gross_leverage"], 4),
            "realized_spy_beta_full": round(e3_t4["realized_spy_beta_full"], 5),
            "windows": e3_t4_win,
        }
        out["corr_e2_t4_e3_t4_net25"] = corr_t4_win
    return out


def run_all(
    split: str = "DEV_VAL_ESCALATION",
    *,
    save_outputs: bool = True,
    save_engine_b: bool = True,
    frozen_alpha: float | None = None,
    frozen_w_ll: float | None = None,
    npz_out: Path = SLEEVES_NPZ_OUT,
    engine_b_out: Path = ENGINE_B_OUT_JSON,
    summary_out: Path = SLEEVES_SUMMARY_OUT_JSON,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Run Engine B + Sleeves ``E2/E3/E2_T4/E3_T4`` end-to-end for ``split``."""
    graph = load_leontief_v6(DEFAULT_FROZEN_PATH)
    panel = load_panel_data(split=split)
    shocks = _load_audited_shocks(split=split)
    edgar_events = _load_edgar_events(split=split)

    if save_engine_b or frozen_alpha is None or frozen_w_ll is None:
        engine_b_res = run_engine_b(
            panel,
            graph,
            shocks,
            frozen_alpha=frozen_alpha,
            frozen_w_ll=frozen_w_ll,
        )
        alpha_star = float(engine_b_res["frozen_alpha_dev"])
        w_ll_star = float(engine_b_res["frozen_w_ll_dev"])
    else:
        engine_b_res = {}
        alpha_star = float(frozen_alpha)
        w_ll_star = float(frozen_w_ll)

    e2_res = run_sleeve_e2(panel, graph, shocks, alpha_frozen=alpha_star)
    e3_res = run_sleeve_e3(panel, graph, edgar_events, alpha_frozen=alpha_star)
    e2_t4_res = run_sleeve_e2_t4(panel, graph, shocks, alpha_frozen=alpha_star)
    e3_t4_res = run_sleeve_e3_t4(panel, graph, edgar_events, alpha_frozen=alpha_star)
    summary = _build_sleeve_report(
        panel,
        e2_res,
        e3_res,
        e2_t4=e2_t4_res,
        e3_t4=e3_t4_res,
        alpha_frozen=alpha_star,
        w_ll_frozen=w_ll_star,
    )

    if save_outputs:
        summary_out.parent.mkdir(parents=True, exist_ok=True)
        if save_engine_b:
            engine_b_out.write_text(json.dumps(engine_b_res, indent=2) + "\n", encoding="utf-8")
        summary_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        np.savez_compressed(
            npz_out,
            dates=np.asarray(panel.dates, dtype="<U10"),
            tickers=np.asarray(panel.tickers, dtype="<U12"),
            hedge_etfs=np.asarray(panel.hedge_etfs, dtype="<U8"),
            equity_ret_matrix=panel.eq_ret_close_t,
            hedge_ret_matrix=panel.hedge_ret_close_t,
            equity_is_investable=panel.eq_is_investable,
            equity_beta_spy=panel.eq_beta_spy,
            e2_stock_weights=e2_res["stock_weights"],
            e2_hedge_weights=e2_res["hedge_weights"],
            e3_stock_weights=e3_res["stock_weights"],
            e3_hedge_weights=e3_res["hedge_weights"],
            e2_daily_net_25=e2_res["net_25"],
            e2_daily_net_50=e2_res["net_50"],
            e3_daily_net_25=e3_res["net_25"],
            e3_daily_net_50=e3_res["net_50"],
            e2_t4_stock_weights=e2_t4_res["stock_weights"],
            e2_t4_hedge_weights=e2_t4_res["hedge_weights"],
            e3_t4_stock_weights=e3_t4_res["stock_weights"],
            e3_t4_hedge_weights=e3_t4_res["hedge_weights"],
            e2_t4_daily_net_25=e2_t4_res["net_25"],
            e2_t4_daily_net_50=e2_t4_res["net_50"],
            e3_t4_daily_net_25=e3_t4_res["net_25"],
            e3_t4_daily_net_50=e3_t4_res["net_50"],
        )

    return engine_b_res, summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Neton v6 TITAN Engine B + Sleeves E2/E3/T4")
    parser.add_argument("--split", default="DEV_VAL_ESCALATION")
    parser.add_argument("--skip-engine-b", action="store_true")
    parser.add_argument("--frozen-alpha", type=float, default=None)
    parser.add_argument("--frozen-w-ll", type=float, default=None)
    args = parser.parse_args()
    alpha = args.frozen_alpha
    w_ll = args.frozen_w_ll
    if args.skip_engine_b and (alpha is None or w_ll is None):
        eb = json.loads(ENGINE_B_OUT_JSON.read_text(encoding="utf-8"))
        alpha = float(eb["frozen_alpha_dev"]) if alpha is None else alpha
        w_ll = float(eb["frozen_w_ll_dev"]) if w_ll is None else w_ll
    _, summary = run_all(
        split=args.split,
        save_outputs=True,
        save_engine_b=not args.skip_engine_b,
        frozen_alpha=alpha,
        frozen_w_ll=w_ll,
    )
    print(
        json.dumps(
            {
                "split": args.split,
                "saved_engine_b": not args.skip_engine_b,
                "frozen_alpha_dev": summary["frozen_engine_b_alpha_dev"],
                "frozen_w_ll_dev": summary["frozen_engine_b_w_ll_dev"],
                "e2_beta": summary["sleeve_e2"]["realized_spy_beta_full"],
                "e3_beta": summary["sleeve_e3"]["realized_spy_beta_full"],
                "e2_t4_beta": summary["sleeve_e2_t4"]["realized_spy_beta_full"],
                "e3_t4_beta": summary["sleeve_e3_t4"]["realized_spy_beta_full"],
                "corr_e2_t4_e3_t4_net25": summary["corr_e2_t4_e3_t4_net25"],
            },
            indent=2,
        )
    )


if __name__ == "__main__":
    main()


__all__ = [
    "ALPHA_GRID",
    "ENGINE_B_OUT_JSON",
    "HEDGE_ETFS",
    "SLEEVES_NPZ_OUT",
    "SLEEVES_SUMMARY_OUT_JSON",
    "W_LL_GRID",
    "LoadedPanel",
    "load_panel_data",
    "run_all",
    "run_engine_b",
    "run_sleeve_e2",
    "run_sleeve_e2_t4",
    "run_sleeve_e3",
    "run_sleeve_e3_t4",
]
