"""Neton v5 ULTRA — Pillar 2: Multi-Asset Volatility Regime & Causal ACI.

Strict dual-time, zero-lookahead volatility forecasting over the 8-ETF core panel:
    ("USO", "BNO", "UNG", "XLE", "BDRY", "SMH", "JETS", "SPY")

Escalation tiers (evaluated strictly via date-purged & embargoed walk-forward CV):
    - B0: Classic HAR-RV (log_rv_1d, log_rv_5d, log_rv_22d + symbol intercepts)
    - T1: HAR-Range microstructure (Garman-Klass & Parkinson log-vol 1d/5d/22d +
          cross-sectional lag-1 range volatility factor)
    - T2: T1 + Implied vol (log VIX, energy-specific log OVX, symbol x log VIX) +
          2-stage heavily-shrunk DY spillover, Monday-lagged COT & stationary macro
    - T3: T2 + 2-stage Wednesday-lagged PortWatch chokepoint stress & t-1 GDELT/BOCPD
          hazard overlay + shallow residual LightGBM blend + per-symbol causal ACI

Hard invariants:
    - ZERO reading, fitting, or scoring of 2026 rows during DEV/VAL runs (enforced in code
      via PyArrow pushdown filter + runtime assertion).
    - Strict right-censoring at split boundaries so 5-bar forward targets never cross into
      the next chronological split.
    - PortWatch strictly gated at ``first_tradable_date <= date`` (Tuesday 14:00 UTC -> Wed).
    - CFTC COT strictly gated at ``cot_first_tradable_date <= date`` (Friday 20:30 UTC -> Mon).
    - Hazard/GDELT panel strictly lagged to ``h_date < date`` (t-1).
    - Per-symbol top-decile jump thresholds computed strictly inside each training fold.
    - Per-symbol ``causal_vol_scaled_aci(label_lag=5)`` so lag=5 equals 5 trading days.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import subprocess
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any, Literal

import lightgbm as lgb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from numpy.typing import NDArray
from scipy.stats import norm
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

from pipeline.quant.significance import (
    effective_sample_size,
    paired_block_bootstrap_delta_auc,
    panel_dm,
)
from pipeline.v5_ultra.contracts import (
    DEV_END_DATE,
    HOLDOUT_START_DATE,
    V5_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    SplitName,
    V5TrialRecord,
    append_v5_trial,
    compute_hypothesis_hash,
    next_v5_trial_number,
)
from pipeline.v5_ultra.cv_utils import causal_vol_scaled_aci, v5_purged_date_splits

logger = logging.getLogger(__name__)

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.int64]
BoolArray = NDArray[np.bool_]
StrArray = NDArray[Any]

TierName = Literal["B0", "T1", "T2", "T3"]
ALL_TIERS: tuple[TierName, ...] = ("B0", "T1", "T2", "T3")

CORE_VOL_SYMBOLS: tuple[str, ...] = (
    "USO",
    "BNO",
    "UNG",
    "XLE",
    "BDRY",
    "SMH",
    "JETS",
    "SPY",
)
ENERGY_SYMBOLS: frozenset[str] = frozenset({"USO", "BNO", "UNG", "XLE"})

ENERGY_CHOKEPOINTS: frozenset[str] = frozenset(
    {
        "Strait of Hormuz",
        "Suez Canal",
        "Bab el-Mandeb Strait",
        "Bosporus Strait",
        "Malacca Strait",
    }
)
CONTAINER_CHOKEPOINTS: frozenset[str] = frozenset(
    {
        "Suez Canal",
        "Bab el-Mandeb Strait",
        "Panama Canal",
        "Taiwan Strait",
        "Malacca Strait",
    }
)

PILLAR_NAME = "P2_VOLATILITY_REGIME"
DEFAULT_PG_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
FORWARD_CENSOR_CAL_DAYS = 7  # Guarantees 5 trading bars (i..i+4) never cross split boundary
EPS_VAR = 1e-8
LOG_RV1_MIN = -6.0
LOG_RV1_MAX = 4.0
LOG_RANGE_MIN = -4.5
LOG_RANGE_MAX = 2.0
ACI_ALPHA = 0.20
ACI_GAMMA = 0.05
ACI_LABEL_LAG = 5

# Frozen 9/10 gate thresholds
GATE_DELTA_R2_MIN = 0.04
GATE_DM_P_MAX = 0.01
GATE_JUMP_AUC_MIN = 0.78
GATE_DELTA_JUMP_AUC_MIN = 0.03
GATE_JUMP_P_MAX = 0.01
GATE_ACI_COV_MIN = 0.77
GATE_ACI_COV_MAX = 0.83
GATE_ACI_WIDTH_RATIO_MAX = 1.8

# Frozen feature sets per tier (stationary, bounded, strictly causal)
FEATURES_B0: tuple[str, ...] = (
    "log_rv_1d_c",
    "log_rv_5d",
    "log_rv_22d",
)
FEATURES_T1: tuple[str, ...] = (
    *FEATURES_B0,
    "log_gk_vol_c",
    "log_pk_vol_c",
    "log_gk_vol_c_5d",
    "log_pk_vol_c_5d",
    "log_gk_vol_c_22d",
    "log_pk_vol_c_22d",
    "xs_log_gk_vol_c",
    "xs_log_gk_vol_c_5d",
)
FEATURES_T2_CORE: tuple[str, ...] = (
    *FEATURES_T1,
    "log_vix_c",
    "log_ovx_x_en",
)
FEATURES_T2_OVERLAY: tuple[str, ...] = (
    "dy_z",
    "cot_net_pct_oi",
    "cot_pctl_52w",
    "cot_flow_4w",
    "log_dgs10_vol20",
    "alfred_hy_oas",
)
FEATURES_T3_PHYSICAL: tuple[str, ...] = (
    "pw_global_drop_z",
    "pw_max_drop_z",
    "pw_severe_share",
    "pw_energy_drop_z",
    "pw_reroute_z",
    "pw_wind_max_z",
    "pw_container_drop_z",
    "pw_global_cap_chg_28d",
    "gz_neg_goldstein_max",
    "gz_neg_goldstein_mean",
    "gz_mat_conflict_max",
    "gz_mat_conflict_mean",
    "gz_bocpd_max",
    "gz_bocpd_mean",
)
FEATURES_T3_OVERLAY: tuple[str, ...] = (*FEATURES_T2_OVERLAY, *FEATURES_T3_PHYSICAL)
FEATURES_T3_LGB: tuple[str, ...] = (*FEATURES_T2_CORE, *FEATURES_T3_OVERLAY)

PW_FEATURE_NAMES: tuple[str, ...] = tuple(c for c in FEATURES_T3_PHYSICAL if c.startswith("pw_"))
COT_FEATURE_NAMES: tuple[str, ...] = ("cot_net_pct_oi", "cot_pctl_52w", "cot_flow_4w")

TIER_CONFIGS: dict[TierName, dict[str, Any]] = {
    "B0": {
        "model": "ridge_har",
        "core_features": list(FEATURES_B0),
        "overlay_features": [],
        "sym_x_vix": False,
        "ridge_alpha": 1e-3,
        "overlay_reg_mult": 1.0,
        "lgb_weight": 0.0,
    },
    "T1": {
        "model": "ridge_har_range_xs",
        "core_features": list(FEATURES_T1),
        "overlay_features": [],
        "sym_x_vix": False,
        "ridge_alpha": 50.0,
        "overlay_reg_mult": 1.0,
        "lgb_weight": 0.0,
    },
    "T2": {
        "model": "two_stage_ridge_iv_macro",
        "core_features": list(FEATURES_T2_CORE),
        "overlay_features": list(FEATURES_T2_OVERLAY),
        "sym_x_vix": True,
        "ridge_alpha": 50.0,
        "overlay_reg_mult": 80.0,
        "lgb_weight": 0.0,
    },
    "T3": {
        "model": "two_stage_ridge_physical_lgb_resid",
        "core_features": list(FEATURES_T2_CORE),
        "overlay_features": list(FEATURES_T3_OVERLAY),
        "lgb_features": list(FEATURES_T3_LGB),
        "sym_x_vix": True,
        "ridge_alpha": 50.0,
        "overlay_reg_mult": 100.0,
        "lgb_weight": 0.20,
        "lgb_params": {
            "max_depth": 3,
            "num_leaves": 7,
            "min_child_samples": 80,
            "learning_rate": 0.025,
            "n_estimators": 120,
            "subsample": 0.8,
            "subsample_freq": 1,
            "colsample_bytree": 0.75,
            "reg_alpha": 3.0,
            "reg_lambda": 20.0,
            "random_state": 42,
            "verbose": -1,
            "n_jobs": 4,
        },
    },
}


@dataclass(frozen=True)
class VolatilityPanel:
    """Strictly ordered, bitemporally aligned 8-ETF panel arrays."""

    dates: StrArray
    symbols: StrArray
    sym_codes: IntArray
    months: StrArray
    y_log_rv: FloatArray
    y_rv_sq: FloatArray
    features: dict[str, FloatArray]
    n_rows: int
    max_date: str
    pw_max_lag_checked: int
    cot_violations: int


def _git_commit_short() -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short=12", "HEAD"],
            check=True,
            capture_output=True,
            text=True,
        )
        return res.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def tier_hypothesis_hash(tier: TierName, *, reg_scale: float = 1.0, vol_window: int = 20) -> str:
    """Deterministic SHA-256 hash of a frozen Pillar 2 tier specification."""
    payload: dict[str, Any] = {
        "pillar": PILLAR_NAME,
        "tier": tier,
        "symbols": list(CORE_VOL_SYMBOLS),
        "config": TIER_CONFIGS[tier],
        "reg_scale": float(reg_scale),
        "vol_window": int(vol_window),
        "aci_alpha": ACI_ALPHA,
        "aci_gamma": ACI_GAMMA,
        "aci_label_lag": ACI_LABEL_LAG,
        "forward_censor_cal_days": FORWARD_CENSOR_CAL_DAYS,
    }
    return compute_hypothesis_hash(payload)


def _to_float_array(table: pa.Table, col: str) -> FloatArray:
    return np.asarray(table[col].to_pylist(), dtype=np.float64)


def _build_portwatch_causal_table(
    pw_path: Path,
    *,
    max_date_exclusive: date | None,
) -> tuple[list[date], dict[str, FloatArray]]:
    """Build strictly Wednesday-lagged PortWatch stress features keyed by ``first_tradable_date``.

    Every weekly release ``ftd`` uses strictly observations with ``first_tradable_date <= ftd``,
    ensuring zero future leakage into rolling baselines or z-scores.
    """
    filters: list[tuple[str, str, Any]] | None = None
    if max_date_exclusive is not None:
        filters = [("first_tradable_date", "<", max_date_exclusive)]
    pw = pq.read_table(
        pw_path,
        columns=[
            "obs_date",
            "portname",
            "n_total",
            "n_tanker",
            "n_container",
            "capacity",
            "wind_speed_10m_max",
            "first_tradable_date",
        ],
        filters=filters,
    )
    out_keys = (
        "pw_global_drop_z",
        "pw_max_drop_z",
        "pw_severe_share",
        "pw_energy_drop_z",
        "pw_reroute_log_ratio",
        "pw_wind_max_z",
        "pw_container_drop_z",
        "pw_global_cap_chg_28d",
    )
    if pw.num_rows == 0:
        return [], {k: np.empty(0, dtype=np.float64) for k in out_keys}

    obs_list: list[date] = pw["obs_date"].to_pylist()
    ftd_list: list[date] = pw["first_tradable_date"].to_pylist()
    names: list[str] = pw["portname"].to_pylist()
    n_total = _to_float_array(pw, "n_total")
    n_tanker = _to_float_array(pw, "n_tanker")
    n_cont = _to_float_array(pw, "n_container")
    capacity = _to_float_array(pw, "capacity")
    wind = _to_float_array(pw, "wind_speed_10m_max")

    # Enforce Tuesday -> Wednesday T_k lag invariant strictly
    for o_d, f_d in zip(obs_list, ftd_list, strict=True):
        if f_d <= o_d:
            raise AssertionError(f"PortWatch lookahead violation: obs={o_d} >= ftd={f_d}")
        if f_d.weekday() != 2:
            raise AssertionError(f"PortWatch first_tradable_date is not Wednesday: {f_d}")
        if max_date_exclusive is not None and f_d >= max_date_exclusive:
            raise AssertionError(f"PortWatch 2026 leakage guard violated: ftd={f_d}")

    by_ftd: dict[date, list[int]] = {}
    for idx, f_d in enumerate(ftd_list):
        by_ftd.setdefault(f_d, []).append(idx)
    uniq_ftd = sorted(by_ftd.keys())

    # Strictly causal per-chokepoint history accumulated one Wednesday release at a time
    hist_total: dict[str, list[float]] = {}
    hist_tanker: dict[str, list[float]] = {}
    hist_cont: dict[str, list[float]] = {}
    hist_wind: dict[str, list[float]] = {}
    global_cap_weekly: list[float] = []
    out: dict[str, list[float]] = {k: [] for k in out_keys}

    def _drop_z(hist: list[float], cur_vals: list[float]) -> float:
        fin_c = [v for v in cur_vals if math.isfinite(v)]
        if not fin_c:
            return float("nan")
        cur_mean = float(np.mean(fin_c))
        if len(hist) < 28:
            return 0.0
        base = np.asarray(hist[-112:], dtype=np.float64)
        base = base[np.isfinite(base)]
        if base.size < 20:
            return 0.0
        mu = float(np.mean(base))
        sd = max(float(np.std(base, ddof=1)), 1.0)
        return float(np.clip(-(cur_mean - mu) / sd, -4.0, 8.0))

    def _wind_z(hist: list[float], cur_vals: list[float]) -> float:
        fin_c = [v for v in cur_vals if math.isfinite(v)]
        if not fin_c:
            return float("nan")
        cur_max = float(np.max(fin_c))
        if len(hist) < 28:
            return 0.0
        base = np.asarray(hist[-112:], dtype=np.float64)
        base = base[np.isfinite(base)]
        if base.size < 20:
            return 0.0
        mu = float(np.mean(base))
        sd = max(float(np.std(base, ddof=1)), 2.0)
        return float(np.clip((cur_max - mu) / sd, -3.0, 6.0))

    for f_d in uniq_ftd:
        idxs = by_ftd[f_d]
        cur_tot: dict[str, list[float]] = {}
        cur_tnk: dict[str, list[float]] = {}
        cur_cnt: dict[str, list[float]] = {}
        cur_wnd: dict[str, list[float]] = {}
        week_cap_sum = 0.0
        week_cap_n = 0

        for idx in idxs:
            nm = names[idx]
            vt = float(n_total[idx])
            vk = float(n_tanker[idx])
            vc = float(n_cont[idx])
            vw = float(wind[idx])
            vp = float(capacity[idx])
            cur_tot.setdefault(nm, []).append(vt)
            cur_tnk.setdefault(nm, []).append(vk)
            cur_cnt.setdefault(nm, []).append(vc)
            cur_wnd.setdefault(nm, []).append(vw)
            if math.isfinite(vp):
                week_cap_sum += vp
                week_cap_n += 1

        all_drops: list[float] = []
        energy_drops: list[float] = []
        cont_drops: list[float] = []
        wind_zs: list[float] = []

        for nm, vals in cur_tot.items():
            dz = _drop_z(hist_total.get(nm, []), vals)
            if math.isfinite(dz):
                all_drops.append(dz)
            if nm in ENERGY_CHOKEPOINTS:
                ez = _drop_z(hist_tanker.get(nm, []), cur_tnk.get(nm, []))
                if math.isfinite(ez):
                    energy_drops.append(ez)
            if nm in CONTAINER_CHOKEPOINTS:
                cz = _drop_z(hist_cont.get(nm, []), cur_cnt.get(nm, []))
                if math.isfinite(cz):
                    cont_drops.append(cz)
            wz = _wind_z(hist_wind.get(nm, []), cur_wnd.get(nm, []))
            if math.isfinite(wz):
                wind_zs.append(wz)

        cape_vals = [v for v in cur_tot.get("Cape of Good Hope", []) if math.isfinite(v)]
        suez_vals = [v for v in cur_tot.get("Suez Canal", []) if math.isfinite(v)]
        if cape_vals and suez_vals:
            c_m = float(np.mean(cape_vals)) + 1.0
            s_m = float(np.mean(suez_vals)) + 1.0
            reroute = math.log(c_m / s_m)
        else:
            reroute = float("nan")

        cur_week_cap = week_cap_sum / max(1, week_cap_n) if week_cap_n > 0 else float("nan")
        if len(global_cap_weekly) >= 4 and math.isfinite(cur_week_cap):
            prev_cap = global_cap_weekly[-4]
            cap_chg = (
                (cur_week_cap / prev_cap - 1.0)
                if math.isfinite(prev_cap) and prev_cap > 0.0
                else float("nan")
            )
        else:
            cap_chg = 0.0 if math.isfinite(cur_week_cap) else float("nan")

        out["pw_global_drop_z"].append(float(np.mean(all_drops)) if all_drops else float("nan"))
        out["pw_max_drop_z"].append(float(np.max(all_drops)) if all_drops else float("nan"))
        out["pw_severe_share"].append(
            float(np.mean([1.0 if d > 1.5 else 0.0 for d in all_drops]))
            if all_drops
            else float("nan")
        )
        out["pw_energy_drop_z"].append(
            float(np.mean(energy_drops)) if energy_drops else float("nan")
        )
        out["pw_reroute_log_ratio"].append(float(reroute))
        out["pw_wind_max_z"].append(float(np.mean(wind_zs)) if wind_zs else float("nan"))
        out["pw_container_drop_z"].append(
            float(np.mean(cont_drops)) if cont_drops else float("nan")
        )
        out["pw_global_cap_chg_28d"].append(
            float(np.clip(cap_chg, -0.5, 0.5)) if math.isfinite(cap_chg) else float("nan")
        )

        # Append current release strictly AFTER scoring this release's baseline!
        for nm in cur_tot:
            hist_total.setdefault(nm, []).extend(cur_tot[nm])
            hist_tanker.setdefault(nm, []).extend(cur_tnk.get(nm, []))
            hist_cont.setdefault(nm, []).extend(cur_cnt.get(nm, []))
            hist_wind.setdefault(nm, []).extend(cur_wnd.get(nm, []))
        global_cap_weekly.append(cur_week_cap)

    return uniq_ftd, {k: np.asarray(v, dtype=np.float64) for k, v in out.items()}


def _build_hazard_causal_table(
    hazard_path: Path,
    *,
    max_date_exclusive_str: str | None,
) -> tuple[list[date], dict[str, FloatArray]]:
    """Aggregate GDELT/BOCPD hazard panel strictly lagged to ``t-1`` (``h_date + 1d``)."""
    hp = pq.read_table(
        hazard_path,
        columns=[
            "date",
            "neg_goldstein_z30",
            "material_conflict_ratio",
            "bocpd_cp_prob",
        ],
    )
    if max_date_exclusive_str is not None:
        hp = hp.filter(pc.less(hp["date"], max_date_exclusive_str))

    dates_s: list[str] = hp["date"].to_pylist()
    ng = _to_float_array(hp, "neg_goldstein_z30")
    mc = _to_float_array(hp, "material_conflict_ratio")
    bc = _to_float_array(hp, "bocpd_cp_prob")

    by_day: dict[str, list[int]] = {}
    for idx, d_s in enumerate(dates_s):
        if max_date_exclusive_str is not None and d_s >= max_date_exclusive_str:
            raise AssertionError(f"Hazard 2026 leakage guard violated: {d_s}")
        by_day.setdefault(d_s[:10], []).append(idx)

    uniq_days = sorted(by_day.keys())
    avail_dates: list[date] = []
    out_keys = (
        "gz_neg_goldstein_max",
        "gz_neg_goldstein_mean",
        "gz_mat_conflict_max",
        "gz_mat_conflict_mean",
        "gz_bocpd_max",
        "gz_bocpd_mean",
    )
    out: dict[str, list[float]] = {k: [] for k in out_keys}

    for d_s in uniq_days:
        idxs = np.asarray(by_day[d_s], dtype=np.int64)
        ng_f = ng[idxs][np.isfinite(ng[idxs])]
        mc_f = mc[idxs][np.isfinite(mc[idxs])]
        bc_f = bc[idxs][np.isfinite(bc[idxs])]
        avail_dates.append(date.fromisoformat(d_s) + timedelta(days=1))
        out["gz_neg_goldstein_max"].append(float(np.max(ng_f)) if ng_f.size else float("nan"))
        out["gz_neg_goldstein_mean"].append(float(np.mean(ng_f)) if ng_f.size else float("nan"))
        out["gz_mat_conflict_max"].append(float(np.max(mc_f)) if mc_f.size else float("nan"))
        out["gz_mat_conflict_mean"].append(float(np.mean(mc_f)) if mc_f.size else float("nan"))
        out["gz_bocpd_max"].append(float(np.max(bc_f)) if bc_f.size else float("nan"))
        out["gz_bocpd_mean"].append(float(np.mean(bc_f)) if bc_f.size else float("nan"))

    return avail_dates, {k: np.asarray(v, dtype=np.float64) for k, v in out.items()}


def _asof_join_daily(
    target_dates: list[date],
    src_dates: list[date],
    src_cols: dict[str, FloatArray],
) -> dict[str, FloatArray]:
    """Causal as-of join mapping each ``target_date`` to latest ``src_date <= target_date``."""
    n = len(target_dates)
    if not src_dates or n == 0:
        return {k: np.full(n, np.nan, dtype=np.float64) for k in src_cols}
    src_ord = np.asarray([d.toordinal() for d in src_dates], dtype=np.int64)
    tgt_ord = np.asarray([d.toordinal() for d in target_dates], dtype=np.int64)
    pos = np.searchsorted(src_ord, tgt_ord, side="right") - 1
    valid = pos >= 0
    pos_clip = np.clip(pos, 0, src_ord.size - 1)
    if np.any(valid) and np.any(src_ord[pos_clip[valid]] > tgt_ord[valid]):
        raise AssertionError("As-of causal join lookahead violation!")
    out: dict[str, FloatArray] = {}
    for k, arr in src_cols.items():
        res = np.full(n, np.nan, dtype=np.float64)
        res[valid] = arr[pos_clip[valid]]
        out[k] = res
    return out


def _safe_log_pos(arr: FloatArray, floor: float) -> FloatArray:
    out = np.full(arr.size, np.nan, dtype=np.float64)
    fin = np.isfinite(arr)
    out[fin] = np.log(np.maximum(arr[fin], floor))
    return out


def _causal_symbol_rolling_mean(
    values: FloatArray,
    sym_codes: IntArray,
    window: int,
) -> FloatArray:
    """Strictly causal trailing rolling mean computed independently per symbol."""
    out = np.full(values.size, np.nan, dtype=np.float64)
    min_cnt = max(2, window // 2)
    for s in range(len(CORE_VOL_SYMBOLS)):
        idx = np.flatnonzero(sym_codes == s)
        if idx.size == 0:
            continue
        v = values[idx]
        cs = np.cumsum(np.nan_to_num(v, nan=0.0))
        cnt = np.cumsum(np.isfinite(v).astype(np.float64))
        sw = cs.copy()
        cw = cnt.copy()
        if idx.size > window:
            sw[window:] = cs[window:] - cs[:-window]
            cw[window:] = cnt[window:] - cnt[:-window]
        out[idx] = np.where(cw >= float(min_cnt), sw / np.maximum(cw, 1.0), np.nan)
    return out


def _causal_rolling_z(
    values: FloatArray,
    sym_codes: IntArray,
    *,
    lookback: int = 180,
    min_obs: int = 20,
    std_floor: float = 0.05,
) -> FloatArray:
    """Strictly causal rolling z-score using strictly prior values ``[i-lookback, i)``."""
    out = np.full(values.size, np.nan, dtype=np.float64)
    for s in range(len(CORE_VOL_SYMBOLS)):
        idx = np.flatnonzero(sym_codes == s)
        v = values[idx]
        for j in range(idx.size):
            cur = float(v[j])
            if not math.isfinite(cur):
                continue
            if j < min_obs:
                out[idx[j]] = 0.0
                continue
            win = v[max(0, j - lookback) : j]
            win = win[np.isfinite(win)]
            if win.size < min_obs:
                out[idx[j]] = 0.0
            else:
                mu = float(np.mean(win))
                sd = max(float(np.std(win, ddof=1)), std_floor)
                out[idx[j]] = float(np.clip((cur - mu) / sd, -4.0, 6.0))
    return out


def load_volatility_panel(
    *,
    data_dir: Path = V5_DATA_DIR,
    allow_2026: bool = False,
    perturb_pw: bool = False,
    perturb_cot: bool = False,
) -> VolatilityPanel:
    """Load and causally align the 8-ETF volatility panel.

    When ``allow_2026=False`` (enforced for all DEV/VAL runs), 2026 rows are filtered out
    at Parquet read time and never enter memory.
    """
    mm_path = data_dir / "market_micro_2019_2026.parquet"
    pw_path = data_dir / "portwatch_chokepoints_2019_2026.parquet"
    hazard_path = data_dir.parent / "corpus_2020_2026" / "hazard_panel_v4_2.parquet"

    if not mm_path.exists():
        raise FileNotFoundError(f"Missing market micro parquet: {mm_path}")
    if not pw_path.exists():
        raise FileNotFoundError(f"Missing PortWatch parquet: {pw_path}")
    if not hazard_path.exists():
        raise FileNotFoundError(f"Missing hazard panel parquet: {hazard_path}")

    mm_cols = [
        "date",
        "symbol",
        "is_investable",
        "prev_bar_date",
        "log_rv_1d",
        "log_rv_5d",
        "log_rv_22d",
        "gk_var",
        "parkinson_var",
        "vix_level",
        "ovx_level",
        "dy_spillover_index",
        "cot_first_tradable_date",
        "cot_net_pct_oi",
        "cot_pctl_52w",
        "cot_flow_4w",
        "alfred_dgs10_vol20",
        "alfred_hy_oas",
        "log_rv_next_5d",
        "rv_next_5d_sq",
    ]
    mm_filters: list[tuple[str, str, Any]] = [
        ("is_investable", "=", True),
        ("symbol", "in", list(CORE_VOL_SYMBOLS)),
    ]
    if not allow_2026:
        mm_filters.append(("date", "<", HOLDOUT_START_DATE.isoformat()))

    tbl = pq.read_table(mm_path, columns=mm_cols, filters=mm_filters)
    raw_dates: list[str] = [str(d)[:10] for d in tbl["date"].to_pylist()]
    raw_syms: list[str] = [str(s) for s in tbl["symbol"].to_pylist()]
    raw_prev: list[str | None] = tbl["prev_bar_date"].to_pylist()
    raw_cot_ftd: list[str | None] = tbl["cot_first_tradable_date"].to_pylist()
    y_lrv = _to_float_array(tbl, "log_rv_next_5d")
    y_rvsq = _to_float_array(tbl, "rv_next_5d_sq")

    sym_to_code = {s: i for i, s in enumerate(CORE_VOL_SYMBOLS)}
    keep_idx: list[int] = []
    cot_violations = 0
    for i, (d_s, p_s, c_s, s_s) in enumerate(
        zip(raw_dates, raw_prev, raw_cot_ftd, raw_syms, strict=True)
    ):
        if s_s not in sym_to_code:
            continue
        if not allow_2026 and d_s >= HOLDOUT_START_DATE.isoformat():
            raise AssertionError(f"2026 row leaked into panel during DEV/VAL: {d_s}")
        if p_s is not None and p_s >= d_s:
            raise AssertionError(f"ETF bar lookahead violation: prev_bar_date={p_s} >= date={d_s}")
        if c_s is not None and str(c_s)[:10] > d_s:
            cot_violations += 1
        if math.isfinite(y_lrv[i]) and math.isfinite(y_rvsq[i]) and y_rvsq[i] > 0.0:
            keep_idx.append(i)

    if cot_violations > 0:
        raise AssertionError(f"Detected {cot_violations} COT first_tradable_date > date violations")

    keep_idx.sort(key=lambda idx: (raw_dates[idx], sym_to_code[raw_syms[idx]]))
    idx_arr = np.asarray(keep_idx, dtype=np.int64)

    dates_list = [raw_dates[i] for i in keep_idx]
    date_objs = [date.fromisoformat(d) for d in dates_list]
    dates_arr = np.asarray(dates_list, dtype=object)
    syms_arr = np.asarray([raw_syms[i] for i in keep_idx], dtype=object)
    sym_codes = np.asarray([sym_to_code[raw_syms[i]] for i in keep_idx], dtype=np.int64)
    months_arr = np.asarray([d[:7] for d in dates_list], dtype=object)

    if not allow_2026 and dates_list and max(dates_list) >= HOLDOUT_START_DATE.isoformat():
        raise AssertionError(f"max(dates) >= 2026-01-01: {max(dates_list)}")

    feats: dict[str, FloatArray] = {}
    # B0 HAR-RV features (all lag1 close-to-close)
    feats["log_rv_1d_c"] = np.clip(
        _to_float_array(tbl, "log_rv_1d")[idx_arr], LOG_RV1_MIN, LOG_RV1_MAX
    )
    feats["log_rv_5d"] = _to_float_array(tbl, "log_rv_5d")[idx_arr]
    feats["log_rv_22d"] = _to_float_array(tbl, "log_rv_22d")[idx_arr]

    # T1 HAR-Range microstructure features (log annualized vol scale matches log_rv_next_5d)
    gk_raw = _to_float_array(tbl, "gk_var")[idx_arr]
    pk_raw = _to_float_array(tbl, "parkinson_var")[idx_arr]
    log_gk = np.clip(0.5 * _safe_log_pos(gk_raw * 252.0, 1e-6), LOG_RANGE_MIN, LOG_RANGE_MAX)
    log_pk = np.clip(0.5 * _safe_log_pos(pk_raw * 252.0, 1e-6), LOG_RANGE_MIN, LOG_RANGE_MAX)
    feats["log_gk_vol_c"] = log_gk
    feats["log_pk_vol_c"] = log_pk
    feats["log_gk_vol_c_5d"] = _causal_symbol_rolling_mean(log_gk, sym_codes, 5)
    feats["log_pk_vol_c_5d"] = _causal_symbol_rolling_mean(log_pk, sym_codes, 5)
    feats["log_gk_vol_c_22d"] = _causal_symbol_rolling_mean(log_gk, sym_codes, 22)
    feats["log_pk_vol_c_22d"] = _causal_symbol_rolling_mean(log_pk, sym_codes, 22)

    # Cross-sectional lag-1 range volatility factor (same row date = strictly bar_date < date)
    _, inv_d = np.unique(dates_arr, return_inverse=True)
    n_days = int(inv_d.max()) + 1 if inv_d.size > 0 else 0
    for src_col in ("log_gk_vol_c", "log_gk_vol_c_5d"):
        vals = feats[src_col]
        d_sum = np.bincount(inv_d, weights=np.nan_to_num(vals, nan=0.0), minlength=n_days)
        d_cnt = np.bincount(inv_d, weights=np.isfinite(vals).astype(np.float64), minlength=n_days)
        feats[f"xs_{src_col}"] = (d_sum / np.maximum(d_cnt, 1.0))[inv_d]

    # T2 implied vol + spillover + COT + stationary macro
    vix = _to_float_array(tbl, "vix_level")[idx_arr]
    ovx = _to_float_array(tbl, "ovx_level")[idx_arr]
    is_en = np.asarray([s in ENERGY_SYMBOLS for s in syms_arr], dtype=np.float64)
    feats["log_vix_c"] = np.clip(_safe_log_pos(vix / 100.0, 1e-4), -3.0, 0.0)
    feats["log_ovx_c"] = np.clip(_safe_log_pos(ovx / 100.0, 1e-4), -2.5, 0.5)
    feats["log_ovx_x_en"] = is_en * feats["log_ovx_c"]

    dy_raw = _to_float_array(tbl, "dy_spillover_index")[idx_arr]
    feats["dy_z"] = (dy_raw - 60.0) / 10.0
    for c_name in COT_FEATURE_NAMES:
        feats[c_name] = _to_float_array(tbl, c_name)[idx_arr]
    dgs10_vol = _to_float_array(tbl, "alfred_dgs10_vol20")[idx_arr]
    feats["log_dgs10_vol20"] = _safe_log_pos(dgs10_vol, 0.05)
    feats["alfred_hy_oas"] = _to_float_array(tbl, "alfred_hy_oas")[idx_arr]

    # T3 PortWatch strictly Wednesday-lagged features (first_tradable_date <= date)
    pw_max_excl = None if allow_2026 else HOLDOUT_START_DATE
    pw_ftd, pw_cols = _build_portwatch_causal_table(pw_path, max_date_exclusive=pw_max_excl)
    pw_joined = _asof_join_daily(date_objs, pw_ftd, pw_cols)
    for k, arr in pw_joined.items():
        if k == "pw_reroute_log_ratio":
            feats["pw_reroute_z"] = _causal_rolling_z(arr, sym_codes, lookback=180, min_obs=20)
        else:
            feats[k] = arr

    # T3 GDELT/BOCPD hazard regime strictly lagged to t-1
    hz_max_excl = None if allow_2026 else HOLDOUT_START_DATE.isoformat()
    hz_avail, hz_cols = _build_hazard_causal_table(hazard_path, max_date_exclusive_str=hz_max_excl)
    hz_joined = _asof_join_daily(date_objs, hz_avail, hz_cols)
    for k, arr in hz_joined.items():
        feats[k] = arr

    # Deterministic Stress Gauntlet perturbations
    if perturb_pw:
        rng = np.random.default_rng(20260501)
        perm = rng.permutation(len(keep_idx))
        for k in PW_FEATURE_NAMES:
            feats[k] = feats[k][perm].copy()
    if perturb_cot:
        rng = np.random.default_rng(20260502)
        perm = rng.permutation(len(keep_idx))
        for k in COT_FEATURE_NAMES:
            feats[k] = feats[k][perm].copy()

    return VolatilityPanel(
        dates=dates_arr,
        symbols=syms_arr,
        sym_codes=sym_codes,
        months=months_arr,
        y_log_rv=y_lrv[idx_arr],
        y_rv_sq=y_rvsq[idx_arr],
        features=feats,
        n_rows=len(keep_idx),
        max_date=max(dates_list) if dates_list else "",
        pw_max_lag_checked=len(pw_ftd),
        cot_violations=cot_violations,
    )


def _build_design_matrix(
    panel: VolatilityPanel,
    feat_names: tuple[str, ...],
    *,
    include_symbol_dummies: bool = True,
    include_sym_x_vix: bool = False,
) -> FloatArray:
    cols = [panel.features[f] for f in feat_names]
    if include_symbol_dummies:
        for s_code in range(len(CORE_VOL_SYMBOLS)):
            cols.append((panel.sym_codes == s_code).astype(np.float64))
    if include_sym_x_vix:
        lvix = panel.features["log_vix_c"]
        for s_code in range(len(CORE_VOL_SYMBOLS)):
            cols.append((panel.sym_codes == s_code).astype(np.float64) * lvix)
    return np.column_stack(cols).astype(np.float64)


def _impute_and_scale(x_tr: FloatArray, x_va: FloatArray) -> tuple[FloatArray, FloatArray]:
    """Fit median imputation + standardization strictly on the training fold."""
    medians = np.zeros(x_tr.shape[1], dtype=np.float64)
    for j in range(x_tr.shape[1]):
        col = x_tr[:, j]
        fin = col[np.isfinite(col)]
        medians[j] = float(np.median(fin)) if fin.size > 0 else 0.0

    tr_imp = np.where(np.isfinite(x_tr), x_tr, medians[None, :])
    va_imp = np.where(np.isfinite(x_va), x_va, medians[None, :])
    scaler = StandardScaler()
    tr_s = np.asarray(scaler.fit_transform(tr_imp), dtype=np.float64)
    va_s = np.asarray(scaler.transform(va_imp), dtype=np.float64)
    return np.clip(tr_s, -6.0, 6.0), np.clip(va_s, -6.0, 6.0)


def _fit_predict_tier_fold(
    panel: VolatilityPanel,
    tr_idx: IntArray,
    va_idx: IntArray,
    tier: TierName,
    *,
    reg_scale: float = 1.0,
) -> tuple[FloatArray, FloatArray]:
    """Fit tier model strictly on ``tr_idx`` and return ``(pred_tr, pred_va)``."""
    cfg = TIER_CONFIGS[tier]
    core_feats = tuple(str(f) for f in cfg["core_features"])
    overlay_feats = tuple(str(f) for f in cfg["overlay_features"])
    sym_x_vix = bool(cfg["sym_x_vix"])
    ridge_alpha = max(1e-5, float(cfg["ridge_alpha"]) * float(reg_scale))
    overlay_mult = float(cfg["overlay_reg_mult"])
    lgb_weight = float(cfg["lgb_weight"])

    x_core = _build_design_matrix(
        panel,
        core_feats,
        include_symbol_dummies=True,
        include_sym_x_vix=sym_x_vix,
    )
    xc_tr, xc_va = _impute_and_scale(x_core[tr_idx], x_core[va_idx])
    y_tr = panel.y_log_rv[tr_idx]

    m_core = Ridge(alpha=ridge_alpha)
    m_core.fit(xc_tr, y_tr)
    p_tr = np.asarray(m_core.predict(xc_tr), dtype=np.float64)
    p_va = np.asarray(m_core.predict(xc_va), dtype=np.float64)

    if overlay_feats:
        x_ov = _build_design_matrix(
            panel,
            overlay_feats,
            include_symbol_dummies=False,
            include_sym_x_vix=False,
        )
        xo_tr, xo_va = _impute_and_scale(x_ov[tr_idx], x_ov[va_idx])
        m_ov = Ridge(alpha=max(1.0, ridge_alpha * overlay_mult))
        m_ov.fit(xo_tr, y_tr - p_tr)
        p_tr = p_tr + np.asarray(m_ov.predict(xo_tr), dtype=np.float64)
        p_va = p_va + np.asarray(m_ov.predict(xo_va), dtype=np.float64)

    if lgb_weight > 0.0:
        lgb_feats = tuple(str(f) for f in cfg["lgb_features"])
        x_cols = [panel.features[f] for f in lgb_feats]
        x_cols.append(panel.sym_codes.astype(np.float64))
        x_full_lgb = np.column_stack(x_cols).astype(np.float64)
        sym_cat_idx = len(lgb_feats)

        lgb_params = dict(cfg["lgb_params"])
        if reg_scale != 1.0:
            lgb_params["reg_lambda"] = max(0.1, float(lgb_params["reg_lambda"]) * float(reg_scale))
            lgb_params["reg_alpha"] = max(0.0, float(lgb_params["reg_alpha"]) * float(reg_scale))

        m_lgb = lgb.LGBMRegressor(**lgb_params)
        m_lgb.fit(
            x_full_lgb[tr_idx],
            y_tr - p_tr,
            categorical_feature=[sym_cat_idx],
        )
        p_tr = p_tr + lgb_weight * np.asarray(m_lgb.predict(x_full_lgb[tr_idx]), dtype=np.float64)
        p_va = p_va + lgb_weight * np.asarray(m_lgb.predict(x_full_lgb[va_idx]), dtype=np.float64)

    return p_tr, p_va


def _in_fold_symbol_stats(
    y_tr: FloatArray,
    p_tr: FloatArray,
    sym_tr: IntArray,
) -> tuple[FloatArray, FloatArray, FloatArray, float]:
    """Compute strictly in-fold per-symbol mean, q90 jump threshold, std, and QLIKE scale."""
    n_sym = len(CORE_VOL_SYMBOLS)
    global_mean = float(np.mean(y_tr))
    global_std = max(0.05, float(np.std(y_tr, ddof=1)))
    global_q90 = float(np.quantile(y_tr, 0.90))

    means = np.full(n_sym, global_mean, dtype=np.float64)
    q90s = np.full(n_sym, global_q90, dtype=np.float64)
    stds = np.full(n_sym, global_std, dtype=np.float64)
    for s in range(n_sym):
        m = sym_tr == s
        if int(np.sum(m)) >= 10:
            ys = y_tr[m]
            means[s] = float(np.mean(ys))
            q90s[s] = float(np.quantile(ys, 0.90))
            stds[s] = max(0.05, float(np.std(ys, ddof=1)))

    # QLIKE-optimal multiplicative bias correction E[rv^2 / exp(2*pred)] strictly in-fold
    ratios = np.exp(np.clip(2.0 * (y_tr - p_tr), -12.0, 12.0))
    qlike_scale = float(np.clip(np.mean(ratios), 0.5, 2.5))
    return means, q90s, stds, qlike_scale


def _qlike_loss(
    rv_true_sq: FloatArray,
    pred_log_rv: FloatArray,
    scale: FloatArray | float,
) -> FloatArray:
    """Exact QLIKE loss = rv_true^2 / rv_pred^2 - log(rv_true^2 / rv_pred^2) - 1."""
    yt = np.maximum(rv_true_sq, EPS_VAR)
    yp = np.maximum(scale * np.exp(np.clip(2.0 * pred_log_rv, -16.0, 10.0)), EPS_VAR)
    r = np.clip(yt / yp, 1e-8, 1e8)
    return np.asarray(r - np.log(r) - 1.0, dtype=np.float64)


def _compute_per_symbol_aci(
    cal_y: FloatArray,
    cal_p: FloatArray,
    cal_sym: IntArray,
    cal_dates: StrArray,
    val_y: FloatArray,
    val_p: FloatArray,
    val_sym: IntArray,
    val_dates: StrArray,
    *,
    vol_window: int = 20,
    alpha: float = ACI_ALPHA,
    gamma: float = ACI_GAMMA,
    label_lag: int = ACI_LABEL_LAG,
) -> dict[str, float]:
    """Run ``causal_vol_scaled_aci`` strictly per symbol (1 row = 1 trading day)."""
    all_cov: list[FloatArray] = []
    all_aci_w: list[FloatArray] = []
    all_static_w: list[FloatArray] = []

    for s in range(len(CORE_VOL_SYMBOLS)):
        cm = cal_sym == s
        vm = val_sym == s
        if int(np.sum(cm)) < 20 or int(np.sum(vm)) < 5:
            continue
        c_ord = np.argsort(cal_dates[cm], kind="mergesort")
        v_ord = np.argsort(val_dates[vm], kind="mergesort")
        yc = cal_y[cm][c_ord]
        pc = cal_p[cm][c_ord]
        yv = val_y[vm][v_ord]
        pv = val_p[vm][v_ord]

        res = causal_vol_scaled_aci(
            yc,
            pc,
            yv,
            pv,
            alpha=alpha,
            gamma=gamma,
            vol_window=vol_window,
            label_lag=label_lag,
        )
        cov = ((yv >= res["low"]) & (yv <= res["high"])).astype(np.float64)
        all_cov.append(cov)
        all_aci_w.append(res["width"])

        err_c = np.abs(yc - pc)
        err_c = err_c[np.isfinite(err_c)]
        q_stat = float(np.quantile(err_c, 1.0 - alpha)) if err_c.size > 0 else float("nan")
        all_static_w.append(np.full(yv.size, 2.0 * q_stat, dtype=np.float64))

    if not all_cov:
        return {
            "aci_coverage": float("nan"),
            "aci_median_width": float("nan"),
            "static_cqr_median_width": float("nan"),
            "aci_median_width_ratio": float("nan"),
            "aci_n_obs": 0.0,
        }

    cov_cat = np.concatenate(all_cov)
    aw_cat = np.concatenate(all_aci_w)
    sw_cat = np.concatenate(all_static_w)
    med_a = float(np.median(aw_cat))
    med_s = float(np.median(sw_cat))
    ratio = med_a / med_s if math.isfinite(med_s) and med_s > 0.0 else float("nan")
    return {
        "aci_coverage": float(np.mean(cov_cat)),
        "aci_median_width": med_a,
        "static_cqr_median_width": med_s,
        "aci_median_width_ratio": float(ratio),
        "aci_n_obs": float(cov_cat.size),
    }


def _collect_oof_predictions(
    panel: VolatilityPanel,
    dev_mask: BoolArray,
    tier: TierName,
    *,
    reg_scale: float = 1.0,
) -> dict[str, Any]:
    """Run purged & embargoed 5-fold expanding walk-forward CV on ``DEV`` dates."""
    dev_idx = np.flatnonzero(dev_mask).astype(np.int64)
    rel_splits = v5_purged_date_splits(
        panel.dates[dev_idx],
        n_splits=5,
        horizon_days=5,
        embargo_days=20,
        expanding=True,
    )
    if len(rel_splits) < 3:
        raise RuntimeError(f"Insufficient purged CV splits on DEV: {len(rel_splits)}")

    pred_list: list[FloatArray] = []
    y_list: list[FloatArray] = []
    rvsq_list: list[FloatArray] = []
    sym_list: list[IntArray] = []
    date_list: list[StrArray] = []
    month_list: list[StrArray] = []
    mean_list: list[FloatArray] = []
    q90_list: list[FloatArray] = []
    std_list: list[FloatArray] = []
    qscale_list: list[FloatArray] = []
    fold_list: list[IntArray] = []

    for f_id, (tr_rel, va_rel) in enumerate(rel_splits):
        tr_idx = dev_idx[tr_rel]
        va_idx = dev_idx[va_rel]
        p_tr, p_va = _fit_predict_tier_fold(panel, tr_idx, va_idx, tier, reg_scale=reg_scale)
        means, q90s, stds, ql_scale = _in_fold_symbol_stats(
            panel.y_log_rv[tr_idx], p_tr, panel.sym_codes[tr_idx]
        )
        vs = panel.sym_codes[va_idx]
        pred_list.append(p_va)
        y_list.append(panel.y_log_rv[va_idx])
        rvsq_list.append(panel.y_rv_sq[va_idx])
        sym_list.append(vs)
        date_list.append(panel.dates[va_idx])
        month_list.append(panel.months[va_idx])
        mean_list.append(means[vs])
        q90_list.append(q90s[vs])
        std_list.append(stds[vs])
        qscale_list.append(np.full(va_idx.size, ql_scale, dtype=np.float64))
        fold_list.append(np.full(va_idx.size, f_id, dtype=np.int64))

    return {
        "pred": np.concatenate(pred_list),
        "y": np.concatenate(y_list),
        "rvsq": np.concatenate(rvsq_list),
        "sym": np.concatenate(sym_list),
        "dates": np.concatenate(date_list),
        "months": np.concatenate(month_list),
        "in_fold_mean": np.concatenate(mean_list),
        "in_fold_q90": np.concatenate(q90_list),
        "in_fold_std": np.concatenate(std_list),
        "qlike_scale": np.concatenate(qscale_list),
        "fold": np.concatenate(fold_list),
        "n_folds": len(rel_splits),
    }


def _collect_split_predictions(
    panel: VolatilityPanel,
    tr_mask: BoolArray,
    va_mask: BoolArray,
    tier: TierName,
    *,
    reg_scale: float = 1.0,
) -> dict[str, Any]:
    """Fit strictly on ``tr_mask`` and predict once on ``va_mask``."""
    tr_idx = np.flatnonzero(tr_mask).astype(np.int64)
    va_idx = np.flatnonzero(va_mask).astype(np.int64)
    if tr_idx.size < 100 or va_idx.size < 20:
        raise RuntimeError(f"Insufficient train/val rows: tr={tr_idx.size}, va={va_idx.size}")
    p_tr, p_va = _fit_predict_tier_fold(panel, tr_idx, va_idx, tier, reg_scale=reg_scale)
    means, q90s, stds, ql_scale = _in_fold_symbol_stats(
        panel.y_log_rv[tr_idx], p_tr, panel.sym_codes[tr_idx]
    )
    vs = panel.sym_codes[va_idx]
    return {
        "pred": p_va,
        "y": panel.y_log_rv[va_idx],
        "rvsq": panel.y_rv_sq[va_idx],
        "sym": vs,
        "dates": panel.dates[va_idx],
        "months": panel.months[va_idx],
        "in_fold_mean": means[vs],
        "in_fold_q90": q90s[vs],
        "in_fold_std": stds[vs],
        "qlike_scale": np.full(va_idx.size, ql_scale, dtype=np.float64),
        "fold": np.zeros(va_idx.size, dtype=np.int64),
        "n_folds": 1,
    }


def _apply_drop_top_months(
    res: dict[str, Any],
    base_res: dict[str, Any],
    drop_top_months: int,
) -> tuple[dict[str, Any], dict[str, Any], list[str]]:
    if drop_top_months <= 0:
        return res, base_res, []
    months = res["months"]
    y = res["y"]
    uniq_m = sorted(set(str(m) for m in months))
    if drop_top_months >= len(uniq_m) - 1:
        raise ValueError(
            f"drop_top_months={drop_top_months} too large for {len(uniq_m)} unique months"
        )
    scores = [(float(np.mean(y[months == m])), m) for m in uniq_m]
    scores.sort(reverse=True)
    dropped = [m for _, m in scores[:drop_top_months]]
    dropped_set = set(dropped)
    keep = np.asarray([str(m) not in dropped_set for m in months], dtype=bool)
    keys = (
        "pred",
        "y",
        "rvsq",
        "sym",
        "dates",
        "months",
        "in_fold_mean",
        "in_fold_q90",
        "in_fold_std",
        "qlike_scale",
        "fold",
    )
    r_out = {k: res[k][keep] for k in keys}
    r_out["n_folds"] = res["n_folds"]
    b_out = {k: base_res[k][keep] for k in keys}
    b_out["n_folds"] = base_res["n_folds"]
    return r_out, b_out, dropped


def _compute_metrics(
    split: SplitName,
    tier: TierName,
    res: dict[str, Any],
    base_res: dict[str, Any],
    aci_stats: dict[str, float],
    *,
    reg_scale: float,
    vol_window: int,
    drop_top_months: int,
    dropped_months: list[str],
    perturb_pw: bool,
    perturb_cot: bool,
) -> dict[str, Any]:
    y = res["y"]
    p = res["pred"]
    p_base = base_res["pred"]
    rvsq = res["rvsq"]
    mu_sym = res["in_fold_mean"]
    q90_sym = res["in_fold_q90"]
    sd_sym = res["in_fold_std"]
    dates = res["dates"]
    months = res["months"]

    sse = float(np.sum((y - p) ** 2))
    sse_base = float(np.sum((y - p_base) ** 2))
    tss_sym = float(np.sum((y - mu_sym) ** 2))
    r2_oos = 1.0 - sse / max(tss_sym, 1e-12)
    r2_har = 1.0 - sse_base / max(tss_sym, 1e-12)
    delta_r2 = r2_oos - r2_har
    rmse = math.sqrt(sse / max(1, y.size))
    rmse_har = math.sqrt(sse_base / max(1, y.size))

    ql_m = _qlike_loss(rvsq, p, res["qlike_scale"])
    ql_b = _qlike_loss(rvsq, p_base, base_res["qlike_scale"])
    qlike_mean = float(np.mean(ql_m))
    qlike_har = float(np.mean(ql_b))
    dm = panel_dm(ql_m, ql_b, dates, max_lag=14)

    # Binary top-decile volatility jump indicator (strictly in-fold per-symbol 90th pct)
    y_jump = (y >= q90_sym).astype(np.float64)
    score_m = norm.cdf((p - q90_sym) / sd_sym)
    score_b = norm.cdf((p_base - q90_sym) / sd_sym)
    boot = paired_block_bootstrap_delta_auc(
        y_jump,
        score_m,
        score_b,
        months,
        n_boot=1000,
        seed=42,
    )
    jump_auc = float(boot["auc_model"]) if boot["auc_model"] is not None else float("nan")
    jump_auc_har = float(boot["auc_base"]) if boot["auc_base"] is not None else float("nan")
    delta_jump_auc = float(boot["delta_auc"]) if boot["delta_auc"] is not None else float("nan")
    jump_p_one = (
        float(boot["p_value_one_sided"])
        if boot["p_value_one_sided"] is not None
        else float("nan")
    )

    uniq_d, inv_d = np.unique(dates, return_inverse=True)
    daily_loss = np.bincount(inv_d, weights=ql_m, minlength=uniq_d.size)
    n_eff = effective_sample_size(daily_loss, max_lag=20)

    dm_delta = float(dm["delta_loss"]) if dm["delta_loss"] is not None else 0.0
    dm_p_one = (
        float(dm["p_value_one_sided_improve"])
        if dm["p_value_one_sided_improve"] is not None
        else 1.0
    )
    aci_cov = aci_stats["aci_coverage"]
    aci_ratio = aci_stats["aci_median_width_ratio"]

    passed_gates = {
        "delta_r2_vs_har": bool(delta_r2 >= GATE_DELTA_R2_MIN),
        "qlike_panel_dm": bool(dm_delta < 0.0 and dm_p_one < GATE_DM_P_MAX),
        "jump_auc_level": bool(math.isfinite(jump_auc) and jump_auc >= GATE_JUMP_AUC_MIN),
        "delta_jump_auc": bool(
            math.isfinite(delta_jump_auc)
            and math.isfinite(jump_p_one)
            and delta_jump_auc >= GATE_DELTA_JUMP_AUC_MIN
            and jump_p_one < GATE_JUMP_P_MAX
        ),
        "aci_coverage": bool(
            math.isfinite(aci_cov) and GATE_ACI_COV_MIN <= aci_cov <= GATE_ACI_COV_MAX
        ),
        "aci_width_ratio": bool(
            math.isfinite(aci_ratio) and aci_ratio <= GATE_ACI_WIDTH_RATIO_MAX
        ),
    }
    passed_all = all(passed_gates.values())

    per_sym_r2: dict[str, float] = {}
    for s_code, s_name in enumerate(CORE_VOL_SYMBOLS):
        sm = res["sym"] == s_code
        if int(np.sum(sm)) >= 10:
            s_sse = float(np.sum((y[sm] - p[sm]) ** 2))
            s_tss = float(np.sum((y[sm] - mu_sym[sm]) ** 2))
            per_sym_r2[s_name] = round(1.0 - s_sse / max(s_tss, 1e-12), 4)

    return {
        "pillar": PILLAR_NAME,
        "split": split,
        "tier": tier,
        "hypothesis_hash": tier_hypothesis_hash(tier, reg_scale=reg_scale, vol_window=vol_window),
        "n_obs": int(y.size),
        "n_days": int(uniq_d.size),
        "n_eff": float(n_eff),
        "n_folds": int(res["n_folds"]),
        "r2_oos": float(r2_oos),
        "r2_har": float(r2_har),
        "delta_r2_vs_har": float(delta_r2),
        "rmse": float(rmse),
        "rmse_har": float(rmse_har),
        "qlike": float(qlike_mean),
        "qlike_har": float(qlike_har),
        "delta_qlike_row_mean": float(qlike_mean - qlike_har),
        "qlike_panel_dm": {
            "delta_loss_daily_sum": dm["delta_loss"],
            "row_mean_delta_loss": dm["row_mean_delta_loss"],
            "dm_stat": dm["dm_stat"],
            "p_value_one_sided_improve": dm["p_value_one_sided_improve"],
            "p_value_two_sided": dm["p_value_two_sided"],
            "n_days": dm["n_days"],
            "max_lag": dm["max_lag"],
        },
        "jump_positive_rate": float(np.mean(y_jump)),
        "jump_roc_auc": float(jump_auc),
        "jump_roc_auc_har": float(jump_auc_har),
        "delta_jump_auc_vs_har": float(delta_jump_auc),
        "jump_bootstrap": {
            "ci_low": boot["ci_low"],
            "ci_high": boot["ci_high"],
            "p_value_one_sided": boot["p_value_one_sided"],
            "p_value_two_sided": boot["p_value_two_sided"],
            "n_blocks": boot["n_blocks"],
            "n_boot": boot["n_boot"],
        },
        **aci_stats,
        "per_symbol_r2_oos": per_sym_r2,
        "gates": passed_gates,
        "passed_9_of_10": bool(passed_all),
        "stress_args": {
            "reg_scale": float(reg_scale),
            "vol_window": int(vol_window),
            "drop_top_months": int(drop_top_months),
            "dropped_months": dropped_months,
            "perturb_pw": bool(perturb_pw),
            "perturb_cot": bool(perturb_cot),
        },
    }


def _censor_cutoff_iso(end_date: date) -> str:
    """Latest entry date whose 5-trading-bar window strictly stays <= ``end_date``."""
    return (end_date - timedelta(days=FORWARD_CENSOR_CAL_DAYS)).isoformat()


def evaluate_pillar2(
    split: SplitName,
    tier: TierName,
    *,
    data_dir: Path = V5_DATA_DIR,
    reg_scale: float = 1.0,
    vol_window: int = 20,
    drop_top_months: int = 0,
    perturb_pw: bool = False,
    perturb_cot: bool = False,
) -> dict[str, Any]:
    """Deterministic, self-contained Pillar 2 evaluator for CV, VAL, HOLDOUT, and Gauntlet.

    Wave 3 certification can call this ONCE on ``split="SEALED_HOLDOUT_2026"`` with the
    frozen winning tier and perturb/drop/reg_scale arguments for the 7-Gate Stress Gauntlet.
    """
    if tier not in ALL_TIERS:
        raise ValueError(f"Unknown Pillar 2 tier: {tier!r}. Expected one of {ALL_TIERS}")
    allow_2026 = split in {"SEALED_HOLDOUT_2026", "GAUNTLET"}
    panel = load_volatility_panel(
        data_dir=data_dir,
        allow_2026=allow_2026,
        perturb_pw=perturb_pw,
        perturb_cot=perturb_cot,
    )
    if not allow_2026 and panel.max_date >= HOLDOUT_START_DATE.isoformat():
        raise AssertionError(f"Forbidden 2026 data loaded on split={split}: max={panel.max_date}")

    dev_end_iso = _censor_cutoff_iso(DEV_END_DATE)
    val_end_iso = _censor_cutoff_iso(VAL_END_DATE)
    dev_mask = panel.dates <= dev_end_iso

    if split == "DEV_TRAIN_CV":
        res = _collect_oof_predictions(panel, dev_mask, tier, reg_scale=reg_scale)
        base_res = (
            res
            if tier == "B0"
            else _collect_oof_predictions(panel, dev_mask, "B0", reg_scale=1.0)
        )
        cal_m = res["fold"] == 0
        eval_m = res["fold"] >= 1
        aci_stats = _compute_per_symbol_aci(
            res["y"][cal_m],
            res["pred"][cal_m],
            res["sym"][cal_m],
            res["dates"][cal_m],
            res["y"][eval_m],
            res["pred"][eval_m],
            res["sym"][eval_m],
            res["dates"][eval_m],
            vol_window=vol_window,
        )
    elif split == "LOCKED_VAL_2025":
        val_mask = (panel.dates >= VAL_START_DATE.isoformat()) & (panel.dates <= val_end_iso)
        if np.any(panel.dates[val_mask] >= HOLDOUT_START_DATE.isoformat()):
            raise AssertionError("LOCKED_VAL_2025 mask contains 2026 rows!")
        dev_oof = _collect_oof_predictions(panel, dev_mask, tier, reg_scale=reg_scale)
        res = _collect_split_predictions(panel, dev_mask, val_mask, tier, reg_scale=reg_scale)
        base_res = (
            res
            if tier == "B0"
            else _collect_split_predictions(panel, dev_mask, val_mask, "B0", reg_scale=1.0)
        )
        cal_m = dev_oof["dates"] >= "2024-01-01"
        if int(np.sum(cal_m)) < 400:
            cal_m = np.ones(dev_oof["y"].size, dtype=bool)
        aci_stats = _compute_per_symbol_aci(
            dev_oof["y"][cal_m],
            dev_oof["pred"][cal_m],
            dev_oof["sym"][cal_m],
            dev_oof["dates"][cal_m],
            res["y"],
            res["pred"],
            res["sym"],
            res["dates"],
            vol_window=vol_window,
        )
    elif split in {"SEALED_HOLDOUT_2026", "GAUNTLET"}:
        tr_mask = panel.dates <= val_end_iso
        va_mask = panel.dates >= HOLDOUT_START_DATE.isoformat()
        if not np.any(va_mask):
            raise RuntimeError("No 2026 holdout rows with finite forward targets available!")
        val_mask = (panel.dates >= VAL_START_DATE.isoformat()) & (panel.dates <= val_end_iso)
        cal_res = _collect_split_predictions(panel, dev_mask, val_mask, tier, reg_scale=reg_scale)
        res = _collect_split_predictions(panel, tr_mask, va_mask, tier, reg_scale=reg_scale)
        base_res = (
            res
            if tier == "B0"
            else _collect_split_predictions(panel, tr_mask, va_mask, "B0", reg_scale=1.0)
        )
        aci_stats = _compute_per_symbol_aci(
            cal_res["y"],
            cal_res["pred"],
            cal_res["sym"],
            cal_res["dates"],
            res["y"],
            res["pred"],
            res["sym"],
            res["dates"],
            vol_window=vol_window,
        )
    else:
        raise ValueError(f"Unsupported split: {split!r}")

    res_f, base_f, dropped = _apply_drop_top_months(res, base_res, drop_top_months)
    return _compute_metrics(
        split,
        tier,
        res_f,
        base_f,
        aci_stats,
        reg_scale=reg_scale,
        vol_window=vol_window,
        drop_top_months=drop_top_months,
        dropped_months=dropped,
        perturb_pw=perturb_pw,
        perturb_cot=perturb_cot,
    )


def _register_trial(metrics: dict[str, Any], *, dsn: str | None) -> int:
    split = str(metrics["split"])
    tier = str(metrics["tier"])
    hhash = str(metrics["hypothesis_hash"])
    digest_suffix = hashlib.sha256(f"{PILLAR_NAME}:{tier}:{split}:{hhash}".encode()).hexdigest()[:8]
    exp_key = f"v5_p2_{tier.lower()}_{split.lower()}_{digest_suffix}"
    n_trials_cum = next_v5_trial_number(dsn=dsn)
    rec = V5TrialRecord(
        experiment_key=exp_key,
        pillar="P2_VOLATILITY_REGIME",
        tier=tier,
        hypothesis_hash=hhash,
        git_commit=_git_commit_short(),
        split=metrics["split"],
        n_obs=int(metrics["n_obs"]),
        n_eff=float(metrics["n_eff"]),
        n_trials_cum=n_trials_cum,
        metrics_json=metrics,
        passed_9_of_10=bool(metrics["passed_9_of_10"]),
        status="PASSED_9_OF_10" if bool(metrics["passed_9_of_10"]) else "EVALUATED",
    )
    append_v5_trial(rec, dsn=dsn)
    return n_trials_cum


def _select_winner(results_by_split: dict[str, dict[str, dict[str, Any]]]) -> TierName:
    """Select highest-performing tier on DEV_TRAIN_CV + LOCKED_VAL_2025 combined."""
    dev_r = results_by_split.get("DEV_TRAIN_CV", {})
    val_r = results_by_split.get("LOCKED_VAL_2025", {})
    candidates: list[tuple[tuple[int, int, float, float], TierName]] = []
    for tier in ("T3", "T2", "T1", "B0"):
        dm = dev_r.get(tier)
        vm = val_r.get(tier)
        if dm is None:
            continue
        both_pass = int(bool(dm["passed_9_of_10"]) and bool(vm["passed_9_of_10"] if vm else False))
        val_pass = int(bool(vm["passed_9_of_10"]) if vm else False)
        score = float(vm["r2_oos"]) if vm else float(dm["r2_oos"])
        dev_score = float(dm["r2_oos"])
        candidates.append(((both_pass, val_pass, score, dev_score), tier))
    candidates.sort(reverse=True)
    return candidates[0][1] if candidates else "T2"


def run_dev_val_escalation(
    *,
    data_dir: Path = V5_DATA_DIR,
    splits: tuple[SplitName, ...] = ("DEV_TRAIN_CV", "LOCKED_VAL_2025"),
    tiers: tuple[TierName, ...] = ALL_TIERS,
    register: bool = True,
    dsn: str | None = DEFAULT_PG_DSN,
    out_json: Path = V5_DATA_DIR / "p2_dev_val_results.json",
) -> dict[str, Any]:
    """Run Pillar 2 escalation strictly on DEV/VAL (2026 rows forbidden!)."""
    for sp in splits:
        if sp in {"SEALED_HOLDOUT_2026", "GAUNTLET"}:
            raise AssertionError(f"Refusing to run escalation on sealed split: {sp}")

    results: dict[str, dict[str, dict[str, Any]]] = {}
    trial_ids: dict[str, int] = {}

    for sp in splits:
        results[sp] = {}
        for tier in tiers:
            m = evaluate_pillar2(sp, tier, data_dir=data_dir)
            results[sp][tier] = m
            if register:
                tnum = _register_trial(m, dsn=dsn)
                trial_ids[f"{sp}:{tier}"] = tnum
            logger.info(
                "P2 %s %s | R2=%.4f (dR2=%+.4f) | QLIKE=%.4f (DM_p=%.2e) | "
                "AUC=%.4f (dAUC=%+.4f, p=%.3g) | ACI=%.3f (wR=%.2f) | pass=%s",
                sp,
                tier,
                m["r2_oos"],
                m["delta_r2_vs_har"],
                m["qlike"],
                float(m["qlike_panel_dm"]["p_value_one_sided_improve"] or 1.0),
                m["jump_roc_auc"],
                m["delta_jump_auc_vs_har"],
                m["jump_bootstrap"]["p_value_one_sided"] or 1.0,
                m["aci_coverage"],
                m["aci_median_width_ratio"],
                m["passed_9_of_10"],
            )

    winner = _select_winner(results)
    payload: dict[str, Any] = {
        "pillar": PILLAR_NAME,
        "winning_tier": winner,
        "hypothesis_hash": tier_hypothesis_hash(winner),
        "frozen_config": TIER_CONFIGS[winner],
        "core_symbols": list(CORE_VOL_SYMBOLS),
        "gates": {
            "delta_r2_vs_har_min": GATE_DELTA_R2_MIN,
            "dm_p_max": GATE_DM_P_MAX,
            "jump_auc_min": GATE_JUMP_AUC_MIN,
            "delta_jump_auc_min": GATE_DELTA_JUMP_AUC_MIN,
            "jump_p_max": GATE_JUMP_P_MAX,
            "aci_cov_range": [GATE_ACI_COV_MIN, GATE_ACI_COV_MAX],
            "aci_width_ratio_max": GATE_ACI_WIDTH_RATIO_MAX,
        },
        "trial_numbers": trial_ids,
        "results": results,
    }
    if register:
        out_json.parent.mkdir(parents=True, exist_ok=True)
        out_json.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return payload


def _parse_args() -> argparse.Namespace:
    ap = argparse.ArgumentParser(description="Neton v5 ULTRA Pillar 2 Volatility Regime")
    ap.add_argument(
        "--splits",
        nargs="+",
        default=["DEV_TRAIN_CV", "LOCKED_VAL_2025"],
        choices=["DEV_TRAIN_CV", "LOCKED_VAL_2025"],
    )
    ap.add_argument(
        "--tiers",
        nargs="+",
        default=list(ALL_TIERS),
        choices=list(ALL_TIERS),
    )
    ap.add_argument("--data-dir", type=Path, default=V5_DATA_DIR)
    ap.add_argument("--out-json", type=Path, default=V5_DATA_DIR / "p2_dev_val_results.json")
    ap.add_argument("--no-register", action="store_true")
    ap.add_argument("--dsn", type=str, default=DEFAULT_PG_DSN)
    return ap.parse_args()


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    args = _parse_args()
    payload = run_dev_val_escalation(
        data_dir=args.data_dir,
        splits=tuple(args.splits),
        tiers=tuple(args.tiers),
        register=not bool(args.no_register),
        dsn=args.dsn if not args.no_register else None,
        out_json=args.out_json,
    )
    print(f"WINNER={payload['winning_tier']} HASH={payload['hypothesis_hash']}")


if __name__ == "__main__":
    main()
