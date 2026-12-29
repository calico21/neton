"""Neton v4.4 — Clean Bugfix Re-Baseline Runner (Zero Tuning).

Applies all v4.4 integrity patches without modifying v4.2 sealed reports or tuning
any hyperparameter / ``improvement_margin`` against 2020-2026:
- Uses ``purged_date_splits`` inside M1, M2, M3 calibration, and M4.
- Computes strictly out-of-fold ``p_m1_tr`` via ``oof_probs`` for M4 (keeping
  ``improvement_margin=1e-3`` untouched).
- Excludes right-censored ``None``/``NaN`` binary onset rows cleanly.
- Reports ``panel_dm`` (daily cross-sectional sum, HAC ``lag=14`` and ``21``) plus
  calendar-month and onset-episode cluster bootstraps.
- Persists OOF predictions under ``data/backtests/oof_v4_4/`` (gitignored).
- Appends honest ``v4_4_bugfix_rebaseline`` records to ``v4_experiment_registry``.
"""

from __future__ import annotations

import argparse
import json
import math
import os
import subprocess
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from numpy.typing import NDArray
from sklearn.metrics import average_precision_score, log_loss, roc_auc_score

from pipeline.contracts_v4 import ExperimentRecord, ExperimentStatus
from pipeline.quant.dsr_registry import (
    DEFAULT_REGISTRY_PARQUET,
    append_experiment_record,
    load_experiment_registry,
)
from pipeline.quant.models_v4_2 import (
    COMBINED_12_FEATURES,
    MACRO_CROSS_ASSET_FEATURES,
    MONOTONE_CONSTRAINTS_12,
    OSINT_PHYSICAL_RESIDUAL_FEATURES,
    M0ClimatologyPrior,
    M1ArmAMacroPrice,
    M2SparseL2LinearV42,
    M3MonotonicShallowLGBM,
    M4NestedLogOddsStacker,
    oof_probs,
)
from pipeline.quant.significance import (
    calibration_diagnostics,
    effective_sample_size,
    paired_block_bootstrap_delta_auc,
    panel_dm,
)

ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HAZARD_PANEL = Path("data/corpus_2020_2026/hazard_panel_v4_2.parquet")
DEFAULT_V42_REPORT = Path("data/backtests/v4_2_breakthrough_report.json")
DEFAULT_OOF_DIR = Path("data/backtests/oof_v4_4")
DEFAULT_OUT_JSON = Path("data/backtests/v4_4_rebaseline_report.json")
DEFAULT_OUT_MD = Path("data/backtests/v4_4_rebaseline_report.md")
RUN_TAG = "v4_4_bugfix_rebaseline"

HAZARD_TARGETS: tuple[tuple[str, int], ...] = (
    ("onset_next_7d", 7),
    ("onset_next_24h", 1),
    ("onset_next_72h", 3),
)
HAZARD_MODELS: tuple[str, ...] = (
    "M0_CLIMATOLOGY_PRIOR",
    "M1_ARM_A_MACRO_PRICE",
    "M2_SPARSE_L2_LINEAR_V4_2",
    "M3_MONOTONIC_SHALLOW_LGBM",
    "M4_NESTED_LOG_ODDS_STACKER",
)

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


def _clip_prob(arr: FloatArray) -> FloatArray:
    return np.clip(np.asarray(arr, dtype=np.float64), 1e-6, 1.0 - 1e-6)


def _to_matrix(rows: Sequence[dict[str, Any]], cols: Sequence[str]) -> FloatArray:
    mat = np.full((len(rows), len(cols)), np.nan, dtype=np.float64)
    for i, r in enumerate(rows):
        for j, c in enumerate(cols):
            fv = _safe_float(r.get(c))
            if fv is not None:
                mat[i, j] = fv
    return mat


def _to_nullable_int(rows: Sequence[dict[str, Any]], col: str) -> FloatArray:
    arr = np.full(len(rows), np.nan, dtype=np.float64)
    for i, r in enumerate(rows):
        v = r.get(col)
        if v is None:
            continue
        fv = _safe_float(v)
        if fv is not None:
            arr[i] = float(int(fv))
    return arr


def _build_date_splits(
    dates: Sequence[date],
    *,
    n_splits: int = 5,
    purge_days: int = 10,
) -> list[tuple[NDArray[np.int64], NDArray[np.int64]]]:
    uniq = sorted(set(dates))
    start_year = uniq[0].year + 1
    out: list[tuple[NDArray[np.int64], NDArray[np.int64]]] = []
    for k in range(n_splits):
        val_yr = start_year + k
        val_start = date(val_yr, 1, 1)
        val_end = date(val_yr, 12, 31)
        purge_cut = date.fromordinal(val_start.toordinal() - purge_days)
        tr = [i for i, d in enumerate(dates) if d <= purge_cut]
        va = [i for i, d in enumerate(dates) if val_start <= d <= val_end]
        if tr and va:
            out.append((np.asarray(tr, dtype=np.int64), np.asarray(va, dtype=np.int64)))
    return out


def _cluster_bootstrap_delta_loss(
    diff: FloatArray,
    cluster_ids: Sequence[str],
    *,
    n_boot: int = 2000,
    seed: int = 42,
) -> dict[str, Any]:
    groups: dict[str, list[int]] = {}
    for i, cid in enumerate(cluster_ids):
        groups.setdefault(cid, []).append(i)
    idx_groups = [np.asarray(v, dtype=np.int64) for v in groups.values()]
    n_cl = len(idx_groups)
    rng = np.random.default_rng(seed)
    boots: list[float] = []
    for _ in range(n_boot):
        pick = rng.integers(0, n_cl, size=n_cl)
        sel = np.concatenate([idx_groups[int(p)] for p in pick])
        boots.append(float(np.mean(diff[sel])))
    b_arr = np.asarray(boots, dtype=np.float64)
    mu = float(np.mean(diff))
    se = float(np.std(b_arr, ddof=1))
    p_le = float(np.sum(b_arr <= 0.0) + 1) / float(b_arr.size + 1)
    p_ge = float(np.sum(b_arr >= 0.0) + 1) / float(b_arr.size + 1)
    return {
        "n_clusters": n_cl,
        "mean_diff": round(mu, 8),
        "se": round(se, 8),
        "z_stat": round(mu / max(1e-12, se), 4),
        "ci_low": round(float(np.quantile(b_arr, 0.025)), 8),
        "ci_high": round(float(np.quantile(b_arr, 0.975)), 8),
        "p_value_two_sided": round(min(1.0, 2.0 * min(p_le, p_ge)), 6),
    }


def _evaluate_model_oof(
    *,
    y_true: FloatArray,
    p_pred: FloatArray,
    p_m0: FloatArray,
    p_m1: FloatArray,
    dates_s: Sequence[str],
    theaters: Sequence[str],
) -> dict[str, Any]:
    yt = y_true.astype(np.int64)
    pp = _clip_prob(p_pred)
    pm0 = _clip_prob(p_m0)
    pm1 = _clip_prob(p_m1)
    months = [d[:7] for d in dates_s]
    n = int(yt.size)
    n_pos = int(yt.sum())
    pi = float(n_pos) / float(max(1, n))
    both = 0 < n_pos < n

    brier = float(np.mean((pp - yt) ** 2))
    brier_m0 = float(np.mean((pm0 - yt) ** 2))
    bss = (1.0 - brier / brier_m0) if brier_m0 > 1e-12 else None
    ll = float(log_loss(yt, pp, labels=[0, 1]))
    auc = float(roc_auc_score(yt, pp)) if both else None
    pr_auc = float(average_precision_score(yt, pp)) if both else None
    cal = calibration_diagnostics(yt, pp)
    n_eff = effective_sample_size(yt)

    # Panel DM (daily cross-sectional SUM across theaters) with HAC lag=14 and lag=21
    lb_m = (pp - yt) ** 2
    lb_0 = (pm0 - yt) ** 2
    lb_1 = (pm1 - yt) ** 2
    pdm_m0_14 = panel_dm(lb_m, lb_0, dates_s, max_lag=14)
    pdm_m0_21 = panel_dm(lb_m, lb_0, dates_s, max_lag=21)
    pdm_m1_14 = panel_dm(lb_m, lb_1, dates_s, max_lag=14)

    # Calendar-month & onset-episode cluster bootstraps for delta-Brier (vs M0)
    diff_m0 = lb_m - lb_0
    boot_mo = _cluster_bootstrap_delta_loss(diff_m0, months, n_boot=2000, seed=42)
    ep_clusters: list[str] = []
    cur_ep = 0
    prev_pos: dict[str, date] = {}
    for th, ds, yv in zip(theaters, dates_s, yt, strict=True):
        d_obj = date.fromisoformat(ds)
        if int(yv) == 1:
            if th not in prev_pos or (d_obj - prev_pos[th]).days > 7:
                cur_ep += 1
            prev_pos[th] = d_obj
            ep_clusters.append(f"ep_{cur_ep}")
        else:
            ep_clusters.append(f"bg_{th}_{ds[:7]}")
    boot_ep = _cluster_bootstrap_delta_loss(diff_m0, ep_clusters, n_boot=2000, seed=42)

    auc_boot_m0 = (
        paired_block_bootstrap_delta_auc(yt, pp, pm0, months, n_boot=1000, seed=42)
        if both
        else None
    )

    return {
        "n_obs": n,
        "n_pos": n_pos,
        "prevalence": round(pi, 6),
        "n_eff": round(n_eff, 2),
        "roc_auc": _safe_float(auc),
        "pr_auc": _safe_float(pr_auc),
        "pr_auc_lift": _safe_float((pr_auc / pi) if (pr_auc is not None and pi > 1e-9) else None),
        "brier_score": round(brier, 6),
        "bss_vs_m0": _safe_float(bss),
        "log_loss": round(ll, 6),
        "ece": _safe_float(cal["ece"]),
        "cox_slope": _safe_float(cal["cox_slope"]),
        "delta_auc_vs_m0": _safe_float(auc_boot_m0["delta_auc"]) if auc_boot_m0 else None,
        "p_delta_auc_vs_m0": (
            _safe_float(auc_boot_m0["p_value_two_sided"]) if auc_boot_m0 else None
        ),
        "panel_dm_brier_vs_m0_lag14": pdm_m0_14,
        "panel_dm_brier_vs_m0_lag21": pdm_m0_21,
        "panel_dm_brier_vs_m1_lag14": pdm_m1_14,
        "brier_month_cluster_boot_vs_m0": boot_mo,
        "brier_episode_cluster_boot_vs_m0": {**boot_ep, "n_pos_episodes": cur_ep},
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Neton v4.4 Bugfix Re-Baseline")
    parser.add_argument(
        "--dsn",
        type=str,
        default=os.environ.get("NETON_DATABASE_URL") or os.environ.get("DATABASE_URL"),
    )
    args = parser.parse_args()

    git_hash = _git_short_hash()
    all_rows = pq.read_table(ROOT / DEFAULT_HAZARD_PANEL).to_pylist()
    dev_all = [r for r in all_rows if r.get("split") == "DEV_WALKFORWARD"]
    ho_all = [r for r in all_rows if r.get("split") == "SEALED_HOLDOUT_2026"]

    dev_haz = [r for r in dev_all if not bool(r.get("in_refractory_7d"))]
    ho_haz = [r for r in ho_all if not bool(r.get("in_refractory_7d"))]
    dev_haz.sort(key=lambda r: (str(r["date"]), str(r["theater"])))
    ho_haz.sort(key=lambda r: (str(r["date"]), str(r["theater"])))

    dev_dates_s = [str(r["date"])[:10] for r in dev_haz]
    ho_dates_s = [str(r["date"])[:10] for r in ho_haz]
    dev_dates_o = [date.fromisoformat(d) for d in dev_dates_s]
    dev_th = [str(r["theater"]) for r in dev_haz]
    ho_th = [str(r["theater"]) for r in ho_haz]

    x_dev_m1 = _to_matrix(dev_haz, MACRO_CROSS_ASSET_FEATURES)
    x_dev_os = _to_matrix(dev_haz, OSINT_PHYSICAL_RESIDUAL_FEATURES)
    x_dev_cb = _to_matrix(dev_haz, COMBINED_12_FEATURES)
    x_ho_m1 = _to_matrix(ho_haz, MACRO_CROSS_ASSET_FEATURES)
    x_ho_os = _to_matrix(ho_haz, OSINT_PHYSICAL_RESIDUAL_FEATURES)
    x_ho_cb = _to_matrix(ho_haz, COMBINED_12_FEATURES)

    splits = _build_date_splits(dev_dates_o, n_splits=5, purge_days=10)
    oof_dir = ROOT / DEFAULT_OOF_DIR
    oof_dir.mkdir(parents=True, exist_ok=True)

    reg_rows = load_experiment_registry(ROOT / DEFAULT_REGISTRY_PARQUET)
    prior_n_trials = max(
        (int(r.get("n_trials_cumulative") or 0) for r in reg_rows), default=len(reg_rows)
    )
    trial_counter = prior_n_trials

    dev_results: dict[str, dict[str, Any]] = {}
    ho_results: dict[str, dict[str, Any]] = {}
    censor_stats: dict[str, dict[str, int]] = {}
    m4_diag: dict[str, Any] = {}
    pending_recs: list[ExperimentRecord] = []

    for tgt, horizon_days in HAZARD_TARGETS:
        y_dev_all = _to_nullable_int(dev_haz, tgt)
        y_ho_all = _to_nullable_int(ho_haz, tgt)
        censor_stats[tgt] = {
            "dev_censored_nan": int(np.sum(~np.isfinite(y_dev_all))),
            "holdout_censored_nan": int(np.sum(~np.isfinite(y_ho_all))),
            "holdout_valid_rows": int(np.sum(np.isfinite(y_ho_all))),
        }

        oof: dict[str, FloatArray] = {
            m: np.full(len(dev_haz), np.nan, dtype=np.float64) for m in HAZARD_MODELS
        }
        m4_fold_info: list[dict[str, Any]] = []

        for fi, (tr_idx, va_idx) in enumerate(splits, 1):
            tr_ok = tr_idx[np.isfinite(y_dev_all[tr_idx])]
            va_ok = va_idx[np.isfinite(y_dev_all[va_idx])]
            y_tr = y_dev_all[tr_ok].astype(np.int64)
            d_tr = [dev_dates_s[int(i)] for i in tr_ok]
            th_tr = [dev_th[int(i)] for i in tr_ok]
            th_va = [dev_th[int(i)] for i in va_ok]

            m0 = M0ClimatologyPrior().fit(x_dev_m1[tr_ok], y_tr, theaters=th_tr)
            oof["M0_CLIMATOLOGY_PRIOR"][va_ok] = _clip_prob(
                m0.predict_proba(x_dev_m1[va_ok], theaters=th_va)
            )

            m1 = M1ArmAMacroPrice().fit(
                x_dev_m1[tr_ok], y_tr, dates=d_tr, horizon=horizon_days, embargo=20
            )
            p_m1_va = _clip_prob(m1.predict_proba(x_dev_m1[va_ok]))
            oof["M1_ARM_A_MACRO_PRICE"][va_ok] = p_m1_va

            m2 = M2SparseL2LinearV42().fit(
                x_dev_cb[tr_ok], y_tr, dates=d_tr, horizon=horizon_days, embargo=20
            )
            oof["M2_SPARSE_L2_LINEAR_V4_2"][va_ok] = _clip_prob(m2.predict_proba(x_dev_cb[va_ok]))

            m3 = M3MonotonicShallowLGBM(
                monotone_constraints=list(MONOTONE_CONSTRAINTS_12)
            ).fit(x_dev_cb[tr_ok], y_tr, dates=d_tr, horizon=horizon_days, embargo=20)
            oof["M3_MONOTONIC_SHALLOW_LGBM"][va_ok] = _clip_prob(m3.predict_proba(x_dev_cb[va_ok]))

            # Strictly out-of-fold M1 prior offsets for M4 (zero in-sample optimism!)
            p_m1_oof_tr = oof_probs(
                x_dev_m1[tr_ok],
                y_tr,
                d_tr,
                feature_names=MACRO_CROSS_ASSET_FEATURES,
                k=3,
                horizon=horizon_days,
                embargo=20,
            )
            m4 = M4NestedLogOddsStacker().fit(
                x_dev_os[tr_ok],
                y_tr,
                p_m1_oof_tr,
                dates=d_tr,
                horizon=horizon_days,
                embargo=20,
            )
            p_m4_va = _clip_prob(m4.predict_proba(x_dev_os[va_ok], p_m1_va))
            oof["M4_NESTED_LOG_ODDS_STACKER"][va_ok] = p_m4_va
            if tgt == "onset_next_7d":
                m4_fold_info.append(
                    {
                        "fold": fi,
                        "n_finite_oof_prior": int(np.sum(np.isfinite(p_m1_oof_tr))),
                        "best_c_resid": float(m4.best_c_resid_),
                        "nonzero_weights": int(
                            np.sum(m4.weights_ != 0.0) if m4.weights_ is not None else 0
                        ),
                    }
                )

        # Full DEV refit -> SEALED_HOLDOUT_2026 (strictly non-censored rows!)
        dev_ok = np.flatnonzero(np.isfinite(y_dev_all))
        ho_ok = np.flatnonzero(np.isfinite(y_ho_all))
        y_dev_f = y_dev_all[dev_ok].astype(np.int64)
        y_ho_f = y_ho_all[ho_ok].astype(np.int64)
        d_dev_f = [dev_dates_s[int(i)] for i in dev_ok]
        th_dev_f = [dev_th[int(i)] for i in dev_ok]
        th_ho_f = [ho_th[int(i)] for i in ho_ok]
        d_ho_f = [ho_dates_s[int(i)] for i in ho_ok]

        ho_p: dict[str, FloatArray] = {}
        m0_f = M0ClimatologyPrior().fit(x_dev_m1[dev_ok], y_dev_f, theaters=th_dev_f)
        ho_p["M0_CLIMATOLOGY_PRIOR"] = _clip_prob(
            m0_f.predict_proba(x_ho_m1[ho_ok], theaters=th_ho_f)
        )
        m1_f = M1ArmAMacroPrice().fit(
            x_dev_m1[dev_ok], y_dev_f, dates=d_dev_f, horizon=horizon_days, embargo=20
        )
        ho_p["M1_ARM_A_MACRO_PRICE"] = _clip_prob(m1_f.predict_proba(x_ho_m1[ho_ok]))
        m2_f = M2SparseL2LinearV42().fit(
            x_dev_cb[dev_ok], y_dev_f, dates=d_dev_f, horizon=horizon_days, embargo=20
        )
        ho_p["M2_SPARSE_L2_LINEAR_V4_2"] = _clip_prob(m2_f.predict_proba(x_ho_cb[ho_ok]))
        m3_f = M3MonotonicShallowLGBM(
            monotone_constraints=list(MONOTONE_CONSTRAINTS_12)
        ).fit(x_dev_cb[dev_ok], y_dev_f, dates=d_dev_f, horizon=horizon_days, embargo=20)
        ho_p["M3_MONOTONIC_SHALLOW_LGBM"] = _clip_prob(m3_f.predict_proba(x_ho_cb[ho_ok]))
        p_m1_oof_full = oof_probs(
            x_dev_m1[dev_ok],
            y_dev_f,
            d_dev_f,
            feature_names=MACRO_CROSS_ASSET_FEATURES,
            k=3,
            horizon=horizon_days,
            embargo=20,
        )
        m4_f = M4NestedLogOddsStacker().fit(
            x_dev_os[dev_ok],
            y_dev_f,
            p_m1_oof_full,
            dates=d_dev_f,
            horizon=horizon_days,
            embargo=20,
        )
        ho_p["M4_NESTED_LOG_ODDS_STACKER"] = _clip_prob(
            m4_f.predict_proba(x_ho_os[ho_ok], ho_p["M1_ARM_A_MACRO_PRICE"])
        )

        # Persist OOF predictions to disk (gitignored) so future audits never replay blindly.
        oof_mask = np.isfinite(y_dev_all)
        for m in HAZARD_MODELS:
            oof_mask &= np.isfinite(oof[m])
        oof_idx = np.flatnonzero(oof_mask)
        oof_table = pa.table(
            {
                "date": [dev_dates_s[int(i)] for i in oof_idx],
                "theater": [dev_th[int(i)] for i in oof_idx],
                "y_true": y_dev_all[oof_idx].astype(np.int64),
                **{m: oof[m][oof_idx] for m in HAZARD_MODELS},
            }
        )
        pq.write_table(oof_table, oof_dir / f"dev_oof_{tgt}.parquet", compression="zstd")

        ho_table = pa.table(
            {
                "date": d_ho_f,
                "theater": th_ho_f,
                "y_true": y_ho_f,
                **{m: ho_p[m] for m in HAZARD_MODELS},
            }
        )
        pq.write_table(ho_table, oof_dir / f"holdout_2026_{tgt}.parquet", compression="zstd")

        if tgt == "onset_next_7d":
            m4_diag = {
                "improvement_margin_frozen": 1e-3,
                "folds": m4_fold_info,
                "full_dev_best_c_resid": float(m4_f.best_c_resid_),
                "full_dev_nonzero_weights": int(
                    np.sum(m4_f.weights_ != 0.0) if m4_f.weights_ is not None else 0
                ),
                "oof_max_abs_diff_vs_m1": float(
                    np.max(
                        np.abs(
                            oof["M4_NESTED_LOG_ODDS_STACKER"][oof_idx]
                            - oof["M1_ARM_A_MACRO_PRICE"][oof_idx]
                        )
                    )
                ),
            }

        d_oof = [dev_dates_s[int(i)] for i in oof_idx]
        th_oof = [dev_th[int(i)] for i in oof_idx]
        dev_results[tgt] = {}
        ho_results[tgt] = {}
        for m in HAZARD_MODELS:
            dev_m = _evaluate_model_oof(
                y_true=y_dev_all[oof_idx],
                p_pred=oof[m][oof_idx],
                p_m0=oof["M0_CLIMATOLOGY_PRIOR"][oof_idx],
                p_m1=oof["M1_ARM_A_MACRO_PRICE"][oof_idx],
                dates_s=d_oof,
                theaters=th_oof,
            )
            ho_m = _evaluate_model_oof(
                y_true=y_ho_f.astype(np.float64),
                p_pred=ho_p[m],
                p_m0=ho_p["M0_CLIMATOLOGY_PRIOR"],
                p_m1=ho_p["M1_ARM_A_MACRO_PRICE"],
                dates_s=d_ho_f,
                theaters=th_ho_f,
            )
            dev_results[tgt][m] = dev_m
            ho_results[tgt][m] = ho_m

            trial_counter += 1
            pending_recs.append(
                ExperimentRecord(
                    experiment_id=f"v4_4_{m.lower()}_{tgt}_{trial_counter:03d}",
                    created_at_utc=datetime.now(UTC),
                    git_hash=git_hash,
                    arm_name=m,
                    model_family=RUN_TAG,
                    target_name=tgt,
                    feature_list=(
                        []
                        if m == "M0_CLIMATOLOGY_PRIOR"
                        else list(
                            MACRO_CROSS_ASSET_FEATURES
                            if m == "M1_ARM_A_MACRO_PRICE"
                            else OSINT_PHYSICAL_RESIDUAL_FEATURES
                            if m == "M4_NESTED_LOG_ODDS_STACKER"
                            else COMBINED_12_FEATURES
                        )
                    ),
                    hyperparams_json={
                        "run_tag": RUN_TAG,
                        "purged_inner_cv": True,
                        "m4_oof_prior": True,
                        "improvement_margin": 1e-3,
                        "holdout_censored_nan": censor_stats[tgt]["holdout_censored_nan"],
                        "panel_dm_lag14_p_vs_m0": dev_m["panel_dm_brier_vs_m0_lag14"][
                            "p_value_two_sided"
                        ],
                        "panel_dm_lag21_p_vs_m0": dev_m["panel_dm_brier_vs_m0_lag21"][
                            "p_value_two_sided"
                        ],
                    },
                    n_folds=len(splits),
                    n_episodes=int(dev_m["n_pos"]),
                    n_trials_cumulative=trial_counter,
                    roc_auc=dev_m["roc_auc"],
                    pr_auc=dev_m["pr_auc"],
                    brier_score=dev_m["brier_score"],
                    bss=dev_m["bss_vs_m0"],
                    log_loss=dev_m["log_loss"],
                    status=ExperimentStatus.BENCHMARK_ARM,
                    notes=f"{RUN_TAG} | panel_dm lag=14/21 | censored holdout",
                )
            )

    for rec in pending_recs:
        append_experiment_record(rec, parquet_path=ROOT / DEFAULT_REGISTRY_PARQUET, dsn=args.dsn)

    # Side-by-side comparison vs d0a1d1c / v4.2 report
    v42_rep = json.loads((ROOT / DEFAULT_V42_REPORT).read_text(encoding="utf-8"))
    v42_7d = (v42_rep.get("stage_a_hazard") or {}).get("onset_next_7d") or {}
    v42_ho7d = (v42_rep.get("stage_b_holdout_hazard") or {}).get("onset_next_7d") or {}
    comparison: list[dict[str, Any]] = []
    for m in HAZARD_MODELS:
        old_a = (v42_7d.get(m) or {}).get("metrics") or {}
        old_b = v42_ho7d.get(m) or {}
        new_a = dev_results["onset_next_7d"][m]
        new_b = ho_results["onset_next_7d"][m]
        comparison.append(
            {
                "model": m,
                "v4_2_dev_auc": old_a.get("roc_auc"),
                "v4_4_dev_auc": new_a["roc_auc"],
                "v4_2_dm_brier_p_flat5": old_a.get("dm_brier_p_vs_m0"),
                "v4_4_panel_dm_brier_p_lag14": new_a["panel_dm_brier_vs_m0_lag14"][
                    "p_value_two_sided"
                ],
                "v4_4_panel_dm_brier_p_lag21": new_a["panel_dm_brier_vs_m0_lag21"][
                    "p_value_two_sided"
                ],
                "v4_2_holdout_auc": old_b.get("roc_auc"),
                "v4_4_holdout_auc_censored": new_b["roc_auc"],
            }
        )

    report = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "git_hash": git_hash,
        "run_tag": RUN_TAG,
        "registry": {
            "prior_n_trials": prior_n_trials,
            "trials_added": len(pending_recs),
            "final_n_trials": trial_counter,
        },
        "censor_stats": censor_stats,
        "m4_oof_diagnostics": m4_diag,
        "oof_dir": str(DEFAULT_OOF_DIR),
        "comparison_vs_d0a1d1c_onset_7d": comparison,
        "dev_oof": dev_results,
        "holdout_2026_censored": ho_results,
    }
    (ROOT / DEFAULT_OUT_JSON).write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )

    lines = [
        "# Neton v4.4 — Bugfix Re-Baseline Report (`v4_4_bugfix_rebaseline`)",
        "",
        f"- **Generated (UTC):** `{report['generated_at_utc']}` | **Git:** `{git_hash}`",
        f"- **Registry:** `{prior_n_trials}` -> **`{trial_counter}`** "
        f"(+{len(pending_recs)} honest bugfix rows)",
        f"- **OOF predictions persisted:** `{DEFAULT_OOF_DIR}/` (gitignored)",
        f"- **M4 OOF `max|p_M4 - p_M1|`:** `{m4_diag['oof_max_abs_diff_vs_m1']:.12f}` "
        f"(margin frozen at `1e-3`)",
        "",
        "## 1. Side-by-Side `onset_next_7d` Comparison vs `d0a1d1c` (v4.2)",
        "",
        "| Model | v4.2 DEV AUC | v4.4 DEV AUC | v4.2 DM p (flat lag=5) "
        "| v4.4 Panel DM p (lag=14) | v4.4 Panel DM p (lag=21) "
        "| v4.2 2026 AUC | v4.4 2026 AUC (censored) |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |",
    ]
    for row in comparison:
        lines.append(
            f"| `{row['model']}` | {row['v4_2_dev_auc']} | {row['v4_4_dev_auc']} | "
            f"{row['v4_2_dm_brier_p_flat5']} | {row['v4_4_panel_dm_brier_p_lag14']} | "
            f"{row['v4_4_panel_dm_brier_p_lag21']} | {row['v4_2_holdout_auc']} | "
            f"{row['v4_4_holdout_auc_censored']} |"
        )

    lines.extend([
        "",
        "## 2. `v4.4` `onset_next_7d` DEV Details (`panel_dm` + Cluster Bootstraps)",
        "",
        "| Model | n_obs | n_pos | Brier | BSS vs M0 | Panel DM t (lag=14, p) "
        "| n_days | non_uniform | Month-Boot p | Episode-Boot p |",
        "| :--- | ---: | ---: | ---: | ---: | :--- | ---: | :--- | ---: | ---: |",
    ])
    for m in HAZARD_MODELS:
        d = dev_results["onset_next_7d"][m]
        p14 = d["panel_dm_brier_vs_m0_lag14"]
        bm = d["brier_month_cluster_boot_vs_m0"]
        be = d["brier_episode_cluster_boot_vs_m0"]
        lines.append(
            f"| `{m}` | {d['n_obs']} | {d['n_pos']} | {d['brier_score']:.6f} | "
            f"{d['bss_vs_m0']} | {p14['dm_stat']} ({p14['p_value_two_sided']}) | "
            f"{p14['n_days']} | {p14['non_uniform_theater_days']} | "
            f"{bm['p_value_two_sided']} | {be['p_value_two_sided']} |"
        )

    lines.extend([
        "",
        "## 3. Right-Censoring Counts (`2026-12-23..29` censored `NaN`)",
        "",
        "| Target | DEV NaN | Holdout NaN | Holdout Valid |",
        "| :--- | ---: | ---: | ---: |",
    ])
    for tgt, cs in censor_stats.items():
        lines.append(
            f"| `{tgt}` | {cs['dev_censored_nan']} | "
            f"{cs['holdout_censored_nan']} | {cs['holdout_valid_rows']} |"
        )
    lines.append("")
    md = "\n".join(lines)
    (ROOT / DEFAULT_OUT_MD).write_text(md, encoding="utf-8")
    print(md)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
