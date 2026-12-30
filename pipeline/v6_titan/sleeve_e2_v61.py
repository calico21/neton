"""Neton v6.1 TITAN SURGICAL — Event-Gated Leontief Sleeve E2 (`E2_STOCKS` vs `E2_ETFS`).

Key architectural invariants:
- Continuous daily lead-lag is COMPLETELY SHUT DOWN: zero position on all non-event days.
- Strict event gate: fires ONLY on verified ``physical_core_immediate`` shocks
  (``tk_stratum == "immediate_tk"`` AND ``source == "primary_onset_exact_utc"``).
  ZERO ``portwatch_tuesday_tk`` contamination (fail-closed assertion).
- Strict greedy non-overlapping deduplication: ``min_gap_td = 5`` trading days.
- Fixed ``5d`` acute equal-weight holding window (``effective_trade_date`` through ``+4`` td),
  so all active 5-day windows are strictly disjoint with zero 20d bleed.
- Frozen v6.0 DEV parameters: ``alpha = 1.5``, ``gamma = 0.65``, strictly causal
  ``z_tightness(t-1)`` (OVX/VIX stress, BDRY 20d freight, Tuesday-lagged PortWatch).
- Strict sealed/exposed barrier: whenever ``split`` is not ``"EXPOSED_REGRESSION_CHECK"``,
  ``"STITCHED_OOF_2010_2026"``, or ``"SEALED_TEST_2025_2026"``, ALL Parquet reads push down
  ``date < "2025-01-01"`` AND call ``assert_no_sealed_access(...)``.
- Pure NumPy / SciPy / PyArrow (zero pandas / zero polars).
"""

from __future__ import annotations

import argparse
import json
import math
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
    deduplicate_non_overlapping,
    load_leontief_v6,
    propagate_shock,
)
from pipeline.v6_titan.metrics import (
    annualized_cagr,
    annualized_sharpe,
    annualized_sortino,
    annualized_vol,
    capm_alpha_beta,
    delisting_monte_carlo_stress,
    max_drawdown,
)

FloatArray = NDArray[np.float64]
BoolArray = NDArray[np.bool_]

EQUITIES_PARQUET = V6_DATA_DIR / "supplychain_equities_2010_2026.parquet"
MACRO_ETFS_PARQUET = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
PORTWATCH_PARQUET = V6_DATA_DIR / "portwatch_unified_mf.parquet"

V61_E2_NPZ_OUT = V6_DATA_DIR / "sleeve_e2_v61_dev_val.npz"
V61_E2_SUMMARY_OUT = V6_DATA_DIR / "sleeve_e2_v61_summary.json"

CORE_LEONTIEF_ETFS: tuple[str, ...] = (
    "USO",
    "BNO",
    "UNG",
    "UGA",
    "XLE",
    "XOP",
    "OIH",
    "ITA",
    "JETS",
    "BDRY",
    "BOAT",
    "SMH",
    "SOXX",
    "GLD",
    "SLV",
    "TLT",
    "IEF",
    "UUP",
    "SPY",
    "QQQ",
)

HEDGE_ETFS: tuple[str, ...] = ("SPY",)

_MAJOR_PW_CHOKEPOINTS: tuple[str, ...] = (
    "chokepoint1",
    "chokepoint2",
    "chokepoint3",
    "chokepoint4",
    "chokepoint5",
    "chokepoint6",
    "chokepoint7",
    "chokepoint8",
    "chokepoint10",
    "chokepoint11",
)

# Pre-registered frozen parameters from Neton v6.0 DEV
FROZEN_ALPHA_DEV = 1.5
FROZEN_GAMMA = 0.65
MIN_GAP_TD = 5
HOLD_DAYS = 5
STOCK_SINGLE_CAP = 0.03
ETF_SINGLE_CAP = 0.12
BETA_SPY_TOL = 0.05
TARGET_LEG_NOTIONAL = 0.50
MIN_NONZERO_EQUITIES = 10
MIN_NONZERO_ETFS = 5


def _is_exposed_allowed(split: str) -> bool:
    return split in (
        "EXPOSED_REGRESSION_CHECK",
        "STITCHED_OOF_2010_2026",
        "SEALED_TEST_2025_2026",
    )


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


def _rolling_causal_zscore(
    series: FloatArray,
    *,
    window: int = 252,
    min_obs: int = 60,
    clip: float = 4.0,
) -> FloatArray:
    """Strictly causal rolling z-score over ``[max(0, t - window + 1) .. t]``."""
    n = int(series.size)
    out = np.full(n, np.nan, dtype=np.float64)
    for t in range(n):
        if not math.isfinite(series[t]):
            continue
        start = max(0, t - window + 1)
        seg = series[start : t + 1]
        fin = seg[np.isfinite(seg)]
        if fin.size < min_obs:
            continue
        mu = float(np.mean(fin))
        sd = float(np.std(fin, ddof=1))
        if sd > 1e-12:
            out[t] = float(np.clip((float(series[t]) - mu) / sd, -clip, clip))
    return out


def _causal_beta_to_spy(ret_asset: FloatArray, ret_spy: FloatArray, window: int = 60) -> FloatArray:
    """Strictly causal rolling OLS beta of ``ret_asset`` on ``ret_spy`` using ``<= t-1``."""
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


def _load_portwatch_congestion_z(dates: list[str], split: str) -> FloatArray:
    """Causal Tuesday-lagged PortWatch chokepoint congestion z-score on trading ``dates``."""
    n_t = len(dates)
    out = np.full(n_t, np.nan, dtype=np.float64)
    if not PORTWATCH_PARQUET.exists():
        return out

    allow_exposed = _is_exposed_allowed(split)
    filters: list[Any] = [
        ("entity_kind", "==", "chokepoint"),
        ("entity_id", "in", list(_MAJOR_PW_CHOKEPOINTS)),
    ]
    if not allow_exposed:
        filters.append(("first_tradable_date", "<", SEALED_START_DATE))

    tbl = pq.read_table(
        PORTWATCH_PARQUET,
        columns=["obs_date", "first_tradable_date", "entity_id", "log1p_volume"],
        filters=filters,
    )
    if tbl.num_rows == 0:
        return out

    ftd_list = tbl["first_tradable_date"].to_pylist()
    if not allow_exposed:
        assert_no_sealed_access(ftd_list, split=split)

    obs_list = tbl["obs_date"].to_pylist()
    eid_list = tbl["entity_id"].to_pylist()
    vol_list = tbl["log1p_volume"].to_pylist()

    by_choke: dict[str, list[tuple[str, str, float]]] = {}
    for obs_d, ftd_d, eid, lv in zip(obs_list, ftd_list, eid_list, vol_list, strict=True):
        if lv is None or not math.isfinite(float(lv)):
            continue
        by_choke.setdefault(str(eid), []).append((str(obs_d)[:10], str(ftd_d)[:10], -float(lv)))

    per_choke_z: list[FloatArray] = []
    for _, recs in sorted(by_choke.items()):
        recs.sort(key=lambda x: (x[1], x[0]))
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


@dataclass(frozen=True)
class V61Panel:
    """Aligned daily equities + 20 core Leontief ETFs + causal ``z_tightness(t-1)``."""

    split: str
    dates: list[str]
    tickers: list[str]
    etf_symbols: list[str]
    hedge_etfs: list[str]
    spy_etf_idx: int
    eq_is_investable: BoolArray
    eq_ret_close_t: FloatArray
    eq_beta_spy: FloatArray
    etf_is_investable: BoolArray
    etf_ret_close_t: FloatArray
    etf_beta_spy: FloatArray
    hedge_ret_close_t: FloatArray
    z_tightness: FloatArray


def load_v61_panel(split: str = "DEV_VAL_ESCALATION") -> V61Panel:
    """Load strictly split-guarded equities, 20 core Leontief ETFs, and ``z_tightness(t-1)``."""
    allow_exposed = _is_exposed_allowed(split)

    eq_filters = None if allow_exposed else [("date", "<", SEALED_START_DATE.isoformat())]
    eq_tbl = pq.read_table(
        EQUITIES_PARQUET,
        columns=["date", "ticker", "is_investable", "ret_close_t", "beta_spy_60d"],
        filters=eq_filters,
    )
    eq_dates = eq_tbl["date"].to_pylist()
    if not allow_exposed:
        assert_no_sealed_access(eq_dates, split=split)

    dates = sorted(set(str(d)[:10] for d in eq_dates))
    tickers = sorted(set(str(tk) for tk in eq_tbl["ticker"].to_pylist()))
    etf_symbols = list(CORE_LEONTIEF_ETFS)
    hedge_etfs = list(HEDGE_ETFS)

    date_to_idx = {d: i for i, d in enumerate(dates)}
    ticker_to_idx = {tk: i for i, tk in enumerate(tickers)}
    etf_to_idx = {sym: i for i, sym in enumerate(etf_symbols)}
    spy_etf_idx = etf_to_idx["SPY"]

    n_t = len(dates)
    n_m = len(tickers)
    n_e = len(etf_symbols)

    eq_is_inv = np.zeros((n_t, n_m), dtype=bool)
    eq_ret_close_t = np.zeros((n_t, n_m), dtype=np.float64)
    eq_beta_spy = np.ones((n_t, n_m), dtype=np.float64)

    t_idx = np.asarray([date_to_idx[str(d)[:10]] for d in eq_dates], dtype=np.int64)
    m_idx = np.asarray(
        [ticker_to_idx[str(tk)] for tk in eq_tbl["ticker"].to_pylist()], dtype=np.int64
    )
    eq_is_inv[t_idx, m_idx] = np.asarray(
        eq_tbl["is_investable"].fill_null(False).to_numpy(zero_copy_only=False), dtype=bool
    )
    eq_ret_close_t[t_idx, m_idx] = np.nan_to_num(
        np.asarray(eq_tbl["ret_close_t"].to_numpy(zero_copy_only=False), dtype=np.float64), nan=0.0
    )
    eq_beta_spy[t_idx, m_idx] = np.clip(
        np.nan_to_num(
            np.asarray(eq_tbl["beta_spy_60d"].to_numpy(zero_copy_only=False), dtype=np.float64),
            nan=1.0,
        ),
        -2.0,
        3.5,
    )

    me_filters: list[Any] = [("symbol", "in", etf_symbols)]
    if not allow_exposed:
        me_filters.append(("date", "<", SEALED_START_DATE.isoformat()))
    me_tbl = pq.read_table(
        MACRO_ETFS_PARQUET,
        columns=[
            "date",
            "symbol",
            "is_investable",
            "ret_20d",
            "ret_close_t",
            "vix_level",
            "ovx_level",
        ],
        filters=me_filters,
    )
    me_dates = me_tbl["date"].to_pylist()
    if not allow_exposed:
        assert_no_sealed_access(me_dates, split=split)

    etf_is_inv = np.zeros((n_t, n_e), dtype=bool)
    etf_ret_close_t = np.zeros((n_t, n_e), dtype=np.float64)
    vix_arr = np.full(n_t, np.nan, dtype=np.float64)
    ovx_arr = np.full(n_t, np.nan, dtype=np.float64)
    bdry_ret20 = np.full(n_t, np.nan, dtype=np.float64)

    for d_raw, sym_raw, inv_raw, r20_raw, rt_raw, vix_raw, ovx_raw in zip(
        me_dates,
        me_tbl["symbol"].to_pylist(),
        me_tbl["is_investable"].fill_null(False).to_pylist(),
        me_tbl["ret_20d"].to_pylist(),
        me_tbl["ret_close_t"].to_pylist(),
        me_tbl["vix_level"].to_pylist(),
        me_tbl["ovx_level"].to_pylist(),
        strict=True,
    ):
        ti = date_to_idx.get(str(d_raw)[:10])
        if ti is None:
            continue
        sym = str(sym_raw)
        ei = etf_to_idx[sym]
        etf_is_inv[ti, ei] = bool(inv_raw)
        if rt_raw is not None and math.isfinite(float(rt_raw)):
            etf_ret_close_t[ti, ei] = float(rt_raw)
        if sym == "SPY":
            if vix_raw is not None and math.isfinite(float(vix_raw)):
                vix_arr[ti] = float(vix_raw)
            if ovx_raw is not None and math.isfinite(float(ovx_raw)):
                ovx_arr[ti] = float(ovx_raw)
        if sym == "BDRY" and r20_raw is not None and math.isfinite(float(r20_raw)):
            bdry_ret20[ti] = float(r20_raw)

    spy_ret = etf_ret_close_t[:, spy_etf_idx]
    etf_beta_spy = np.ones((n_t, n_e), dtype=np.float64)
    for ei, sym in enumerate(etf_symbols):
        if sym == "SPY":
            etf_beta_spy[:, ei] = 1.0
        else:
            etf_beta_spy[:, ei] = _causal_beta_to_spy(etf_ret_close_t[:, ei], spy_ret, window=60)

    # Strictly causal z_tightness(t-1): macro_etfs features are already lagged <= t-1
    ovx_vix_ratio = np.where(
        np.isfinite(ovx_arr) & np.isfinite(vix_arr) & (vix_arr > 1e-6),
        ovx_arr / vix_arr,
        np.nan,
    )
    z_ovx_vix = _rolling_causal_zscore(ovx_vix_ratio, window=252, min_obs=60, clip=4.0)
    z_vix_lvl = _rolling_causal_zscore(vix_arr, window=252, min_obs=60, clip=4.0)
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

    hedge_ret_close_t = spy_ret.reshape(n_t, 1).copy()

    return V61Panel(
        split=split,
        dates=dates,
        tickers=tickers,
        etf_symbols=etf_symbols,
        hedge_etfs=hedge_etfs,
        spy_etf_idx=spy_etf_idx,
        eq_is_investable=eq_is_inv,
        eq_ret_close_t=eq_ret_close_t,
        eq_beta_spy=eq_beta_spy,
        etf_is_investable=etf_is_inv,
        etf_ret_close_t=etf_ret_close_t,
        etf_beta_spy=etf_beta_spy,
        hedge_ret_close_t=hedge_ret_close_t,
        z_tightness=z_tight,
    )


def load_physical_core_shocks(
    split: str,
    trading_dates: list[str],
    *,
    min_gap_td: int = MIN_GAP_TD,
) -> tuple[list[dict[str, Any]], int]:
    """Load and greedily deduplicate strictly verified ``physical_core_immediate`` shocks.

    Filters strictly to:
        ``tk_stratum == "immediate_tk"`` AND ``source == "primary_onset_exact_utc"``.
    Raises ``AssertionError`` if any PortWatch row ever leaks through.
    Returns ``(dedup_shocks_with_t0_idx, raw_filtered_count)``.
    """
    allow_exposed = _is_exposed_allowed(split)
    filters: list[Any] = [
        ("tk_stratum", "==", "immediate_tk"),
        ("source", "==", "primary_onset_exact_utc"),
    ]
    if not allow_exposed:
        filters.append(("effective_trade_date", "<", SEALED_START_DATE))

    tbl = pq.read_table(DEFAULT_SHOCKS_OUT_PATH, filters=filters)
    rows: list[dict[str, Any]] = tbl.to_pylist()
    if not allow_exposed:
        assert_no_sealed_access([r["effective_trade_date"] for r in rows], split=split)

    # Double-verify zero PortWatch contamination (fail-closed)
    for r in rows:
        stratum = str(r["tk_stratum"])
        src = str(r["source"])
        if stratum != "immediate_tk" or src != "primary_onset_exact_utc":
            raise AssertionError(
                f"Contaminated shock row leaked past filter: stratum={stratum!r}, source={src!r}"
            )
        if "portwatch" in stratum.lower() or "portwatch" in src.lower():
            raise AssertionError(f"PortWatch contamination forbidden: {r['event_id']}")

    raw_count = len(rows)
    dedup = deduplicate_non_overlapping(rows, trading_dates, min_gap_td=min_gap_td)

    # Attach mapped trading day index t0 and assert strict non-overlapping gap >= min_gap_td
    annotated: list[dict[str, Any]] = []
    prev_t0: int | None = None
    for sh in dedup:
        eff_raw = sh["effective_trade_date"]
        eff_iso = eff_raw.isoformat() if isinstance(eff_raw, date) else str(eff_raw)[:10]
        t0 = _first_idx_ge(trading_dates, eff_iso)
        if t0 is None:
            continue
        if prev_t0 is not None and (t0 - prev_t0) < min_gap_td:
            raise AssertionError(
                f"Non-overlapping gap violated: event {sh['event_id']} at idx={t0}, "
                f"prev={prev_t0}, gap={t0 - prev_t0} < {min_gap_td}"
            )
        prev_t0 = t0
        item = dict(sh)
        item["t0_idx"] = t0
        item["t0_date"] = trading_dates[t0]
        annotated.append(item)

    return annotated, raw_count


def _build_quintile_ls_signal_weights(
    delta_x: FloatArray,
    investable: BoolArray,
    *,
    single_cap: float,
    min_nonzero: int,
    max_per_leg: int | None = None,
) -> FloatArray:
    """Build equal-dollar top-quintile long / bottom-quintile short signal weights."""
    n = int(delta_x.size)
    w = np.zeros(n, dtype=np.float64)
    mask = investable & np.isfinite(delta_x) & (np.abs(delta_x) > 1e-8)
    idx = np.flatnonzero(mask)
    if int(idx.size) < min_nonzero:
        return w

    q_n = int(idx.size // 5)
    if max_per_leg is not None:
        q_n = min(q_n, max_per_leg)
    q_n = max(1 if max_per_leg is not None else 2, q_n)
    if 2 * q_n > int(idx.size):
        return w

    # Deterministic sort ascending by delta_x (ties broken by index)
    order = np.argsort(delta_x[idx], kind="mergesort")
    short_idx = idx[order[:q_n]]
    long_idx = idx[order[-q_n:]]

    leg_notional = min(TARGET_LEG_NOTIONAL, float(q_n) * float(single_cap))
    w_per_name = leg_notional / float(q_n)
    w[long_idx] = w_per_name
    w[short_idx] = -w_per_name
    return w


def _compute_costed_returns(
    w_primary: FloatArray,
    ret_primary: FloatArray,
    w_hedge: FloatArray | None = None,
    ret_hedge: FloatArray | None = None,
) -> tuple[FloatArray, FloatArray, FloatArray, FloatArray, FloatArray]:
    """Compute ``(gross, to_sum_abs, to_rt, net_25, net_50)``.

    Exact Neton v6 cost convention:
        to_sum_abs[t] = sum|dw_primary[t]| + sum|dw_hedge[t]|
        to_rt[t]      = 0.5 * to_sum_abs[t]
        net_bps[t]    = gross[t] - (rt_bps * 1e-4) * to_rt[t]
                      = gross[t] - 0.5 * (rt_bps * 1e-4) * to_sum_abs[t]
    """
    n_t = w_primary.shape[0]
    gross = np.sum(w_primary * ret_primary, axis=1)
    dw_p = np.zeros_like(w_primary)
    if n_t > 0:
        dw_p[0] = w_primary[0]
    if n_t > 1:
        dw_p[1:] = w_primary[1:] - w_primary[:-1]
    to_sum_abs = np.sum(np.abs(dw_p), axis=1)

    if w_hedge is not None and ret_hedge is not None:
        gross = gross + np.sum(w_hedge * ret_hedge, axis=1)
        dw_h = np.zeros_like(w_hedge)
        if n_t > 0:
            dw_h[0] = w_hedge[0]
        if n_t > 1:
            dw_h[1:] = w_hedge[1:] - w_hedge[:-1]
        to_sum_abs = to_sum_abs + np.sum(np.abs(dw_h), axis=1)

    to_rt = 0.5 * to_sum_abs
    net_25 = gross - (25.0 * 1e-4) * to_rt
    net_50 = gross - (50.0 * 1e-4) * to_rt
    return gross, to_sum_abs, to_rt, net_25, net_50


def _eval_event_study_matrix(
    shocks: list[dict[str, Any]],
    dates: list[str],
    symbols: list[str],
    is_investable: BoolArray,
    ret_close_t: FloatArray,
    beta_spy: FloatArray,
    spy_ret_close_t: FloatArray,
    z_tightness: FloatArray,
    graph: LeontiefV6Graph,
    *,
    alpha: float,
    gamma: float,
    horizon: int,
    split_start: date,
    split_end: date,
    min_nonzero: int,
    max_per_leg: int | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    """Compute event-clustered Rank IC, one-sided t/perm p-values, and Q5-Q1 spreads."""
    s_iso = split_start.isoformat()
    e_iso = split_end.isoformat()
    end_indices = [i for i, d in enumerate(dates) if d <= e_iso]
    if not end_indices:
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
    split_end_idx = end_indices[-1]
    in_graph = np.asarray([sym in graph.node_index for sym in symbols], dtype=bool)

    ics: list[float] = []
    q5_q1_diffs: list[float] = []
    hits: list[float] = []

    for sh in shocks:
        t0 = int(sh["t0_idx"])
        d0 = dates[t0]
        if d0 < s_iso or d0 > e_iso:
            continue
        t_end = t0 + horizon - 1
        if t_end > split_end_idx or t_end >= len(dates):
            continue

        cum_asset = np.prod(1.0 + ret_close_t[t0 : t_end + 1], axis=0) - 1.0
        cum_spy = float(np.prod(1.0 + spy_ret_close_t[t0 : t_end + 1]) - 1.0)
        abn_ret = cum_asset - beta_spy[t0] * cum_spy

        dx_map = propagate_shock(
            graph,
            str(sh["leontief_node"]),
            magnitude=float(sh["shock_magnitude"]),
            z_tightness=float(z_tightness[t0]),
            alpha=alpha,
            gamma=gamma,
        )
        dx_vec = np.asarray([dx_map.get(sym, 0.0) for sym in symbols], dtype=np.float64)

        active_mask = is_investable[t0] & in_graph & np.isfinite(abn_ret) & (np.abs(dx_vec) > 1e-8)
        if int(np.sum(active_mask)) < min_nonzero:
            continue

        p_sub = dx_vec[active_mask]
        r_sub = abn_ret[active_mask]
        if float(np.std(p_sub)) <= 1e-12 or float(np.std(r_sub)) <= 1e-12:
            continue

        corr = spearmanr(p_sub, r_sub).statistic
        if corr is None or not math.isfinite(float(corr)):
            continue
        ics.append(float(corr))

        q_n = int(p_sub.size // 5)
        if max_per_leg is not None:
            q_n = min(q_n, max_per_leg)
        q_n = max(1 if max_per_leg is not None else 2, q_n)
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


def _portfolio_window_metrics(
    gross: FloatArray,
    net_25: FloatArray,
    net_50: FloatArray,
    to_sum_abs: FloatArray,
    to_rt: FloatArray,
    spy_ret: FloatArray,
    is_event_day: BoolArray,
    dates: list[str],
    *,
    win_start: date,
    win_end: date,
    stock_long_weights: FloatArray | None = None,
    seed: int = 42,
) -> dict[str, Any]:
    """Compute standardized portfolio & turnover metrics over ``[win_start, win_end]``."""
    s_iso = win_start.isoformat()
    e_iso = win_end.isoformat()
    mask = np.asarray([(s_iso <= d <= e_iso) for d in dates], dtype=bool)
    n_obs = int(np.sum(mask))
    if n_obs == 0:
        return {"n_obs": 0, "n_event_days": 0}

    g = gross[mask]
    n25 = net_25[mask]
    n50 = net_50[mask]
    to_1w_s = to_sum_abs[mask]
    to_rt_s = to_rt[mask]
    spy_s = spy_ret[mask]
    ev_days = int(np.sum(is_event_day[mask]))

    capm_25 = capm_alpha_beta(n25, spy_s)
    capm_50 = capm_alpha_beta(n50, spy_s)
    out: dict[str, Any] = {
        "n_obs": n_obs,
        "n_event_days": ev_days,
        "event_day_frac": round(float(ev_days / n_obs), 4),
        "sr_0bps": round(annualized_sharpe(g), 4),
        "sr_25bps": round(annualized_sharpe(n25), 4),
        "sr_50bps": round(annualized_sharpe(n50), 4),
        "sortino_25bps": round(annualized_sortino(n25), 4),
        "sortino_50bps": round(annualized_sortino(n50), 4),
        "cagr_0bps": round(annualized_cagr(g), 6),
        "cagr_25bps": round(annualized_cagr(n25), 6),
        "cagr_50bps": round(annualized_cagr(n50), 6),
        "vol_25bps": round(annualized_vol(n25), 6),
        "max_dd_25bps": round(max_drawdown(n25), 6),
        "max_dd_50bps": round(max_drawdown(n50), 6),
        "beta_spy_25bps": round(capm_25["beta"], 5),
        "beta_spy_50bps": round(capm_50["beta"], 5),
        "alpha_ann_25bps": round(capm_25["alpha_ann"], 6),
        "alpha_ann_50bps": round(capm_50["alpha_ann"], 6),
        "ann_to_1way": round(float(np.mean(to_1w_s) * 252.0), 4),
        "ann_to_rt": round(float(np.mean(to_rt_s) * 252.0), 4),
        "avg_daily_to_1way": round(float(np.mean(to_1w_s)), 6),
        "avg_daily_to_rt": round(float(np.mean(to_rt_s)), 6),
    }

    if stock_long_weights is not None:
        del_mc_25 = delisting_monte_carlo_stress(
            stock_long_weights[mask],
            n25,
            annual_hazard=0.02,
            loss_severity=-1.0,
            n_draws=500,
            seed=seed,
        )
        del_mc_50 = delisting_monte_carlo_stress(
            stock_long_weights[mask],
            n50,
            annual_hazard=0.02,
            loss_severity=-1.0,
            n_draws=500,
            seed=seed + 1,
        )
        out["delisting_mc_500_net25"] = {k: round(float(v), 4) for k, v in del_mc_25.items()}
        out["delisting_mc_500_net50"] = {k: round(float(v), 4) for k, v in del_mc_50.items()}
    return out


def build_event_gated_weights(
    panel: V61Panel,
    graph: LeontiefV6Graph,
    shocks: list[dict[str, Any]],
    *,
    alpha: float = FROZEN_ALPHA_DEV,
    gamma: float = FROZEN_GAMMA,
    hold_days: int = HOLD_DAYS,
) -> dict[str, Any]:
    """Construct disjoint ``5d`` acute equal-weight portfolios for ``E2_STOCKS`` & ``E2_ETFS``."""
    n_t = len(panel.dates)
    n_m = len(panel.tickers)
    n_e = len(panel.etf_symbols)
    n_h = len(panel.hedge_etfs)
    spy_e = panel.spy_etf_idx

    e2_stocks_w = np.zeros((n_t, n_m), dtype=np.float64)
    e2_stocks_h = np.zeros((n_t, n_h), dtype=np.float64)
    e2_etfs_w = np.zeros((n_t, n_e), dtype=np.float64)
    is_event_day = np.zeros(n_t, dtype=bool)
    is_stock_event_day = np.zeros(n_t, dtype=bool)
    is_etf_event_day = np.zeros(n_t, dtype=bool)

    max_ex_ante_beta_stocks = 0.0
    max_ex_ante_beta_etfs = 0.0
    stock_events_traded = 0
    etf_events_traded = 0

    for sh in shocks:
        t0 = int(sh["t0_idx"])
        dx_map = propagate_shock(
            graph,
            str(sh["leontief_node"]),
            magnitude=float(sh["shock_magnitude"]),
            z_tightness=float(panel.z_tightness[t0]),
            alpha=alpha,
            gamma=gamma,
        )
        dx_eq = np.asarray([dx_map.get(tk, 0.0) for tk in panel.tickers], dtype=np.float64)
        dx_etf = np.asarray([dx_map.get(sym, 0.0) for sym in panel.etf_symbols], dtype=np.float64)

        w_s_base = _build_quintile_ls_signal_weights(
            dx_eq,
            panel.eq_is_investable[t0],
            single_cap=STOCK_SINGLE_CAP,
            min_nonzero=MIN_NONZERO_EQUITIES,
            max_per_leg=None,
        )
        w_e_base = _build_quintile_ls_signal_weights(
            dx_etf,
            panel.etf_is_investable[t0],
            single_cap=ETF_SINGLE_CAP,
            min_nonzero=MIN_NONZERO_ETFS,
            max_per_leg=4,
        )

        has_s = bool(np.any(w_s_base != 0.0))
        has_e = bool(np.any(w_e_base != 0.0))
        if has_s:
            stock_events_traded += 1
        if has_e:
            etf_events_traded += 1
        if not has_s and not has_e:
            continue

        t_end = min(n_t, t0 + hold_days)
        for t in range(t0, t_end):
            if is_event_day[t]:
                raise AssertionError(
                    f"Overlapping 5d event window detected at t={t} ({panel.dates[t]})"
                )
            is_event_day[t] = True

            if has_s:
                e2_stocks_w[t] = w_s_base
                h_spy = -float(np.dot(w_s_base, panel.eq_beta_spy[t]))
                e2_stocks_h[t, 0] = h_spy
                ex_beta_s = abs(float(np.dot(w_s_base, panel.eq_beta_spy[t])) + h_spy)
                max_ex_ante_beta_stocks = max(max_ex_ante_beta_stocks, ex_beta_s)
                is_stock_event_day[t] = True

            if has_e:
                w_e_t = w_e_base.copy()
                port_beta = float(np.dot(w_e_t, panel.etf_beta_spy[t]))
                hedge_spy = -port_beta
                w_e_t[spy_e] += hedge_spy
                # Enforce hard |w_i| <= ETF_SINGLE_CAP while preserving exact beta neutrality
                max_abs_e = float(np.max(np.abs(w_e_t)))
                if max_abs_e > ETF_SINGLE_CAP:
                    scale = ETF_SINGLE_CAP / max_abs_e
                    w_e_t *= scale
                e2_etfs_w[t] = w_e_t
                ex_beta_e = abs(float(np.dot(w_e_t, panel.etf_beta_spy[t])))
                max_ex_ante_beta_etfs = max(max_ex_ante_beta_etfs, ex_beta_e)
                is_etf_event_day[t] = True

    # Fail-closed structural assertions
    assert np.all(e2_stocks_w[~is_event_day] == 0.0), "Non-zero stock weight on non-event day"
    assert np.all(e2_stocks_h[~is_event_day] == 0.0), "Non-zero hedge weight on non-event day"
    assert np.all(e2_etfs_w[~is_event_day] == 0.0), "Non-zero ETF weight on non-event day"
    assert float(np.max(np.abs(e2_stocks_w))) <= STOCK_SINGLE_CAP + 1e-12, (
        "Single-stock weight cap violated"
    )
    assert float(np.max(np.abs(e2_etfs_w))) <= ETF_SINGLE_CAP + 1e-12, "Single-ETF cap violated"
    assert max_ex_ante_beta_stocks <= BETA_SPY_TOL, (
        f"E2_STOCKS ex-ante beta violation: {max_ex_ante_beta_stocks}"
    )
    assert max_ex_ante_beta_etfs <= BETA_SPY_TOL, (
        f"E2_ETFS ex-ante beta violation: {max_ex_ante_beta_etfs}"
    )

    return {
        "e2_stocks_weights": e2_stocks_w,
        "e2_stocks_hedge_weights": e2_stocks_h,
        "e2_etfs_weights": e2_etfs_w,
        "is_event_day": is_event_day,
        "is_stock_event_day": is_stock_event_day,
        "is_etf_event_day": is_etf_event_day,
        "stock_events_traded": stock_events_traded,
        "etf_events_traded": etf_events_traded,
        "max_abs_stock_w": float(np.max(np.abs(e2_stocks_w))),
        "max_abs_etf_w": float(np.max(np.abs(e2_etfs_w))),
        "max_ex_ante_beta_stocks": max_ex_ante_beta_stocks,
        "max_ex_ante_beta_etfs": max_ex_ante_beta_etfs,
    }


def evaluate_engine_b_full(
    split: str = "STITCHED_OOF_2010_2026",
    *,
    alpha: float = FROZEN_ALPHA_DEV,
    gamma: float = FROZEN_GAMMA,
    horizon: int = HOLD_DAYS,
    min_gap_td: int = MIN_GAP_TD,
) -> dict[str, Any]:
    """Evaluate non-overlapping (``gap >= 5td``) ``physical_core_immediate`` Engine B signal.

    Returns exact ``DEV_2019_2022``, ``VAL_2023_2024``, and (when ``split`` allows exposed
    2025-2026 access) ``EXPOSED_2025_2026`` and ``FULL_2019_2026`` summaries for Wave 3 GATE_8.
    """
    graph = load_leontief_v6(DEFAULT_FROZEN_PATH)
    panel = load_v61_panel(split=split)
    shocks, raw_count = load_physical_core_shocks(split, panel.dates, min_gap_td=min_gap_td)
    spy_ret = panel.etf_ret_close_t[:, panel.spy_etf_idx]

    windows: list[tuple[str, date, date]] = [
        ("DEV_2019_2022", PW_DEV_START_DATE, DEV_END_DATE),
        ("VAL_2023_2024", VAL_START_DATE, VAL_END_DATE),
    ]
    if _is_exposed_allowed(split):
        windows.append(("EXPOSED_2025_2026", SEALED_START_DATE, SEALED_END_DATE))
        windows.append(("FULL_2019_2026", PW_DEV_START_DATE, SEALED_END_DATE))
    else:
        windows.append(("FULL_2019_2024", PW_DEV_START_DATE, VAL_END_DATE))

    out: dict[str, Any] = {
        "split": split,
        "w0_sha256": graph.w0_sha256,
        "alpha": alpha,
        "gamma": gamma,
        "horizon": horizon,
        "min_gap_td": min_gap_td,
        "raw_physical_core_count": raw_count,
        "dedup_physical_core_count": len(shocks),
        "etfs": {},
    }
    for w_name, ws, we in windows:
        eq_ev = _eval_event_study_matrix(
            shocks,
            panel.dates,
            panel.tickers,
            panel.eq_is_investable,
            panel.eq_ret_close_t,
            panel.eq_beta_spy,
            spy_ret,
            panel.z_tightness,
            graph,
            alpha=alpha,
            gamma=gamma,
            horizon=horizon,
            split_start=ws,
            split_end=we,
            min_nonzero=MIN_NONZERO_EQUITIES,
            max_per_leg=None,
        )
        etf_ev = _eval_event_study_matrix(
            shocks,
            panel.dates,
            panel.etf_symbols,
            panel.etf_is_investable,
            panel.etf_ret_close_t,
            panel.etf_beta_spy,
            spy_ret,
            panel.z_tightness,
            graph,
            alpha=alpha,
            gamma=gamma,
            horizon=horizon,
            split_start=ws,
            split_end=we,
            min_nonzero=MIN_NONZERO_ETFS,
            max_per_leg=4,
        )
        out[w_name] = eq_ev
        out["etfs"][w_name] = etf_ev
    return out


def run_v61_e2(
    split: str = "DEV_VAL_ESCALATION",
    *,
    alpha: float = FROZEN_ALPHA_DEV,
    gamma: float = FROZEN_GAMMA,
    save_outputs: bool = True,
    npz_out: Path = V61_E2_NPZ_OUT,
    summary_out: Path = V61_E2_SUMMARY_OUT,
) -> dict[str, Any]:
    """Run v6.1 surgical event-gated ``E2_STOCKS`` vs ``E2_ETFS`` for ``split``."""
    graph = load_leontief_v6(DEFAULT_FROZEN_PATH)
    panel = load_v61_panel(split=split)
    shocks, raw_count = load_physical_core_shocks(split, panel.dates, min_gap_td=MIN_GAP_TD)

    built = build_event_gated_weights(
        panel, graph, shocks, alpha=alpha, gamma=gamma, hold_days=HOLD_DAYS
    )
    spy_ret = panel.etf_ret_close_t[:, panel.spy_etf_idx]

    s_gross, s_to_1w, s_to_rt, s_net25, s_net50 = _compute_costed_returns(
        built["e2_stocks_weights"],
        panel.eq_ret_close_t,
        built["e2_stocks_hedge_weights"],
        panel.hedge_ret_close_t,
    )
    e_gross, e_to_1w, e_to_rt, e_net25, e_net50 = _compute_costed_returns(
        built["e2_etfs_weights"],
        panel.etf_ret_close_t,
    )

    windows: list[tuple[str, date, date]] = [
        ("DEV_2019_2022", PW_DEV_START_DATE, DEV_END_DATE),
        ("VAL_2023_2024", VAL_START_DATE, VAL_END_DATE),
        ("FULL_DEV_VAL_2010_2024", DEV_START_DATE, VAL_END_DATE),
    ]
    if _is_exposed_allowed(split):
        windows.append(("EXPOSED_2025_2026", SEALED_START_DATE, SEALED_END_DATE))
        windows.append(("FULL_2010_2026", DEV_START_DATE, SEALED_END_DATE))

    stock_event_win: dict[str, Any] = {}
    etf_event_win: dict[str, Any] = {}
    stock_port_win: dict[str, Any] = {}
    etf_port_win: dict[str, Any] = {}

    w_stock_long = np.maximum(built["e2_stocks_weights"], 0.0)
    for w_name, ws, we in windows:
        stock_event_win[w_name] = _eval_event_study_matrix(
            shocks,
            panel.dates,
            panel.tickers,
            panel.eq_is_investable,
            panel.eq_ret_close_t,
            panel.eq_beta_spy,
            spy_ret,
            panel.z_tightness,
            graph,
            alpha=alpha,
            gamma=gamma,
            horizon=HOLD_DAYS,
            split_start=ws,
            split_end=we,
            min_nonzero=MIN_NONZERO_EQUITIES,
            max_per_leg=None,
        )
        etf_event_win[w_name] = _eval_event_study_matrix(
            shocks,
            panel.dates,
            panel.etf_symbols,
            panel.etf_is_investable,
            panel.etf_ret_close_t,
            panel.etf_beta_spy,
            spy_ret,
            panel.z_tightness,
            graph,
            alpha=alpha,
            gamma=gamma,
            horizon=HOLD_DAYS,
            split_start=ws,
            split_end=we,
            min_nonzero=MIN_NONZERO_ETFS,
            max_per_leg=4,
        )
        stock_port_win[w_name] = _portfolio_window_metrics(
            s_gross,
            s_net25,
            s_net50,
            s_to_1w,
            s_to_rt,
            spy_ret,
            built["is_stock_event_day"],
            panel.dates,
            win_start=ws,
            win_end=we,
            stock_long_weights=w_stock_long,
        )
        etf_port_win[w_name] = _portfolio_window_metrics(
            e_gross,
            e_net25,
            e_net50,
            e_to_1w,
            e_to_rt,
            spy_ret,
            built["is_etf_event_day"],
            panel.dates,
            win_start=ws,
            win_end=we,
            stock_long_weights=None,
        )

    hyp_hash = compute_hypothesis_hash(
        {
            "version": "v6.1_titan_surgical",
            "sleeve": "E2_EVENT_GATED",
            "w0_sha256": graph.w0_sha256,
            "alpha": alpha,
            "gamma": gamma,
            "min_gap_td": MIN_GAP_TD,
            "hold_days": HOLD_DAYS,
            "stock_cap": STOCK_SINGLE_CAP,
            "etf_cap": ETF_SINGLE_CAP,
            "event_filter": "immediate_tk AND primary_onset_exact_utc",
        }
    )

    summary: dict[str, Any] = {
        "split": split,
        "hypothesis_hash": hyp_hash,
        "w0_sha256": graph.w0_sha256,
        "date_min": panel.dates[0],
        "date_max": panel.dates[-1],
        "n_dates": len(panel.dates),
        "n_tickers": len(panel.tickers),
        "n_core_etfs": len(panel.etf_symbols),
        "core_etfs": panel.etf_symbols,
        "hedge_etfs": panel.hedge_etfs,
        "config": {
            "continuous_lead_lag": False,
            "event_filter": "tk_stratum == 'immediate_tk' AND source == 'primary_onset_exact_utc'",
            "portwatch_rows_included": 0,
            "min_gap_td": MIN_GAP_TD,
            "hold_days": HOLD_DAYS,
            "alpha_frozen_dev": alpha,
            "gamma": gamma,
            "stock_single_cap": STOCK_SINGLE_CAP,
            "etf_single_cap": ETF_SINGLE_CAP,
            "beta_spy_tol": BETA_SPY_TOL,
            "target_leg_notional": TARGET_LEG_NOTIONAL,
        },
        "cost_convention": (
            "to_sum_abs = sum|dw_primary| + sum|dw_hedge|; to_rt = 0.5 * to_sum_abs; "
            "ann_to_1way = mean(to_sum_abs)*252; ann_to_rt = mean(to_rt)*252; "
            "net_bps = gross - (rt_bps * 1e-4) * to_rt"
        ),
        "z_tightness_stats": {
            "mean": round(float(np.mean(panel.z_tightness)), 4),
            "std": round(float(np.std(panel.z_tightness)), 4),
            "min": round(float(np.min(panel.z_tightness)), 4),
            "max": round(float(np.max(panel.z_tightness)), 4),
        },
        "shocks_summary": {
            "raw_filtered_count": raw_count,
            "dedup_5td_count": len(shocks),
            "stock_events_traded": built["stock_events_traded"],
            "etf_events_traded": built["etf_events_traded"],
            "n_event_days": int(np.sum(built["is_event_day"])),
            "n_stock_event_days": int(np.sum(built["is_stock_event_day"])),
            "n_etf_event_days": int(np.sum(built["is_etf_event_day"])),
            "events": [
                {
                    "event_id": str(sh["event_id"]),
                    "t0_date": str(sh["t0_date"]),
                    "event_date": str(sh["event_date"]),
                    "leontief_node": str(sh["leontief_node"]),
                    "severity": str(sh["severity"]),
                    "shock_magnitude": float(sh["shock_magnitude"]),
                    "z_tightness_t0": round(float(panel.z_tightness[int(sh["t0_idx"])]), 4),
                }
                for sh in shocks
            ],
        },
        "variants": {
            "E2_STOCKS": {
                "max_abs_weight": round(built["max_abs_stock_w"], 6),
                "max_ex_ante_beta_spy": round(built["max_ex_ante_beta_stocks"], 8),
                "event_study": stock_event_win,
                "portfolio": stock_port_win,
            },
            "E2_ETFS": {
                "max_abs_weight": round(built["max_abs_etf_w"], 6),
                "max_ex_ante_beta_spy": round(built["max_ex_ante_beta_etfs"], 8),
                "event_study": etf_event_win,
                "portfolio": etf_port_win,
            },
        },
    }

    if save_outputs:
        summary_out.parent.mkdir(parents=True, exist_ok=True)
        summary_out.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
        np.savez_compressed(
            npz_out,
            dates=np.asarray(panel.dates, dtype="<U10"),
            tickers=np.asarray(panel.tickers, dtype="<U12"),
            etf_symbols=np.asarray(panel.etf_symbols, dtype="<U8"),
            hedge_etfs=np.asarray(panel.hedge_etfs, dtype="<U8"),
            e2_stocks_weights=built["e2_stocks_weights"],
            e2_stocks_hedge_weights=built["e2_stocks_hedge_weights"],
            e2_etfs_weights=built["e2_etfs_weights"],
            is_event_day=built["is_event_day"],
        )

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Neton v6.1 TITAN SURGICAL — Event-Gated Sleeve E2 (DEV/VAL only by default)"
    )
    parser.add_argument("--split", default="DEV_VAL_ESCALATION")
    parser.add_argument("--alpha", type=float, default=FROZEN_ALPHA_DEV)
    parser.add_argument("--gamma", type=float, default=FROZEN_GAMMA)
    args = parser.parse_args()

    summary = run_v61_e2(split=args.split, alpha=args.alpha, gamma=args.gamma, save_outputs=True)
    compact = {
        "split": summary["split"],
        "date_range": [summary["date_min"], summary["date_max"]],
        "n_tickers": summary["n_tickers"],
        "n_core_etfs": summary["n_core_etfs"],
        "dedup_5td_shocks": summary["shocks_summary"]["dedup_5td_count"],
        "stock_events_traded": summary["shocks_summary"]["stock_events_traded"],
        "etf_events_traded": summary["shocks_summary"]["etf_events_traded"],
        "n_event_days": summary["shocks_summary"]["n_event_days"],
        "E2_STOCKS": {
            "DEV_2019_2022": {
                "event": summary["variants"]["E2_STOCKS"]["event_study"]["DEV_2019_2022"],
                "port": summary["variants"]["E2_STOCKS"]["portfolio"]["DEV_2019_2022"],
            },
            "VAL_2023_2024": {
                "event": summary["variants"]["E2_STOCKS"]["event_study"]["VAL_2023_2024"],
                "port": summary["variants"]["E2_STOCKS"]["portfolio"]["VAL_2023_2024"],
            },
        },
        "E2_ETFS": {
            "DEV_2019_2022": {
                "event": summary["variants"]["E2_ETFS"]["event_study"]["DEV_2019_2022"],
                "port": summary["variants"]["E2_ETFS"]["portfolio"]["DEV_2019_2022"],
            },
            "VAL_2023_2024": {
                "event": summary["variants"]["E2_ETFS"]["event_study"]["VAL_2023_2024"],
                "port": summary["variants"]["E2_ETFS"]["portfolio"]["VAL_2023_2024"],
            },
        },
    }
    print(json.dumps(compact, indent=2))


if __name__ == "__main__":
    main()


__all__ = [
    "BETA_SPY_TOL",
    "CORE_LEONTIEF_ETFS",
    "ETF_SINGLE_CAP",
    "FROZEN_ALPHA_DEV",
    "FROZEN_GAMMA",
    "HEDGE_ETFS",
    "HOLD_DAYS",
    "MIN_GAP_TD",
    "STOCK_SINGLE_CAP",
    "V61_E2_NPZ_OUT",
    "V61_E2_SUMMARY_OUT",
    "V61Panel",
    "build_event_gated_weights",
    "evaluate_engine_b_full",
    "load_physical_core_shocks",
    "load_v61_panel",
    "run_v61_e2",
]
