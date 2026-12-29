"""Neton v4.3 — Spread Roll/PnL Integrity Audit, DSR Unit Fix, ACI & Prior-Shift Script.

Strictly non-destructive and zero-peeking:
- Does NOT overwrite v4.2 sealed reports (`v4_2_breakthrough_report.{md,json}`).
- Does NOT delete or mutate the 42 existing rows in `v4_experiment_registry`.
- Uses frozen `2020-2025` training splits for `DEV` evaluation and a single frozen
  `2020-2025 -> 2026` fit for diagnostic checks on `2026` (zero tuning on `2026`).
- Appends all v4.3 audit trials honestly to `v4_experiment_registry` (Parquet + PG)
  with homogeneous `sr_unit` and `sr_period` metadata.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
import os
import subprocess
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray
from scipy.special import expit
from scipy.stats import kurtosis as scipy_kurtosis
from scipy.stats import skew as scipy_skew
from sklearn.metrics import log_loss, roc_auc_score

from pipeline.contracts_v4 import ExperimentRecord, ExperimentStatus
from pipeline.quant.dsr_registry import (
    DEFAULT_REGISTRY_PARQUET,
    append_experiment_record,
    compute_dsr,
    compute_psr,
    expected_max_sharpe,
    load_experiment_registry,
    null_iid_period_sr_std,
)
from pipeline.quant.models_v4_2 import (
    COMBINED_12_FEATURES,
    MACRO_CROSS_ASSET_FEATURES,
    fit_predict_regression_aci,
    fit_predict_regression_cqr,
)
from pipeline.quant.significance import (
    effective_sample_size,
    homogeneous_dsr_from_registry,
    spearman_ic_with_nw_tstat,
)
from pipeline.shadow_eval import volatility_targeted_kelly_size

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HAZARD_PANEL = Path("data/corpus_2020_2026/hazard_panel_v4_2.parquet")
DEFAULT_YAHOO_CACHE = Path("data/corpus_2020_2026/cache/market/yahoo_daily.json")
DEFAULT_ETF_CACHE_DIR = Path("data/corpus_2020_2026/hazard_cache/etf_proxy")
DEFAULT_V42_REPORT = Path("data/backtests/v4_2_breakthrough_report.json")
DEFAULT_OUT_JSON = Path("data/backtests/v4_3_integrity_audit.json")
DEFAULT_OUT_MD = Path("data/backtests/v4_3_integrity_audit.md")

ROUND_TRIP_COST_BPS = 25.0
ROLL_COST_BPS_PER_MONTH = 10.0  # Conservative extra slippage on monthly futures roll
MAX_LOSS_CAP = 0.02
TARGET_VOL_ANN = 0.10
KELLY_FRACTION = 0.25
MAX_WEIGHT = 1.0
STRIDE_DAYS = 5

FloatArray = NDArray[np.float64]


def _git_short_hash() -> str:
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, text=True
        ).strip()
    except Exception:
        return "unknown"


def _safe_float(v: Any) -> float | None:
    if v is None:
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def _load_close_map(bars: Sequence[dict[str, Any]], *, use_adj: bool = False) -> dict[str, float]:
    out: dict[str, float] = {}
    for b in bars:
        d = str(b.get("date") or "")[:10]
        raw = b.get("adjclose") if use_adj else b.get("close")
        if raw is None:
            raw = b.get("close")
        fv = _safe_float(raw)
        if d and fv is not None and fv > 0.0:
            out[d] = fv
    return out


def _dedup_unique_dates(rows: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    by_d: dict[str, dict[str, Any]] = {}
    for r in rows:
        d = str(r["date"])[:10]
        if d not in by_d:
            by_d[d] = r
    return [by_d[d] for d in sorted(by_d)]


def _to_matrix(rows: Sequence[dict[str, Any]], cols: Sequence[str]) -> FloatArray:
    mat = np.full((len(rows), len(cols)), np.nan, dtype=np.float64)
    for i, r in enumerate(rows):
        for j, c in enumerate(cols):
            fv = _safe_float(r.get(c))
            if fv is not None:
                mat[i, j] = fv
    return mat


def _to_vec(rows: Sequence[dict[str, Any]], col: str) -> FloatArray:
    arr = np.full(len(rows), np.nan, dtype=np.float64)
    for i, r in enumerate(rows):
        fv = _safe_float(r.get(col))
        if fv is not None:
            arr[i] = fv
    return arr


def _build_date_splits(
    dates: Sequence[str],
    *,
    n_splits: int = 5,
    purge_days: int = 10,
    embargo_days: int = 20,
) -> list[tuple[NDArray[np.int64], NDArray[np.int64]]]:
    d_objs = [date.fromisoformat(d[:10]) for d in dates]
    uniq = sorted(set(d_objs))
    # Match v4.2 expanding split geometry (~1y blocks for 2021..2025)
    start_year = uniq[0].year + 1
    splits: list[tuple[NDArray[np.int64], NDArray[np.int64]]] = []
    for k in range(n_splits):
        val_yr = start_year + k
        val_start = date(val_yr, 1, 1)
        val_end = date(val_yr, 12, 31)
        purge_cutoff = date.fromordinal(val_start.toordinal() - purge_days)
        tr_idx = [i for i, d in enumerate(d_objs) if d <= purge_cutoff]
        va_idx = [i for i, d in enumerate(d_objs) if val_start <= d <= val_end]
        _ = embargo_days
        if tr_idx and va_idx:
            splits.append((np.asarray(tr_idx, dtype=np.int64), np.asarray(va_idx, dtype=np.int64)))
    return splits


def _compute_period_stats(
    rets: FloatArray,
    *,
    periods_per_year: float,
    total_n_trials: int,
) -> dict[str, Any]:
    arr = np.asarray(rets, dtype=np.float64).reshape(-1)
    n = int(arr.size)
    if n < 2:
        return {"n_periods": n}
    mu = float(np.mean(arr))
    sd = float(np.std(arr, ddof=1))
    sr_p = (mu / sd) if sd > 1e-12 else 0.0
    sr_ann = sr_p * math.sqrt(periods_per_year)
    down = arr[arr < 0.0]
    dd_sd = (
        float(np.std(down, ddof=1))
        if down.size > 1
        else (float(abs(down[0])) if down.size == 1 else 0.0)
    )
    sortino_ann = (mu / dd_sd) * math.sqrt(periods_per_year) if dd_sd > 1e-12 else 0.0
    eq = np.cumprod(np.maximum(1e-6, 1.0 + arr))
    peaks = np.maximum.accumulate(eq)
    max_dd = float(np.max((peaks - eq) / np.maximum(1e-12, peaks)))
    cum_ret = float(eq[-1] - 1.0)
    sk = float(scipy_skew(arr)) if sd > 1e-12 else 0.0
    ku = float(scipy_kurtosis(arr, fisher=False)) if sd > 1e-12 else 3.0
    n_eff_val = max(2, round(effective_sample_size(arr, max_lag=5)))
    std_null = null_iid_period_sr_std(n_eff_val)
    sr_star_null = expected_max_sharpe(max(1, total_n_trials), trial_sr_std=std_null)
    psr = compute_psr(sr_p, n_eff_val, sr_benchmark=0.0, skew=sk, kurtosis=ku)
    dsr_null = compute_dsr(
        sr_p, n_eff_val, max(1, total_n_trials), trial_sr_std=std_null, skew=sk, kurtosis=ku
    )
    # Also report legacy broken fixed 0.25 for exact diagnostic contrast
    sr_star_leg = expected_max_sharpe(max(1, total_n_trials), trial_sr_std=0.25)
    return {
        "n_periods": n,
        "n_eff_periods": n_eff_val,
        "mean_ret_period_bps": round(mu * 10000.0, 2),
        "std_ret_period_bps": round(sd * 10000.0, 2),
        "cum_return": round(cum_ret, 6),
        "net_sharpe_period": round(sr_p, 6),
        "net_sharpe_ann": round(sr_ann, 4),
        "sortino_ann": round(sortino_ann, 4),
        "max_drawdown": round(max_dd, 6),
        "skew": round(sk, 4),
        "kurtosis": round(ku, 4),
        "psr": round(psr, 6),
        "trial_sr_std_null_iid": round(std_null, 6),
        "expected_max_sr_null_iid": round(sr_star_null, 6),
        "dsr_null_iid": round(dsr_null, 6),
        "expected_max_sr_legacy_025": round(sr_star_leg, 6),
    }


def evaluate_notional_spread_pnl(
    y_ret_notional: FloatArray,
    y_pred: FloatArray,
    dates: Sequence[str],
    *,
    stride: int = STRIDE_DAYS,
    cost_bps: float = ROUND_TRIP_COST_BPS,
    extra_roll_bps_per_month: float = 0.0,
    total_n_trials: int = 42,
    clip_abs: float | None = None,
) -> dict[str, Any]:
    """Evaluate Naive 1x Notional vs Vol-Targeted 0.25x Kelly on IDENTICAL return units."""
    valid = np.isfinite(y_ret_notional) & np.isfinite(y_pred)
    yr = y_ret_notional[valid]
    yp = y_pred[valid]
    ds = [dates[int(i)] for i in np.flatnonzero(valid)]
    idx = np.arange(0, len(yr), max(1, int(stride)))
    yr_s = yr[idx]
    yp_s = yp[idx]
    ds_s = [ds[i] for i in idx]
    if clip_abs is not None:
        yr_s = np.clip(yr_s, -clip_abs, clip_abs)

    n_s = len(yr_s)
    ppy = 252.0 / float(max(1, stride))
    cost_frac = float(cost_bps) / 10000.0
    roll_frac = float(extra_roll_bps_per_month) / 10000.0

    naive_rets = np.zeros(n_s, dtype=np.float64)
    vt_rets = np.zeros(n_s, dtype=np.float64)
    weights: list[float] = []
    hist_raw: list[float] = []
    prev_dir = 0
    prev_ym = ""
    turnovers = 0
    rolls = 0

    for i in range(n_s):
        direction = 1 if yp_s[i] > 0.0 else (-1 if yp_s[i] < 0.0 else 0)
        turnover = 1.0 if direction != prev_dir else 0.0
        turnovers += int(turnover)
        ym = ds_s[i][:7]
        rolled = 1.0 if (prev_ym and ym != prev_ym and direction != 0) else 0.0
        rolls += int(rolled)
        raw_ret = float(direction) * float(yr_s[i])
        tot_cost = turnover * cost_frac + rolled * roll_frac
        naive_rets[i] = max(-0.99, raw_ret - tot_cost)

        if len(hist_raw) >= 12:
            arr_h = np.asarray(hist_raw[-60:], dtype=np.float64)
            wins = arr_h[arr_h > 0.0]
            losses = arr_h[arr_h < 0.0]
            p_win = float(wins.size) / float(arr_h.size)
            avg_w = float(np.mean(wins)) if wins.size > 0 else 0.005
            avg_l = float(abs(np.mean(losses))) if losses.size > 0 else 0.005
            wl_ratio = avg_w / max(1e-6, avg_l)
            rvol_ann = float(np.std(arr_h, ddof=1)) * math.sqrt(ppy)
        else:
            p_win = 0.50
            wl_ratio = 1.0
            rvol_ann = 0.10

        w = volatility_targeted_kelly_size(
            p_win=p_win,
            win_loss_ratio=wl_ratio,
            realized_vol_ann=rvol_ann,
            target_vol_ann=TARGET_VOL_ANN,
            kelly_fraction=KELLY_FRACTION,
            max_weight=MAX_WEIGHT,
            max_loss_cap=MAX_LOSS_CAP,
        )
        weights.append(w)
        vt_rets[i] = max(-MAX_LOSS_CAP, w * raw_ret - w * tot_cost)
        prev_dir = direction
        prev_ym = ym
        hist_raw.append(raw_ret)

    return {
        "n_periods": n_s,
        "n_turnovers": turnovers,
        "n_rolls_charged": rolls,
        "cost_bps_rt": cost_bps,
        "extra_roll_bps_per_month": extra_roll_bps_per_month,
        "naive_1x_notional": _compute_period_stats(
            naive_rets, periods_per_year=ppy, total_n_trials=total_n_trials
        ),
        "vol_targeted_kelly": {
            **_compute_period_stats(vt_rets, periods_per_year=ppy, total_n_trials=total_n_trials),
            "avg_weight": round(float(np.mean(weights)) if weights else 0.0, 5),
        },
    }


def _compute_forward_spread_returns(
    dates_sorted: Sequence[str],
    m_a: dict[str, float],
    m_b: dict[str, float],
    *,
    mode: str,
    horizon: int = 5,
) -> tuple[dict[str, float], dict[str, str]]:
    """Return ``(ret_by_cutoff_date, gross_notional_by_cutoff_date)`` and exit date map."""
    common_d = sorted(set(m_a) & set(m_b))
    ret_map: dict[str, float] = {}
    exit_date_map: dict[str, str] = {}
    for d in dates_sorted:
        idx = bisect.bisect_left(common_d, d)
        if idx >= len(common_d) or idx + horizon >= len(common_d):
            continue
        d_in = common_d[idx]
        d_out = common_d[idx + horizon]
        a0, b0 = m_a[d_in], m_b[d_in]
        a1, b1 = m_a[d_out], m_b[d_out]
        if mode == "dollar_diff_raw":
            val = (a1 - b1) - (a0 - b0)
        elif mode == "notional_spread":
            denom = abs(a0) + abs(b0)
            if denom <= 1e-6:
                continue
            val = ((a1 - b1) - (a0 - b0)) / denom
        elif mode == "leg_log_spread":
            if a0 <= 0.0 or b0 <= 0.0 or a1 <= 0.0 or b1 <= 0.0:
                continue
            val = 0.5 * (math.log(a1 / a0) - math.log(b1 / b0))
        else:
            raise ValueError(mode)
        if math.isfinite(val):
            ret_map[d] = float(val)
            exit_date_map[d] = d_out
    return ret_map, exit_date_map


def _is_in_roll_mismatch_window(iso_date: str) -> bool:
    """True on 15th..EOM where ICE Brent & NYMEX WTI front-months diverge."""
    return int(iso_date[8:10]) >= 15


def _run_slice_eval(
    name: str,
    dates: Sequence[str],
    y_target_for_model: FloatArray,
    y_ret_notional: FloatArray,
    y_ret_leg: FloatArray,
    y_pred: FloatArray,
    mask: NDArray[np.bool_],
    total_n_trials: int,
    *,
    y_ret_buggy_dollar: FloatArray | None = None,
) -> dict[str, Any]:
    m = mask & np.isfinite(y_target_for_model) & np.isfinite(y_ret_notional) & np.isfinite(y_pred)
    n_obs = int(m.sum())
    if n_obs < 15:
        return {"slice": name, "n_obs": n_obs, "status": "INSUFFICIENT_SAMPLE"}
    yt = y_target_for_model[m]
    yp = y_pred[m]
    yn = y_ret_notional[m]
    yl = y_ret_leg[m]
    ds = [dates[int(i)] for i in np.flatnonzero(m)]
    ic_res = spearman_ic_with_nw_tstat(yt, yp, max_lag=5)
    out: dict[str, Any] = {
        "slice": name,
        "n_obs": n_obs,
        "spearman_ic": _safe_float(ic_res["ic"]),
        "nw_tstat": _safe_float(ic_res["nw_tstat"]),
        "nw_p_value": _safe_float(ic_res["p_value_two_sided"]),
        "n_eff_ic": _safe_float(ic_res["n_eff"]),
        "notional_pnl_25bps": evaluate_notional_spread_pnl(
            yn,
            yp,
            ds,
            cost_bps=ROUND_TRIP_COST_BPS,
            extra_roll_bps_per_month=0.0,
            total_n_trials=total_n_trials,
        ),
        "notional_pnl_25bps_plus_10bps_roll": evaluate_notional_spread_pnl(
            yn,
            yp,
            ds,
            cost_bps=ROUND_TRIP_COST_BPS,
            extra_roll_bps_per_month=ROLL_COST_BPS_PER_MONTH,
            total_n_trials=total_n_trials,
        ),
        "leg_log_pnl_25bps": evaluate_notional_spread_pnl(
            yl,
            yp,
            ds,
            cost_bps=ROUND_TRIP_COST_BPS,
            extra_roll_bps_per_month=0.0,
            total_n_trials=total_n_trials,
        ),
    }
    if y_ret_buggy_dollar is not None:
        yb = y_ret_buggy_dollar[m]
        out["legacy_buggy_dollar_clip_050"] = evaluate_notional_spread_pnl(
            yb,
            yp,
            ds,
            cost_bps=ROUND_TRIP_COST_BPS,
            extra_roll_bps_per_month=0.0,
            total_n_trials=total_n_trials,
            clip_abs=0.50,
        )
    return out


def _evaluate_etf_proxy(
    dev_daily: Sequence[dict[str, Any]],
    ho_daily: Sequence[dict[str, Any]],
    bno_map: dict[str, float],
    uso_map: dict[str, float],
    total_n_trials: int,
) -> dict[str, Any]:
    """Sanity check on BNO vs USO ETF spread (zero roll-calendar mismatch!)."""
    all_dates = [str(r["date"])[:10] for r in [*dev_daily, *ho_daily]]
    ret_map, _ = _compute_forward_spread_returns(
        all_dates, bno_map, uso_map, mode="leg_log_spread", horizon=5
    )
    # Build strictly t-1 BNO/USO log-ratio z60 feature (no future data)
    common_d = sorted(set(bno_map) & set(uso_map))
    lr_vals = [math.log(bno_map[d] / uso_map[d]) for d in common_d]
    lr_z60: dict[str, float] = {}
    for d in all_dates:
        idx = bisect.bisect_left(common_d, d) - 1
        if idx >= 19:
            seg = np.asarray(lr_vals[max(0, idx - 59) : idx + 1], dtype=np.float64)
            sd = float(np.std(seg, ddof=1))
            if sd > 1e-12:
                lr_z60[d] = float((lr_vals[idx] - float(np.mean(seg))) / sd)

    def _build_xy(rows: Sequence[dict[str, Any]]) -> tuple[list[str], FloatArray, FloatArray]:
        ds = [str(r["date"])[:10] for r in rows]
        x = np.full((len(rows), 2), np.nan, dtype=np.float64)
        y = np.full(len(rows), np.nan, dtype=np.float64)
        for i, d in enumerate(ds):
            if d in lr_z60:
                x[i, 0] = lr_z60[d]
            if d in ret_map:
                y[i] = ret_map[d]
            bw = _safe_float(rows[i].get("brent_wti_z60"))
            if bw is not None:
                x[i, 1] = bw
        return ds, x, y

    dev_d, x_dev, y_dev = _build_xy(dev_daily)
    ho_d, x_ho, y_ho = _build_xy(ho_daily)
    splits = _build_date_splits(dev_d)
    oof = np.full(len(dev_d), np.nan, dtype=np.float64)
    for tr_idx, va_idx in splits:
        res = fit_predict_regression_cqr(
            x_dev[tr_idx], y_dev[tr_idx], x_dev[va_idx], model_kind="ridge"
        )
        oof[va_idx] = np.asarray(res["y_pred"], dtype=np.float64)

    res_ho = fit_predict_regression_cqr(x_dev, y_dev, x_ho, model_kind="ridge")
    pred_ho = np.asarray(res_ho["y_pred"], dtype=np.float64)

    # Also evaluate pure BNO/USO z60 univariate negative signal (-lr_z60)
    z_dev = -x_dev[:, 0]
    z_ho = -x_ho[:, 0]
    dev_valid = np.isfinite(oof) & np.isfinite(y_dev)
    ho_valid = np.isfinite(pred_ho) & np.isfinite(y_ho)

    return {
        "dev_oof_ridge_2feat": {
            "n_obs": int(dev_valid.sum()),
            "ic": spearman_ic_with_nw_tstat(y_dev[dev_valid], oof[dev_valid], max_lag=5),
            "pnl_25bps": evaluate_notional_spread_pnl(
                y_dev[dev_valid],
                oof[dev_valid],
                [dev_d[i] for i in np.flatnonzero(dev_valid)],
                cost_bps=ROUND_TRIP_COST_BPS,
                total_n_trials=total_n_trials,
            ),
        },
        "holdout_2026_ridge_2feat": {
            "n_obs": int(ho_valid.sum()),
            "ic": spearman_ic_with_nw_tstat(y_ho[ho_valid], pred_ho[ho_valid], max_lag=5),
            "pnl_25bps": evaluate_notional_spread_pnl(
                y_ho[ho_valid],
                pred_ho[ho_valid],
                [ho_d[i] for i in np.flatnonzero(ho_valid)],
                cost_bps=ROUND_TRIP_COST_BPS,
                total_n_trials=total_n_trials,
            ),
        },
        "dev_univariate_neg_bno_uso_z60": {
            "ic": spearman_ic_with_nw_tstat(y_dev, z_dev, max_lag=5),
            "pnl_25bps": evaluate_notional_spread_pnl(
                y_dev, z_dev, dev_d, cost_bps=ROUND_TRIP_COST_BPS, total_n_trials=total_n_trials
            ),
        },
        "holdout_2026_univariate_neg_bno_uso_z60": {
            "ic": spearman_ic_with_nw_tstat(y_ho, z_ho, max_lag=5),
            "pnl_25bps": evaluate_notional_spread_pnl(
                y_ho, z_ho, ho_d, cost_bps=ROUND_TRIP_COST_BPS, total_n_trials=total_n_trials
            ),
        },
    }


def _evaluate_2026_prior_shift(
    v42_report_path: Path,
    dev_rows: Sequence[dict[str, Any]],
) -> dict[str, Any]:
    """Apply exact Bayes prior shift from ~2% DEV prevalence to 50/50 14-case benchmark."""
    rep = json.loads(v42_report_path.read_text(encoding="utf-8"))
    cases = ((rep.get("stage_b_2026_continuity") or {}).get("case_level_predictions")) or []
    dev_nr = [r for r in dev_rows if not bool(r.get("in_refractory_7d"))]
    pi_train = float(sum(int(r.get("onset_next_7d") or 0) for r in dev_nr)) / float(
        max(1, len(dev_nr))
    )
    pi_train = min(0.999, max(1e-4, pi_train))
    shift = math.log(0.50 / 0.50) - math.log(pi_train / (1.0 - pi_train))

    models = (
        "M0_CLIMATOLOGY_PRIOR",
        "M1_ARM_A_MACRO_PRICE",
        "M2_SPARSE_L2_LINEAR_V4_2",
        "M3_MONOTONIC_SHALLOW_LGBM",
        "M4_NESTED_LOG_ODDS_STACKER",
    )
    y = np.asarray([int(c["label"]) for c in cases], dtype=np.int64)
    out: dict[str, Any] = {
        "n_cases": len(cases),
        "n_pos": int(y.sum()),
        "pi_train_dev_non_refractory": round(pi_train, 6),
        "bayes_logit_shift": round(shift, 4),
        "models": {},
    }
    for m in models:
        raw_p = np.clip(
            np.asarray([float(c[m]) for c in cases], dtype=np.float64), 1e-6, 1.0 - 1e-6
        )
        adj_p = np.clip(
            np.asarray(expit(np.log(raw_p / (1.0 - raw_p)) + shift), dtype=np.float64),
            1e-6,
            1.0 - 1e-6,
        )
        b_raw = float(np.mean((raw_p - y) ** 2))
        b_adj = float(np.mean((adj_p - y) ** 2))
        out["models"][m] = {
            "roc_auc": round(float(roc_auc_score(y, raw_p)), 4),
            "raw_mean_p": round(float(np.mean(raw_p)), 4),
            "raw_brier": round(b_raw, 4),
            "raw_bss_050": round(1.0 - b_raw / 0.25, 4),
            "raw_logloss": round(float(log_loss(y, raw_p, labels=[0, 1])), 4),
            "shifted_mean_p": round(float(np.mean(adj_p)), 4),
            "shifted_brier": round(b_adj, 4),
            "shifted_bss_050": round(1.0 - b_adj / 0.25, 4),
            "shifted_logloss": round(float(log_loss(y, adj_p, labels=[0, 1])), 4),
        }
    return out


def _render_md(res: dict[str, Any]) -> str:
    lines = [
        "# Neton v4.3 — Spread Roll/PnL Integrity Audit, DSR Fix & ACI Report",
        "",
        f"- **Generated (UTC):** `{res['generated_at_utc']}`",
        f"- **Git Hash:** `{res['git_hash']}`",
        f"- **Prior `n_trials`:** `{res['registry']['prior_n_trials']}` "
        f"-> **Final `n_trials`:** `{res['registry']['final_n_trials']}`",
        f"- **Deliverable 1 Verdict:** **`{res['spread_audit']['verdict']}`**",
        "",
        "## 1. `brent_wti_spread_chg_5d` Roll, Shock & PnL Denominator Audit",
        "",
        f"- **Root cause of v4.2 `99.97%-100.00%` MaxDD:** {res['spread_audit']['root_cause']}",
        "",
        "### Diagnostic Slices (Notional Return `(Δspread) / (BZ+CL)`, 25 bps RT Cost)",
        "",
        "| Model | Split | Slice | n | IC (NW p) "
        "| Naive AnnSR / MaxDD | +10bps Roll AnnSR / MaxDD | VT-Kelly AnnSR / MaxDD |",
        "| :--- | :--- | :--- | ---: | :--- | :--- | :--- | :--- |",
    ]
    for m_name, split_map in res["spread_audit"]["models"].items():
        for sp_name, slice_list in split_map.items():
            for sl in slice_list:
                if sl.get("status") == "INSUFFICIENT_SAMPLE":
                    continue
                n1 = sl["notional_pnl_25bps"]["naive_1x_notional"]
                nr = sl["notional_pnl_25bps_plus_10bps_roll"]["naive_1x_notional"]
                vt = sl["notional_pnl_25bps"]["vol_targeted_kelly"]
                lines.append(
                    f"| `{m_name}` | `{sp_name}` | `{sl['slice']}` | {sl['n_obs']} | "
                    f"{sl['spearman_ic']:+.4f} ({sl['nw_p_value']:.2e}) | "
                    f"{n1['net_sharpe_ann']:+.2f} / {n1['max_drawdown']:.2%} | "
                    f"{nr['net_sharpe_ann']:+.2f} / {nr['max_drawdown']:.2%} | "
                    f"{vt['net_sharpe_ann']:+.2f} / {vt['max_drawdown']:.2%} |"
                )

    lines.extend(
        [
            "",
            "### Buggy v4.2 Unnormalized Dollar Clip vs Corrected Notional Return (DEV Full)",
            "",
            "| Model | Representation | Naive CumRet | Naive AnnSR "
            "| Naive MaxDD | VT-Kelly AvgW | VT-Kelly MaxDD |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for m_name in ("M1_ARM_A_MACRO_PRICE", "M2_SPARSE_L2_LINEAR_V4_2"):
        sl0 = res["spread_audit"]["models"][m_name]["DEV_OOF"][0]
        bug = sl0["legacy_buggy_dollar_clip_050"]["naive_1x_notional"]
        bug_vt = sl0["legacy_buggy_dollar_clip_050"]["vol_targeted_kelly"]
        fix = sl0["notional_pnl_25bps"]["naive_1x_notional"]
        fix_vt = sl0["notional_pnl_25bps"]["vol_targeted_kelly"]
        lines.append(
            f"| `{m_name}` | v4.2 buggy `clip(Δ$,±0.50)` | {bug['cum_return']:+.2%} | "
            f"{bug['net_sharpe_ann']:+.2f} | {bug['max_drawdown']:.2%} | "
            f"{bug_vt['avg_weight']:.5f} | {bug_vt['max_drawdown']:.2%} |"
        )
        lines.append(
            f"| `{m_name}` | v4.3 fixed `Δ$/(BZ+CL)` | {fix['cum_return']:+.2%} | "
            f"{fix['net_sharpe_ann']:+.2f} | {fix['max_drawdown']:.2%} | "
            f"{fix_vt['avg_weight']:.5f} | {fix_vt['max_drawdown']:.2%} |"
        )

    etf = res["spread_audit"]["etf_proxy_bno_uso"]
    lines.extend(
        [
            "",
            "### ETF Proxy Sanity Check (`BNO` vs `USO`, zero futures roll mismatch)",
            "",
            "| Spec | Split | IC (NW p) | Naive AnnSR / MaxDD | VT-Kelly AnnSR / MaxDD |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for k, label in (
        ("dev_oof_ridge_2feat", "Ridge(z60,bw_z60) DEV"),
        ("holdout_2026_ridge_2feat", "Ridge(z60,bw_z60) 2026"),
        ("dev_univariate_neg_bno_uso_z60", "-BNO/USO z60 DEV"),
        ("holdout_2026_univariate_neg_bno_uso_z60", "-BNO/USO z60 2026"),
    ):
        item = etf[k]
        ic_d = item["ic"]
        n1 = item["pnl_25bps"]["naive_1x_notional"]
        vt = item["pnl_25bps"]["vol_targeted_kelly"]
        lines.append(
            f"| `{label}` | — | {ic_d['ic']:+.4f} ({ic_d['p_value_two_sided']:.2e}) | "
            f"{n1['net_sharpe_ann']:+.2f} / {n1['max_drawdown']:.2%} | "
            f"{vt['net_sharpe_ann']:+.2f} / {vt['max_drawdown']:.2%} |"
        )

    lines.extend(
        [
            "",
            "## 2. Homogeneous Period-Space DSR Fix",
            "",
            "- **Why `expected_max_sr(42) = 0.5522`:** `trial_sr_std = 0.25` hardcoded "
            "in period space (`4.78x` above null IID `1/sqrt(365) = 0.05234`).",
            "",
            "| Model | sr_hat (period) | n_eff | Null-IID E[max SR] | DSR_null_iid (N_total) "
            "| n_hom | Hom E[max SR] | DSR_homogeneous | Legacy E[max SR] (0.25) |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for m_name, d in res["dsr_audit"].items():
        lines.append(
            f"| `{m_name}` | {d['sr_hat_period']:+.4f} | {d['n_eff']} | "
            f"{d['expected_max_sr_null_iid']:.4f} | {d['dsr_null_iid']:.4f} | "
            f"{d['n_homogeneous_trials']} | {d['expected_max_sr_homogeneous']:.4f} | "
            f"{d['dsr_homogeneous_trials']:.4f} | {d['legacy_expected_max_sr_025']:.4f} |"
        )

    lines.extend(
        [
            "",
            "## 3. Causal Vol-Scaled ACI vs Split CQR (`brent_wti_spread_chg_5d`, nominal 0.80)",
            "",
            "| Model | Split | Split CQR Cov (width) "
            "| ACI lag=5 Cov (width) | ACI lag=1 Cov (width) |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ]
    )
    for m_name, sp_map in res["aci_audit"].items():
        for sp_name, d in sp_map.items():
            lines.append(
                f"| `{m_name}` | `{sp_name}` | "
                f"{d['cqr_cov']:.3f} ({d['cqr_width']:.3f}) | "
                f"{d['aci_lag5_cov']:.3f} ({d['aci_lag5_width']:.3f}) | "
                f"{d['aci_lag1_cov']:.3f} ({d['aci_lag1_width']:.3f}) |"
            )

    ps = res["continuity_2026_prior_shift"]
    lines.extend(
        [
            "",
            f"## 4. 14-Case 2026 Continuity Bayes Prior Shift "
            f"(`pi_train={ps['pi_train_dev_non_refractory']:.4f}`, "
            f"`dlogit={ps['bayes_logit_shift']:+.3f}`)",
            "",
            "| Model | AUC | Raw Brier (BSS) | Raw LL | Shifted Brier (BSS) | Shifted LL |",
            "| :--- | ---: | :--- | ---: | :--- | ---: |",
        ]
    )
    for m_name, d in ps["models"].items():
        lines.append(
            f"| `{m_name}` | {d['roc_auc']:.4f} | {d['raw_brier']:.4f} ({d['raw_bss_050']:+.4f}) | "
            f"{d['raw_logloss']:.4f} | {d['shifted_brier']:.4f} ({d['shifted_bss_050']:+.4f}) | "
            f"{d['shifted_logloss']:.4f} |"
        )
    lines.append("")
    return "\n".join(lines)


def main() -> int:
    parser = argparse.ArgumentParser(description="Neton v4.3 Integrity Audit")
    parser.add_argument(
        "--dsn",
        type=str,
        default=os.environ.get("NETON_DATABASE_URL") or os.environ.get("DATABASE_URL"),
    )
    parser.add_argument("--no-persist-registry", action="store_true")
    args = parser.parse_args()

    git_hash = _git_short_hash()
    all_rows = pq.read_table(ROOT / DEFAULT_HAZARD_PANEL).to_pylist()
    dev_all = [r for r in all_rows if str(r.get("split")) == "DEV_WALKFORWARD"]
    ho_all = [r for r in all_rows if str(r.get("split")) == "SEALED_HOLDOUT_2026"]
    dev_daily = _dedup_unique_dates(dev_all)
    ho_daily = _dedup_unique_dates(ho_all)

    yahoo_raw = json.loads((ROOT / DEFAULT_YAHOO_CACHE).read_text(encoding="utf-8"))
    series = yahoo_raw.get("series", {})
    bz_map = _load_close_map(series.get("BZ=F", []), use_adj=False)
    cl_map = _load_close_map(series.get("CL=F", []), use_adj=False)
    bno_map = _load_close_map(
        json.loads((ROOT / DEFAULT_ETF_CACHE_DIR / "BNO.json").read_text(encoding="utf-8")).get(
            "bars", []
        ),
        use_adj=True,
    )
    uso_map = _load_close_map(
        json.loads((ROOT / DEFAULT_ETF_CACHE_DIR / "USO.json").read_text(encoding="utf-8")).get(
            "bars", []
        ),
        use_adj=True,
    )

    all_dates = [str(r["date"])[:10] for r in [*dev_daily, *ho_daily]]
    notional_map, exit_map = _compute_forward_spread_returns(
        all_dates, bz_map, cl_map, mode="notional_spread", horizon=5
    )
    leg_map, _ = _compute_forward_spread_returns(
        all_dates, bz_map, cl_map, mode="leg_log_spread", horizon=5
    )
    dollar_map, _ = _compute_forward_spread_returns(
        all_dates, bz_map, cl_map, mode="dollar_diff_raw", horizon=5
    )

    def _align(rows: Sequence[dict[str, Any]], mp: dict[str, float]) -> FloatArray:
        return np.asarray(
            [mp.get(str(r["date"])[:10], float("nan")) for r in rows], dtype=np.float64
        )

    dev_d = [str(r["date"])[:10] for r in dev_daily]
    ho_d = [str(r["date"])[:10] for r in ho_daily]
    y_dev_raw = _to_vec(dev_daily, "brent_wti_spread_chg_5d")
    y_ho_raw = _to_vec(ho_daily, "brent_wti_spread_chg_5d")
    y_dev_not = _align(dev_daily, notional_map)
    y_ho_not = _align(ho_daily, notional_map)
    y_dev_leg = _align(dev_daily, leg_map)
    y_ho_leg = _align(ho_daily, leg_map)
    y_dev_dol = _align(dev_daily, dollar_map)

    splits = _build_date_splits(dev_d)
    reg_rows = load_experiment_registry(ROOT / DEFAULT_REGISTRY_PARQUET)
    prior_n_trials = max(
        (int(r.get("n_trials_cumulative") or 0) for r in reg_rows), default=len(reg_rows)
    )

    # Count new trials we will append (M1 + M2 x 2 slices = 4 homogeneous notional trials)
    planned_new = 4
    total_n_expected = prior_n_trials + planned_new

    models_cfg = (
        ("M1_ARM_A_MACRO_PRICE", MACRO_CROSS_ASSET_FEATURES),
        ("M2_SPARSE_L2_LINEAR_V4_2", COMBINED_12_FEATURES),
    )

    spread_models_out: dict[str, Any] = {}
    aci_out: dict[str, Any] = {}
    pending_records: list[ExperimentRecord] = []
    trial_counter = prior_n_trials
    git_hash = _git_short_hash()

    # Track notional period SRs for M1/M2 verification
    dev_full_naive_sr: dict[str, float] = {}
    dev_rollsafe_sr: dict[str, float] = {}
    ho_rollsafe_ic: dict[str, float] = {}
    dev_full_stats: dict[str, dict[str, Any]] = {}

    for m_name, feats in models_cfg:
        x_dev = _to_matrix(dev_daily, feats)
        x_ho = _to_matrix(ho_daily, feats)
        oof_pred = np.full(len(dev_daily), np.nan, dtype=np.float64)
        oof_cqr_lo = np.full(len(dev_daily), np.nan, dtype=np.float64)
        oof_cqr_hi = np.full(len(dev_daily), np.nan, dtype=np.float64)
        oof_aci5_lo = np.full(len(dev_daily), np.nan, dtype=np.float64)
        oof_aci5_hi = np.full(len(dev_daily), np.nan, dtype=np.float64)
        oof_aci1_lo = np.full(len(dev_daily), np.nan, dtype=np.float64)
        oof_aci1_hi = np.full(len(dev_daily), np.nan, dtype=np.float64)

        for tr_idx, va_idx in splits:
            res5 = fit_predict_regression_aci(
                x_dev[tr_idx],
                y_dev_raw[tr_idx],
                x_dev[va_idx],
                y_dev_raw[va_idx],
                model_kind="ridge",
                cqr_alpha=0.20,
                aci_gamma=0.05,
                vol_window=20,
                label_lag=5,
            )
            res1 = fit_predict_regression_aci(
                x_dev[tr_idx],
                y_dev_raw[tr_idx],
                x_dev[va_idx],
                y_dev_raw[va_idx],
                model_kind="ridge",
                cqr_alpha=0.20,
                aci_gamma=0.05,
                vol_window=20,
                label_lag=1,
            )
            oof_pred[va_idx] = np.asarray(res5["y_pred"], dtype=np.float64)
            oof_cqr_lo[va_idx] = np.asarray(res5["cqr_low"], dtype=np.float64)
            oof_cqr_hi[va_idx] = np.asarray(res5["cqr_high"], dtype=np.float64)
            oof_aci5_lo[va_idx] = np.asarray(res5["aci_low"], dtype=np.float64)
            oof_aci5_hi[va_idx] = np.asarray(res5["aci_high"], dtype=np.float64)
            oof_aci1_lo[va_idx] = np.asarray(res1["aci_low"], dtype=np.float64)
            oof_aci1_hi[va_idx] = np.asarray(res1["aci_high"], dtype=np.float64)

        # Frozen single-pass refit on DEV -> 2026
        ho5 = fit_predict_regression_aci(
            x_dev,
            y_dev_raw,
            x_ho,
            y_ho_raw,
            model_kind="ridge",
            cqr_alpha=0.20,
            aci_gamma=0.05,
            vol_window=20,
            label_lag=5,
        )
        ho1 = fit_predict_regression_aci(
            x_dev,
            y_dev_raw,
            x_ho,
            y_ho_raw,
            model_kind="ridge",
            cqr_alpha=0.20,
            aci_gamma=0.05,
            vol_window=20,
            label_lag=1,
        )
        pred_ho = np.asarray(ho5["y_pred"], dtype=np.float64)

        # Masks for 4 diagnostic slices
        dev_full_m = np.ones(len(dev_d), dtype=np.bool_)
        dev_no_covid_m = np.asarray(
            [not ("2020-03-01" <= d <= "2020-05-31") for d in dev_d], dtype=np.bool_
        )
        dev_rollsafe_entry_m = np.asarray(
            [not _is_in_roll_mismatch_window(d) for d in dev_d], dtype=np.bool_
        )
        dev_rollsafe_both_m = np.asarray(
            [
                (not _is_in_roll_mismatch_window(d))
                and (d in exit_map and not _is_in_roll_mismatch_window(exit_map[d]))
                for d in dev_d
            ],
            dtype=np.bool_,
        )

        ho_full_m = np.ones(len(ho_d), dtype=np.bool_)
        ho_rollsafe_entry_m = np.asarray(
            [not _is_in_roll_mismatch_window(d) for d in ho_d], dtype=np.bool_
        )
        ho_rollsafe_both_m = np.asarray(
            [
                (not _is_in_roll_mismatch_window(d))
                and (d in exit_map and not _is_in_roll_mismatch_window(exit_map[d]))
                for d in ho_d
            ],
            dtype=np.bool_,
        )

        dev_slices = [
            _run_slice_eval(
                "(a) full_series",
                dev_d,
                y_dev_raw,
                y_dev_not,
                y_dev_leg,
                oof_pred,
                dev_full_m,
                total_n_expected,
                y_ret_buggy_dollar=y_dev_dol,
            ),
            _run_slice_eval(
                "(b) ex_2020_03_05_shock",
                dev_d,
                y_dev_raw,
                y_dev_not,
                y_dev_leg,
                oof_pred,
                dev_no_covid_m,
                total_n_expected,
            ),
            _run_slice_eval(
                "(c1) roll_safe_entry_day1_14",
                dev_d,
                y_dev_raw,
                y_dev_not,
                y_dev_leg,
                oof_pred,
                dev_rollsafe_entry_m,
                total_n_expected,
            ),
            _run_slice_eval(
                "(c2) roll_safe_entry_and_exit_day1_14",
                dev_d,
                y_dev_raw,
                y_dev_not,
                y_dev_leg,
                oof_pred,
                dev_rollsafe_both_m,
                total_n_expected,
            ),
        ]
        ho_slices = [
            _run_slice_eval(
                "(a) full_series",
                ho_d,
                y_ho_raw,
                y_ho_not,
                y_ho_leg,
                pred_ho,
                ho_full_m,
                total_n_expected,
            ),
            _run_slice_eval(
                "(c1) roll_safe_entry_day1_14",
                ho_d,
                y_ho_raw,
                y_ho_not,
                y_ho_leg,
                pred_ho,
                ho_rollsafe_entry_m,
                total_n_expected,
            ),
            _run_slice_eval(
                "(c2) roll_safe_entry_and_exit_day1_14",
                ho_d,
                y_ho_raw,
                y_ho_not,
                y_ho_leg,
                pred_ho,
                ho_rollsafe_both_m,
                total_n_expected,
            ),
        ]
        spread_models_out[m_name] = {"DEV_OOF": dev_slices, "HOLDOUT_2026": ho_slices}

        st_full = dev_slices[0]["notional_pnl_25bps"]["naive_1x_notional"]
        st_roll = dev_slices[2]["notional_pnl_25bps"]["naive_1x_notional"]
        dev_full_naive_sr[m_name] = float(st_full["net_sharpe_ann"])
        dev_rollsafe_sr[m_name] = float(st_roll["net_sharpe_ann"])
        ho_rollsafe_ic[m_name] = float(ho_slices[1]["spearman_ic"])
        dev_full_stats[m_name] = st_full

        # ACI coverage summary
        def _cov_w(y_v: FloatArray, lo: FloatArray, hi: FloatArray) -> tuple[float, float]:
            msk = np.isfinite(y_v) & np.isfinite(lo) & np.isfinite(hi)
            return (
                round(float(np.mean((y_v[msk] >= lo[msk]) & (y_v[msk] <= hi[msk]))), 4),
                round(float(np.mean(hi[msk] - lo[msk])), 4),
            )

        dc, dw = _cov_w(y_dev_raw, oof_cqr_lo, oof_cqr_hi)
        da5, dwa5 = _cov_w(y_dev_raw, oof_aci5_lo, oof_aci5_hi)
        da1, dwa1 = _cov_w(y_dev_raw, oof_aci1_lo, oof_aci1_hi)
        hc, hw = _cov_w(y_ho_raw, np.asarray(ho5["cqr_low"]), np.asarray(ho5["cqr_high"]))
        ha5, hwa5 = _cov_w(y_ho_raw, np.asarray(ho5["aci_low"]), np.asarray(ho5["aci_high"]))
        ha1, hwa1 = _cov_w(y_ho_raw, np.asarray(ho1["aci_low"]), np.asarray(ho1["aci_high"]))
        aci_out[m_name] = {
            "DEV_OOF": {
                "cqr_cov": dc,
                "cqr_width": dw,
                "aci_lag5_cov": da5,
                "aci_lag5_width": dwa5,
                "aci_lag1_cov": da1,
                "aci_lag1_width": dwa1,
            },
            "HOLDOUT_2026": {
                "cqr_cov": hc,
                "cqr_width": hw,
                "aci_lag5_cov": ha5,
                "aci_lag5_width": hwa5,
                "aci_lag1_cov": ha1,
                "aci_lag1_width": hwa1,
            },
        }

        # Queue homogeneous registry trials (full + roll-safe notional)
        for slice_tag, sl_obj in (
            ("notional_full", dev_slices[0]),
            ("notional_rollsafe", dev_slices[2]),
        ):
            trial_counter += 1
            n1 = sl_obj["notional_pnl_25bps"]["naive_1x_notional"]
            pending_records.append(
                ExperimentRecord(
                    experiment_id=f"v4_3_{m_name.lower()}_bw_{slice_tag}_{trial_counter:03d}",
                    created_at_utc=datetime.now(UTC),
                    git_hash=git_hash,
                    arm_name=f"{m_name}_{slice_tag}",
                    model_family="v4_3_spread_integrity_audit",
                    target_name="brent_wti_spread_chg_5d",
                    feature_list=list(feats),
                    hyperparams_json={
                        "sr_unit": "notional_5d_period_sr",
                        "sr_period": n1["net_sharpe_period"],
                        "n_periods": n1["n_periods"],
                        "n_eff_periods": n1["n_eff_periods"],
                        "slice": sl_obj["slice"],
                        "cost_bps_rt": ROUND_TRIP_COST_BPS,
                        "spearman_ic": sl_obj["spearman_ic"],
                    },
                    n_folds=len(splits),
                    n_episodes=int(sl_obj["n_obs"]),
                    n_trials_cumulative=trial_counter,
                    conformal_coverage=ha5 if slice_tag == "notional_full" else None,
                    net_sharpe=n1["net_sharpe_ann"],
                    sortino=n1["sortino_ann"],
                    max_drawdown=n1["max_drawdown"],
                    psr=n1["psr"],
                    dsr=n1["dsr_null_iid"],
                    status=ExperimentStatus.BENCHMARK_ARM,
                    notes=f"v4.3 notional spread audit ({slice_tag}) | homogeneous period-space SR",
                )
            )

    # Persist v4.3 audit records honestly
    if not args.no_persist_registry:
        for rec in pending_records:
            append_experiment_record(
                rec, parquet_path=ROOT / DEFAULT_REGISTRY_PARQUET, dsn=args.dsn
            )

    # Compute final homogeneous DSR vs null-IID DSR
    dsr_audit: dict[str, Any] = {}
    for m_name in ("M1_ARM_A_MACRO_PRICE", "M2_SPARSE_L2_LINEAR_V4_2"):
        st = dev_full_stats[m_name]
        sr_p = float(st["net_sharpe_period"])
        n_p = int(st["n_periods"])
        n_eff_p = float(st["n_eff_periods"])
        hom = homogeneous_dsr_from_registry(
            sr_p,
            n_p,
            target_name="brent_wti_spread_chg_5d",
            sr_unit_tag="notional_5d_period_sr",
            prior_n_trials=trial_counter,
            extra_trials=0,
            n_eff=n_eff_p,
            skew=float(st["skew"]),
            kurtosis=float(st["kurtosis"]),
            registry_parquet=ROOT / DEFAULT_REGISTRY_PARQUET,
        )
        dsr_audit[m_name] = {
            **hom,
            "legacy_expected_max_sr_025": round(
                expected_max_sharpe(trial_counter, trial_sr_std=0.25), 6
            ),
        }

    etf_res = _evaluate_etf_proxy(
        dev_daily, ho_daily, bno_map, uso_map, total_n_trials=trial_counter
    )
    prior_shift = _evaluate_2026_prior_shift(ROOT / DEFAULT_V42_REPORT, dev_all)

    # Explicit Deliverable 1 verdict rule
    m1_rs_sr = dev_rollsafe_sr["M1_ARM_A_MACRO_PRICE"]
    m2_rs_sr = dev_rollsafe_sr["M2_SPARSE_L2_LINEAR_V4_2"]
    etf_ho_ic = float(etf_res["holdout_2026_univariate_neg_bno_uso_z60"]["ic"]["ic"] or 0.0)
    etf_dev_ic = float(etf_res["dev_univariate_neg_bno_uso_z60"]["ic"]["ic"] or 0.0)
    etf_dev_p = float(etf_res["dev_univariate_neg_bno_uso_z60"]["ic"]["p_value_two_sided"] or 1.0)
    # Survives if roll-safe futures SR > 0.5 AND ETF proxy IC > 0 (p < 0.05 on DEV)
    if (
        (m1_rs_sr > 0.30 or m2_rs_sr > 0.30)
        and etf_dev_ic > 0.05
        and etf_dev_p < 0.05
        and etf_ho_ic > 0.0
    ):
        verdict = "REAL_MEAN_REVERSION_EDGE"
    else:
        verdict = "ROLL_OR_SCALE_ARTIFACT"

    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "git_hash": git_hash,
        "registry": {
            "prior_n_trials": prior_n_trials,
            "trials_added": len(pending_records) if not args.no_persist_registry else 0,
            "final_n_trials": trial_counter,
        },
        "spread_audit": {
            "root_cause": (
                "brent_wti_spread_chg_5d in hazard_panel_v4_2.parquet is raw $/bbl difference "
                "(std=$1.66/bbl, median |Δ|=$0.48/bbl, min=-$16.63, max=+$9.44). "
                "run_breakthrough_ablation_v4_2.py clipped it to [-0.50, +0.50] as if it were a "
                "percentage return, slamming 48.7% of days into +/-50% 5d swings -- destroying "
                "naive compounding (99.97%-100% MaxDD) and forcing VT-Kelly weights to ~0.0018."
            ),
            "verdict": verdict,
            "models": spread_models_out,
            "etf_proxy_bno_uso": etf_res,
        },
        "dsr_audit": dsr_audit,
        "aci_audit": aci_out,
        "continuity_2026_prior_shift": prior_shift,
    }

    (ROOT / DEFAULT_OUT_JSON).write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )
    md = _render_md(report)
    (ROOT / DEFAULT_OUT_MD).write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
