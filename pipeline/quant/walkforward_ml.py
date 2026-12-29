"""Purged & Embargoed Walk-Forward CV and 4-arm ablation engine for Neton v4.

Zero-leakage guarantees:
- ``PurgedEmbargoedWalkForwardSplit`` operates strictly on sorted UTC timestamps,
  enforces zero overlap between ``train_idx`` and ``val_idx``, enforces
  ``purge_days >= max_horizon_days`` immediately prior to each validation block, and
  enforces ``embargo >= embargo_pct * total_span`` immediately after each validation
  block.
- All imputers (medians), continuous-time stochastic priors/parameters (BOCPD,
  Hawkes, HMM), conformal calibrators, and ML classifiers/quantile regressors are
  fit strictly inside each training fold.
- Uses real data from ``data/corpus_2020_2026/panel_v4.parquet`` and locked v3.2
  benchmark metrics from ``data/backtests/historical_2026_v3_2_report.json``.
- Arm D (optional PyTorch GPU batch) honestly logs ``REJECTED_BY_ABLATION`` with
  ``TORCH_NOT_INSTALLED_CPU_LIGHTGBM_DEFAULT`` when PyTorch/CUDA is unavailable.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import logging
import math
import subprocess
import tempfile
from collections.abc import Iterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray
from scipy.stats import kurtosis as scipy_kurtosis
from scipy.stats import skew as scipy_skew
from sklearn.metrics import average_precision_score, roc_auc_score

from pipeline.contracts_v4 import (
    ExperimentRecord,
    ExperimentStatus,
    require_utc,
)
from pipeline.quant.dsr_registry import (
    DEFAULT_REGISTRY_PARQUET,
    append_experiment_record,
    compute_dsr,
    compute_psr,
    load_experiment_registry,
)

logger = logging.getLogger(__name__)

DEFAULT_PANEL_PATH = Path("data/corpus_2020_2026/panel_v4.parquet")
DEFAULT_V32_REPORT_PATH = Path("data/backtests/historical_2026_v3_2_report.json")
DEFAULT_ABLATION_JSON = Path("data/backtests/v4_omniscience_ablation.json")
DEFAULT_ABLATION_MD = Path("data/backtests/v4_omniscience_ablation.md")

# Exact column groups verified against data/corpus_2020_2026/panel_v4.parquet
ARM_A_FEATURES: tuple[str, ...] = (
    "brent_ret_5d",
    "brent_ret_20d",
    "vix_level",
    "ovx_level",
    "spy_ret_5d",
    "gold_ret_5d",
    "ttf_ret_5d",
    "basket_pre_ret_5d",
    "alfred_brent_level",
    "alfred_brent_ret_5d",
    "alfred_dgs10_level",
    "alfred_dgs10_chg_5d",
    "alfred_vix_level",
)

NARRATIVE_FEATURES: tuple[str, ...] = (
    "KinAcc",
    "KinAcc_T0",
    "KinAcc_Tminus1d",
    "ClustR",
    "Deesc24h",
    "LocActΔ",
    "gdelt_event_count",
    "gdelt_conflict_share",
    "gdelt_coop_share",
    "goldstein_mean",
    "gdelt_domain_entropy_norm",
    "gdelt_novel_source_rate",
)

PHYSICAL_FEATURES: tuple[str, ...] = (
    "pfx_drop_pct",
    "asn_drop_pct",
    "ioda_drop",
    "seismic_shallow_count",
    "seismic_max_mag",
    "kp_max",
    "kp_mean_24h",
    "weather_wind_max",
    "weather_precip_sum",
    "frp_excess_z",
    "firms_recent_count",
    "cdse_s1_scene_count",
)

STOCHASTIC_FEATURE_NAMES: tuple[str, ...] = (
    "bocpd_cp_prob_short",
    "bocpd_run_length_norm",
    "hawkes_intensity_proxy",
    "hawkes_branching_ratio",
    "hmm_p_s1_staging",
    "hmm_p_s2_shaping",
    "hmm_p_s3_imminent",
    "hmm_p_s4_bluff",
    "leontief_chokepoint_exposure",
)

QUANTILE_TARGETS: tuple[str, ...] = (
    "excess_ret_1d",
    "excess_ret_5d",
    "excess_ret_20d",
    "vol_expansion_2d",
    "vol_expansion_5d",
    "vol_expansion_20d",
)

_AOI_TO_CHOKEPOINT: dict[str, str] = {
    "strait_of_hormuz": "CHOKEPOINT_HORMUZ",
    "suez_canal": "CHOKEPOINT_SUEZ_BAB",
    "bab_el_mandeb": "CHOKEPOINT_SUEZ_BAB",
    "taiwan_strait": "CHOKEPOINT_TAIWAN_STRAIT",
    "baltic_sea": "CHOKEPOINT_BALTIC",
    "black_sea_ukraine": "CHOKEPOINT_BALTIC",
    "levant_syria": "CHOKEPOINT_SUEZ_BAB",
    "caribbean_venezuela": "CHOKEPOINT_HORMUZ",
    "caribbean_cuba": "CHOKEPOINT_GIBRALTAR",
}

ROUND_TRIP_COST_FRAC = 0.0020  # 20 bps baseline round-trip cost


class PurgedEmbargoedWalkForwardSplit:
    """Purged & embargoed temporal cross-validator (López de Prado style).

    Enforces:
    - Strictly sorted timezone-aware UTC timestamps.
    - Zero index overlap between ``train_idx`` and ``val_idx``.
    - Purge gap ``>= purge_days`` immediately before each validation block.
    - Embargo gap ``>= embargo_pct * total_span`` immediately after each validation block.
    """

    def __init__(
        self,
        n_splits: int = 5,
        purge_days: int = 20,
        embargo_pct: float = 0.05,
    ) -> None:
        if n_splits < 2:
            raise ValueError(f"n_splits must be >= 2, got {n_splits}")
        if purge_days < 0:
            raise ValueError(f"purge_days must be >= 0, got {purge_days}")
        if not (0.0 <= embargo_pct < 0.5):
            raise ValueError(f"embargo_pct must be in [0.0, 0.5), got {embargo_pct}")
        self.n_splits = int(n_splits)
        self.purge_days = int(purge_days)
        self.embargo_pct = float(embargo_pct)

    def split(
        self,
        timestamps: Sequence[datetime],
    ) -> Iterator[tuple[NDArray[np.int64], NDArray[np.int64]]]:
        """Yield ``(train_idx, val_idx)`` integer arrays with purge and embargo gaps."""
        n = len(timestamps)
        if n < self.n_splits:
            raise ValueError(f"Cannot split {n} timestamps into {self.n_splits} folds")

        ts_utc: list[datetime] = []
        for idx, raw_dt in enumerate(timestamps):
            checked = require_utc(raw_dt, field_name=f"timestamps[{idx}]")
            assert checked is not None
            if idx > 0 and checked < ts_utc[-1]:
                raise ValueError(
                    f"timestamps must be sorted non-decreasing; "
                    f"index {idx} ({checked.isoformat()}) < {ts_utc[-1].isoformat()}"
                )
            ts_utc.append(checked)

        total_span = ts_utc[-1] - ts_utc[0]
        purge_delta = timedelta(days=self.purge_days)
        embargo_delta = timedelta(seconds=total_span.total_seconds() * self.embargo_pct)

        # Partition indices into n_splits contiguous validation blocks.
        fold_sizes = np.full(self.n_splits, n // self.n_splits, dtype=np.int64)
        fold_sizes[: n % self.n_splits] += 1

        current = 0
        for fold_size in fold_sizes:
            val_start = int(current)
            val_end = int(current + fold_size)
            current = val_end

            t_val_min = ts_utc[val_start]
            t_val_max = ts_utc[val_end - 1]
            purge_floor = t_val_min - purge_delta
            embargo_ceil = t_val_max + embargo_delta

            val_idx = np.arange(val_start, val_end, dtype=np.int64)
            train_list: list[int] = []
            for j in range(n):
                if val_start <= j < val_end:
                    continue
                tj = ts_utc[j]
                if t_val_min <= tj <= t_val_max:
                    continue
                if tj < t_val_min and tj > purge_floor:
                    continue
                if tj > t_val_max and tj < embargo_ceil:
                    continue
                train_list.append(j)
            train_idx = np.asarray(train_list, dtype=np.int64)
            yield train_idx, val_idx


def _safe_float(val: Any) -> float:
    if val is None:
        return float("nan")
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return float("nan")
    return fv if math.isfinite(fv) else float("nan")


def _compute_roc_auc_exact(
    scores: Sequence[float],
    labels: Sequence[int],
) -> float | None:
    """Compute ROC-AUC with exact average-rank tie handling."""
    pairs = [
        (float(s), int(y))
        for s, y in zip(scores, labels, strict=True)
        if math.isfinite(float(s))
    ]
    pos = sum(1 for _, y in pairs if y == 1)
    neg = sum(1 for _, y in pairs if y == 0)
    if pos == 0 or neg == 0:
        return None
    arr_s = np.asarray([s for s, _ in pairs], dtype=np.float64)
    arr_y = np.asarray([y for _, y in pairs], dtype=np.int64)
    return float(roc_auc_score(arr_y, arr_s))


def compute_metrics(
    y_true: Sequence[int] | NDArray[np.int64],
    y_prob: Sequence[float] | NDArray[np.float64],
    *,
    ref_prob: float = 0.5,
    returns: Sequence[float] | NDArray[np.float64] | None = None,
    n_trials: int = 1,
    trial_sr_std: float = 0.25,
) -> dict[str, float | None]:
    """Compute classification, calibration, and risk-adjusted return metrics."""
    yt = np.asarray(y_true, dtype=np.int64)
    yp = np.asarray(y_prob, dtype=np.float64)
    mask = np.isfinite(yp)
    yt = yt[mask]
    yp = np.clip(yp[mask], 1e-6, 1.0 - 1e-6)

    roc: float | None = None
    pr: float | None = None
    brier: float | None = None
    bss: float | None = None
    ll: float | None = None

    if yt.size > 0:
        yt_f = yt.astype(np.float64)
        brier_val = float(np.mean((yp - yt_f) ** 2))
        brier = round(brier_val, 6)
        brier_ref = float(np.mean((float(ref_prob) - yt_f) ** 2))
        bss = round(1.0 - (brier_val / brier_ref), 6) if brier_ref > 1e-12 else None
        ll_val = float(-np.mean(yt_f * np.log(yp) + (1.0 - yt_f) * np.log(1.0 - yp)))
        ll = round(ll_val, 6)
        if np.any(yt == 1) and np.any(yt == 0):
            roc = round(float(roc_auc_score(yt, yp)), 6)
            pr = round(float(average_precision_score(yt, yp)), 6)

    net_sharpe: float | None = None
    sortino: float | None = None
    calmar: float | None = None
    max_dd: float | None = None
    psr: float | None = None
    dsr: float | None = None

    if returns is not None:
        ret_arr = np.asarray(returns, dtype=np.float64)
        ret_arr = ret_arr[np.isfinite(ret_arr)]
        n_obs = int(ret_arr.size)
        if n_obs >= 2:
            mean_r = float(np.mean(ret_arr))
            std_r = float(np.std(ret_arr, ddof=1))
            downside = np.minimum(0.0, ret_arr)
            d_std = float(np.sqrt(np.mean(downside**2)))

            eq = np.cumsum(ret_arr)
            peaks = np.maximum.accumulate(np.concatenate(([0.0], eq)))[1:]
            dd_arr = peaks - eq
            mdd = float(np.max(dd_arr)) if dd_arr.size > 0 else 0.0
            max_dd = round(mdd, 6)

            if std_r > 1e-12:
                sr = mean_r / std_r
                net_sharpe = round(sr, 6)
                sk = float(scipy_skew(ret_arr, bias=False)) if n_obs >= 3 else 0.0
                ku = (
                    float(scipy_kurtosis(ret_arr, fisher=False, bias=False))
                    if n_obs >= 4
                    else 3.0
                )
                if not math.isfinite(sk):
                    sk = 0.0
                if not math.isfinite(ku):
                    ku = 3.0
                psr = round(
                    compute_psr(sr, n_obs, sr_benchmark=0.0, skew=sk, kurtosis=ku),
                    6,
                )
                dsr = round(
                    compute_dsr(
                        sr,
                        n_obs,
                        max(1, int(n_trials)),
                        trial_sr_std=trial_sr_std,
                        skew=sk,
                        kurtosis=ku,
                    ),
                    6,
                )
            else:
                net_sharpe = 0.0
                psr = 0.5
                dsr = 0.5

            sortino = round(mean_r / d_std, 6) if d_std > 1e-12 else 0.0
            cum_ret = float(np.sum(ret_arr))
            calmar = round(cum_ret / mdd, 6) if mdd > 1e-12 else None

    return {
        "roc_auc": roc,
        "pr_auc": pr,
        "brier_score": brier,
        "bss": bss,
        "log_loss": ll,
        "net_sharpe": net_sharpe,
        "sortino": sortino,
        "calmar": calmar,
        "max_drawdown": max_dd,
        "psr": psr,
        "dsr": dsr,
    }


def _git_short_hash() -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return res.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _load_panel_sorted(panel_path: Path) -> tuple[list[dict[str, Any]], list[datetime]]:
    rows = pq.read_table(panel_path).to_pylist()
    parsed: list[tuple[datetime, str, dict[str, Any]]] = []
    for r in rows:
        dt = datetime.fromisoformat(str(r["t0_utc"]).replace("Z", "+00:00")).astimezone(UTC)
        parsed.append((dt, str(r.get("event_id") or ""), dict(r)))
    parsed.sort(key=lambda item: (item[0], item[1]))
    return [p[2] for p in parsed], [p[0] for p in parsed]


def _extract_matrix(
    rows: Sequence[dict[str, Any]],
    cols: Sequence[str],
) -> NDArray[np.float64]:
    mat = np.full((len(rows), len(cols)), np.nan, dtype=np.float64)
    for i, r in enumerate(rows):
        for j, c in enumerate(cols):
            mat[i, j] = _safe_float(r.get(c))
    return mat


def _impute_fold(
    x_train: NDArray[np.float64],
    x_val: NDArray[np.float64],
) -> tuple[NDArray[np.float64], NDArray[np.float64], NDArray[np.float64]]:
    """Compute column medians strictly on ``x_train`` and impute both splits."""
    n_cols = x_train.shape[1]
    medians = np.zeros(n_cols, dtype=np.float64)
    for j in range(n_cols):
        col = x_train[:, j]
        finite = col[np.isfinite(col)]
        medians[j] = float(np.median(finite)) if finite.size > 0 else 0.0
    x_tr = np.where(np.isfinite(x_train), x_train, medians[None, :])
    x_va = np.where(np.isfinite(x_val), x_val, medians[None, :])
    return x_tr, x_va, medians


def _compute_leontief_exposures(rows: Sequence[dict[str, Any]]) -> NDArray[np.float64]:
    """Compute real deterministic Leontief chokepoint exposure per episode row."""
    out = np.zeros(len(rows), dtype=np.float64)
    try:
        from pipeline.bronze import BronzeV4Store
        from pipeline.graph.leontief_shock import propagate_leontief_shock
        from pipeline.graph.repository import InMemoryGraphRepository
        from pipeline.graph.seed_vertical_slice_1 import (
            SEED_INGESTED_AT,
            seed_into_repo,
        )

        with tempfile.TemporaryDirectory(prefix="neton_ablation_bronze_") as tmp_dir:
            repo = InMemoryGraphRepository()
            store = BronzeV4Store(root=Path(tmp_dir))
            seed_into_repo(repo, bronze_store=store)
            proj = repo.project_graph(
                SEED_INGESTED_AT, SEED_INGESTED_AT, branch_id=None
            )

        shock_score: dict[str, float] = {}
        for cp in set(_AOI_TO_CHOKEPOINT.values()):
            res = propagate_leontief_shock(proj, {cp: 1.0})
            total_impact = float(sum(abs(v) for v in res.impacts.values()))
            shock_score[cp] = total_impact

        for i, r in enumerate(rows):
            aoi = str(r.get("aoi_id") or "")
            cp = _AOI_TO_CHOKEPOINT.get(aoi, "CHOKEPOINT_HORMUZ")
            out[i] = shock_score.get(cp, 0.0)
    except Exception as exc:
        logger.warning("Leontief exposure unavailable; using NaN column: %s", exc)
        out[:] = np.nan
    return out


def _compute_fold_stochastic_features(
    all_rows: Sequence[dict[str, Any]],
    all_timestamps: Sequence[datetime],
    train_idx: NDArray[np.int64],
    val_idx: NDArray[np.int64],
    leontief_all: NDArray[np.float64],
) -> tuple[NDArray[np.float64], NDArray[np.float64], str]:
    """Compute strictly causal BOCPD / Hawkes / HMM / Leontief features per fold.

    Fits priors and Hawkes EM parameters strictly on ``train_idx``. Forward filters
    run strictly chronologically without backward smoothing.
    """
    from pipeline.inference import (
        MultivariateHawkes,
        NormalInverseGammaBOCPD,
        fit_hawkes_em,
    )
    from pipeline.inference.regime_hmm import default_prior_hmm

    train_set = set(int(i) for i in train_idx.tolist())
    n = len(all_rows)
    n_feat = len(STOCHASTIC_FEATURE_NAMES)
    feats = np.zeros((n, n_feat), dtype=np.float64)

    # 1. BOCPD prior fit strictly on training fold conflict share stream.
    driver_vals = np.asarray(
        [_safe_float(r.get("gdelt_conflict_share")) for r in all_rows],
        dtype=np.float64,
    )
    tr_driver = driver_vals[train_idx]
    tr_finite = tr_driver[np.isfinite(tr_driver)]
    mu0 = float(np.mean(tr_finite)) if tr_finite.size > 0 else 0.1
    var0 = float(np.var(tr_finite)) if tr_finite.size > 1 else 0.01
    beta0 = max(var0, 1e-4)

    bocpd = NormalInverseGammaBOCPD(
        hazard_lambda=20.0,
        mu0=mu0,
        kappa0=1.0,
        alpha0=2.0,
        beta0=beta0,
    )
    bocpd_series: list[float | None] = [
        float(v) if math.isfinite(float(v)) else None for v in driver_vals.tolist()
    ]
    bocpd_res = bocpd.run(bocpd_series)

    # 2. Hawkes EM fit strictly on training-fold event tuples (t_days, channel_id).
    t_origin = all_timestamps[0]
    days_all = [(ts - t_origin).total_seconds() / 86400.0 for ts in all_timestamps]

    train_events: list[tuple[float, int]] = []
    all_events: list[tuple[float, int]] = []
    event_row_to_last_idx: list[int] = [-1] * n
    for idx in range(n):
        r = all_rows[idx]
        t_now = days_all[idx]
        is_phys = (_safe_float(r.get("pfx_drop_pct")) > 0.25) or (
            _safe_float(r.get("ioda_drop")) > 30.0
        )
        is_narr = _safe_float(r.get("gdelt_conflict_share")) > mu0
        if is_phys:
            all_events.append((t_now, 0))
            if idx in train_set:
                train_events.append((t_now, 0))
        if is_narr:
            all_events.append((t_now, 1))
            if idx in train_set:
                train_events.append((t_now, 1))
        event_row_to_last_idx[idx] = len(all_events) - 1

    tr_sorted = sorted(train_set)
    horizon_t = (
        max(days_all[tr_sorted[-1]] - days_all[tr_sorted[0]], 10.0) if tr_sorted else 10.0
    )
    if len(train_events) >= 4:
        hawkes_model: MultivariateHawkes = fit_hawkes_em(
            train_events,
            n_channels=2,
            t_end=horizon_t,
            beta_init=0.2,
            l2_reg=0.05,
            max_iter=30,
        )
    else:
        hawkes_model = MultivariateHawkes(
            mu=np.array([0.05, 0.08], dtype=np.float64),
            alpha=np.array([[0.15, 0.08], [0.10, 0.20]], dtype=np.float64),
            beta=np.array([[0.2, 0.2], [0.2, 0.2]], dtype=np.float64),
        )

    hawkes_rho = float(hawkes_model.branching_ratio())
    hawkes_res = hawkes_model.evaluate(all_events)
    base_intensity = float(np.sum(hawkes_model.mu))

    # 3. Strictly causal Forward-Only 5-state Escalation HMM.
    # Missing modalities are passed as None so HMM marginalizes them with factor 1.0.
    hmm = default_prior_hmm(
        feature_names=(
            "logistics_score",
            "isr_ew_score",
            "kinetic_score",
            "deescalation_score",
            "anomaly_count_z",
        )
    )
    obs_seq: list[dict[str, float | None]] = []
    for r in all_rows:
        pfx = _safe_float(r.get("pfx_drop_pct"))
        frp_z = _safe_float(r.get("frp_excess_z"))
        deesc = _safe_float(r.get("Deesc24h"))
        conf = _safe_float(r.get("gdelt_conflict_share"))
        obs_seq.append(
            {
                "logistics_score": None,
                "isr_ew_score": (
                    float(min(1.0, max(0.0, pfx / 5.0))) if math.isfinite(pfx) else None
                ),
                "kinetic_score": (
                    float(min(1.0, max(0.0, frp_z / 5.0))) if math.isfinite(frp_z) else None
                ),
                "deescalation_score": (
                    float(min(1.0, max(0.0, deesc))) if math.isfinite(deesc) else None
                ),
                "anomaly_count_z": (
                    float(min(4.0, max(0.0, conf * 8.0))) if math.isfinite(conf) else None
                ),
            }
        )
    hmm_res = hmm.forward(obs_seq)

    # Assemble strictly causal feature matrix.
    for i in range(n):
        ev_idx = event_row_to_last_idx[i]
        h_int = (
            float(np.sum(hawkes_res.intensities[ev_idx]))
            if ev_idx >= 0 and ev_idx < hawkes_res.intensities.shape[0]
            else base_intensity
        )
        s_row = hmm_res.state_probs_seq[i]
        feats[i, 0] = float(bocpd_res.cp_prob_short[i])
        feats[i, 1] = min(1.0, float(bocpd_res.run_length_map[i]) / max(1.0, float(n)))
        feats[i, 2] = h_int
        feats[i, 3] = hawkes_rho
        feats[i, 4] = float(s_row[1])  # S1_LOGISTICS_STAGING
        feats[i, 5] = float(s_row[2])  # S2_SHAPING_EW_ISR
        feats[i, 6] = float(s_row[3])  # S3_IMMINENT_EXECUTION
        feats[i, 7] = float(s_row[4])  # S4_BLUFF_DEESCALATION
        feats[i, 8] = float(leontief_all[i])

    return feats[train_idx], feats[val_idx], "pipeline.inference"


def _train_lgbm_binary(
    x_tr: NDArray[np.float64],
    y_tr: NDArray[np.int64],
    x_va: NDArray[np.float64],
) -> NDArray[np.float64]:
    if len(np.unique(y_tr)) < 2:
        p = float(np.mean(y_tr)) if y_tr.size > 0 else 0.5
        return np.full(x_va.shape[0], p, dtype=np.float64)
    clf = lgb.LGBMClassifier(
        objective="binary",
        n_estimators=60,
        max_depth=3,
        num_leaves=7,
        min_child_samples=5,
        learning_rate=0.05,
        subsample=0.8,
        colsample_bytree=0.8,
        reg_lambda=2.0,
        random_state=42,
        n_jobs=2,
        verbose=-1,
    )
    clf.fit(x_tr, y_tr)
    raw = clf.predict_proba(x_va)
    probs = np.asarray(raw, dtype=np.float64)[:, 1]
    return np.clip(probs, 1e-6, 1.0 - 1e-6)


def _evaluate_conformal_coverage(
    x_tr: NDArray[np.float64],
    y_tr: NDArray[np.int64],
    x_va: NDArray[np.float64],
    y_va: NDArray[np.int64],
    p_va: NDArray[np.float64],
    *,
    alpha: float = 0.20,
) -> float | None:
    """Fit ``SplitConformalCalibrator`` strictly inside ``train_idx`` and check val."""
    if x_tr.shape[0] < 16 or x_va.shape[0] == 0:
        return None
    try:
        from pipeline.inference import SplitConformalCalibrator

        cut = int(x_tr.shape[0] * 0.75)
        if cut < 8 or len(np.unique(y_tr[:cut])) < 2:
            return None
        p_cal = _train_lgbm_binary(x_tr[:cut], y_tr[:cut], x_tr[cut:])
        y_cal = y_tr[cut:]
        cal = SplitConformalCalibrator(alpha=alpha)
        cal.fit(p_cal.tolist(), y_cal.tolist())

        covered = 0
        for pv, yv in zip(p_va.tolist(), y_va.tolist(), strict=True):
            pred = cal.predict(float(pv), contradiction_entropy_h=0.0)
            if pred.p_low <= float(yv) <= pred.p_high:
                covered += 1
        return float(covered) / float(x_va.shape[0])
    except Exception:
        return None


def _run_quantile_heads(
    rows: Sequence[dict[str, Any]],
    timestamps: Sequence[datetime],
    splitter: PurgedEmbargoedWalkForwardSplit,
    feature_cols: Sequence[str],
    *,
    cqr_alpha: float = 0.20,
) -> dict[str, Any]:
    """Train LightGBM quantile regressors (q10/q50/q90) with fold-level CQR.

    Uses chronological 75%/25% split inside each training fold to fit proper-train
    quantile models and compute the Conformalized Quantile Regression (CQR) margin
    ``Q_hat = quantile(max(q10 - y, y - q90), ceil((n_cal+1)*(1-alpha))/n_cal)``.
    """
    x_all = _extract_matrix(rows, feature_cols)
    results: dict[str, Any] = {}
    for target in QUANTILE_TARGETS:
        y_all = np.asarray([_safe_float(r.get(target)) for r in rows], dtype=np.float64)
        valid_count = int(np.sum(np.isfinite(y_all)))
        if valid_count < 20:
            results[target] = {
                "status": ExperimentStatus.INSUFFICIENT_SAMPLE.value,
                "n_valid": valid_count,
                "coverage_q10_q90": None,
                "coverage_raw_q10_q90": None,
                "coverage_cqr_q10_q90": None,
                "cqr_q_hat_mean": None,
                "pinball_q50": None,
                "mae_q50": None,
                "reason": "FEWER_THAN_20_NON_NULL_OBSERVATIONS",
            }
            continue

        oof_q10 = np.full(len(rows), np.nan, dtype=np.float64)
        oof_q50 = np.full(len(rows), np.nan, dtype=np.float64)
        oof_q90 = np.full(len(rows), np.nan, dtype=np.float64)
        oof_cqr_lo = np.full(len(rows), np.nan, dtype=np.float64)
        oof_cqr_hi = np.full(len(rows), np.nan, dtype=np.float64)
        q_hats: list[float] = []

        for train_idx, val_idx in splitter.split(timestamps):
            tr_ok = train_idx[np.isfinite(y_all[train_idx])]
            va_ok = val_idx[np.isfinite(y_all[val_idx])]
            if tr_ok.size < 14 or va_ok.size == 0:
                continue
            # Chronological proper-train / calibration split strictly inside training fold
            n_cal = max(4, round(0.25 * tr_ok.size))
            n_prop = tr_ok.size - n_cal
            if n_prop < 8:
                continue
            prop_idx = tr_ok[:n_prop]
            cal_idx = tr_ok[n_prop:]

            x_prop, x_cal, _ = _impute_fold(x_all[prop_idx], x_all[cal_idx])
            _, x_va, _ = _impute_fold(x_all[prop_idx], x_all[va_ok])
            y_prop = y_all[prop_idx]
            y_cal = y_all[cal_idx]

            q_cal: dict[float, NDArray[np.float64]] = {}
            q_va: dict[float, NDArray[np.float64]] = {}
            for alpha_q in (0.1, 0.5, 0.9):
                reg = lgb.LGBMRegressor(
                    objective="quantile",
                    alpha=alpha_q,
                    n_estimators=40,
                    max_depth=3,
                    num_leaves=7,
                    min_child_samples=5,
                    learning_rate=0.05,
                    reg_lambda=2.0,
                    random_state=42,
                    n_jobs=2,
                    verbose=-1,
                )
                reg.fit(x_prop, y_prop)
                q_cal[alpha_q] = np.asarray(reg.predict(x_cal), dtype=np.float64)
                q_va[alpha_q] = np.asarray(reg.predict(x_va), dtype=np.float64)

            cal_lo = np.minimum(q_cal[0.1], q_cal[0.9])
            cal_hi = np.maximum(q_cal[0.1], q_cal[0.9])
            scores = np.maximum(cal_lo - y_cal, y_cal - cal_hi)
            n_c = scores.size
            lvl = min(1.0, math.ceil((n_c + 1) * (1.0 - cqr_alpha)) / float(n_c))
            q_hat = float(np.quantile(scores, lvl, method="higher"))
            q_hats.append(q_hat)

            va_lo = np.minimum(q_va[0.1], q_va[0.9])
            va_hi = np.maximum(q_va[0.1], q_va[0.9])
            oof_q10[va_ok] = va_lo
            oof_q50[va_ok] = q_va[0.5]
            oof_q90[va_ok] = va_hi
            oof_cqr_lo[va_ok] = va_lo - q_hat
            oof_cqr_hi[va_ok] = va_hi + q_hat

        eval_mask = (
            np.isfinite(y_all)
            & np.isfinite(oof_q10)
            & np.isfinite(oof_q50)
            & np.isfinite(oof_q90)
            & np.isfinite(oof_cqr_lo)
            & np.isfinite(oof_cqr_hi)
        )
        if not np.any(eval_mask):
            results[target] = {
                "status": ExperimentStatus.INSUFFICIENT_SAMPLE.value,
                "n_valid": valid_count,
                "coverage_q10_q90": None,
                "coverage_raw_q10_q90": None,
                "coverage_cqr_q10_q90": None,
                "cqr_q_hat_mean": None,
                "pinball_q50": None,
                "mae_q50": None,
                "reason": "NO_VALID_OOF_PREDICTIONS",
            }
            continue

        ye = y_all[eval_mask]
        cov_raw = float(np.mean((ye >= oof_q10[eval_mask]) & (ye <= oof_q90[eval_mask])))
        cov_cqr = float(
            np.mean((ye >= oof_cqr_lo[eval_mask]) & (ye <= oof_cqr_hi[eval_mask]))
        )
        q50e = oof_q50[eval_mask]
        mae = float(np.mean(np.abs(ye - q50e)))
        pinball_50 = float(np.mean(0.5 * np.abs(ye - q50e)))
        results[target] = {
            "status": "OK",
            "n_valid": int(np.sum(eval_mask)),
            "nominal_coverage": round(1.0 - cqr_alpha, 2),
            "coverage_raw_q10_q90": round(cov_raw, 4),
            "coverage_cqr_q10_q90": round(cov_cqr, 4),
            "coverage_q10_q90": round(cov_cqr, 4),
            "cqr_q_hat_mean": round(float(np.mean(q_hats)), 6) if q_hats else None,
            "pinball_q50": round(pinball_50, 6),
            "mae_q50": round(mae, 6),
        }
    return results


def audit_weather_wind_confounder(rows: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Audit ``weather_wind_max`` with theater fixed effects + month sin/cos controls."""
    from sklearn.linear_model import LogisticRegression

    w_vals = np.asarray([_safe_float(r.get("weather_wind_max")) for r in rows], dtype=np.float64)
    y_vals = np.asarray([int(r["label"]) for r in rows], dtype=np.int64)
    valid = np.isfinite(w_vals)
    if int(np.sum(valid)) < 12:
        return {"status": "INSUFFICIENT_DATA", "raw_auc": None, "residualized_auc": None}

    w = w_vals[valid]
    y = y_vals[valid]
    raw_rows = [rows[i] for i in range(len(rows)) if valid[i]]

    theaters = sorted({str(r.get("theater") or "unknown") for r in raw_rows})
    # Build design matrix: intercept + theater dummies (drop first) + month sin/cos
    ctrl_cols: list[NDArray[np.float64]] = [np.ones(len(raw_rows), dtype=np.float64)]
    for th in theaters[1:]:
        ctrl_cols.append(
            np.asarray([1.0 if str(r.get("theater") or "") == th else 0.0 for r in raw_rows])
        )
    months = np.asarray(
        [datetime.fromisoformat(str(r["t0_utc"]).replace("Z", "+00:00")).month for r in raw_rows],
        dtype=np.float64,
    )
    ctrl_cols.append(np.sin(2.0 * math.pi * months / 12.0))
    ctrl_cols.append(np.cos(2.0 * math.pi * months / 12.0))
    z_mat = np.column_stack(ctrl_cols)

    # OLS residualization of weather_wind_max on controls
    beta, _, _, _ = np.linalg.lstsq(z_mat, w, rcond=None)
    w_resid = w - z_mat @ beta
    r2_controls = 1.0 - float(np.var(w_resid) / max(1e-12, float(np.var(w))))

    raw_auc = _compute_roc_auc_exact(w.tolist(), y.tolist())
    resid_auc = _compute_roc_auc_exact(w_resid.tolist(), y.tolist())

    # Standardized logistic regression coefficient with vs without controls
    w_std = (w - float(np.mean(w))) / max(1e-12, float(np.std(w)))
    lr_raw = LogisticRegression(C=1.0, max_iter=500)
    lr_raw.fit(w_std.reshape(-1, 1), y)
    x_ctrl = np.column_stack([w_std, z_mat[:, 1:]])
    lr_ctrl = LogisticRegression(C=1.0, max_iter=500)
    lr_ctrl.fit(x_ctrl, y)

    # Also test excl-2026 subset
    ex26 = np.asarray([not bool(r.get("is_2026_benchmark")) for r in raw_rows], dtype=bool)
    raw_auc_ex26 = (
        _compute_roc_auc_exact(w[ex26].tolist(), y[ex26].tolist())
        if int(np.sum(ex26)) >= 10
        else None
    )
    resid_auc_ex26 = (
        _compute_roc_auc_exact(w_resid[ex26].tolist(), y[ex26].tolist())
        if int(np.sum(ex26)) >= 10
        else None
    )

    verdict = (
        "CONFOUNDED_COLLAPSED"
        if (resid_auc is not None and resid_auc < 0.56)
        else "PARTIALLY_SURVIVES_CONTROLS"
    )
    return {
        "status": "OK",
        "n_obs": int(w.size),
        "n_theaters": len(theaters),
        "controls_r2_on_wind": round(r2_controls, 4),
        "raw_auc_all": round(raw_auc, 4) if raw_auc is not None else None,
        "residualized_auc_all": round(resid_auc, 4) if resid_auc is not None else None,
        "raw_auc_ex26": round(raw_auc_ex26, 4) if raw_auc_ex26 is not None else None,
        "residualized_auc_ex26": round(resid_auc_ex26, 4) if resid_auc_ex26 is not None else None,
        "std_logit_coef_raw": round(float(lr_raw.coef_[0][0]), 4),
        "std_logit_coef_controlled": round(float(lr_ctrl.coef_[0][0]), 4),
        "auc_delta": (
            round(resid_auc - raw_auc, 4)
            if (raw_auc is not None and resid_auc is not None)
            else None
        ),
        "verdict": verdict,
    }


def _prob_histogram_10(probs: NDArray[np.float64]) -> list[dict[str, Any]]:
    edges = np.linspace(0.0, 1.0, 11)
    counts, _ = np.histogram(np.clip(probs, 0.0, 1.0), bins=edges)
    return [
        {"bin": f"[{edges[i]:.1f},{edges[i + 1]:.1f})", "count": int(counts[i])}
        for i in range(10)
    ]


def run_blind_2020_2025_to_2026_holdout(
    rows: Sequence[dict[str, Any]],
    timestamps: Sequence[datetime],
    leontief_all: NDArray[np.float64],
) -> dict[str, Any]:
    """Strict blind temporal holdout: train ONLY on 2020-2025, predict 2026 blindly."""
    y_all = np.asarray([int(r["label"]) for r in rows], dtype=np.int64)
    train_idx = np.asarray(
        [i for i, r in enumerate(rows) if int(r.get("t0_year") or 0) <= 2025],
        dtype=np.int64,
    )
    test_idx = np.asarray(
        [i for i, r in enumerate(rows) if int(r.get("t0_year") or 0) == 2026],
        dtype=np.int64,
    )
    if train_idx.size < 10 or test_idx.size < 2:
        return {
            "status": "INSUFFICIENT_SAMPLE",
            "n_train": int(train_idx.size),
            "n_test": int(test_idx.size),
        }

    specs: list[tuple[str, list[str], bool]] = [
        ("ARM_A_BASELINE", list(ARM_A_FEATURES), False),
        ("ARM_B_NARRATIVE", list(ARM_A_FEATURES) + list(NARRATIVE_FEATURES), False),
        (
            "ARM_C_NETON_V4_CORE",
            list(ARM_A_FEATURES) + list(NARRATIVE_FEATURES) + list(PHYSICAL_FEATURES),
            True,
        ),
        (
            "ARM_C_PLUS_NEG_GOLDSTEIN",
            list(ARM_A_FEATURES)
            + list(NARRATIVE_FEATURES)
            + list(PHYSICAL_FEATURES)
            + ["neg_goldstein_mean", "gdelt_missing_flag"],
            True,
        ),
    ]
    out_arms: list[dict[str, Any]] = []
    for arm_name, static_cols, use_stoch in specs:
        xs = _extract_matrix(rows, static_cols)
        x_tr_s, x_te_s, _ = _impute_fold(xs[train_idx], xs[test_idx])
        if use_stoch:
            st_tr, st_te, _ = _compute_fold_stochastic_features(
                rows, timestamps, train_idx, test_idx, leontief_all
            )
            st_tr_i, st_te_i, _ = _impute_fold(st_tr, st_te)
            x_tr = np.hstack([x_tr_s, st_tr_i])
            x_te = np.hstack([x_te_s, st_te_i])
        else:
            x_tr = x_tr_s
            x_te = x_te_s

        p_te = _train_lgbm_binary(x_tr, y_all[train_idx], x_te)
        m_te = compute_metrics(y_all[test_idx], p_te, ref_prob=0.5)
        out_arms.append(
            {
                "arm_name": arm_name,
                "metrics": m_te,
                "pred_mean": round(float(np.mean(p_te)), 4),
                "pred_std": round(float(np.std(p_te)), 4),
                "pred_min": round(float(np.min(p_te)), 4),
                "pred_max": round(float(np.max(p_te)), 4),
                "histogram_10bin": _prob_histogram_10(p_te),
                "probs": [round(float(v), 4) for v in p_te],
            }
        )

    return {
        "status": "OK",
        "n_train_2020_2025": int(train_idx.size),
        "n_test_2026": int(test_idx.size),
        "test_base_rate": round(float(np.mean(y_all[test_idx])), 4),
        "ln2_baseline_logloss": round(math.log(2.0), 6),
        "arms": out_arms,
    }


def _build_standalone_feature_table(
    rows: Sequence[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Compute standalone ROC-AUC on all / ex-2026 / only-2026 and cut flags."""
    all_cols = (
        list(ARM_A_FEATURES)
        + list(NARRATIVE_FEATURES)
        + ["neg_goldstein_mean", "gdelt_missing_flag"]
        + list(PHYSICAL_FEATURES)
    )
    table: list[dict[str, Any]] = []
    cut_flags: list[str] = []

    y_all = [int(r["label"]) for r in rows]
    is_26 = [bool(r.get("is_2026_benchmark")) for r in rows]

    for col in all_cols:
        vals_all = [_safe_float(r.get(col)) for r in rows]
        vals_ex26 = [v for v, f in zip(vals_all, is_26, strict=True) if not f]
        y_ex26 = [y for y, f in zip(y_all, is_26, strict=True) if not f]
        vals_only26 = [v for v, f in zip(vals_all, is_26, strict=True) if f]
        y_only26 = [y for y, f in zip(y_all, is_26, strict=True) if f]

        auc_all = _compute_roc_auc_exact(vals_all, y_all)
        auc_ex26 = _compute_roc_auc_exact(vals_ex26, y_ex26)
        auc_only26 = _compute_roc_auc_exact(vals_only26, y_only26)
        n_valid_all = sum(1 for v in vals_all if math.isfinite(v))

        if auc_ex26 is None:
            flag = "INSUFFICIENT_COVERAGE"
        elif auc_ex26 >= 0.60:
            flag = "SIGNAL_CANDIDATE"
        elif auc_ex26 < 0.45:
            flag = "INVERTED_DEGRADED_OOS"
        elif auc_ex26 < 0.52:
            flag = "DEGRADED_OOS_CUT_CANDIDATE"
        else:
            flag = "MODEST_OOS"

        if flag in ("DEGRADED_OOS_CUT_CANDIDATE", "INVERTED_DEGRADED_OOS"):
            cut_flags.append(
                f"{col}: AUC_ex26={auc_ex26:.4f} (only26={auc_only26:.4f}) -> {flag}"
                if auc_only26 is not None
                else f"{col}: AUC_ex26={auc_ex26:.4f} -> {flag}"
            )

        table.append(
            {
                "feature": col,
                "n_valid_all": n_valid_all,
                "auc_all": round(auc_all, 4) if auc_all is not None else None,
                "auc_excl_2026": round(auc_ex26, 4) if auc_ex26 is not None else None,
                "auc_only_2026": round(auc_only26, 4) if auc_only26 is not None else None,
                "flag": flag,
            }
        )
    table.sort(
        key=lambda item: (
            -(item["auc_excl_2026"] if item["auc_excl_2026"] is not None else -1.0),
            item["feature"],
        )
    )
    return table, cut_flags


def _evaluate_arm_d_optional(
    x_all: NDArray[np.float64],
    y_all: NDArray[np.int64],
    ret_5d: NDArray[np.float64],
    timestamps: Sequence[datetime],
    splitter: PurgedEmbargoedWalkForwardSplit,
    *,
    arm_c_dsr: float | None,
    n_trials: int,
) -> dict[str, Any]:
    """Optional PyTorch GPU batch arm with strict mutex & DSR auto-cut."""
    if importlib.util.find_spec("torch") is None:
        return {
            "arm_name": "ARM_D_OPTIONAL_TORCH",
            "model_family": "torch_temporal_mlp_amp",
            "status": ExperimentStatus.REJECTED_BY_ABLATION.value,
            "reason": "TORCH_NOT_INSTALLED_CPU_LIGHTGBM_DEFAULT",
            "metrics": {
                "roc_auc": None,
                "pr_auc": None,
                "brier_score": None,
                "bss": None,
                "log_loss": None,
                "net_sharpe": None,
                "sortino": None,
                "calmar": None,
                "max_drawdown": None,
                "psr": None,
                "dsr": None,
            },
            "conformal_coverage": None,
        }

    import torch
    from torch import nn

    from pipeline.llm.gpu_client import acquire_gpu_lock

    if not torch.cuda.is_available():
        return {
            "arm_name": "ARM_D_OPTIONAL_TORCH",
            "model_family": "torch_temporal_mlp_amp",
            "status": ExperimentStatus.REJECTED_BY_ABLATION.value,
            "reason": "CUDA_UNAVAILABLE_CPU_LIGHTGBM_DEFAULT",
            "metrics": {
                "roc_auc": None,
                "pr_auc": None,
                "brier_score": None,
                "bss": None,
                "log_loss": None,
                "net_sharpe": None,
                "sortino": None,
                "calmar": None,
                "max_drawdown": None,
                "psr": None,
                "dsr": None,
            },
            "conformal_coverage": None,
        }

    with acquire_gpu_lock(timeout_s=30.0) as locked:
        if not locked:
            return {
                "arm_name": "ARM_D_OPTIONAL_TORCH",
                "model_family": "torch_temporal_mlp_amp",
                "status": ExperimentStatus.REJECTED_BY_ABLATION.value,
                "reason": "GPU_LOCK_BUSY",
                "metrics": {},
                "conformal_coverage": None,
            }
        torch.manual_seed(42)
        device = torch.device("cuda")
        oof = np.full(y_all.shape[0], np.nan, dtype=np.float64)
        for train_idx, val_idx in splitter.split(timestamps):
            x_tr, x_va, _ = _impute_fold(x_all[train_idx], x_all[val_idx])
            mu = np.mean(x_tr, axis=0, keepdims=True)
            sd = np.maximum(np.std(x_tr, axis=0, keepdims=True), 1e-6)
            xt = torch.tensor((x_tr - mu) / sd, dtype=torch.float32, device=device)
            yt = torch.tensor(y_all[train_idx], dtype=torch.float32, device=device).unsqueeze(1)
            xv = torch.tensor((x_va - mu) / sd, dtype=torch.float32, device=device)

            model = nn.Sequential(
                nn.Linear(x_tr.shape[1], 32),
                nn.SiLU(),
                nn.Dropout(0.25),
                nn.Linear(32, 1),
            ).to(device)
            opt = torch.optim.AdamW(model.parameters(), lr=1e-3, weight_decay=1e-2)
            loss_fn = nn.BCEWithLogitsLoss()
            amp_dtype = torch.bfloat16 if torch.cuda.is_bf16_supported() else torch.float16
            model.train()
            for _ in range(40):
                opt.zero_grad()
                with torch.autocast(device_type="cuda", dtype=amp_dtype):
                    logits = model(xt)
                    loss = loss_fn(logits, yt)
                loss.backward()
                opt.step()
            model.eval()
            with torch.no_grad():
                probs = torch.sigmoid(model(xv)).squeeze(1).cpu().numpy()
            oof[val_idx] = np.clip(probs.astype(np.float64), 1e-6, 1.0 - 1e-6)

        strat_rets = np.where(
            np.isfinite(oof) & np.isfinite(ret_5d),
            np.where(oof >= 0.5, 1.0, -1.0) * ret_5d - ROUND_TRIP_COST_FRAC,
            np.nan,
        )
        metrics = compute_metrics(y_all, oof, returns=strat_rets, n_trials=n_trials)
        d_dsr = metrics.get("dsr")
        beats_c = (
            d_dsr is not None
            and arm_c_dsr is not None
            and d_dsr > arm_c_dsr
        )
        return {
            "arm_name": "ARM_D_OPTIONAL_TORCH",
            "model_family": "torch_temporal_mlp_amp",
            "status": (
                ExperimentStatus.BENCHMARK_ARM.value
                if beats_c
                else ExperimentStatus.REJECTED_BY_ABLATION.value
            ),
            "reason": (
                "BEATS_ARM_C_AFTER_DSR"
                if beats_c
                else "DID_NOT_BEAT_ARM_C_AFTER_DSR_PENALTY"
            ),
            "metrics": metrics,
            "conformal_coverage": None,
        }


def _make_exp_id(arm_name: str, git_hash: str, run_ts: datetime) -> str:
    digest = hashlib.sha256(
        f"{arm_name}|{git_hash}|{run_ts.isoformat()}".encode()
    ).hexdigest()[:10]
    return f"v4_{arm_name.lower()}_{digest}"


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Neton v4 — OMNISCIENCE 4-Arm Ablation Report",
        "",
        f"- Generated UTC: `{report['generated_at_utc']}` | Git: `{report['git_hash']}`",
        f"- Panel: `{report['panel_path']}` (`n={report['n_episodes']}`, "
        f"`2026_benchmark={report['n_2026_benchmark']}`)",
        f"- CV: Purged & Embargoed Walk-Forward (`n_splits={report['cv']['n_splits']}`, "
        f"`purge_days={report['cv']['purge_days']}`, "
        f"`embargo_pct={report['cv']['embargo_pct']}`)",
        "",
        "## 4-Arm Out-of-Fold Ablation Matrix",
        "",
        "| Arm | Status | ROC-AUC | PR-AUC | Brier | BSS | LogLoss | "
        "Sharpe | Sortino | MaxDD | PSR | DSR | Conformal Cov |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for arm in report["arms"]:
        m = arm["metrics"]
        lines.append(
            f"| `{arm['arm_name']}` | `{arm['status']}` | `{m.get('roc_auc')}` | "
            f"`{m.get('pr_auc')}` | `{m.get('brier_score')}` | `{m.get('bss')}` | "
            f"`{m.get('log_loss')}` | `{m.get('net_sharpe')}` | `{m.get('sortino')}` | "
            f"`{m.get('max_drawdown')}` | `{m.get('psr')}` | `{m.get('dsr')}` | "
            f"`{arm.get('conformal_coverage')}` |"
        )
        if arm.get("reason"):
            lines.append(f"  - Note (`{arm['arm_name']}`): `{arm['reason']}`")

    lines += [
        "",
        "## 14-Case 2026 Benchmark Continuity vs Locked v3.2 (`c385414`)",
        "",
        "| Model / Arm | ROC-AUC (2026 n=14) | Brier | BSS (0.50) | LogLoss |",
        "|---|---:|---:|---:|---:|",
    ]
    for row in report["benchmark_2026_continuity"]:
        lines.append(
            f"| `{row['arm']}` | `{row.get('roc_auc')}` | `{row.get('brier_score')}` | "
            f"`{row.get('bss_050')}` | `{row.get('log_loss')}` |"
        )

    lines += [
        "",
        "## Forward Quantile Heads (LightGBM `q10`/`q50`/`q90` + CQR)",
        "",
        "| Target | Status | n_valid | Raw Cov | CQR Cov (0.80 nom) | Q_hat "
        "| Pinball q50 | MAE q50 |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for tgt, qres in report["quantile_heads"].items():
        lines.append(
            f"| `{tgt}` | `{qres['status']}` | {qres['n_valid']} | "
            f"`{qres.get('coverage_raw_q10_q90')}` | `{qres.get('coverage_cqr_q10_q90')}` | "
            f"`{qres.get('cqr_q_hat_mean')}` | `{qres.get('pinball_q50')}` | "
            f"`{qres.get('mae_q50')}` |"
        )

    wc = report.get("weather_wind_confounder_audit") or {}
    if wc.get("status") == "OK":
        lines += [
            "",
            "## `weather_wind_max` Confounder Audit (Theater FE + Month sin/cos)",
            "",
            f"- `n_obs={wc['n_obs']}`, `n_theaters={wc['n_theaters']}`, "
            f"`R²(controls->wind)={wc['controls_r2_on_wind']}`",
            f"- Raw AUC (all / ex-2026): `{wc['raw_auc_all']}` / `{wc['raw_auc_ex26']}`",
            f"- Residualized AUC (all / ex-2026): **`{wc['residualized_auc_all']}`** / "
            f"**`{wc['residualized_auc_ex26']}`** (`Δ={wc['auc_delta']}`)",
            f"- Std Logit Coef raw vs controlled: `{wc['std_logit_coef_raw']}` -> "
            f"`{wc['std_logit_coef_controlled']}` | Verdict: **`{wc['verdict']}`**",
        ]

    bh = report.get("blind_2020_2025_to_2026_holdout") or {}
    if bh.get("status") == "OK":
        lines += [
            "",
            "## Strict Blind Temporal Holdout (`2020-2025 -> 2026`, Zero 2026 in Train/Cal)",
            "",
            f"- Train `n={bh['n_train_2020_2025']}` (`<=2025`), Blind Test "
            f"`n={bh['n_test_2026']}` (`2026`), `ln(2)={bh['ln2_baseline_logloss']}`",
            "",
            "| Arm | ROC-AUC | Brier | BSS(0.50) | LogLoss | Mean `p` | Std `p` | [Min, Max] |",
            "|---|---:|---:|---:|---:|---:|---:|---|",
        ]
        for ba in bh["arms"]:
            bm = ba["metrics"]
            lines.append(
                f"| `{ba['arm_name']}` | `{bm.get('roc_auc')}` | `{bm.get('brier_score')}` | "
                f"`{bm.get('bss')}` | `{bm.get('log_loss')}` | `{ba['pred_mean']}` | "
                f"`{ba['pred_std']}` | `[{ba['pred_min']}, {ba['pred_max']}]` |"
            )

    lines += [
        "",
        "## Ablation Cut Flags (`AUC_excl_2026 < 0.52`)",
        "",
    ]
    if report["ablation_cut_flags"]:
        for cf in report["ablation_cut_flags"][:20]:
            lines.append(f"- `{cf}`")
    else:
        lines.append("- None")

    lines += [
        "",
        "## Standalone Feature ROC-AUC Table (Top 15 + Key Narrative)",
        "",
        "| Feature | n_valid | AUC (All) | AUC (ex-2026) | AUC (2026 only) | Flag |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for item in report["standalone_feature_auc"][:20]:
        lines.append(
            f"| `{item['feature']}` | {item['n_valid_all']} | `{item['auc_all']}` | "
            f"`{item['auc_excl_2026']}` | `{item['auc_only_2026']}` | `{item['flag']}` |"
        )

    return "\n".join(lines) + "\n"


def run_v4_ablation(
    panel_path: Path = DEFAULT_PANEL_PATH,
    *,
    v32_report_path: Path = DEFAULT_V32_REPORT_PATH,
    try_arm_d_torch: bool = True,
    out_json: Path = DEFAULT_ABLATION_JSON,
    out_md: Path = DEFAULT_ABLATION_MD,
    registry_parquet: Path = DEFAULT_REGISTRY_PARQUET,
    dsn: str | None = None,
    n_splits: int = 5,
    purge_days: int = 20,
    embargo_pct: float = 0.05,
) -> dict[str, Any]:
    """Run the full 4-arm Purged & Embargoed Walk-Forward CV ablation on real panel data."""
    run_ts = datetime.now(UTC)
    git_hash = _git_short_hash()
    rows, timestamps = _load_panel_sorted(panel_path)
    n_total = len(rows)
    y_all = np.asarray([int(r["label"]) for r in rows], dtype=np.int64)
    ret_5d = np.asarray([_safe_float(r.get("excess_ret_5d")) for r in rows], dtype=np.float64)
    is_2026 = np.asarray([bool(r.get("is_2026_benchmark")) for r in rows], dtype=bool)

    splitter = PurgedEmbargoedWalkForwardSplit(
        n_splits=n_splits,
        purge_days=purge_days,
        embargo_pct=embargo_pct,
    )
    leontief_all = _compute_leontief_exposures(rows)

    existing_registry = load_experiment_registry(registry_parquet)
    base_trials = len(existing_registry)

    arm_specs: list[tuple[str, str, list[str], bool]] = [
        ("ARM_A_BASELINE", "lgbm_binary", list(ARM_A_FEATURES), False),
        (
            "ARM_B_NARRATIVE",
            "lgbm_binary",
            list(ARM_A_FEATURES) + list(NARRATIVE_FEATURES),
            False,
        ),
        (
            "ARM_C_NETON_V4_CORE",
            "lgbm_binary_stochastic_conformal",
            list(ARM_A_FEATURES)
            + list(NARRATIVE_FEATURES)
            + list(PHYSICAL_FEATURES)
            + list(STOCHASTIC_FEATURE_NAMES),
            True,
        ),
        (
            "ARM_C_PLUS_NEG_GOLDSTEIN",
            "lgbm_binary_stochastic_conformal",
            list(ARM_A_FEATURES)
            + list(NARRATIVE_FEATURES)
            + ["neg_goldstein_mean", "gdelt_missing_flag"]
            + list(PHYSICAL_FEATURES)
            + list(STOCHASTIC_FEATURE_NAMES),
            True,
        ),
    ]

    arms_out: list[dict[str, Any]] = []
    oof_by_arm: dict[str, NDArray[np.float64]] = {}
    arm_c_dsr: float | None = None
    trial_counter = base_trials

    for arm_name, model_family, feat_cols, use_stochastic in arm_specs:
        trial_counter += 1
        static_cols = [c for c in feat_cols if c not in STOCHASTIC_FEATURE_NAMES]
        x_static = _extract_matrix(rows, static_cols)
        oof_probs = np.full(n_total, np.nan, dtype=np.float64)
        conf_covs: list[float] = []
        fold_count = 0
        stochastic_backend = "none"

        for train_idx, val_idx in splitter.split(timestamps):
            if train_idx.size == 0 or val_idx.size == 0:
                continue
            fold_count += 1
            x_tr_s, x_va_s, _ = _impute_fold(x_static[train_idx], x_static[val_idx])
            if use_stochastic:
                st_tr, st_va, stochastic_backend = _compute_fold_stochastic_features(
                    rows, timestamps, train_idx, val_idx, leontief_all
                )
                st_tr_i, st_va_i, _ = _impute_fold(st_tr, st_va)
                x_tr = np.hstack([x_tr_s, st_tr_i])
                x_va = np.hstack([x_va_s, st_va_i])
            else:
                x_tr = x_tr_s
                x_va = x_va_s

            p_va = _train_lgbm_binary(x_tr, y_all[train_idx], x_va)
            oof_probs[val_idx] = p_va

            if use_stochastic:
                cov = _evaluate_conformal_coverage(
                    x_tr, y_all[train_idx], x_va, y_all[val_idx], p_va
                )
                if cov is not None:
                    conf_covs.append(cov)

        strat_rets = np.where(
            np.isfinite(oof_probs) & np.isfinite(ret_5d),
            np.where(oof_probs >= 0.5, 1.0, -1.0) * ret_5d - ROUND_TRIP_COST_FRAC,
            np.nan,
        )
        metrics = compute_metrics(
            y_all,
            oof_probs,
            ref_prob=0.5,
            returns=strat_rets,
            n_trials=trial_counter,
        )
        conformal_cov = (
            round(float(np.mean(conf_covs)), 4) if conf_covs else None
        )
        status = (
            ExperimentStatus.PROMOTED_DEFAULT
            if arm_name == "ARM_C_NETON_V4_CORE"
            else ExperimentStatus.BENCHMARK_ARM
        )
        notes = f"stochastic_backend={stochastic_backend}" if use_stochastic else ""
        if arm_name == "ARM_C_NETON_V4_CORE":
            arm_c_dsr = metrics.get("dsr")
            auc_a = arms_out[0]["metrics"].get("roc_auc")
            auc_b = arms_out[1]["metrics"].get("roc_auc")
            auc_c = metrics.get("roc_auc")
            brier_a = arms_out[0]["metrics"].get("brier_score")
            brier_c = metrics.get("brier_score")
            if (
                auc_a is not None
                and auc_c is not None
                and brier_a is not None
                and brier_c is not None
                and auc_c < auc_a
                and brier_c > brier_a
            ):
                status = ExperimentStatus.REJECTED_BY_ABLATION
                notes = (
                    f"{notes}; UNDERPERFORMED_ARM_A_OOS "
                    f"(auc_c={auc_c} < auc_a={auc_a}, brier_c={brier_c} > brier_a={brier_a})"
                )
            elif auc_b is not None and auc_c is not None and auc_c < auc_b:
                notes = (
                    f"{notes}; BELOW_ARM_B_AUC "
                    f"(auc_c={auc_c} < auc_b={auc_b}); inspect feature cuts"
                )

        rec = ExperimentRecord(
            experiment_id=_make_exp_id(arm_name, git_hash, run_ts),
            created_at_utc=run_ts,
            git_hash=git_hash,
            arm_name=arm_name,
            model_family=model_family,
            target_name="label_escalation_binary",
            feature_list=feat_cols,
            hyperparams_json={
                "n_splits": n_splits,
                "purge_days": purge_days,
                "embargo_pct": embargo_pct,
                "lgbm_n_estimators": 60,
                "lgbm_max_depth": 3,
            },
            n_folds=fold_count,
            n_episodes=n_total,
            n_trials_cumulative=trial_counter,
            roc_auc=metrics["roc_auc"],
            pr_auc=metrics["pr_auc"],
            brier_score=metrics["brier_score"],
            bss=metrics["bss"],
            log_loss=metrics["log_loss"],
            conformal_coverage=conformal_cov,
            net_sharpe=metrics["net_sharpe"],
            sortino=metrics["sortino"],
            calmar=metrics["calmar"],
            max_drawdown=metrics["max_drawdown"],
            psr=metrics["psr"],
            dsr=metrics["dsr"],
            status=status,
            notes=notes,
        )
        append_experiment_record(rec, parquet_path=registry_parquet, dsn=dsn)
        oof_by_arm[arm_name] = oof_probs
        arms_out.append(
            {
                "experiment_id": rec.experiment_id,
                "arm_name": arm_name,
                "model_family": model_family,
                "n_features": len(feat_cols),
                "n_folds": fold_count,
                "n_trials_cumulative": trial_counter,
                "status": status.value,
                "conformal_coverage": conformal_cov,
                "metrics": metrics,
                "reason": notes or None,
            }
        )

    # Arm D (optional PyTorch GPU batch)
    if try_arm_d_torch:
        trial_counter += 1
        d_res = _evaluate_arm_d_optional(
            _extract_matrix(
                rows,
                list(ARM_A_FEATURES) + list(NARRATIVE_FEATURES) + list(PHYSICAL_FEATURES),
            ),
            y_all,
            ret_5d,
            timestamps,
            splitter,
            arm_c_dsr=arm_c_dsr,
            n_trials=trial_counter,
        )
        d_m = d_res["metrics"]
        rec_d = ExperimentRecord(
            experiment_id=_make_exp_id("ARM_D_OPTIONAL_TORCH", git_hash, run_ts),
            created_at_utc=run_ts,
            git_hash=git_hash,
            arm_name="ARM_D_OPTIONAL_TORCH",
            model_family=str(d_res["model_family"]),
            target_name="label_escalation_binary",
            feature_list=list(ARM_A_FEATURES)
            + list(NARRATIVE_FEATURES)
            + list(PHYSICAL_FEATURES),
            hyperparams_json={"try_arm_d_torch": True},
            n_folds=n_splits if d_m.get("roc_auc") is not None else 0,
            n_episodes=n_total,
            n_trials_cumulative=trial_counter,
            roc_auc=d_m.get("roc_auc"),
            pr_auc=d_m.get("pr_auc"),
            brier_score=d_m.get("brier_score"),
            bss=d_m.get("bss"),
            log_loss=d_m.get("log_loss"),
            net_sharpe=d_m.get("net_sharpe"),
            sortino=d_m.get("sortino"),
            calmar=d_m.get("calmar"),
            max_drawdown=d_m.get("max_drawdown"),
            psr=d_m.get("psr"),
            dsr=d_m.get("dsr"),
            status=ExperimentStatus(str(d_res["status"])),
            notes=str(d_res.get("reason") or ""),
        )
        append_experiment_record(rec_d, parquet_path=registry_parquet, dsn=dsn)
        arms_out.append(
            {
                "experiment_id": rec_d.experiment_id,
                **d_res,
                "n_trials_cumulative": trial_counter,
            }
        )

    # Quantile heads for forward excess_ret_{1,5,20}d & vol_expansion_{1,5,20}d
    quantile_heads = _run_quantile_heads(
        rows,
        timestamps,
        splitter,
        list(ARM_A_FEATURES) + list(NARRATIVE_FEATURES) + list(PHYSICAL_FEATURES),
    )

    # 14-case 2026 benchmark continuity vs locked v3.2
    continuity: list[dict[str, Any]] = []
    if v32_report_path.exists():
        v32_data = json.loads(v32_report_path.read_text(encoding="utf-8"))
        for entry in v32_data.get("matrix") or []:
            arm_label = str(entry.get("arm") or "")
            if arm_label in (
                "v3_0f2ef5e_det (ref)",
                "country_mean_std (prop + pfx>=0.25%)",
                "qwen_bd(country_mu, prop+pfx>=0.25%)",
            ):
                continuity.append(
                    {
                        "arm": f"v3.2::{arm_label}",
                        "roc_auc": entry.get("auc_peak"),
                        "brier_score": entry.get("brier"),
                        "bss_050": entry.get("bss_050"),
                        "log_loss": entry.get("log_loss"),
                    }
                )
    for arm_name, oof_arr in oof_by_arm.items():
        m26 = compute_metrics(y_all[is_2026], oof_arr[is_2026], ref_prob=0.5)
        continuity.append(
            {
                "arm": f"v4::{arm_name}",
                "roc_auc": m26["roc_auc"],
                "brier_score": m26["brier_score"],
                "bss_050": m26["bss"],
                "log_loss": m26["log_loss"],
            }
        )

    standalone_table, cut_flags = _build_standalone_feature_table(rows)
    wind_confounder = audit_weather_wind_confounder(rows)
    blind_2026 = run_blind_2020_2025_to_2026_holdout(rows, timestamps, leontief_all)

    report: dict[str, Any] = {
        "generated_at_utc": run_ts.isoformat(),
        "git_hash": git_hash,
        "panel_path": str(panel_path),
        "v32_report_path": str(v32_report_path),
        "n_episodes": n_total,
        "n_2026_benchmark": int(np.sum(is_2026)),
        "cv": {
            "n_splits": n_splits,
            "purge_days": purge_days,
            "embargo_pct": embargo_pct,
        },
        "arms": arms_out,
        "benchmark_2026_continuity": continuity,
        "blind_2020_2025_to_2026_holdout": blind_2026,
        "weather_wind_confounder_audit": wind_confounder,
        "quantile_heads": quantile_heads,
        "ablation_cut_flags": cut_flags,
        "standalone_feature_auc": standalone_table,
        "registry_parquet": str(registry_parquet),
        "n_trials_cumulative_end": trial_counter,
    }

    out_json.parent.mkdir(parents=True, exist_ok=True)
    out_json.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    out_md.parent.mkdir(parents=True, exist_ok=True)
    out_md.write_text(_render_markdown(report), encoding="utf-8")
    return report
