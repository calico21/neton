#!/usr/bin/env python3
"""Neton v4.2 — BREAKTHROUGH Sealed-Holdout Ablation Runner.

Pre-registered protocol: ``docs/PREREGISTRATION_V4_2.md`` (base commit ``e3c7a26``).

STRICT ZERO-PEEKING GUARANTEE:
- Reads ``data/corpus_2020_2026/hazard_panel_v4_2.parquet`` split strictly into:
  - ``DEV_WALKFORWARD`` (2020-01-01 .. 2025-12-31)
  - ``SEALED_HOLDOUT_2026`` (2026-01-01 .. 2026-12-29) — touched ONCE in Stage B
    after all frozen pre-registered architectures are evaluated on Stage A.
- Reads exact ``prior_n_trials`` from ``v4_experiment_registry`` (Parquet + optional
  PostgreSQL) and NEVER resets it. Every evaluated model/target trial (including
  failures) is appended immutably starting at ``prior_n_trials + 1``.
- Excludes ``weather_wind_max`` / ``open_meteo_*_diag`` from every feature whitelist
  per Wave 0 leakage audit verdict (``LEAKED_OR_CONFOUNDED``).
- Deduplicates continuous volatility/spread targets to 1 unique row per calendar
  date (using cross-theater nanmean for OSINT features) so dates are never 6x
  artificially inflated.

DO NOT run repeatedly against ``SEALED_HOLDOUT_2026``; intended for a single
pre-registered Wave 2 exit execution.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import os
import subprocess
import sys
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray
from scipy.stats import kurtosis as scipy_kurtosis
from scipy.stats import skew as scipy_skew
from sklearn.metrics import average_precision_score, log_loss, roc_auc_score

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.contracts_v4 import ExperimentRecord, ExperimentStatus  # noqa: E402
from pipeline.quant.dsr_registry import (  # noqa: E402
    DEFAULT_REGISTRY_PARQUET,
    append_experiment_record,
    compute_dsr,
    compute_psr,
    load_experiment_registry,
)
from pipeline.shadow_eval import volatility_targeted_kelly_size  # noqa: E402

logger = logging.getLogger("run_breakthrough_ablation_v4_2")

DEFAULT_HAZARD_PANEL = Path("data/corpus_2020_2026/hazard_panel_v4_2.parquet")
DEFAULT_EVENT_PANEL_V4 = Path("data/corpus_2020_2026/panel_v4.parquet")
DEFAULT_V32_REPORT = Path("data/backtests/historical_2026_v3_2_report.json")
DEFAULT_V41_REPORT = Path("data/backtests/v4_omniscience_ablation.json")
DEFAULT_OUT_JSON = Path("data/backtests/v4_2_breakthrough_report.json")
DEFAULT_OUT_MD = Path("data/backtests/v4_2_breakthrough_report.md")

# ---------------------------------------------------------------------------
# Pre-Registered Feature Whitelists (docs/PREREGISTRATION_V4_2.md §3)
# Strict t - 1 completed observations; ZERO weather_wind_max!
# ---------------------------------------------------------------------------
FORBIDDEN_LEAKED_FEATURES: frozenset[str] = frozenset(
    {
        "weather_wind_max",
        "weather_wind_z90",
        "open_meteo_wind_max_diag",
        "open_meteo_precip_sum_diag",
    }
)

MACRO_CROSS_ASSET_FEATURES: tuple[str, ...] = (
    "ovx_vix_ratio",
    "ovx_vix_z60",
    "brent_wti_spread",
    "brent_wti_z60",
    "defense_vs_airlines_mom5",
    "energy_vs_spy_mom5",
    "gold_vs_dgs10_resid",
    "freight_vol_ratio",
    "semis_rel_mom5",
    "alfred_dgs10_chg20",
)

OSINT_PHYSICAL_RESIDUAL_FEATURES: tuple[str, ...] = (
    "neg_goldstein_z30",
    "neg_goldstein_p10_tail",
    "material_conflict_ratio",
    "gdelt_event_burst_z30",
    "gdelt_missing_flag",
    "wiki_burst_z30",
    "bgp_pfx_drop_z30",
    "novel_hotspot_h3_log",
    "bocpd_cp_prob",
    "hmm_p_escalated",
)

COMBINED_V4_2_FEATURES: tuple[str, ...] = (
    "ovx_vix_z60",
    "brent_wti_z60",
    "defense_vs_airlines_mom5",
    "energy_vs_spy_mom5",
    "gold_vs_dgs10_resid",
    "freight_vol_ratio",
    "neg_goldstein_z30",
    "material_conflict_ratio",
    "gdelt_missing_flag",
    "wiki_burst_z30",
    "bgp_pfx_drop_z30",
    "bocpd_cp_prob",
)

MONOTONE_CONSTRAINTS_V4_2: dict[str, int] = {
    "ovx_vix_z60": 1,
    "brent_wti_z60": 1,
    "defense_vs_airlines_mom5": 1,
    "energy_vs_spy_mom5": 1,
    "gold_vs_dgs10_resid": 1,
    "freight_vol_ratio": 1,
    "neg_goldstein_z30": 1,
    "material_conflict_ratio": 1,
    "gdelt_missing_flag": 0,
    "wiki_burst_z30": 1,
    "bgp_pfx_drop_z30": 1,
    "bocpd_cp_prob": 1,
}

HAZARD_TARGETS: tuple[str, ...] = (
    "onset_next_7d",
    "onset_next_24h",
    "onset_next_72h",
)

CONTINUOUS_TARGETS: tuple[str, ...] = (
    "ovx_expansion_5d",
    "ttf_ng_vol_expansion_5d",
    "bdry_stress_5d",
    "chokepoint_spread_5d",
    "brent_wti_spread_chg_5d",
    "semis_capex_excess_5d",
)

VOL_RATIO_TARGETS: frozenset[str] = frozenset(
    {"ovx_expansion_5d", "ttf_ng_vol_expansion_5d"}
)

HAZARD_MODELS: tuple[str, ...] = (
    "M0_CLIMATOLOGY_PRIOR",
    "M1_ARM_A_MACRO_PRICE",
    "M2_SPARSE_L2_LINEAR_V4_2",
    "M3_MONOTONIC_SHALLOW_LGBM",
    "M4_NESTED_LOG_ODDS_STACKER",
)

CONTINUOUS_MODELS: tuple[str, ...] = (
    "M1_ARM_A_MACRO_PRICE",
    "M2_SPARSE_L2_LINEAR_V4_2",
    "M3_MONOTONIC_SHALLOW_LGBM",
)

ROUND_TRIP_COST_BPS = 25.0
KELLY_FRACTION = 0.25
TARGET_VOL_ANN = 0.10
MAX_WEIGHT = 0.25
MAX_LOSS_CAP = 0.02
CQR_NOMINAL = 0.80


def _assert_no_leaked_features() -> None:
    all_used = (
        set(MACRO_CROSS_ASSET_FEATURES)
        | set(OSINT_PHYSICAL_RESIDUAL_FEATURES)
        | set(COMBINED_V4_2_FEATURES)
    )
    bad = all_used & FORBIDDEN_LEAKED_FEATURES
    if bad:
        raise ValueError(f"Pre-registered leakage violation: forbidden features {sorted(bad)}")


def _git_short_hash() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=str(ROOT),
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def _make_experiment_id(arm_name: str, target_name: str, trial_num: int) -> str:
    seed = f"v4_2|{arm_name}|{target_name}|{trial_num}|{datetime.now(UTC).isoformat()}"
    digest = hashlib.sha256(seed.encode()).hexdigest()[:10]
    slug = f"{arm_name.lower()}_{target_name.lower()}"[:40]
    return f"v4_2_{slug}_{digest}"


def _read_prior_n_trials(registry_parquet: Path, dsn: str | None) -> dict[str, int]:
    """Read exact cumulative trial count from Parquet and optional PG without resetting."""
    parquet_rows = load_experiment_registry(registry_parquet)
    pq_count = len(parquet_rows)
    pq_max = max(
        (int(r.get("n_trials_cumulative") or 0) for r in parquet_rows),
        default=0,
    )
    pg_count = 0
    pg_max = 0
    if dsn:
        try:
            import psycopg

            with psycopg.connect(dsn, connect_timeout=5) as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT COUNT(*), COALESCE(MAX(n_trials_cumulative), 0) "
                    "FROM v4_experiment_registry"
                )
                row = cur.fetchone()
                if row is not None:
                    pg_count = int(row[0] or 0)
                    pg_max = int(row[1] or 0)
        except Exception as exc:
            logger.warning("Could not query PG v4_experiment_registry: %s", exc)
    prior = max(pq_count, pq_max, pg_count, pg_max)
    return {
        "prior_n_trials": prior,
        "parquet_rows": pq_count,
        "parquet_max": pq_max,
        "pg_rows": pg_count,
        "pg_max": pg_max,
    }


def _parse_date(raw: Any) -> date:
    s = str(raw)[:10]
    return date.fromisoformat(s)


def _to_float_matrix(
    rows: Sequence[Mapping[str, Any]],
    features: Sequence[str],
) -> NDArray[np.float64]:
    mat = np.full((len(rows), len(features)), np.nan, dtype=np.float64)
    for i, row in enumerate(rows):
        for j, feat in enumerate(features):
            val = row.get(feat)
            if val is None:
                continue
            try:
                fv = float(val)
                if math.isfinite(fv):
                    mat[i, j] = fv
            except (TypeError, ValueError):
                continue
    return mat


def _to_float_vector(rows: Sequence[Mapping[str, Any]], key: str) -> NDArray[np.float64]:
    out = np.full(len(rows), np.nan, dtype=np.float64)
    for i, row in enumerate(rows):
        val = row.get(key)
        if val is None:
            continue
        try:
            fv = float(val)
            if math.isfinite(fv):
                out[i] = fv
        except (TypeError, ValueError):
            continue
    return out


def _to_int_vector(rows: Sequence[Mapping[str, Any]], key: str) -> NDArray[np.int64]:
    return np.asarray([int(r.get(key) or 0) for r in rows], dtype=np.int64)


def _clip_prob(p: NDArray[np.float64], eps: float = 1e-6) -> NDArray[np.float64]:
    arr = np.asarray(p, dtype=np.float64)
    arr = np.where(np.isfinite(arr), arr, 0.5)
    return np.asarray(np.clip(arr, eps, 1.0 - eps), dtype=np.float64)


def build_date_walkforward_splits(
    row_dates: Sequence[date],
    *,
    n_splits: int = 5,
    purge_days: int = 10,
    embargo_days: int = 20,
) -> list[tuple[NDArray[np.int64], NDArray[np.int64], dict[str, str]]]:
    """Expanding block-purged & embargoed walk-forward splits over unique sorted dates.

    Partitions sorted unique dates into ``n_splits + 1`` contiguous blocks. Fold
    ``k`` validates on block ``k + 1`` and trains exclusively on dates strictly
    before ``val_start - purge_days``. Also guards against any post-validation
    dates violating ``embargo_days`` so zero temporal overlap is mathematically
    impossible.
    """
    unique_dates = sorted(set(row_dates))
    n_u = len(unique_dates)
    if n_u < n_splits + 2:
        raise ValueError(f"Insufficient unique dates ({n_u}) for n_splits={n_splits}")

    blocks = np.array_split(np.arange(n_u), n_splits + 1)
    row_ords = np.asarray([d.toordinal() for d in row_dates], dtype=np.int64)

    splits: list[tuple[NDArray[np.int64], NDArray[np.int64], dict[str, str]]] = []
    for k in range(n_splits):
        val_block = blocks[k + 1]
        val_start = unique_dates[int(val_block[0])]
        val_end = unique_dates[int(val_block[-1])]
        val_start_ord = val_start.toordinal()
        val_end_ord = val_end.toordinal()

        val_mask = (row_ords >= val_start_ord) & (row_ords <= val_end_ord)
        train_mask = row_ords <= (val_start_ord - int(purge_days))
        # Explicit safety check for embargo invariant
        post_overlap = row_ords > val_end_ord
        assert not np.any(train_mask & val_mask), "Fold overlap detected"
        if np.any(train_mask & post_overlap):
            min_post = int(row_ords[train_mask & post_overlap].min())
            assert (min_post - val_end_ord) >= int(embargo_days), "Embargo violation"

        train_idx = np.flatnonzero(train_mask).astype(np.int64)
        val_idx = np.flatnonzero(val_mask).astype(np.int64)
        if train_idx.size == 0 or val_idx.size == 0:
            continue
        max_tr_ord = int(row_ords[train_idx].max())
        assert (val_start_ord - max_tr_ord) >= int(purge_days), (
            f"Purge gap violation: {val_start_ord - max_tr_ord} < {purge_days}"
        )
        meta = {
            "fold": str(k + 1),
            "train_end": date.fromordinal(max_tr_ord).isoformat(),
            "val_start": val_start.isoformat(),
            "val_end": val_end.isoformat(),
            "n_train": str(int(train_idx.size)),
            "n_val": str(int(val_idx.size)),
            "purge_gap_days": str(val_start_ord - max_tr_ord),
        }
        splits.append((train_idx, val_idx, meta))
    return splits


def deduplicate_panel_to_unique_dates(
    rows: Sequence[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Collapse theater-day rows to 1 unique row per calendar date.

    Macro features and forward market targets are identical across theaters; OSINT
    theater-varying features are averaged across observed theaters (nanmean) so
    continuous targets never receive 6x artificial sample inflation.
    """
    by_date: dict[str, list[Mapping[str, Any]]] = {}
    for r in rows:
        d = str(r["date"])[:10]
        by_date.setdefault(d, []).append(r)

    avg_keys = (
        tuple(MACRO_CROSS_ASSET_FEATURES)
        + tuple(OSINT_PHYSICAL_RESIDUAL_FEATURES)
        + tuple(CONTINUOUS_TARGETS)
        + ("bdry_vol_ratio_5d",)
    )
    out: list[dict[str, Any]] = []
    for d in sorted(by_date):
        grp = by_date[d]
        rec: dict[str, Any] = {
            "date": d,
            "t_cutoff_utc": str(grp[0].get("t_cutoff_utc") or f"{d}T00:00:00+00:00"),
            "split": str(grp[0].get("split") or ""),
            "n_theaters": len(grp),
            "primary_registry_onset": int(
                any(int(g.get("primary_registry_onset") or 0) == 1 for g in grp)
            ),
            "bluff_deescalation_day": int(
                any(int(g.get("bluff_deescalation_day") or 0) == 1 for g in grp)
            ),
        }
        for key in avg_keys:
            vals: list[float] = []
            for g in grp:
                v = g.get(key)
                if v is None:
                    continue
                try:
                    fv = float(v)
                    if math.isfinite(fv):
                        vals.append(fv)
                except (TypeError, ValueError):
                    continue
            rec[key] = float(np.mean(vals)) if vals else float("nan")
        out.append(rec)
    return out


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        fv = float(val)
        return round(fv, 6) if math.isfinite(fv) else None
    except (TypeError, ValueError):
        return None


def _compute_return_stats(
    returns: NDArray[np.float64],
    *,
    periods_per_year: float,
    total_n_trials: int,
) -> dict[str, float | int | None]:
    """Compute Net Sharpe (annualized), Sortino, MaxDD, PSR, and cumulative DSR."""
    arr = np.asarray(returns, dtype=np.float64)
    arr = arr[np.isfinite(arr)]
    n = int(arr.size)
    if n < 5:
        return {
            "n_periods": n,
            "cum_return": None,
            "net_sharpe_period": None,
            "net_sharpe_ann": None,
            "sortino_ann": None,
            "max_drawdown": None,
            "psr": None,
            "dsr": None,
        }
    mean_r = float(np.mean(arr))
    std_r = float(np.std(arr, ddof=1))
    downside = np.minimum(0.0, arr)
    d_std = float(np.sqrt(np.mean(downside**2)))
    sr_period = (mean_r / std_r) if std_r > 1e-12 else 0.0
    sr_ann = sr_period * math.sqrt(periods_per_year)
    sortino_ann = ((mean_r / d_std) * math.sqrt(periods_per_year)) if d_std > 1e-12 else 0.0

    # Compounded equity drawdown capped at realistic [-1, +inf)
    eq = np.cumprod(np.maximum(1e-6, 1.0 + arr))
    peaks = np.maximum.accumulate(eq)
    max_dd = float(np.max((peaks - eq) / np.maximum(1e-12, peaks)))
    cum_ret = float(eq[-1] - 1.0)

    sk = float(scipy_skew(arr)) if std_r > 1e-12 else 0.0
    ku = float(scipy_kurtosis(arr, fisher=False)) if std_r > 1e-12 else 3.0
    psr = compute_psr(sr_period, n, sr_benchmark=0.0, skew=sk, kurtosis=ku)
    dsr = compute_dsr(
        sr_period,
        n,
        max(1, int(total_n_trials)),
        trial_sr_std=0.25,
        skew=sk,
        kurtosis=ku,
    )
    return {
        "n_periods": n,
        "cum_return": _safe_float(cum_ret),
        "net_sharpe_period": _safe_float(sr_period),
        "net_sharpe_ann": _safe_float(sr_ann),
        "sortino_ann": _safe_float(sortino_ann),
        "max_drawdown": _safe_float(max_dd),
        "psr": _safe_float(psr),
        "dsr": _safe_float(dsr),
    }


def _evaluate_binary_strategies(
    y_true: NDArray[np.float64],
    y_pred: NDArray[np.float64],
    *,
    is_vol_ratio: bool,
    stride: int = 5,
    cost_bps: float = ROUND_TRIP_COST_BPS,
    total_n_trials: int = 1,
) -> dict[str, Any]:
    """Evaluate Naive Directional vs Vol-Targeted 0.25x Kelly on non-overlapping 5d steps.

    Strictly causal sizing: win probability / win-loss ratio / realized volatility
    for each rebalance step ``t`` are estimated only from realized past steps
    ``< t`` (warmup defaults to modest neutral priors before 20 completed steps).
    """
    valid = np.isfinite(y_true) & np.isfinite(y_pred)
    yt = y_true[valid]
    yp = y_pred[valid]
    idx = np.arange(0, len(yt), max(1, int(stride)))
    yt_s = yt[idx]
    yp_s = yp[idx]
    n_s = len(yt_s)
    periods_per_year = 252.0 / float(max(1, stride))
    cost_frac = float(cost_bps) / 10000.0

    # Clamp extreme 5d move/ratio proxy to [-0.50, +0.50] to avoid >100% jump distortion.
    ret_proxy = np.clip(yt_s, -0.50, 0.50)

    naive_rets = np.zeros(n_s, dtype=np.float64)
    vt_rets = np.zeros(n_s, dtype=np.float64)
    prev_dir = 0
    weights_used: list[float] = []
    hist_raw_pnl: list[float] = []

    for i in range(n_s):
        direction = 1 if yp_s[i] > 0.0 else (-1 if yp_s[i] < 0.0 else 0)
        turnover = 1.0 if direction != prev_dir else 0.0
        raw_ret = float(direction) * float(ret_proxy[i])
        naive_net = raw_ret - turnover * cost_frac
        naive_rets[i] = max(-1.0, naive_net)

        # Strictly causal trailing window stats from completed steps < i
        if len(hist_raw_pnl) >= 12:
            arr_h = np.asarray(hist_raw_pnl[-60:], dtype=np.float64)
            wins = arr_h[arr_h > 0.0]
            losses = arr_h[arr_h < 0.0]
            p_win = float(wins.size) / float(arr_h.size)
            avg_w = float(np.mean(wins)) if wins.size > 0 else 0.01
            avg_l = float(abs(np.mean(losses))) if losses.size > 0 else 0.01
            wl_ratio = avg_w / max(1e-6, avg_l)
            rvol_ann = float(np.std(arr_h, ddof=1)) * math.sqrt(periods_per_year)
        else:
            p_win = 0.50
            wl_ratio = 1.0
            rvol_ann = 0.20

        w = volatility_targeted_kelly_size(
            p_win=p_win,
            win_loss_ratio=wl_ratio,
            realized_vol_ann=rvol_ann,
            target_vol_ann=TARGET_VOL_ANN,
            kelly_fraction=KELLY_FRACTION,
            max_weight=MAX_WEIGHT,
            max_loss_cap=MAX_LOSS_CAP,
        )
        # Fallback minimal probe weight during early positive-signal steps only when w == 0
        # is NOT applied — zero Kelly edge honestly stays flat (w = 0.0).
        weights_used.append(w)
        vt_net = w * raw_ret - (w * turnover * cost_frac)
        vt_rets[i] = max(-MAX_LOSS_CAP, vt_net)
        prev_dir = direction
        hist_raw_pnl.append(raw_ret)

    return {
        "proxy_type": "vol_ratio_proxy" if is_vol_ratio else "spread_or_excess_return",
        "rebalance_stride_days": stride,
        "round_trip_cost_bps": cost_bps,
        "naive_directional": _compute_return_stats(
            naive_rets, periods_per_year=periods_per_year, total_n_trials=total_n_trials
        ),
        "vol_targeted_kelly": {
            **_compute_return_stats(
                vt_rets, periods_per_year=periods_per_year, total_n_trials=total_n_trials
            ),
            "avg_weight": _safe_float(float(np.mean(weights_used)) if weights_used else 0.0),
            "max_loss_cap": MAX_LOSS_CAP,
            "target_vol_ann": TARGET_VOL_ANN,
            "kelly_fraction": KELLY_FRACTION,
        },
    }


def _evaluate_hazard_metrics(
    *,
    y_true: NDArray[np.int64],
    p_pred: NDArray[np.float64],
    p_m0: NDArray[np.float64],
    p_m1: NDArray[np.float64],
    months: Sequence[str],
    bluff_mask: NDArray[np.bool_],
    sig_mod: Any,
    frozen_top5_threshold: float | None = None,
) -> dict[str, Any]:
    yt = y_true.astype(np.int64)
    pp = _clip_prob(p_pred)
    pm0 = _clip_prob(p_m0)
    pm1 = _clip_prob(p_m1)
    n = int(yt.size)
    n_pos = int(yt.sum())
    pi = float(n_pos) / float(n) if n > 0 else 0.0
    both_classes = (n_pos > 0) and (n_pos < n)

    roc_auc = float(roc_auc_score(yt, pp)) if both_classes else None
    pr_auc = float(average_precision_score(yt, pp)) if both_classes else None
    pr_lift = (pr_auc / pi) if (pr_auc is not None and pi > 1e-9) else None

    brier = float(np.mean((pp - yt) ** 2))
    brier_m0 = float(np.mean((pm0 - yt) ** 2))
    bss_m0 = (1.0 - brier / brier_m0) if brier_m0 > 1e-12 else None
    ll = float(log_loss(yt, pp, labels=[0, 1]))

    # Top-5% alarm rate & bluff rejection rate
    thr = (
        float(frozen_top5_threshold)
        if frozen_top5_threshold is not None
        else float(np.quantile(pp, 0.95))
    )
    alarms = pp >= thr
    false_alarms = int(np.sum(alarms & (yt == 0)))
    n_theater_months = float(n) / 30.4375
    fa_per_tm = float(false_alarms) / max(1e-9, n_theater_months)
    recall_top5 = (float(np.sum(alarms & (yt == 1))) / float(n_pos)) if n_pos > 0 else None

    n_bluff = int(bluff_mask.sum())
    bluff_rejected = int(np.sum(bluff_mask & (~alarms)))
    bluff_reject_rate = (float(bluff_rejected) / float(n_bluff)) if n_bluff > 0 else None

    # Calibration diagnostics via pipeline.quant.significance
    cal_raw = sig_mod.calibration_diagnostics(yt, pp)
    ece = cal_raw["ece"]
    cox_int = cal_raw["cox_intercept"]
    cox_slope = cal_raw["cox_slope"]

    # Effective sample size
    n_eff_val = sig_mod.effective_sample_size(yt)

    # Paired calendar-month block-bootstrap ΔAUC vs M0 & M1
    boot_m0 = (
        sig_mod.paired_block_bootstrap_delta_auc(yt, pp, pm0, months, n_boot=1000, seed=42)
        if both_classes
        else None
    )
    boot_m1 = (
        sig_mod.paired_block_bootstrap_delta_auc(yt, pp, pm1, months, n_boot=1000, seed=42)
        if both_classes
        else None
    )

    # Diebold-Mariano HAC tests on Brier and LogLoss vs M0 & M1
    loss_b_m = (pp - yt) ** 2
    loss_b_0 = (pm0 - yt) ** 2
    loss_b_1 = (pm1 - yt) ** 2
    loss_l_m = -(yt * np.log(pp) + (1.0 - yt) * np.log(1.0 - pp))
    loss_l_0 = -(yt * np.log(pm0) + (1.0 - yt) * np.log(1.0 - pm0))
    loss_l_1 = -(yt * np.log(pm1) + (1.0 - yt) * np.log(1.0 - pm1))

    dm_b_0 = sig_mod.diebold_mariano_hac_test(loss_b_m, loss_b_0, max_lag=5)
    dm_b_1 = sig_mod.diebold_mariano_hac_test(loss_b_m, loss_b_1, max_lag=5)
    dm_l_0 = sig_mod.diebold_mariano_hac_test(loss_l_m, loss_l_0, max_lag=5)
    dm_l_1 = sig_mod.diebold_mariano_hac_test(loss_l_m, loss_l_1, max_lag=5)

    return {
        "n_obs": n,
        "n_pos": n_pos,
        "prevalence": _safe_float(pi),
        "n_eff": _safe_float(n_eff_val),
        "roc_auc": _safe_float(roc_auc),
        "pr_auc": _safe_float(pr_auc),
        "pr_auc_lift": _safe_float(pr_lift),
        "brier_score": _safe_float(brier),
        "bss_vs_m0": _safe_float(bss_m0),
        "log_loss": _safe_float(ll),
        "ece": _safe_float(ece),
        "cox_intercept": _safe_float(cox_int),
        "cox_slope": _safe_float(cox_slope),
        "top5pct_threshold": _safe_float(thr),
        "top5pct_recall": _safe_float(recall_top5),
        "false_alarms_per_theater_month": _safe_float(fa_per_tm),
        "bluff_n": n_bluff,
        "bluff_rejection_rate_top5pct": _safe_float(bluff_reject_rate),
        "delta_auc_vs_m0": _safe_float(boot_m0["delta_auc"]) if boot_m0 is not None else None,
        "p_delta_auc_vs_m0": (
            _safe_float(boot_m0["p_value_two_sided"]) if boot_m0 is not None else None
        ),
        "p_one_sided_auc_vs_m0": (
            _safe_float(boot_m0["p_value_one_sided"]) if boot_m0 is not None else None
        ),
        "delta_auc_vs_m1": _safe_float(boot_m1["delta_auc"]) if boot_m1 is not None else None,
        "p_delta_auc_vs_m1": (
            _safe_float(boot_m1["p_value_two_sided"]) if boot_m1 is not None else None
        ),
        "p_one_sided_auc_vs_m1": (
            _safe_float(boot_m1["p_value_one_sided"]) if boot_m1 is not None else None
        ),
        "dm_brier_stat_vs_m0": _safe_float(dm_b_0["dm_stat"]),
        "dm_brier_p_vs_m0": _safe_float(dm_b_0["p_value_two_sided"]),
        "dm_brier_p_imp_vs_m0": _safe_float(dm_b_0["p_value_one_sided_improve"]),
        "dm_brier_stat_vs_m1": _safe_float(dm_b_1["dm_stat"]),
        "dm_brier_p_vs_m1": _safe_float(dm_b_1["p_value_two_sided"]),
        "dm_brier_p_imp_vs_m1": _safe_float(dm_b_1["p_value_one_sided_improve"]),
        "dm_logloss_stat_vs_m0": _safe_float(dm_l_0["dm_stat"]),
        "dm_logloss_p_vs_m0": _safe_float(dm_l_0["p_value_two_sided"]),
        "dm_logloss_p_imp_vs_m0": _safe_float(dm_l_0["p_value_one_sided_improve"]),
        "dm_logloss_stat_vs_m1": _safe_float(dm_l_1["dm_stat"]),
        "dm_logloss_p_vs_m1": _safe_float(dm_l_1["p_value_two_sided"]),
        "dm_logloss_p_imp_vs_m1": _safe_float(dm_l_1["p_value_one_sided_improve"]),
    }


def _fit_predict_hazard_fold(
    model_name: str,
    *,
    models_mod: Any,
    x_m1_tr: NDArray[np.float64],
    x_m1_va: NDArray[np.float64],
    x_osint_tr: NDArray[np.float64],
    x_osint_va: NDArray[np.float64],
    x_comb_tr: NDArray[np.float64],
    x_comb_va: NDArray[np.float64],
    y_tr: NDArray[np.int64],
    theaters_tr: Sequence[str],
    theaters_va: Sequence[str],
    p_m1_tr: NDArray[np.float64] | None = None,
    p_m1_va: NDArray[np.float64] | None = None,
) -> tuple[NDArray[np.float64], Any]:
    if model_name == "M0_CLIMATOLOGY_PRIOR":
        m = models_mod.M0ClimatologyPrior()
        m.fit(x_m1_tr, y_tr, theaters=list(theaters_tr))
        return _clip_prob(m.predict_proba(x_m1_va, theaters=list(theaters_va))), m

    if model_name == "M1_ARM_A_MACRO_PRICE":
        m = models_mod.M1ArmAMacroPrice(feature_names=MACRO_CROSS_ASSET_FEATURES)
        m.fit(x_m1_tr, y_tr)
        return _clip_prob(m.predict_proba(x_m1_va)), m

    if model_name == "M2_SPARSE_L2_LINEAR_V4_2":
        m = models_mod.M2SparseL2LinearV42(feature_names=COMBINED_V4_2_FEATURES)
        m.fit(x_comb_tr, y_tr)
        return _clip_prob(m.predict_proba(x_comb_va)), m

    if model_name == "M3_MONOTONIC_SHALLOW_LGBM":
        m_constraints = [MONOTONE_CONSTRAINTS_V4_2[f] for f in COMBINED_V4_2_FEATURES]
        m = models_mod.M3MonotonicShallowLGBM(
            feature_names=COMBINED_V4_2_FEATURES,
            monotone_constraints=m_constraints,
        )
        m.fit(x_comb_tr, y_tr)
        return _clip_prob(m.predict_proba(x_comb_va)), m

    if model_name == "M4_NESTED_LOG_ODDS_STACKER":
        if p_m1_tr is None or p_m1_va is None:
            raise ValueError("M4NestedLogOddsStacker requires p_m1_tr and p_m1_va")
        m = models_mod.M4NestedLogOddsStacker(
            feature_names=OSINT_PHYSICAL_RESIDUAL_FEATURES
        )
        m.fit(x_osint_tr, y_tr, p_m1_tr)
        return _clip_prob(m.predict_proba(x_osint_va, p_m1_va)), m

    raise ValueError(f"Unknown hazard model: {model_name}")


def _fit_predict_continuous_fold(
    model_name: str,
    *,
    models_mod: Any,
    x_tr: NDArray[np.float64],
    y_tr: NDArray[np.float64],
    x_va: NDArray[np.float64],
    feature_names: Sequence[str],
) -> tuple[NDArray[np.float64], NDArray[np.float64] | None, NDArray[np.float64] | None]:
    valid = np.isfinite(y_tr)
    x_tr_c = x_tr[valid]
    y_tr_c = y_tr[valid]
    if x_tr_c.shape[0] < 25:
        mean_fill = float(np.mean(y_tr_c)) if y_tr_c.size > 0 else 0.0
        return np.full(x_va.shape[0], mean_fill, dtype=np.float64), None, None

    is_lgbm = model_name == "M3_MONOTONIC_SHALLOW_LGBM"
    mono = (
        [MONOTONE_CONSTRAINTS_V4_2.get(f, 0) for f in feature_names]
        if is_lgbm
        else None
    )
    res = models_mod.fit_predict_regression_cqr(
        x_tr_c,
        y_tr_c,
        x_va,
        model_kind="lgbm_mono" if is_lgbm else "ridge",
        monotone_constraints=mono,
        cqr_alpha=round(1.0 - CQR_NOMINAL, 6),
        cal_fraction=0.25,
        random_state=42,
    )
    y_hat = np.asarray(res["y_pred"], dtype=np.float64).reshape(-1)
    q_lo = np.asarray(res["cqr_low"], dtype=np.float64).reshape(-1)
    q_hi = np.asarray(res["cqr_high"], dtype=np.float64).reshape(-1)
    return y_hat, q_lo, q_hi


def _evaluate_2026_continuity(
    *,
    event_panel_path: Path,
    hazard_rows: Sequence[Mapping[str, Any]],
    v32_report_path: Path,
    v41_report_path: Path,
    frozen_models: Mapping[str, Any],
) -> dict[str, Any]:
    """Compare v3.2 c385414 vs v4.1 e3c7a26 vs v4.2 on the 14 locked 2026 cases."""
    out: dict[str, Any] = {
        "n_cases": 0,
        "reference_rows": [],
        "v4_2_rows": [],
        "case_level_predictions": [],
    }

    if v32_report_path.exists():
        v32 = json.loads(v32_report_path.read_text(encoding="utf-8"))
        for row in v32.get("matrix") or []:
            arm = str(row.get("arm") or "")
            if arm in (
                "v3_0f2ef5e_det (ref)",
                "country_mean_std (prop + pfx>=0.25%)",
                "qwen_bd(country_mu, prop+pfx>=0.25%)",
            ):
                out["reference_rows"].append(
                    {
                        "source": "v3.2_c385414",
                        "arm": arm,
                        "roc_auc": row.get("auc_peak"),
                        "brier_score": row.get("brier"),
                        "bss_050": row.get("bss_050"),
                        "log_loss": row.get("log_loss"),
                    }
                )

    if v41_report_path.exists():
        v41 = json.loads(v41_report_path.read_text(encoding="utf-8"))
        blind = (v41.get("blind_2020_2025_to_2026_holdout") or {}).get("arms") or []
        for row in blind:
            m = row.get("metrics") or {}
            out["reference_rows"].append(
                {
                    "source": "v4.1_e3c7a26",
                    "arm": f"v4.1::{row.get('arm_name')}",
                    "roc_auc": m.get("roc_auc"),
                    "brier_score": m.get("brier_score"),
                    "bss_050": m.get("bss"),
                    "log_loss": m.get("log_loss"),
                }
            )

    if not event_panel_path.exists():
        out["status"] = "EVENT_PANEL_MISSING"
        return out

    ev_rows = pq.read_table(event_panel_path).to_pylist()
    cases_26 = [r for r in ev_rows if bool(r.get("is_2026_benchmark"))]
    idx_hp: dict[tuple[str, str], Mapping[str, Any]] = {
        (str(r["theater"]), str(r["date"])[:10]): r for r in hazard_rows
    }

    matched: list[dict[str, Any]] = []
    labels: list[int] = []
    case_ids: list[str] = []
    for c in cases_26:
        th = str(c.get("theater") or "")
        dt_s = str(c.get("t0_utc") or "")[:10]
        hp = idx_hp.get((th, dt_s))
        if hp is None:
            logger.warning("2026 benchmark case not matched in hazard panel: (%s, %s)", th, dt_s)
            continue
        matched.append(dict(hp))
        labels.append(int(c.get("label") or 0))
        case_ids.append(str(c.get("event_id") or c.get("name") or f"{th}_{dt_s}"))

    out["n_cases"] = len(matched)
    if len(matched) < 2:
        out["status"] = "INSUFFICIENT_MATCHED_CASES"
        return out

    y_arr = np.asarray(labels, dtype=np.int64)
    theaters = [str(r["theater"]) for r in matched]
    x_m1 = _to_float_matrix(matched, MACRO_CROSS_ASSET_FEATURES)
    x_osint = _to_float_matrix(matched, OSINT_PHYSICAL_RESIDUAL_FEATURES)
    x_comb = _to_float_matrix(matched, COMBINED_V4_2_FEATURES)

    preds_by_model: dict[str, NDArray[np.float64]] = {}
    p_m1_26: NDArray[np.float64] | None = None
    for m_name in HAZARD_MODELS:
        model = frozen_models.get(m_name)
        if model is None:
            continue
        if m_name == "M0_CLIMATOLOGY_PRIOR":
            p = _clip_prob(model.predict_proba(x_m1, theaters=theaters))
        elif m_name == "M1_ARM_A_MACRO_PRICE":
            p = _clip_prob(model.predict_proba(x_m1))
            p_m1_26 = p
        elif m_name in ("M2_SPARSE_L2_LINEAR_V4_2", "M3_MONOTONIC_SHALLOW_LGBM"):
            p = _clip_prob(model.predict_proba(x_comb))
        elif m_name == "M4_NESTED_LOG_ODDS_STACKER":
            if p_m1_26 is None:
                continue
            p = _clip_prob(model.predict_proba(x_osint, p_m1_26))
        else:
            continue
        preds_by_model[m_name] = p
        both = 0 < int(y_arr.sum()) < len(y_arr)
        brier = float(np.mean((p - y_arr) ** 2))
        out["v4_2_rows"].append(
            {
                "source": "v4.2_breakthrough",
                "arm": f"v4.2::{m_name}",
                "roc_auc": _safe_float(roc_auc_score(y_arr, p) if both else None),
                "brier_score": _safe_float(brier),
                "bss_050": _safe_float(1.0 - brier / 0.25),
                "log_loss": _safe_float(log_loss(y_arr, _clip_prob(p), labels=[0, 1])),
            }
        )

    for i, cid in enumerate(case_ids):
        rec: dict[str, Any] = {
            "case_id": cid,
            "theater": theaters[i],
            "date": str(matched[i]["date"])[:10],
            "label": int(y_arr[i]),
        }
        for m_name, p in preds_by_model.items():
            rec[m_name] = _safe_float(p[i])
        out["case_level_predictions"].append(rec)

    out["status"] = "OK"
    return out


def _render_markdown(report: Mapping[str, Any]) -> str:
    lines: list[str] = [
        "# Neton v4.2 — BREAKTHROUGH Ablation Report",
        "",
        f"- **Generated (UTC):** `{report['generated_at_utc']}`",
        f"- **Git Hash:** `{report['git_hash']}`",
        f"- **Prior `n_trials`:** `{report['registry_accounting']['prior_n_trials']}` "
        f"→ **Final `n_trials`:** `{report['registry_accounting']['final_n_trials']}`",
        f"- **DEV rows:** `{report['data_summary']['dev_rows']}` "
        f"| **SEALED_HOLDOUT_2026 rows:** `{report['data_summary']['holdout_rows']}`",
        f"- **Unique daily continuous rows:** DEV `{report['data_summary']['dev_unique_dates']}` "
        f"| HOLDOUT `{report['data_summary']['holdout_unique_dates']}`",
        f"- **Leaked features excluded:** `{', '.join(sorted(FORBIDDEN_LEAKED_FEATURES))}`",
        "",
        "## 1. Stage A — Hazard Models (`DEV_WALKFORWARD`, `onset_next_7d` primary)",
        "",
        "| Target | Model | AUC | PR-AUC | Lift | Brier | BSS vs M0 "
        "| LogLoss | ECE | FA/TM | ΔAUC vs M0 (p) | ΔAUC vs M1 (p) | Bluff Rej | Verdict |",
        "| :--- | :--- | ---: | ---: | ---: | ---: | ---: "
        "| ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
    ]
    for tgt, m_map in (report.get("stage_a_hazard") or {}).items():
        for m_name, info in m_map.items():
            mt = info["metrics"]
            lines.append(
                f"| `{tgt}` | `{m_name}` | {mt['roc_auc']} | {mt['pr_auc']} | "
                f"{mt['pr_auc_lift']} | {mt['brier_score']} | {mt['bss_vs_m0']} | "
                f"{mt['log_loss']} | {mt['ece']} | {mt['false_alarms_per_theater_month']} | "
                f"{mt['delta_auc_vs_m0']} ({mt['p_delta_auc_vs_m0']}) | "
                f"{mt['delta_auc_vs_m1']} ({mt['p_delta_auc_vs_m1']}) | "
                f"{mt['bluff_rejection_rate_top5pct']} | `{info['verdict']}` |"
            )

    lines.extend(
        [
            "",
            "## 2. Stage A — Continuous Volatility & Spread Targets (1 Row / Date)",
            "",
            "| Target | Model | Spearman IC | NW t (p) | R²_OOS | CQR Cov "
            "| Naive Sharpe | VT-Kelly Sharpe | VT-Kelly DSR | Verdict |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |",
        ]
    )
    for tgt, m_map in (report.get("stage_a_continuous") or {}).items():
        for m_name, info in m_map.items():
            mt = info["metrics"]
            st = info["strategies"]
            ns = st["naive_directional"]["net_sharpe_ann"]
            vt = st["vol_targeted_kelly"]
            lines.append(
                f"| `{tgt}` | `{m_name}` | {mt['spearman_ic']} | "
                f"{mt['nw_t_stat']} ({mt['nw_p_value']}) | {mt['r2_oos']} | "
                f"{mt['cqr_coverage']} | {ns} | {vt['net_sharpe_ann']} | "
                f"{vt['dsr']} | `{info['verdict']}` |"
            )

    lines.extend(
        [
            "",
            "## 3. Stage B — `SEALED_HOLDOUT_2026` (Frozen, Single-Pass)",
            "",
            "### 3.1 Hazard Holdout (`onset_next_7d`)",
            "| Model | AUC | PR-AUC | Brier | BSS vs M0 | LogLoss | Bluff Rej |",
            "| :--- | ---: | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    ho_haz_7d = (report.get("stage_b_holdout_hazard") or {}).get("onset_next_7d") or {}
    for m_name, mt in ho_haz_7d.items():
        lines.append(
            f"| `{m_name}` | {mt['roc_auc']} | {mt['pr_auc']} | {mt['brier_score']} | "
            f"{mt['bss_vs_m0']} | {mt['log_loss']} | {mt['bluff_rejection_rate_top5pct']} |"
        )

    lines.extend(
        [
            "",
            "### 3.2 Continuous Holdout (Unique 2026 Dates)",
            "| Target | Model | Spearman IC | NW t (p) | R²_OOS | CQR Cov | VT-Kelly Sharpe |",
            "| :--- | :--- | ---: | ---: | ---: | ---: | ---: |",
        ]
    )
    for tgt, m_map in (report.get("stage_b_holdout_continuous") or {}).items():
        for m_name, info in m_map.items():
            mt = info["metrics"]
            vt = info["strategies"]["vol_targeted_kelly"]
            lines.append(
                f"| `{tgt}` | `{m_name}` | {mt['spearman_ic']} | "
                f"{mt['nw_t_stat']} ({mt['nw_p_value']}) | {mt['r2_oos']} | "
                f"{mt['cqr_coverage']} | {vt['net_sharpe_ann']} |"
            )

    lines.extend(
        [
            "",
            "### 3.3 14 Locked 2026 Strike-vs-Postponed Continuity",
            "| Source | Arm | ROC-AUC | Brier | BSS vs 0.50 | LogLoss |",
            "| :--- | :--- | ---: | ---: | ---: | ---: |",
        ]
    )
    cont = report.get("stage_b_2026_continuity") or {}
    for row in [*cont.get("reference_rows", []), *cont.get("v4_2_rows", [])]:
        lines.append(
            f"| `{row['source']}` | `{row['arm']}` | {row['roc_auc']} | "
            f"{row['brier_score']} | {row['bss_050']} | {row['log_loss']} |"
        )

    lines.extend(
        [
            "",
            "## 4. Promotion Verdicts",
            "",
            "| Group | Target | Best Model | Verdict |",
            "| :--- | :--- | :--- | :--- |",
        ]
    )
    for item in report.get("promotion_summary") or []:
        lines.append(
            f"| `{item['group']}` | `{item['target']}` | `{item['model']}` | `{item['verdict']}` |"
        )
    lines.append("")
    return "\n".join(lines)


def run_breakthrough_ablation(
    *,
    hazard_panel_path: Path,
    event_panel_path: Path,
    v32_report_path: Path,
    v41_report_path: Path,
    registry_parquet: Path,
    out_json: Path,
    out_md: Path,
    dsn: str | None = None,
    n_splits: int = 5,
    purge_days: int = 10,
    embargo_days: int = 20,
) -> dict[str, Any]:
    """Execute the single-pass pre-registered v4.2 breakthrough ablation."""
    _assert_no_leaked_features()

    # Imported lazily so module can be linted/inspected while Wave 2 siblings compile.
    from pipeline.quant import models_v4_2 as models_mod
    from pipeline.quant import significance as sig_mod

    git_hash = _git_short_hash()
    reg_info = _read_prior_n_trials(registry_parquet, dsn)
    trial_counter = reg_info["prior_n_trials"]
    # Expected total trials after logging all Stage A model/target combos:
    planned_trials = (
        len(HAZARD_TARGETS) * len(HAZARD_MODELS)
        + len(CONTINUOUS_TARGETS) * len(CONTINUOUS_MODELS)
    )
    final_expected_trials = trial_counter + planned_trials

    all_rows = pq.read_table(hazard_panel_path).to_pylist()
    dev_all = [r for r in all_rows if str(r.get("split")) == "DEV_WALKFORWARD"]
    ho_all = [r for r in all_rows if str(r.get("split")) == "SEALED_HOLDOUT_2026"]

    dev_haz = [r for r in dev_all if not bool(r.get("in_refractory_7d"))]
    ho_haz = [r for r in ho_all if not bool(r.get("in_refractory_7d"))]
    dev_haz.sort(key=lambda r: (str(r["date"]), str(r["theater"])))
    ho_haz.sort(key=lambda r: (str(r["date"]), str(r["theater"])))

    dev_dates = [_parse_date(r["date"]) for r in dev_haz]
    haz_splits = build_date_walkforward_splits(
        dev_dates, n_splits=n_splits, purge_days=purge_days, embargo_days=embargo_days
    )

    dev_daily = deduplicate_panel_to_unique_dates(dev_all)
    ho_daily = deduplicate_panel_to_unique_dates(ho_all)
    daily_splits = build_date_walkforward_splits(
        [_parse_date(r["date"]) for r in dev_daily],
        n_splits=n_splits,
        purge_days=purge_days,
        embargo_days=embargo_days,
    )

    # Precompute hazard feature matrices
    x_dev_m1 = _to_float_matrix(dev_haz, MACRO_CROSS_ASSET_FEATURES)
    x_dev_osint = _to_float_matrix(dev_haz, OSINT_PHYSICAL_RESIDUAL_FEATURES)
    x_dev_comb = _to_float_matrix(dev_haz, COMBINED_V4_2_FEATURES)
    th_dev = [str(r["theater"]) for r in dev_haz]
    mo_dev = [str(r["date"])[:7] for r in dev_haz]
    bluff_dev = np.asarray(
        [int(r.get("bluff_deescalation_day") or 0) == 1 for r in dev_haz], dtype=bool
    )

    x_ho_m1 = _to_float_matrix(ho_haz, MACRO_CROSS_ASSET_FEATURES)
    x_ho_osint = _to_float_matrix(ho_haz, OSINT_PHYSICAL_RESIDUAL_FEATURES)
    x_ho_comb = _to_float_matrix(ho_haz, COMBINED_V4_2_FEATURES)
    th_ho = [str(r["theater"]) for r in ho_haz]
    mo_ho = [str(r["date"])[:7] for r in ho_haz]
    bluff_ho = np.asarray(
        [int(r.get("bluff_deescalation_day") or 0) == 1 for r in ho_haz], dtype=bool
    )

    # ------------------------------------------------------------------
    # Stage A — Hazard Walk-Forward CV
    # ------------------------------------------------------------------
    stage_a_hazard: dict[str, dict[str, Any]] = {}
    stage_b_hazard: dict[str, dict[str, Any]] = {}
    frozen_primary_models: dict[str, Any] = {}
    frozen_top5_thresholds: dict[tuple[str, str], float] = {}
    pending_records: list[tuple[ExperimentRecord, str]] = []

    for tgt in HAZARD_TARGETS:
        y_dev = _to_int_vector(dev_haz, tgt)
        y_ho = _to_int_vector(ho_haz, tgt)
        oof_preds: dict[str, NDArray[np.float64]] = {
            m: np.full(len(dev_haz), np.nan, dtype=np.float64) for m in HAZARD_MODELS
        }

        # Collect OOF M1 logits on train folds via chronological pass for M4 offset
        for tr_idx, va_idx, _meta in haz_splits:
            th_tr = [th_dev[i] for i in tr_idx]
            th_va = [th_dev[i] for i in va_idx]
            p_m1_va, m1_fold = _fit_predict_hazard_fold(
                "M1_ARM_A_MACRO_PRICE",
                models_mod=models_mod,
                x_m1_tr=x_dev_m1[tr_idx],
                x_m1_va=x_dev_m1[va_idx],
                x_osint_tr=x_dev_osint[tr_idx],
                x_osint_va=x_dev_osint[va_idx],
                x_comb_tr=x_dev_comb[tr_idx],
                x_comb_va=x_dev_comb[va_idx],
                y_tr=y_dev[tr_idx],
                theaters_tr=th_tr,
                theaters_va=th_va,
            )
            oof_preds["M1_ARM_A_MACRO_PRICE"][va_idx] = p_m1_va
            p_m1_tr_fold = _clip_prob(m1_fold.predict_proba(x_dev_m1[tr_idx]))

            for m_name in HAZARD_MODELS:
                if m_name == "M1_ARM_A_MACRO_PRICE":
                    continue
                p_va, _ = _fit_predict_hazard_fold(
                    m_name,
                    models_mod=models_mod,
                    x_m1_tr=x_dev_m1[tr_idx],
                    x_m1_va=x_dev_m1[va_idx],
                    x_osint_tr=x_dev_osint[tr_idx],
                    x_osint_va=x_dev_osint[va_idx],
                    x_comb_tr=x_dev_comb[tr_idx],
                    x_comb_va=x_dev_comb[va_idx],
                    y_tr=y_dev[tr_idx],
                    theaters_tr=th_tr,
                    theaters_va=th_va,
                    p_m1_tr=p_m1_tr_fold if m_name == "M4_NESTED_LOG_ODDS_STACKER" else None,
                    p_m1_va=p_m1_va if m_name == "M4_NESTED_LOG_ODDS_STACKER" else None,
                )
                oof_preds[m_name][va_idx] = p_va

        # Evaluate only on rows covered by OOF validation folds
        oof_mask = np.isfinite(oof_preds["M0_CLIMATOLOGY_PRIOR"])
        for m_name in HAZARD_MODELS:
            oof_mask &= np.isfinite(oof_preds[m_name])

        yt_oof = y_dev[oof_mask]
        pm0_oof = oof_preds["M0_CLIMATOLOGY_PRIOR"][oof_mask]
        pm1_oof = oof_preds["M1_ARM_A_MACRO_PRICE"][oof_mask]
        mo_oof = [mo_dev[i] for i in np.flatnonzero(oof_mask)]
        bluff_oof = bluff_dev[oof_mask]

        # Stage B: refit frozen model ONCE on full DEV_WALKFORWARD, predict on SEALED_HOLDOUT_2026
        ho_preds: dict[str, NDArray[np.float64]] = {}
        full_m1_pred_ho, full_m1_model = _fit_predict_hazard_fold(
            "M1_ARM_A_MACRO_PRICE",
            models_mod=models_mod,
            x_m1_tr=x_dev_m1,
            x_m1_va=x_ho_m1,
            x_osint_tr=x_dev_osint,
            x_osint_va=x_ho_osint,
            x_comb_tr=x_dev_comb,
            x_comb_va=x_ho_comb,
            y_tr=y_dev,
            theaters_tr=th_dev,
            theaters_va=th_ho,
        )
        ho_preds["M1_ARM_A_MACRO_PRICE"] = full_m1_pred_ho
        full_p_m1_tr = _clip_prob(full_m1_model.predict_proba(x_dev_m1))
        if tgt == "onset_next_7d":
            frozen_primary_models["M1_ARM_A_MACRO_PRICE"] = full_m1_model

        for m_name in HAZARD_MODELS:
            if m_name == "M1_ARM_A_MACRO_PRICE":
                continue
            p_ho, full_model = _fit_predict_hazard_fold(
                m_name,
                models_mod=models_mod,
                x_m1_tr=x_dev_m1,
                x_m1_va=x_ho_m1,
                x_osint_tr=x_dev_osint,
                x_osint_va=x_ho_osint,
                x_comb_tr=x_dev_comb,
                x_comb_va=x_ho_comb,
                y_tr=y_dev,
                theaters_tr=th_dev,
                theaters_va=th_ho,
                p_m1_tr=full_p_m1_tr if m_name == "M4_NESTED_LOG_ODDS_STACKER" else None,
                p_m1_va=full_m1_pred_ho if m_name == "M4_NESTED_LOG_ODDS_STACKER" else None,
            )
            ho_preds[m_name] = p_ho
            if tgt == "onset_next_7d":
                frozen_primary_models[m_name] = full_model

        stage_a_hazard[tgt] = {}
        stage_b_hazard[tgt] = {}
        for m_name in HAZARD_MODELS:
            mt_a = _evaluate_hazard_metrics(
                y_true=yt_oof,
                p_pred=oof_preds[m_name][oof_mask],
                p_m0=pm0_oof,
                p_m1=pm1_oof,
                months=mo_oof,
                bluff_mask=bluff_oof,
                sig_mod=sig_mod,
            )
            frozen_thr = float(mt_a["top5pct_threshold"] or 0.5)
            frozen_top5_thresholds[(tgt, m_name)] = frozen_thr
            mt_b = _evaluate_hazard_metrics(
                y_true=y_ho,
                p_pred=ho_preds[m_name],
                p_m0=ho_preds["M0_CLIMATOLOGY_PRIOR"],
                p_m1=ho_preds["M1_ARM_A_MACRO_PRICE"],
                months=mo_ho,
                bluff_mask=bluff_ho,
                sig_mod=sig_mod,
                frozen_top5_threshold=frozen_thr,
            )

            p_vs_m0 = mt_a["p_delta_auc_vs_m0"]
            d_vs_m0 = mt_a["delta_auc_vs_m0"]
            bss_a = mt_a["bss_vs_m0"]
            ho_auc = mt_b["roc_auc"]
            osint_lift_p = mt_a["p_delta_auc_vs_m1"]
            if (
                m_name != "M0_CLIMATOLOGY_PRIOR"
                and p_vs_m0 is not None
                and d_vs_m0 is not None
                and bss_a is not None
                and p_vs_m0 < 0.05
                and d_vs_m0 > 0.0
                and bss_a > 0.0
                and (ho_auc is None or ho_auc > 0.50)
            ):
                verdict = "PROMOTED"
                exp_status = ExperimentStatus.PROMOTED_DEFAULT
            elif m_name == "M0_CLIMATOLOGY_PRIOR":
                verdict = "BASELINE_CLIMATOLOGY"
                exp_status = ExperimentStatus.BENCHMARK_ARM
            else:
                verdict = "CEILING_HIT_NOT_PROMOTED"
                exp_status = ExperimentStatus.REJECTED_BY_ABLATION

            stage_a_hazard[tgt][m_name] = {
                "metrics": mt_a,
                "osint_lift_significant_vs_m1": bool(
                    osint_lift_p is not None
                    and mt_a["delta_auc_vs_m1"] is not None
                    and osint_lift_p < 0.05
                    and mt_a["delta_auc_vs_m1"] > 0.0
                ),
                "verdict": verdict,
            }
            stage_b_hazard[tgt][m_name] = mt_b

            trial_counter += 1
            feats = (
                []
                if m_name == "M0_CLIMATOLOGY_PRIOR"
                else list(
                    MACRO_CROSS_ASSET_FEATURES
                    if m_name == "M1_ARM_A_MACRO_PRICE"
                    else OSINT_PHYSICAL_RESIDUAL_FEATURES
                    if m_name == "M4_NESTED_LOG_ODDS_STACKER"
                    else COMBINED_V4_2_FEATURES
                )
            )
            rec = ExperimentRecord(
                experiment_id=_make_experiment_id(m_name, tgt, trial_counter),
                created_at_utc=datetime.now(UTC),
                git_hash=git_hash,
                arm_name=m_name,
                model_family=f"v4_2_hazard_{m_name.lower()}",
                target_name=tgt,
                feature_list=feats,
                hyperparams_json={
                    "n_splits": n_splits,
                    "purge_days": purge_days,
                    "embargo_days": embargo_days,
                    "verdict": verdict,
                    "holdout_roc_auc": mt_b["roc_auc"],
                    "holdout_bss_vs_m0": mt_b["bss_vs_m0"],
                    "p_delta_auc_vs_m0": mt_a["p_delta_auc_vs_m0"],
                    "p_delta_auc_vs_m1": mt_a["p_delta_auc_vs_m1"],
                },
                n_folds=len(haz_splits),
                n_episodes=int(yt_oof.sum()),
                n_trials_cumulative=trial_counter,
                roc_auc=mt_a["roc_auc"],
                pr_auc=mt_a["pr_auc"],
                brier_score=mt_a["brier_score"],
                bss=mt_a["bss_vs_m0"],
                log_loss=mt_a["log_loss"],
                status=exp_status,
                notes=f"v4.2 breakthrough DEV+HOLDOUT | verdict={verdict}",
            )
            pending_records.append((rec, tgt))

    # ------------------------------------------------------------------
    # Stage A & B — Continuous Volatility & Spread Targets (1 Row / Date)
    # ------------------------------------------------------------------
    x_dd_m1 = _to_float_matrix(dev_daily, MACRO_CROSS_ASSET_FEATURES)
    x_dd_comb = _to_float_matrix(dev_daily, COMBINED_V4_2_FEATURES)
    x_hd_m1 = _to_float_matrix(ho_daily, MACRO_CROSS_ASSET_FEATURES)
    x_hd_comb = _to_float_matrix(ho_daily, COMBINED_V4_2_FEATURES)

    stage_a_cont: dict[str, dict[str, Any]] = {}
    stage_b_cont: dict[str, dict[str, Any]] = {}

    for tgt in CONTINUOUS_TARGETS:
        y_dev_c = _to_float_vector(dev_daily, tgt)
        y_ho_c = _to_float_vector(ho_daily, tgt)
        is_vol = tgt in VOL_RATIO_TARGETS
        stage_a_cont[tgt] = {}
        stage_b_cont[tgt] = {}

        for m_name in CONTINUOUS_MODELS:
            feats = (
                MACRO_CROSS_ASSET_FEATURES
                if m_name == "M1_ARM_A_MACRO_PRICE"
                else COMBINED_V4_2_FEATURES
            )
            x_d = x_dd_m1 if m_name == "M1_ARM_A_MACRO_PRICE" else x_dd_comb
            x_h = x_hd_m1 if m_name == "M1_ARM_A_MACRO_PRICE" else x_hd_comb

            oof_pred = np.full(len(dev_daily), np.nan, dtype=np.float64)
            oof_base = np.full(len(dev_daily), np.nan, dtype=np.float64)
            oof_lo = np.full(len(dev_daily), np.nan, dtype=np.float64)
            oof_hi = np.full(len(dev_daily), np.nan, dtype=np.float64)

            for tr_idx, va_idx, _meta in daily_splits:
                tr_y_fin = y_dev_c[tr_idx][np.isfinite(y_dev_c[tr_idx])]
                oof_base[va_idx] = float(np.mean(tr_y_fin)) if tr_y_fin.size > 0 else 0.0
                yh, ql, qh = _fit_predict_continuous_fold(
                    m_name,
                    models_mod=models_mod,
                    x_tr=x_d[tr_idx],
                    y_tr=y_dev_c[tr_idx],
                    x_va=x_d[va_idx],
                    feature_names=feats,
                )
                oof_pred[va_idx] = yh
                if ql is not None and qh is not None:
                    oof_lo[va_idx] = ql
                    oof_hi[va_idx] = qh

            valid_a = np.isfinite(oof_pred) & np.isfinite(y_dev_c)
            ya = y_dev_c[valid_a]
            pa = oof_pred[valid_a]
            ba = oof_base[valid_a]
            sse_m = float(np.sum((ya - pa) ** 2))
            sse_b = float(np.sum((ya - ba) ** 2))
            r2_oos_a = (1.0 - sse_m / sse_b) if sse_b > 1e-12 else None

            ic_raw_a = sig_mod.spearman_ic_with_nw_tstat(ya, pa, max_lag=5)
            ic_a = ic_raw_a["ic"]
            nw_t_a = ic_raw_a["nw_tstat"]
            nw_p_a = ic_raw_a["p_value_two_sided"]

            cqr_cov_a: float | None = None
            cqr_w_a: float | None = None
            cov_mask_a = valid_a & np.isfinite(oof_lo) & np.isfinite(oof_hi)
            if np.any(cov_mask_a):
                cqr_cov_a = float(
                    np.mean(
                        (y_dev_c[cov_mask_a] >= oof_lo[cov_mask_a])
                        & (y_dev_c[cov_mask_a] <= oof_hi[cov_mask_a])
                    )
                )
                cqr_w_a = float(np.mean(oof_hi[cov_mask_a] - oof_lo[cov_mask_a]))

            strat_a = _evaluate_binary_strategies(
                ya,
                pa,
                is_vol_ratio=is_vol,
                stride=5,
                cost_bps=ROUND_TRIP_COST_BPS,
                total_n_trials=final_expected_trials,
            )

            # Stage B: frozen fit on full DEV unique dates -> blind predict 2026
            dev_fin = y_dev_c[np.isfinite(y_dev_c)]
            dev_mean_base = float(np.mean(dev_fin)) if dev_fin.size > 0 else 0.0
            ph_raw, ql_h, qh_h = _fit_predict_continuous_fold(
                m_name,
                models_mod=models_mod,
                x_tr=x_d,
                y_tr=y_dev_c,
                x_va=x_h,
                feature_names=feats,
            )
            valid_b = np.isfinite(ph_raw) & np.isfinite(y_ho_c)
            yb = y_ho_c[valid_b]
            pb = ph_raw[valid_b]
            sse_mb = float(np.sum((yb - pb) ** 2))
            sse_bb = float(np.sum((yb - dev_mean_base) ** 2))
            r2_oos_b = (1.0 - sse_mb / sse_bb) if sse_bb > 1e-12 else None
            ic_raw_b = sig_mod.spearman_ic_with_nw_tstat(yb, pb, max_lag=5) if yb.size >= 10 else {}
            ic_b = ic_raw_b.get("ic")
            nw_t_b = ic_raw_b.get("nw_tstat")
            nw_p_b = ic_raw_b.get("p_value_two_sided")

            cqr_cov_b: float | None = None
            if ql_h is not None and qh_h is not None and np.any(valid_b):
                cqr_cov_b = float(
                    np.mean((yb >= ql_h[valid_b]) & (yb <= qh_h[valid_b]))
                )
            strat_b = _evaluate_binary_strategies(
                yb,
                pb,
                is_vol_ratio=is_vol,
                stride=5,
                cost_bps=ROUND_TRIP_COST_BPS,
                total_n_trials=final_expected_trials,
            )

            ic_af = float(ic_a) if ic_a is not None else None
            nw_pf = float(nw_p_a) if nw_p_a is not None else None
            if (
                ic_af is not None
                and nw_pf is not None
                and r2_oos_a is not None
                and ic_af > 0.0
                and nw_pf < 0.05
                and r2_oos_a > 0.0
            ):
                verdict = "PROMOTED"
                exp_status = ExperimentStatus.PROMOTED_DEFAULT
            else:
                verdict = "CEILING_HIT_NOT_PROMOTED"
                exp_status = ExperimentStatus.REJECTED_BY_ABLATION

            stage_a_cont[tgt][m_name] = {
                "metrics": {
                    "n_obs": int(ya.size),
                    "spearman_ic": _safe_float(ic_a),
                    "nw_t_stat": _safe_float(nw_t_a),
                    "nw_p_value": _safe_float(nw_p_a),
                    "r2_oos": _safe_float(r2_oos_a),
                    "cqr_coverage": _safe_float(cqr_cov_a),
                    "cqr_mean_width": _safe_float(cqr_w_a),
                },
                "strategies": strat_a,
                "verdict": verdict,
            }
            stage_b_cont[tgt][m_name] = {
                "metrics": {
                    "n_obs": int(yb.size),
                    "spearman_ic": _safe_float(ic_b),
                    "nw_t_stat": _safe_float(nw_t_b),
                    "nw_p_value": _safe_float(nw_p_b),
                    "r2_oos": _safe_float(r2_oos_b),
                    "cqr_coverage": _safe_float(cqr_cov_b),
                },
                "strategies": strat_b,
            }

            trial_counter += 1
            vt_stats = strat_a["vol_targeted_kelly"]
            rec = ExperimentRecord(
                experiment_id=_make_experiment_id(m_name, tgt, trial_counter),
                created_at_utc=datetime.now(UTC),
                git_hash=git_hash,
                arm_name=m_name,
                model_family=f"v4_2_cont_{m_name.lower()}",
                target_name=tgt,
                feature_list=list(feats),
                hyperparams_json={
                    "n_splits": len(daily_splits),
                    "purge_days": purge_days,
                    "embargo_days": embargo_days,
                    "spearman_ic": _safe_float(ic_a),
                    "nw_t_stat": _safe_float(nw_t_a),
                    "nw_p_value": _safe_float(nw_p_a),
                    "r2_oos": _safe_float(r2_oos_a),
                    "holdout_spearman_ic": _safe_float(ic_b),
                    "holdout_r2_oos": _safe_float(r2_oos_b),
                    "verdict": verdict,
                    "naive_sharpe_ann": strat_a["naive_directional"]["net_sharpe_ann"],
                    "vt_kelly_sharpe_ann": vt_stats["net_sharpe_ann"],
                },
                n_folds=len(daily_splits),
                n_episodes=int(ya.size),
                n_trials_cumulative=trial_counter,
                conformal_coverage=_safe_float(cqr_cov_a),
                net_sharpe=vt_stats["net_sharpe_ann"],
                sortino=vt_stats["sortino_ann"],
                max_drawdown=vt_stats["max_drawdown"],
                psr=vt_stats["psr"],
                dsr=vt_stats["dsr"],
                status=exp_status,
                notes=f"v4.2 breakthrough continuous (1 row/date) | verdict={verdict}",
            )
            pending_records.append((rec, tgt))

    # Persist EVERY trial immutably into v4_experiment_registry
    for rec, _ in pending_records:
        append_experiment_record(rec, parquet_path=registry_parquet, dsn=dsn)

    # Cumulative DSR audit via significance helper on best continuous VT-Kelly strategy
    best_sr_period = 0.0
    best_n_obs = 0
    for _tgt, m_map in stage_a_cont.items():
        for _m_name, info in m_map.items():
            vt = info["strategies"]["vol_targeted_kelly"]
            sr_p = vt.get("net_sharpe_period")
            n_p = int(vt.get("n_periods") or 0)
            if sr_p is not None and n_p >= 5 and float(sr_p) > best_sr_period:
                best_sr_period = float(sr_p)
                best_n_obs = n_p
    cum_dsr_audit: dict[str, Any] = sig_mod.cumulative_dsr_from_registry(
        sr_hat=best_sr_period,
        n_obs=max(2, best_n_obs),
        prior_n_trials=trial_counter,
        extra_trials=0,
        registry_parquet=registry_parquet,
    )

    # Stage B: 14 locked 2026 strike-vs-postponed continuity comparison
    continuity = _evaluate_2026_continuity(
        event_panel_path=event_panel_path,
        hazard_rows=all_rows,
        v32_report_path=v32_report_path,
        v41_report_path=v41_report_path,
        frozen_models=frozen_primary_models,
    )

    # Promotion summary across all targets
    promotion_summary: list[dict[str, str]] = []
    for tgt, m_map in stage_a_hazard.items():
        candidates = [
            (m_name, info)
            for m_name, info in m_map.items()
            if m_name != "M0_CLIMATOLOGY_PRIOR"
        ]
        best_m, best_info = max(
            candidates,
            key=lambda kv: float(kv[1]["metrics"]["roc_auc"] or 0.0),
        )
        promotion_summary.append(
            {
                "group": "hazard",
                "target": tgt,
                "model": best_m,
                "verdict": str(best_info["verdict"]),
            }
        )
    for tgt, m_map in stage_a_cont.items():
        best_m, best_info = max(
            m_map.items(),
            key=lambda kv: float(kv[1]["metrics"]["spearman_ic"] or -999.0),
        )
        promotion_summary.append(
            {
                "group": "continuous",
                "target": tgt,
                "model": best_m,
                "verdict": str(best_info["verdict"]),
            }
        )

    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "git_hash": git_hash,
        "preregistration": "docs/PREREGISTRATION_V4_2.md",
        "excluded_leaked_features": sorted(FORBIDDEN_LEAKED_FEATURES),
        "cv_config": {
            "n_splits": n_splits,
            "purge_days": purge_days,
            "embargo_days": embargo_days,
            "hazard_folds": [m for _, _, m in haz_splits],
            "daily_folds": [m for _, _, m in daily_splits],
        },
        "registry_accounting": {
            **reg_info,
            "trials_added_this_run": len(pending_records),
            "final_n_trials": trial_counter,
            "cumulative_dsr_audit": cum_dsr_audit,
        },
        "data_summary": {
            "total_rows": len(all_rows),
            "dev_rows": len(dev_all),
            "dev_hazard_non_refractory": len(dev_haz),
            "holdout_rows": len(ho_all),
            "holdout_hazard_non_refractory": len(ho_haz),
            "dev_unique_dates": len(dev_daily),
            "holdout_unique_dates": len(ho_daily),
        },
        "stage_a_hazard": stage_a_hazard,
        "stage_a_continuous": stage_a_cont,
        "stage_b_holdout_hazard": stage_b_hazard,
        "stage_b_holdout_continuous": stage_b_cont,
        "stage_b_2026_continuity": continuity,
        "frozen_top5_thresholds": {f"{k[0]}::{k[1]}": v for k, v in frozen_top5_thresholds.items()},
        "promotion_summary": promotion_summary,
    }

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(_render_markdown(report), encoding="utf-8")
    return report


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    parser = argparse.ArgumentParser(
        description="Run Neton v4.2 BREAKTHROUGH sealed-holdout ablation (SINGLE-PASS)."
    )
    parser.add_argument("--hazard-panel", type=Path, default=ROOT / DEFAULT_HAZARD_PANEL)
    parser.add_argument("--event-panel", type=Path, default=ROOT / DEFAULT_EVENT_PANEL_V4)
    parser.add_argument("--v32-report", type=Path, default=ROOT / DEFAULT_V32_REPORT)
    parser.add_argument("--v41-report", type=Path, default=ROOT / DEFAULT_V41_REPORT)
    parser.add_argument("--registry", type=Path, default=ROOT / DEFAULT_REGISTRY_PARQUET)
    parser.add_argument("--out-json", type=Path, default=ROOT / DEFAULT_OUT_JSON)
    parser.add_argument("--out-md", type=Path, default=ROOT / DEFAULT_OUT_MD)
    parser.add_argument(
        "--dsn",
        type=str,
        default=os.environ.get("NETON_DATABASE_URL") or os.environ.get("DATABASE_URL"),
    )
    parser.add_argument("--n-splits", type=int, default=5)
    parser.add_argument("--purge-days", type=int, default=10)
    parser.add_argument("--embargo-days", type=int, default=20)
    args = parser.parse_args(argv)

    run_breakthrough_ablation(
        hazard_panel_path=args.hazard_panel,
        event_panel_path=args.event_panel,
        v32_report_path=args.v32_report,
        v41_report_path=args.v41_report,
        registry_parquet=args.registry,
        out_json=args.out_json,
        out_md=args.out_md,
        dsn=args.dsn,
        n_splits=args.n_splits,
        purge_days=args.purge_days,
        embargo_days=args.embargo_days,
    )
    if args.out_md.exists():
        print(args.out_md.read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
