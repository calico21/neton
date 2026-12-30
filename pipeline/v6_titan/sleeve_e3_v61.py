"""Neton v6.1 TITAN — Sleeve E3: Bulk SEC Form 3/4/5 Clusters + Cleaned 8-K/BIS/OFAC.

Replaces the tiny 13-event v6.0 Form 4 sample with the full bulk quarterly SEC Form 3/4/5
open-market purchase dataset (excluding Rule 10b5-1 trading plan trades), plus a cleaned
secondary sub-signal combining material non-earnings 8-K filings (strictly excluding Item 2.02)
and Federal Register BIS/OFAC regulatory events.

IRON RULE — ZERO 2025-2026 ACCESS:
    Whenever ``split`` is NOT in ``{"EXPOSED_REGRESSION_CHECK", "STITCHED_OOF_2010_2026",
    "SEALED_TEST_2025_2026"}``, every Parquet read applies an explicit PyArrow pushdown
    filter ``< 2025-01-01`` AND invokes ``assert_no_sealed_access(...)``.

Outputs (Wave 1 DEV/VAL default):
    - ``data/v6_titan/sleeve_e3_v61_dev_val.npz``
    - ``data/v6_titan/sleeve_e3_v61_summary.json``
"""

from __future__ import annotations

import argparse
import bisect
import fcntl
import json
import logging
import math
import re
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
    GPU_LOCK_PATH,
    SEALED_START_DATE,
    V6_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    assert_no_sealed_access,
)
from pipeline.v6_titan.leontief_v6 import (
    DEFAULT_FROZEN_PATH as LEONTIEF_FROZEN_PATH,
)
from pipeline.v6_titan.leontief_v6 import (
    LeontiefV6Graph,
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

logger = logging.getLogger(__name__)

FloatArray = NDArray[np.float64]
BoolArray = NDArray[np.bool_]
IntArray = NDArray[np.int32]

EQUITIES_PATH = V6_DATA_DIR / "supplychain_equities_2010_2026.parquet"
MACRO_ETFS_PATH = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
FORM345_PATH = V6_DATA_DIR / "form345_bulk_2010_2026.parquet"
EDGAR_EVENTS_PATH = V6_DATA_DIR / "edgar_events_2010_2026.parquet"
OUTPUT_NPZ_PATH = V6_DATA_DIR / "sleeve_e3_v61_dev_val.npz"
OUTPUT_SUMMARY_PATH = V6_DATA_DIR / "sleeve_e3_v61_summary.json"

FULL_RANGE_SPLITS = frozenset(
    {"EXPOSED_REGRESSION_CHECK", "STITCHED_OOF_2010_2026", "SEALED_TEST_2025_2026"}
)

HEDGE_ETFS: tuple[str, ...] = (
    "SPY",
    "SMH",
    "XLE",
    "OIH",
    "XLI",
    "XLB",
    "XME",
    "XLU",
    "ITA",
    "JETS",
    "BDRY",
)

SINGLE_STOCK_CAP = 0.03
ADV_FLOOR_USD = 1_000_000.0
ADV_RATIO_CAP = 0.05
CLUSTER_WINDOW_TDAYS = 10
CLUSTER_COOLDOWN_TDAYS = 10
CANDIDATE_HORIZONS: tuple[int, ...] = (10, 20, 30)

CLEAN_8K_ITEMS = frozenset({"1.01", "1.02", "2.06", "4.02", "8.01"})
CLEAN_8K_KW_RE = re.compile(
    r"supply|contract|refiner|pipeline|shipping|tanker|wafer|fab|semiconductor|"
    r"sanction|export|disruption|force majeure|impairment|restatement|"
    r"termination|capacity|shortage",
    re.IGNORECASE,
)

OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
OLLAMA_TAGS_URL = "http://127.0.0.1:11434/api/tags"
OLLAMA_MODEL = "qwen3.5:9b-q4_K_M"
LLM_MAX_DEV_ITEMS = 25
LLM_TIME_BUDGET_SEC = 240.0
LLM_CACHE_PATH = V6_DATA_DIR / "cache" / "sec_form345" / "llm_e3_v61_cache.json"

_NEG_LEXICON = (
    "impairment",
    "restatement",
    "termination",
    "force majeure",
    "disruption",
    "shortage",
    "sanction",
    "restrict",
    "export control",
    "entity list",
    "penalty",
    "block",
    "default",
    "breach",
    "suspend",
    "halt",
    "delay",
)
_POS_LEXICON = (
    "waiver",
    "easing",
    "license",
    "expansion",
    "material definitive agreement",
    "award",
    "capacity expansion",
    "new contract",
    "supply agreement",
    "long-term agreement",
)


@dataclass
class E3Panel:
    """Aligned daily panel matrices for Sleeve E3 v6.1."""

    dates: list[str]
    date_to_idx: dict[str, int]
    tickers: list[str]
    ticker_to_idx: dict[str, int]
    hedge_etfs: list[str]
    hedge_to_idx: dict[str, int]
    eq_ret: FloatArray
    eq_is_investable: BoolArray
    eq_adv_20d: FloatArray
    eq_beta_spy: FloatArray
    eq_beta_sector: FloatArray
    eq_sector_etf_used_idx: IntArray
    hedge_ret: FloatArray
    hedge_is_investable: BoolArray
    hedge_beta_spy: FloatArray


@dataclass(frozen=True)
class InsiderCluster:
    """Multi-insider open-market Form 3/4/5 purchase cluster."""

    ticker: str
    first_tradable_date: str
    t0_idx: int
    n_distinct_owners: int
    n_distinct_accessions: int
    dollar_value: float
    has_officer: bool
    has_director: bool


def _is_full_range_split(split: str) -> bool:
    return split in FULL_RANGE_SPLITS


def _guard_dates(dates: list[str], *, split: str, label: str) -> None:
    if _is_full_range_split(split):
        return
    assert_no_sealed_access(dates, split=split, sealed_start=SEALED_START_DATE)
    cutoff = SEALED_START_DATE.isoformat()
    for d in dates:
        if d >= cutoff:
            raise AssertionError(f"Sealed access blocked in {label}: {d} >= {cutoff}")


def _causal_rolling_mean_20d(mat: FloatArray, window: int = 20) -> FloatArray:
    """Strictly causal trailing mean over rows ``max(0, t-window+1)..t`` ignoring NaNs."""
    n_t, n_m = mat.shape
    out = np.full((n_t, n_m), np.nan, dtype=np.float64)
    if n_t == 0 or n_m == 0:
        return out
    valid = np.isfinite(mat) & (mat > 0.0)
    vals = np.where(valid, mat, 0.0)
    cs_v = np.vstack([np.zeros((1, n_m), dtype=np.float64), np.cumsum(vals, axis=0)])
    cs_c = np.vstack([np.zeros((1, n_m), dtype=np.float64), np.cumsum(valid.astype(np.float64), 0)])
    idx_hi = np.arange(1, n_t + 1)
    idx_lo = np.maximum(0, idx_hi - window)
    num = cs_v[idx_hi] - cs_v[idx_lo]
    den = cs_c[idx_hi] - cs_c[idx_lo]
    mask = den > 0.0
    out[mask] = num[mask] / den[mask]
    return out


def _causal_beta_matrix(
    ret_assets: FloatArray, ret_spy: FloatArray, window: int = 60
) -> FloatArray:
    """Strictly causal rolling beta of each asset to ``SPY`` using ``t-1`` and earlier bars."""
    n_t, n_m = ret_assets.shape
    out = np.ones((n_t, n_m), dtype=np.float64)
    if n_t < 5:
        return out
    # Shift by 1 so bar t only observes returns through t-1 (zero same-day leakage).
    r_a = np.zeros_like(ret_assets)
    r_b = np.zeros(n_t, dtype=np.float64)
    r_a[1:] = np.nan_to_num(ret_assets[:-1], nan=0.0, posinf=0.0, neginf=0.0)
    r_b[1:] = np.nan_to_num(ret_spy[:-1], nan=0.0, posinf=0.0, neginf=0.0)
    valid = np.zeros((n_t, n_m), dtype=np.float64)
    valid[1:] = (np.isfinite(ret_assets[:-1]) & np.isfinite(ret_spy[:-1, None])).astype(np.float64)

    for m in range(n_m):
        va = r_a[:, m]
        vv = valid[:, m]
        vb = r_b * vv
        cs_v = np.concatenate(([0.0], np.cumsum(vv)))
        cs_x = np.concatenate(([0.0], np.cumsum(vb)))
        cs_y = np.concatenate(([0.0], np.cumsum(va * vv)))
        cs_xx = np.concatenate(([0.0], np.cumsum(vb * vb)))
        cs_xy = np.concatenate(([0.0], np.cumsum(va * vb)))

        hi = np.arange(1, n_t + 1)
        lo = np.maximum(0, hi - window)
        cnt = cs_v[hi] - cs_v[lo]
        sx = cs_x[hi] - cs_x[lo]
        sy = cs_y[hi] - cs_y[lo]
        sxx = cs_xx[hi] - cs_xx[lo]
        sxy = cs_xy[hi] - cs_xy[lo]
        denom = sxx - (sx * sx) / np.maximum(cnt, 1.0)
        cov = sxy - (sx * sy) / np.maximum(cnt, 1.0)
        ok = (cnt >= 20.0) & (denom > 1e-10)
        beta = np.ones(n_t, dtype=np.float64)
        beta[ok] = np.clip(cov[ok] / denom[ok], -2.0, 3.0)
        out[:, m] = beta
    return out


def load_e3_panel(
    *,
    split: str = "DEV_VAL_ESCALATION",
    equities_path: Path = EQUITIES_PATH,
    macro_etfs_path: Path = MACRO_ETFS_PATH,
) -> E3Panel:
    """Load aligned equity and hedge-ETF matrices with strict sealed-period pushdown."""
    cutoff_iso = SEALED_START_DATE.isoformat()
    full_range = _is_full_range_split(split)

    hedge_list = list(HEDGE_ETFS)
    hedge_filters: list[Any] = [("symbol", "in", hedge_list)]
    if not full_range:
        hedge_filters.append(("date", "<", cutoff_iso))
    m_tbl = pq.read_table(
        macro_etfs_path,
        columns=["date", "symbol", "is_investable", "ret_close_t"],
        filters=hedge_filters,
    )
    m_dates_raw = [str(d)[:10] for d in m_tbl.column("date").to_pylist()]
    _guard_dates(m_dates_raw, split=split, label="macro_etfs")

    dates = sorted(set(m_dates_raw))
    date_to_idx = {d: i for i, d in enumerate(dates)}
    hedge_to_idx = {h: i for i, h in enumerate(hedge_list)}
    n_t = len(dates)
    n_h = len(hedge_list)

    hedge_ret = np.zeros((n_t, n_h), dtype=np.float64)
    hedge_inv = np.zeros((n_t, n_h), dtype=bool)
    for d_raw, sym_raw, inv_raw, r_raw in zip(
        m_tbl.column("date").to_pylist(),
        m_tbl.column("symbol").to_pylist(),
        m_tbl.column("is_investable").to_pylist(),
        m_tbl.column("ret_close_t").to_pylist(),
        strict=True,
    ):
        d = str(d_raw)[:10]
        sym = str(sym_raw)
        ti = date_to_idx.get(d)
        hi = hedge_to_idx.get(sym)
        if ti is None or hi is None:
            continue
        inv = bool(inv_raw) if inv_raw is not None else False
        rv = float(r_raw) if r_raw is not None and math.isfinite(float(r_raw)) else 0.0
        hedge_ret[ti, hi] = rv
        hedge_inv[ti, hi] = inv

    spy_col = hedge_to_idx["SPY"]
    hedge_beta_spy = _causal_beta_matrix(hedge_ret, hedge_ret[:, spy_col], window=60)
    hedge_beta_spy[:, spy_col] = 1.0

    eq_filters: list[Any] | None = None if full_range else [("date", "<", cutoff_iso)]
    e_tbl = pq.read_table(
        equities_path,
        columns=[
            "date",
            "ticker",
            "sector_etf_used",
            "is_investable",
            "close_lag1",
            "volume_lag1",
            "beta_spy_60d",
            "beta_sector_60d",
            "ret_close_t",
        ],
        filters=eq_filters,
    )
    e_dates_raw = [str(d)[:10] for d in e_tbl.column("date").to_pylist()]
    _guard_dates(e_dates_raw, split=split, label="supplychain_equities")

    tickers = sorted({str(tk) for tk in e_tbl.column("ticker").to_pylist()})
    ticker_to_idx = {tk: i for i, tk in enumerate(tickers)}
    n_m = len(tickers)

    eq_ret = np.zeros((n_t, n_m), dtype=np.float64)
    eq_inv = np.zeros((n_t, n_m), dtype=bool)
    eq_dvol_lag1 = np.full((n_t, n_m), np.nan, dtype=np.float64)
    eq_beta_spy = np.ones((n_t, n_m), dtype=np.float64)
    eq_beta_sector = np.ones((n_t, n_m), dtype=np.float64)
    eq_sec_idx = np.full((n_t, n_m), spy_col, dtype=np.int32)

    for d_raw, tk_raw, sec_raw, inv_raw, c1, v1, bs, bsec, r_raw in zip(
        e_tbl.column("date").to_pylist(),
        e_tbl.column("ticker").to_pylist(),
        e_tbl.column("sector_etf_used").to_pylist(),
        e_tbl.column("is_investable").to_pylist(),
        e_tbl.column("close_lag1").to_pylist(),
        e_tbl.column("volume_lag1").to_pylist(),
        e_tbl.column("beta_spy_60d").to_pylist(),
        e_tbl.column("beta_sector_60d").to_pylist(),
        e_tbl.column("ret_close_t").to_pylist(),
        strict=True,
    ):
        ti = date_to_idx.get(str(d_raw)[:10])
        mi = ticker_to_idx.get(str(tk_raw))
        if ti is None or mi is None:
            continue
        inv = bool(inv_raw) if inv_raw is not None else False
        eq_inv[ti, mi] = inv
        rv = float(r_raw) if r_raw is not None and math.isfinite(float(r_raw)) else 0.0
        eq_ret[ti, mi] = rv
        if c1 is not None and v1 is not None:
            cv = float(c1) * float(v1)
            if math.isfinite(cv) and cv > 0.0:
                eq_dvol_lag1[ti, mi] = cv
        if bs is not None and math.isfinite(float(bs)):
            eq_beta_spy[ti, mi] = float(np.clip(float(bs), -2.0, 3.5))
        if bsec is not None and math.isfinite(float(bsec)):
            eq_beta_sector[ti, mi] = float(np.clip(float(bsec), 0.2, 2.5))
        sec_str = str(sec_raw or "SPY")
        eq_sec_idx[ti, mi] = hedge_to_idx.get(sec_str, spy_col)

    eq_adv_20d = _causal_rolling_mean_20d(eq_dvol_lag1, window=20)
    return E3Panel(
        dates=dates,
        date_to_idx=date_to_idx,
        tickers=tickers,
        ticker_to_idx=ticker_to_idx,
        hedge_etfs=hedge_list,
        hedge_to_idx=hedge_to_idx,
        eq_ret=eq_ret,
        eq_is_investable=eq_inv,
        eq_adv_20d=eq_adv_20d,
        eq_beta_spy=eq_beta_spy,
        eq_beta_sector=eq_beta_sector,
        eq_sector_etf_used_idx=eq_sec_idx,
        hedge_ret=hedge_ret,
        hedge_is_investable=hedge_inv,
        hedge_beta_spy=hedge_beta_spy,
    )


def _first_idx_ge(sorted_dates: list[str], target_iso: str) -> int | None:
    idx = bisect.bisect_left(sorted_dates, target_iso)
    if idx < len(sorted_dates):
        return idx
    return None


def detect_form345_clusters(
    panel: E3Panel,
    *,
    split: str = "DEV_VAL_ESCALATION",
    form345_path: Path = FORM345_PATH,
    window_tdays: int = CLUSTER_WINDOW_TDAYS,
    cooldown_tdays: int = CLUSTER_COOLDOWN_TDAYS,
) -> tuple[list[InsiderCluster], dict[str, Any]]:
    """Detect clean non-10b5-1 multi-insider open-market purchase clusters.

    Requires ``>= 2`` distinct ``rpt_owner_cik`` across ``>= 2`` distinct
    ``accession_number`` within ``window_tdays`` trading days on the same ticker.
    Activation date is strictly the ``first_tradable_date`` of the confirming 2nd+ filing.
    """
    cutoff_iso = SEALED_START_DATE.isoformat()
    filters: list[Any] = [
        ("is_10b5_1", "=", False),
        ("trans_code", "=", "P"),
        ("acq_disp", "=", "A"),
    ]
    if not _is_full_range_split(split):
        filters.append(("first_tradable_date", "<", cutoff_iso))

    tbl = pq.read_table(
        form345_path,
        columns=[
            "accession_number",
            "first_tradable_date",
            "ticker",
            "rpt_owner_cik",
            "owner_relationship",
            "dollar_value",
        ],
        filters=filters,
    )
    ftds = [str(d)[:10] for d in tbl.column("first_tradable_date").to_pylist()]
    _guard_dates(ftds, split=split, label="form345_bulk")

    # Collapse multiple tax-lot lines in a single filing into one owner-filing record.
    filing_agg: dict[tuple[str, str, str, str], list[Any]] = {}
    n_input_rows = len(ftds)
    for acc_r, ftd, tk_r, own_r, rel_r, dv_r in zip(
        tbl.column("accession_number").to_pylist(),
        ftds,
        tbl.column("ticker").to_pylist(),
        tbl.column("rpt_owner_cik").to_pylist(),
        tbl.column("owner_relationship").to_pylist(),
        tbl.column("dollar_value").to_pylist(),
        strict=True,
    ):
        tk = str(tk_r or "").upper().strip()
        own = str(own_r or "").strip()
        acc = str(acc_r or "").strip()
        if not tk or not own or not acc or tk not in panel.ticker_to_idx:
            continue
        dv = float(dv_r) if dv_r is not None else 0.0
        if not math.isfinite(dv) or dv <= 0.0:
            continue
        rel = str(rel_r or "")
        key = (tk, ftd, acc, own)
        if key not in filing_agg:
            filing_agg[key] = [dv, rel == "Officer", rel == "Director"]
        else:
            filing_agg[key][0] += dv
            filing_agg[key][1] = bool(filing_agg[key][1] or rel == "Officer")
            filing_agg[key][2] = bool(filing_agg[key][2] or rel == "Director")

    by_ticker: dict[str, list[tuple[int, str, str, str, float, bool, bool]]] = {}
    for (tk, ftd, acc, own), vals in filing_agg.items():
        t_idx = _first_idx_ge(panel.dates, ftd)
        if t_idx is None:
            continue
        by_ticker.setdefault(tk, []).append(
            (t_idx, panel.dates[t_idx], acc, own, float(vals[0]), bool(vals[1]), bool(vals[2]))
        )

    clusters: list[InsiderCluster] = []
    for tk in sorted(by_ticker):
        events = sorted(by_ticker[tk], key=lambda x: (x[0], x[2], x[3]))
        last_trigger_idx = -10_000
        for i, (t_idx, t_iso, _acc, _own, _dv, _off, _dir) in enumerate(events):
            if t_idx - last_trigger_idx <= cooldown_tdays:
                continue
            lo_idx = t_idx - window_tdays
            win_owners: set[str] = set()
            win_accs: set[str] = set()
            win_dval = 0.0
            has_off = False
            has_dir = False
            j = i
            while j >= 0 and events[j][0] >= lo_idx:
                win_accs.add(events[j][2])
                win_owners.add(events[j][3])
                win_dval += events[j][4]
                has_off = has_off or events[j][5]
                has_dir = has_dir or events[j][6]
                j -= 1
            if len(win_owners) >= 2 and len(win_accs) >= 2:
                clusters.append(
                    InsiderCluster(
                        ticker=tk,
                        first_tradable_date=t_iso,
                        t0_idx=t_idx,
                        n_distinct_owners=len(win_owners),
                        n_distinct_accessions=len(win_accs),
                        dollar_value=win_dval,
                        has_officer=has_off,
                        has_director=has_dir,
                    )
                )
                last_trigger_idx = t_idx

    clusters.sort(key=lambda c: (c.t0_idx, c.ticker))
    dev_end = DEV_END_DATE.isoformat()
    val_start = VAL_START_DATE.isoformat()
    val_end = VAL_END_DATE.isoformat()
    counts: dict[str, int] = {"DEV_2010_2022": 0, "VAL_2023_2024": 0}
    if _is_full_range_split(split):
        counts["SEALED_2025_2026"] = 0
    for c in clusters:
        if c.first_tradable_date <= dev_end:
            counts["DEV_2010_2022"] += 1
        elif val_start <= c.first_tradable_date <= val_end:
            counts["VAL_2023_2024"] += 1
        elif _is_full_range_split(split):
            counts["SEALED_2025_2026"] += 1

    meta: dict[str, Any] = {
        "n_clean_p_a_rows_loaded": n_input_rows,
        "n_owner_filings": len(filing_agg),
        "n_clusters_total_loaded": len(clusters),
        "cluster_counts_by_split": counts,
        "window_tdays": window_tdays,
        "cooldown_tdays": cooldown_tdays,
    }
    return clusters, meta


def _parse_item_codes(raw: Any) -> set[str]:
    if raw is None:
        return set()
    return {tok.strip() for tok in str(raw).replace(";", ",").split(",") if tok.strip()}


def _lexicon_polarity(text: str) -> tuple[int, str]:
    low = text.lower()
    neg_hit = next((kw for kw in _NEG_LEXICON if kw in low), "")
    pos_hit = next((kw for kw in _POS_LEXICON if kw in low), "")
    if neg_hit and not pos_hit:
        return -1, neg_hit
    if pos_hit and not neg_hit:
        return 1, pos_hit
    if neg_hit and pos_hit:
        return (-1, neg_hit) if low.find(neg_hit) < low.find(pos_hit) else (1, pos_hit)
    return 0, ""


def _unload_ollama() -> None:
    try:
        with httpx.Client(timeout=15.0) as client:
            client.post(
                OLLAMA_CHAT_URL,
                json={"model": OLLAMA_MODEL, "messages": [], "keep_alive": 0},
            )
    except httpx.HTTPError:
        pass


def load_and_ground_cleaned_events(
    *,
    split: str = "DEV_VAL_ESCALATION",
    edgar_path: Path = EDGAR_EVENTS_PATH,
    enable_llm: bool = True,
    max_llm_items: int = LLM_MAX_DEV_ITEMS,
    llm_time_budget_sec: float = LLM_TIME_BUDGET_SEC,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Load cleaned non-2.02 8-K + BIS/OFAC events and run strict verbatim LLM grounding.

    LLM scoring runs strictly on unscored ``DEV``-only (``<= 2022-12-31``) rows so ``VAL``
    and sealed ``2025-2026`` are never exposed during LLM curation.
    """
    cutoff_iso = SEALED_START_DATE.isoformat()
    filters: list[Any] = [("source", "in", ["SEC_8K", "FEDREG_BIS", "FEDREG_OFAC"])]
    if not _is_full_range_split(split):
        filters.append(("first_tradable_date", "<", cutoff_iso))

    tbl = pq.read_table(
        edgar_path,
        columns=[
            "event_id",
            "event_date",
            "first_tradable_date",
            "source",
            "event_type",
            "ticker",
            "item_codes",
            "title",
            "source_text",
            "polarity",
            "polarity_source",
            "quote",
            "quote_grounded",
            "llm_attempted",
        ],
        filters=filters,
    )
    ftds = [str(d)[:10] for d in tbl.column("first_tradable_date").to_pylist()]
    _guard_dates(ftds, split=split, label="edgar_events")

    events: list[dict[str, Any]] = []
    excluded_202 = 0
    excluded_8k_filter = 0
    pre_grounded_reused = 0
    pre_grounded_rejected = 0

    for eid, ed, ftd, src, et, tk, ic, title, stxt, pol, psrc, qt, qg, latt in zip(
        tbl.column("event_id").to_pylist(),
        tbl.column("event_date").to_pylist(),
        ftds,
        tbl.column("source").to_pylist(),
        tbl.column("event_type").to_pylist(),
        tbl.column("ticker").to_pylist(),
        tbl.column("item_codes").to_pylist(),
        tbl.column("title").to_pylist(),
        tbl.column("source_text").to_pylist(),
        tbl.column("polarity").to_pylist(),
        tbl.column("polarity_source").to_pylist(),
        tbl.column("quote").to_pylist(),
        tbl.column("quote_grounded").to_pylist(),
        tbl.column("llm_attempted").to_pylist(),
        strict=True,
    ):
        src_s = str(src or "")
        title_s = str(title or "")
        text_s = str(stxt or "")
        if src_s == "SEC_8K":
            codes = _parse_item_codes(ic)
            if "2.02" in codes:
                excluded_202 += 1
                continue
            if not (codes & CLEAN_8K_ITEMS):
                excluded_8k_filter += 1
                continue
            if not CLEAN_8K_KW_RE.search(f"{title_s} {text_s}"):
                excluded_8k_filter += 1
                continue

        # Re-verify any pre-existing LLM grounding verbatim.
        pol_i = int(pol) if pol is not None else 0
        psrc_s = str(psrc or "lexicon_fallback")
        quote_s = str(qt or "")
        qg_b = bool(qg)
        if psrc_s == "llm_grounded":
            if quote_s and len(quote_s.strip()) >= 8 and quote_s in text_s and pol_i in (-1, 0, 1):
                qg_b = True
                pre_grounded_reused += 1
            else:
                pre_grounded_rejected += 1
                pol_i, lex_span = _lexicon_polarity(f"{title_s} {text_s}")
                psrc_s = "lexicon_fallback"
                quote_s = lex_span
                qg_b = bool(lex_span and lex_span in text_s)

        events.append(
            {
                "event_id": str(eid),
                "event_date": str(ed)[:10],
                "first_tradable_date": ftd,
                "source": src_s,
                "event_type": str(et or ""),
                "ticker": str(tk or "").upper().strip(),
                "item_codes": str(ic or ""),
                "title": title_s,
                "source_text": text_s,
                "polarity": pol_i,
                "polarity_source": psrc_s,
                "quote": quote_s,
                "quote_grounded": qg_b,
                "llm_attempted": bool(latt),
            }
        )

    # Select up to max_llm_items highest-impact UNSCORED DEV-only events.
    dev_end = DEV_END_DATE.isoformat()

    def _impact_key(ev: dict[str, Any]) -> tuple[int, int, str]:
        src = ev["source"]
        codes = _parse_item_codes(ev["item_codes"])
        if src == "SEC_8K" and (codes & {"2.06", "4.02"}):
            tier = 0
        elif src == "SEC_8K" and "1.02" in codes:
            tier = 1
        elif src in ("FEDREG_BIS", "FEDREG_OFAC"):
            tier = 2
        elif src == "SEC_8K" and "1.01" in codes:
            tier = 3
        else:
            tier = 4
        return (tier, -len(ev["source_text"]), ev["event_id"])

    llm_candidates = [
        ev
        for ev in events
        if ev["first_tradable_date"] <= dev_end
        and ev["polarity_source"] != "llm_grounded"
        and not ev["llm_attempted"]
        and len(ev["source_text"].strip()) >= 40
    ]
    llm_candidates.sort(key=_impact_key)
    llm_targets = llm_candidates[: max(0, int(max_llm_items))]

    llm_stats: dict[str, Any] = {
        "ollama_available": False,
        "ollama_model": OLLAMA_MODEL,
        "enabled": enable_llm,
        "pre_grounded_reused": pre_grounded_reused,
        "pre_grounded_rejected": pre_grounded_rejected,
        "new_targets_selected": len(llm_targets),
        "new_attempted": 0,
        "new_grounded": 0,
        "new_rejected": 0,
        "new_errors": 0,
        "elapsed_sec": 0.0,
        "grounding_violations": 0,
    }

    llm_cache: dict[str, dict[str, Any]] = {}
    if LLM_CACHE_PATH.exists():
        try:
            loaded_c = json.loads(LLM_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded_c, dict):
                llm_cache = loaded_c
        except ValueError:
            llm_cache = {}

    pending_targets: list[dict[str, Any]] = []
    for ev in llm_targets:
        eid = str(ev["event_id"])
        cached = llm_cache.get(eid)
        if isinstance(cached, dict):
            ev["llm_attempted"] = True
            llm_stats["new_attempted"] += 1
            pol_c = cached.get("polarity")
            quote_c = cached.get("quote")
            if (
                isinstance(pol_c, int)
                and not isinstance(pol_c, bool)
                and pol_c in (-1, 0, 1)
                and isinstance(quote_c, str)
                and len(quote_c.strip()) >= 8
                and quote_c in ev["source_text"]
            ):
                ev["polarity"] = pol_c
                ev["polarity_source"] = "llm_grounded"
                ev["quote"] = quote_c
                ev["quote_grounded"] = True
                llm_stats["new_grounded"] += 1
            else:
                llm_stats["new_rejected"] += 1
        else:
            pending_targets.append(ev)

    if enable_llm and pending_targets:
        try:
            with httpx.Client(timeout=5.0) as ping:
                llm_stats["ollama_available"] = ping.get(OLLAMA_TAGS_URL).status_code == 200
        except httpx.HTTPError:
            llm_stats["ollama_available"] = False

    if enable_llm and llm_stats["ollama_available"] and pending_targets:
        GPU_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        LLM_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        with GPU_LOCK_PATH.open("w", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                with httpx.Client(timeout=45.0) as client:
                    for ev in pending_targets:
                        if time.monotonic() - t0 >= llm_time_budget_sec:
                            logger.warning(
                                "LLM time budget %.0fs hit; stopping batch.", llm_time_budget_sec
                            )
                            break
                        src_excerpt = ev["source_text"][:1800]
                        prompt = (
                            "Classify the supply-chain/equity polarity of this SEC/BIS/OFAC "
                            "filing excerpt. Respond ONLY with JSON matching: "
                            '{"polarity": -1 | 0 | 1, '
                            '"quote": "<exact verbatim substring copied verbatim from excerpt>"}.'
                            "\n-1 = restrictive/adverse/sanctions/impairment/restatement/"
                            "termination/disruption; 0 = neutral/routine; "
                            "+1 = easing/waiver/expansion/new material contract.\n\n"
                            f"EXCERPT:\n{src_excerpt}"
                        )
                        payload = {
                            "model": OLLAMA_MODEL,
                            "messages": [{"role": "user", "content": prompt}],
                            "stream": False,
                            "think": False,
                            "keep_alive": 0,
                            "format": "json",
                            "options": {"num_ctx": 4096, "temperature": 0.0},
                        }
                        ev["llm_attempted"] = True
                        llm_stats["new_attempted"] += 1
                        try:
                            resp = client.post(OLLAMA_CHAT_URL, json=payload)
                            if resp.status_code != 200:
                                llm_stats["new_errors"] += 1
                                llm_stats["new_rejected"] += 1
                                continue
                            content = str(
                                ((resp.json().get("message") or {}).get("content")) or ""
                            ).strip()
                            parsed = json.loads(content)
                            pol_new = parsed.get("polarity")
                            quote_new = parsed.get("quote")
                            ok_pol = (
                                isinstance(pol_new, int)
                                and not isinstance(pol_new, bool)
                                and pol_new in (-1, 0, 1)
                            )
                            ok_quote = (
                                isinstance(quote_new, str)
                                and len(quote_new.strip()) >= 8
                                and quote_new in ev["source_text"]
                            )
                            llm_cache[str(ev["event_id"])] = {
                                "polarity": pol_new if ok_pol else None,
                                "quote": quote_new if isinstance(quote_new, str) else "",
                                "accepted": bool(ok_pol and ok_quote),
                            }
                            if ok_pol and ok_quote:
                                ev["polarity"] = pol_new
                                ev["polarity_source"] = "llm_grounded"
                                ev["quote"] = quote_new
                                ev["quote_grounded"] = True
                                llm_stats["new_grounded"] += 1
                            else:
                                llm_stats["new_rejected"] += 1
                        except (httpx.HTTPError, ValueError, KeyError, TypeError):
                            llm_stats["new_errors"] += 1
                            llm_stats["new_rejected"] += 1
            finally:
                _unload_ollama()
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
        LLM_CACHE_PATH.write_text(json.dumps(llm_cache, indent=2), encoding="utf-8")
        llm_stats["elapsed_sec"] = round(time.monotonic() - t0, 2)

    # Final hard audit: zero ungrounded LLM quotes anywhere.
    violations = 0
    for ev in events:
        if ev["polarity_source"] == "llm_grounded" and not (
            ev["quote"] and ev["quote"] in ev["source_text"]
        ):
            violations += 1
    llm_stats["grounding_violations"] = violations
    if violations > 0:
        raise AssertionError(f"LLM quote grounding invariant violated: {violations} bad quotes")

    n_8k = sum(1 for e in events if e["source"] == "SEC_8K")
    n_bis = sum(1 for e in events if e["source"] == "FEDREG_BIS")
    n_ofac = sum(1 for e in events if e["source"] == "FEDREG_OFAC")
    info: dict[str, Any] = {
        "n_cleaned_total": len(events),
        "n_cleaned_8k": n_8k,
        "n_fedreg_bis": n_bis,
        "n_fedreg_ofac": n_ofac,
        "excluded_item_202": excluded_202,
        "excluded_8k_non_material_or_no_kw": excluded_8k_filter,
        "llm": llm_stats,
    }
    return events, info


def _apply_spy_beta_neutralization(
    w_s: FloatArray,
    w_h: FloatArray,
    panel: E3Panel,
) -> tuple[FloatArray, FloatArray]:
    """Enforce ``|w_s| <= SINGLE_STOCK_CAP`` and residual ex-ante ``beta_SPY == 0``."""
    spy_col = panel.hedge_to_idx["SPY"]
    w_s_out = np.clip(w_s, -SINGLE_STOCK_CAP, SINGLE_STOCK_CAP)
    w_h_out = w_h.copy()
    port_beta = np.sum(w_s_out * panel.eq_beta_spy, axis=1) + np.sum(
        w_h_out * panel.hedge_beta_spy, axis=1
    )
    # Subtract residual SPY beta strictly using SPY ETF (beta=1.0).
    w_h_out[:, spy_col] -= port_beta
    return w_s_out, w_h_out


def build_form345_weights(
    panel: E3Panel,
    clusters: list[InsiderCluster],
    *,
    horizon_tdays: int,
    base_weight: float = 0.015,
    decay_mode: str = "equal",
) -> tuple[FloatArray, FloatArray]:
    """Build single-stock long + beta-scaled sector-hedged weights from Form 3/4/5 clusters."""
    n_t = len(panel.dates)
    n_m = len(panel.tickers)
    n_h = len(panel.hedge_etfs)
    spy_col = panel.hedge_to_idx["SPY"]

    w_s_raw = np.zeros((n_t, n_m), dtype=np.float64)
    w_h_raw = np.zeros((n_t, n_h), dtype=np.float64)

    for cl in clusters:
        mi = panel.ticker_to_idx.get(cl.ticker)
        if mi is None:
            continue
        t0 = cl.t0_idx
        if t0 >= n_t:
            continue
        # Strictly causal t-1 trailing 20d ADV normalization (capped to avoid tiny-ADV blowups).
        adv_raw = float(panel.eq_adv_20d[t0, mi])
        adv_eff = max(ADV_FLOOR_USD, adv_raw) if math.isfinite(adv_raw) and adv_raw > 0 else 5e7
        adv_ratio = float(np.clip(cl.dollar_value / adv_eff, 0.0, ADV_RATIO_CAP))
        adv_mult = float(np.clip(math.sqrt(adv_ratio / 0.002), 0.5, 2.0))
        entry_wt = min(SINGLE_STOCK_CAP, base_weight * adv_mult)

        # Freeze entry sector ETF & beta_sector_60d to avoid noisy daily hedge churn.
        entry_hi = int(panel.eq_sector_etf_used_idx[t0, mi])
        if not panel.hedge_is_investable[t0, entry_hi]:
            entry_hi = spy_col
        entry_bsec = float(panel.eq_beta_sector[t0, mi])

        for k in range(horizon_tdays):
            tk_idx = t0 + k
            if tk_idx >= n_t:
                break
            if not panel.eq_is_investable[tk_idx, mi]:
                continue
            mult = 1.0 if decay_mode == "equal" else float(horizon_tdays - k) / float(horizon_tdays)
            wt = entry_wt * mult
            w_s_raw[tk_idx, mi] += wt
            hi = entry_hi if panel.hedge_is_investable[tk_idx, entry_hi] else spy_col
            w_h_raw[tk_idx, hi] -= wt * entry_bsec

    return _apply_spy_beta_neutralization(w_s_raw, w_h_raw, panel)


def _fedreg_node(source: str, title: str) -> str:
    tl = title.lower()
    if source == "FEDREG_BIS":
        if "memory" in tl or "dram" in tl or "hbm" in tl:
            return "BN_DRAM_NAND"
        if "foundry" in tl or "advanced computing" in tl:
            return "BN_FOUNDRY_LEADING"
        return "BN_EUV_LITHO"
    if any(k in tl for k in ("hormuz", "iran", "persian gulf", "tanker", "maritime")):
        return "CHOKE_HORMUZ"
    return "BN_CRUDE_BRENT"


def build_cleaned_8k_fedreg_delta_weights(
    panel: E3Panel,
    cleaned_events: list[dict[str, Any]],
    *,
    graph: LeontiefV6Graph | None = None,
    horizon_8k: int = 10,
    horizon_fedreg: int = 10,
    base_weight_8k: float = 0.008,
    basket_gross_fedreg: float = 0.02,
) -> tuple[FloatArray, FloatArray, dict[str, int]]:
    """Build incremental delta weights from cleaned non-2.02 8-K and BIS/OFAC events."""
    n_t = len(panel.dates)
    n_m = len(panel.tickers)
    n_h = len(panel.hedge_etfs)
    spy_col = panel.hedge_to_idx["SPY"]

    dw_s = np.zeros((n_t, n_m), dtype=np.float64)
    dw_h = np.zeros((n_t, n_h), dtype=np.float64)
    act_counts = {"clean_8k_activated": 0, "bis_activated": 0, "ofac_activated": 0}

    for ev in cleaned_events:
        pol = int(ev.get("polarity") or 0)
        if pol == 0:
            continue
        t0 = _first_idx_ge(panel.dates, str(ev["first_tradable_date"])[:10])
        if t0 is None or t0 >= n_t:
            continue
        src = str(ev["source"])

        if src == "SEC_8K":
            tk = str(ev.get("ticker") or "")
            mi = panel.ticker_to_idx.get(tk)
            if mi is None:
                continue
            codes = _parse_item_codes(ev.get("item_codes"))
            is_high = bool(codes & {"1.02", "2.06", "4.02"}) or (
                ev.get("polarity_source") == "llm_grounded"
            )
            wt_entry = float(pol) * base_weight_8k * (1.25 if is_high else 0.75)
            entry_hi = int(panel.eq_sector_etf_used_idx[t0, mi])
            if not panel.hedge_is_investable[t0, entry_hi]:
                entry_hi = spy_col
            entry_bsec = float(panel.eq_beta_sector[t0, mi])
            act_counts["clean_8k_activated"] += 1
            for k in range(horizon_8k):
                tk_idx = t0 + k
                if tk_idx >= n_t:
                    break
                if not panel.eq_is_investable[tk_idx, mi]:
                    continue
                dw_s[tk_idx, mi] += wt_entry
                hi = entry_hi if panel.hedge_is_investable[tk_idx, entry_hi] else spy_col
                dw_h[tk_idx, hi] -= wt_entry * entry_bsec

        elif src in ("FEDREG_BIS", "FEDREG_OFAC") and graph is not None:
            node = _fedreg_node(src, str(ev.get("title") or ""))
            dx_map = propagate_shock(
                graph,
                node,
                magnitude=-float(pol),
                z_tightness=0.0,
                alpha=0.0,
                gamma=0.65,
            )
            dx_vec = np.asarray([dx_map.get(tk, 0.0) for tk in panel.tickers], dtype=np.float64)
            l1 = float(np.sum(np.abs(dx_vec)))
            if l1 <= 1e-12:
                continue
            basket = basket_gross_fedreg * (dx_vec / l1)
            active_cols = np.flatnonzero(np.abs(basket) > 1e-10)
            if active_cols.size == 0:
                continue
            if src == "FEDREG_BIS":
                act_counts["bis_activated"] += 1
            else:
                act_counts["ofac_activated"] += 1
            for k in range(horizon_fedreg):
                tk_idx = t0 + k
                if tk_idx >= n_t:
                    break
                for mi_np in active_cols:
                    mi = int(mi_np)
                    if not panel.eq_is_investable[tk_idx, mi]:
                        continue
                    wt = float(basket[mi])
                    dw_s[tk_idx, mi] += wt
                    hi = int(panel.eq_sector_etf_used_idx[tk_idx, mi])
                    if not panel.hedge_is_investable[tk_idx, hi]:
                        hi = spy_col
                    dw_h[tk_idx, hi] -= wt * float(panel.eq_beta_sector[tk_idx, mi])

    return dw_s, dw_h, act_counts


def compute_portfolio_returns(
    w_stock: FloatArray,
    w_hedge: FloatArray,
    ret_stock: FloatArray,
    ret_hedge: FloatArray,
) -> tuple[FloatArray, FloatArray, FloatArray, FloatArray]:
    """Return ``(gross, turnover_1w, net_25bps, net_50bps)`` using exact v6.0 cost formula."""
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


def _evaluate_window(
    name: str,
    mask: BoolArray,
    w_s: FloatArray,
    w_h: FloatArray,
    gross: FloatArray,
    to_1w: FloatArray,
    net_25: FloatArray,
    net_50: FloatArray,
    spy_ret: FloatArray,
    *,
    run_delisting_mc: bool = True,
) -> dict[str, Any]:
    n_obs = int(np.sum(mask))
    if n_obs < 5:
        return {"window": name, "n_obs": n_obs}
    g = gross[mask]
    n25 = net_25[mask]
    n50 = net_50[mask]
    to = to_1w[mask]
    spy = spy_ret[mask]
    ws_m = w_s[mask]
    wh_m = w_h[mask]

    avg_to_1w = float(np.mean(to))
    ann_to_1w = avg_to_1w * 252.0
    ann_to_rt = 2.0 * ann_to_1w
    avg_gross = float(np.mean(np.sum(np.abs(ws_m), axis=1) + np.sum(np.abs(wh_m), axis=1)))
    avg_stock_gross = float(np.mean(np.sum(np.abs(ws_m), axis=1)))
    capm_n25 = capm_alpha_beta(n25, spy, periods_per_year=252.0)

    out: dict[str, Any] = {
        "window": name,
        "n_obs": n_obs,
        "gross_sharpe": round(annualized_sharpe(g), 4),
        "gross_cagr": round(annualized_cagr(g), 5),
        "net_25_sharpe": round(annualized_sharpe(n25), 4),
        "net_25_sortino": round(annualized_sortino(n25), 4),
        "net_25_cagr": round(annualized_cagr(n25), 5),
        "net_25_vol": round(annualized_vol(n25), 5),
        "net_25_max_dd": round(max_drawdown(n25), 5),
        "net_50_sharpe": round(annualized_sharpe(n50), 4),
        "net_50_sortino": round(annualized_sortino(n50), 4),
        "net_50_cagr": round(annualized_cagr(n50), 5),
        "net_50_max_dd": round(max_drawdown(n50), 5),
        "beta_spy_net25": round(capm_n25["beta"], 5),
        "alpha_ann_net25": round(capm_n25["alpha_ann"], 5),
        "alpha_tstat_net25": round(capm_n25["alpha_tstat"], 3),
        "avg_daily_turnover_1w": round(avg_to_1w, 6),
        "ann_turnover_1w": round(ann_to_1w, 4),
        "ann_turnover_rt": round(ann_to_rt, 4),
        "ann_turnover_rt_per_gross": round(ann_to_rt / max(avg_gross, 1e-6), 4),
        "avg_gross_leverage": round(avg_gross, 5),
        "avg_stock_gross": round(avg_stock_gross, 5),
        "max_abs_stock_weight": round(float(np.max(np.abs(ws_m))), 5),
    }
    if run_delisting_mc:
        w_pos = np.maximum(ws_m, 0.0)
        mc_n25 = delisting_monte_carlo_stress(
            w_pos, n25, annual_hazard=0.02, loss_severity=-1.0, n_draws=500, seed=42
        )
        out["delisting_mc_net25"] = {k: round(float(v), 4) for k, v in mc_n25.items()}
    return out


def run_e3_v61(
    *,
    split: str = "DEV_VAL_ESCALATION",
    selected_horizon: int | None = None,
    enable_llm: bool = True,
    save_artifacts: bool = True,
    output_npz: Path = OUTPUT_NPZ_PATH,
    output_summary: Path = OUTPUT_SUMMARY_PATH,
) -> dict[str, Any]:
    """Run Sleeve E3 v6.1 cleanly for Wave 1 (DEV/VAL) or Wave 2/3 (full 2010-2026)."""
    t_start = time.monotonic()
    panel = load_e3_panel(split=split)
    clusters, cluster_meta = detect_form345_clusters(panel, split=split)
    cleaned_events, cleaned_meta = load_and_ground_cleaned_events(
        split=split, enable_llm=enable_llm
    )

    graph: LeontiefV6Graph | None = None
    if LEONTIEF_FROZEN_PATH.exists():
        try:
            graph = load_leontief_v6(LEONTIEF_FROZEN_PATH)
        except Exception as exc:
            logger.warning("Could not load frozen Leontief graph (%s); skipping FedReg map.", exc)

    dates_arr = np.asarray(panel.dates, dtype="<U10")
    dev_mask = dates_arr <= DEV_END_DATE.isoformat()
    val_mask = (dates_arr >= VAL_START_DATE.isoformat()) & (dates_arr <= VAL_END_DATE.isoformat())
    full_range = _is_full_range_split(split)
    sealed_mask = dates_arr >= SEALED_START_DATE.isoformat()
    spy_ret = panel.hedge_ret[:, panel.hedge_to_idx["SPY"]]

    # Horizon sweep STRICTLY inside DEV (2010-2022) when not explicitly pre-frozen.
    horizon_sweep_dev: dict[str, dict[str, Any]] = {}
    best_h = 20
    best_key = (-1e9, -1e9)
    for h in CANDIDATE_HORIZONS:
        ws_h, wh_h = build_form345_weights(panel, clusters, horizon_tdays=h, decay_mode="equal")
        g_h, to_h, n25_h, n50_h = compute_portfolio_returns(
            ws_h, wh_h, panel.eq_ret, panel.hedge_ret
        )
        dev_eval = _evaluate_window(
            f"DEV_H{h}",
            dev_mask,
            ws_h,
            wh_h,
            g_h,
            to_h,
            n25_h,
            n50_h,
            spy_ret,
            run_delisting_mc=False,
        )
        horizon_sweep_dev[f"H{h}"] = dev_eval
        score_key = (float(dev_eval["net_25_sharpe"]), -float(dev_eval["ann_turnover_rt"]))
        if score_key > best_key:
            best_key = score_key
            best_h = h

    h_star = int(selected_horizon) if selected_horizon is not None else best_h

    # Variant 1: E3_FORM345_ONLY (horizon H*)
    ws_f, wh_f = build_form345_weights(panel, clusters, horizon_tdays=h_star, decay_mode="equal")
    g_f, to_f, n25_f, n50_f = compute_portfolio_returns(ws_f, wh_f, panel.eq_ret, panel.hedge_ret)

    # Variant 2: E3_FORM345_PLUS_8K (Form 3/4/5 + cleaned non-2.02 8-K + BIS/OFAC)
    dw_s, dw_h, act_8k_counts = build_cleaned_8k_fedreg_delta_weights(
        panel, cleaned_events, graph=graph
    )
    ws_p, wh_p = _apply_spy_beta_neutralization(ws_f + dw_s, wh_f + dw_h, panel)
    g_p, to_p, n25_p, n50_p = compute_portfolio_returns(ws_p, wh_p, panel.eq_ret, panel.hedge_ret)

    def _variant_windows(
        ws: FloatArray,
        wh: FloatArray,
        g: FloatArray,
        to: FloatArray,
        n25: FloatArray,
        n50: FloatArray,
    ) -> dict[str, Any]:
        out: dict[str, Any] = {
            "DEV_2010_2022": _evaluate_window(
                "DEV_2010_2022", dev_mask, ws, wh, g, to, n25, n50, spy_ret
            ),
            "VAL_2023_2024": _evaluate_window(
                "VAL_2023_2024", val_mask, ws, wh, g, to, n25, n50, spy_ret
            ),
        }
        if full_range and int(np.sum(sealed_mask)) >= 5:
            out["SEALED_2025_2026"] = _evaluate_window(
                "SEALED_2025_2026", sealed_mask, ws, wh, g, to, n25, n50, spy_ret
            )
            all_mask = np.ones(len(panel.dates), dtype=bool)
            out["FULL_2010_2026"] = _evaluate_window(
                "FULL_2010_2026", all_mask, ws, wh, g, to, n25, n50, spy_ret
            )
        return out

    res_form345 = _variant_windows(ws_f, wh_f, g_f, to_f, n25_f, n50_f)
    res_plus8k = _variant_windows(ws_p, wh_p, g_p, to_p, n25_p, n50_p)

    # Verify hard constraints across loaded window.
    max_abs_f = float(np.max(np.abs(ws_f)))
    max_abs_p = float(np.max(np.abs(ws_p)))
    assert max_abs_f <= SINGLE_STOCK_CAP + 1e-9, f"Cap violated on E3_FORM345_ONLY: {max_abs_f}"
    assert max_abs_p <= SINGLE_STOCK_CAP + 1e-9, f"Cap violated on E3_FORM345_PLUS_8K: {max_abs_p}"

    if save_artifacts:
        output_npz.parent.mkdir(parents=True, exist_ok=True)
        np.savez_compressed(
            output_npz,
            dates=np.asarray(panel.dates, dtype="<U10"),
            tickers=np.asarray(panel.tickers, dtype="<U12"),
            hedge_etfs=np.asarray(panel.hedge_etfs, dtype="<U8"),
            equity_ret_matrix=panel.eq_ret,
            hedge_ret_matrix=panel.hedge_ret,
            e3_form345_stock_weights=ws_f,
            e3_form345_hedge_weights=wh_f,
            e3_plus8k_stock_weights=ws_p,
            e3_plus8k_hedge_weights=wh_p,
            e3_form345_daily_gross=g_f,
            e3_form345_daily_net_25=n25_f,
            e3_form345_daily_net_50=n50_f,
            e3_plus8k_daily_gross=g_p,
            e3_plus8k_daily_net_25=n25_p,
            e3_plus8k_daily_net_50=n50_p,
        )

    summary: dict[str, Any] = {
        "built_at_utc": datetime.now(UTC).isoformat(),
        "elapsed_sec": round(time.monotonic() - t_start, 2),
        "split": split,
        "date_min": panel.dates[0] if panel.dates else None,
        "date_max": panel.dates[-1] if panel.dates else None,
        "n_dates": len(panel.dates),
        "n_tickers": len(panel.tickers),
        "hedge_etfs": panel.hedge_etfs,
        "single_stock_cap": SINGLE_STOCK_CAP,
        "cost_convention": "cost_t = (rt_bps * 1e-4) * 0.5 * (sum|dw_s| + sum|dw_h|)",
        "selected_horizon_tdays": h_star,
        "horizon_selection_basis": "DEV_2010_2022_net_25_sharpe",
        "horizon_sweep_dev": horizon_sweep_dev,
        "form345_clusters": cluster_meta,
        "cleaned_8k_fedreg": cleaned_meta,
        "cleaned_8k_fedreg_activations": act_8k_counts,
        "E3_FORM345_ONLY": res_form345,
        "E3_FORM345_PLUS_8K": res_plus8k,
    }
    if save_artifacts:
        output_summary.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Neton v6.1 TITAN Sleeve E3.")
    parser.add_argument("--split", default="DEV_VAL_ESCALATION")
    parser.add_argument("--horizon", type=int, default=None)
    parser.add_argument("--no-llm", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    summary = run_e3_v61(
        split=args.split,
        selected_horizon=args.horizon,
        enable_llm=not args.no_llm,
    )
    logger.info(
        "E3 v6.1 done in %.1fs | H*=%dd | clusters=%s | "
        "FORM345 DEV SR25=%.3f VAL SR25=%.3f | PLUS8K DEV SR25=%.3f VAL SR25=%.3f",
        summary["elapsed_sec"],
        summary["selected_horizon_tdays"],
        summary["form345_clusters"]["cluster_counts_by_split"],
        summary["E3_FORM345_ONLY"]["DEV_2010_2022"]["net_25_sharpe"],
        summary["E3_FORM345_ONLY"]["VAL_2023_2024"]["net_25_sharpe"],
        summary["E3_FORM345_PLUS_8K"]["DEV_2010_2022"]["net_25_sharpe"],
        summary["E3_FORM345_PLUS_8K"]["VAL_2023_2024"]["net_25_sharpe"],
    )


if __name__ == "__main__":
    main()
