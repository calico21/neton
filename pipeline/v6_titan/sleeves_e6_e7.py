"""Neton v6.1 TITAN SURGICAL (Wave 1): Structural Low-Turnover Sleeves (E6 & E7).

Implements two strictly causal, low-turnover structural alpha sleeves:
- **E6 — Cross-Asset Carry, Term-Structure & Credit-Curve Sleeve**:
  1. ``rates_carry``: ``alfred_t10y2y`` duration-slope carry (``IEF - SHY`` + ``TLT - IEF``)
     smoothly gated by causal ``alfred_dgs10`` 60d/120d yield trend so rising-rate shocks
     (e.g. 2022) flip short/flat duration instead of getting trapped long.
  2. ``credit_carry``: ``HYG / LQD / BKLN`` vs duration-matched ``IEF / SHY`` gated strictly
     by causal ``credit_stress_proxy`` (dialing flat/defensive when credit spreads widen).
  3. ``vol_curve``: ``^VIX3M / ^VIX`` contango proxy (quality risk-on vs defensive rates,
     strictly zero ``XIV/SVXY``). Automatically **PRUNED** if ``|corr(vol_curve, E1)| > 0.35``
     strictly inside ``DEV (2010-2022)``.
  4. ``dbo_uso_carry``: strictly causal ``t-1`` 60d return spread ``(ret_60d_DBO - ret_60d_USO)``
     dollar- and beta-neutral optimum-yield vs front-month-drag crude pair (using Yahoo-cached
     ``DBO`` aligned strictly with ``prev_bar_date < date``).
  Rebalanced monthly (first trading day of each month using strictly ``t-1`` features) with
  gentle smoothing targeting ~1-3x/yr round-trip turnover.

- **E7 — Monthly BAB (Betting-Against-Beta) + Sector-Neutral Residual Momentum Sleeve**:
  - Strictly monthly rebalance on the first trading day of month ``m`` using features strictly
    from ``<= t-1`` (last trading day of month ``m-1``); held constant throughout month ``m``.
  - Primary universe: all ``146`` supply-chain equities (plus a ``63``-ETF diagnostic check).
  - Factor A (``BAB``, Frazzini-Pedersen): rolling ``252d`` OLS beta vs ``SPY`` (>= 126 bars),
    Vasicek shrinkage ``0.6 * beta_252d + 0.4 * 1.0``, within-``sub_industry`` bottom-beta
    vs top-beta tercile weighted ``1 / max(beta_shrunk, 0.3)``, exact zero ex-ante SPY beta,
    single-stock cap ``|w_i| <= 0.03``.
  - Factor B (``ResMom``, Blitz-Huij-Martens): rolling ``252d`` OLS regression on
    ``[1, SPY, sector_etf_used]``, ``12m-1m`` cumulative residual return (skipping most recent
    ``21`` trading days) divided by residual vol (t-stat), sector-neutral long top quintile /
    short bottom quintile, ex-ante SPY beta neutralized (``|beta| <= 0.05``), ``|w_i| <= 0.03``.
  - Blended 50/50 ``BAB + ResMom``, with 500-draw Delisting Monte Carlo Stress
    (``2.0%/yr`` hazard, ``-100%`` loss) evaluated on both ``DEV`` and ``VAL``.

IRON RULE — ZERO 2025-2026 ACCESS IN NON-EXPOSED SPLITS:
Whenever ``split`` is not in ``{"EXPOSED_REGRESSION_CHECK", "STITCHED_OOF_2010_2026"}``,
PyArrow pushdown filters out ``date >= "2025-01-01"`` AND ``assert_no_sealed_access(...)``
is enforced fail-closed.
"""

from __future__ import annotations

import json
import logging
import math
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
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
    delisting_monte_carlo_stress,
    max_drawdown,
    portfolio_summary,
    sample_skew_kurt,
)

logger = logging.getLogger(__name__)

FloatArray = NDArray[np.float64]
BoolArray = NDArray[np.bool_]
StrArray = NDArray[np.str_]

_EXPOSED_SPLITS = frozenset({"EXPOSED_REGRESSION_CHECK", "STITCHED_OOF_2010_2026"})

MACRO_PARQUET_PATH = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
EQUITY_PARQUET_PATH = V6_DATA_DIR / "supplychain_equities_2010_2026.parquet"
E1_E4_E5_NPZ_PATH = V6_DATA_DIR / "sleeves_e1_e4_e5_dev_val.npz"
DBO_CACHE_PATH = V6_DATA_DIR / "cache" / "yahoo_dbo.json"
OUT_NPZ_PATH = V6_DATA_DIR / "sleeves_e6_e7_dev_val.npz"
OUT_SUMMARY_PATH = V6_DATA_DIR / "sleeves_e6_e7_summary.json"

YAHOO_HEADERS: dict[str, str] = {"User-Agent": "NetonGeoIntel/6.0 (research; contact=local)"}
DBO_START_ISO = "2010-01-01"
DBO_END_ISO = "2026-12-29"
DBO_WARMUP_BARS = 60

# Canonical hedge ETFs matching sleeves_e2_e3 / supplychain_equities sector_etf_used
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

# E6 sub-component baskets (zero XIV/SVXY, zero single-stock risk)
E6_CREDIT_LONG: tuple[str, ...] = ("HYG", "LQD", "BKLN")
E6_CREDIT_SAFE: tuple[str, ...] = ("IEF", "SHY")
E6_VOL_QUALITY_LONG: tuple[str, ...] = ("XLK", "XLV", "XLP", "QQQ", "SPY")
E6_VOL_SAFE_SHORT: tuple[str, ...] = ("SHY", "IEF")
E6_VOL_PRUNE_CORR_THRESHOLD = 0.35

_MACRO_COLS: tuple[str, ...] = (
    "date",
    "symbol",
    "asset_class",
    "is_investable",
    "ret_1d",
    "ret_60d",
    "rv_22d",
    "vix_term_slope",
    "vvix_level",
    "alfred_dgs10",
    "alfred_t10y2y",
    "credit_stress_proxy",
    "ret_close_t",
)

_EQUITY_COLS: tuple[str, ...] = (
    "date",
    "ticker",
    "sub_industry",
    "sector_etf_used",
    "is_investable",
    "ret_1d",
    "rv_22d",
    "ret_close_t",
)


@dataclass(frozen=True)
class E6MacroPanel:
    """Strictly causal macro ETF panel aligned with Yahoo-cached ``DBO``."""

    dates: StrArray
    symbols: StrArray
    asset_classes: StrArray
    sym_to_idx: dict[str, int]
    spy_idx: int
    uso_idx: int
    is_investable: BoolArray
    ret_matrix: FloatArray
    ret_1d_lag: FloatArray
    ret_60d_lag: FloatArray
    rv_22d: FloatArray
    vix_term_slope: FloatArray
    vvix_level: FloatArray
    alfred_dgs10: FloatArray
    alfred_t10y2y: FloatArray
    credit_stress_proxy: FloatArray
    dbo_ret_close_t: FloatArray
    dbo_ret_1d_lag: FloatArray
    dbo_ret_60d_lag: FloatArray
    dbo_rv_22d: FloatArray
    dbo_is_investable: BoolArray


@dataclass(frozen=True)
class E7EquityPanel:
    """Strictly causal 146-stock supply-chain equity panel aligned with hedge ETFs."""

    dates: StrArray
    tickers: StrArray
    sub_industries: StrArray
    sector_etf_used: StrArray
    hedge_etfs: StrArray
    hedge_to_idx: dict[str, int]
    spy_hedge_idx: int
    is_investable: BoolArray
    ret_1d_lag: FloatArray
    ret_close_t: FloatArray
    rv_22d: FloatArray
    hedge_ret_1d_lag: FloatArray
    hedge_ret_close_t: FloatArray
    hedge_is_investable: BoolArray


@dataclass(frozen=True)
class E6BuildResult:
    """Outputs and diagnostics from ``compute_e6_weights_from_arrays``."""

    weights: FloatArray
    dbo_weights: FloatArray
    sub_weights: dict[str, FloatArray]
    sub_dbo_weights: dict[str, FloatArray]
    vol_curve_pruned: bool
    vol_curve_dev_corr_e1: float


@dataclass(frozen=True)
class E7BuildResult:
    """Outputs from monthly BAB + Sector-Neutral Residual Momentum builder."""

    stock_weights: FloatArray
    hedge_weights: FloatArray
    bab_stock_weights: FloatArray
    resmom_stock_weights: FloatArray
    bab_hedge_weights: FloatArray
    resmom_hedge_weights: FloatArray
    ex_ante_beta_blend: FloatArray
    ex_ante_beta_bab: FloatArray
    ex_ante_beta_resmom: FloatArray
    rebal_indices: NDArray[np.int64]


def _safe_float(val: Any) -> float:
    if val is None:
        return math.nan
    try:
        out = float(val)
    except (TypeError, ValueError):
        return math.nan
    return out if math.isfinite(out) else math.nan


def _clean_json_float(val: float) -> float | None:
    return val if math.isfinite(val) else None


def _safe_float_col(table: Any, name: str) -> FloatArray:
    arr = np.asarray(table[name].to_numpy(zero_copy_only=False), dtype=np.float64)
    return np.where(np.isfinite(arr), arr, np.nan)


def _ffill_1d(x: FloatArray) -> FloatArray:
    out = x.copy()
    last = math.nan
    for i in range(out.size):
        if np.isfinite(out[i]):
            last = float(out[i])
        elif math.isfinite(last):
            out[i] = last
    return out


def _slow_vol_1d(rv: FloatArray, *, span: float = 42.0) -> FloatArray:
    out = np.full(rv.size, np.nan, dtype=np.float64)
    alpha = 2.0 / (span + 1.0)
    cur = math.nan
    for t in range(rv.size):
        v = float(rv[t])
        if math.isfinite(v) and v > 1e-6:
            cur = v if not math.isfinite(cur) else (1.0 - alpha) * cur + alpha * v
        out[t] = cur
    return out


def _slow_vol_2d(rv: FloatArray, *, span: float = 42.0) -> FloatArray:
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


def _causal_rolling_zscore_1d(
    x: FloatArray,
    *,
    window: int = 252,
    min_periods: int = 63,
    clip: float = 3.0,
) -> FloatArray:
    out = np.zeros(x.size, dtype=np.float64)
    for t in range(x.size):
        if not np.isfinite(x[t]):
            continue
        lo = max(0, t - window + 1)
        seg = x[lo : t + 1]
        fin = seg[np.isfinite(seg)]
        if fin.size < min_periods:
            continue
        sd = float(np.std(fin, ddof=1))
        if sd > 1e-12:
            out[t] = float(np.clip((float(x[t]) - float(np.mean(fin))) / sd, -clip, clip))
    return out


def _causal_diff_1d(x: FloatArray, lag: int) -> FloatArray:
    out = np.zeros(x.size, dtype=np.float64)
    for t in range(lag, x.size):
        if np.isfinite(x[t]) and np.isfinite(x[t - lag]):
            out[t] = float(x[t] - x[t - lag])
    return out


def _first_of_month_indices(dates: StrArray) -> NDArray[np.int64]:
    idxs: list[int] = []
    prev_ym = ""
    for i in range(dates.size):
        ym = str(dates[i])[:7]
        if ym != prev_ym:
            idxs.append(i)
            prev_ym = ym
    return np.asarray(idxs, dtype=np.int64)


def _date_guard_filters(split: str) -> list[tuple[str, str, str]] | None:
    if split in _EXPOSED_SPLITS:
        return None
    return [("date", "<", SEALED_START_DATE.isoformat())]


def _enforce_no_sealed(dates: StrArray | list[str], split: str) -> None:
    if split in _EXPOSED_SPLITS:
        return
    assert_no_sealed_access(dates, split=split)


def fetch_or_load_yahoo_dbo(
    *,
    cache_path: Path = DBO_CACHE_PATH,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch and cache adjusted daily OHLCV for ``DBO`` (2010-2026) via Yahoo v8 chart API."""
    if cache_path.exists() and not force:
        loaded: Any = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and loaded.get("symbol") == "DBO" and loaded.get("dates"):
            logger.info(
                "Loaded cached Yahoo DBO (%d bars) from %s", len(loaded["dates"]), cache_path
            )
            return loaded

    p1 = int(datetime(2010, 1, 1, tzinfo=UTC).timestamp())
    p2 = int(datetime(2026, 12, 30, tzinfo=UTC).timestamp())
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/DBO"
        f"?period1={p1}&period2={p2}&interval=1d&events=div%2Csplits"
    )
    resp: httpx.Response | None = None
    with httpx.Client(headers=YAHOO_HEADERS, timeout=25.0, follow_redirects=True) as client:
        for attempt in range(4):
            try:
                resp = client.get(url)
                if resp.status_code == 200:
                    break
                logger.warning("Yahoo DBO HTTP %s (attempt %d)", resp.status_code, attempt + 1)
            except httpx.HTTPError as exc:
                logger.warning("Yahoo DBO error (attempt %d): %s", attempt + 1, exc)
            time.sleep(0.8 * (attempt + 1))

    if resp is None or resp.status_code != 200:
        raise RuntimeError("Failed to fetch Yahoo Finance chart data for DBO")

    raw = resp.json()
    result_list = raw.get("chart", {}).get("result") or []
    if not result_list:
        raise RuntimeError("Empty Yahoo chart result for DBO")
    res0 = result_list[0]
    timestamps = res0.get("timestamp") or []
    indicators = res0.get("indicators") or {}
    quote0 = (indicators.get("quote") or [{}])[0]
    adj_list = (indicators.get("adjclose") or [{}])[0].get("adjclose") or []

    opens = quote0.get("open") or []
    highs = quote0.get("high") or []
    lows = quote0.get("low") or []
    closes = quote0.get("close") or []
    volumes = quote0.get("volume") or []

    by_date: dict[str, dict[str, float | None]] = {}
    for idx, ts in enumerate(timestamps):
        if ts is None:
            continue
        dt_iso = datetime.fromtimestamp(int(ts), tz=UTC).strftime("%Y-%m-%d")
        if dt_iso < DBO_START_ISO or dt_iso > DBO_END_ISO:
            continue
        c_val = _safe_float(closes[idx] if idx < len(closes) else None)
        adj_raw = adj_list[idx] if idx < len(adj_list) else None
        adj_val = _safe_float(adj_raw) if adj_raw is not None else c_val
        if not math.isfinite(c_val) or not math.isfinite(adj_val) or adj_val <= 0.0:
            continue
        o_val = _safe_float(opens[idx] if idx < len(opens) else None)
        h_val = _safe_float(highs[idx] if idx < len(highs) else None)
        l_val = _safe_float(lows[idx] if idx < len(lows) else None)
        v_val = _safe_float(volumes[idx] if idx < len(volumes) else None)
        by_date[dt_iso] = {
            "open": _clean_json_float(o_val),
            "high": _clean_json_float(h_val),
            "low": _clean_json_float(l_val),
            "close": _clean_json_float(c_val),
            "adj_close": _clean_json_float(adj_val),
            "volume": _clean_json_float(v_val),
        }

    sorted_dates = sorted(by_date)
    if not sorted_dates:
        raise RuntimeError("Yahoo DBO returned 0 valid bars in [2010-01-01, 2026-12-29]")

    payload: dict[str, Any] = {
        "symbol": "DBO",
        "fetched_at_utc": datetime.now(UTC).isoformat(),
        "dates": sorted_dates,
        "open": [by_date[d]["open"] for d in sorted_dates],
        "high": [by_date[d]["high"] for d in sorted_dates],
        "low": [by_date[d]["low"] for d in sorted_dates],
        "close": [by_date[d]["close"] for d in sorted_dates],
        "adj_close": [by_date[d]["adj_close"] for d in sorted_dates],
        "volume": [by_date[d]["volume"] for d in sorted_dates],
    }
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(payload), encoding="utf-8")
    logger.info(
        "Fetched and cached Yahoo DBO: %d bars (%s .. %s)",
        len(sorted_dates),
        sorted_dates[0],
        sorted_dates[-1],
    )
    return payload


def align_dbo_strictly_causal(
    panel_dates: StrArray,
    dbo_entry: dict[str, Any],
    *,
    warmup_bars: int = DBO_WARMUP_BARS,
) -> tuple[FloatArray, FloatArray, FloatArray, FloatArray, BoolArray]:
    """Align ``DBO`` to ``panel_dates`` enforcing strict ``prev_bar_date < date``.

    Returns:
        ``(ret_close_t, ret_1d_lag, ret_60d_lag, rv_22d_lag, is_investable)``
    """
    n_t = int(panel_dates.size)
    raw_dates: list[str] = [str(d)[:10] for d in dbo_entry["dates"]]
    raw_adj = np.asarray(
        [_safe_float(v) for v in dbo_entry["adj_close"]],
        dtype=np.float64,
    )
    # Keep strictly positive adjusted closes sorted by date
    valid = np.isfinite(raw_adj) & (raw_adj > 0.0)
    dbo_dates = [d for d, ok in zip(raw_dates, valid, strict=True) if ok]
    adj = raw_adj[valid]
    n_d = len(dbo_dates)

    # Precompute daily simple returns strictly on DBO's own trading calendar
    r1 = np.full(n_d, np.nan, dtype=np.float64)
    if n_d >= 2:
        r1[1:] = adj[1:] / adj[:-1] - 1.0
    r60 = np.full(n_d, np.nan, dtype=np.float64)
    if n_d > 60:
        r60[60:] = adj[60:] / adj[:-60] - 1.0
    rv22 = np.full(n_d, np.nan, dtype=np.float64)
    ann_sqrt = math.sqrt(252.0)
    for i in range(22, n_d):
        win = r1[i - 21 : i + 1]
        if np.all(np.isfinite(win)):
            rv22[i] = float(np.std(win, ddof=1) * ann_sqrt)

    dbo_idx_map = {d: i for i, d in enumerate(dbo_dates)}
    # Build pointer to strictly prior bar index p < panel_dates[t]
    ret_close_t = np.zeros(n_t, dtype=np.float64)
    ret_1d_lag = np.full(n_t, np.nan, dtype=np.float64)
    ret_60d_lag = np.full(n_t, np.nan, dtype=np.float64)
    rv_22d_lag = np.full(n_t, np.nan, dtype=np.float64)
    is_inv = np.zeros(n_t, dtype=bool)

    ptr = -1
    for t in range(n_t):
        d_str = str(panel_dates[t])[:10]
        while ptr + 1 < n_d and dbo_dates[ptr + 1] < d_str:
            ptr += 1
        # ptr is the strictly latest DBO bar with prev_bar_date < d_str
        if ptr >= 0:
            ret_1d_lag[t] = r1[ptr]
            ret_60d_lag[t] = r60[ptr]
            rv_22d_lag[t] = rv22[ptr]
            if ptr >= warmup_bars:
                is_inv[t] = True
            cur_i = dbo_idx_map.get(d_str)
            if cur_i is not None and cur_i == ptr + 1 and np.isfinite(r1[cur_i]):
                ret_close_t[t] = float(r1[cur_i])
            elif cur_i is not None and cur_i > 0 and np.isfinite(r1[cur_i]):
                ret_close_t[t] = float(adj[cur_i] / adj[ptr] - 1.0)

    return ret_close_t, ret_1d_lag, ret_60d_lag, rv_22d_lag, is_inv


def load_e6_macro_panel(
    *,
    split: str = "DEV_VAL_ESCALATION",
    parquet_path: Path = MACRO_PARQUET_PATH,
    dbo_cache_path: Path = DBO_CACHE_PATH,
) -> E6MacroPanel:
    """Load macro ETF panel + Yahoo-cached ``DBO`` with fail-closed split guard."""
    tbl = pq.read_table(
        parquet_path,
        columns=list(_MACRO_COLS),
        filters=_date_guard_filters(split),
    )
    raw_dates: list[str] = [str(d)[:10] for d in tbl["date"].to_pylist()]
    uniq_dates = sorted(set(raw_dates))
    _enforce_no_sealed(uniq_dates, split)

    raw_syms: list[str] = [str(s) for s in tbl["symbol"].to_pylist()]
    uniq_syms = sorted(set(raw_syms))
    n_t = len(uniq_dates)
    n_s = len(uniq_syms)

    date_to_i = {d: i for i, d in enumerate(uniq_dates)}
    sym_to_i = {s: i for i, s in enumerate(uniq_syms)}
    t_idx = np.fromiter((date_to_i[d] for d in raw_dates), dtype=np.int64, count=len(raw_dates))
    s_idx = np.fromiter((sym_to_i[s] for s in raw_syms), dtype=np.int64, count=len(raw_syms))

    def _scatter(col_name: str) -> FloatArray:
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

    spy_idx = sym_to_i["SPY"]
    uso_idx = sym_to_i["USO"]

    def _market_series(col_name: str) -> FloatArray:
        mat = _scatter(col_name)
        col = mat[:, spy_idx].copy()
        miss = ~np.isfinite(col)
        if np.any(miss):
            for ti in np.flatnonzero(miss):
                fin = mat[ti][np.isfinite(mat[ti])]
                if fin.size > 0:
                    col[ti] = float(np.median(fin))
        return _ffill_1d(col)

    ret_raw = _scatter("ret_close_t")
    ret_matrix = np.where(np.isfinite(ret_raw), ret_raw, 0.0)
    dates_arr = np.asarray(uniq_dates, dtype=str)

    dbo_entry = fetch_or_load_yahoo_dbo(cache_path=dbo_cache_path)
    dbo_rc, dbo_r1, dbo_r60, dbo_rv22, dbo_inv = align_dbo_strictly_causal(dates_arr, dbo_entry)

    return E6MacroPanel(
        dates=dates_arr,
        symbols=np.asarray(uniq_syms, dtype=str),
        asset_classes=asset_classes,
        sym_to_idx=sym_to_i,
        spy_idx=spy_idx,
        uso_idx=uso_idx,
        is_investable=is_inv,
        ret_matrix=ret_matrix,
        ret_1d_lag=_scatter("ret_1d"),
        ret_60d_lag=_scatter("ret_60d"),
        rv_22d=_scatter("rv_22d"),
        vix_term_slope=_market_series("vix_term_slope"),
        vvix_level=_market_series("vvix_level"),
        alfred_dgs10=_market_series("alfred_dgs10"),
        alfred_t10y2y=_market_series("alfred_t10y2y"),
        credit_stress_proxy=_market_series("credit_stress_proxy"),
        dbo_ret_close_t=dbo_rc,
        dbo_ret_1d_lag=dbo_r1,
        dbo_ret_60d_lag=dbo_r60,
        dbo_rv_22d=dbo_rv22,
        dbo_is_investable=dbo_inv,
    )


def _basket_inv_vol_weights_arrays(
    sym_to_idx: dict[str, int],
    basket: tuple[str, ...],
    rv_slow: FloatArray,
    is_investable: BoolArray,
    *,
    vol_floor: float = 0.08,
    vol_cap: float = 1.50,
) -> FloatArray:
    n_t, n_s = rv_slow.shape
    out = np.zeros((n_t, n_s), dtype=np.float64)
    idxs = [sym_to_idx[s] for s in basket if s in sym_to_idx]
    if not idxs:
        return out
    idx_arr = np.asarray(idxs, dtype=np.int64)
    rv_blk = rv_slow[:, idx_arr]
    rv_ok = np.where(
        np.isfinite(rv_blk) & (rv_blk > 1e-6), np.clip(rv_blk, vol_floor, vol_cap), np.nan
    )
    inv_vol = np.where(is_investable[:, idx_arr] & np.isfinite(rv_ok), 1.0 / rv_ok, 0.0)
    rsum = np.sum(inv_vol, axis=1, keepdims=True)
    norm_w = np.divide(inv_vol, rsum, out=np.zeros_like(inv_vol), where=rsum > 1e-12)
    out[:, idx_arr] = norm_w
    return out


def _apply_monthly_execution(
    target_etf: FloatArray,
    target_dbo: FloatArray,
    is_investable: BoolArray,
    dbo_is_investable: BoolArray,
    dates: StrArray,
    *,
    smooth_lam: float = 0.65,
    min_delta: float = 0.004,
) -> tuple[FloatArray, FloatArray]:
    """Execute on first trading day of each calendar month (using strictly ``t-1`` row data)."""
    n_t, n_s = target_etf.shape
    out_e = np.zeros((n_t, n_s), dtype=np.float64)
    out_d = np.zeros(n_t, dtype=np.float64)
    cur_e = np.zeros(n_s, dtype=np.float64)
    cur_d = 0.0
    rebal_set = set(int(i) for i in _first_of_month_indices(dates))

    for t in range(n_t):
        inv_t = is_investable[t]
        d_inv_t = bool(dbo_is_investable[t])
        if t in rebal_set:
            tgt_e = np.where(inv_t & np.isfinite(target_etf[t]), target_etf[t], 0.0)
            cand_e = (1.0 - smooth_lam) * cur_e + smooth_lam * tgt_e
            upd_e = (
                (~inv_t)
                | (np.abs(cand_e - cur_e) > min_delta)
                | ((np.abs(tgt_e) <= 1e-10) & (np.abs(cur_e) > 1e-10))
            )
            cur_e = np.where(upd_e, cand_e, cur_e)

            tgt_d = float(target_dbo[t]) if (d_inv_t and np.isfinite(target_dbo[t])) else 0.0
            cand_d = (1.0 - smooth_lam) * cur_d + smooth_lam * tgt_d
            if (
                (not d_inv_t)
                or (abs(cand_d - cur_d) > min_delta)
                or (abs(tgt_d) <= 1e-10 and abs(cur_d) > 1e-10)
            ):
                cur_d = cand_d
        cur_e = np.where(inv_t, cur_e, 0.0)
        if not d_inv_t:
            cur_d = 0.0
        out_e[t] = cur_e
        out_d[t] = cur_d
    return out_e, out_d


def _estimate_combined_vol(
    w_etf: FloatArray,
    w_dbo: FloatArray,
    ret_1d_lag: FloatArray,
    dbo_ret_1d_lag: FloatArray,
    *,
    cov_window: int = 126,
    min_periods: int = 21,
) -> FloatArray:
    n_t = w_etf.shape[0]
    r_e = np.where(np.isfinite(ret_1d_lag), ret_1d_lag, 0.0)
    r_d = np.where(np.isfinite(dbo_ret_1d_lag), dbo_ret_1d_lag, 0.0)
    out = np.full(n_t, np.nan, dtype=np.float64)
    ann_sqrt = math.sqrt(252.0)
    for t in range(n_t):
        wt_e = w_etf[t]
        wt_d = float(w_dbo[t])
        if float(np.sum(np.abs(wt_e))) + abs(wt_d) <= 1e-10:
            continue
        lo = max(0, t - cov_window + 1)
        if t + 1 - lo < min_periods:
            continue
        p_ts = r_e[lo : t + 1] @ wt_e + r_d[lo : t + 1] * wt_d
        sd = float(np.std(p_ts, ddof=1)) * ann_sqrt
        if sd > 1e-8:
            out[t] = sd
    return out


def _vol_scale_combined(
    w_etf: FloatArray,
    w_dbo: FloatArray,
    ret_1d_lag: FloatArray,
    dbo_ret_1d_lag: FloatArray,
    *,
    target_vol: float = 0.06,
    vol_floor: float = 0.03,
    max_gross: float = 2.4,
    cov_window: int = 126,
    scale_ema_span: float = 21.0,
) -> tuple[FloatArray, FloatArray]:
    est = _estimate_combined_vol(w_etf, w_dbo, ret_1d_lag, dbo_ret_1d_lag, cov_window=cov_window)
    n_t = w_etf.shape[0]
    raw_mult = np.zeros(n_t, dtype=np.float64)
    for t in range(n_t):
        gross = float(np.sum(np.abs(w_etf[t]))) + abs(float(w_dbo[t]))
        if gross <= 1e-10 or not np.isfinite(est[t]):
            continue
        mult = target_vol / max(float(est[t]), vol_floor)
        if gross * mult > max_gross:
            mult = max_gross / gross
        raw_mult[t] = mult
    sm = _ema_1d(raw_mult, scale_ema_span)
    oe = w_etf * sm[:, None]
    od = w_dbo * sm
    gross_out = np.sum(np.abs(oe), axis=1) + np.abs(od)
    cap = np.where(gross_out > max_gross, max_gross / np.maximum(gross_out, 1e-12), 1.0)
    return oe * cap[:, None], od * cap


def _rolling_beta_1d(
    y: FloatArray,
    x: FloatArray,
    *,
    window: int = 126,
    min_periods: int = 42,
    clip_lo: float = 0.5,
    clip_hi: float = 1.6,
) -> FloatArray:
    """Strictly causal rolling beta of ``y`` on ``x`` using lagged returns."""
    n_t = y.size
    out = np.ones(n_t, dtype=np.float64)
    for t in range(n_t):
        lo = max(0, t - window + 1)
        yw = y[lo : t + 1]
        xw = x[lo : t + 1]
        m = np.isfinite(yw) & np.isfinite(xw)
        if int(np.sum(m)) < min_periods:
            continue
        xm = xw[m]
        ym = yw[m]
        xc = xm - float(np.mean(xm))
        vx = float(np.dot(xc, xc))
        if vx > 1e-12:
            b = float(np.dot(xc, ym - float(np.mean(ym))) / vx)
            out[t] = float(np.clip(b, clip_lo, clip_hi))
    return out


def compute_e6_weights_from_arrays(
    *,
    dates: StrArray,
    symbols: StrArray,
    ret_1d_lag: FloatArray,
    ret_60d_lag: FloatArray,
    rv_22d: FloatArray,
    is_investable: BoolArray,
    alfred_t10y2y: FloatArray,
    alfred_dgs10: FloatArray,
    credit_stress_proxy: FloatArray,
    vix_term_slope: FloatArray,
    vvix_level: FloatArray,
    dbo_ret_1d_lag: FloatArray,
    dbo_ret_60d_lag: FloatArray,
    dbo_rv_22d: FloatArray,
    dbo_is_investable: BoolArray,
    ret_matrix_for_prune: FloatArray | None = None,
    dbo_ret_for_prune: FloatArray | None = None,
    e1_ret_dev: FloatArray | None = None,
    e1_dates_dev: StrArray | None = None,
    force_vol_curve_pruned: bool | None = None,
    target_vol: float = 0.06,
    max_gross: float = 2.4,
    smooth_lam: float = 0.65,
    min_delta: float = 0.004,
) -> E6BuildResult:
    """Pure functional E6 builder (safe for ALFRED ``T+1`` mutation invariance QA).

    All inputs on row ``t`` MUST already be strictly causal (``<= t-1``).
    Every sub-component is computed identically on monthly rebalance points so
    mutating any macro input at index ``T+1`` causes EXACT ``0.0`` delta at all ``t <= T``.
    """
    n_t, n_s = ret_1d_lag.shape
    sym_to_idx = {str(s): i for i, s in enumerate(symbols)}
    rv_slow = _slow_vol_2d(rv_22d, span=42.0)
    dbo_rv_slow = _slow_vol_1d(dbo_rv_22d, span=42.0)

    # 1. Rates Curve Carry: IEF-SHY + 0.5*(TLT-IEF), gated by ALFRED DGS10 60d/120d trend
    rates_raw = np.zeros((n_t, n_s), dtype=np.float64)
    if all(s in sym_to_idx for s in ("SHY", "IEF", "TLT")):
        i_shy = sym_to_idx["SHY"]
        i_ief = sym_to_idx["IEF"]
        i_tlt = sym_to_idx["TLT"]
        iv_shy = np.where(
            is_investable[:, i_shy] & np.isfinite(rv_slow[:, i_shy]),
            1.0 / np.clip(rv_slow[:, i_shy], 0.08, 1.50),
            0.0,
        )
        iv_ief = np.where(
            is_investable[:, i_ief] & np.isfinite(rv_slow[:, i_ief]),
            1.0 / np.clip(rv_slow[:, i_ief], 0.08, 1.50),
            0.0,
        )
        iv_tlt = np.where(
            is_investable[:, i_tlt] & np.isfinite(rv_slow[:, i_tlt]),
            1.0 / np.clip(rv_slow[:, i_tlt], 0.08, 1.50),
            0.0,
        )
        slope_sig = np.tanh(np.where(np.isfinite(alfred_t10y2y), alfred_t10y2y, 0.0) / 1.25)
        chg60 = _causal_diff_1d(alfred_dgs10, 60)
        chg120 = _causal_diff_1d(alfred_dgs10, 120)
        trend_gate = 0.5 * (-np.tanh(chg60 / 0.50)) + 0.5 * (-np.tanh(chg120 / 0.80))
        rates_sig = _ema_1d(np.tanh(0.65 * slope_sig + 0.85 * trend_gate), 10.0)
        # Duration pair normalized to moderate unit gross before combined vol targeting
        rates_raw[:, i_ief] += rates_sig * (0.65 * iv_ief - 0.35 * iv_ief) / 12.5
        rates_raw[:, i_shy] -= rates_sig * (0.65 * iv_shy) / 12.5
        rates_raw[:, i_tlt] += rates_sig * (0.35 * iv_tlt) / 12.5
        # Normalize each active row to gross=1.0 so rates_carry has uniform base scale
        r_gross = np.sum(np.abs(rates_raw), axis=1, keepdims=True)
        r_scale = np.where(
            r_gross > 1e-8,
            np.abs(rates_sig)[:, None] / np.maximum(r_gross, 1e-8),
            0.0,
        )
        rates_raw *= r_scale

    # 2. Credit / Liquidity Carry: HYG/LQD/BKLN vs IEF/SHY, flat/defensive on widening stress
    credit_raw = np.zeros((n_t, n_s), dtype=np.float64)
    cred_long = _basket_inv_vol_weights_arrays(
        sym_to_idx, E6_CREDIT_LONG, rv_slow, is_investable, vol_floor=0.08
    )
    cred_safe = _basket_inv_vol_weights_arrays(
        sym_to_idx, E6_CREDIT_SAFE, rv_slow, is_investable, vol_floor=0.08
    )
    z_cred = _causal_rolling_zscore_1d(credit_stress_proxy, window=252, min_periods=63)
    # Calm spreads -> 1.0 carry; widening spreads -> smoothly dial down to 0.0 (flat)
    cred_gate = _ema_1d(
        np.clip(1.0 - 0.85 * np.tanh(np.maximum(z_cred - 0.15, 0.0) * 1.1), 0.0, 1.0), 10.0
    )
    credit_raw = 0.50 * cred_gate[:, None] * (cred_long - cred_safe)

    # 3. Volatility Curve Contango Proxy (zero XIV/SVXY)
    vol_raw = np.zeros((n_t, n_s), dtype=np.float64)
    vc_long = _basket_inv_vol_weights_arrays(
        sym_to_idx, E6_VOL_QUALITY_LONG, rv_slow, is_investable, vol_floor=0.08
    )
    vc_short = _basket_inv_vol_weights_arrays(
        sym_to_idx, E6_VOL_SAFE_SHORT, rv_slow, is_investable, vol_floor=0.08
    )
    z_vvix = _causal_rolling_zscore_1d(vvix_level, window=252, min_periods=63)
    vts_ok = np.where(np.isfinite(vix_term_slope), (vix_term_slope - 1.03) / 0.10, 0.0)
    vvix_calm = np.where(np.isfinite(vvix_level) & (vvix_level < 110.0) & (z_vvix < 0.75), 1.0, 0.0)
    vc_gate = _ema_1d(np.clip(np.tanh(np.maximum(vts_ok, 0.0)), 0.0, 1.0) * vvix_calm, 10.0)
    vol_raw = 0.50 * vc_gate[:, None] * (vc_long - vc_short)

    # 4. Energy Roll-Aware Spread: DBO vs USO (dollar- & beta-neutral)
    energy_etf_raw = np.zeros((n_t, n_s), dtype=np.float64)
    energy_dbo_raw = np.zeros(n_t, dtype=np.float64)
    if "USO" in sym_to_idx:
        i_uso = sym_to_idx["USO"]
        r60_uso = ret_60d_lag[:, i_uso]
        spread_60d = np.where(
            np.isfinite(dbo_ret_60d_lag) & np.isfinite(r60_uso),
            dbo_ret_60d_lag - r60_uso,
            0.0,
        )
        # Positive spread => contango drag hurts USO more than DBO -> long DBO / short USO
        e_sig = _ema_1d(np.clip(np.tanh(spread_60d / 0.03), -0.50, 1.00), 10.0)
        both_ok = dbo_is_investable & is_investable[:, i_uso]
        beta_dbo_uso = _rolling_beta_1d(
            dbo_ret_1d_lag, ret_1d_lag[:, i_uso], window=126, min_periods=42
        )
        # Dollar-neutral base with vol/beta balance: w_dbo = +a, w_uso = -a * clip(beta, 0.85, 1.15)
        # keeps both dollar exposure ~0 and crude/SPY beta ~0
        hedge_ratio = np.clip(beta_dbo_uso, 0.85, 1.15)
        dbo_scale = 0.50 * np.where(
            both_ok & np.isfinite(dbo_rv_slow),
            e_sig / (1.0 + hedge_ratio),
            0.0,
        )
        uso_scale = -dbo_scale * hedge_ratio
        energy_dbo_raw = dbo_scale * 2.0
        energy_etf_raw[:, i_uso] = uso_scale * 2.0

    # Execute monthly on each standalone sub-component to measure DEV orthogonality cleanly
    sub_defs: dict[str, tuple[FloatArray, FloatArray]] = {
        "rates_carry": (rates_raw, np.zeros(n_t, dtype=np.float64)),
        "credit_carry": (credit_raw, np.zeros(n_t, dtype=np.float64)),
        "vol_curve": (vol_raw, np.zeros(n_t, dtype=np.float64)),
        "dbo_uso_carry": (energy_etf_raw, energy_dbo_raw),
    }
    sub_etf_exec: dict[str, FloatArray] = {}
    sub_dbo_exec: dict[str, FloatArray] = {}
    for k, (we, wd) in sub_defs.items():
        se, sd = _apply_monthly_execution(
            we,
            wd,
            is_investable,
            dbo_is_investable,
            dates,
            smooth_lam=smooth_lam,
            min_delta=min_delta,
        )
        sub_etf_exec[k] = se
        sub_dbo_exec[k] = sd

    # Critical DEV-only orthogonality check: vol_curve vs E1
    vol_curve_dev_corr_e1 = 0.0
    if e1_ret_dev is not None and e1_dates_dev is not None and ret_matrix_for_prune is not None:
        vc_r, _ = combined_sleeve_daily_returns(
            sub_etf_exec["vol_curve"],
            sub_dbo_exec["vol_curve"],
            ret_matrix_for_prune,
            dbo_ret_for_prune if dbo_ret_for_prune is not None else np.zeros(n_t, dtype=np.float64),
            rt_bps=25.0,
        )
        e1_map = {
            str(d)[:10]: float(r)
            for d, r in zip(e1_dates_dev, e1_ret_dev, strict=True)
            if str(d)[:10] <= DEV_END_DATE.isoformat()
        }
        pairs_vc: list[float] = []
        pairs_e1: list[float] = []
        for t in range(n_t):
            ds = str(dates[t])[:10]
            if ds <= DEV_END_DATE.isoformat() and ds in e1_map:
                pairs_vc.append(float(vc_r[t]))
                pairs_e1.append(e1_map[ds])
        if len(pairs_vc) >= 60:
            a = np.asarray(pairs_vc, dtype=np.float64)
            b = np.asarray(pairs_e1, dtype=np.float64)
            if float(np.std(a, ddof=1)) > 1e-12 and float(np.std(b, ddof=1)) > 1e-12:
                vol_curve_dev_corr_e1 = float(np.corrcoef(a, b)[0, 1])

    if force_vol_curve_pruned is not None:
        vol_curve_pruned = bool(force_vol_curve_pruned)
    else:
        vol_curve_pruned = abs(vol_curve_dev_corr_e1) > E6_VOL_PRUNE_CORR_THRESHOLD

    # Combine active sub-components with equal risk-budget weighting (via inv-vol scaling)
    active_keys = ["rates_carry", "credit_carry", "dbo_uso_carry"]
    if not vol_curve_pruned:
        active_keys.append("vol_curve")

    comb_etf_raw = np.zeros((n_t, n_s), dtype=np.float64)
    comb_dbo_raw = np.zeros(n_t, dtype=np.float64)
    n_act = float(len(active_keys))
    for k in active_keys:
        we, wd = sub_defs[k]
        # Scale each sub-component to a gentle 3.5% causal vol budget before combining
        se_v, sd_v = _vol_scale_combined(
            we,
            wd,
            ret_1d_lag,
            dbo_ret_1d_lag,
            target_vol=0.035,
            vol_floor=0.025,
            max_gross=1.20,
            cov_window=126,
            scale_ema_span=21.0,
        )
        comb_etf_raw += se_v / n_act
        comb_dbo_raw += sd_v / n_act

    comb_etf_vt, comb_dbo_vt = _vol_scale_combined(
        comb_etf_raw,
        comb_dbo_raw,
        ret_1d_lag,
        dbo_ret_1d_lag,
        target_vol=target_vol,
        vol_floor=0.03,
        max_gross=max_gross,
        cov_window=126,
        scale_ema_span=21.0,
    )
    e6_etf_w, e6_dbo_w = _apply_monthly_execution(
        comb_etf_vt,
        comb_dbo_vt,
        is_investable,
        dbo_is_investable,
        dates,
        smooth_lam=smooth_lam,
        min_delta=min_delta,
    )
    return E6BuildResult(
        weights=e6_etf_w,
        dbo_weights=e6_dbo_w,
        sub_weights=sub_etf_exec,
        sub_dbo_weights=sub_dbo_exec,
        vol_curve_pruned=vol_curve_pruned,
        vol_curve_dev_corr_e1=vol_curve_dev_corr_e1,
    )


def _load_e1_dev_returns(
    *,
    e1_npz_path: Path = E1_E4_E5_NPZ_PATH,
    rt_bps: float = 25.0,
) -> tuple[StrArray, FloatArray]:
    """Load strictly ``DEV (<= 2022-12-31)`` E1 net daily returns for orthogonality check."""
    with np.load(e1_npz_path, allow_pickle=True) as npz:
        dates = np.asarray([str(d)[:10] for d in npz["dates"]], dtype=str)
        ret_m = np.asarray(npz["ret_matrix"], dtype=np.float64)
        w_e1 = np.asarray(npz["weights_e1"], dtype=np.float64)
    dev_mask = dates <= DEV_END_DATE.isoformat()
    d_dev = dates[dev_mask]
    r_dev = ret_m[dev_mask]
    w_dev = w_e1[dev_mask]
    prev_w = np.vstack([np.zeros((1, w_dev.shape[1]), dtype=np.float64), w_dev[:-1]])
    to = np.sum(np.abs(w_dev - prev_w), axis=1)
    net = np.sum(w_dev * r_dev, axis=1) - 0.5 * rt_bps * 1e-4 * to
    return d_dev, net


def build_e6_sleeve(
    panel: E6MacroPanel,
    *,
    force_vol_curve_pruned: bool | None = None,
    e1_npz_path: Path = E1_E4_E5_NPZ_PATH,
) -> E6BuildResult:
    """Build E6 sleeve on a loaded ``E6MacroPanel`` with DEV-only ``vol_curve`` prune check."""
    e1_dates: StrArray | None = None
    e1_ret: FloatArray | None = None
    if force_vol_curve_pruned is None and e1_npz_path.exists():
        e1_dates, e1_ret = _load_e1_dev_returns(e1_npz_path=e1_npz_path, rt_bps=25.0)
    return compute_e6_weights_from_arrays(
        dates=panel.dates,
        symbols=panel.symbols,
        ret_1d_lag=panel.ret_1d_lag,
        ret_60d_lag=panel.ret_60d_lag,
        rv_22d=panel.rv_22d,
        is_investable=panel.is_investable,
        alfred_t10y2y=panel.alfred_t10y2y,
        alfred_dgs10=panel.alfred_dgs10,
        credit_stress_proxy=panel.credit_stress_proxy,
        vix_term_slope=panel.vix_term_slope,
        vvix_level=panel.vvix_level,
        dbo_ret_1d_lag=panel.dbo_ret_1d_lag,
        dbo_ret_60d_lag=panel.dbo_ret_60d_lag,
        dbo_rv_22d=panel.dbo_rv_22d,
        dbo_is_investable=panel.dbo_is_investable,
        ret_matrix_for_prune=panel.ret_matrix,
        dbo_ret_for_prune=panel.dbo_ret_close_t,
        e1_ret_dev=e1_ret,
        e1_dates_dev=e1_dates,
        force_vol_curve_pruned=force_vol_curve_pruned,
    )


def load_e7_equity_panel(
    *,
    split: str = "DEV_VAL_ESCALATION",
    equity_parquet_path: Path = EQUITY_PARQUET_PATH,
    macro_parquet_path: Path = MACRO_PARQUET_PATH,
) -> E7EquityPanel:
    """Load all 146 supply-chain equities aligned with the 11 hedge ETFs."""
    filters = _date_guard_filters(split)
    eq_tbl = pq.read_table(equity_parquet_path, columns=list(_EQUITY_COLS), filters=filters)
    raw_dates: list[str] = [str(d)[:10] for d in eq_tbl["date"].to_pylist()]
    uniq_dates = sorted(set(raw_dates))
    _enforce_no_sealed(uniq_dates, split)

    raw_tickers: list[str] = [str(s) for s in eq_tbl["ticker"].to_pylist()]
    uniq_tickers = sorted(set(raw_tickers))
    n_t = len(uniq_dates)
    n_m = len(uniq_tickers)

    date_to_i = {d: i for i, d in enumerate(uniq_dates)}
    tick_to_i = {s: i for i, s in enumerate(uniq_tickers)}
    t_idx = np.fromiter((date_to_i[d] for d in raw_dates), dtype=np.int64, count=len(raw_dates))
    m_idx = np.fromiter((tick_to_i[s] for s in raw_tickers), dtype=np.int64, count=len(raw_tickers))

    def _scatter_eq(col_name: str) -> FloatArray:
        mat = np.full((n_t, n_m), np.nan, dtype=np.float64)
        mat[t_idx, m_idx] = _safe_float_col(eq_tbl, col_name)
        return mat

    is_inv = np.zeros((n_t, n_m), dtype=bool)
    is_inv[t_idx, m_idx] = np.asarray(
        eq_tbl["is_investable"].to_numpy(zero_copy_only=False), dtype=bool
    )

    raw_sub = eq_tbl["sub_industry"].to_pylist()
    raw_sec = eq_tbl["sector_etf_used"].to_pylist()
    t_sub: dict[str, str] = {}
    t_sec: dict[str, str] = {}
    for tk, sb, sc in zip(raw_tickers, raw_sub, raw_sec, strict=True):
        if tk not in t_sub:
            t_sub[tk] = str(sb)
            t_sec[tk] = str(sc)

    ret_close_raw = _scatter_eq("ret_close_t")
    ret_close_t = np.where(np.isfinite(ret_close_raw), ret_close_raw, 0.0)

    # Load hedge ETFs aligned strictly to equity dates
    h_tbl = pq.read_table(
        macro_parquet_path,
        columns=["date", "symbol", "is_investable", "ret_1d", "ret_close_t"],
        filters=filters,
    )
    hedge_to_idx = {s: i for i, s in enumerate(HEDGE_ETFS)}
    n_h = len(HEDGE_ETFS)
    h_ret_lag = np.full((n_t, n_h), np.nan, dtype=np.float64)
    h_ret_close = np.zeros((n_t, n_h), dtype=np.float64)
    h_inv = np.zeros((n_t, n_h), dtype=bool)

    h_dates = h_tbl["date"].to_pylist()
    h_syms = h_tbl["symbol"].to_pylist()
    h_inv_col = np.asarray(h_tbl["is_investable"].to_numpy(zero_copy_only=False), dtype=bool)
    h_r1_col = _safe_float_col(h_tbl, "ret_1d")
    h_rc_col = _safe_float_col(h_tbl, "ret_close_t")
    for i in range(len(h_dates)):
        sym = str(h_syms[i])
        hi = hedge_to_idx.get(sym)
        if hi is None:
            continue
        di = date_to_i.get(str(h_dates[i])[:10])
        if di is None:
            continue
        h_inv[di, hi] = bool(h_inv_col[i])
        h_ret_lag[di, hi] = float(h_r1_col[i])
        if np.isfinite(h_rc_col[i]):
            h_ret_close[di, hi] = float(h_rc_col[i])

    return E7EquityPanel(
        dates=np.asarray(uniq_dates, dtype=str),
        tickers=np.asarray(uniq_tickers, dtype=str),
        sub_industries=np.asarray([t_sub[t] for t in uniq_tickers], dtype=str),
        sector_etf_used=np.asarray([t_sec[t] for t in uniq_tickers], dtype=str),
        hedge_etfs=np.asarray(HEDGE_ETFS, dtype=str),
        hedge_to_idx=hedge_to_idx,
        spy_hedge_idx=hedge_to_idx["SPY"],
        is_investable=is_inv,
        ret_1d_lag=_scatter_eq("ret_1d"),
        ret_close_t=ret_close_t,
        rv_22d=_scatter_eq("rv_22d"),
        hedge_ret_1d_lag=h_ret_lag,
        hedge_ret_close_t=h_ret_close,
        hedge_is_investable=h_inv,
    )


def compute_vasicek_beta_and_resmom_snapshot(
    stock_ret_win: FloatArray,
    spy_ret_win: FloatArray,
    sector_ret_win: FloatArray | None = None,
    *,
    min_obs: int = 126,
    skip_days: int = 21,
    vasicek_w: float = 0.60,
    beta_clip: tuple[float, float] = (-0.5, 3.0),
) -> tuple[FloatArray, FloatArray, FloatArray]:
    """Pure causal snapshot of Vasicek-shrunk ``252d`` SPY beta and ``12m-1m`` ResMom t-stat.

    Args:
        stock_ret_win: ``(W, M)`` strictly lagged daily returns ending at ``t-1``.
        spy_ret_win: ``(W,)`` strictly lagged SPY daily returns ending at ``t-1``.
        sector_ret_win: Optional ``(W, M)`` strictly lagged sector ETF returns ending at ``t-1``.
            When ``None`` or identical to ``spy_ret_win``, regresses on ``[1, SPY]`` only.

    Returns:
        ``(beta_raw, beta_shrunk, resmom_tstat)`` each of shape ``(M,)``.
    """
    n_w, n_m = stock_ret_win.shape
    beta_raw = np.full(n_m, np.nan, dtype=np.float64)
    beta_shrunk = np.full(n_m, np.nan, dtype=np.float64)
    resmom_tstat = np.full(n_m, np.nan, dtype=np.float64)

    for j in range(n_m):
        y = stock_ret_win[:, j]
        x1 = spy_ret_win
        use_sec = sector_ret_win is not None
        if use_sec and sector_ret_win is not None:
            x2 = sector_ret_win[:, j]
            mask = np.isfinite(y) & np.isfinite(x1) & np.isfinite(x2)
        else:
            x2 = x1
            mask = np.isfinite(y) & np.isfinite(x1)

        n_ok = int(np.sum(mask))
        if n_ok < min_obs:
            continue

        # 1. Rolling 252d OLS beta vs SPY (Vasicek shrunk)
        yv = y[mask]
        x1v = x1[mask]
        x1c = x1v - float(np.mean(x1v))
        vx1 = float(np.dot(x1c, x1c))
        if vx1 <= 1e-12:
            continue
        b_ols = float(np.dot(x1c, yv - float(np.mean(yv))) / vx1)
        b_ols = float(np.clip(b_ols, beta_clip[0], beta_clip[1]))
        beta_raw[j] = b_ols
        beta_shrunk[j] = vasicek_w * b_ols + (1.0 - vasicek_w) * 1.0

        # 2. Rolling 252d OLS on [1, SPY, sector_etf] for Residual Momentum (12m-1m).
        # BHM (2011): DO NOT subtract the in-sample intercept coef[0] when summing
        # residuals over [t-252 : t-21]; otherwise sum(resid[:-21]) == -sum(resid[-21:])
        # and the factor degenerates into 1-month short-term reversal.
        if use_sec and sector_ret_win is not None:
            x2v = x2[mask]
            diff_norm = float(np.sum(np.abs(x2v - x1v)))
            if diff_norm > 1e-8:
                design = np.column_stack([np.ones(n_ok, dtype=np.float64), x1v, x2v])
                xtx = design.T @ design
                xtx[1, 1] += 1e-8
                xtx[2, 2] += 1e-8
                coef = np.linalg.solve(xtx, design.T @ yv)
                resid_full = y - (coef[1] * x1 + coef[2] * x2)
            else:
                design = np.column_stack([np.ones(n_ok, dtype=np.float64), x1v])
                xtx = design.T @ design
                xtx[1, 1] += 1e-8
                coef = np.linalg.solve(xtx, design.T @ yv)
                resid_full = y - (coef[1] * x1)
        else:
            design = np.column_stack([np.ones(n_ok, dtype=np.float64), x1v])
            xtx = design.T @ design
            xtx[1, 1] += 1e-8
            coef = np.linalg.solve(xtx, design.T @ yv)
            resid_full = y - (coef[1] * x1)

        # Skip most recent `skip_days` (21 trading days) to avoid short-term reversal
        if n_w <= skip_days + 20:
            continue
        r_slice = resid_full[:-skip_days]
        r_fin = r_slice[np.isfinite(r_slice)]
        if r_fin.size < max(63, min_obs - skip_days):
            continue
        sd = float(np.std(r_fin, ddof=1))
        if sd > 1e-12:
            resmom_tstat[j] = float(np.sum(r_fin) / (sd * math.sqrt(float(r_fin.size))))

    return beta_raw, beta_shrunk, resmom_tstat


def _waterfill_cap(w_pos: FloatArray, target_sum: float, max_w: float) -> FloatArray:
    """Scale non-negative weights to ``target_sum`` while strictly respecting ``w_i <= max_w``."""
    out = np.zeros_like(w_pos, dtype=np.float64)
    active = w_pos > 1e-12
    if not np.any(active) or target_sum <= 1e-12:
        return out
    cap_total = float(np.sum(active)) * max_w
    eff_target = min(target_sum, cap_total)
    rem = active.copy()
    rem_target = eff_target
    for _ in range(int(w_pos.size) + 2):
        if not np.any(rem) or rem_target <= 1e-12:
            break
        raw = w_pos[rem]
        s_raw = float(np.sum(raw))
        if s_raw <= 1e-12:
            break
        alloc = raw * (rem_target / s_raw)
        over = alloc > max_w + 1e-12
        if not np.any(over):
            out[rem] = alloc
            break
        rem_idx = np.flatnonzero(rem)
        over_idx = rem_idx[over]
        out[over_idx] = max_w
        rem[over_idx] = False
        rem_target -= float(over_idx.size) * max_w
    return out


def _cap_and_zero_beta(
    long_raw: FloatArray,
    short_raw: FloatArray,
    beta_shrunk: FloatArray,
    *,
    target_gross: float = 1.0,
    max_abs_w: float = 0.03,
) -> FloatArray:
    """Enforce ``|w_i| <= max_abs_w`` AND exact ex-ante ``sum(w_i * beta_shrunk_i) == 0.0``."""
    n_m = long_raw.size
    zero = np.zeros(n_m, dtype=np.float64)
    l_sum = float(np.sum(long_raw))
    s_sum = float(np.sum(short_raw))
    if l_sum <= 1e-12 or s_sum <= 1e-12:
        return zero

    b_safe = np.where(np.isfinite(beta_shrunk), beta_shrunk, 1.0)
    u_l = long_raw / l_sum
    u_s = short_raw / s_sum
    b_l = float(np.dot(u_l, b_safe))
    b_s = float(np.dot(u_s, b_safe))
    if b_l <= 0.10 or b_s <= 0.10:
        # Fallback to equal dollar legs if beta is degenerate
        w_l = _waterfill_cap(u_l, 0.5 * target_gross, max_abs_w)
        w_s = _waterfill_cap(u_s, 0.5 * target_gross, max_abs_w)
    else:
        raw_l = u_l / b_l
        raw_s = u_s / b_s
        g_raw = float(np.sum(raw_l) + np.sum(raw_s))
        t_l = target_gross * (float(np.sum(raw_l)) / g_raw)
        t_s = target_gross * (float(np.sum(raw_s)) / g_raw)
        w_l = _waterfill_cap(raw_l, t_l, max_abs_w)
        w_s = _waterfill_cap(raw_s, t_s, max_abs_w)

    # Exact zero ex-ante beta by scaling DOWN the higher-beta-magnitude leg (preserves cap!)
    bl_eff = float(np.dot(w_l, b_safe))
    bs_eff = float(np.dot(w_s, b_safe))
    if bl_eff > 1e-10 and bs_eff > 1e-10:
        if bl_eff > bs_eff:
            w_l = w_l * (bs_eff / bl_eff)
        else:
            w_s = w_s * (bl_eff / bs_eff)
    else:
        return zero
    return w_l - w_s


def _build_monthly_factor_weights(
    dates: StrArray,
    groups: StrArray,
    is_investable: BoolArray,
    ret_1d_lag: FloatArray,
    spy_ret_1d_lag: FloatArray,
    sector_ret_1d_lag: FloatArray | None,
    *,
    window: int = 252,
    min_obs: int = 126,
    target_gross: float = 1.0,
    max_abs_w: float = 0.03,
    bab_quantile: float = 1.0 / 3.0,
    resmom_quantile: float = 0.20,
    min_group_size: int = 5,
    spy_hedge_idx: int | None = None,
    n_hedge: int = 0,
    hedge_is_investable: BoolArray | None = None,
) -> E7BuildResult:
    """Core strictly monthly BAB + Sector-Neutral ResMom builder (reused for ETF diag)."""
    n_t, n_m = ret_1d_lag.shape
    rebal_indices = _first_of_month_indices(dates)
    uniq_groups = sorted(set(str(g) for g in groups))
    group_cols = {g: np.flatnonzero(groups == g) for g in uniq_groups}

    bab_w = np.zeros((n_t, n_m), dtype=np.float64)
    res_w = np.zeros((n_t, n_m), dtype=np.float64)
    bab_h = np.zeros((n_t, n_hedge), dtype=np.float64)
    res_h = np.zeros((n_t, n_hedge), dtype=np.float64)
    beta_bab_tr = np.zeros(n_t, dtype=np.float64)
    beta_res_tr = np.zeros(n_t, dtype=np.float64)
    beta_bld_tr = np.zeros(n_t, dtype=np.float64)

    for ri, t_start in enumerate(rebal_indices):
        t_end = int(rebal_indices[ri + 1]) if ri + 1 < rebal_indices.size else n_t
        lo = max(0, int(t_start) - window + 1)
        # Rows [lo .. t_start] hold lagged returns strictly <= t_start - 1
        win_len = int(t_start) + 1 - lo
        if win_len < min_obs:
            continue

        sec_win = (
            sector_ret_1d_lag[lo : int(t_start) + 1, :] if sector_ret_1d_lag is not None else None
        )
        _b_raw, b_shr, rm_score = compute_vasicek_beta_and_resmom_snapshot(
            ret_1d_lag[lo : int(t_start) + 1, :],
            spy_ret_1d_lag[lo : int(t_start) + 1],
            sec_win,
            min_obs=min_obs,
        )

        inv_t = is_investable[int(t_start)]
        ok_bab = inv_t & np.isfinite(b_shr)
        ok_rm = inv_t & np.isfinite(b_shr) & np.isfinite(rm_score)

        # Factor A: Sector-balanced BAB (1 / max(beta_shrunk, 0.3))
        bab_long_raw = np.zeros(n_m, dtype=np.float64)
        bab_short_raw = np.zeros(n_m, dtype=np.float64)
        # Factor B: Sector-neutral Residual Momentum (top vs bottom quintile)
        rm_long_raw = np.zeros(n_m, dtype=np.float64)
        rm_short_raw = np.zeros(n_m, dtype=np.float64)

        active_bab_groups: list[tuple[NDArray[np.int64], NDArray[np.int64], NDArray[np.int64]]] = []
        active_rm_groups: list[tuple[NDArray[np.int64], NDArray[np.int64], NDArray[np.int64]]] = []

        for g in uniq_groups:
            cols = group_cols[g]
            if cols.size < min_group_size:
                continue
            gb = cols[ok_bab[cols]]
            if gb.size >= min_group_size:
                k_b = max(1, round(float(gb.size) * bab_quantile))
                order_b = gb[np.argsort(b_shr[gb])]
                active_bab_groups.append((gb, order_b[:k_b], order_b[-k_b:]))
            gr = cols[ok_rm[cols]]
            if gr.size >= min_group_size:
                k_r = max(1, round(float(gr.size) * resmom_quantile))
                order_r = gr[np.argsort(rm_score[gr])]
                active_rm_groups.append((gr, order_r[-k_r:], order_r[:k_r]))

        # Fallback to global cross-section if no group met min_group_size
        if not active_bab_groups:
            gb = np.flatnonzero(ok_bab)
            if gb.size >= min_group_size:
                k_b = max(1, round(float(gb.size) * bab_quantile))
                order_b = gb[np.argsort(b_shr[gb])]
                active_bab_groups.append((gb, order_b[:k_b], order_b[-k_b:]))
        if not active_rm_groups:
            gr = np.flatnonzero(ok_rm)
            if gr.size >= min_group_size:
                k_r = max(1, round(float(gr.size) * resmom_quantile))
                order_r = gr[np.argsort(rm_score[gr])]
                active_rm_groups.append((gr, order_r[-k_r:], order_r[:k_r]))

        for _g_all, lo_idx, hi_idx in active_bab_groups:
            w_lo = 1.0 / np.maximum(b_shr[lo_idx], 0.30)
            w_hi = 1.0 / np.maximum(b_shr[hi_idx], 0.30)
            # Equal sector contribution across active sub-industries
            bab_long_raw[lo_idx] += w_lo / max(float(np.sum(w_lo)), 1e-12)
            bab_short_raw[hi_idx] += w_hi / max(float(np.sum(w_hi)), 1e-12)

        for _g_all, top_idx, bot_idx in active_rm_groups:
            # Equal weight inside top/bottom quintile per sector (low churn, no concentration)
            rm_long_raw[top_idx] += 1.0 / float(top_idx.size)
            rm_short_raw[bot_idx] += 1.0 / float(bot_idx.size)

        w_bab_t = _cap_and_zero_beta(
            bab_long_raw, bab_short_raw, b_shr, target_gross=target_gross, max_abs_w=max_abs_w
        )
        w_rm_t = _cap_and_zero_beta(
            rm_long_raw, rm_short_raw, b_shr, target_gross=target_gross, max_abs_w=max_abs_w
        )
        w_bab_t = np.where(inv_t, w_bab_t, 0.0)
        w_rm_t = np.where(inv_t, w_rm_t, 0.0)

        b_safe = np.where(np.isfinite(b_shr), b_shr, 0.0)
        bb = float(np.dot(w_bab_t, b_safe))
        br = float(np.dot(w_rm_t, b_safe))
        hb_t = np.zeros(n_hedge, dtype=np.float64)
        hr_t = np.zeros(n_hedge, dtype=np.float64)
        if (
            spy_hedge_idx is not None
            and hedge_is_investable is not None
            and bool(hedge_is_investable[int(t_start), spy_hedge_idx])
        ):
            if abs(bb) > 0.01:
                hb_t[spy_hedge_idx] = -bb
                bb = 0.0
            if abs(br) > 0.01:
                hr_t[spy_hedge_idx] = -br
                br = 0.0

        # Hold weights strictly constant throughout month m (zero mid-month churn)
        bab_w[int(t_start) : t_end] = w_bab_t
        res_w[int(t_start) : t_end] = w_rm_t
        bab_h[int(t_start) : t_end] = hb_t
        res_h[int(t_start) : t_end] = hr_t
        beta_bab_tr[int(t_start) : t_end] = bb
        beta_res_tr[int(t_start) : t_end] = br
        beta_bld_tr[int(t_start) : t_end] = 0.5 * (bb + br)

    blend_w = 0.5 * (bab_w + res_w)
    blend_h = 0.5 * (bab_h + res_h)
    return E7BuildResult(
        stock_weights=blend_w,
        hedge_weights=blend_h,
        bab_stock_weights=bab_w,
        resmom_stock_weights=res_w,
        bab_hedge_weights=bab_h,
        resmom_hedge_weights=res_h,
        ex_ante_beta_blend=beta_bld_tr,
        ex_ante_beta_bab=beta_bab_tr,
        ex_ante_beta_resmom=beta_res_tr,
        rebal_indices=rebal_indices,
    )


def build_e7_sleeve(
    panel: E7EquityPanel,
    *,
    target_gross: float = 1.0,
    max_abs_w: float = 0.03,
) -> E7BuildResult:
    """Build primary 146-stock monthly E7 (50/50 BAB + Sector-Neutral ResMom)."""
    n_t, n_m = panel.ret_1d_lag.shape
    sector_ret_lag = np.full((n_t, n_m), np.nan, dtype=np.float64)
    for j in range(n_m):
        sec_sym = str(panel.sector_etf_used[j])
        hi = panel.hedge_to_idx.get(sec_sym, panel.spy_hedge_idx)
        sector_ret_lag[:, j] = panel.hedge_ret_1d_lag[:, hi]

    return _build_monthly_factor_weights(
        dates=panel.dates,
        groups=panel.sub_industries,
        is_investable=panel.is_investable,
        ret_1d_lag=panel.ret_1d_lag,
        spy_ret_1d_lag=panel.hedge_ret_1d_lag[:, panel.spy_hedge_idx],
        sector_ret_1d_lag=sector_ret_lag,
        window=252,
        min_obs=126,
        target_gross=target_gross,
        max_abs_w=max_abs_w,
        bab_quantile=1.0 / 3.0,
        resmom_quantile=0.20,
        min_group_size=5,
        spy_hedge_idx=panel.spy_hedge_idx,
        n_hedge=panel.hedge_etfs.size,
        hedge_is_investable=panel.hedge_is_investable,
    )


def build_e7_etf_diagnostic(
    macro_panel: E6MacroPanel,
    *,
    target_gross: float = 1.0,
    max_abs_w: float = 0.08,
) -> E7BuildResult:
    """ETF-universe diagnostic BAB + ResMom on the 63 macro ETFs."""
    return _build_monthly_factor_weights(
        dates=macro_panel.dates,
        groups=macro_panel.asset_classes,
        is_investable=macro_panel.is_investable,
        ret_1d_lag=macro_panel.ret_1d_lag,
        spy_ret_1d_lag=macro_panel.ret_1d_lag[:, macro_panel.spy_idx],
        sector_ret_1d_lag=None,
        window=252,
        min_obs=126,
        target_gross=target_gross,
        max_abs_w=max_abs_w,
        bab_quantile=1.0 / 3.0,
        resmom_quantile=0.20,
        min_group_size=6,
        spy_hedge_idx=None,
        n_hedge=0,
        hedge_is_investable=None,
    )


def combined_sleeve_daily_returns(
    w_main: FloatArray,
    w_extra: FloatArray,
    ret_main: FloatArray,
    ret_extra: FloatArray,
    *,
    rt_bps: float = 0.0,
) -> tuple[FloatArray, FloatArray]:
    """Compute net daily return and L1 turnover for main weights + 1D or 2D extra sleeve."""
    gross = np.sum(w_main * ret_main, axis=1)
    prev_m = np.vstack([np.zeros((1, w_main.shape[1]), dtype=np.float64), w_main[:-1]])
    to = np.sum(np.abs(w_main - prev_m), axis=1)
    if w_extra.ndim == 1:
        gross = gross + w_extra * ret_extra
        prev_e = np.concatenate(([0.0], w_extra[:-1]))
        to = to + np.abs(w_extra - prev_e)
    else:
        gross = gross + np.sum(w_extra * ret_extra, axis=1)
        prev_e2 = np.vstack([np.zeros((1, w_extra.shape[1]), dtype=np.float64), w_extra[:-1]])
        to = to + np.sum(np.abs(w_extra - prev_e2), axis=1)
    cost = 0.5 * float(rt_bps) * 1e-4 * to
    return gross - cost, to


def _scorecard_for_series(
    dates: StrArray,
    w_main: FloatArray,
    w_extra: FloatArray,
    ret_main: FloatArray,
    ret_extra: FloatArray,
    spy_ret: FloatArray,
    *,
    name: str,
    rt_bps_list: tuple[float, ...] = (0.0, 25.0, 50.0),
) -> dict[str, Any]:
    dev_mask = dates <= DEV_END_DATE.isoformat()
    val_mask = (dates >= VAL_START_DATE.isoformat()) & (dates <= VAL_END_DATE.isoformat())
    out: dict[str, Any] = {"name": name}
    for label, mask in (("DEV", dev_mask), ("VAL", val_mask)):
        if not np.any(mask):
            continue
        sp_res: dict[str, Any] = {}
        d_sub = dates[mask]
        spy_sub = spy_ret[mask]
        gross_ts = np.sum(np.abs(w_main[mask]), axis=1) + (
            np.abs(w_extra[mask]) if w_extra.ndim == 1 else np.sum(np.abs(w_extra[mask]), axis=1)
        )
        for bps in rt_bps_list:
            net_r, to = combined_sleeve_daily_returns(
                w_main, w_extra, ret_main, ret_extra, rt_bps=bps
            )
            r_sub = net_r[mask]
            to_sub = to[mask]
            to_1w = float(np.mean(to_sub) * 252.0)
            capm = capm_alpha_beta(r_sub, spy_sub)
            skew, kurt = sample_skew_kurt(r_sub)
            sp_res[f"bps_{int(bps)}"] = {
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
                "ann_turnover_1w": to_1w,
                "ann_turnover_rt": 0.5 * to_1w,
                "avg_gross": float(np.mean(gross_ts)),
            }
        out[label] = sp_res
    return out


def compute_all_e6_e7(
    *,
    split: str = "DEV_VAL_ESCALATION",
    force_vol_curve_pruned: bool | None = None,
) -> tuple[E6MacroPanel, E6BuildResult, E7EquityPanel, E7BuildResult, E7BuildResult]:
    """Unified reusable entrypoint for Wave 2 (``allocator_v61.py``) and Wave 3."""
    macro_panel = load_e6_macro_panel(split=split)
    e6_res = build_e6_sleeve(macro_panel, force_vol_curve_pruned=force_vol_curve_pruned)
    eq_panel = load_e7_equity_panel(split=split)
    e7_res = build_e7_sleeve(eq_panel)
    e7_etf_diag = build_e7_etf_diagnostic(macro_panel)
    return macro_panel, e6_res, eq_panel, e7_res, e7_etf_diag


def _fmt_card(label: str, m: dict[str, Any]) -> str:
    return (
        f"  {label:16s} | SR={m['sharpe']:+6.3f} | Sort={m['sortino']:+6.3f} | "
        f"MDD={m['max_dd'] * 100:5.2f}% | Vol={m['vol'] * 100:5.2f}% | "
        f"Beta={m['capm_beta']:+5.2f} | TO1w={m['ann_turnover_1w']:4.2f}x | "
        f"TORT={m['ann_turnover_rt']:4.2f}x | Gross={m['avg_gross']:4.2f}"
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    V6_DATA_DIR.mkdir(parents=True, exist_ok=True)
    split = "DEV_VAL_ESCALATION"
    macro_panel, e6_res, eq_panel, e7_res, e7_etf_diag = compute_all_e6_e7(split=split)
    assert_no_sealed_access(macro_panel.dates, split=split)
    assert_no_sealed_access(eq_panel.dates, split=split)
    if macro_panel.dates.size != eq_panel.dates.size or not np.array_equal(
        macro_panel.dates, eq_panel.dates
    ):
        raise RuntimeError(
            "Macro ETF and Supply-Chain Equity date axes are not identically aligned"
        )

    spy_ret = macro_panel.ret_matrix[:, macro_panel.spy_idx]
    e6_r0, _ = combined_sleeve_daily_returns(
        e6_res.weights,
        e6_res.dbo_weights,
        macro_panel.ret_matrix,
        macro_panel.dbo_ret_close_t,
        rt_bps=0.0,
    )
    e6_r25, _ = combined_sleeve_daily_returns(
        e6_res.weights,
        e6_res.dbo_weights,
        macro_panel.ret_matrix,
        macro_panel.dbo_ret_close_t,
        rt_bps=25.0,
    )
    e6_r50, _ = combined_sleeve_daily_returns(
        e6_res.weights,
        e6_res.dbo_weights,
        macro_panel.ret_matrix,
        macro_panel.dbo_ret_close_t,
        rt_bps=50.0,
    )

    e7_r0, _ = combined_sleeve_daily_returns(
        e7_res.stock_weights,
        e7_res.hedge_weights,
        eq_panel.ret_close_t,
        eq_panel.hedge_ret_close_t,
        rt_bps=0.0,
    )
    e7_r25, _ = combined_sleeve_daily_returns(
        e7_res.stock_weights,
        e7_res.hedge_weights,
        eq_panel.ret_close_t,
        eq_panel.hedge_ret_close_t,
        rt_bps=25.0,
    )
    e7_r50, _ = combined_sleeve_daily_returns(
        e7_res.stock_weights,
        e7_res.hedge_weights,
        eq_panel.ret_close_t,
        eq_panel.hedge_ret_close_t,
        rt_bps=50.0,
    )

    e7_etf_r25, _ = combined_sleeve_daily_returns(
        e7_etf_diag.stock_weights,
        np.zeros(macro_panel.dates.size, dtype=np.float64),
        macro_panel.ret_matrix,
        np.zeros(macro_panel.dates.size, dtype=np.float64),
        rt_bps=25.0,
    )

    np.savez_compressed(
        OUT_NPZ_PATH,
        dates=macro_panel.dates.astype("U10"),
        etf_symbols=macro_panel.symbols.astype("U16"),
        dbo_ret=macro_panel.dbo_ret_close_t.astype(np.float64),
        tickers=eq_panel.tickers.astype("U16"),
        hedge_etfs=eq_panel.hedge_etfs.astype("U16"),
        e6_weights=e6_res.weights.astype(np.float64),
        e6_dbo_weights=e6_res.dbo_weights.astype(np.float64),
        e6_ret_0=e6_r0.astype(np.float64),
        e6_ret_25=e6_r25.astype(np.float64),
        e6_ret_50=e6_r50.astype(np.float64),
        e7_stock_weights=e7_res.stock_weights.astype(np.float64),
        e7_hedge_weights=e7_res.hedge_weights.astype(np.float64),
        e7_bab_stock_weights=e7_res.bab_stock_weights.astype(np.float64),
        e7_resmom_stock_weights=e7_res.resmom_stock_weights.astype(np.float64),
        e7_ret_0=e7_r0.astype(np.float64),
        e7_ret_25=e7_r25.astype(np.float64),
        e7_ret_50=e7_r50.astype(np.float64),
        e7_etf_diag_weights=e7_etf_diag.stock_weights.astype(np.float64),
        e7_etf_diag_ret_25=e7_etf_r25.astype(np.float64),
    )

    # Scorecards
    e6_card = _scorecard_for_series(
        macro_panel.dates,
        e6_res.weights,
        e6_res.dbo_weights,
        macro_panel.ret_matrix,
        macro_panel.dbo_ret_close_t,
        spy_ret,
        name="E6",
    )
    e6_sub_cards = {
        k: _scorecard_for_series(
            macro_panel.dates,
            e6_res.sub_weights[k],
            e6_res.sub_dbo_weights[k],
            macro_panel.ret_matrix,
            macro_panel.dbo_ret_close_t,
            spy_ret,
            name=f"E6_{k}",
        )
        for k in ("rates_carry", "credit_carry", "vol_curve", "dbo_uso_carry")
    }
    e7_card = _scorecard_for_series(
        eq_panel.dates,
        e7_res.stock_weights,
        e7_res.hedge_weights,
        eq_panel.ret_close_t,
        eq_panel.hedge_ret_close_t,
        spy_ret,
        name="E7",
    )
    e7_bab_card = _scorecard_for_series(
        eq_panel.dates,
        e7_res.bab_stock_weights,
        e7_res.bab_hedge_weights,
        eq_panel.ret_close_t,
        eq_panel.hedge_ret_close_t,
        spy_ret,
        name="E7_BAB",
    )
    e7_resmom_card = _scorecard_for_series(
        eq_panel.dates,
        e7_res.resmom_stock_weights,
        e7_res.resmom_hedge_weights,
        eq_panel.ret_close_t,
        eq_panel.hedge_ret_close_t,
        spy_ret,
        name="E7_RESMOM",
    )
    e7_etf_card = _scorecard_for_series(
        macro_panel.dates,
        e7_etf_diag.stock_weights,
        np.zeros(macro_panel.dates.size, dtype=np.float64),
        macro_panel.ret_matrix,
        np.zeros(macro_panel.dates.size, dtype=np.float64),
        spy_ret,
        name="E7_ETF_DIAG",
    )

    # Delisting Monte Carlo stress on E7 standalone (DEV and VAL)
    dev_mask = eq_panel.dates <= DEV_END_DATE.isoformat()
    val_mask = (eq_panel.dates >= VAL_START_DATE.isoformat()) & (
        eq_panel.dates <= VAL_END_DATE.isoformat()
    )
    del_mc_dev = delisting_monte_carlo_stress(
        np.maximum(e7_res.stock_weights[dev_mask], 0.0),
        e7_r25[dev_mask],
        annual_hazard=0.02,
        loss_severity=-1.0,
        n_draws=500,
        seed=42,
    )
    del_mc_val = delisting_monte_carlo_stress(
        np.maximum(e7_res.stock_weights[val_mask], 0.0),
        e7_r25[val_mask],
        annual_hazard=0.02,
        loss_severity=-1.0,
        n_draws=500,
        seed=43,
    )

    # DEV correlation checks vs E1
    e1_dates_dev, e1_ret_dev = _load_e1_dev_returns()
    e1_map = {str(d)[:10]: float(r) for d, r in zip(e1_dates_dev, e1_ret_dev, strict=True)}
    idx_dev = [i for i, d in enumerate(macro_panel.dates) if str(d)[:10] in e1_map]
    e1_aligned = np.asarray(
        [e1_map[str(macro_panel.dates[i])[:10]] for i in idx_dev], dtype=np.float64
    )
    corr_e6_e1_dev = float(np.corrcoef(e6_r25[idx_dev], e1_aligned)[0, 1])
    corr_e7_e1_dev = float(np.corrcoef(e7_r25[idx_dev], e1_aligned)[0, 1])
    corr_e6_e7_dev = float(np.corrcoef(e6_r25[dev_mask], e7_r25[dev_mask])[0, 1])
    corr_e6_e7_val = float(np.corrcoef(e6_r25[val_mask], e7_r25[val_mask])[0, 1])

    summary: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "split": split,
        "date_min": str(macro_panel.dates[0]),
        "date_max": str(macro_panel.dates[-1]),
        "n_days": int(macro_panel.dates.size),
        "n_etfs": int(macro_panel.symbols.size),
        "n_tickers": int(eq_panel.tickers.size),
        "n_dev_days": int(np.sum(dev_mask)),
        "n_val_days": int(np.sum(val_mask)),
        "cost_convention": "cost_t = 0.5 * (rt_bps * 1e-4) * sum|dw|; TO_RT = 0.5 * TO_1w",
        "dbo_investable_days": int(np.sum(macro_panel.dbo_is_investable)),
        "e6_vol_curve_dev_corr_e1": float(e6_res.vol_curve_dev_corr_e1),
        "e6_vol_curve_prune_threshold": E6_VOL_PRUNE_CORR_THRESHOLD,
        "e6_vol_curve_pruned": bool(e6_res.vol_curve_pruned),
        "e6_active_components": [
            k
            for k in ("rates_carry", "credit_carry", "vol_curve", "dbo_uso_carry")
            if not (k == "vol_curve" and e6_res.vol_curve_pruned)
        ],
        "e7_max_abs_stock_weight": float(np.max(np.abs(e7_res.stock_weights))),
        "e7_max_abs_ex_ante_beta_bab": float(np.max(np.abs(e7_res.ex_ante_beta_bab))),
        "e7_max_abs_ex_ante_beta_resmom": float(np.max(np.abs(e7_res.ex_ante_beta_resmom))),
        "e7_max_abs_ex_ante_beta_blend": float(np.max(np.abs(e7_res.ex_ante_beta_blend))),
        "e7_delisting_mc_dev": del_mc_dev,
        "e7_delisting_mc_val": del_mc_val,
        "correlations": {
            "e6_vs_e1_dev_25bps": corr_e6_e1_dev,
            "e7_vs_e1_dev_25bps": corr_e7_e1_dev,
            "e6_vs_e7_dev_25bps": corr_e6_e7_dev,
            "e6_vs_e7_val_25bps": corr_e6_e7_val,
        },
        "scorecards": {
            "E6": e6_card,
            "E6_subcomponents": e6_sub_cards,
            "E7": e7_card,
            "E7_BAB": e7_bab_card,
            "E7_RESMOM": e7_resmom_card,
            "E7_ETF_DIAG": e7_etf_card,
        },
    }
    OUT_SUMMARY_PATH.write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")

    print(
        f"Saved {OUT_NPZ_PATH} and {OUT_SUMMARY_PATH} "
        f"({macro_panel.dates.size} days: {macro_panel.dates[0]} .. {macro_panel.dates[-1]})"
    )
    print(
        f"E6 vol_curve vs E1 DEV corr={e6_res.vol_curve_dev_corr_e1:+.4f} "
        f"| PRUNED={e6_res.vol_curve_pruned} (thr={E6_VOL_PRUNE_CORR_THRESHOLD})"
    )
    print(
        f"E7 max|w_stock|={summary['e7_max_abs_stock_weight']:.4f} "
        f"| max|ex_ante_beta| BAB={summary['e7_max_abs_ex_ante_beta_bab']:.6f} "
        f"ResMom={summary['e7_max_abs_ex_ante_beta_resmom']:.6f}"
    )
    for sp_lbl in ("DEV", "VAL"):
        print(f"\n=== {sp_lbl} (0 / 25 / 50 bps) ===")
        for lbl, card in (
            ("E6", e6_card),
            ("E7", e7_card),
            ("E7_BAB", e7_bab_card),
            ("E7_RESMOM", e7_resmom_card),
            ("E7_ETF_DIAG", e7_etf_card),
        ):
            for bps in (0, 25, 50):
                print(_fmt_card(f"{lbl}@{bps}", card[sp_lbl][f"bps_{bps}"]))
        print(f"  -- E6 subcomponents @25 bps ({sp_lbl}) --")
        for k, sc in e6_sub_cards.items():
            print(_fmt_card(f"  {k}", sc[sp_lbl]["bps_25"]))
    print(
        f"\nE7 Delisting MC (2%/yr, -100%, 500 draws): "
        f"DEV p05={del_mc_dev['p05_sr']:+.3f} (base={del_mc_dev['base_sr']:+.3f}) | "
        f"VAL p05={del_mc_val['p05_sr']:+.3f} (base={del_mc_val['base_sr']:+.3f})"
    )


if __name__ == "__main__":
    main()
