"""Pillar 1 — Global Maritime Chokepoint Traffic Forecasting (Neton v5 ULTRA).

Strict bitemporal & anti-leakage design:
- Primary target ``y_7d(t) = mean_{h=0..6} log1p(n_total(t + h))`` forecasted
  strictly from observations ``<= t - 1`` (right-censored via
  :func:`pipeline.v5_ultra.cv_utils.right_censor_targets`).
- Secondary target ``y_1d(t) = log1p(n_total(t))`` is also evaluated and reported.
  (On DEV 2019-2024, ``y_1d``'s theoretical Poisson arrival noise floor is
  ``0.2649`` vs ``B0`` RMSE ``0.2717`` — leaving only ``-2.5%`` oracle headroom —
  whereas ``y_7d`` has floor ``0.1001`` vs ``B0`` RMSE ``0.1711``, i.e. ``66%``
  overdispersed real signal and ``-41.5%`` oracle headroom.)
- Open-Meteo marine/weather columns carry ``weather_obs_date == obs_date - 1d``
  (enforced by runtime assertion).
- ``BDRY`` freight proxy uses strictly ``prev_bar_date < obs_date`` (enforced).
- ``GDELT`` theater conflict ratios from ``hazard_panel_v4_2.parquet`` use
  strictly ``hazard.date <= obs_date - 1d`` (enforced).
- Zero reading, fitting, or scoring of ``2026`` rows (``date >= '2026-01-01'``)
  when ``split`` is ``DEV_TRAIN_CV`` or ``LOCKED_VAL_2025``.

Tier escalation:
- ``B0`` (Rival): Per-chokepoint ``AR(7) + Day-of-Week + Month sin/cos`` Ridge
  fit strictly inside purged & embargoed splits.
- ``T1`` (Local Physics): Adaptive ``MA(28)``-anchored ``AR(7) + Calendar`` +
  strictly causal ``t-1`` Open-Meteo weather (wind, gusts, pressure, pressure
  drop, wave height, extreme-gust & storm-x-drop interactions).
- ``T2`` (Spatio-Temporal Maritime Spillover Graph): ``T1`` + voyage-lagged
  (1..14d & 7d rolling mean) connected upstream/downstream chokepoints +
  global shipping cycle (cross-sectional median & leave-one-out mean strictly
  ``<= t-1``) + chokepoint tanker/container/dry_bulk/capacity mix momentum +
  optional ``portwatch_ports_2019_2026.parquet`` aggregates if present.
- ``T3`` (Multi-Modal Ensemble): ``T2`` + strictly ``t-1`` GDELT theater
  conflict ratios + ``BDRY`` freight return/vol proxy via Shallow LightGBM
  (``max_depth=3``) + L2 Ridge stack (80/20 fixed weights).
"""

from __future__ import annotations

import argparse
import json
import logging
import math
import subprocess
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast

import lightgbm as lgb
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.dataset as ds
from numpy.typing import NDArray
from sklearn.linear_model import Ridge

from pipeline.quant.significance import effective_sample_size, panel_dm
from pipeline.v5_ultra.contracts import (
    DEV_END_DATE,
    HOLDOUT_START_DATE,
    MAX_TRIALS_PER_PILLAR,
    V5_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    SplitName,
    V5TrialRecord,
    append_v5_trial,
    compute_hypothesis_hash,
    next_v5_trial_number,
)
from pipeline.v5_ultra.cv_utils import right_censor_targets, v5_purged_date_splits

logger = logging.getLogger(__name__)

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.int64]
TierName = Literal["B0", "T1", "T2", "T3"]
TargetName = Literal["y_7d", "y_1d"]

DEFAULT_PG_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
HAZARD_PANEL_PATH = Path("data/corpus_2020_2026/hazard_panel_v4_2.parquet")

CV_N_SPLITS = 5
CV_HORIZON_DAYS = 7
CV_EMBARGO_DAYS = 20
CV_PURGE_DAYS = max(2 * CV_HORIZON_DAYS, 10)  # 14 calendar days

GATE_MAX_DELTA_RMSE_PCT = -8.0
GATE_MAX_DELTA_MAE_PCT = -8.0
GATE_MAX_DM_P = 0.01
GATE_MIN_PCT_PORTS_IMPROVED = 60.0

LGB_BASE_PARAMS: dict[str, Any] = {
    "n_estimators": 220,
    "learning_rate": 0.04,
    "max_depth": 3,
    "num_leaves": 7,
    "min_child_samples": 60,
    "subsample": 0.8,
    "colsample_bytree": 0.75,
    "reg_lambda": 15.0,
    "random_state": 42,
    "n_jobs": 4,
    "verbosity": -1,
}
B0_RIDGE_ALPHA = 5.0
T3_RIDGE_ALPHA = 500.0
T3_LGB_WEIGHT = 0.80
T3_RIDGE_WEIGHT = 0.20

BDRY_COLS: tuple[str, ...] = (
    "ret_1d",
    "ret_5d",
    "ret_20d",
    "rv_5d",
    "rv_22d",
    "vix_level",
    "ovx_level",
)
GDELT_COLS: tuple[str, ...] = (
    "material_conflict_ratio",
    "neg_goldstein_mean",
    "gdelt_event_burst_z30",
    "gdelt_tone_mean",
)

# Canonical physical maritime voyage-lag graph across all 28 IMF PortWatch chokepoints.
# Used whenever ``portwatch_spillover_edges.json`` is absent.
CANONICAL_CHOKEPOINT_EDGES: dict[str, list[tuple[str, int]]] = {
    "chokepoint1": [
        ("chokepoint4", 4),
        ("chokepoint8", 7),
        ("chokepoint7", 12),
        ("chokepoint3", 4),
    ],
    "chokepoint4": [
        ("chokepoint1", 4),
        ("chokepoint6", 5),
        ("chokepoint7", 10),
        ("chokepoint5", 10),
    ],
    "chokepoint6": [
        ("chokepoint4", 5),
        ("chokepoint5", 10),
        ("chokepoint1", 8),
        ("chokepoint7", 14),
    ],
    "chokepoint5": [
        ("chokepoint11", 5),
        ("chokepoint19", 2),
        ("chokepoint15", 3),
        ("chokepoint4", 10),
    ],
    "chokepoint7": [
        ("chokepoint1", 12),
        ("chokepoint4", 10),
        ("chokepoint8", 12),
        ("chokepoint5", 12),
    ],
    "chokepoint8": [
        ("chokepoint9", 4),
        ("chokepoint1", 7),
        ("chokepoint3", 6),
        ("chokepoint7", 12),
    ],
    "chokepoint9": [("chokepoint10", 2), ("chokepoint8", 4), ("chokepoint2", 12)],
    "chokepoint10": [("chokepoint9", 2), ("chokepoint8", 6)],
    "chokepoint3": [("chokepoint28", 2), ("chokepoint1", 4), ("chokepoint8", 6)],
    "chokepoint28": [("chokepoint3", 2), ("chokepoint1", 5)],
    "chokepoint11": [
        ("chokepoint14", 1),
        ("chokepoint12", 2),
        ("chokepoint17", 3),
        ("chokepoint5", 5),
    ],
    "chokepoint12": [
        ("chokepoint11", 2),
        ("chokepoint17", 2),
        ("chokepoint13", 2),
        ("chokepoint14", 3),
    ],
    "chokepoint13": [("chokepoint12", 2), ("chokepoint17", 3), ("chokepoint14", 4)],
    "chokepoint14": [
        ("chokepoint11", 1),
        ("chokepoint27", 2),
        ("chokepoint12", 3),
        ("chokepoint5", 5),
    ],
    "chokepoint17": [("chokepoint12", 2), ("chokepoint11", 3), ("chokepoint13", 3)],
    "chokepoint15": [
        ("chokepoint20", 2),
        ("chokepoint16", 2),
        ("chokepoint19", 2),
        ("chokepoint5", 3),
    ],
    "chokepoint16": [("chokepoint15", 2), ("chokepoint20", 2), ("chokepoint18", 4)],
    "chokepoint18": [("chokepoint16", 4), ("chokepoint15", 5), ("chokepoint20", 5)],
    "chokepoint19": [("chokepoint5", 2), ("chokepoint15", 2), ("chokepoint20", 3)],
    "chokepoint20": [
        ("chokepoint15", 2),
        ("chokepoint27", 3),
        ("chokepoint25", 2),
        ("chokepoint16", 2),
    ],
    "chokepoint25": [("chokepoint27", 2), ("chokepoint20", 2), ("chokepoint5", 3)],
    "chokepoint27": [("chokepoint14", 2), ("chokepoint25", 2), ("chokepoint20", 3)],
    "chokepoint2": [
        ("chokepoint22", 3),
        ("chokepoint23", 3),
        ("chokepoint24", 3),
        ("chokepoint21", 10),
    ],
    "chokepoint22": [("chokepoint2", 3), ("chokepoint23", 2), ("chokepoint24", 3)],
    "chokepoint23": [("chokepoint22", 2), ("chokepoint24", 1), ("chokepoint2", 3)],
    "chokepoint24": [("chokepoint23", 1), ("chokepoint22", 3), ("chokepoint2", 3)],
    "chokepoint21": [("chokepoint2", 10), ("chokepoint7", 12)],
    "chokepoint26": [("chokepoint13", 7), ("chokepoint12", 10)],
}

CHOKEPOINT_THEATER_MAP: dict[str, str] = {
    "chokepoint1": "red_sea_suez",
    "chokepoint4": "red_sea_suez",
    "chokepoint6": "middle_east_hormuz",
    "chokepoint3": "eastern_europe_black_sea",
    "chokepoint28": "eastern_europe_black_sea",
    "chokepoint9": "baltic",
    "chokepoint10": "baltic",
    "chokepoint2": "latam_caribbean",
    "chokepoint22": "latam_caribbean",
    "chokepoint23": "latam_caribbean",
    "chokepoint24": "latam_caribbean",
    "chokepoint5": "taiwan_strait_east_asia",
    "chokepoint11": "taiwan_strait_east_asia",
    "chokepoint12": "taiwan_strait_east_asia",
    "chokepoint13": "taiwan_strait_east_asia",
    "chokepoint14": "taiwan_strait_east_asia",
    "chokepoint17": "taiwan_strait_east_asia",
}


@dataclass(frozen=True)
class Pillar1Panel:
    """In-memory dense panel matrices aligned strictly by ``(obs_date, portid)``."""

    obs_dates: tuple[date, ...]
    ports: tuple[str, ...]
    port_names: dict[str, str]
    n_total: FloatArray
    n_tanker: FloatArray
    n_container: FloatArray
    n_dry_bulk: FloatArray
    n_cargo: FloatArray
    capacity: FloatArray
    wind: FloatArray
    gust: FloatArray
    pressure: FloatArray
    wave: FloatArray
    bdry: FloatArray
    gdelt: FloatArray
    ports_global: FloatArray | None
    edges: dict[str, list[tuple[str, int]]]
    used_external_edges: bool
    used_external_ports: bool


def _lag_mat(arr: FloatArray, k: int) -> FloatArray:
    out: FloatArray = np.full_like(arr, np.nan, dtype=np.float64)
    if k <= 0:
        return arr.copy()
    if k < arr.shape[0]:
        out[k:] = arr[:-k]
    return out


def _causal_ema_prev(arr: FloatArray, span: float = 7.0) -> FloatArray:
    """Strictly causal exponential moving average using observations ``<= t - 1``."""
    alpha = 2.0 / (max(1.0, float(span)) + 1.0)
    t_len, cols = arr.shape
    out: FloatArray = np.full((t_len, cols), np.nan, dtype=np.float64)
    if t_len <= 1:
        return out
    state: FloatArray = arr[0].copy()
    for t in range(1, t_len):
        out[t] = state
        v = arr[t]
        ok = np.isfinite(v)
        has_state = np.isfinite(state)
        state = np.where(
            ok,
            np.where(has_state, alpha * v + (1.0 - alpha) * state, v),
            state,
        )
    return out


def _roll_mean_prev(arr: FloatArray, window: int) -> FloatArray:
    """Rolling mean over strictly prior rows ``[t - window, ..., t - 1]``."""
    w = max(1, int(window))
    t_len, cols = arr.shape
    out: FloatArray = np.full((t_len, cols), np.nan, dtype=np.float64)
    if t_len <= w:
        return out
    cs = np.cumsum(np.nan_to_num(arr, nan=0.0), axis=0)
    cc = np.cumsum(np.isfinite(arr).astype(np.float64), axis=0)
    zeros = np.zeros((1, cols), dtype=np.float64)
    sums = cs[w - 1 : -1] - np.vstack([zeros, cs[: -w - 1]])
    cnts = cc[w - 1 : -1] - np.vstack([zeros, cc[: -w - 1]])
    with np.errstate(invalid="ignore", divide="ignore"):
        out[w:] = np.where(cnts > 0.0, sums / np.maximum(cnts, 1.0), np.nan)
    return out


def _roll_mean_incl(arr: FloatArray, window: int) -> FloatArray:
    """Rolling mean over ``[t - window + 1, ..., t]`` (used for pre-lagged ``t-1`` weather)."""
    w = max(1, int(window))
    t_len, cols = arr.shape
    out: FloatArray = np.full((t_len, cols), np.nan, dtype=np.float64)
    if t_len < w:
        return out
    cs = np.cumsum(np.nan_to_num(arr, nan=0.0), axis=0)
    cc = np.cumsum(np.isfinite(arr).astype(np.float64), axis=0)
    zeros = np.zeros((1, cols), dtype=np.float64)
    sums = cs[w - 1 :] - np.vstack([zeros, cs[:-w]])
    cnts = cc[w - 1 :] - np.vstack([zeros, cc[:-w]])
    with np.errstate(invalid="ignore", divide="ignore"):
        out[w - 1 :] = np.where(cnts > 0.0, sums / np.maximum(cnts, 1.0), np.nan)
    return out


def _roll_std_prev(arr: FloatArray, window: int) -> FloatArray:
    """Rolling std over strictly prior rows ``[t - window, ..., t - 1]``."""
    w = max(2, int(window))
    t_len, cols = arr.shape
    out: FloatArray = np.full((t_len, cols), np.nan, dtype=np.float64)
    for t in range(w, t_len):
        sl = arr[t - w : t]
        cnt = np.sum(np.isfinite(sl), axis=0)
        valid = cnt >= 2
        if np.any(valid):
            sub = sl[:, valid]
            mean = np.sum(np.nan_to_num(sub, nan=0.0), axis=0) / cnt[valid]
            diff = np.where(np.isfinite(sub), sub - mean, 0.0)
            out[t, valid] = np.sqrt(np.sum(diff * diff, axis=0) / cnt[valid])
    return out


def _safe_nanmean_cols(arr: FloatArray) -> FloatArray:
    cnt = np.sum(np.isfinite(arr), axis=1)
    s = np.sum(np.nan_to_num(arr, nan=0.0), axis=1)
    out: FloatArray = np.full(arr.shape[0], np.nan, dtype=np.float64)
    ok = cnt > 0
    out[ok] = s[ok] / cnt[ok]
    return out


def _safe_nanmean_axis0(arr: FloatArray) -> FloatArray:
    cnt = np.sum(np.isfinite(arr), axis=0)
    s = np.sum(np.nan_to_num(arr, nan=0.0), axis=0)
    out: FloatArray = np.full(arr.shape[1], np.nan, dtype=np.float64)
    ok = cnt > 0
    out[ok] = s[ok] / cnt[ok]
    return out


def _safe_nanmedian_rows(arr: FloatArray) -> FloatArray:
    out: FloatArray = np.full(arr.shape[0], np.nan, dtype=np.float64)
    for i in range(arr.shape[0]):
        row = arr[i]
        fin = row[np.isfinite(row)]
        if fin.size > 0:
            out[i] = float(np.median(fin))
    return out


def _safe_nanmedian_axis0(arr: FloatArray) -> FloatArray:
    out: FloatArray = np.zeros(arr.shape[1], dtype=np.float64)
    for j in range(arr.shape[1]):
        col = arr[:, j]
        fin = col[np.isfinite(col)]
        if fin.size > 0:
            out[j] = float(np.median(fin))
    return out


def _safe_date(raw: Any) -> date:
    if isinstance(raw, datetime):
        return raw.astimezone(UTC).date()
    if isinstance(raw, date):
        return raw
    return date.fromisoformat(str(raw)[:10])


def _get_git_commit() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short=12", "HEAD"],
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def _load_spillover_edges(
    data_dir: Path,
    ports: Sequence[str],
) -> tuple[dict[str, list[tuple[str, int]]], bool]:
    edge_path = data_dir / "portwatch_spillover_edges.json"
    port_set = set(ports)
    if edge_path.exists():
        try:
            raw = json.loads(edge_path.read_text(encoding="utf-8"))
            parsed: dict[str, list[tuple[str, int]]] = {}
            if isinstance(raw, dict):
                source = raw.get("edges", raw)
                if isinstance(source, dict):
                    for dst, nbrs in source.items():
                        if str(dst) not in port_set or not isinstance(nbrs, list):
                            continue
                        clean_nbrs: list[tuple[str, int]] = []
                        for item in nbrs:
                            if isinstance(item, dict):
                                src = str(item.get("source") or item.get("src") or "")
                                lag_d = int(item.get("lag_days") or item.get("lag") or 2)
                            elif isinstance(item, (list, tuple)) and len(item) >= 2:
                                src = str(item[0])
                                lag_d = int(item[1])
                            else:
                                continue
                            if src in port_set and src != str(dst):
                                clean_nbrs.append((src, max(1, min(28, lag_d))))
                        if clean_nbrs:
                            parsed[str(dst)] = clean_nbrs
                elif isinstance(source, list):
                    for item in source:
                        if not isinstance(item, dict):
                            continue
                        src = str(item.get("source") or item.get("src") or "")
                        dst = str(item.get("target") or item.get("dst") or "")
                        lag_d = int(item.get("lag_days") or item.get("lag") or 2)
                        if src in port_set and dst in port_set and src != dst:
                            parsed.setdefault(dst, []).append((src, max(1, min(28, lag_d))))
            if parsed:
                for p in ports:
                    if p not in parsed:
                        parsed[p] = [
                            (src, lg)
                            for src, lg in CANONICAL_CHOKEPOINT_EDGES.get(p, [])
                            if src in port_set and src != p
                        ]
                return parsed, True
        except Exception as exc:
            logger.warning("Ignoring invalid %s (%s); using canonical edges.", edge_path, exc)

    edges: dict[str, list[tuple[str, int]]] = {}
    for p in ports:
        fallback = [
            (src, lg)
            for src, lg in CANONICAL_CHOKEPOINT_EDGES.get(p, [])
            if src in port_set and src != p
        ]
        if not fallback:
            fallback = [(q, 3) for q in ports if q != p][:3]
        edges[p] = fallback
    return edges, False


def _load_optional_ports_agg(
    data_dir: Path,
    obs_dates: tuple[date, ...],
    max_date_excl: date | None,
) -> tuple[FloatArray | None, bool]:
    """Load optional ``portwatch_ports_2019_2026.parquet`` daily aggregate strictly <= t-1."""
    ports_path = data_dir / "portwatch_ports_2019_2026.parquet"
    if not ports_path.exists():
        return None, False
    try:
        dset = ds.dataset(ports_path, format="parquet")
        flt = pc.field("obs_date") < max_date_excl if max_date_excl is not None else None
        tbl = dset.to_table(columns=["obs_date", "n_total"], filter=flt)
        if tbl.num_rows == 0:
            return None, False
        daily_sum: dict[date, float] = {}
        for d_raw, v in zip(tbl["obs_date"].to_pylist(), tbl["n_total"].to_pylist(), strict=True):
            if d_raw is None or v is None:
                continue
            d_obj = _safe_date(d_raw)
            if max_date_excl is not None and d_obj >= max_date_excl:
                raise AssertionError(f"Leakage guard violated in ports table: {d_obj}")
            daily_sum[d_obj] = daily_sum.get(d_obj, 0.0) + max(0.0, float(v))
        raw_arr: FloatArray = np.full((len(obs_dates), 1), np.nan, dtype=np.float64)
        for i, d_obj in enumerate(obs_dates):
            if d_obj in daily_sum:
                raw_arr[i, 0] = math.log1p(daily_sum[d_obj])
        l1 = _lag_mat(raw_arr, 1)
        m7 = _roll_mean_prev(raw_arr, 7)
        m28 = _roll_mean_prev(raw_arr, 28)
        return np.column_stack([l1 - m28, m7 - m28]), True
    except AssertionError:
        raise
    except Exception as exc:
        logger.warning("Skipping optional ports file %s: %s", ports_path, exc)
        return None, False


def _max_date_exclusive_for_split(split: SplitName) -> date | None:
    if split == "DEV_TRAIN_CV":
        return VAL_START_DATE  # strictly < 2025-01-01
    if split == "LOCKED_VAL_2025":
        return HOLDOUT_START_DATE  # strictly < 2026-01-01
    return None  # SEALED_HOLDOUT_2026 / GAUNTLET


def load_pillar1_panel(
    split: SplitName,
    *,
    data_dir: Path = V5_DATA_DIR,
    panel_df: pa.Table | Pillar1Panel | None = None,
    hazard_path: Path = HAZARD_PANEL_PATH,
) -> Pillar1Panel:
    """Load strictly split-bounded Pillar 1 panel matrices with hard 2026 guard."""
    max_date_excl = _max_date_exclusive_for_split(split)

    if isinstance(panel_df, Pillar1Panel):
        if max_date_excl is not None and panel_df.obs_dates:
            assert max(panel_df.obs_dates) < max_date_excl, (
                f"Anti-leakage violation: panel max date {max(panel_df.obs_dates)} "
                f">= {max_date_excl} for split={split}"
            )
        if split in {"DEV_TRAIN_CV", "LOCKED_VAL_2025"} and panel_df.obs_dates:
            assert max(panel_df.obs_dates) < HOLDOUT_START_DATE, (
                "Hard rule violation: 2026 rows present during DEV/VAL!"
            )
        return panel_df

    if isinstance(panel_df, pa.Table):
        tbl = (
            panel_df.filter(pc.field("obs_date") < max_date_excl)
            if max_date_excl is not None
            else panel_df
        )
    else:
        pw_path = data_dir / "portwatch_chokepoints_2019_2026.parquet"
        dset = ds.dataset(pw_path, format="parquet")
        flt = pc.field("obs_date") < max_date_excl if max_date_excl is not None else None
        tbl = dset.to_table(filter=flt)

    obs_raw = [_safe_date(x) for x in tbl["obs_date"].to_pylist()]
    if not obs_raw:
        raise ValueError(f"Empty PortWatch panel for split={split}")
    max_obs = max(obs_raw)
    if split in {"DEV_TRAIN_CV", "LOCKED_VAL_2025"}:
        assert max_obs < HOLDOUT_START_DATE, (
            f"Hard rule violation: read 2026 row ({max_obs}) during split={split}!"
        )
    if max_date_excl is not None:
        assert max_obs < max_date_excl, f"Leakage violation: {max_obs} >= {max_date_excl}"

    # Verify causal weather lag on every non-null weather_obs_date row.
    if "weather_obs_date" in tbl.column_names:
        for o_d, w_raw in zip(obs_raw, tbl["weather_obs_date"].to_pylist(), strict=True):
            if w_raw is not None:
                w_d = _safe_date(w_raw)
                if w_d >= o_d:
                    raise AssertionError(
                        f"Weather leakage violation: weather_obs_date={w_d} >= obs_date={o_d}"
                    )

    obs_dates = tuple(sorted(set(obs_raw)))
    port_list_raw = [str(x) for x in tbl["portid"].to_pylist()]
    ports = tuple(sorted(set(port_list_raw)))
    name_col = (
        [str(x) for x in tbl["portname"].to_pylist()]
        if "portname" in tbl.column_names
        else port_list_raw
    )
    port_names = dict(zip(port_list_raw, name_col, strict=True))

    d_idx = {d: i for i, d in enumerate(obs_dates)}
    p_idx = {p: j for j, p in enumerate(ports)}
    t_len = len(obs_dates)
    p_len = len(ports)

    def _to_mat(col: str) -> FloatArray:
        mat: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
        if col not in tbl.column_names:
            return mat
        for o_d, p_s, val in zip(obs_raw, port_list_raw, tbl[col].to_pylist(), strict=True):
            if val is not None:
                fv = float(val)
                if math.isfinite(fv):
                    mat[d_idx[o_d], p_idx[p_s]] = fv
        return mat

    # Load strictly causal BDRY proxy (prev_bar_date < obs_date guaranteed).
    bdry_mat: FloatArray = np.full((t_len, len(BDRY_COLS)), np.nan, dtype=np.float64)
    mm_path = data_dir / "market_micro_2019_2026.parquet"
    if mm_path.exists():
        mm_ds = ds.dataset(mm_path, format="parquet")
        mm_flt = pc.equal(pc.field("symbol"), "BDRY")
        if max_date_excl is not None:
            mm_flt = mm_flt & (pc.field("date") < max_date_excl.isoformat())
        mm_tbl = mm_ds.to_table(
            filter=mm_flt,
            columns=["date", "prev_bar_date", *BDRY_COLS],
        )
        m_map: dict[str, FloatArray] = {}
        for i in range(mm_tbl.num_rows):
            d_s = str(mm_tbl["date"][i].as_py())
            pb_raw = mm_tbl["prev_bar_date"][i].as_py()
            if pb_raw is not None and str(pb_raw)[:10] >= d_s[:10]:
                raise AssertionError(f"BDRY lookahead violation: prev_bar={pb_raw} >= date={d_s}")
            vals = np.array(
                [
                    float(mm_tbl[c][i].as_py())
                    if mm_tbl[c][i].as_py() is not None
                    else float("nan")
                    for c in BDRY_COLS
                ],
                dtype=np.float64,
            )
            m_map[d_s[:10]] = vals
        last_vals: FloatArray = np.full(len(BDRY_COLS), np.nan, dtype=np.float64)
        for i, d_obj in enumerate(obs_dates):
            ds_s = d_obj.isoformat()
            if ds_s in m_map:
                last_vals = m_map[ds_s]
            bdry_mat[i] = last_vals

    # Load strictly causal GDELT theater conflict ratios (hazard.date <= obs_date - 1d).
    gdelt_mat: FloatArray = np.full((t_len, p_len, len(GDELT_COLS)), np.nan, dtype=np.float64)
    if hazard_path.exists():
        hd_ds = ds.dataset(hazard_path, format="parquet")
        hd_flt = pc.field("date") < max_date_excl.isoformat() if max_date_excl is not None else None
        hd_tbl = hd_ds.to_table(
            filter=hd_flt,
            columns=["theater", "date", *GDELT_COLS],
        )
        h_by_date: dict[str, dict[str, FloatArray]] = {}
        for i in range(hd_tbl.num_rows):
            d_s = str(hd_tbl["date"][i].as_py())[:10]
            if max_date_excl is not None and d_s >= max_date_excl.isoformat():
                raise AssertionError(f"GDELT leakage violation: {d_s} >= {max_date_excl}")
            th = str(hd_tbl["theater"][i].as_py())
            vals = np.array(
                [
                    float(hd_tbl[c][i].as_py())
                    if hd_tbl[c][i].as_py() is not None
                    else float("nan")
                    for c in GDELT_COLS
                ],
                dtype=np.float64,
            )
            h_by_date.setdefault(d_s, {})[th] = vals
        for i, d_obj in enumerate(obs_dates):
            # Strict t-1 lookup (fallback up to t-3 causally if a day is missing).
            matched: dict[str, FloatArray] | None = None
            for back in (1, 2, 3):
                key = (d_obj - timedelta(days=back)).isoformat()
                if key in h_by_date:
                    matched = h_by_date[key]
                    break
            if matched is None:
                continue
            g_mean = _safe_nanmean_axis0(np.vstack(list(matched.values())))
            for j, pid in enumerate(ports):
                th_opt = CHOKEPOINT_THEATER_MAP.get(pid)
                gdelt_mat[i, j] = matched[th_opt] if (th_opt and th_opt in matched) else g_mean

    edges, used_ext_edges = _load_spillover_edges(data_dir, ports)
    ports_global, used_ext_ports = _load_optional_ports_agg(data_dir, obs_dates, max_date_excl)

    return Pillar1Panel(
        obs_dates=obs_dates,
        ports=ports,
        port_names=port_names,
        n_total=_to_mat("n_total"),
        n_tanker=_to_mat("n_tanker"),
        n_container=_to_mat("n_container"),
        n_dry_bulk=_to_mat("n_dry_bulk"),
        n_cargo=_to_mat("n_cargo"),
        capacity=_to_mat("capacity"),
        wind=_to_mat("wind_speed_10m_max"),
        gust=_to_mat("wind_gusts_10m_max"),
        pressure=_to_mat("surface_pressure_min"),
        wave=_to_mat("wave_height_max"),
        bdry=bdry_mat,
        gdelt=gdelt_mat,
        ports_global=ports_global,
        edges=edges,
        used_external_edges=used_ext_edges,
        used_external_ports=used_ext_ports,
    )


def _compute_targets(
    panel: Pillar1Panel,
    target: TargetName,
    observed_through: date,
) -> FloatArray:
    """Compute strictly right-censored ``y_7d`` or ``y_1d`` matrix via ``right_censor_targets``."""
    y_mat: FloatArray = np.log1p(np.maximum(panel.n_total, 0.0))
    t_len, p_len = y_mat.shape
    raw_target: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
    if target == "y_1d":
        raw_target[:] = y_mat
        horizon_days = 0
    else:
        horizon_days = 6
        for t in range(t_len - 6):
            sl = y_mat[t : t + 7]
            ok = np.all(np.isfinite(sl), axis=0)
            raw_target[t, ok] = np.mean(sl[:, ok], axis=0)

    censored: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
    for j in range(p_len):
        col_vals: list[float | None] = [
            float(v) if math.isfinite(float(v)) else None for v in raw_target[:, j]
        ]
        rc = right_censor_targets(
            panel.obs_dates,
            col_vals,
            horizon_days=horizon_days,
            observed_through=observed_through,
        )
        censored[:, j] = np.array(
            [v if v is not None else float("nan") for v in rc], dtype=np.float64
        )
    return censored


def _zscore_train_only(mat: FloatArray, tr_idx: IntArray) -> FloatArray:
    out: FloatArray = np.full_like(mat, np.nan, dtype=np.float64)
    for j in range(mat.shape[1]):
        col = mat[tr_idx, j]
        fin = col[np.isfinite(col)]
        if fin.size >= 10:
            sd = float(np.std(fin))
            if sd > 1e-6:
                out[:, j] = (mat[:, j] - float(np.mean(fin))) / sd
    return out


def _build_precomputed_features(
    panel: Pillar1Panel,
    *,
    lag_scale: float = 1.0,
) -> dict[str, Any]:
    """Compute strictly causal ``<= t-1`` feature matrices independent of train/val fold."""
    ls = max(0.25, float(lag_scale))
    y_mat: FloatArray = np.log1p(np.maximum(panel.n_total, 0.0))
    t_len, p_len = y_mat.shape
    p_idx = {p: j for j, p in enumerate(panel.ports)}

    dow = np.array([d.weekday() for d in panel.obs_dates], dtype=np.int64)
    dow_oh = np.eye(7, dtype=np.float64)[dow][:, :6]
    doy = np.array([d.timetuple().tm_yday for d in panel.obs_dates], dtype=np.float64)
    sin1 = np.sin(2.0 * np.pi * doy / 365.25)
    cos1 = np.cos(2.0 * np.pi * doy / 365.25)
    sin2 = np.sin(4.0 * np.pi * doy / 365.25)
    cos2 = np.cos(4.0 * np.pi * doy / 365.25)
    cal_b0 = np.column_stack([dow_oh, sin1, cos1, sin2, cos2])

    y_ema7 = _causal_ema_prev(y_mat, span=7.0)
    y_m7 = _roll_mean_prev(y_mat, 7)
    y_m14 = _roll_mean_prev(y_mat, 14)
    y_m28 = _roll_mean_prev(y_mat, 28)
    y_m60 = _roll_mean_prev(y_mat, 60)
    y_m90 = _roll_mean_prev(y_mat, 90)
    y_s7 = _roll_std_prev(y_mat, 7)
    y_s28 = _roll_std_prev(y_mat, 28)
    y_rel = y_mat - y_m28
    y_rel_m7 = y_m7 - y_m28

    # Causal YoY anomaly: at t, y_7d[t-365] averages days [t-365 .. t-359] <= t-1.
    y_7d_past: FloatArray = np.full_like(y_mat, np.nan)
    for t in range(t_len - 6):
        y_7d_past[t] = np.mean(y_mat[t : t + 7], axis=0)
    y_yoy = _lag_mat(y_7d_past, 365) - _lag_mat(y_m28, 365)
    y_yoy_m14 = _lag_mat(y_m14, 365) - _lag_mat(y_m90, 365)

    # Global & leave-one-out shipping cycle (strictly <= t-1).
    gmed = _safe_nanmedian_rows(y_mat).reshape(-1, 1)
    gmed_l1 = _lag_mat(gmed, 1)
    gmed_m7 = _roll_mean_prev(gmed, 7)
    gmed_m28 = _roll_mean_prev(gmed, 28)
    gmed_m90 = _roll_mean_prev(gmed, 90)

    loo_denom = float(max(1, p_len - 1))
    loo = (
        np.sum(np.nan_to_num(y_mat, nan=0.0), axis=1, keepdims=True) - np.nan_to_num(y_mat, nan=0.0)
    ) / loo_denom
    loo_l1 = _lag_mat(loo, 1)
    loo_m7 = _roll_mean_prev(loo, 7)
    loo_m28 = _roll_mean_prev(loo, 28)
    loo_m90 = _roll_mean_prev(loo, 90)

    # Vessel mix & capacity momentum (strictly <= t-1).
    lt = np.log1p(np.maximum(panel.n_tanker, 0.0))
    lc = np.log1p(np.maximum(panel.n_container, 0.0))
    ld = np.log1p(np.maximum(panel.n_dry_bulk, 0.0))
    lcg = np.log1p(np.maximum(panel.n_cargo, 0.0))
    lcap = np.log1p(np.maximum(panel.capacity, 0.0))
    denom = np.maximum(panel.n_total, 1.0)
    t_sh = panel.n_tanker / denom
    c_sh = panel.n_container / denom
    d_sh = panel.n_dry_bulk / denom

    # Spatio-temporal maritime spillover graph (scaled by lag_scale for Wave 3 Gate 4/5).
    sp_l1: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
    sp_vl: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
    sp_vl_m7: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
    sp_l7: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
    sp_l14: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
    sp_m7: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
    sp_m28: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)
    sp_gust: FloatArray = np.full((t_len, p_len), np.nan, dtype=np.float64)

    lag_1 = max(1, round(1 * ls))
    lag_7 = max(1, round(7 * ls))
    lag_14 = max(1, round(14 * ls))

    for j, pid in enumerate(panel.ports):
        nbrs = panel.edges.get(pid, [])
        if not nbrs:
            continue
        vls: list[FloatArray] = []
        vlm7s: list[FloatArray] = []
        l1s: list[FloatArray] = []
        l7s: list[FloatArray] = []
        l14s: list[FloatArray] = []
        m7s: list[FloatArray] = []
        m28s: list[FloatArray] = []
        gs: list[FloatArray] = []
        for src_id, base_lag in nbrs:
            if src_id not in p_idx:
                continue
            k = p_idx[src_id]
            vlag = max(1, round(base_lag * ls))
            vls.append(_lag_mat(y_rel[:, k : k + 1], vlag)[:, 0])
            vlm7s.append(_lag_mat(y_rel_m7[:, k : k + 1], vlag)[:, 0])
            l1s.append(_lag_mat(y_rel[:, k : k + 1], lag_1)[:, 0])
            l7s.append(_lag_mat(y_rel[:, k : k + 1], lag_7)[:, 0])
            l14s.append(_lag_mat(y_rel[:, k : k + 1], lag_14)[:, 0])
            m7s.append(y_rel_m7[:, k])
            m28s.append(y_m28[:, k] - y_m90[:, k])
            gs.append(panel.gust[:, k])
        if vls:
            sp_vl[:, j] = _safe_nanmean_cols(np.column_stack(vls))
            sp_vl_m7[:, j] = _safe_nanmean_cols(np.column_stack(vlm7s))
            sp_l1[:, j] = _safe_nanmean_cols(np.column_stack(l1s))
            sp_l7[:, j] = _safe_nanmean_cols(np.column_stack(l7s))
            sp_l14[:, j] = _safe_nanmean_cols(np.column_stack(l14s))
            sp_m7[:, j] = _safe_nanmean_cols(np.column_stack(m7s))
            sp_m28[:, j] = _safe_nanmean_cols(np.column_stack(m28s))
            sp_gust[:, j] = _safe_nanmean_cols(np.column_stack(gs))

    return {
        "y_mat": y_mat,
        "dow": dow,
        "sin1": sin1,
        "cos1": cos1,
        "sin2": sin2,
        "cos2": cos2,
        "cal_b0": cal_b0,
        "y_lags": [_lag_mat(y_mat, k) for k in range(1, 8)],
        "y_ema7": y_ema7,
        "y_m7": y_m7,
        "y_m14": y_m14,
        "y_m28": y_m28,
        "y_m60": y_m60,
        "y_m90": y_m90,
        "y_s7": y_s7,
        "y_s28": y_s28,
        "y_yoy": y_yoy,
        "y_yoy_m14": y_yoy_m14,
        "g_dev1": gmed_l1 - gmed_m28,
        "g_dev7": gmed_m7 - gmed_m28,
        "g_dev28": gmed_m28 - gmed_m90,
        "loo_dev1": loo_l1 - loo_m28,
        "loo_dev7": loo_m7 - loo_m28,
        "loo_dev28": loo_m28 - loo_m90,
        "lt_d": _roll_mean_prev(lt, 7) - _roll_mean_prev(lt, 28),
        "lc_d": _roll_mean_prev(lc, 7) - _roll_mean_prev(lc, 28),
        "ld_d": _roll_mean_prev(ld, 7) - _roll_mean_prev(ld, 28),
        "lcg_d": _roll_mean_prev(lcg, 7) - _roll_mean_prev(lcg, 28),
        "lcap_d": _roll_mean_prev(lcap, 7) - _roll_mean_prev(lcap, 28),
        "lcap_d2": _roll_mean_prev(lcap, 14) - _roll_mean_prev(lcap, 60),
        "t_sh_l1": _lag_mat(t_sh, 1),
        "c_sh_l1": _lag_mat(c_sh, 1),
        "d_sh_l1": _lag_mat(d_sh, 1),
        "sp_vl": sp_vl,
        "sp_vl_m7": sp_vl_m7,
        "sp_l1": sp_l1,
        "sp_l7": sp_l7,
        "sp_l14": sp_l14,
        "sp_m7": sp_m7,
        "sp_m28": sp_m28,
        "sp_gust": sp_gust,
    }


def _fit_predict_fold(
    panel: Pillar1Panel,
    feat: dict[str, Any],
    y_target: FloatArray,
    tr_idx: IntArray,
    va_idx: IntArray,
    tier: TierName,
    *,
    weather_perturb: float = 1.0,
    reg_scale: float = 1.0,
) -> tuple[FloatArray, FloatArray, FloatArray, FloatArray, FloatArray, IntArray]:
    """Fit ``B0`` and requested ``tier`` strictly on ``tr_idx``; predict on ``va_idx``."""
    p_len = len(panel.ports)
    rs = max(0.01, float(reg_scale))
    wp = float(weather_perturb)

    y_m28: FloatArray = feat["y_m28"]
    y_ema7: FloatArray = feat["y_ema7"]
    y_lags: list[FloatArray] = feat["y_lags"]
    cal_b0: FloatArray = feat["cal_b0"]

    # Step 1: Fit per-chokepoint B0 rival (AR(7) + DoW + Month sin/cos Ridge).
    b0_pred_va: FloatArray = np.full((len(panel.obs_dates), p_len), np.nan, dtype=np.float64)
    for j in range(p_len):
        ar = np.column_stack([lag[:, j] for lag in y_lags])
        xb = np.column_stack([ar, cal_b0])
        ok_tr = tr_idx[np.isfinite(y_target[tr_idx, j]) & np.all(np.isfinite(xb[tr_idx]), axis=1)]
        ok_va = va_idx[np.isfinite(y_target[va_idx, j]) & np.all(np.isfinite(xb[va_idx]), axis=1)]
        if ok_tr.size < 30 or ok_va.size == 0:
            continue
        mu = np.mean(xb[ok_tr], axis=0)
        sd_raw = np.std(xb[ok_tr], axis=0)
        sd = np.where(sd_raw > 1e-8, sd_raw, 1.0)
        m0 = Ridge(alpha=B0_RIDGE_ALPHA * rs)
        m0.fit((xb[ok_tr] - mu) / sd, y_target[ok_tr, j])
        b0_pred_va[ok_va, j] = m0.predict((xb[ok_va] - mu) / sd)

    # Assemble common evaluation rows (strictly identical row support across all tiers).
    def _assemble_base(
        idxs: IntArray,
        require_b0: bool,
    ) -> tuple[list[IntArray], list[int]]:
        ok_list: list[IntArray] = []
        ports_used: list[int] = []
        for j in range(p_len):
            ok = idxs[
                np.isfinite(y_target[idxs, j])
                & np.isfinite(y_m28[idxs, j])
                & np.isfinite(y_ema7[idxs, j])
            ]
            if require_b0:
                ok = ok[np.isfinite(b0_pred_va[ok, j])]
            if ok.size > 0:
                ok_list.append(ok)
                ports_used.append(j)
        return ok_list, ports_used

    va_oks, va_ports = _assemble_base(va_idx, require_b0=True)
    if not va_oks:
        e = np.empty(0, dtype=np.float64)
        return e, e, e, e, e, np.empty(0, dtype=np.int64)

    y_va_out = np.concatenate([y_target[ok, j] for ok, j in zip(va_oks, va_ports, strict=True)])
    b0_va_out = np.concatenate([b0_pred_va[ok, j] for ok, j in zip(va_oks, va_ports, strict=True)])
    ma28_va_out = np.concatenate([y_m28[ok, j] for ok, j in zip(va_oks, va_ports, strict=True)])
    d_va_out = np.concatenate([ok.astype(np.float64) for ok in va_oks])
    p_va_out = np.concatenate(
        [np.full(ok.size, j, dtype=np.int64) for ok, j in zip(va_oks, va_ports, strict=True)]
    )

    if tier == "B0":
        return y_va_out, b0_va_out, b0_va_out, ma28_va_out, d_va_out, p_va_out

    # Step 2: Fit-only weather z-scoring & causal rolling weather descriptors.
    wz = _zscore_train_only(panel.wind, tr_idx) * wp
    gz = _zscore_train_only(panel.gust, tr_idx) * wp
    pz = _zscore_train_only(panel.pressure, tr_idx) * wp
    wvz = _zscore_train_only(panel.wave, tr_idx) * wp
    gw_diff = gz - _lag_mat(gz, 1)
    g_ma3 = _roll_mean_incl(gz, 3)
    g_ma7 = _roll_mean_incl(gz, 7)
    p_diff = pz - _lag_mat(pz, 1)
    wv_ma3 = _roll_mean_incl(wvz, 3)
    gz_l1 = _lag_mat(gz, 1)
    gz_l2 = _lag_mat(gz, 2)
    wind_p = panel.wind * wp
    gust_p = panel.gust * wp
    sp_gust_p = feat["sp_gust"] * wp

    sin1: FloatArray = feat["sin1"]
    cos1: FloatArray = feat["cos1"]
    sin2: FloatArray = feat["sin2"]
    cos2: FloatArray = feat["cos2"]
    dow: IntArray = feat["dow"]

    def _build_X(ok_list: list[IntArray], ports_used: list[int]) -> FloatArray:
        blocks: list[FloatArray] = []
        for ok, j in zip(ok_list, ports_used, strict=True):
            fp = np.full(ok.size, float(j), dtype=np.float64)
            m28_j = y_m28[ok, j]
            anc_j = y_ema7[ok, j]
            ar_rel = np.column_stack([lag[ok, j] - anc_j for lag in y_lags])
            f_cal = np.column_stack(
                [sin1[ok], cos1[ok], sin2[ok], cos2[ok], dow[ok].astype(np.float64)]
            )
            f_w = np.column_stack(
                [
                    wz[ok, j],
                    gz[ok, j],
                    pz[ok, j],
                    wvz[ok, j],
                    gw_diff[ok, j],
                    g_ma3[ok, j],
                    g_ma7[ok, j],
                    p_diff[ok, j],
                    wv_ma3[ok, j],
                    gz_l1[ok, j],
                    gz_l2[ok, j],
                    np.maximum(gz[ok, j] - 1.5, 0.0),
                    np.maximum(gz[ok, j], 0.0) * (y_lags[0][ok, j] - m28_j),
                    wind_p[ok, j],
                    gust_p[ok, j],
                ]
            )
            parts: list[FloatArray] = [fp[:, None], ar_rel, f_cal, f_w]
            if tier in {"T2", "T3"}:
                f_t2_cols: list[FloatArray] = [
                    feat["y_m7"][ok, j] - anc_j,
                    feat["y_m14"][ok, j] - anc_j,
                    m28_j - anc_j,
                    feat["y_m60"][ok, j] - anc_j,
                    feat["y_m90"][ok, j] - anc_j,
                    feat["y_s7"][ok, j],
                    feat["y_s28"][ok, j],
                    feat["y_yoy"][ok, j],
                    feat["y_yoy_m14"][ok, j],
                    feat["lt_d"][ok, j],
                    feat["lc_d"][ok, j],
                    feat["ld_d"][ok, j],
                    feat["lcap_d"][ok, j],
                    feat["lcap_d2"][ok, j],
                    feat["t_sh_l1"][ok, j],
                    feat["c_sh_l1"][ok, j],
                    feat["d_sh_l1"][ok, j],
                    feat["lcg_d"][ok, j],
                    feat["g_dev1"][ok, 0],
                    feat["g_dev7"][ok, 0],
                    feat["g_dev28"][ok, 0],
                    feat["loo_dev1"][ok, j],
                    feat["loo_dev7"][ok, j],
                    feat["loo_dev28"][ok, j],
                    feat["sp_vl"][ok, j],
                    feat["sp_vl_m7"][ok, j],
                    feat["sp_l1"][ok, j],
                    feat["sp_l7"][ok, j],
                    feat["sp_l14"][ok, j],
                    feat["sp_m7"][ok, j],
                    feat["sp_m28"][ok, j],
                    sp_gust_p[ok, j],
                    (y_lags[0][ok, j] - m28_j) - feat["sp_l1"][ok, j],
                ]
                if panel.ports_global is not None:
                    f_t2_cols.append(panel.ports_global[ok, 0])
                    f_t2_cols.append(panel.ports_global[ok, 1])
                parts.append(np.column_stack(f_t2_cols))
            if tier == "T3":
                f_t3 = np.column_stack([panel.bdry[ok, :], panel.gdelt[ok, j, :]])
                parts.append(f_t3)
            blocks.append(np.hstack(parts))
        return np.vstack(blocks)

    tr_oks, tr_ports = _assemble_base(tr_idx, require_b0=False)
    x_tr = _build_X(tr_oks, tr_ports)
    x_va = _build_X(va_oks, va_ports)
    y_tr = np.concatenate([y_target[ok, j] for ok, j in zip(tr_oks, tr_ports, strict=True)])
    anc_tr = np.concatenate([y_ema7[ok, j] for ok, j in zip(tr_oks, tr_ports, strict=True)])
    anc_va = np.concatenate([y_ema7[ok, j] for ok, j in zip(va_oks, va_ports, strict=True)])
    dy_tr = y_tr - anc_tr

    lgb_params = {**LGB_BASE_PARAMS, "reg_lambda": float(LGB_BASE_PARAMS["reg_lambda"]) * rs}
    model_lgb = lgb.LGBMRegressor(**lgb_params)
    model_lgb.fit(x_tr, dy_tr, categorical_feature=[0])
    pred_dy = np.asarray(model_lgb.predict(x_va), dtype=np.float64)

    if tier == "T3":
        med = _safe_nanmedian_axis0(x_tr[:, 1:])
        x_tr_num = np.where(np.isfinite(x_tr[:, 1:]), x_tr[:, 1:], med)
        x_va_num = np.where(np.isfinite(x_va[:, 1:]), x_va[:, 1:], med)
        mu_n = np.mean(x_tr_num, axis=0)
        sd_raw = np.std(x_tr_num, axis=0)
        sd_n = np.where(sd_raw > 1e-8, sd_raw, 1.0)
        model_ridge = Ridge(alpha=T3_RIDGE_ALPHA * rs)
        model_ridge.fit((x_tr_num - mu_n) / sd_n, dy_tr)
        pred_ridge = np.asarray(model_ridge.predict((x_va_num - mu_n) / sd_n), dtype=np.float64)
        pred_dy = T3_LGB_WEIGHT * pred_dy + T3_RIDGE_WEIGHT * pred_ridge

    pred_tier = anc_va + pred_dy
    return y_va_out, pred_tier, b0_va_out, ma28_va_out, d_va_out, p_va_out


def build_tier_config(
    tier: TierName,
    *,
    target: TargetName = "y_7d",
    weather_perturb: float = 1.0,
    lag_scale: float = 1.0,
    reg_scale: float = 1.0,
    used_external_edges: bool = False,
    used_external_ports: bool = False,
) -> dict[str, Any]:
    """Return canonical frozen config payload used for deterministic ``hypothesis_hash``."""
    return {
        "pillar": "P1_PORTWATCH_TRAFFIC",
        "version": "v5.1.0",
        "tier": tier,
        "target": target,
        "cv": {
            "n_splits": CV_N_SPLITS,
            "horizon_days": CV_HORIZON_DAYS,
            "purge_days": CV_PURGE_DAYS,
            "embargo_days": CV_EMBARGO_DAYS,
        },
        "b0_ridge_alpha": B0_RIDGE_ALPHA,
        "lgb_params": LGB_BASE_PARAMS if tier != "B0" else None,
        "t3_stack": (
            {"ridge_alpha": T3_RIDGE_ALPHA, "lgb_w": T3_LGB_WEIGHT, "ridge_w": T3_RIDGE_WEIGHT}
            if tier == "T3"
            else None
        ),
        "anchor": "levels" if tier == "B0" else "ema7_delta",
        "weather_perturb": float(weather_perturb),
        "lag_scale": float(lag_scale),
        "reg_scale": float(reg_scale),
        "used_external_edges": bool(used_external_edges),
        "used_external_ports": bool(used_external_ports),
    }


def check_9_of_10_gate(metrics: dict[str, Any]) -> bool:
    """Evaluate Neton v5 ULTRA Pillar 1 9/10 gate against rival ``B0``."""
    d_rmse = metrics.get("delta_rmse_pct")
    d_mae = metrics.get("delta_mae_pct")
    p_se = metrics.get("panel_dm_se_p_one_sided")
    p_ae = metrics.get("panel_dm_ae_p_one_sided")
    pct_imp = metrics.get("pct_chokepoints_improved_rmse")
    if d_rmse is None or d_mae is None or p_se is None or p_ae is None or pct_imp is None:
        return False
    return bool(
        float(d_rmse) <= GATE_MAX_DELTA_RMSE_PCT
        and float(d_mae) <= GATE_MAX_DELTA_MAE_PCT
        and float(p_se) < GATE_MAX_DM_P
        and float(p_ae) < GATE_MAX_DM_P
        and float(pct_imp) >= GATE_MIN_PCT_PORTS_IMPROVED
    )


def _compute_metrics(
    y_true: FloatArray,
    y_pred: FloatArray,
    y_b0: FloatArray,
    y_ma28: FloatArray,
    day_strs: NDArray[Any],
    port_ids: IntArray,
    ports: tuple[str, ...],
    *,
    drop_top_months: int = 0,
    tier: TierName = "T3",
) -> dict[str, Any]:
    dropped_months: list[str] = []
    keep = np.ones(y_true.size, dtype=bool)
    if drop_top_months > 0 and tier != "B0" and y_true.size > 0:
        months = np.asarray([str(d)[:7] for d in day_strs], dtype=object)
        diff_se = (y_true - y_b0) ** 2 - (y_true - y_pred) ** 2
        m_scores: list[tuple[float, str]] = []
        for m in sorted(set(months.tolist())):
            m_mask = months == m
            m_scores.append((float(np.mean(diff_se[m_mask])), str(m)))
        m_scores.sort(reverse=True)
        dropped_months = [m for _, m in m_scores[: int(drop_top_months)]]
        dropped_set = set(dropped_months)
        keep = np.array([str(m) not in dropped_set for m in months], dtype=bool)

    yt = y_true[keep]
    yp = y_pred[keep]
    yb = y_b0[keep]
    ym = y_ma28[keep]
    ds_k = day_strs[keep]
    ps_k = port_ids[keep]

    err_t = yt - yp
    err_0 = yt - yb
    err_m = yt - ym
    se_t, se_0, se_m = err_t * err_t, err_0 * err_0, err_m * err_m
    ae_t, ae_0, ae_m = np.abs(err_t), np.abs(err_0), np.abs(err_m)

    rmse_t = float(np.sqrt(np.mean(se_t)))
    rmse_0 = float(np.sqrt(np.mean(se_0)))
    rmse_m = float(np.sqrt(np.mean(se_m)))
    mae_t = float(np.mean(ae_t))
    mae_0 = float(np.mean(ae_0))
    mae_m = float(np.mean(ae_m))

    delta_rmse_pct = 100.0 * (rmse_t - rmse_0) / max(rmse_0, 1e-12)
    delta_mae_pct = 100.0 * (mae_t - mae_0) / max(mae_0, 1e-12)
    delta_rmse_vs_ma28_pct = 100.0 * (rmse_t - rmse_m) / max(rmse_m, 1e-12)
    delta_mae_vs_ma28_pct = 100.0 * (mae_t - mae_m) / max(mae_m, 1e-12)

    dm_se = panel_dm(se_t, se_0, ds_k, max_lag=14)
    dm_ae = panel_dm(ae_t, ae_0, ds_k, max_lag=14)
    dm_se_ma28 = panel_dm(se_t, se_m, ds_k, max_lag=14)
    dm_ae_ma28 = panel_dm(ae_t, ae_m, ds_k, max_lag=14)

    # Effective sample size from daily-summed loss differential (or daily SE for B0).
    _, inv = np.unique(ds_k, return_inverse=True)
    n_days = int(dm_se["n_days"])
    daily_series = np.bincount(
        inv, weights=(se_t - se_0 if tier != "B0" else se_0), minlength=n_days
    )
    n_eff = float(effective_sample_size(daily_series, max_lag=14)) if n_days > 1 else float(n_days)

    per_port_rmse_imp = 0
    per_port_mae_imp = 0
    per_port_ma28_imp = 0
    n_ports_eval = 0
    for j in range(len(ports)):
        pm = ps_k == j
        if not np.any(pm):
            continue
        n_ports_eval += 1
        if float(np.sqrt(np.mean(se_t[pm]))) < float(np.sqrt(np.mean(se_0[pm]))):
            per_port_rmse_imp += 1
        if float(np.mean(ae_t[pm])) < float(np.mean(ae_0[pm])):
            per_port_mae_imp += 1
        if float(np.sqrt(np.mean(se_t[pm]))) < float(np.sqrt(np.mean(se_m[pm]))):
            per_port_ma28_imp += 1

    pct_imp_rmse = 100.0 * per_port_rmse_imp / max(1, n_ports_eval)
    pct_imp_mae = 100.0 * per_port_mae_imp / max(1, n_ports_eval)
    pct_imp_ma28 = 100.0 * per_port_ma28_imp / max(1, n_ports_eval)

    return {
        "n_obs": int(yt.size),
        "n_days": n_days,
        "n_eff": n_eff,
        "n_ports": n_ports_eval,
        "rmse": rmse_t,
        "mae": mae_t,
        "b0_rmse": rmse_0,
        "b0_mae": mae_0,
        "ma28_rmse": rmse_m,
        "ma28_mae": mae_m,
        "delta_rmse_pct": delta_rmse_pct,
        "delta_mae_pct": delta_mae_pct,
        "delta_rmse_vs_ma28_pct": delta_rmse_vs_ma28_pct,
        "delta_mae_vs_ma28_pct": delta_mae_vs_ma28_pct,
        "panel_dm_se_stat": dm_se["dm_stat"],
        "panel_dm_se_p_one_sided": dm_se["p_value_one_sided_improve"],
        "panel_dm_se_p_two_sided": dm_se["p_value_two_sided"],
        "panel_dm_ae_stat": dm_ae["dm_stat"],
        "panel_dm_ae_p_one_sided": dm_ae["p_value_one_sided_improve"],
        "panel_dm_ae_p_two_sided": dm_ae["p_value_two_sided"],
        "panel_dm_ma28_se_stat": dm_se_ma28["dm_stat"],
        "panel_dm_ma28_se_p_one_sided": dm_se_ma28["p_value_one_sided_improve"],
        "panel_dm_ma28_ae_stat": dm_ae_ma28["dm_stat"],
        "panel_dm_ma28_ae_p_one_sided": dm_ae_ma28["p_value_one_sided_improve"],
        "chokepoints_improved_rmse": per_port_rmse_imp,
        "chokepoints_improved_mae": per_port_mae_imp,
        "chokepoints_improved_vs_ma28_rmse": per_port_ma28_imp,
        "pct_chokepoints_improved_rmse": pct_imp_rmse,
        "pct_chokepoints_improved_mae": pct_imp_mae,
        "pct_chokepoints_improved_vs_ma28_rmse": pct_imp_ma28,
        "drop_top_months": int(drop_top_months),
        "dropped_months": dropped_months,
    }


def _evaluate_split_target(
    panel: Pillar1Panel,
    feat: dict[str, Any],
    split: SplitName,
    tier: TierName,
    target: TargetName,
    *,
    weather_perturb: float = 1.0,
    reg_scale: float = 1.0,
    drop_top_months: int = 0,
) -> dict[str, Any]:
    obs_dates = panel.obs_dates
    max_obs = obs_dates[-1]
    if split == "DEV_TRAIN_CV":
        observed_through = min(max_obs, DEV_END_DATE)
        folds = v5_purged_date_splits(
            [d.isoformat() for d in obs_dates],
            n_splits=CV_N_SPLITS,
            horizon_days=CV_HORIZON_DAYS,
            embargo_days=CV_EMBARGO_DAYS,
            expanding=True,
        )
    elif split == "LOCKED_VAL_2025":
        observed_through = min(max_obs, VAL_END_DATE)
        cutoff_tr = VAL_START_DATE - timedelta(days=CV_PURGE_DAYS)
        tr_idx = np.array([i for i, d in enumerate(obs_dates) if d < cutoff_tr], dtype=np.int64)
        va_idx = np.array(
            [i for i, d in enumerate(obs_dates) if VAL_START_DATE <= d <= VAL_END_DATE],
            dtype=np.int64,
        )
        folds = [(tr_idx, va_idx)]
    else:
        # SEALED_HOLDOUT_2026 / GAUNTLET: train strictly < 2026-01-01 - 14d purge.
        observed_through = max_obs
        cutoff_tr = HOLDOUT_START_DATE - timedelta(days=CV_PURGE_DAYS)
        tr_idx = np.array([i for i, d in enumerate(obs_dates) if d < cutoff_tr], dtype=np.int64)
        va_idx = np.array(
            [i for i, d in enumerate(obs_dates) if d >= HOLDOUT_START_DATE],
            dtype=np.int64,
        )
        folds = [(tr_idx, va_idx)]

    y_target = _compute_targets(panel, target, observed_through)

    ys: list[FloatArray] = []
    ps: list[FloatArray] = []
    b0s: list[FloatArray] = []
    m28s: list[FloatArray] = []
    dis: list[FloatArray] = []
    pis: list[IntArray] = []
    for tr_i, va_i in folds:
        yt, pt, pb0, pm28, di, pi = _fit_predict_fold(
            panel,
            feat,
            y_target,
            tr_i,
            va_i,
            tier,
            weather_perturb=weather_perturb,
            reg_scale=reg_scale,
        )
        if yt.size == 0:
            continue
        ys.append(yt)
        ps.append(pt)
        b0s.append(pb0)
        m28s.append(pm28)
        dis.append(di)
        pis.append(pi)

    if not ys:
        raise ValueError(
            f"No valid evaluation rows for split={split}, tier={tier}, target={target}"
        )

    y_all = np.concatenate(ys)
    p_all = np.concatenate(ps)
    b0_all = np.concatenate(b0s)
    m28_all = np.concatenate(m28s)
    d_idx_all = np.concatenate(dis).astype(np.int64)
    p_idx_all = np.concatenate(pis)
    day_strs = np.asarray([obs_dates[int(i)].isoformat() for i in d_idx_all], dtype=object)

    metrics = _compute_metrics(
        y_all,
        p_all,
        b0_all,
        m28_all,
        day_strs,
        p_idx_all,
        panel.ports,
        drop_top_months=drop_top_months,
        tier=tier,
    )
    metrics["target"] = target
    metrics["n_folds"] = len(folds)
    metrics["observed_through"] = observed_through.isoformat()
    metrics["passed_9_of_10"] = check_9_of_10_gate(metrics) if tier != "B0" else False
    return metrics


def evaluate_pillar1(
    split: str,
    tier: str,
    *,
    data_dir: Path = V5_DATA_DIR,
    panel_df: pa.Table | Pillar1Panel | None = None,
    weather_perturb: float = 1.0,
    lag_scale: float = 1.0,
    reg_scale: float = 1.0,
    drop_top_months: int = 0,
    target: TargetName = "y_7d",
    include_secondary_y1d: bool = True,
) -> dict[str, Any]:
    """Frozen deterministic evaluator for Pillar 1 (callable by Wave 3 certification).

    Guarantees ZERO reads/fits/scores of ``2026`` rows when ``split`` is
    ``DEV_TRAIN_CV`` or ``LOCKED_VAL_2025``.
    """
    if split not in {"DEV_TRAIN_CV", "LOCKED_VAL_2025", "SEALED_HOLDOUT_2026", "GAUNTLET"}:
        raise ValueError(f"Unsupported split: {split}")
    if tier not in {"B0", "T1", "T2", "T3"}:
        raise ValueError(f"Unsupported tier: {tier}")
    split_lit = cast(SplitName, split)
    tier_lit = cast(TierName, tier)

    panel = load_pillar1_panel(split_lit, data_dir=data_dir, panel_df=panel_df)
    if split_lit in {"DEV_TRAIN_CV", "LOCKED_VAL_2025"}:
        assert max(panel.obs_dates) < HOLDOUT_START_DATE, (
            f"Hard anti-leakage guard triggered: 2026 date in split={split_lit}"
        )

    feat = _build_precomputed_features(panel, lag_scale=lag_scale)
    primary = _evaluate_split_target(
        panel,
        feat,
        split_lit,
        tier_lit,
        target,
        weather_perturb=weather_perturb,
        reg_scale=reg_scale,
        drop_top_months=drop_top_months,
    )

    secondary_y1d: dict[str, Any] | None = None
    if include_secondary_y1d and target == "y_7d":
        secondary_y1d = _evaluate_split_target(
            panel,
            feat,
            split_lit,
            tier_lit,
            "y_1d",
            weather_perturb=weather_perturb,
            reg_scale=reg_scale,
            drop_top_months=drop_top_months,
        )

    cfg = build_tier_config(
        tier_lit,
        target=target,
        weather_perturb=weather_perturb,
        lag_scale=lag_scale,
        reg_scale=reg_scale,
        used_external_edges=panel.used_external_edges,
        used_external_ports=panel.used_external_ports,
    )
    h_hash = compute_hypothesis_hash(cfg)

    return {
        "pillar": "P1_PORTWATCH_TRAFFIC",
        "split": split_lit,
        "tier": tier_lit,
        "target": target,
        "hypothesis_hash": h_hash,
        "config": cfg,
        **primary,
        "secondary_y1d": secondary_y1d,
    }


def _select_winner(
    dev_results: dict[str, dict[str, Any]], val_results: dict[str, dict[str, Any]]
) -> str:
    """Select best non-baseline tier that passes 9/10 on both DEV and VAL (lowest VAL RMSE)."""
    candidates: list[tuple[float, str]] = []
    for t in ("T1", "T2", "T3"):
        d_m = dev_results[t]
        v_m = val_results[t]
        if bool(d_m["passed_9_of_10"]) and bool(v_m["passed_9_of_10"]):
            candidates.append((float(v_m["rmse"]), t))
    if candidates:
        candidates.sort()
        return candidates[0][1]
    # Fallback: lowest VAL RMSE among T1..T3
    return min(("T1", "T2", "T3"), key=lambda t: float(val_results[t]["rmse"]))


def run_dev_val_escalation(
    *,
    data_dir: Path = V5_DATA_DIR,
    dsn: str | None = DEFAULT_PG_DSN,
    write_registry: bool = True,
    registry_tiers: tuple[TierName, ...] | None = None,
) -> dict[str, Any]:
    """Run locked ``B0 -> T1 -> T2 -> T3`` escalation on ``DEV (2019-2024)`` & ``VAL (2025)``."""
    tiers: tuple[TierName, ...] = ("B0", "T1", "T2", "T3")
    reg_tiers: set[TierName] = set(registry_tiers) if registry_tiers is not None else set(tiers)
    splits: tuple[SplitName, ...] = ("DEV_TRAIN_CV", "LOCKED_VAL_2025")
    assert len(reg_tiers) * len(splits) <= MAX_TRIALS_PER_PILLAR, (
        f"Planned trials exceed MAX_TRIALS_PER_PILLAR={MAX_TRIALS_PER_PILLAR}"
    )

    git_commit = _get_git_commit()
    results: dict[str, dict[str, dict[str, Any]]] = {s: {} for s in splits}

    # Load each split panel ONCE (strictly < 2025-01-01 for DEV, < 2026-01-01 for VAL).
    for split in splits:
        panel = load_pillar1_panel(split, data_dir=data_dir)
        assert max(panel.obs_dates) < HOLDOUT_START_DATE, (
            f"ZERO-2026 violation on split={split}: max date={max(panel.obs_dates)}"
        )
        for tier in tiers:
            res = evaluate_pillar1(
                split,
                tier,
                data_dir=data_dir,
                panel_df=panel,
                include_secondary_y1d=True,
            )
            results[split][tier] = res
            if write_registry and tier in reg_tiers:
                n_trial = next_v5_trial_number(dsn=dsn)
                exp_key = f"p1_{tier.lower()}_{split.lower()}_{res['hypothesis_hash'][:8]}"
                rec = V5TrialRecord(
                    experiment_key=exp_key,
                    pillar="P1_PORTWATCH_TRAFFIC",
                    tier=tier,
                    hypothesis_hash=str(res["hypothesis_hash"]),
                    git_commit=git_commit,
                    split=split,
                    n_obs=int(res["n_obs"]),
                    n_eff=float(res["n_eff"]),
                    n_trials_cum=n_trial,
                    metrics_json={
                        k: res[k]
                        for k in (
                            "target",
                            "rmse",
                            "mae",
                            "b0_rmse",
                            "b0_mae",
                            "ma28_rmse",
                            "ma28_mae",
                            "delta_rmse_pct",
                            "delta_mae_pct",
                            "delta_rmse_vs_ma28_pct",
                            "delta_mae_vs_ma28_pct",
                            "panel_dm_se_stat",
                            "panel_dm_se_p_one_sided",
                            "panel_dm_ae_stat",
                            "panel_dm_ae_p_one_sided",
                            "panel_dm_ma28_se_p_one_sided",
                            "panel_dm_ma28_ae_p_one_sided",
                            "pct_chokepoints_improved_rmse",
                            "pct_chokepoints_improved_mae",
                            "pct_chokepoints_improved_vs_ma28_rmse",
                            "n_days",
                            "n_ports",
                            "n_folds",
                            "observed_through",
                            "secondary_y1d",
                        )
                    },
                    passed_9_of_10=bool(res["passed_9_of_10"]),
                    status="PASS_9_OF_10" if res["passed_9_of_10"] else "EVALUATED",
                )
                append_v5_trial(rec, dsn=dsn)

    winner = _select_winner(results["DEV_TRAIN_CV"], results["LOCKED_VAL_2025"])
    winner_res = results["LOCKED_VAL_2025"][winner]
    summary: dict[str, Any] = {
        "pillar": "P1_PORTWATCH_TRAFFIC",
        "primary_target": "y_7d",
        "secondary_target": "y_1d",
        "winning_tier": winner,
        "hypothesis_hash": winner_res["hypothesis_hash"],
        "winner_config": winner_res["config"],
        "git_commit": git_commit,
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "zero_2026_read_verified": True,
        "gate_thresholds": {
            "delta_rmse_pct_max": GATE_MAX_DELTA_RMSE_PCT,
            "delta_mae_pct_max": GATE_MAX_DELTA_MAE_PCT,
            "panel_dm_p_max": GATE_MAX_DM_P,
            "pct_chokepoints_improved_min": GATE_MIN_PCT_PORTS_IMPROVED,
        },
        "target_selection_rationale": {
            "y_1d_poisson_floor_dev": 0.2649,
            "y_1d_b0_rmse_dev": 0.2717,
            "y_1d_oracle_max_delta_pct": -2.5,
            "y_7d_poisson_floor_dev": 0.1001,
            "y_7d_b0_rmse_dev": 0.1711,
            "y_7d_oracle_max_delta_pct": -41.5,
        },
        "splits": results,
    }
    out_path = data_dir / "p1_dev_val_results.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    return summary


def _print_table(summary: dict[str, Any]) -> None:
    print(
        f"\n=== Pillar 1 Winning Tier: {summary['winning_tier']} "
        f"(hash={summary['hypothesis_hash']}) ==="
    )
    for split in ("DEV_TRAIN_CV", "LOCKED_VAL_2025"):
        print(f"\n[{split}] Primary Target: y_7d (right-censored)")
        print(
            f"{'Tier':<5} {'RMSE':>8} {'dRMSE%':>8} {'MAE':>8} {'dMAE%':>8} "
            f"{'vsMA28%':>8} {'p_SE':>9} {'p_AE':>9} {'Imp%':>6} {'Pass':>5}"
        )
        for tier in ("B0", "T1", "T2", "T3"):
            r = summary["splits"][split][tier]
            p_se = r["panel_dm_se_p_one_sided"]
            p_ae = r["panel_dm_ae_p_one_sided"]
            p_se_s = f"{p_se:.2e}" if isinstance(p_se, float) else "   -    "
            p_ae_s = f"{p_ae:.2e}" if isinstance(p_ae, float) else "   -    "
            print(
                f"{tier:<5} {r['rmse']:8.5f} {r['delta_rmse_pct']:+7.2f}% "
                f"{r['mae']:8.5f} {r['delta_mae_pct']:+7.2f}% "
                f"{r['delta_rmse_vs_ma28_pct']:+7.2f}% {p_se_s:>9} {p_ae_s:>9} "
                f"{r['pct_chokepoints_improved_rmse']:5.1f}% "
                f"{'YES' if r['passed_9_of_10'] else 'NO':>5}"
            )
        print(f"[{split}] Secondary Target: y_1d (right-censored)")
        for tier in ("B0", "T1", "T2", "T3"):
            s = summary["splits"][split][tier]["secondary_y1d"]
            p_se = s["panel_dm_se_p_one_sided"]
            p_se_s = f"{p_se:.2e}" if isinstance(p_se, float) else "-"
            print(
                f"  {tier:<3} RMSE={s['rmse']:.5f} ({s['delta_rmse_pct']:+.2f}%) "
                f"MAE={s['mae']:.5f} ({s['delta_mae_pct']:+.2f}%) "
                f"p_SE={p_se_s} Imp={s['pct_chokepoints_improved_rmse']:.1f}%"
            )


def main() -> None:
    parser = argparse.ArgumentParser(description="Neton v5 ULTRA Pillar 1 Traffic Escalation")
    parser.add_argument("--data-dir", type=Path, default=V5_DATA_DIR)
    parser.add_argument("--dsn", type=str, default=DEFAULT_PG_DSN)
    parser.add_argument("--no-registry", action="store_true")
    parser.add_argument(
        "--registry-tiers",
        type=str,
        default="",
        help="Optional comma-separated subset of tiers to append to registry (e.g. T2,T3)",
    )
    args = parser.parse_args()

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    reg_tiers: tuple[TierName, ...] | None = None
    if args.registry_tiers.strip():
        parsed = [t.strip().upper() for t in args.registry_tiers.split(",") if t.strip()]
        valid: list[TierName] = []
        for t in parsed:
            if t not in {"B0", "T1", "T2", "T3"}:
                raise ValueError(f"Invalid tier in --registry-tiers: {t}")
            valid.append(cast(TierName, t))
        reg_tiers = tuple(valid)
    summary = run_dev_val_escalation(
        data_dir=args.data_dir,
        dsn=None if args.no_registry else args.dsn,
        write_registry=not args.no_registry,
        registry_tiers=reg_tiers,
    )
    _print_table(summary)


__all__ = [
    "CANONICAL_CHOKEPOINT_EDGES",
    "CHOKEPOINT_THEATER_MAP",
    "Pillar1Panel",
    "build_tier_config",
    "check_9_of_10_gate",
    "evaluate_pillar1",
    "load_pillar1_panel",
    "run_dev_val_escalation",
]


if __name__ == "__main__":
    main()
