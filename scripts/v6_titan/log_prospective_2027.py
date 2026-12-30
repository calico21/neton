"""Append-only daily prospective shadow logger for Neton v6.1 TITAN SURGICAL (2027).

Runs strictly read-only against the frozen ``2c92b24`` ``V61_TITAN_FULL`` architecture
(``hypothesis_hash = 2f14e437d38dfa3d4cbaf623``), ``Engine C`` (PortWatch IMM Kalman
under true Tuesday ``T_k``), and ``Engine D`` (Rough-HAR Huber-RLS + causal ``ACI``).

Guarantees:
1. ZERO modifications to frozen model weights, hyperparameters, ``PREREGISTRATION_V6_1_TITAN.md``,
   ``PROSPECTIVE_2027_V6_1_FILE_HASHES.json``, any of the 8 sealed ``*_2010_2026.parquet`` lakes,
   or experiment registries (``v4=61``, ``v5=42``, ``v6=30``).
2. ZERO Ollama calls and ZERO secret reading/printing.
3. Reads ``frozen_2010_2026 + live_bars_2027`` cleanly in memory when newer completed
   trading days exist under ``data/v6_titan/prospective_2027/live_bars/``.
4. Strict append-only persistence under ``data/v6_titan/prospective_2027/``:
   - ``daily_log.jsonl``
   - ``daily_log.parquet`` (additive schema evolution fills nulls on prior rows)
   - ``weights/weights_<as_of_date>.parquet``
   - ``engine_c/engine_c_<as_of_date>.parquet``
   Refuses to overwrite any existing ``as_of_date`` or ``t_k_utc`` row (unless
   ``--skip-if-already-logged`` is passed by systemd, exiting ``0`` without writing).
5. Reuses ``r25``'s causal ``tv10_scales`` strictly for ``TV10`` (``w_tv10 = s_t * w_raw``)
   and exact ``|Delta(s_t * w_t)|`` turnover -- NEVER recomputing scales from ``r50``.
6. Logs BOTH ``pnl_tv10_net_excess_over_dgs2`` (legacy) AND ``pnl_tv10_net_realistic_prime``
   (long debit ``DGS2 + 50 bps`` on ``max(L-1, 0)``, short rebate ``max(DGS2 - 40 bps, 0) * S``,
   and ``100 bps`` borrow on ``short_stk_tv10``) plus exact ``dgs2_obs_date``.
7. Logs BOTH the latest non-censored ``Engine D`` audit row (``ED_asof``) AND the live
   ``as_of_date`` forecast (``ed_live_pred_log_rv5``, ``ed_live_aci_lo``, ``ed_live_aci_hi``,
   ``ed_live_realized = None``).
8. Explicit ``split_tag``:
   - ``"DRYRUN_PRE_2027"`` for ``as_of_date < "2027-01-01"``
   - ``"PROSPECTIVE_2027"`` for ``as_of_date >= "2027-01-01"``
"""

from __future__ import annotations

import argparse
import json
import math
import os
import tempfile
from dataclasses import replace
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from numpy.typing import NDArray

from pipeline.v6_titan.allocator_qp import RT_BPS_BASE, RT_BPS_STRESS
from pipeline.v6_titan.allocator_v61 import (
    V61Universe,
    apply_causal_target_vol,
    default_v61_ablation_specs,
    load_v61_universe,
    run_v61_portfolio_spec,
)
from pipeline.v6_titan.contracts import (
    DEV_END_DATE,
    V6_DATA_DIR,
    compute_hypothesis_hash,
    portwatch_last_published_obs_date,
)
from pipeline.v6_titan.engine_portwatch_kalman import (
    HORIZON_DAYS as PW_HORIZON_DAYS,
)
from pipeline.v6_titan.engine_portwatch_kalman import (
    PW_PARQUET_PATH,
    SPILLOVER_EDGES_PATH,
    _compute_7d_targets,
    _fit_predict_fold_all_tiers,
    _load_portwatch_panel,
    _load_spillover_links,
)
from pipeline.v6_titan.engine_rough_har_online import (
    LABEL_LAG_TRADING_DAYS,
    ROUGH_WINDOW,
    _causal_rolling_mean,
    _causal_weighted_lag_avg,
    _fit_ridge_prior,
    _power_law_weights,
    online_rls_predict_update,
)
from scripts.v6_titan.refresh_live_overlay_2027 import (
    DEFAULT_LIVE_DIR,
    is_us_market_holiday,
    merge_yahoo_bars_with_sealed,
    verify_sealed_parquet_hashes,
)

FloatArray = NDArray[np.float64]

EXPECTED_ARCH = "V61_TITAN_FULL"
EXPECTED_HYPOTHESIS_HASH = "2f14e437d38dfa3d4cbaf623"
PROSPECTIVE_START_DATE = "2027-01-01"
BORROW_ANNUAL_RATE_SHORT_STK = 0.01  # 100 bps/yr illustrative short-stock borrow drag
EXCESS_MARGIN_DEBIT_SPREAD = 0.0050  # 50 bps/yr illustrative broker debit spread
SHORT_REBATE_HAIRCUT = 0.0040  # 40 bps/yr illustrative short rebate haircut

DEFAULT_OUT_DIR = V6_DATA_DIR / "prospective_2027"
ACI_FULL_PARQUET = V6_DATA_DIR / "engine_d_aci_full_2010_2026.parquet"
MACRO_PARQUET = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
EQUITIES_PARQUET = V6_DATA_DIR / "supplychain_equities_2010_2026.parquet"

COV_ESTIMATOR_LABEL = "50%_LedoitWolf_126d + 25%_EWMA_0.94 + 25%_EWMA_0.985 + eig_clip_1e-6"
QP_SOLVER_LABEL = "3-block_consensus_ADMM_exact_dykstra_soft_threshold_smooth_CVaR95"

# Fixed additive schema for append-only daily_log.parquet (new columns are nullable).
DAILY_LOG_SCHEMA = pa.schema(
    [
        ("as_of_date", pa.string()),
        ("t_k_utc", pa.string()),
        ("split_tag", pa.string()),
        ("architecture", pa.string()),
        ("hypothesis_hash", pa.string()),
        ("tv10_scale_source", pa.string()),
        ("tv10_scale_t", pa.float64()),
        ("net_exposure_raw", pa.float64()),
        ("net_exposure_tv10", pa.float64()),
        ("gross_etf_raw", pa.float64()),
        ("gross_stk_raw", pa.float64()),
        ("gross_total_raw", pa.float64()),
        ("short_stk_raw", pa.float64()),
        ("excess_margin_raw", pa.float64()),
        ("gross_excess_over_1_raw", pa.float64()),
        ("gross_etf_tv10", pa.float64()),
        ("gross_stk_tv10", pa.float64()),
        ("gross_total_tv10", pa.float64()),
        ("short_stk_tv10", pa.float64()),
        ("excess_margin_tv10", pa.float64()),
        ("gross_excess_over_1_tv10", pa.float64()),
        ("turnover_1w_raw", pa.float64()),
        ("turnover_1w_tv10", pa.float64()),
        ("dgs2_rate_ann", pa.float64()),
        ("pnl_raw_gross", pa.float64()),
        ("pnl_raw_net_25bps", pa.float64()),
        ("pnl_raw_net_50bps", pa.float64()),
        ("drag_raw_borrow100_short_stk", pa.float64()),
        ("pnl_raw_net_25bps_minus_borrow100", pa.float64()),
        ("drag_raw_excess_funding_dgs2_p50", pa.float64()),
        ("pnl_raw_net_excess_over_dgs2", pa.float64()),
        ("pnl_tv10_gross", pa.float64()),
        ("pnl_tv10_net_25bps", pa.float64()),
        ("pnl_tv10_net_50bps", pa.float64()),
        ("drag_tv10_borrow100_short_stk", pa.float64()),
        ("pnl_tv10_net_25bps_minus_borrow100", pa.float64()),
        ("drag_tv10_excess_funding_dgs2_p50", pa.float64()),
        ("pnl_tv10_net_excess_over_dgs2", pa.float64()),
        ("engine_c_last_pub_tuesday_obs_date", pa.string()),
        ("engine_c_pub_age_days", pa.int64()),
        ("engine_c_n_chokepoints", pa.int64()),
        ("engine_c_n_ports", pa.int64()),
        ("engine_c_forecast_fitted", pa.bool_()),
        ("engine_c_mean_pred_t4_log1p", pa.float64()),
        ("engine_c_mean_pred_b0_log1p", pa.float64()),
        ("engine_c_mean_imm_p_disr", pa.float64()),
        ("engine_c_realized_7d_log1p_if_released", pa.float64()),
        ("engine_d_as_of_date", pa.string()),
        ("engine_d_n_symbols", pa.int64()),
        ("engine_d_spy_pred_log_rv5", pa.float64()),
        ("engine_d_spy_aci_low", pa.float64()),
        ("engine_d_spy_aci_high", pa.float64()),
        ("engine_d_spy_aci_width", pa.float64()),
        ("engine_d_mean_pred_log_rv5", pa.float64()),
        ("engine_d_aci_width_ratio_mkt", pa.float64()),
        ("weights_snapshot_path", pa.string()),
        ("engine_c_snapshot_path", pa.string()),
        # Additive columns added after ff0de24 (nullable on historical rows)
        ("dgs2_obs_date", pa.string()),
        ("long_notional_tv10", pa.float64()),
        ("short_notional_tv10", pa.float64()),
        ("drag_tv10_prime_long_debit", pa.float64()),
        ("credit_tv10_prime_short_rebate", pa.float64()),
        ("pnl_tv10_net_realistic_prime", pa.float64()),
        ("ed_live_as_of_date", pa.string()),
        ("ed_live_pred_log_rv5", pa.float64()),
        ("ed_live_aci_lo", pa.float64()),
        ("ed_live_aci_hi", pa.float64()),
        ("ed_live_aci_width", pa.float64()),
        ("ed_live_realized", pa.float64()),
        ("live_overlay_dates_added", pa.int64()),
    ]
)


def compute_split_tag(as_of_date: str) -> str:
    """Tag pre-2027 dry runs separately from virgin prospective 2027 logs."""
    d_norm = str(as_of_date)[:10]
    date.fromisoformat(d_norm)  # Validate ISO-8601 YYYY-MM-DD
    return "PROSPECTIVE_2027" if d_norm >= PROSPECTIVE_START_DATE else "DRYRUN_PRE_2027"


def compute_tv10_turnover_1w(
    w_etf: FloatArray,
    w_stk: FloatArray,
    scales: FloatArray,
) -> FloatArray:
    """Compute exact 1-way dynamic-leverage turnover ``|Delta(s_t * w_t)|``."""
    if w_etf.shape[0] != w_stk.shape[0] or w_etf.shape[0] != scales.shape[0]:
        raise ValueError("Shape mismatch between w_etf, w_stk, and scales")
    w_e_s = scales[:, None] * w_etf
    w_s_s = scales[:, None] * w_stk
    dw_e = np.zeros_like(w_e_s)
    dw_s = np.zeros_like(w_s_s)
    dw_e[0] = np.abs(w_e_s[0])
    dw_s[0] = np.abs(w_s_s[0])
    if w_e_s.shape[0] > 1:
        dw_e[1:] = np.abs(w_e_s[1:] - w_e_s[:-1])
        dw_s[1:] = np.abs(w_s_s[1:] - w_s_s[:-1])
    out = np.sum(dw_e, axis=1) + np.sum(dw_s, axis=1)
    return np.asarray(out, dtype=np.float64)


def compute_raw_turnover_1w(w_etf: FloatArray, w_stk: FloatArray) -> FloatArray:
    """Compute exact 1-way raw portfolio turnover ``|Delta(w_t)|``."""
    ones = np.ones(w_etf.shape[0], dtype=np.float64)
    return compute_tv10_turnover_1w(w_etf, w_stk, ones)


def reconcile_prime_pnl(
    *,
    w_etf_tv10: FloatArray,
    w_stk_tv10: FloatArray,
    pnl_tv10_net_25bps: float,
    dgs2_rate_ann: float,
    borrow_ann_short_stk: float = BORROW_ANNUAL_RATE_SHORT_STK,
    debit_spread_ann: float = EXCESS_MARGIN_DEBIT_SPREAD,
    short_rebate_haircut_ann: float = SHORT_REBATE_HAIRCUT,
) -> dict[str, float]:
    """Compute realistic prime-broker rebate-aware TV10 daily net PnL.

    Exact formula:
      - ``long_notional = sum(max(w_tv10, 0))``
      - ``short_notional = sum(max(-w_tv10, 0))``
      - ``long_debit = max(long_notional - 1.0, 0) * (DGS2 + 50 bps) / 252``
      - ``short_rebate = short_notional * max(DGS2 - 40 bps, 0) / 252``
      - ``borrow_short_stk = short_stk_tv10 * 100 bps / 252``
      - ``pnl_tv10_net_realistic_prime = pnl_tv10_net_25bps - long_debit
        + short_rebate - borrow_short_stk``
    """
    long_not = float(np.sum(np.maximum(w_etf_tv10, 0.0)) + np.sum(np.maximum(w_stk_tv10, 0.0)))
    short_not = float(np.sum(np.maximum(-w_etf_tv10, 0.0)) + np.sum(np.maximum(-w_stk_tv10, 0.0)))
    short_stk_tv = float(np.sum(np.maximum(-w_stk_tv10, 0.0)))
    dgs2 = max(0.0, float(dgs2_rate_ann))

    long_debit = max(long_not - 1.0, 0.0) * ((dgs2 + debit_spread_ann) / 252.0)
    short_rebate = short_not * (max(dgs2 - short_rebate_haircut_ann, 0.0) / 252.0)
    borrow_stk = short_stk_tv * (borrow_ann_short_stk / 252.0)
    pnl_prime = float(pnl_tv10_net_25bps) - long_debit + short_rebate - borrow_stk
    return {
        "long_notional_tv10": long_not,
        "short_notional_tv10": short_not,
        "drag_tv10_prime_long_debit": long_debit,
        "credit_tv10_prime_short_rebate": short_rebate,
        "pnl_tv10_net_realistic_prime": pnl_prime,
    }


def reconcile_daily_pnl(
    *,
    w_etf_t: FloatArray,
    w_stk_t: FloatArray,
    r0_t: float,
    to1_raw_t: float,
    to1_tv10_t: float,
    scale_t: float,
    dgs2_rate_ann: float,
    rt_bps_base: float = RT_BPS_BASE,
    rt_bps_stress: float = RT_BPS_STRESS,
    borrow_ann_short_stk: float = BORROW_ANNUAL_RATE_SHORT_STK,
    debit_spread_ann: float = EXCESS_MARGIN_DEBIT_SPREAD,
    short_rebate_haircut_ann: float = SHORT_REBATE_HAIRCUT,
) -> dict[str, float]:
    """Reconcile RAW and TV10 daily PnL lines using ``r25``'s causal ``scale_t``."""
    net_raw = float(np.sum(w_etf_t) + np.sum(w_stk_t))
    gross_etf_raw = float(np.sum(np.abs(w_etf_t)))
    gross_stk_raw = float(np.sum(np.abs(w_stk_t)))
    gross_tot_raw = gross_etf_raw + gross_stk_raw
    short_stk_raw = float(np.sum(np.maximum(-w_stk_t, 0.0)))
    excess_margin_raw = max(net_raw - 1.0, 0.0)
    gross_excess_raw = max(gross_tot_raw - 1.0, 0.0)

    s = float(scale_t)
    net_tv = s * net_raw
    gross_etf_tv = s * gross_etf_raw
    gross_stk_tv = s * gross_stk_raw
    gross_tot_tv = s * gross_tot_raw
    short_stk_tv = s * short_stk_raw
    excess_margin_tv = max(net_tv - 1.0, 0.0)
    gross_excess_tv = max(gross_tot_tv - 1.0, 0.0)

    c25 = 0.5 * rt_bps_base * 1e-4
    c50 = 0.5 * rt_bps_stress * 1e-4
    dgs2 = max(0.0, float(dgs2_rate_ann))
    daily_borrow = borrow_ann_short_stk / 252.0
    daily_fund = (dgs2 + debit_spread_ann) / 252.0

    # RAW reconciliation
    pnl_raw_gross = float(r0_t)
    pnl_raw_25 = pnl_raw_gross - c25 * float(to1_raw_t)
    pnl_raw_50 = pnl_raw_gross - c50 * float(to1_raw_t)
    drag_raw_brw = short_stk_raw * daily_borrow
    pnl_raw_25_brw = pnl_raw_25 - drag_raw_brw
    drag_raw_fund = excess_margin_raw * daily_fund
    pnl_raw_net_exc = pnl_raw_25_brw - drag_raw_fund

    # TV10 reconciliation (always using r25's scale_t + exact |Delta(s_t * w_t)| turnover)
    pnl_tv_gross = s * pnl_raw_gross
    pnl_tv_25 = pnl_tv_gross - c25 * float(to1_tv10_t)
    pnl_tv_50 = pnl_tv_gross - c50 * float(to1_tv10_t)
    drag_tv_brw = short_stk_tv * daily_borrow
    pnl_tv_25_brw = pnl_tv_25 - drag_tv_brw
    drag_tv_fund = excess_margin_tv * daily_fund
    pnl_tv_net_exc = pnl_tv_25_brw - drag_tv_fund

    prime = reconcile_prime_pnl(
        w_etf_tv10=s * w_etf_t,
        w_stk_tv10=s * w_stk_t,
        pnl_tv10_net_25bps=pnl_tv_25,
        dgs2_rate_ann=dgs2,
        borrow_ann_short_stk=borrow_ann_short_stk,
        debit_spread_ann=debit_spread_ann,
        short_rebate_haircut_ann=short_rebate_haircut_ann,
    )

    return {
        "tv10_scale_t": s,
        "net_exposure_raw": net_raw,
        "net_exposure_tv10": net_tv,
        "gross_etf_raw": gross_etf_raw,
        "gross_stk_raw": gross_stk_raw,
        "gross_total_raw": gross_tot_raw,
        "short_stk_raw": short_stk_raw,
        "excess_margin_raw": excess_margin_raw,
        "gross_excess_over_1_raw": gross_excess_raw,
        "gross_etf_tv10": gross_etf_tv,
        "gross_stk_tv10": gross_stk_tv,
        "gross_total_tv10": gross_tot_tv,
        "short_stk_tv10": short_stk_tv,
        "excess_margin_tv10": excess_margin_tv,
        "gross_excess_over_1_tv10": gross_excess_tv,
        "turnover_1w_raw": float(to1_raw_t),
        "turnover_1w_tv10": float(to1_tv10_t),
        "dgs2_rate_ann": dgs2,
        "pnl_raw_gross": pnl_raw_gross,
        "pnl_raw_net_25bps": pnl_raw_25,
        "pnl_raw_net_50bps": pnl_raw_50,
        "drag_raw_borrow100_short_stk": drag_raw_brw,
        "pnl_raw_net_25bps_minus_borrow100": pnl_raw_25_brw,
        "drag_raw_excess_funding_dgs2_p50": drag_raw_fund,
        "pnl_raw_net_excess_over_dgs2": pnl_raw_net_exc,
        "pnl_tv10_gross": pnl_tv_gross,
        "pnl_tv10_net_25bps": pnl_tv_25,
        "pnl_tv10_net_50bps": pnl_tv_50,
        "drag_tv10_borrow100_short_stk": drag_tv_brw,
        "pnl_tv10_net_25bps_minus_borrow100": pnl_tv_25_brw,
        "drag_tv10_excess_funding_dgs2_p50": drag_tv_fund,
        "pnl_tv10_net_excess_over_dgs2": pnl_tv_net_exc,
        **prime,
    }


def _check_no_duplicate(
    path: Path, existing_dates: set[str], existing_tks: set[str], row: dict[str, Any]
) -> None:
    d = str(row["as_of_date"])
    tk = str(row["t_k_utc"])
    if d in existing_dates:
        raise FileExistsError(f"Refusing to overwrite existing as_of_date={d!r} in {path}")
    if tk in existing_tks:
        raise FileExistsError(f"Refusing to overwrite existing t_k_utc={tk!r} in {path}")


def append_jsonl_row(path: Path, row: dict[str, Any]) -> None:
    """Append one row to JSONL strictly refusing duplicate ``as_of_date`` or ``t_k_utc``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    existing_dates: set[str] = set()
    existing_tks: set[str] = set()
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            s = line.strip()
            if not s:
                continue
            obj = json.loads(s)
            existing_dates.add(str(obj.get("as_of_date", "")))
            existing_tks.add(str(obj.get("t_k_utc", "")))
    _check_no_duplicate(path, existing_dates, existing_tks, row)
    payload = json.dumps(row, sort_keys=True, allow_nan=False)
    with path.open("a", encoding="utf-8") as fh:
        fh.write(payload + "\n")


def _align_old_table_to_schema(old_tbl: pa.Table, schema: pa.Schema) -> pa.Table:
    """Additive schema evolution: append nulls for new columns without altering old values."""
    cols: list[pa.Array[Any] | pa.ChunkedArray[Any]] = []
    n_rows = old_tbl.num_rows
    for field in schema:
        if field.name in old_tbl.column_names:
            cols.append(old_tbl[field.name].cast(field.type))
        else:
            cols.append(pa.nulls(n_rows, type=field.type))
    return pa.table(cols, schema=schema)


def append_parquet_row(
    path: Path, row: dict[str, Any], schema: pa.Schema = DAILY_LOG_SCHEMA
) -> None:
    """Append one row to Parquet atomically, refusing duplicate ``as_of_date`` or ``t_k_utc``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    new_data = {field.name: [row.get(field.name)] for field in schema}
    new_tbl = pa.table(new_data, schema=schema)
    if path.exists():
        old_tbl = pq.read_table(path)
        existing_dates = {str(v) for v in old_tbl["as_of_date"].to_pylist()}
        existing_tks = {str(v) for v in old_tbl["t_k_utc"].to_pylist()}
        _check_no_duplicate(path, existing_dates, existing_tks, row)
        merged = pa.concat_tables([_align_old_table_to_schema(old_tbl, schema), new_tbl])
    else:
        merged = new_tbl
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    try:
        pq.write_table(merged, tmp_name)
        os.replace(tmp_name, path)
    except Exception:
        if Path(tmp_name).exists():
            Path(tmp_name).unlink()
        raise


def _load_dgs2_with_obs_date(
    as_of_date: str,
    *,
    parquet_path: Path = MACRO_PARQUET,
    live_dir: Path = DEFAULT_LIVE_DIR,
) -> tuple[float, str]:
    """Read strictly causal ``T+1`` ALFRED ``DGS2`` annual decimal rate + exact ``obs_date``."""
    alf_overlay = live_dir / "alfred_2027.parquet"
    if alf_overlay.exists():
        ot = pq.read_table(
            alf_overlay,
            columns=["series_id", "obs_date", "value", "vintage_date"],
            filters=[("series_id", "==", "DGS2"), ("obs_date", "<", as_of_date)],
        )
        if ot.num_rows > 0:
            rows_o = sorted(
                zip(
                    [str(x) for x in ot["obs_date"].to_pylist()],
                    [str(x) for x in ot["vintage_date"].to_pylist()],
                    ot["value"].to_pylist(),
                    strict=True,
                ),
                key=lambda p: (p[0], p[1]),
            )
            valid_o = [
                (od, float(v)) for od, _vd, v in rows_o if v is not None and np.isfinite(float(v))
            ]
            if valid_o:
                od, val = valid_o[-1]
                return max(0.0, val / 100.0), od

    tbl = pq.read_table(
        parquet_path,
        columns=["date", "alfred_dgs2"],
        filters=[("symbol", "==", "SPY"), ("date", "<=", as_of_date)],
    )
    pairs = sorted(
        zip(
            [str(x) for x in tbl["date"].to_pylist()],
            tbl["alfred_dgs2"].to_pylist(),
            strict=True,
        ),
        key=lambda p: p[0],
    )
    last_val = 0.0
    last_obs_date = ""
    for d_s, v in pairs:
        if v is not None and np.isfinite(float(v)):
            fv = max(0.0, float(v) / 100.0)
            if not last_obs_date or abs(fv - last_val) > 1e-12:
                # Under T+1 lag, parquet bar date d_s reflects prior trading day's DGS2 obs.
                last_obs_date = d_s
            last_val = fv
    # Cross-check exact raw CSV obs_date when available in local cache (read-only)
    csv_path = V6_DATA_DIR / "cache" / "alfred" / "DGS2_2010_2026.csv"
    if csv_path.exists():
        raw_obs: list[tuple[str, float]] = []
        for ln in csv_path.read_text(encoding="utf-8").splitlines()[1:]:
            parts = ln.split(",")
            if len(parts) >= 2 and parts[0] < as_of_date and parts[1].strip() not in ("", "."):
                raw_obs.append((parts[0].strip(), float(parts[1].strip())))
        if raw_obs:
            return max(0.0, raw_obs[-1][1] / 100.0), raw_obs[-1][0]
    return last_val, last_obs_date


def _extend_universe_with_live_overlay(
    univ: V61Universe,
    *,
    live_dir: Path,
    max_date: str | None = None,
) -> tuple[V61Universe, int]:
    """Extend ``V61Universe`` in memory with strictly newer ``2027+`` Yahoo overlay bars.

    Keeps frozen 2010-2026 lakes untouched and holds last known weights flat on extended days
    until a future full live-signal lake refresh runs.
    """
    etf_ov = live_dir / "yahoo_etfs_2027.parquet"
    dbo_ov = live_dir / "yahoo_dbo_2027.parquet"
    stk_ov = live_dir / "yahoo_equities_2027.parquet"
    if not etf_ov.exists():
        return univ, 0

    sealed_dates = [str(d) for d in univ.dates]
    etf_syms_63 = [str(s) for s in univ.symbols[: univ.dbo_idx]]
    # Reconstruct pseudo price path strictly for merging new dates' close-to-close returns
    px_etf_63 = np.cumprod(1.0 + np.nan_to_num(univ.ret_etf[:, : univ.dbo_idx], nan=0.0), axis=0)
    merged_dates, _, n_added = merge_yahoo_bars_with_sealed(
        sealed_dates, etf_syms_63, px_etf_63, etf_ov, max_date=max_date
    )
    if n_added == 0:
        return univ, 0

    new_dates = merged_dates[len(sealed_dates) :]
    d_to_i = {d: i for i, d in enumerate(new_dates)}

    def _compute_overlay_rets(
        ov_path: Path, syms: list[str], base_last_close: dict[str, float]
    ) -> FloatArray:
        mat = np.zeros((n_added, len(syms)), dtype=np.float64)
        if not ov_path.exists():
            return mat
        tbl = pq.read_table(ov_path, columns=["date", "symbol", "adj_close"])
        by_sym: dict[str, list[tuple[str, float]]] = {}
        for d_r, s_r, v_r in zip(
            tbl["date"].to_pylist(),
            tbl["symbol"].to_pylist(),
            tbl["adj_close"].to_pylist(),
            strict=True,
        ):
            ds = str(d_r)
            if ds <= sealed_dates[-1] or (max_date is not None and ds > max_date):
                continue
            if v_r is not None and np.isfinite(float(v_r)) and float(v_r) > 0.0:
                by_sym.setdefault(str(s_r), []).append((ds, float(v_r)))
        for j, sym in enumerate(syms):
            prev_c = base_last_close.get(sym)
            for ds, cur_c in sorted(by_sym.get(sym, [])):
                ti = d_to_i.get(ds)
                if ti is not None and prev_c is not None and prev_c > 0.0:
                    mat[ti, j] = (cur_c / prev_c) - 1.0
                prev_c = cur_c
        return mat

    # Base last close on sealed_dates[-1] (strictly read-only)
    m_last = pq.read_table(
        MACRO_PARQUET,
        columns=["symbol", "adj_close_t"],
        filters=[("date", "==", sealed_dates[-1])],
    )
    etf_last = {
        str(s): float(v)
        for s, v in zip(
            m_last["symbol"].to_pylist(), m_last["adj_close_t"].to_pylist(), strict=True
        )
        if v is not None
    }
    e_last = pq.read_table(
        EQUITIES_PARQUET,
        columns=["ticker", "adj_close_t"],
        filters=[("date", "==", sealed_dates[-1])],
    )
    stk_last = {
        str(s): float(v)
        for s, v in zip(
            e_last["ticker"].to_pylist(), e_last["adj_close_t"].to_pylist(), strict=True
        )
        if v is not None
    }
    dbo_cache = V6_DATA_DIR / "cache" / "yahoo_dbo.json"
    if dbo_cache.exists():
        dc = json.loads(dbo_cache.read_text(encoding="utf-8"))
        etf_last["DBO"] = float(dc["adj_close"][-1])

    r_etf_new_63 = _compute_overlay_rets(etf_ov, etf_syms_63, etf_last)
    r_dbo_new = _compute_overlay_rets(dbo_ov, ["DBO"], etf_last)
    r_etf_new = np.hstack([r_etf_new_63, r_dbo_new])
    r_stk_new = _compute_overlay_rets(stk_ov, [str(t) for t in univ.tickers], stk_last)

    def _pad_last_row(arr: FloatArray) -> FloatArray:
        return np.vstack([arr, np.repeat(arr[-1:], n_added, axis=0)])

    ext_w_etf = {k: _pad_last_row(v) for k, v in univ.w_etf.items()}
    ext_w_stk = {k: (_pad_last_row(v) if v is not None else None) for k, v in univ.w_stk.items()}
    ext_inv = np.vstack([univ.is_inv_etf, np.repeat(univ.is_inv_etf[-1:], n_added, axis=0)])
    ext_beta_e = _pad_last_row(univ.beta_spy_etf)
    ext_beta_s = _pad_last_row(univ.beta_spy_stk)
    ext_aci = np.concatenate(
        [univ.aci_width_ratio_mkt, np.repeat(univ.aci_width_ratio_mkt[-1:], n_added)]
    )
    ext_e2_act = np.concatenate([univ.e2_etfs_active_mask, np.zeros(n_added, dtype=bool)])

    ext_univ = replace(
        univ,
        dates=np.asarray(merged_dates, dtype=str),
        ret_etf=np.vstack([univ.ret_etf, r_etf_new]),
        is_inv_etf=ext_inv,
        beta_spy_etf=ext_beta_e,
        ret_stk=np.vstack([univ.ret_stk, r_stk_new]),
        beta_spy_stk=ext_beta_s,
        aci_width_ratio_mkt=ext_aci,
        w_etf=ext_w_etf,
        w_stk=ext_w_stk,
        e2_etfs_active_mask=ext_e2_act,
    )
    return ext_univ, n_added


def _extract_engine_d_snapshot(
    as_of_date: str, parquet_path: Path = ACI_FULL_PARQUET
) -> dict[str, Any]:
    """Read latest strictly causal non-censored ``Engine D`` audit row ``<= as_of_date``."""
    tbl = pq.read_table(parquet_path, filters=[("date", "<=", as_of_date)])
    if tbl.num_rows == 0:
        raise RuntimeError(f"No Engine D rows found <= {as_of_date} in {parquet_path}")
    dates_l = [str(v) for v in tbl["date"].to_pylist()]
    latest_date = max(dates_l)
    rows = [
        {col: tbl[col][i].as_py() for col in tbl.column_names}
        for i, d in enumerate(dates_l)
        if d == latest_date
    ]
    spy_row = next((r for r in rows if str(r["symbol"]) == "SPY"), rows[0])
    mean_pred = float(np.mean([float(r["y_pred_t3"]) for r in rows if r["y_pred_t3"] is not None]))
    return {
        "engine_d_as_of_date": latest_date,
        "engine_d_n_symbols": len(rows),
        "engine_d_spy_pred_log_rv5": float(spy_row["y_pred_t3"]),
        "engine_d_spy_aci_low": float(spy_row["aci_low"]),
        "engine_d_spy_aci_high": float(spy_row["aci_high"]),
        "engine_d_spy_aci_width": float(spy_row["aci_width"]),
        "engine_d_mean_pred_log_rv5": mean_pred,
        "engine_d_aci_width_ratio_mkt": float(spy_row["aci_width_ratio_mkt"]),
    }


def extract_engine_d_live_forecast(
    as_of_date: str,
    *,
    audit_aci_width: float,
    macro_parquet_path: Path = MACRO_PARQUET,
) -> dict[str, Any]:
    """Compute strictly causal live ``SPY`` ``T4`` Huber-RLS forecast for ``as_of_date``.

    Uses only completed ``t - 1`` features up to ``as_of_date`` and updates RLS only on
    observations whose 5-day label has already closed (``label_lag=5``). Returns
    ``ed_live_realized = None`` (right-censored until ``t + 5`` closes).
    """
    cols = [
        "date",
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
        "log_rv_next_5d",
    ]
    tbl = pq.read_table(
        macro_parquet_path,
        columns=cols,
        filters=[("symbol", "==", "SPY"), ("date", "<=", as_of_date)],
    )
    if tbl.num_rows < 100:
        raise RuntimeError(f"Insufficient SPY rows <= {as_of_date} for live Engine D forecast")
    raw_dates = [str(d) for d in tbl["date"].to_pylist()]
    order = np.argsort(np.asarray(raw_dates, dtype=object))
    dates = [raw_dates[int(i)] for i in order]

    def _c(name: str) -> FloatArray:
        arr = np.asarray(
            [np.nan if v is None else float(v) for v in tbl[name].to_pylist()], dtype=np.float64
        )
        return arr[order]

    log_rv_1d = _c("log_rv_1d")
    log_rv_5d = _c("log_rv_5d")
    log_rv_22d = _c("log_rv_22d")
    gk_var = np.nan_to_num(_c("gk_var"), nan=1e-4)
    park_var = np.nan_to_num(_c("parkinson_var"), nan=1e-4)
    ds5 = np.nan_to_num(_c("downside_semivar_5d"), nan=1e-4)
    ds22 = np.nan_to_num(_c("downside_semivar_22d"), nan=1e-4)
    jump5 = np.nan_to_num(_c("jump_proxy_5d"), nan=0.0)
    neg_r = np.minimum(np.nan_to_num(_c("downside_r"), nan=0.0), 0.0)
    vol_shock = np.nan_to_num(_c("vol_shock_20d"), nan=1.0)
    rv5_rv22 = np.nan_to_num(_c("rv5_rv22_ratio"), nan=1.0)
    vix = np.nan_to_num(_c("vix_level"), nan=20.0)
    vix_sl = np.nan_to_num(_c("vix_term_slope"), nan=1.0)
    vvix = np.nan_to_num(_c("vvix_level"), nan=90.0)
    ovx = np.nan_to_num(_c("ovx_level"), nan=35.0)
    y_all = _c("log_rv_next_5d")

    w_r = _power_law_weights(ROUGH_WINDOW, 1.4)
    w_m = _power_law_weights(ROUGH_WINDOW, 0.8)
    gk_lv = 0.5 * np.log(np.maximum(gk_var * 252.0, 1e-4))
    pk_lv = 0.5 * np.log(np.maximum(park_var * 252.0, 1e-4))
    x_mat = np.column_stack(
        [
            np.nan_to_num(log_rv_1d, nan=-2.0),
            np.nan_to_num(log_rv_5d, nan=-2.0),
            np.nan_to_num(log_rv_22d, nan=-2.0),
            _causal_weighted_lag_avg(gk_lv, w_r),
            _causal_weighted_lag_avg(gk_lv, w_m),
            _causal_weighted_lag_avg(pk_lv, w_r),
            _causal_rolling_mean(gk_lv, 5),
            _causal_rolling_mean(gk_lv, 22),
            0.5 * np.log(np.maximum(ds5, 1e-6)),
            0.5 * np.log(np.maximum(ds22, 1e-6)),
            np.log(np.maximum(jump5 * 252.0, 1e-5)),
            neg_r,
            vol_shock,
            rv5_rv22,
            np.log(np.maximum(vix, 5.0)),
            vix_sl,
            np.log(np.maximum(vvix, 20.0)),
            np.log(np.maximum(ovx, 5.0)),
        ]
    )

    dev_cut = (DEV_END_DATE - timedelta(days=7)).isoformat()
    tr_mask = np.asarray([d <= dev_cut for d in dates], dtype=bool) & np.isfinite(y_all)
    tr_idx = np.flatnonzero(tr_mask)
    ev_idx = np.flatnonzero(np.asarray([d > dev_cut for d in dates], dtype=bool))
    if tr_idx.size < 80 or ev_idx.size == 0:
        raise RuntimeError("Insufficient DEV/eval rows for live Engine D forecast")

    sc, th0, p0 = _fit_ridge_prior(x_mat[tr_idx], y_all[tr_idx], alpha=150.0)
    resid = y_all[tr_idx] - (
        np.hstack([np.ones((tr_idx.size, 1), dtype=np.float64), sc.transform(x_mat[tr_idx])]) @ th0
    )
    init_sig = float(max(0.05, np.median(np.abs(resid)) * 1.4826))
    x_ev_aug = np.hstack([np.ones((ev_idx.size, 1), dtype=np.float64), sc.transform(x_mat[ev_idx])])
    ev_dates = [dates[int(i)] for i in ev_idx]
    preds = online_rls_predict_update(
        x_ev_aug,
        y_all[ev_idx],
        ev_dates,
        theta0=th0,
        p0=p0,
        lam=0.992,
        label_lag=LABEL_LAG_TRADING_DAYS,
        max_p_diag=0.25,
        huber_k=3.0,
        init_sigma=init_sig,
    )
    pred_last = float(preds[-1])
    half_w = 0.5 * float(max(audit_aci_width, 0.0))
    if not math.isfinite(pred_last):
        raise RuntimeError(f"Non-finite live Engine D prediction for {dates[-1]}")
    return {
        "ed_live_as_of_date": dates[-1],
        "ed_live_pred_log_rv5": pred_last,
        "ed_live_aci_lo": pred_last - half_w,
        "ed_live_aci_hi": pred_last + half_w,
        "ed_live_aci_width": 2.0 * half_w,
        "ed_live_realized": None,
    }


def _extract_engine_c_snapshot(
    as_of_d: date,
    *,
    fit_imm_kalman: bool = True,
    parquet_path: Path = PW_PARQUET_PATH,
    edges_path: Path = SPILLOVER_EDGES_PATH,
) -> tuple[dict[str, Any], pa.Table]:
    """Compute true Tuesday ``T_k`` vintage info and live ``T4`` IMM Kalman forecast."""
    last_pub_d = portwatch_last_published_obs_date(as_of_d)
    pub_age_days = int((as_of_d - last_pub_d).days)
    if not (2 <= pub_age_days <= 8):
        raise ValueError(
            f"Expected PortWatch Tuesday age in [2, 8], got {pub_age_days} for {as_of_d}"
        )

    panel = _load_portwatch_panel(split="STITCHED_OOF_2010_2026", parquet_path=parquet_path)
    n_cp = len(panel.chokepoint_ids)
    n_ports = len(panel.port_ids)
    dates_arr = np.asarray(panel.dates, dtype=object)

    eligible_idx = np.flatnonzero(dates_arr <= as_of_d)
    if eligible_idx.size == 0:
        raise RuntimeError(f"No PortWatch panel dates <= {as_of_d}")
    eval_t = int(eligible_idx[-1])
    eval_d = panel.dates[eval_t]

    latest_obs_d = panel.dates[-1]
    targets = _compute_7d_targets(
        panel.log1p_vol[:n_cp], panel.dates, observed_through=latest_obs_d
    )
    realized_vec = targets[:, eval_t]
    fin_real = realized_vec[np.isfinite(realized_vec)]
    realized_mean: float | None = float(np.mean(fin_real)) if fin_real.size > 0 else None

    if fit_imm_kalman:
        links_by_cp, _ = _load_spillover_links(panel, edges_path=edges_path)
        train_end = eval_d - timedelta(days=PW_HORIZON_DAYS)
        tr_mask = (dates_arr >= date(2019, 1, 1)) & (dates_arr <= train_end)
        ev_mask = np.zeros(len(panel.dates), dtype=bool)
        ev_mask[eval_t] = True
        fold_out = _fit_predict_fold_all_tiers(
            panel, links_by_cp, targets, tr_mask, ev_mask, lgb_blend_weight=0.10
        )
        pred_t4_vec = np.asarray(fold_out["T4"][:, eval_t], dtype=np.float64)
        pred_b0_vec = np.asarray(fold_out["B0"][:, eval_t], dtype=np.float64)
        imm_p_disr = float(fold_out["mean_imm_p_disr"])
        fin_t4 = pred_t4_vec[np.isfinite(pred_t4_vec)]
        fin_b0 = pred_b0_vec[np.isfinite(pred_b0_vec)]
        mean_t4: float | None = float(np.mean(fin_t4)) if fin_t4.size > 0 else None
        mean_b0: float | None = float(np.mean(fin_b0)) if fin_b0.size > 0 else None
        fitted = True
    else:
        pred_t4_vec = np.full(n_cp, np.nan, dtype=np.float64)
        pred_b0_vec = np.full(n_cp, np.nan, dtype=np.float64)
        imm_p_disr = float("nan")
        mean_t4 = None
        mean_b0 = None
        fitted = False

    snap_tbl = pa.table(
        {
            "as_of_date": pa.array([as_of_d.isoformat()] * n_cp, type=pa.string()),
            "panel_eval_date": pa.array([eval_d.isoformat()] * n_cp, type=pa.string()),
            "last_pub_tuesday_obs_date": pa.array(
                [last_pub_d.isoformat()] * n_cp, type=pa.string()
            ),
            "pub_age_days": pa.array([pub_age_days] * n_cp, type=pa.int64()),
            "chokepoint_id": pa.array([str(x) for x in panel.chokepoint_ids], type=pa.string()),
            "pred_t4_log1p": pa.array(pred_t4_vec, type=pa.float64()),
            "pred_b0_log1p": pa.array(pred_b0_vec, type=pa.float64()),
            "realized_7d_log1p": pa.array(realized_vec, type=pa.float64()),
        }
    )
    summary = {
        "engine_c_last_pub_tuesday_obs_date": last_pub_d.isoformat(),
        "engine_c_pub_age_days": pub_age_days,
        "engine_c_n_chokepoints": int(n_cp),
        "engine_c_n_ports": int(n_ports),
        "engine_c_forecast_fitted": fitted,
        "engine_c_mean_pred_t4_log1p": mean_t4,
        "engine_c_mean_pred_b0_log1p": mean_b0,
        "engine_c_mean_imm_p_disr": float(imm_p_disr) if np.isfinite(imm_p_disr) else None,
        "engine_c_realized_7d_log1p_if_released": realized_mean,
    }
    return summary, snap_tbl


def _verify_frozen_spec() -> tuple[Any, str]:
    win_spec = next(s for s in default_v61_ablation_specs() if s.name == EXPECTED_ARCH)
    payload = {
        "engine": "ENGINE_A_PORTFOLIO",
        "version": "v6.1_titan_surgical",
        "winning_architecture": win_spec.name,
        "winning_spec": win_spec.to_dict(),
        "cov_estimator": COV_ESTIMATOR_LABEL,
        "qp_solver": QP_SOLVER_LABEL,
    }
    h = compute_hypothesis_hash(payload)
    if h != EXPECTED_HYPOTHESIS_HASH:
        raise RuntimeError(
            f"Frozen hypothesis_hash mismatch: got {h}, expected {EXPECTED_HYPOTHESIS_HASH}"
        )
    return win_spec, h


def _write_exclusive_parquet(path: Path, table: pa.Table) -> None:
    """Write a snapshot parquet refusing to overwrite an existing file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite existing snapshot {path}")
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    try:
        pq.write_table(table, tmp_name)
        os.replace(tmp_name, path)
    except Exception:
        if Path(tmp_name).exists():
            Path(tmp_name).unlink()
        raise


def _date_already_logged(as_of_str: str, jsonl_path: Path, parquet_path: Path) -> bool:
    if jsonl_path.exists():
        for ln in jsonl_path.read_text(encoding="utf-8").splitlines():
            if ln.strip() and str(json.loads(ln).get("as_of_date")) == as_of_str:
                return True
    if parquet_path.exists():
        old_dates = {
            str(v)
            for v in pq.read_table(parquet_path, columns=["as_of_date"])["as_of_date"].to_pylist()
        }
        if as_of_str in old_dates:
            return True
    return False


def run_daily_log(
    *,
    as_of_date_arg: str | None = None,
    out_dir: Path = DEFAULT_OUT_DIR,
    live_dir: Path = DEFAULT_LIVE_DIR,
    fit_engine_c_imm: bool = True,
    skip_if_holiday: bool = False,
    skip_if_already_logged: bool = False,
) -> dict[str, Any] | None:
    """Execute one strictly read-only, append-only prospective shadow log step."""
    win_spec, hyp_hash = _verify_frozen_spec()
    verify_sealed_parquet_hashes()

    target_check = (
        date.fromisoformat(as_of_date_arg) if as_of_date_arg else datetime.now(UTC).date()
    )
    if skip_if_holiday and is_us_market_holiday(target_check):
        print(f"[SKIPPED_HOLIDAY] {target_check.isoformat()} is a US market holiday/weekend.")
        return None

    t_k_utc = datetime.now(UTC).isoformat()

    univ_base = load_v61_universe(split="STITCHED_OOF_2010_2026", aci_parquet_path=ACI_FULL_PARQUET)
    univ, n_overlay_added = _extend_universe_with_live_overlay(
        univ_base, live_dir=live_dir, max_date=as_of_date_arg
    )
    if as_of_date_arg is None:
        idx_t = int(univ.dates.size - 1)
    else:
        date.fromisoformat(as_of_date_arg)
        elig = np.flatnonzero(univ.dates <= as_of_date_arg)
        if elig.size == 0:
            raise ValueError(f"No market dates <= {as_of_date_arg}")
        idx_t = int(elig[-1])
    as_of_str = str(univ.dates[idx_t])
    as_of_d = date.fromisoformat(as_of_str)
    split_tag = compute_split_tag(as_of_str)

    jsonl_path = out_dir / "daily_log.jsonl"
    parquet_path = out_dir / "daily_log.parquet"
    weights_path = out_dir / "weights" / f"weights_{as_of_str}.parquet"
    ec_path = out_dir / "engine_c" / f"engine_c_{as_of_str}.parquet"

    if _date_already_logged(as_of_str, jsonl_path, parquet_path):
        if skip_if_already_logged:
            print(f"[SKIPPED_ALREADY_LOGGED] as_of_date={as_of_str} already present (append-only).")
            return None
        raise FileExistsError(
            f"Refusing to overwrite existing as_of_date={as_of_str!r} in {jsonl_path}"
        )
    if weights_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing weights snapshot {weights_path}")
    if ec_path.exists():
        raise FileExistsError(f"Refusing to overwrite existing Engine C snapshot {ec_path}")

    # Run frozen V61_TITAN_FULL strictly read-only (delist_draws=1 keeps it fast; 0 effect on w/r)
    res = run_v61_portfolio_spec(univ, win_spec, n_trials_cum=30, delist_draws=1)
    w_etf: FloatArray = res["_w_etf"]
    w_stk: FloatArray = res["_w_stk"]
    r0: FloatArray = res["_returns_0"]
    r25: FloatArray = res["_returns_25"]

    # Reuse r25's causal tv10_scales strictly (NEVER recompute from r50!)
    _, tv10_scales = apply_causal_target_vol(r25, target_vol=0.10)
    to1_raw = compute_raw_turnover_1w(w_etf, w_stk)
    to1_tv10 = compute_tv10_turnover_1w(w_etf, w_stk, tv10_scales)
    dgs2_ann, dgs2_obs_date = _load_dgs2_with_obs_date(as_of_str, live_dir=live_dir)

    pnl_info = reconcile_daily_pnl(
        w_etf_t=w_etf[idx_t],
        w_stk_t=w_stk[idx_t],
        r0_t=float(r0[idx_t]),
        to1_raw_t=float(to1_raw[idx_t]),
        to1_tv10_t=float(to1_tv10[idx_t]),
        scale_t=float(tv10_scales[idx_t]),
        dgs2_rate_ann=dgs2_ann,
    )

    s_t = float(tv10_scales[idx_t])
    w_etf_t_raw = w_etf[idx_t]
    w_stk_t_raw = w_stk[idx_t]
    w_tbl = pa.table(
        {
            "as_of_date": pa.array(
                [as_of_str] * (univ.symbols.size + univ.tickers.size), type=pa.string()
            ),
            "asset_kind": pa.array(
                ["ETF"] * univ.symbols.size + ["STOCK"] * univ.tickers.size, type=pa.string()
            ),
            "symbol": pa.array(
                [str(s) for s in univ.symbols] + [str(s) for s in univ.tickers], type=pa.string()
            ),
            "w_raw": pa.array(np.concatenate([w_etf_t_raw, w_stk_t_raw]), type=pa.float64()),
            "w_tv10": pa.array(s_t * np.concatenate([w_etf_t_raw, w_stk_t_raw]), type=pa.float64()),
            "tv10_scale_t": pa.array(
                [s_t] * (univ.symbols.size + univ.tickers.size), type=pa.float64()
            ),
        }
    )

    ec_summary, ec_tbl = _extract_engine_c_snapshot(as_of_d, fit_imm_kalman=fit_engine_c_imm)
    ed_summary = _extract_engine_d_snapshot(as_of_str)
    ed_live = extract_engine_d_live_forecast(
        as_of_str, audit_aci_width=float(ed_summary["engine_d_spy_aci_width"])
    )

    row: dict[str, Any] = {
        "as_of_date": as_of_str,
        "t_k_utc": t_k_utc,
        "split_tag": split_tag,
        "architecture": EXPECTED_ARCH,
        "hypothesis_hash": hyp_hash,
        "tv10_scale_source": "r25_trailing_63d_lag1",
        **pnl_info,
        "dgs2_obs_date": dgs2_obs_date,
        **ec_summary,
        **ed_summary,
        **ed_live,
        "live_overlay_dates_added": int(n_overlay_added),
        "weights_snapshot_path": str(weights_path),
        "engine_c_snapshot_path": str(ec_path),
    }

    _write_exclusive_parquet(weights_path, w_tbl)
    _write_exclusive_parquet(ec_path, ec_tbl)
    append_jsonl_row(jsonl_path, row)
    append_parquet_row(parquet_path, row)
    return row


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Append-only daily prospective logger for Neton v6.1 TITAN SURGICAL."
    )
    parser.add_argument(
        "--as-of-date",
        default=None,
        help="Optional ISO date YYYY-MM-DD (defaults to latest available market bar date).",
    )
    parser.add_argument(
        "--out-dir",
        type=Path,
        default=DEFAULT_OUT_DIR,
        help=f"Output directory (default: {DEFAULT_OUT_DIR}).",
    )
    parser.add_argument(
        "--live-dir",
        type=Path,
        default=DEFAULT_LIVE_DIR,
        help=f"Additive live-bars overlay directory (default: {DEFAULT_LIVE_DIR}).",
    )
    parser.add_argument(
        "--skip-engine-c-fit",
        action="store_true",
        help="Skip live IMM Kalman fit (still logs Tuesday vintage date & age).",
    )
    parser.add_argument(
        "--skip-if-holiday",
        action="store_true",
        help="Exit 0 gracefully on US market holidays or weekends.",
    )
    parser.add_argument(
        "--skip-if-already-logged",
        action="store_true",
        help="Exit 0 gracefully if latest as_of_date is already logged (append-only).",
    )
    args = parser.parse_args()

    row = run_daily_log(
        as_of_date_arg=args.as_of_date,
        out_dir=args.out_dir,
        live_dir=args.live_dir,
        fit_engine_c_imm=not args.skip_engine_c_fit,
        skip_if_holiday=args.skip_if_holiday,
        skip_if_already_logged=args.skip_if_already_logged,
    )
    if row is None:
        return
    print(
        f"[{row['split_tag']}] as_of_date={row['as_of_date']} t_k_utc={row['t_k_utc']} "
        f"arch={row['architecture']} hash={row['hypothesis_hash']} | "
        f"net_raw={row['net_exposure_raw']:+.4f} net_tv10={row['net_exposure_tv10']:+.4f} "
        f"gross_tv10={row['gross_total_tv10']:.4f} L={row['long_notional_tv10']:.4f} "
        f"S={row['short_notional_tv10']:.4f} dgs2={row['dgs2_rate_ann']:.4f} "
        f"(obs={row['dgs2_obs_date']}) "
        f"pnl_tv10_25={row['pnl_tv10_net_25bps']:+.6f} "
        f"pnl_tv10_prime={row['pnl_tv10_net_realistic_prime']:+.6f} | "
        f"EC_pub={row['engine_c_last_pub_tuesday_obs_date']} (age={row['engine_c_pub_age_days']}d) "
        f"ED_asof={row['engine_d_as_of_date']} "
        f"ED_live={row['ed_live_as_of_date']}:{row['ed_live_pred_log_rv5']:.4f} "
        f"aci=[{row['ed_live_aci_lo']:.4f},{row['ed_live_aci_hi']:.4f}] "
        f"realized={row['ed_live_realized']}"
    )


if __name__ == "__main__":
    main()
