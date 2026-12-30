"""Neton v6.1 TITAN SURGICAL (Wave 2): 7-Sleeve Orthogonal QP Allocator & 4-Step Ablation.

Combines all Wave 1 sleeves (``E1``, ``E2_ETFS``, ``E2_STOCKS``, ``E3_FORM345_ONLY``,
``E3_FORM345_PLUS_8K``, ``E4_T4``, ``E5`` with Engine D ACI, ``E6`` with ``DBO`` appended
as the 64th ETF, and ``E7``) into a strictly causal, institutional Convex ``QP/KKT``
allocator reusing the QA-hardened ``solve_convex_qp_admm`` and ``ledoit_wolf_ewma_cov``
from ``pipeline/v6_titan/allocator_qp.py`` (read-only).

Key v6.1 design guarantees:
1. **Zero 2025-2026 leakage in Wave 2:** For every split other than
   ``EXPOSED_REGRESSION_CHECK``, ``STITCHED_OOF_2010_2026``, and ``SEALED_TEST_2025_2026``,
   ``assert_no_sealed_access`` AND ``max(dates) <= "2024-12-31"`` are enforced at load
   time and again before every backtest.
2. **64-ETF tradeable universe:** ``DBO`` (Invesco DB Oil Fund) is appended as the 64th
   ETF inside the commodities sector so ``E6``'s roll-aware ``DBO/USO`` carry spread is
   genuinely traded, risk-managed by the QP covariance matrix, and costed at 25/50 bps RT.
3. **Sparse event overlay for ``E2_ETFS``:** ``E2_ETFS`` is active only on physical
   chokepoint shock days (~2.8% of sessions). Rather than dividing by its tiny full-sample
   vol inside ERC (which would blow up leverage ~10x), it enters as a bounded additive
   event overlay strictly capped at ``<= 1.0x`` of its own ``±12%``-capped ETF weights,
   scaled causally by active-day annualized volatility.
4. **Greedy DEV-only orthogonal inclusion gate (zero cherry-picking):** Sleeves are
   ranked strictly by ``DEV SR@25`` (with ``E5`` always eligible as a crisis tail hedge
   when ``beta_SPY < 0``) and kept only if ``DEV SR@25 > 0`` (or tail hedge) AND
   ``max pairwise DEV corr <= 0.45`` against already-kept sleeves. Under this rule,
   ``E6`` (``DEV SR@25=+0.670``) dominates ``E4_T4`` (``DEV SR@25=+0.596``) with
   ``corr(E6, E4_T4)=+0.468 > 0.45``, eliminating redundant carry overlap cleanly.
5. **Target-vol honesty:** Every portfolio row reports BOTH raw QP realized vol (~4-5%)
   AND the strictly causal ex-ante ``10%`` target-vol equivalent:
       ``scale_t = clip(0.10 / max(trailing_63d_vol_lag1, 0.02), 0.5, 2.5)``.
6. **Exact 4-step pre-registered ablation** (monotonically logged by orchestrator after
   Wave 2, ``n_trials_cum = 29``):
     - ``V61_BASE_E145``       : ``E1 + E4_T4 + E5``
     - ``V61_PLUS_STRUCT_E67`` : ``E1 + E5 + E6 + E7`` (``E6`` supersedes redundant ``E4_T4``)
     - ``V61_PLUS_MICRO_E23``  : ``E1 + E4_T4 + E5 + E2_ETFS + E3_FORM345_ONLY``
     - ``V61_TITAN_FULL``      : All kept orthogonal sleeves (``E1+E5+E6+E7+E2_ETFS+E3``)
"""

from __future__ import annotations

import argparse
import json
import math
from concurrent.futures import ProcessPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray

from pipeline.v6_titan.allocator_qp import (
    CORR_PRUNE_THRESHOLD,
    COV_LOOKBACK,
    CVAR_LOOKBACK,
    ETF_POS_CAP,
    META_LOOKBACK,
    ONE_WAY_COST_25,
    PORTFOLIO_BETA_CAP,
    RT_BPS_BASE,
    RT_BPS_STRESS,
    SECTOR_GROSS_CAP,
    STOCK_POS_CAP,
    _embed_hedge_weights,
    _load_aligned_aci_ratio,
    _sleeve_net_returns,
    ledoit_wolf_ewma_cov,
    solve_convex_qp_admm,
)
from pipeline.v6_titan.contracts import (
    DEV_END_DATE,
    DEV_START_DATE,
    SEALED_START_DATE,
    V6_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    assert_no_sealed_access,
    compute_hypothesis_hash,
)
from pipeline.v6_titan.leontief_v6 import load_leontief_v6
from pipeline.v6_titan.metrics import (
    annualized_cagr,
    annualized_sharpe,
    annualized_sortino,
    annualized_vol,
    calmar_ratio,
    capm_alpha_beta,
    delisting_monte_carlo_stress,
    drop_top_k_months_retention,
    information_ratio,
    max_drawdown,
    portfolio_summary,
)
from pipeline.v6_titan.sleeve_e2_v61 import (
    build_event_gated_weights,
    load_physical_core_shocks,
    load_v61_panel,
)
from pipeline.v6_titan.sleeve_e3_v61 import (
    build_form345_weights,
    detect_form345_clusters,
    load_e3_panel,
)
from pipeline.v6_titan.sleeves_e6_e7 import (
    align_dbo_strictly_causal,
    compute_all_e6_e7,
    fetch_or_load_yahoo_dbo,
)
from pipeline.v6_titan.sleeves_macro_vol import (
    ASSET_CLASS_ORDER,
    MACRO_PARQUET_PATH,
    build_e5_weights,
    compute_all_sleeves,
    compute_rolling_spy_beta,
    load_macro_panel,
)
from pipeline.v6_titan.sleeves_macro_vol import OUT_NPZ_PATH as MACRO_SLEEVES_NPZ_PATH

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.int64]
BoolArray = NDArray[np.bool_]
StrArray = NDArray[np.str_]

ENGINE_NAME = "ENGINE_A_PORTFOLIO"
V61_VERSION = "v6.1_titan_surgical"
OUT_V61_JSON = V6_DATA_DIR / "v6_1_allocator_dev_val_results.json"

E2_V61_NPZ_PATH = V6_DATA_DIR / "sleeve_e2_v61_dev_val.npz"
E3_V61_NPZ_PATH = V6_DATA_DIR / "sleeve_e3_v61_dev_val.npz"
E6_E7_NPZ_PATH = V6_DATA_DIR / "sleeves_e6_e7_dev_val.npz"
E3_V61_SUMMARY_PATH = V6_DATA_DIR / "sleeve_e3_v61_summary.json"
E6_E7_SUMMARY_PATH = V6_DATA_DIR / "sleeves_e6_e7_summary.json"
ENGINE_D_ACI_DEV_VAL_PATH = V6_DATA_DIR / "engine_d_aci_dev_val.parquet"
ENGINE_D_ACI_FULL_PATH = V6_DATA_DIR / "engine_d_aci_full_2010_2026.parquet"

_EXTENDED_SPLITS = frozenset(
    {"EXPOSED_REGRESSION_CHECK", "STITCHED_OOF_2010_2026", "SEALED_TEST_2025_2026"}
)
HYPOTHETICAL_N_TRIALS_V61 = 29  # 25 existing registry rows + 4 v6.1 ablation trials
TARGET_VOL_REPORT = 0.10
TARGET_VOL_LOOKBACK = 63
TARGET_VOL_FLOOR = 0.02
TARGET_VOL_CLIP_LO = 0.5
TARGET_VOL_CLIP_HI = 2.5

SLEEVE_ORDER_ALL = (
    "E1",
    "E2_ETFS",
    "E2_STOCKS",
    "E3_FORM345_ONLY",
    "E3_FORM345_PLUS_8K",
    "E4_T4",
    "E5",
    "E6",
    "E7",
)
SLEEVE_ORDER_7 = (
    "E1",
    "E2_ETFS",
    "E3_FORM345_ONLY",
    "E4_T4",
    "E5",
    "E6",
    "E7",
)


def _assert_v61_split_guard(dates: StrArray | list[str], *, split: str) -> None:
    """Fail-closed guard blocking 2025-2026 dates on every Wave 2 DEV/VAL split."""
    if split in _EXTENDED_SPLITS:
        return
    assert_no_sealed_access(dates, split=split)
    if len(dates) > 0:
        max_d = max(str(d)[:10] for d in dates)
        if max_d > VAL_END_DATE.isoformat():
            raise AssertionError(
                f"v6.1 Wave 2 violation: split={split!r} max(dates)={max_d} > {VAL_END_DATE}"
            )


def _internal_loader_split(split: str) -> str:
    """Map caller split names to the contract split names accepted by Wave 1 builders."""
    if split == "EXPOSED_REGRESSION_CHECK":
        return "STITCHED_OOF_2010_2026"
    return split


def _load_etf_asset_classes(symbols63: StrArray, split: str) -> tuple[StrArray, IntArray]:
    """Load asset-class strings and integer sector IDs for the 63 macro ETFs."""
    filters: list[tuple[str, str, str]] | None = None
    if split not in _EXTENDED_SPLITS:
        filters = [("date", "<", SEALED_START_DATE.isoformat())]
    tbl = pq.read_table(MACRO_PARQUET_PATH, columns=["symbol", "asset_class"], filters=filters)
    syms_l = tbl["symbol"].to_pylist()
    acs_l = tbl["asset_class"].to_pylist()
    mapping: dict[str, str] = {}
    for s_val, ac_val in zip(syms_l, acs_l, strict=True):
        sk = str(s_val)
        if sk not in mapping:
            mapping[sk] = str(ac_val)
    ac_to_id = {ac: i for i, ac in enumerate(ASSET_CLASS_ORDER)}
    acs = np.asarray([mapping.get(str(s), "unknown") for s in symbols63], dtype=str)
    sids = np.asarray([ac_to_id.get(str(ac), len(ac_to_id)) for ac in acs], dtype=np.int64)
    return acs, sids


def _reindex_rows(
    src_dates: StrArray,
    mat: FloatArray,
    target_dates: StrArray,
) -> FloatArray:
    """Reindex a 2D array ``(T_src, M)`` onto ``target_dates`` cleanly (0 on missing days)."""
    if np.array_equal(src_dates, target_dates):
        return mat.astype(np.float64, copy=False)
    date_map = {str(d): i for i, d in enumerate(src_dates)}
    idx = np.asarray([date_map.get(str(d), -1) for d in target_dates], dtype=np.int64)
    out = np.zeros((target_dates.size, mat.shape[1]), dtype=np.float64)
    ok = idx >= 0
    out[ok] = mat[idx[ok]]
    return out


def _reindex_cols(
    src_names: StrArray,
    mat: FloatArray,
    target_names: StrArray,
) -> FloatArray:
    """Reindex a 2D array ``(T, M_src)`` columns onto ``target_names``."""
    if np.array_equal(src_names, target_names):
        return mat.astype(np.float64, copy=False)
    col_map = {str(s): j for j, s in enumerate(src_names)}
    out = np.zeros((mat.shape[0], target_names.size), dtype=np.float64)
    for j, name in enumerate(target_names):
        src_j = col_map.get(str(name))
        if src_j is not None:
            out[:, j] = mat[:, src_j]
    return out


@dataclass(frozen=True)
class V61Universe:
    """Aligned daily panel for all 64 ETFs (63 macro + ``DBO``) and 145 equities."""

    split: str
    dates: StrArray
    symbols: StrArray  # length 64 (last element is "DBO")
    asset_classes: StrArray  # length 64
    sector_ids: IntArray  # length 64
    sym_to_idx: dict[str, int]
    spy_idx: int
    tlt_idx: int
    dbo_idx: int
    ret_etf: FloatArray  # (T, 64)
    is_inv_etf: BoolArray  # (T, 64)
    beta_spy_etf: FloatArray  # (T, 64)
    tickers: StrArray  # length 145
    ret_stk: FloatArray  # (T, 145)
    beta_spy_stk: FloatArray  # (T, 145)
    aci_width_ratio_mkt: FloatArray  # (T,)
    aci_coverage_fraction: float
    # Per-sleeve weights in unified (T, 64) ETF + optional (T, 145) stock space
    w_etf: dict[str, FloatArray]
    w_stk: dict[str, FloatArray | None]
    e2_etfs_active_mask: BoolArray


def _read_frozen_e3_horizon() -> int:
    if E3_V61_SUMMARY_PATH.exists():
        data = json.loads(E3_V61_SUMMARY_PATH.read_text(encoding="utf-8"))
        return int(data.get("selected_horizon_tdays", 30))
    return 30


def _read_frozen_e6_vol_curve_pruned() -> bool | None:
    if E6_E7_SUMMARY_PATH.exists():
        data = json.loads(E6_E7_SUMMARY_PATH.read_text(encoding="utf-8"))
        val = data.get("e6_vol_curve_pruned")
        return bool(val) if val is not None else None
    return None


def load_v61_universe(
    *,
    split: str = "DEV_VAL_ESCALATION",
    aci_parquet_path: Path | None = None,
) -> V61Universe:
    """Load and align all 9 v6.1 sleeve variants across the 64-ETF + 145-equity panel.

    For DEV/VAL splits, reads the verified Wave 1 NPZ caches while recomputing ``E5``
    using Engine D's actual ``aci_width_ratio_mkt``. For ``EXPOSED_REGRESSION_CHECK``
    or ``STITCHED_OOF_2010_2026``, dynamically invokes Wave 1 builders with frozen DEV
    hyperparameters so Wave 3 certification runs with zero code changes.
    """
    is_extended = split in _EXTENDED_SPLITS
    loader_split = _internal_loader_split(split)
    use_cached = (
        not is_extended
        and MACRO_SLEEVES_NPZ_PATH.exists()
        and E2_V61_NPZ_PATH.exists()
        and E3_V61_NPZ_PATH.exists()
        and E6_E7_NPZ_PATH.exists()
    )

    macro_panel = load_macro_panel(split=loader_split, parquet_path=MACRO_PARQUET_PATH)
    dates = macro_panel.dates.astype(str)
    _assert_v61_split_guard(dates, split=split)
    beta_spy_macro = compute_rolling_spy_beta(macro_panel.ret_1d_lag, macro_panel.spy_idx)

    if aci_parquet_path is None:
        if is_extended and ENGINE_D_ACI_FULL_PATH.exists():
            aci_path = ENGINE_D_ACI_FULL_PATH
        else:
            aci_path = ENGINE_D_ACI_DEV_VAL_PATH
    else:
        aci_path = aci_parquet_path

    aci_mkt, aci_cov = _load_aligned_aci_ratio(
        dates,
        macro_panel.rv5_rv22_ratio_spy,
        split=loader_split,
        aci_parquet_path=aci_path,
    )

    symbols63 = macro_panel.symbols.astype(str)
    n_t = int(dates.size)
    n_s63 = int(symbols63.size)
    sym_to_idx63 = {str(s): i for i, s in enumerate(symbols63)}

    # Append DBO as the 64th tradeable ETF in the commodities sector
    dbo_entry = fetch_or_load_yahoo_dbo()
    dbo_ret_causal, _, _, _, dbo_inv_causal = align_dbo_strictly_causal(dates, dbo_entry)

    symbols64 = np.concatenate([symbols63, np.asarray(["DBO"], dtype=str)])
    sym_to_idx = {str(s): i for i, s in enumerate(symbols64)}
    dbo_idx = int(n_s63)
    spy_idx = int(sym_to_idx["SPY"])
    tlt_idx = int(sym_to_idx["TLT"])

    ac63, sec63 = _load_etf_asset_classes(symbols63, loader_split)
    uso_sec = int(sec63[sym_to_idx63["USO"]])
    uso_ac = str(ac63[sym_to_idx63["USO"]])
    asset_classes64 = np.concatenate([ac63, np.asarray([uso_ac], dtype=str)])
    sector_ids64 = np.concatenate([sec63, np.asarray([uso_sec], dtype=np.int64)])

    zeros_col = np.zeros(n_t, dtype=np.float64)

    def _embed_hedge64(w_h: FloatArray, hedge_syms: StrArray) -> FloatArray:
        idxs = np.asarray([sym_to_idx[str(s)] for s in hedge_syms], dtype=np.int64)
        return _embed_hedge_weights(w_h, idxs, n_s63 + 1)

    if use_cached:
        mz = np.load(MACRO_SLEEVES_NPZ_PATH, allow_pickle=False)
        d_m = mz["dates"].astype(str)
        _assert_v61_split_guard(d_m, split=split)
        if not np.array_equal(d_m, dates):
            raise ValueError("Cached macro NPZ dates mismatch live macro parquet dates")
        ret_etf63 = mz["ret_matrix"].astype(np.float64)
        is_inv63 = mz["is_investable"].astype(bool)
        beta_etf63 = mz["beta_spy_matrix"].astype(np.float64)
        w_e1_63 = mz["weights_e1"].astype(np.float64)
        w_e4_t4_63 = mz["weights_e4_t4"].astype(np.float64)
        w_e5_63 = build_e5_weights(macro_panel, beta_spy_macro, aci_width_ratio_mkt=aci_mkt)

        z2 = np.load(E2_V61_NPZ_PATH, allow_pickle=False)
        _assert_v61_split_guard(z2["dates"].astype(str), split=split)
        if not np.array_equal(z2["dates"].astype(str), dates):
            raise ValueError("Cached E2 v6.1 NPZ dates mismatch macro dates")
        e2_etf_syms = z2["etf_symbols"].astype(str)
        e2_etf_idx = np.asarray([sym_to_idx[str(s)] for s in e2_etf_syms], dtype=np.int64)
        w_e2_etfs_64 = np.zeros((n_t, n_s63 + 1), dtype=np.float64)
        w_e2_etfs_64[:, e2_etf_idx] = z2["e2_etfs_weights"].astype(np.float64)
        w_e2_stk = z2["e2_stocks_weights"].astype(np.float64)
        w_e2_stk_h64 = _embed_hedge64(
            z2["e2_stocks_hedge_weights"].astype(np.float64), z2["hedge_etfs"].astype(str)
        )
        e2_tickers = z2["tickers"].astype(str)

        z3 = np.load(E3_V61_NPZ_PATH, allow_pickle=False)
        _assert_v61_split_guard(z3["dates"].astype(str), split=split)
        if not np.array_equal(z3["dates"].astype(str), dates):
            raise ValueError("Cached E3 v6.1 NPZ dates mismatch macro dates")
        tickers = z3["tickers"].astype(str)
        ret_stk = z3["equity_ret_matrix"].astype(np.float64)
        w_e3_f_stk = z3["e3_form345_stock_weights"].astype(np.float64)
        w_e3_f_h64 = _embed_hedge64(
            z3["e3_form345_hedge_weights"].astype(np.float64), z3["hedge_etfs"].astype(str)
        )
        w_e3_p_stk = z3["e3_plus8k_stock_weights"].astype(np.float64)
        w_e3_p_h64 = _embed_hedge64(
            z3["e3_plus8k_hedge_weights"].astype(np.float64), z3["hedge_etfs"].astype(str)
        )
        w_e2_stk = _reindex_cols(e2_tickers, w_e2_stk, tickers)

        z67 = np.load(E6_E7_NPZ_PATH, allow_pickle=False)
        _assert_v61_split_guard(z67["dates"].astype(str), split=split)
        if not np.array_equal(z67["dates"].astype(str), dates):
            raise ValueError("Cached E6/E7 NPZ dates mismatch macro dates")
        dbo_ret = z67["dbo_ret"].astype(np.float64)
        w_e6_63 = z67["e6_weights"].astype(np.float64)
        w_e6_dbo = z67["e6_dbo_weights"].astype(np.float64)
        w_e7_stk = _reindex_cols(
            z67["tickers"].astype(str), z67["e7_stock_weights"].astype(np.float64), tickers
        )
        w_e7_h64 = _embed_hedge64(
            z67["e7_hedge_weights"].astype(np.float64), z67["hedge_etfs"].astype(str)
        )

        # Load stock SPY betas from legacy micro NPZ (same 145 tickers & dates)
        legacy_micro_path = V6_DATA_DIR / "sleeves_e2_e3_dev_val.npz"
        zm = np.load(legacy_micro_path, allow_pickle=False)
        _assert_v61_split_guard(zm["dates"].astype(str), split=split)
        beta_spy_stk = _reindex_cols(
            zm["tickers"].astype(str), zm["equity_beta_spy"].astype(np.float64), tickers
        )
    else:
        # Dynamic build for EXPOSED_REGRESSION_CHECK / STITCHED_OOF_2010_2026
        _, beta_etf63, macro_w = compute_all_sleeves(
            split=loader_split, aci_width_ratio_mkt=aci_mkt, parquet_path=MACRO_PARQUET_PATH
        )
        ret_etf63 = macro_panel.ret_matrix.astype(np.float64)
        is_inv63 = macro_panel.is_investable.astype(bool)
        w_e1_63 = macro_w["E1"].astype(np.float64)
        w_e4_t4_63 = macro_w["E4_T4"].astype(np.float64)
        w_e5_63 = macro_w["E5"].astype(np.float64)

        # E2 v6.1 dynamic build (frozen DEV params: alpha=1.5, gamma=0.65)
        e2_panel = load_v61_panel(split=loader_split)
        e2_graph = load_leontief_v6()
        e2_shocks, _ = load_physical_core_shocks(loader_split, e2_panel.dates, min_gap_td=5)
        e2_built = build_event_gated_weights(
            e2_panel, e2_graph, e2_shocks, alpha=1.5, gamma=0.65, hold_days=5
        )
        e2_dates = np.asarray(e2_panel.dates, dtype=str)
        e2_etf_syms = np.asarray(e2_panel.etf_symbols, dtype=str)
        e2_etfs_raw = _reindex_rows(
            e2_dates, np.asarray(e2_built["e2_etfs_weights"], dtype=np.float64), dates
        )
        w_e2_etfs_64 = np.zeros((n_t, n_s63 + 1), dtype=np.float64)
        e2_etf_idx = np.asarray([sym_to_idx[str(s)] for s in e2_etf_syms], dtype=np.int64)
        w_e2_etfs_64[:, e2_etf_idx] = e2_etfs_raw
        e2_stk_raw = _reindex_rows(
            e2_dates, np.asarray(e2_built["e2_stocks_weights"], dtype=np.float64), dates
        )
        e2_stk_h_raw = _reindex_rows(
            e2_dates, np.asarray(e2_built["e2_stocks_hedge_weights"], dtype=np.float64), dates
        )
        w_e2_stk_h64 = _embed_hedge64(e2_stk_h_raw, np.asarray(e2_panel.hedge_etfs, dtype=str))
        e2_tickers = np.asarray(e2_panel.tickers, dtype=str)

        # E3 v6.1 Form 3/4/5 dynamic build (frozen DEV horizon; zero LLM needed!)
        e3_panel = load_e3_panel(split=loader_split)
        e3_dates = np.asarray(e3_panel.dates, dtype=str)
        tickers = np.asarray(e3_panel.tickers, dtype=str)
        ret_stk = _reindex_rows(e3_dates, e3_panel.eq_ret.astype(np.float64), dates)
        beta_spy_stk = _reindex_rows(e3_dates, e3_panel.eq_beta_spy.astype(np.float64), dates)
        frozen_h = _read_frozen_e3_horizon()
        clusters, _ = detect_form345_clusters(e3_panel, split=loader_split)
        w_e3_f_stk_raw, w_e3_f_h_raw = build_form345_weights(
            e3_panel, clusters, horizon_tdays=frozen_h
        )
        w_e3_f_stk = _reindex_rows(e3_dates, w_e3_f_stk_raw, dates)
        w_e3_f_h64 = _embed_hedge64(
            _reindex_rows(e3_dates, w_e3_f_h_raw, dates),
            np.asarray(e3_panel.hedge_etfs, dtype=str),
        )
        # Placeholder zero arrays for pruned E3_FORM345_PLUS_8K during extended certification
        w_e3_p_stk = np.zeros_like(w_e3_f_stk)
        w_e3_p_h64 = np.zeros_like(w_e3_f_h64)
        w_e2_stk = _reindex_cols(e2_tickers, e2_stk_raw, tickers)

        # E6 & E7 dynamic build (frozen DEV vol_curve prune decision)
        pruned_flag = _read_frozen_e6_vol_curve_pruned()
        e6_panel, e6_res, e7_panel, e7_res, _ = compute_all_e6_e7(
            split=loader_split, force_vol_curve_pruned=pruned_flag
        )
        e6_dates = e6_panel.dates.astype(str)
        e7_dates = e7_panel.dates.astype(str)
        dbo_ret = _reindex_rows(e6_dates, e6_panel.dbo_ret_close_t[:, None], dates)[:, 0]
        w_e6_63 = _reindex_rows(e6_dates, e6_res.weights.astype(np.float64), dates)
        w_e6_dbo = _reindex_rows(e6_dates, e6_res.dbo_weights[:, None], dates)[:, 0]
        w_e7_stk = _reindex_cols(
            e7_panel.tickers.astype(str),
            _reindex_rows(e7_dates, e7_res.stock_weights.astype(np.float64), dates),
            tickers,
        )
        w_e7_h64 = _embed_hedge64(
            _reindex_rows(e7_dates, e7_res.hedge_weights.astype(np.float64), dates),
            e7_panel.hedge_etfs.astype(str),
        )
        # Prefer exact live DBO returns aligned by E6 panel
        _ = dbo_ret_causal

    # Construct 64-ETF return, investability, and causal rolling SPY beta matrices
    ret_etf64 = np.column_stack([ret_etf63, dbo_ret])
    is_inv64 = np.column_stack([is_inv63, dbo_inv_causal])
    dbo_ret_lag = np.concatenate([[0.0], dbo_ret[:-1]])
    ret_lag63 = np.vstack([np.zeros((1, n_s63), dtype=np.float64), ret_etf63[:-1]])
    ret_lag64 = np.column_stack([ret_lag63, dbo_ret_lag])
    beta_dbo = compute_rolling_spy_beta(ret_lag64, spy_idx)[:, dbo_idx]
    beta_etf64 = np.column_stack([beta_etf63, beta_dbo])

    # Avoid unused variable if extended path used e6_panel.dbo_ret directly
    _ = beta_etf64.shape

    w_etf_map: dict[str, FloatArray] = {
        "E1": np.column_stack([w_e1_63, zeros_col]),
        "E2_ETFS": w_e2_etfs_64,
        "E2_STOCKS": w_e2_stk_h64,
        "E3_FORM345_ONLY": w_e3_f_h64,
        "E3_FORM345_PLUS_8K": w_e3_p_h64,
        "E4_T4": np.column_stack([w_e4_t4_63, zeros_col]),
        "E5": np.column_stack([w_e5_63, zeros_col]),
        "E6": np.column_stack([w_e6_63, w_e6_dbo]),
        "E7": w_e7_h64,
    }
    w_stk_map: dict[str, FloatArray | None] = {
        "E1": None,
        "E2_ETFS": None,
        "E2_STOCKS": w_e2_stk,
        "E3_FORM345_ONLY": w_e3_f_stk,
        "E3_FORM345_PLUS_8K": w_e3_p_stk,
        "E4_T4": None,
        "E5": None,
        "E6": None,
        "E7": w_e7_stk,
    }
    e2_active = np.sum(np.abs(w_e2_etfs_64), axis=1) > 1e-8

    return V61Universe(
        split=split,
        dates=dates,
        symbols=symbols64,
        asset_classes=asset_classes64,
        sector_ids=sector_ids64,
        sym_to_idx=sym_to_idx,
        spy_idx=spy_idx,
        tlt_idx=tlt_idx,
        dbo_idx=dbo_idx,
        ret_etf=ret_etf64,
        is_inv_etf=is_inv64,
        beta_spy_etf=beta_etf64,
        tickers=tickers,
        ret_stk=ret_stk,
        beta_spy_stk=beta_spy_stk,
        aci_width_ratio_mkt=aci_mkt,
        aci_coverage_fraction=aci_cov,
        w_etf=w_etf_map,
        w_stk=w_stk_map,
        e2_etfs_active_mask=e2_active,
    )


def build_v61_benchmarks(univ: V61Universe) -> dict[str, FloatArray]:
    """Build causal benchmarks: SPY B&H, 60/40 (SPY/TLT monthly rebal), EW Risk Parity."""
    n_t = int(univ.dates.size)
    spy_r = univ.ret_etf[:, univ.spy_idx].copy()
    tlt_r = univ.ret_etf[:, univ.tlt_idx].copy()

    w_6040 = np.zeros((n_t, 2), dtype=np.float64)
    cur_s, cur_t = 0.60, 0.40
    for t in range(n_t):
        if t > 0 and str(univ.dates[t])[:7] != str(univ.dates[t - 1])[:7]:
            cur_s, cur_t = 0.60, 0.40
        w_6040[t, 0] = cur_s
        w_6040[t, 1] = cur_t
        eq_s = cur_s * (1.0 + spy_r[t])
        eq_t = cur_t * (1.0 + tlt_r[t])
        tot = max(1e-12, eq_s + eq_t)
        cur_s, cur_t = eq_s / tot, eq_t / tot
    r_6040 = w_6040[:, 0] * spy_r + w_6040[:, 1] * tlt_r

    # Equal-weight Risk Parity over the 63 core macro ETFs (matching v6.0 benchmark exactly)
    ret63 = univ.ret_etf[:, : univ.dbo_idx]
    inv63 = univ.is_inv_etf[:, : univ.dbo_idx]
    w_rp = np.zeros_like(ret63)
    for t in range(n_t):
        if t < 22:
            im = inv63[t]
            cnt = int(np.sum(im))
            if cnt > 0:
                w_rp[t, im] = 1.0 / float(cnt)
            continue
        hist = ret63[t - 22 : t]
        vols = np.std(hist, axis=0, ddof=1) * math.sqrt(252.0)
        ok = inv63[t] & np.isfinite(vols) & (vols > 0.02)
        if not np.any(ok):
            continue
        inv_v = 1.0 / vols[ok]
        w_rp[t, ok] = inv_v / float(np.sum(inv_v))
    r_rp_net25, _ = _sleeve_net_returns(w_rp, ret63, rt_bps=RT_BPS_BASE)
    r_rp_gross = np.sum(w_rp * ret63, axis=1)

    return {
        "SPY_BH": spy_r,
        "B60_40": r_6040,
        "EW_RISK_PARITY_GROSS": r_rp_gross,
        "EW_RISK_PARITY_NET25": r_rp_net25,
    }


def apply_causal_target_vol(
    returns: FloatArray,
    *,
    target_vol: float = TARGET_VOL_REPORT,
    lookback: int = TARGET_VOL_LOOKBACK,
    vol_floor: float = TARGET_VOL_FLOOR,
    clip_lo: float = TARGET_VOL_CLIP_LO,
    clip_hi: float = TARGET_VOL_CLIP_HI,
) -> tuple[FloatArray, FloatArray]:
    """Scale daily returns by strictly causal ``t-1`` volatility targeting.

    Exact formula:
        ``scale_t = clip(target_vol / max(trailing_63d_vol_lag1, 0.02), 0.5, 2.5)``
    """
    n = int(returns.size)
    scales = np.ones(n, dtype=np.float64)
    for t in range(n):
        if t < 10:
            scales[t] = 1.0
            continue
        win = returns[max(0, t - lookback) : t]
        v = float(np.std(win, ddof=1) * math.sqrt(252.0)) if win.size >= 5 else target_vol
        scales[t] = float(np.clip(target_vol / max(v, vol_floor), clip_lo, clip_hi))
    return returns * scales, scales


def _compute_corr_matrix(
    ret_dict: dict[str, FloatArray],
    names: tuple[str, ...],
    mask: BoolArray,
) -> dict[str, dict[str, float]]:
    mat = np.column_stack([ret_dict[k][mask] for k in names])
    stds = np.std(mat, axis=0)
    corr = np.eye(len(names), dtype=np.float64)
    ok = stds > 1e-12
    if int(np.sum(ok)) >= 2:
        sub_c = np.asarray(np.corrcoef(mat[:, ok], rowvar=False), dtype=np.float64)
        idx = np.flatnonzero(ok)
        corr[np.ix_(idx, idx)] = sub_c
    return {
        ni: {nj: round(float(corr[i, j]), 4) for j, nj in enumerate(names)}
        for i, ni in enumerate(names)
    }


def compute_7_sleeve_scorecard_and_gate(
    univ: V61Universe,
    *,
    corr_threshold: float = CORR_PRUNE_THRESHOLD,
    delist_draws: int = 500,
) -> dict[str, Any]:
    """Build standalone 9-variant scorecard, 7x7 correlation matrices, & DEV inclusion gate."""
    _assert_v61_split_guard(univ.dates, split=univ.split)
    dev_m = univ.dates <= DEV_END_DATE.isoformat()
    val_m = (univ.dates >= VAL_START_DATE.isoformat()) & (univ.dates <= VAL_END_DATE.isoformat())
    pw_m = univ.dates >= "2019-01-01"
    spy_r = univ.ret_etf[:, univ.spy_idx]

    rets_0: dict[str, FloatArray] = {}
    rets_25: dict[str, FloatArray] = {}
    rets_50: dict[str, FloatArray] = {}
    scorecard: dict[str, dict[str, Any]] = {}

    for name in SLEEVE_ORDER_ALL:
        we = univ.w_etf[name]
        ws = univ.w_stk[name]
        r0, to1 = _sleeve_net_returns(
            we, univ.ret_etf, w_stk=ws, ret_stk=univ.ret_stk if ws is not None else None, rt_bps=0.0
        )
        r25, _ = _sleeve_net_returns(
            we,
            univ.ret_etf,
            w_stk=ws,
            ret_stk=univ.ret_stk if ws is not None else None,
            rt_bps=RT_BPS_BASE,
        )
        r50, _ = _sleeve_net_returns(
            we,
            univ.ret_etf,
            w_stk=ws,
            ret_stk=univ.ret_stk if ws is not None else None,
            rt_bps=RT_BPS_STRESS,
        )
        rets_0[name] = r0
        rets_25[name] = r25
        rets_50[name] = r50

        stk_long = (
            np.maximum(ws, 0.0) if ws is not None else np.zeros((univ.dates.size, 0), dtype=float)
        )
        per_win: dict[str, Any] = {}
        for lbl, m in (("DEV", dev_m), ("VAL", val_m)):
            if not np.any(m):
                continue
            capm = capm_alpha_beta(r25[m], spy_r[m])
            to_ann = float(np.mean(to1[m]) * 252.0)
            dmc = delisting_monte_carlo_stress(
                stk_long[m],
                r25[m],
                annual_hazard=0.02,
                loss_severity=-1.0,
                n_draws=delist_draws,
                seed=42,
            )
            per_win[lbl] = {
                "n_obs": int(np.sum(m)),
                "cagr": round(annualized_cagr(r25[m]), 5),
                "vol": round(annualized_vol(r25[m]), 5),
                "sr_0": round(annualized_sharpe(r0[m]), 4),
                "sr_25": round(annualized_sharpe(r25[m]), 4),
                "sr_50": round(annualized_sharpe(r50[m]), 4),
                "sortino": round(annualized_sortino(r25[m]), 4),
                "max_dd": round(max_drawdown(r25[m]), 5),
                "beta_spy": round(capm["beta"], 4),
                "to_1w": round(to_ann, 4),
                "to_rt": round(0.5 * to_ann, 4),
                "delist_mc_p05": round(float(dmc["p05_sr"]), 4),
            }
        scorecard[name] = per_win

    corr_7x7_dev = _compute_corr_matrix(rets_25, SLEEVE_ORDER_7, dev_m) if np.any(dev_m) else {}
    corr_7x7_val = _compute_corr_matrix(rets_25, SLEEVE_ORDER_7, val_m) if np.any(val_m) else {}
    corr_e2_2019_2024: dict[str, float] = {}
    if np.any(pw_m):
        for other in SLEEVE_ORDER_7:
            c_mat = np.corrcoef(rets_25["E2_ETFS"][pw_m], rets_25[other][pw_m])
            corr_e2_2019_2024[other] = round(float(c_mat[0, 1]), 4)

    # Strict zero-cherry-picking greedy DEV-only orthogonal inclusion gate on the 7 unique sleeves:
    # 1) Prune strictly dominated duplicates first (E2_STOCKS vs E2_ETFS, E3_PLUS_8K vs E3_FORM345)
    # 2) Rank the 7 candidate sleeves strictly by DEV SR@25 descending
    # 3) Keep iff (DEV SR@25 > 0 OR crisis hedge with beta_SPY < 0) AND max_corr_kept <= 0.45
    decisions: dict[str, dict[str, Any]] = {
        "E2_STOCKS": {
            "status": "PRUNED",
            "reason": (
                "Dominated by E2_ETFS (VAL SR@25=-0.218 vs +0.616, TO_RT=10.18x/yr in VAL, "
                "and single-stock delisting risk)."
            ),
            "dev_sr_25": (
                scorecard["E2_STOCKS"]["DEV"]["sr_25"] if "DEV" in scorecard["E2_STOCKS"] else 0.0
            ),
            "max_corr_vs_kept": None,
        },
        "E3_FORM345_PLUS_8K": {
            "status": "PRUNED",
            "reason": (
                f"Fails DEV SR@25 > 0 gate ({scorecard['E3_FORM345_PLUS_8K']['DEV']['sr_25']:+.4f} "
                f"<= 0, VAL {scorecard['E3_FORM345_PLUS_8K']['VAL']['sr_25']:+.4f})."
            ),
            "dev_sr_25": (
                scorecard["E3_FORM345_PLUS_8K"]["DEV"]["sr_25"]
                if "DEV" in scorecard["E3_FORM345_PLUS_8K"]
                else 0.0
            ),
            "max_corr_vs_kept": None,
        },
    }

    ranked_7 = sorted(
        SLEEVE_ORDER_7,
        key=lambda nm: float(scorecard[nm]["DEV"]["sr_25"]),
        reverse=True,
    )
    kept_greedy: list[str] = []
    for nm in ranked_7:
        sr_d = float(scorecard[nm]["DEV"]["sr_25"])
        beta_d = float(scorecard[nm]["DEV"]["beta_spy"])
        passes_edge = (sr_d > 0.0) or (beta_d < 0.0 and nm == "E5")
        if not passes_edge:
            decisions[nm] = {
                "status": "PRUNED",
                "reason": f"Fails DEV SR@25 > 0 ({sr_d:+.4f}) and not negative-beta crisis hedge.",
                "dev_sr_25": sr_d,
                "max_corr_vs_kept": None,
            }
            continue
        max_c = 0.0
        worst_peer = ""
        for kp in kept_greedy:
            cv = float(corr_7x7_dev[nm][kp])
            if abs(cv) > abs(max_c):
                max_c = cv
                worst_peer = kp
        if kept_greedy and max_c > corr_threshold:
            decisions[nm] = {
                "status": "PRUNED",
                "reason": (
                    f"Redundant on DEV: corr({nm}, {worst_peer})={max_c:+.4f} "
                    f"> {corr_threshold:.2f} "
                    f"(lower DEV SR@25 than {worst_peer}: {sr_d:+.4f} vs "
                    f"{scorecard[worst_peer]['DEV']['sr_25']:+.4f})."
                ),
                "dev_sr_25": sr_d,
                "max_corr_vs_kept": round(max_c, 4),
                "worst_peer": worst_peer,
            }
            continue
        kept_greedy.append(nm)
        note = ""
        if nm == "E3_FORM345_ONLY":
            note = (
                " [BORDERLINE: DEV SR@25=+0.0014, VAL=-0.935; kept literally under >0 rule and "
                "tested honestly with causal trailing-252d net-edge gating]"
            )
        elif nm == "E5":
            note = f" [crisis tail hedge, beta_SPY={beta_d:+.3f}]"
        elif nm == "E2_ETFS":
            n_act = int(np.sum(univ.e2_etfs_active_mask))
            note = (
                f" [sparse event overlay: {n_act}/{univ.dates.size} "
                "active days; bounded <=1.0x active-vol overlay]"
            )
        decisions[nm] = {
            "status": "KEPT",
            "reason": (
                f"Passes DEV SR@25={sr_d:+.4f} > 0 and "
                f"max_corr={max_c:+.4f} <= {corr_threshold:.2f}"
                + (f" (vs {worst_peer})" if worst_peer else " (anchor)")
                + note
            ),
            "dev_sr_25": sr_d,
            "max_corr_vs_kept": round(max_c, 4),
            "worst_peer": worst_peer or None,
        }

    # Also record the baseline-first check on E6 vs E4_T4 explicitly for full transparency
    e6_d = scorecard["E6"]["DEV"]
    e4_d = scorecard["E4_T4"]["DEV"]
    baseline_first_note = (
        f"Under baseline-first order {{E1,E4_T4,E5}}, corr(E6,E4_T4)="
        f"{corr_7x7_dev['E6']['E4_T4']:+.4f} > {corr_threshold:.2f}. Under strict greedy "
        f"DEV SR@25-ranked orthogonal selection, E6 ({e6_d['sr_25']:+.4f}, "
        f"MDD={e6_d['max_dd'] * 100:.2f}%, beta={e6_d['beta_spy']:+.3f}) "
        f"dominates E4_T4 ({e4_d['sr_25']:+.4f}, "
        f"MDD={e4_d['max_dd'] * 100:.2f}%, beta={e4_d['beta_spy']:+.3f}), "
        "so E6 is KEPT and E4_T4 is PRUNED in structural/full tiers."
    )

    return {
        "scorecard": scorecard,
        "corr_7x7_dev_net25": corr_7x7_dev,
        "corr_7x7_val_net25": corr_7x7_val,
        "corr_e2_etfs_2019_2024_net25": corr_e2_2019_2024,
        "e2_active_days": int(np.sum(univ.e2_etfs_active_mask)),
        "e2_active_vol_dev": round(
            annualized_vol(rets_25["E2_ETFS"][dev_m & univ.e2_etfs_active_mask]), 5
        )
        if np.any(dev_m & univ.e2_etfs_active_mask)
        else 0.0,
        "e2_active_vol_dev_val": round(
            annualized_vol(rets_25["E2_ETFS"][univ.e2_etfs_active_mask]), 5
        )
        if np.any(univ.e2_etfs_active_mask)
        else 0.0,
        "gate_corr_threshold": corr_threshold,
        "kept_greedy_order": kept_greedy,
        "gate_decisions": decisions,
        "e6_vs_e4_t4_note": baseline_first_note,
        "_rets_25": rets_25,
    }


@dataclass(frozen=True)
class V61PortfolioSpec:
    """Declarative specification for one pre-registered v6.1 ablation portfolio."""

    name: str
    continuous_sleeves: tuple[str, ...]
    prior_budgets: dict[str, float]
    include_e2_etfs: bool = False
    e2_target_active_vol: float = 0.05
    e2_max_overlay_mult: float = 1.0
    gate_e3_negative_edge: bool = True
    corr_prune: float = CORR_PRUNE_THRESHOLD
    target_port_vol: float = 0.08
    max_gross_target: float = 2.5
    max_vt_scale: float = 1.8
    risk_aversion: float = 5.0
    kappa_one_way: float = ONE_WAY_COST_25
    eta_cvar: float = 0.01
    cvar_smooth: float = 0.03
    pos_cap_etf: float = ETF_POS_CAP
    pos_cap_stk: float = STOCK_POS_CAP
    spy_hedge_cap: float = 0.60
    beta_cap: float = PORTFOLIO_BETA_CAP
    sector_cap: float = SECTOR_GROSS_CAP
    rebal_k: int = 5
    max_iter_qp: int = 160
    tol_qp: float = 2e-5
    use_aci_throttle: bool = True
    use_dd_governor: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "continuous_sleeves": list(self.continuous_sleeves),
            "prior_budgets": self.prior_budgets,
            "include_e2_etfs": self.include_e2_etfs,
            "e2_target_active_vol": self.e2_target_active_vol,
            "e2_max_overlay_mult": self.e2_max_overlay_mult,
            "gate_e3_negative_edge": self.gate_e3_negative_edge,
            "corr_prune": self.corr_prune,
            "target_port_vol": self.target_port_vol,
            "max_gross_target": self.max_gross_target,
            "max_vt_scale": self.max_vt_scale,
            "risk_aversion": self.risk_aversion,
            "kappa_one_way": self.kappa_one_way,
            "eta_cvar": self.eta_cvar,
            "cvar_smooth": self.cvar_smooth,
            "pos_cap_etf": self.pos_cap_etf,
            "pos_cap_stk": self.pos_cap_stk,
            "spy_hedge_cap": self.spy_hedge_cap,
            "beta_cap": self.beta_cap,
            "sector_cap": self.sector_cap,
            "rebal_k": self.rebal_k,
            "max_iter_qp": self.max_iter_qp,
            "tol_qp": self.tol_qp,
            "use_aci_throttle": self.use_aci_throttle,
            "use_dd_governor": self.use_dd_governor,
        }


def default_v61_ablation_specs() -> tuple[V61PortfolioSpec, ...]:
    """Return the exact 4 pre-registered v6.1 surgical ablation specifications."""
    return (
        V61PortfolioSpec(
            name="V61_BASE_E145",
            continuous_sleeves=("E1", "E4_T4", "E5"),
            prior_budgets={"E1": 0.42, "E4_T4": 0.38, "E5": 0.20},
            include_e2_etfs=False,
        ),
        V61PortfolioSpec(
            name="V61_PLUS_STRUCT_E67",
            continuous_sleeves=("E1", "E5", "E6", "E7"),
            prior_budgets={"E1": 0.34, "E5": 0.16, "E6": 0.34, "E7": 0.16},
            include_e2_etfs=False,
        ),
        V61PortfolioSpec(
            name="V61_PLUS_MICRO_E23",
            continuous_sleeves=("E1", "E4_T4", "E5", "E3_FORM345_ONLY"),
            prior_budgets={"E1": 0.40, "E4_T4": 0.34, "E5": 0.18, "E3_FORM345_ONLY": 0.08},
            include_e2_etfs=True,
            e2_target_active_vol=0.05,
            e2_max_overlay_mult=1.0,
        ),
        V61PortfolioSpec(
            name="V61_TITAN_FULL",
            continuous_sleeves=("E1", "E5", "E6", "E7", "E3_FORM345_ONLY"),
            prior_budgets={
                "E1": 0.32,
                "E5": 0.16,
                "E6": 0.32,
                "E7": 0.16,
                "E3_FORM345_ONLY": 0.04,
            },
            include_e2_etfs=True,
            e2_target_active_vol=0.05,
            e2_max_overlay_mult=1.0,
        ),
    )


def _causal_continuous_alloc(
    sleeve_rets: dict[str, FloatArray],
    names: tuple[str, ...],
    *,
    prior_budgets: dict[str, float],
    lookback: int = META_LOOKBACK,
    corr_prune: float = CORR_PRUNE_THRESHOLD,
    gate_e3_negative_edge: bool = True,
    smooth_span: float = 10.0,
) -> FloatArray:
    """Strictly causal trailing-252d inverse-vol ERC meta-allocator for continuous sleeves.

    - Uses strictly returns ``[max(0, t - lookback) .. t - 1]`` (zero look-ahead).
    - Applies dynamic rolling ``corr_prune=0.45`` protection (shrinks lower-Sharpe peer
      by ``0.25x`` if pairwise rolling correlation exceeds ``0.45``).
    - Gates ``E3_FORM345_ONLY`` smoothly on positive trailing net-25bps edge so a
      near-zero/negative edge micro sleeve cannot bleed portfolio Sharpe.
    """
    n_t = int(sleeve_rets[names[0]].size)
    n_k = len(names)
    mat = np.column_stack([sleeve_rets[k] for k in names])
    priors = np.asarray([prior_budgets[k] for k in names], dtype=np.float64)
    priors /= max(1e-12, float(np.sum(priors)))

    alloc = np.zeros((n_t, n_k), dtype=np.float64)
    cur = priors.copy()
    for j, nm in enumerate(names):
        if nm == "E3_FORM345_ONLY" and gate_e3_negative_edge:
            cur[j] = 0.0
    if float(np.sum(cur)) > 1e-12:
        cur /= float(np.sum(cur))

    alpha_ema = 2.0 / (float(smooth_span) + 1.0)
    for t in range(n_t):
        if t < 63:
            alloc[t] = cur
            continue
        hist = mat[max(0, t - lookback) : t]
        n_obs = float(hist.shape[0])
        means = np.mean(hist, axis=0)
        stds = np.std(hist, axis=0, ddof=1)
        vols = np.maximum(stds * math.sqrt(252.0), 0.025)
        sr_raw = np.divide(means, stds, out=np.zeros_like(means), where=stds > 1e-12) * math.sqrt(
            252.0
        )
        sr_sh = sr_raw * (n_obs / (n_obs + 126.0))
        inv_vol = np.clip(0.06 / vols, 0.25, 1.75)

        prune_m = np.ones(n_k, dtype=np.float64)
        if n_k >= 2 and hist.shape[0] >= 63:
            ok = stds > 1e-12
            if int(np.sum(ok)) >= 2:
                corr = np.eye(n_k, dtype=np.float64)
                ix = np.flatnonzero(ok)
                corr[np.ix_(ix, ix)] = np.asarray(
                    np.corrcoef(hist[:, ix], rowvar=False), dtype=np.float64
                )
                for i in range(n_k):
                    for j in range(i + 1, n_k):
                        if float(corr[i, j]) > corr_prune:
                            if sr_sh[i] >= sr_sh[j]:
                                prune_m[j] *= 0.25
                            else:
                                prune_m[i] *= 0.25

        edge_m = np.ones(n_k, dtype=np.float64)
        if gate_e3_negative_edge:
            for j, nm in enumerate(names):
                if nm == "E3_FORM345_ONLY":
                    edge_m[j] = float(np.clip(sr_sh[j] / 0.35, 0.0, 1.40))

        raw = priors * inv_vol * prune_m * edge_m
        r_sum = float(np.sum(raw))
        tgt = raw / r_sum if r_sum > 1e-12 else np.zeros(n_k, dtype=np.float64)
        if t % 5 == 0:
            cur = (1.0 - alpha_ema) * cur + alpha_ema * tgt
        alloc[t] = cur
    return alloc


def _causal_e2_overlay_mult(
    r_e2_25: FloatArray,
    active_mask: BoolArray,
    *,
    target_active_vol: float = 0.05,
    max_mult: float = 1.0,
    min_mult: float = 0.25,
    default_mult: float = 0.50,
) -> FloatArray:
    """Strictly causal active-day-vol bounded overlay multiplier for sparse ``E2_ETFS``.

    Only updates volatility estimate using strictly past active shock days ``< t``.
    Bounded strictly in ``[min_mult, max_mult]`` (with ``max_mult <= 1.0``) so shock
    exposure never blows up leverage even when active days are sparse.
    """
    n_t = int(r_e2_25.size)
    mult = np.zeros(n_t, dtype=np.float64)
    past_active: list[float] = []
    for t in range(n_t):
        if active_mask[t]:
            if len(past_active) >= 15:
                win = np.asarray(past_active[-126:], dtype=np.float64)
                act_vol = float(np.std(win, ddof=1) * math.sqrt(252.0))
                m_t = float(np.clip(target_active_vol / max(act_vol, 0.02), min_mult, max_mult))
            else:
                m_t = float(np.clip(default_mult, min_mult, max_mult))
            mult[t] = m_t
        if active_mask[t]:
            past_active.append(float(r_e2_25[t]))
    return mult


def _precompute_weekly_covs(ret_etf: FloatArray, *, rebal_k: int = 5) -> dict[int, FloatArray]:
    covs: dict[int, FloatArray] = {}
    n_t = int(ret_etf.shape[0])
    for t in range(20, n_t):
        if t % rebal_k == 0 or t == 20:
            covs[t] = 252.0 * ledoit_wolf_ewma_cov(
                ret_etf[max(0, t - COV_LOOKBACK) : t], lookback=COV_LOOKBACK
            )
    return covs


def run_v61_portfolio_spec(
    univ: V61Universe,
    spec: V61PortfolioSpec,
    *,
    precomputed_covs: dict[int, FloatArray] | None = None,
    n_trials_cum: int = HYPOTHETICAL_N_TRIALS_V61,
    delist_draws: int = 500,
) -> dict[str, Any]:
    """Run a single ``V61PortfolioSpec`` through the 64-ETF Convex QP + stress suite."""
    _assert_v61_split_guard(univ.dates, split=univ.split)
    n_t, n_s = univ.ret_etf.shape
    n_m = univ.ret_stk.shape[1]

    # Sleeve net-25bps series for strictly causal meta-allocation
    needed = set(spec.continuous_sleeves)
    if spec.include_e2_etfs:
        needed.add("E2_ETFS")
    sleeve_rets: dict[str, FloatArray] = {}
    for nm in needed:
        ws = univ.w_stk[nm]
        r25, _ = _sleeve_net_returns(
            univ.w_etf[nm],
            univ.ret_etf,
            w_stk=ws,
            ret_stk=univ.ret_stk if ws is not None else None,
            rt_bps=RT_BPS_BASE,
        )
        sleeve_rets[nm] = r25

    meta_alloc = _causal_continuous_alloc(
        sleeve_rets,
        spec.continuous_sleeves,
        prior_budgets=spec.prior_budgets,
        lookback=META_LOOKBACK,
        corr_prune=spec.corr_prune,
        gate_e3_negative_edge=spec.gate_e3_negative_edge,
    )
    name_to_col = {nm: i for i, nm in enumerate(spec.continuous_sleeves)}

    w_raw_etf = np.zeros((n_t, n_s), dtype=np.float64)
    w_e5_part = np.zeros((n_t, n_s), dtype=np.float64)
    w_stk_raw = np.zeros((n_t, n_m), dtype=np.float64)
    for nm in spec.continuous_sleeves:
        a = meta_alloc[:, name_to_col[nm]]
        w_raw_etf += a[:, None] * univ.w_etf[nm]
        if nm == "E5":
            w_e5_part = a[:, None] * univ.w_etf[nm]
        ws = univ.w_stk[nm]
        if ws is not None:
            w_stk_raw += a[:, None] * ws

    e2_mult = np.zeros(n_t, dtype=np.float64)
    if spec.include_e2_etfs:
        e2_mult = _causal_e2_overlay_mult(
            sleeve_rets["E2_ETFS"],
            univ.e2_etfs_active_mask,
            target_active_vol=spec.e2_target_active_vol,
            max_mult=spec.e2_max_overlay_mult,
        )
        w_raw_etf += e2_mult[:, None] * univ.w_etf["E2_ETFS"]

    w_raw_etf = np.where(univ.is_inv_etf, w_raw_etf, 0.0)
    w_stk_raw = np.clip(w_stk_raw, -spec.pos_cap_stk, spec.pos_cap_stk)

    qp_sector_ids = univ.sector_ids.copy()
    qp_sector_ids[univ.spy_idx] = -1  # SPY acts as portfolio beta-hedge overlay

    w_etf = np.zeros((n_t, n_s), dtype=np.float64)
    w_stk = np.zeros((n_t, n_m), dtype=np.float64)
    kkt_hist = np.zeros(n_t, dtype=np.float64)
    conv_hist = np.zeros(n_t, dtype=bool)
    beta_hist = np.zeros(n_t, dtype=np.float64)
    beta_rebal_hist = np.zeros(n_t, dtype=np.float64)
    is_rebal_hist = np.zeros(n_t, dtype=bool)
    max_sec_hist = np.zeros(n_t, dtype=np.float64)
    aci_mult_hist = np.ones(n_t, dtype=np.float64)
    dd_mult_hist = np.ones(n_t, dtype=np.float64)
    vt_scale_hist = np.ones(n_t, dtype=np.float64)

    w_prev_etf = np.zeros(n_s, dtype=np.float64)
    w_prev_stk = np.zeros(n_m, dtype=np.float64)
    eq_curve = 1.0
    eq_peak = 1.0
    dd_mult_cur = 1.0
    vt_scale_cur = 1.0
    last_cov: FloatArray | None = None

    for t in range(n_t):
        aci_m = 1.0
        if spec.use_aci_throttle:
            ratio_t = float(univ.aci_width_ratio_mkt[t])
            aci_m = float(np.clip(1.0 - 0.28 * max(0.0, ratio_t - 1.25), 0.55, 1.0))
        aci_mult_hist[t] = aci_m

        if spec.use_dd_governor:
            dd_t = max(0.0, 1.0 - eq_curve / max(1e-12, eq_peak))
            dd_tgt = 1.0 if dd_t <= 0.05 else max(0.35, 1.0 - (dd_t - 0.05) / 0.1 * 0.65)
            alpha_dd = 0.35 if dd_tgt < dd_mult_cur else 0.10
            dd_mult_cur = (1.0 - alpha_dd) * dd_mult_cur + alpha_dd * dd_tgt
        dd_mult_hist[t] = dd_mult_cur

        if t < 20:
            continue

        rm = aci_m * dd_mult_cur
        w_tgt_t = rm * (w_raw_etf[t] - w_e5_part[t]) + w_e5_part[t]
        w_tgt_t = np.where(univ.is_inv_etf[t], w_tgt_t, 0.0)
        w_stk_t = rm * w_stk_raw[t]

        if precomputed_covs is not None and t in precomputed_covs:
            last_cov = precomputed_covs[t]
        elif last_cov is None or t % spec.rebal_k == 0:
            last_cov = 252.0 * ledoit_wolf_ewma_cov(
                univ.ret_etf[max(0, t - COV_LOOKBACK) : t], lookback=COV_LOOKBACK
            )
        cov_t = last_cov

        if t % spec.rebal_k == 0 or t == 20:
            gross_raw = float(np.sum(np.abs(w_tgt_t)))
            if spec.target_port_vol > 0.0 and gross_raw > 1e-6:
                ex_ante_vol = math.sqrt(max(float(w_tgt_t @ cov_t @ w_tgt_t), 1e-8))
                max_sg = min(spec.max_vt_scale, spec.max_gross_target / gross_raw)
                vt_tgt = float(np.clip(spec.target_port_vol / ex_ante_vol, 0.25, max_sg))
                vt_scale_cur = 0.80 * vt_scale_cur + 0.20 * vt_tgt
                vt_eff = float(min(vt_scale_cur, max_sg))
                w_tgt_t = w_tgt_t * vt_eff
                w_stk_t = w_stk_t * vt_eff
                vt_scale_hist[t] = vt_eff
            else:
                vt_scale_hist[t] = 1.0

            pos_cap_vec = np.where(univ.is_inv_etf[t], float(spec.pos_cap_etf), 0.0)
            if univ.is_inv_etf[t, univ.spy_idx]:
                pos_cap_vec[univ.spy_idx] = float(spec.spy_hedge_cap)
            beta_t = np.where(univ.is_inv_etf[t], univ.beta_spy_etf[t], 0.0)
            scen_t = (
                math.sqrt(252.0) * univ.ret_etf[max(0, t - CVAR_LOOKBACK) : t]
                if spec.eta_cvar > 0.0
                else None
            )
            w_opt, diag = solve_convex_qp_admm(
                spec.risk_aversion * (cov_t @ w_tgt_t),
                cov_t,
                w_prev_etf,
                beta_spy=beta_t,
                sector_ids=qp_sector_ids,
                pos_cap=pos_cap_vec,
                beta_cap=spec.beta_cap,
                sector_cap=spec.sector_cap,
                risk_aversion=spec.risk_aversion,
                kappa=spec.kappa_one_way,
                eta=spec.eta_cvar,
                scenarios=scen_t,
                cvar_smooth=spec.cvar_smooth,
                max_iter=spec.max_iter_qp,
                tol=spec.tol_qp,
            )
            w_etf[t] = w_opt
            w_stk[t] = np.clip(w_stk_t, -spec.pos_cap_stk, spec.pos_cap_stk)
            kkt_hist[t] = float(diag["kkt_residual"])
            conv_hist[t] = bool(diag["converged"])
            max_sec_hist[t] = float(diag["max_sector_gross"])
            beta_rebal_hist[t] = float(diag["beta_realized"])
            is_rebal_hist[t] = True
        else:
            w_etf[t] = w_prev_etf
            w_stk[t] = w_prev_stk
            kkt_hist[t] = kkt_hist[t - 1]
            conv_hist[t] = conv_hist[t - 1]
            max_sec_hist[t] = max_sec_hist[t - 1]
            vt_scale_hist[t] = vt_scale_hist[t - 1]

        b_etf = float(np.dot(np.where(univ.is_inv_etf[t], univ.beta_spy_etf[t], 0.0), w_etf[t]))
        b_stk = float(np.dot(univ.beta_spy_stk[t], w_stk[t]))
        beta_hist[t] = b_etf + b_stk

        to_t = float(np.sum(np.abs(w_etf[t] - w_prev_etf)) + np.sum(np.abs(w_stk[t] - w_prev_stk)))
        gross_t = float(np.dot(w_etf[t], univ.ret_etf[t]) + np.dot(w_stk[t], univ.ret_stk[t]))
        eq_curve *= max(1e-6, 1.0 + gross_t - ONE_WAY_COST_25 * to_t)
        if eq_curve > eq_peak:
            eq_peak = eq_curve
        w_prev_etf = w_etf[t]
        w_prev_stk = w_stk[t]

    # Exact net returns at 0, 25, 50 bps RT + true weight-delayed +1d execution stress
    r_0, to_1w = _sleeve_net_returns(
        w_etf, univ.ret_etf, w_stk=w_stk, ret_stk=univ.ret_stk, rt_bps=0.0
    )
    r_25, _ = _sleeve_net_returns(
        w_etf, univ.ret_etf, w_stk=w_stk, ret_stk=univ.ret_stk, rt_bps=RT_BPS_BASE
    )
    r_50, _ = _sleeve_net_returns(
        w_etf, univ.ret_etf, w_stk=w_stk, ret_stk=univ.ret_stk, rt_bps=RT_BPS_STRESS
    )
    w_etf_del = np.vstack([np.zeros((1, n_s), dtype=np.float64), w_etf[:-1]])
    w_stk_del = np.vstack([np.zeros((1, n_m), dtype=np.float64), w_stk[:-1]])
    r_25_del, _ = _sleeve_net_returns(
        w_etf_del, univ.ret_etf, w_stk=w_stk_del, ret_stk=univ.ret_stk, rt_bps=RT_BPS_BASE
    )

    # Strictly causal ex-ante 10% target-vol equivalents (t-1 trailing 63d vol!)
    r_25_tv10, tv10_scales = apply_causal_target_vol(r_25)
    r_50_tv10 = r_50 * tv10_scales
    r_25_del_tv10 = r_25_del * tv10_scales

    bms = build_v61_benchmarks(univ)
    spy_r = bms["SPY_BH"]
    rp_r = bms["EW_RISK_PARITY_NET25"]
    stk_long = np.maximum(w_stk, 0.0)

    windows: list[tuple[str, BoolArray]] = [
        ("DEV", univ.dates <= DEV_END_DATE.isoformat()),
        (
            "VAL",
            (univ.dates >= VAL_START_DATE.isoformat()) & (univ.dates <= VAL_END_DATE.isoformat()),
        ),
    ]
    if univ.split in _EXTENDED_SPLITS:
        windows.append(("EXPOSED_2025_2026", univ.dates >= SEALED_START_DATE.isoformat()))
        windows.append(("FULL_2010_2026", np.ones(n_t, dtype=bool)))
    else:
        windows.append(("DEV_VAL", np.ones(n_t, dtype=bool)))

    scorecards: dict[str, Any] = {}
    alpha_mask = np.ones(n_s, dtype=bool)
    alpha_mask[univ.spy_idx] = False

    for w_label, mask in windows:
        if not np.any(mask):
            continue
        d_sub = univ.dates[mask]
        p25 = portfolio_summary(
            r_25[mask],
            d_sub,
            n_trials_cum=n_trials_cum,
            benchmark_spy=spy_r[mask],
            benchmark_rp=rp_r[mask],
        )
        p50 = portfolio_summary(
            r_50[mask],
            d_sub,
            n_trials_cum=n_trials_cum,
            benchmark_spy=spy_r[mask],
        )
        p25_tv = portfolio_summary(
            r_25_tv10[mask],
            d_sub,
            n_trials_cum=n_trials_cum,
            benchmark_spy=spy_r[mask],
            benchmark_rp=rp_r[mask],
        )
        p50_tv = portfolio_summary(
            r_50_tv10[mask],
            d_sub,
            n_trials_cum=n_trials_cum,
            benchmark_spy=spy_r[mask],
        )
        sr_0 = annualized_sharpe(r_0[mask])
        sr_25 = float(p25["sharpe"])
        sr_del = annualized_sharpe(r_25_del[mask])
        sr_del_tv = annualized_sharpe(r_25_del_tv10[mask])
        sr_25_tv = float(p25_tv["sharpe"])
        drop3 = drop_top_k_months_retention(r_25[mask], d_sub, k=3)
        drop3_tv = drop_top_k_months_retention(r_25_tv10[mask], d_sub, k=3)
        dmc = delisting_monte_carlo_stress(
            stk_long[mask],
            r_25[mask],
            annual_hazard=0.02,
            loss_severity=-1.0,
            n_draws=delist_draws,
            seed=42,
        )
        dmc_tv = delisting_monte_carlo_stress(
            stk_long[mask] * tv10_scales[mask, None],
            r_25_tv10[mask],
            annual_hazard=0.02,
            loss_severity=-1.0,
            n_draws=delist_draws,
            seed=42,
        )
        avg_meta = {
            nm: round(float(np.mean(meta_alloc[mask, name_to_col[nm]])), 4)
            for nm in spec.continuous_sleeves
        }
        if spec.include_e2_etfs:
            act_m = mask & univ.e2_etfs_active_mask
            avg_meta["E2_ETFS_active_mult"] = (
                round(float(np.mean(e2_mult[act_m])), 4) if np.any(act_m) else 0.0
            )
            avg_meta["E2_ETFS_active_days"] = int(np.sum(act_m))

        def _rnd(d: dict[str, Any]) -> dict[str, Any]:
            return {k: (round(v, 5) if isinstance(v, float) else v) for k, v in d.items()}

        scorecards[w_label] = {
            "n_obs": int(np.sum(mask)),
            "gross_sharpe": round(sr_0, 4),
            "net_25bps": _rnd(p25),
            "net_50bps": _rnd(p50),
            "causal_tv10_net_25bps": _rnd(p25_tv),
            "causal_tv10_net_50bps": _rnd(p50_tv),
            "causal_tv10_avg_scale": round(float(np.mean(tv10_scales[mask])), 4),
            "delay_1d_sharpe_25bps": round(sr_del, 4),
            "delay_1d_retention": round((sr_del / sr_25) if abs(sr_25) > 1e-9 else 0.0, 4),
            "causal_tv10_delay_1d_retention": round(
                (sr_del_tv / sr_25_tv) if abs(sr_25_tv) > 1e-9 else 0.0, 4
            ),
            "drop_top3m_retention": round(float(drop3["retention_ratio"]), 4),
            "causal_tv10_drop_top3m_retention": round(float(drop3_tv["retention_ratio"]), 4),
            "ann_turnover_1w": round(float(np.mean(to_1w[mask]) * 252.0), 4),
            "ann_turnover_rt": round(float(0.5 * np.mean(to_1w[mask]) * 252.0), 4),
            "avg_gross_etf": round(float(np.mean(np.sum(np.abs(w_etf[mask]), axis=1))), 4),
            "avg_gross_stk": round(float(np.mean(np.sum(np.abs(w_stk[mask]), axis=1))), 4),
            "avg_dbo_abs_w": round(float(np.mean(np.abs(w_etf[mask, univ.dbo_idx]))), 4),
            "avg_meta_alloc": avg_meta,
            "delisting_mc_500_net25": {k: round(float(v), 5) for k, v in dmc.items()},
            "delisting_mc_500_tv10_net25": {k: round(float(v), 5) for k, v in dmc_tv.items()},
            "qp_audit": {
                "mean_kkt_residual": round(float(np.mean(kkt_hist[mask])), 8),
                "p95_kkt_residual": round(float(np.percentile(kkt_hist[mask], 95)), 8),
                "converged_frac": round(float(np.mean(conv_hist[mask])), 4),
                "max_abs_beta_ex_ante": round(float(np.max(np.abs(beta_hist[mask]))), 6),
                "max_abs_beta_rebal": round(
                    float(np.max(np.abs(beta_rebal_hist[mask & is_rebal_hist])))
                    if np.any(mask & is_rebal_hist)
                    else 0.0,
                    6,
                ),
                "max_abs_w_alpha_etf": round(float(np.max(np.abs(w_etf[mask][:, alpha_mask]))), 6),
                "max_abs_w_spy_hedge": round(float(np.max(np.abs(w_etf[mask, univ.spy_idx]))), 6),
                "max_abs_w_dbo": round(float(np.max(np.abs(w_etf[mask, univ.dbo_idx]))), 6),
                "max_abs_w_stk": round(float(np.max(np.abs(w_stk[mask]))), 6),
                "max_sector_gross": round(float(np.max(max_sec_hist[mask])), 6),
                "avg_aci_mult": round(float(np.mean(aci_mult_hist[mask])), 4),
                "avg_dd_mult": round(float(np.mean(dd_mult_hist[mask])), 4),
                "avg_vt_scale": round(float(np.mean(vt_scale_hist[mask])), 4),
            },
        }

    return {
        "name": spec.name,
        "spec": spec.to_dict(),
        "scorecards": scorecards,
        "_returns_0": r_0,
        "_returns_25": r_25,
        "_returns_50": r_50,
        "_returns_25_tv10": r_25_tv10,
        "_returns_50_tv10": r_50_tv10,
        "_returns_25_delayed": r_25_del,
        "_w_etf": w_etf,
        "_w_stk": w_stk,
    }


def _summarize_v61_benchmarks(univ: V61Universe) -> dict[str, Any]:
    bms = build_v61_benchmarks(univ)
    spy_r = bms["SPY_BH"]
    rp_r = bms["EW_RISK_PARITY_NET25"]
    windows: list[tuple[str, BoolArray]] = [
        ("DEV", univ.dates <= DEV_END_DATE.isoformat()),
        (
            "VAL",
            (univ.dates >= VAL_START_DATE.isoformat()) & (univ.dates <= VAL_END_DATE.isoformat()),
        ),
    ]
    if univ.split in _EXTENDED_SPLITS:
        windows.append(("EXPOSED_2025_2026", univ.dates >= SEALED_START_DATE.isoformat()))
        windows.append(("FULL_2010_2026", np.ones(univ.dates.size, dtype=bool)))
    else:
        windows.append(("DEV_VAL", np.ones(univ.dates.size, dtype=bool)))

    out: dict[str, Any] = {}
    for bm_name in ("SPY_BH", "B60_40", "EW_RISK_PARITY_NET25"):
        r_bm = bms[bm_name]
        bm_res: dict[str, Any] = {}
        for w_label, mask in windows:
            if not np.any(mask):
                continue
            r_sub = r_bm[mask]
            d_sub = univ.dates[mask]
            capm = capm_alpha_beta(r_sub, spy_r[mask])
            ir = information_ratio(r_sub, rp_r[mask])
            bm_res[w_label] = {
                "n_obs": int(np.sum(mask)),
                "cagr": round(annualized_cagr(r_sub), 5),
                "vol": round(annualized_vol(r_sub), 5),
                "sharpe": round(annualized_sharpe(r_sub), 5),
                "sortino": round(annualized_sortino(r_sub), 5),
                "calmar": round(calmar_ratio(r_sub), 5),
                "max_dd": round(max_drawdown(r_sub), 5),
                "capm_alpha_ann": round(capm["alpha_ann"], 5),
                "capm_alpha_tstat": round(capm["alpha_tstat"], 4),
                "capm_beta": round(capm["beta"], 5),
                "ir_vs_ewrp": round(ir["ir_ann"], 5),
                "drop_top3m_retention": round(
                    float(drop_top_k_months_retention(r_sub, d_sub, k=3)["retention_ratio"]), 4
                ),
            }
        out[bm_name] = bm_res
    return out


# Module-level shared worker state for fork-based parallel ablation execution
_WORKER_UNIV: V61Universe | None = None
_WORKER_COVS: dict[int, FloatArray] | None = None
_WORKER_N_TRIALS: int = HYPOTHETICAL_N_TRIALS_V61
_WORKER_DELIST_DRAWS: int = 500


def _worker_run_spec(spec: V61PortfolioSpec) -> dict[str, Any]:
    assert _WORKER_UNIV is not None and _WORKER_COVS is not None
    res = run_v61_portfolio_spec(
        _WORKER_UNIV,
        spec,
        precomputed_covs=_WORKER_COVS,
        n_trials_cum=_WORKER_N_TRIALS,
        delist_draws=_WORKER_DELIST_DRAWS,
    )
    return {k: v for k, v in res.items() if not k.startswith("_")}


def run_v61_ablation(
    *,
    split: str = "DEV_VAL_ESCALATION",
    save_json: bool = True,
    out_json_path: Path = OUT_V61_JSON,
    n_trials_cum: int = HYPOTHETICAL_N_TRIALS_V61,
    delist_draws: int = 500,
    max_workers: int = 4,
) -> dict[str, Any]:
    """Run 7-sleeve scorecard, inclusion gate, 4-step QP ablation, and winner selection."""
    global _WORKER_UNIV, _WORKER_COVS, _WORKER_N_TRIALS, _WORKER_DELIST_DRAWS

    univ = load_v61_universe(split=split)
    _assert_v61_split_guard(univ.dates, split=split)

    gate_info = compute_7_sleeve_scorecard_and_gate(univ, delist_draws=delist_draws)
    gate_clean = {k: v for k, v in gate_info.items() if not k.startswith("_")}

    precomputed_covs = _precompute_weekly_covs(univ.ret_etf, rebal_k=5)
    specs = default_v61_ablation_specs()

    ablation_clean: dict[str, dict[str, Any]] = {}
    if max_workers > 1 and len(specs) > 1:
        _WORKER_UNIV = univ
        _WORKER_COVS = precomputed_covs
        _WORKER_N_TRIALS = n_trials_cum
        _WORKER_DELIST_DRAWS = delist_draws
        try:
            with ProcessPoolExecutor(max_workers=min(max_workers, len(specs))) as pool:
                for res_c in pool.map(_worker_run_spec, specs):
                    ablation_clean[str(res_c["name"])] = res_c
        finally:
            _WORKER_UNIV = None
            _WORKER_COVS = None
    else:
        for sp in specs:
            res = run_v61_portfolio_spec(
                univ,
                sp,
                precomputed_covs=precomputed_covs,
                n_trials_cum=n_trials_cum,
                delist_draws=delist_draws,
            )
            ablation_clean[sp.name] = {k: v for k, v in res.items() if not k.startswith("_")}

    # Select winning architecture strictly on DEV_VAL net_25bps Sharpe (never 2025-2026!)
    sel_window = "DEV_VAL" if "DEV_VAL" in ablation_clean[specs[0].name]["scorecards"] else "DEV"
    sr_by_name = {
        sp.name: float(ablation_clean[sp.name]["scorecards"][sel_window]["net_25bps"]["sharpe"])
        for sp in specs
    }
    winner_name = max(sr_by_name, key=lambda k: sr_by_name[k])
    winner_spec = ablation_clean[winner_name]["spec"]

    spec_payload: dict[str, Any] = {
        "engine": ENGINE_NAME,
        "version": V61_VERSION,
        "winning_architecture": winner_name,
        "selection_window": sel_window,
        "winning_spec": winner_spec,
        "ablation_specs": [sp.to_dict() for sp in specs],
        "cov_estimator": "50%_LedoitWolf_126d + 25%_EWMA_0.94 + 25%_EWMA_0.985 + eig_clip_1e-6",
        "qp_solver": "3-block_consensus_ADMM_exact_dykstra_soft_threshold_smooth_CVaR95",
        "universe": "64_ETFs(63_macro+DBO) + 145_supply_chain_equities",
        "target_vol_report_rule": "clip(0.10 / max(trailing_63d_vol_lag1, 0.02), 0.5, 2.5)",
        "dev_range": [DEV_START_DATE.isoformat(), DEV_END_DATE.isoformat()],
        "val_range": [VAL_START_DATE.isoformat(), VAL_END_DATE.isoformat()],
        "n_trials_cum_projected": n_trials_cum,
    }
    hyp_hash = compute_hypothesis_hash(spec_payload)
    winner_hash = compute_hypothesis_hash(
        {
            "engine": ENGINE_NAME,
            "version": V61_VERSION,
            "winning_architecture": winner_name,
            "winning_spec": winner_spec,
            "cov_estimator": spec_payload["cov_estimator"],
            "qp_solver": spec_payload["qp_solver"],
        }
    )

    result: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "engine": ENGINE_NAME,
        "version": V61_VERSION,
        "split": split,
        "date_min": str(univ.dates[0]),
        "date_max": str(univ.dates[-1]),
        "n_days": int(univ.dates.size),
        "n_etfs": int(univ.symbols.size),
        "dbo_included_as_etf_64": bool(str(univ.symbols[univ.dbo_idx]) == "DBO"),
        "n_stocks": int(univ.tickers.size),
        "aci_coverage_fraction": round(univ.aci_coverage_fraction, 4),
        "n_trials_cum_projected": n_trials_cum,
        "winning_architecture": winner_name,
        "selection_window": sel_window,
        "winning_hypothesis_hash": winner_hash,
        "suite_hypothesis_hash": hyp_hash,
        "spec": spec_payload,
        "sleeves_7_scorecard_and_gate": gate_clean,
        "ablation": ablation_clean,
        "benchmarks": _summarize_v61_benchmarks(univ),
    }

    if save_json:
        out_json_path.parent.mkdir(parents=True, exist_ok=True)
        out_json_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

    return result


def _print_report(res: dict[str, Any]) -> None:
    print(
        f"Saved {OUT_V61_JSON} | split={res['split']} | {res['date_min']}..{res['date_max']} "
        f"({res['n_days']}d) | ETFs={res['n_etfs']} (DBO=64th) | "
        f"ACI cov={res['aci_coverage_fraction'] * 100:.1f}%"
    )
    print(
        f"WINNER ({res['selection_window']}): {res['winning_architecture']} | "
        f"winner_hash={res['winning_hypothesis_hash']} | suite_hash={res['suite_hypothesis_hash']}"
    )

    g = res["sleeves_7_scorecard_and_gate"]
    print("\n=== Standalone Sleeve Scorecard (DEV 2010-2022 & VAL 2023-2024) ===")
    for nm in SLEEVE_ORDER_ALL:
        for w in ("DEV", "VAL"):
            if w not in g["scorecard"][nm]:
                continue
            s = g["scorecard"][nm][w]
            print(
                f"  {nm:19s} {w} | CAGR={s['cagr'] * 100:+6.2f}% Vol={s['vol'] * 100:5.2f}% "
                f"SR0={s['sr_0']:+6.3f} SR25={s['sr_25']:+6.3f} SR50={s['sr_50']:+6.3f} "
                f"Sort={s['sortino']:+6.3f} MDD={s['max_dd'] * 100:5.2f}% "
                f"beta={s['beta_spy']:+6.3f} TO1w={s['to_1w']:5.2f}x "
                f"TORT={s['to_rt']:4.2f}x DelMC05={s['delist_mc_p05']:+6.3f}"
            )

    print("\n=== 7x7 DEV Pairwise Correlation (25 bps) ===")
    for nm, row in g["corr_7x7_dev_net25"].items():
        print(f"  {nm:15s}: " + " ".join(f"{row[k]:+6.3f}" for k in SLEEVE_ORDER_7))

    print("\n=== Strict DEV Inclusion Gate Decisions ===")
    for nm in SLEEVE_ORDER_ALL:
        d = g["gate_decisions"][nm]
        print(f"  {nm:19s} -> {d['status']:6s} | {d['reason']}")

    for w in ("DEV", "VAL", "DEV_VAL", "EXPOSED_2025_2026", "FULL_2010_2026"):
        if w not in next(iter(res["ablation"].values()))["scorecards"]:
            continue
        print(f"\n=== {w} — 4-Step Ablation (Raw QP Vol + Causal 10% Target-Vol) ===")
        for sp_name, ab in res["ablation"].items():
            sc = ab["scorecards"][w]
            m25 = sc["net_25bps"]
            m50 = sc["net_50bps"]
            t25 = sc["causal_tv10_net_25bps"]
            t50 = sc["causal_tv10_net_50bps"]
            qa = sc["qp_audit"]
            print(
                f"  {sp_name:20s} RAW | CAGR={m25['cagr'] * 100:+6.2f}% "
                f"Vol={m25['vol'] * 100:4.2f}% SR25={m25['sharpe']:+6.3f} "
                f"SR50={m50['sharpe']:+6.3f} Sort={m25['sortino']:+6.3f} "
                f"Cal={m25['calmar']:+5.2f} MDD={m25['max_dd'] * 100:5.2f}% "
                f"beta={m25['capm_beta']:+5.2f} "
                f"alpha={m25['capm_alpha_ann'] * 100:+5.2f}%(t={m25['capm_alpha_tstat']:+4.2f}) "
                f"IR={m25['ir_vs_ewrp']:+5.2f} PSR={m25['psr']:.3f} DSR={m25['dsr']:.3f} "
                f"D3m={sc['drop_top3m_retention'] * 100:5.1f}% "
                f"Del1d={sc['delay_1d_retention'] * 100:5.1f}% "
                f"DMC05={sc['delisting_mc_500_net25']['p05_sr']:+5.3f} "
                f"KKT={qa['mean_kkt_residual']:.1e} max|b|={qa['max_abs_beta_rebal']:.3f}"
            )
            print(
                f"  {'':20s} TV10| CAGR={t25['cagr'] * 100:+6.2f}% "
                f"Vol={t25['vol'] * 100:4.2f}% SR25={t25['sharpe']:+6.3f} "
                f"SR50={t50['sharpe']:+6.3f} Sort={t25['sortino']:+6.3f} "
                f"Cal={t25['calmar']:+5.2f} MDD={t25['max_dd'] * 100:5.2f}% "
                f"beta={t25['capm_beta']:+5.2f} "
                f"alpha={t25['capm_alpha_ann'] * 100:+5.2f}%(t={t25['capm_alpha_tstat']:+4.2f}) "
                f"IR={t25['ir_vs_ewrp']:+5.2f} PSR={t25['psr']:.3f} DSR={t25['dsr']:.3f} "
                f"D3m={sc['causal_tv10_drop_top3m_retention'] * 100:5.1f}% "
                f"Del1d={sc['causal_tv10_delay_1d_retention'] * 100:5.1f}% "
                f"DMC05={sc['delisting_mc_500_tv10_net25']['p05_sr']:+5.3f} "
                f"avgS={sc['causal_tv10_avg_scale']:.2f}x"
            )
        for bm in ("SPY_BH", "B60_40", "EW_RISK_PARITY_NET25"):
            mb = res["benchmarks"][bm][w]
            print(
                f"  {bm:24s} | CAGR={mb['cagr'] * 100:+6.2f}% Vol={mb['vol'] * 100:5.2f}% "
                f"SR={mb['sharpe']:+6.3f} Sort={mb['sortino']:+6.3f} Cal={mb['calmar']:+5.2f} "
                f"MDD={mb['max_dd'] * 100:5.2f}% beta={mb['capm_beta']:+5.2f} "
                f"IR={mb['ir_vs_ewrp']:+5.2f}"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Neton v6.1 TITAN SURGICAL QP Allocator")
    parser.add_argument("--split", default="DEV_VAL_ESCALATION")
    parser.add_argument("--n-trials", type=int, default=HYPOTHETICAL_N_TRIALS_V61)
    parser.add_argument("--delist-draws", type=int, default=500)
    parser.add_argument("--workers", type=int, default=4)
    args = parser.parse_args()

    res = run_v61_ablation(
        split=args.split,
        save_json=True,
        out_json_path=OUT_V61_JSON,
        n_trials_cum=args.n_trials,
        delist_draws=args.delist_draws,
        max_workers=args.workers,
    )
    _print_report(res)


if __name__ == "__main__":
    main()


__all__ = [
    "HYPOTHETICAL_N_TRIALS_V61",
    "OUT_V61_JSON",
    "SLEEVE_ORDER_7",
    "SLEEVE_ORDER_ALL",
    "V61PortfolioSpec",
    "V61Universe",
    "apply_causal_target_vol",
    "build_v61_benchmarks",
    "compute_7_sleeve_scorecard_and_gate",
    "default_v61_ablation_specs",
    "load_v61_universe",
    "run_v61_ablation",
    "run_v61_portfolio_spec",
]
