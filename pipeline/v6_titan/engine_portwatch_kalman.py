"""Engine C: Mixed-Frequency State-Space Kalman Filter for IMF PortWatch (Neton v6 TITAN).

Implements the pre-registered escalation ladder over all 28 global chokepoints:
  - B0: Per-chokepoint Ridge (alpha=10.0) on last 7 published daily lags
        (obs_date <= last_pub_obs_date_at_t) + DoW/Month harmonics + pub_age.
  - T1: Univariate mixed-frequency local-level state-space Kalman filter
        (exact Tuesday batch release assimilation every Wednesday) with
        calendar-aligned seasonal baseline & strictly transitory t-1 weather
        in the observation equation (storms do NOT permanently drift the level).
  - T2: T1 + 19 strategic ports (entity_kind == "port", portcalls) & cross-chokepoint
        spatio-temporal spillover coupling via portwatch_spillover_edges.json +
        cross-sectional leave-one-out / median deviations + vessel-class mix shifts +
        fixed-offset MA/EMA anchoring inside a scale-invariant pooled residual Ridge.
  - T3: T2 + Adaptive robust Huber/Student-t innovation scaling (block-level sustained
        break Q_t inflation when weekly release |mean_nu| > 1.2, plus step-level
        Q_t inflation when |nu_t| > 2.5) + daily t-1 shipping/GDELT/FIRMS proxies
        inside a strongly regularized pooled Ridge + shallow LightGBM residual head.

Zero 2025-2026 sealed-test leakage: whenever split not in
{"SEALED_TEST_2025_2026", "STITCHED_OOF_2010_2026"}, PyArrow pushdown filters out
all obs_date >= 2025-01-01 AND assert_no_sealed_access(...) is invoked.
"""

from __future__ import annotations

import argparse
import bisect
import json
import math
from dataclasses import dataclass
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import lightgbm as lgb
import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray
from sklearn.linear_model import Ridge
from sklearn.preprocessing import StandardScaler

from pipeline.v6_titan.contracts import (
    PW_DEV_END_DATE,
    PW_DEV_START_DATE,
    PW_SEALED_END_DATE,
    PW_SEALED_START_DATE,
    PW_VAL_END_DATE,
    PW_VAL_START_DATE,
    SEALED_START_DATE,
    V6_DATA_DIR,
    assert_no_sealed_access,
    compute_hypothesis_hash,
    portwatch_last_published_obs_date,
    purged_date_splits,
)
from pipeline.v6_titan.metrics import panel_dm

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.int64]

PW_PARQUET_PATH = V6_DATA_DIR / "portwatch_unified_mf.parquet"
SPILLOVER_EDGES_PATH = Path("data/v5_ultra/portwatch_spillover_edges.json")
RESULTS_JSON_PATH = V6_DATA_DIR / "engine_c_dev_val_results.json"

ENGINE_NAME = "ENGINE_C_PORTWATCH_KF"
HORIZON_DAYS = 7
N_CV_SPLITS = 5
EMBARGO_DAYS = 20

# Gate thresholds (checked on BOTH PW_DEV and PW_VAL)
GATE_DELTA_RMSE_PCT = -10.0
GATE_DELTA_MAE_PCT = -10.0
GATE_DM_PVAL = 0.01
GATE_PCT_ENTITIES_IMPROVED = 65.0

WEATHER_COLS = (
    "wind_speed_10m_max",
    "wind_gusts_10m_max",
    "surface_pressure_min",
    "wave_height_max",
)

PROXY_COLS = (
    "proxy_bdry_ret1d",
    "proxy_bdry_ret5d",
    "proxy_bdry_vol_shock",
    "proxy_tanker_ret1d",
    "proxy_tanker_ret5d",
    "proxy_container_ret1d",
    "proxy_bulk_ret1d",
    "proxy_shipping_composite_ret1d",
    "shock_global_cnt_7d",
    "shock_local_cnt_7d",
    "shock_global_sev_7d",
    "gdelt_conflict_lag1",
)

# Name aliasing for spillover JSON mismatches vs PortWatch entity names
_NAME_ALIASES: dict[str, str] = {
    "Strait of Gibraltar": "Gibraltar Strait",
}


@dataclass(frozen=True)
class PortWatchPanel:
    """Dense (E, T) numpy representation of PortWatch chokepoints and strategic ports."""

    dates: list[date]
    date_iso: list[str]
    date_to_idx: dict[date, int]
    dow: IntArray
    month: IntArray
    doy: IntArray
    last_pub_idx: IntArray
    pub_age_days: IntArray
    chokepoint_ids: list[str]
    port_ids: list[str]
    entity_ids: list[str]
    entity_names: dict[str, str]
    entity_kinds: dict[str, str]
    entity_theaters: dict[str, str]
    id_to_row: dict[str, int]
    log1p_vol: FloatArray  # (E, T)
    volume_count: FloatArray  # (E, T)
    tanker_count: FloatArray  # (E, T)
    container_count: FloatArray  # (E, T)
    dry_bulk_count: FloatArray  # (E, T)
    capacity_total: FloatArray  # (E, T)
    weather: FloatArray  # (E, T, 4) strictly t-1
    proxies: FloatArray  # (E, T, 12) strictly t-1
    n_chokepoint_rows_loaded: int
    n_port_rows_loaded: int


@dataclass(frozen=True)
class SpilloverLink:
    """Directed maritime spillover link resolved to panel row indices."""

    neighbor_row: int
    neighbor_id: str
    neighbor_kind: str
    lag_days: int
    is_upstream: bool
    corridor_role: str


@dataclass(frozen=True)
class KalmanRunResult:
    """Outputs of a strictly causal Tuesday-batched mixed-frequency Kalman run."""

    kf_pred_7d: FloatArray  # (T,) forecast of mean_{h=0..6} log1p_volume(t+h)
    kf_level: FloatArray  # (T,) filtered deseasonalized level at last_pub(t)
    kf_slope: FloatArray  # (T,) filtered slope at last_pub(t)
    kf_std: FloatArray  # (T,) predictive std of 7d mean forecast
    kf_last_innov: FloatArray  # (T,) last normalized innovation nu
    kf_max_abs_innov_7d: FloatArray  # (T,) max |nu| in latest 7-day release block
    kf_q_scale_mean_7d: FloatArray  # (T,) mean robust Q scale in latest release block
    filtered_series: FloatArray  # (T,) level at each obs_date (strictly causal)
    n_updates: int
    n_robust_triggers: int


def _safe_nanmean(mat: FloatArray, *, axis: int = 0) -> FloatArray:
    """NaN-safe mean that returns NaN for all-NaN slices without emitting RuntimeWarning."""
    fin = np.isfinite(mat)
    cnt = np.sum(fin, axis=axis)
    total = np.sum(np.where(fin, mat, 0.0), axis=axis)
    out = np.full(cnt.shape, np.nan, dtype=np.float64)
    np.divide(total, cnt, out=out, where=cnt > 0)
    return out


def _safe_nanmedian(mat: FloatArray) -> FloatArray:
    """Column-wise NaN-safe median without emitting RuntimeWarning on all-NaN columns."""
    out = np.full(mat.shape[1], np.nan, dtype=np.float64)
    for t in range(mat.shape[1]):
        col = mat[:, t]
        ok = np.isfinite(col)
        if np.any(ok):
            out[t] = float(np.median(col[ok]))
    return out


def _seasonal_design(dow: IntArray, doy: IntArray) -> FloatArray:
    """Calendar-aligned design matrix: intercept + DoW harmonics + annual harmonics."""
    w_d = 2.0 * math.pi * dow.astype(np.float64) / 7.0
    w_y = 2.0 * math.pi * doy.astype(np.float64) / 365.25
    ones = np.ones((dow.size, 1), dtype=np.float64)
    cols = [
        ones,
        np.sin(w_d)[:, None],
        np.cos(w_d)[:, None],
        np.sin(2.0 * w_d)[:, None],
        np.cos(2.0 * w_d)[:, None],
        np.sin(3.0 * w_d)[:, None],
        np.cos(3.0 * w_d)[:, None],
        np.sin(w_y)[:, None],
        np.cos(w_y)[:, None],
        np.sin(2.0 * w_y)[:, None],
        np.cos(2.0 * w_y)[:, None],
    ]
    return np.hstack(cols)


def _fit_seasonal_baseline(
    y: FloatArray,
    dow: IntArray,
    doy: IntArray,
    train_mask: NDArray[np.bool_],
) -> tuple[FloatArray, FloatArray]:
    """Fit DoW + annual seasonal curve strictly on training mask; return (s_daily, s_7d_mean)."""
    x_all = _seasonal_design(dow, doy)
    valid = train_mask & np.isfinite(y)
    if int(np.sum(valid)) < 30:
        mu = float(np.mean(y[valid])) if np.any(valid) else 0.0
        s = np.full(y.size, mu, dtype=np.float64)
        return s, s.copy()

    mu = float(np.mean(y[valid]))
    reg = Ridge(alpha=20.0, fit_intercept=False)
    reg.fit(x_all[valid, 1:], y[valid] - mu)
    s_daily = mu + x_all[:, 1:] @ reg.coef_

    t_len = s_daily.size
    csum = np.concatenate(([0.0], np.cumsum(s_daily)))
    s_7d = np.empty(t_len, dtype=np.float64)
    for t in range(t_len):
        end = min(t_len, t + HORIZON_DAYS)
        s_7d[t] = (csum[end] - csum[t]) / float(end - t)
    return s_daily, s_7d


def _standardize_weather(
    weather: FloatArray,
    train_mask: NDArray[np.bool_],
) -> FloatArray:
    """Strictly causal weather standardization fit on training window only."""
    t_len, n_w = weather.shape
    out = np.zeros((t_len, n_w), dtype=np.float64)
    for j in range(n_w):
        col = weather[:, j]
        tr = col[train_mask & np.isfinite(col)]
        if tr.size < 20:
            continue
        mu = float(np.median(tr))
        sd = float(np.std(tr))
        if sd <= 1e-8:
            continue
        filled = np.where(np.isfinite(col), col, mu)
        z = (filled - mu) / sd
        # Convert surface pressure to pressure DROP (lower pressure = stormier)
        if WEATHER_COLS[j] == "surface_pressure_min":
            z = -z
        out[:, j] = np.clip(z, -5.0, 5.0)
    return out


def _fit_weather_obs_beta(
    z_deseas: FloatArray,
    w_std: FloatArray,
    train_mask: NDArray[np.bool_],
) -> FloatArray:
    """Estimate transitory t-1 weather effect in the OBSERVATION equation strictly on train.

    Unlike a state-equation shock (which would permanently integrate storms into the
    random-walk level), an observation-equation shock adjusts each daily reading for
    temporary bad weather before updating the underlying latent traffic level.
    """
    n_w = w_std.shape[1]
    valid = train_mask & np.isfinite(z_deseas)
    if int(np.sum(valid)) < 40:
        return np.zeros(n_w, dtype=np.float64)
    reg = Ridge(alpha=500.0, fit_intercept=False)
    reg.fit(w_std[valid], z_deseas[valid])
    return np.clip(np.asarray(reg.coef_, dtype=np.float64), -0.15, 0.15)


def _estimate_obs_var(
    z_deseas: FloatArray,
    train_mask: NDArray[np.bool_],
) -> float:
    """Robust observation variance R estimate from training deseasonalized differences."""
    z = z_deseas[train_mask & np.isfinite(z_deseas)]
    if z.size < 30:
        return 0.05
    d1 = np.diff(z)
    mad = float(np.median(np.abs(d1 - np.median(d1))) * 1.4826)
    return float(np.clip(0.5 * mad * mad, 0.01, 0.50))


def run_kalman_filter_for_entity(
    y_obs: FloatArray,
    seasonal_daily: FloatArray,
    weather_std: FloatArray,
    last_pub_idx: IntArray,
    *,
    weather_beta: FloatArray | None = None,
    q_level: float | None = None,
    q_slope: float = 0.0,
    r_obs: float = 0.05,
    q_to_r_ratio: float = 0.005,
    phi_slope: float = 0.0,
    robust: bool = False,
    huber_c: float = 2.5,
    block_nu_threshold: float = 1.2,
    block_q_gain: float = 4.0,
    max_q_scale: float = 25.0,
    horizon_days: int = HORIZON_DAYS,
    weather_forecast_decay: float = 0.25,
) -> KalmanRunResult:
    """Strictly causal Tuesday-batched mixed-frequency Kalman filter for one entity.

    State-space formulation:
        x_t = F x_{t-1} + eta_t,    eta_t ~ N(0, q_scale_t * Q)
        y_t = H x_t + s_e(t) + b_wx^T w_{t-1} + eps_t,  eps_t ~ N(0, R)

    For every calendar day ``t``, the filter ONLY reads ``y_obs[d]`` for
    ``d <= last_pub_idx[t]`` (exact publication age 2..8 days). Whenever
    ``last_pub_idx[t]`` advances (every Wednesday), the newly published 7-day block
    is assimilated sequentially via exact Joseph-form Kalman updates.

    When ``robust=True``, two complementary adaptive Q_t inflation mechanisms run:
      1. Block-level sustained structural-break detection: if the newly released block
         has ``|mean(nu_block)| > block_nu_threshold``, inflate ``Q_t`` for the block by
         ``1 + block_q_gain * (|mean_nu| - block_nu_threshold)^2`` (capped at ``max_q_scale``).
      2. Step-level Huber/Student-t innovation scaling: whenever an individual normalized
         innovation satisfies ``|nu_d| > huber_c``, inflate ``Q_d`` by
         ``1 + (|nu_d| - huber_c)^2`` (capped at ``max_q_scale``).

    Forecasting ``mean_{h=0..horizon_days-1} log1p_volume(t + h)`` propagates strictly
    from ``last_pub_idx[t]`` without touching any future observation or future weather.
    """
    t_len = int(y_obs.size)
    if t_len == 0:
        e = np.empty(0, dtype=np.float64)
        return KalmanRunResult(e, e, e, e, e, e, e, e, 0, 0)

    beta = (
        np.zeros(weather_std.shape[1], dtype=np.float64)
        if weather_beta is None
        else np.asarray(weather_beta, dtype=np.float64)
    )
    r_val = float(max(r_obs, 1e-6))
    q_lvl = float(q_to_r_ratio * r_val) if q_level is None else float(max(q_level, 1e-8))
    f_mat = np.array([[1.0, phi_slope], [0.0, phi_slope]], dtype=np.float64)
    h_vec = np.array([1.0, 0.0], dtype=np.float64)
    q_base = np.array([[q_lvl, 0.0], [0.0, max(0.0, float(q_slope))]], dtype=np.float64)
    eye2 = np.eye(2, dtype=np.float64)

    x_state = np.array([0.0, 0.0], dtype=np.float64)
    p_mat = np.array([[r_val, 0.0], [0.0, 0.01 * r_val]], dtype=np.float64)
    cursor = -1

    kf_pred_7d = np.full(t_len, np.nan, dtype=np.float64)
    kf_level = np.zeros(t_len, dtype=np.float64)
    kf_slope = np.zeros(t_len, dtype=np.float64)
    kf_std = np.zeros(t_len, dtype=np.float64)
    kf_last_innov = np.zeros(t_len, dtype=np.float64)
    kf_max_abs_innov_7d = np.zeros(t_len, dtype=np.float64)
    kf_q_scale_mean_7d = np.ones(t_len, dtype=np.float64)
    filtered_series = np.full(t_len, np.nan, dtype=np.float64)

    last_nu = 0.0
    last_max_abs_nu = 0.0
    last_q_scale_mean = 1.0
    n_updates = 0
    n_robust_triggers = 0

    for t in range(t_len):
        lp = int(last_pub_idx[t])
        if lp >= 0 and lp > cursor:
            block_end = min(lp + 1, t_len)
            block_q_scale = 1.0
            if robust:
                nus_blk: list[float] = []
                denom_blk = math.sqrt(max(float(p_mat[0, 0]) + 7.0 * q_lvl + r_val, 1e-12))
                for d in range(cursor + 1, block_end):
                    y_d = float(y_obs[d])
                    if math.isfinite(y_d):
                        wx_obs = float(np.dot(beta, weather_std[d]))
                        z_adj = y_d - float(seasonal_daily[d]) - wx_obs
                        nus_blk.append((z_adj - float(x_state[0])) / denom_blk)
                if len(nus_blk) >= 3:
                    mn = abs(float(np.mean(nus_blk)))
                    if mn > block_nu_threshold:
                        block_q_scale = float(
                            min(max_q_scale, 1.0 + block_q_gain * ((mn - block_nu_threshold) ** 2))
                        )
                        n_robust_triggers += 1

            batch_abs_nu: list[float] = []
            batch_q_scales: list[float] = []
            for d in range(cursor + 1, block_end):
                q_d = block_q_scale * q_base
                x_pred = f_mat @ x_state
                p_pred = f_mat @ p_mat @ f_mat.T + q_d

                y_d = float(y_obs[d])
                if math.isfinite(y_d):
                    # Transitory weather enters the observation equation ONLY
                    wx_obs = float(np.dot(beta, weather_std[d]))
                    z_adj = y_d - float(seasonal_daily[d]) - wx_obs
                    innov = z_adj - float(x_pred[0])
                    s_var = float(p_pred[0, 0]) + r_val
                    nu = innov / math.sqrt(max(s_var, 1e-12))
                    q_scale_step = block_q_scale
                    if robust and abs(nu) > huber_c:
                        excess = abs(nu) - huber_c
                        q_step = 1.0 + excess * excess
                        q_scale_step = float(min(max_q_scale, max(block_q_scale, q_step)))
                        p_pred = f_mat @ p_mat @ f_mat.T + q_scale_step * q_base
                        s_var = float(p_pred[0, 0]) + r_val
                        n_robust_triggers += 1

                    # Exact Kalman gain + Joseph-form covariance update
                    k_gain = p_pred[:, 0] / max(s_var, 1e-12)
                    x_state = x_pred + k_gain * innov
                    ikh = eye2 - np.outer(k_gain, h_vec)
                    p_mat = ikh @ p_pred @ ikh.T + np.outer(k_gain, k_gain) * r_val
                    last_nu = float(nu)
                    batch_abs_nu.append(abs(float(nu)))
                    batch_q_scales.append(q_scale_step)
                    n_updates += 1
                else:
                    x_state = x_pred
                    p_mat = p_pred

                filtered_series[d] = float(x_state[0])

            cursor = block_end - 1
            if batch_abs_nu:
                last_max_abs_nu = float(max(batch_abs_nu))
                last_q_scale_mean = float(np.mean(batch_q_scales))

        kf_level[t] = float(x_state[0])
        kf_slope[t] = float(x_state[1])
        kf_last_innov[t] = last_nu
        kf_max_abs_innov_7d[t] = last_max_abs_nu
        kf_q_scale_mean_7d[t] = last_q_scale_mean

        # Propagate strictly causally from cursor to t + horizon_days - 1
        x_fwd = x_state.copy()
        p_fwd = p_mat.copy()
        start_d = cursor + 1 if cursor >= 0 else 0
        end_d = min(t_len, t + horizon_days)
        wx_t = float(np.dot(beta, weather_std[t]))
        pred_vals: list[float] = []
        var_sum = 0.0
        n_h = 0
        for d in range(start_d, end_d):
            x_fwd = f_mat @ x_fwd
            p_fwd = f_mat @ p_fwd @ f_mat.T + q_base
            if d >= t:
                wx_h = wx_t * (weather_forecast_decay ** float(d - t))
                pred_vals.append(float(x_fwd[0] + seasonal_daily[d] + wx_h))
                var_sum += float(p_fwd[0, 0]) + r_val
                n_h += 1

        if pred_vals:
            kf_pred_7d[t] = max(0.0, float(np.mean(pred_vals)))
            kf_std[t] = math.sqrt(max(var_sum / float(max(1, n_h) ** 2), 1e-12))
        else:
            kf_pred_7d[t] = max(0.0, float(x_state[0] + seasonal_daily[t] + wx_t))
            kf_std[t] = math.sqrt(max(float(p_mat[0, 0]) + r_val, 1e-12))

    return KalmanRunResult(
        kf_pred_7d=kf_pred_7d,
        kf_level=kf_level,
        kf_slope=kf_slope,
        kf_std=kf_std,
        kf_last_innov=kf_last_innov,
        kf_max_abs_innov_7d=kf_max_abs_innov_7d,
        kf_q_scale_mean_7d=kf_q_scale_mean_7d,
        filtered_series=filtered_series,
        n_updates=n_updates,
        n_robust_triggers=n_robust_triggers,
    )


@dataclass(frozen=True)
class IMMKalmanRunResult:
    """Outputs of a two-state IMM mixed-frequency Tuesday-batched Kalman filter."""

    kf_pred_7d: FloatArray  # (T,) MMSE forecast p_calm*y0 + p_disr*y1
    kf_level: FloatArray  # (T,) MMSE deseasonalized level at last_pub(t)
    kf_std: FloatArray  # (T,) predictive std combining both modes + spread
    p_calm: FloatArray  # (T,) posterior probability of calm mode
    p_disr: FloatArray  # (T,) posterior probability of disrupted mode
    n_updates: int
    n_blocks: int
    mean_p_disr: float


def run_imm_kalman_filter_for_entity(
    y_obs: FloatArray,
    seasonal_daily: FloatArray,
    weather_std: FloatArray,
    last_pub_idx: IntArray,
    *,
    weather_beta: FloatArray | None = None,
    r_obs: float = 0.05,
    q_to_r_ratio: float = 0.004,
    q_disr_mult: float = 16.0,
    p_stay_calm: float = 0.98,
    p_stay_disr: float = 0.90,
    horizon_days: int = HORIZON_DAYS,
    weather_forecast_decay: float = 0.25,
) -> IMMKalmanRunResult:
    """Two-state Interacting Multiple Model (IMM) mixed-frequency Kalman filter.

    Strictly causal Tuesday batch assimilation (``obs_date <= last_pub_idx[t]``):
      - Model 0 (Calm/Persistent): ``Q_calm = q_to_r_ratio * R``.
      - Model 1 (Disrupted/Closure): ``Q_disr = q_disr_mult * Q_calm``.

    Fixed structural Markov transition matrix (NOT tuned on 2024):
        Pi = [[p_stay_calm, 1 - p_stay_calm],
              [1 - p_stay_disr, p_stay_disr]]

    On each Wednesday Tuesday-release batch, applies Blom & Bar-Shalom (1988)
    mixing, runs exact mode-conditioned Kalman updates across the 7 newly
    published daily observations (with transitory ``t-1`` weather in the
    observation equation), updates mode probabilities via exact Gaussian
    predictive log-likelihood, and emits the MMSE weighted forecast.
    """
    t_len = int(y_obs.size)
    if t_len == 0:
        e = np.empty(0, dtype=np.float64)
        return IMMKalmanRunResult(e, e, e, e, e, 0, 0, 0.0)

    beta = (
        np.zeros(weather_std.shape[1], dtype=np.float64)
        if weather_beta is None
        else np.asarray(weather_beta, dtype=np.float64)
    )
    r_val = float(max(r_obs, 1e-6))
    q_modes = (
        float(q_to_r_ratio * r_val),
        float(q_disr_mult * q_to_r_ratio * r_val),
    )
    pi_mat = np.array(
        [
            [float(p_stay_calm), 1.0 - float(p_stay_calm)],
            [1.0 - float(p_stay_disr), float(p_stay_disr)],
        ],
        dtype=np.float64,
    )

    x_m = np.array([0.0, 0.0], dtype=np.float64)
    p_m = np.array([r_val, r_val], dtype=np.float64)
    mu = np.array([0.95, 0.05], dtype=np.float64)
    cursor = -1

    kf_pred_7d = np.full(t_len, np.nan, dtype=np.float64)
    kf_level = np.zeros(t_len, dtype=np.float64)
    kf_std = np.zeros(t_len, dtype=np.float64)
    p_calm_tr = np.full(t_len, float(mu[0]), dtype=np.float64)
    p_disr_tr = np.full(t_len, float(mu[1]), dtype=np.float64)
    n_updates = 0
    n_blocks = 0
    log_2pi = math.log(2.0 * math.pi)

    for t in range(t_len):
        lp = int(last_pub_idx[t])
        if lp >= 0 and lp > cursor:
            block_end = min(lp + 1, t_len)
            # 1. Predicted mode probabilities & mixing weights
            c_mix = np.array(
                [
                    pi_mat[0, 0] * mu[0] + pi_mat[1, 0] * mu[1],
                    pi_mat[0, 1] * mu[0] + pi_mat[1, 1] * mu[1],
                ],
                dtype=np.float64,
            )
            c_mix = np.maximum(c_mix, 1e-12)
            # 2. Gaussian moment-matched mixed initial state/variance for each mode
            x0 = np.empty(2, dtype=np.float64)
            p0 = np.empty(2, dtype=np.float64)
            for j in range(2):
                w0 = (pi_mat[0, j] * mu[0]) / c_mix[j]
                w1 = (pi_mat[1, j] * mu[1]) / c_mix[j]
                xj = w0 * x_m[0] + w1 * x_m[1]
                pj = w0 * (p_m[0] + (x_m[0] - xj) ** 2) + w1 * (p_m[1] + (x_m[1] - xj) ** 2)
                x0[j] = xj
                p0[j] = max(pj, 1e-10)

            # 3. Mode-conditioned filtering + exact predictive Gaussian log-likelihood
            log_lik = np.zeros(2, dtype=np.float64)
            x_new = x0.copy()
            p_new = p0.copy()
            any_obs = False
            for d in range(cursor + 1, block_end):
                y_d = float(y_obs[d])
                is_fin = math.isfinite(y_d)
                wx_obs = float(np.dot(beta, weather_std[d])) if is_fin else 0.0
                z_adj = (y_d - float(seasonal_daily[d]) - wx_obs) if is_fin else 0.0
                for j in range(2):
                    p_pred = p_new[j] + q_modes[j]
                    if is_fin:
                        innov = z_adj - x_new[j]
                        s_var = max(p_pred + r_val, 1e-12)
                        log_lik[j] += -0.5 * (log_2pi + math.log(s_var) + (innov * innov) / s_var)
                        k_gain = p_pred / s_var
                        x_new[j] = x_new[j] + k_gain * innov
                        p_new[j] = max((1.0 - k_gain) * p_pred, 1e-10)
                    else:
                        p_new[j] = p_pred
                if is_fin:
                    any_obs = True
                    n_updates += 1

            x_m = x_new
            p_m = p_new
            # 4. Bayesian mode probability update (log-sum-exp stabilized, floored at 1e-4)
            if any_obs:
                log_post = np.log(c_mix) + log_lik
                log_post -= float(np.max(log_post))
                post = np.exp(log_post)
                post = post / max(float(np.sum(post)), 1e-12)
                mu = np.clip(post, 1e-4, 1.0 - 1e-4)
                mu = mu / float(np.sum(mu))
            else:
                mu = c_mix / float(np.sum(c_mix))
            cursor = block_end - 1
            n_blocks += 1

        # 5. MMSE combined forecast across horizon [t, t + horizon_days - 1]
        x_imm = float(mu[0] * x_m[0] + mu[1] * x_m[1])
        kf_level[t] = x_imm
        p_calm_tr[t] = float(mu[0])
        p_disr_tr[t] = float(mu[1])

        end_d = min(t_len, t + horizon_days)
        wx_t = float(np.dot(beta, weather_std[t]))
        pred_vals: list[float] = []
        for d in range(t, end_d):
            wx_h = wx_t * (weather_forecast_decay ** float(d - t))
            pred_vals.append(float(x_imm + seasonal_daily[d] + wx_h))
        if pred_vals:
            kf_pred_7d[t] = max(0.0, float(np.mean(pred_vals)))
        else:
            kf_pred_7d[t] = max(0.0, float(x_imm + seasonal_daily[t] + wx_t))

        steps_ahead = max(1, (t - cursor) + horizon_days // 2)
        v_m = np.array(
            [p_m[0] + steps_ahead * q_modes[0] + r_val, p_m[1] + steps_ahead * q_modes[1] + r_val],
            dtype=np.float64,
        )
        spread = mu[0] * (x_m[0] - x_imm) ** 2 + mu[1] * (x_m[1] - x_imm) ** 2
        kf_std[t] = math.sqrt(max(float(mu[0] * v_m[0] + mu[1] * v_m[1] + spread), 1e-12))

    return IMMKalmanRunResult(
        kf_pred_7d=kf_pred_7d,
        kf_level=kf_level,
        kf_std=kf_std,
        p_calm=p_calm_tr,
        p_disr=p_disr_tr,
        n_updates=n_updates,
        n_blocks=n_blocks,
        mean_p_disr=float(np.mean(p_disr_tr)),
    )


def _load_portwatch_panel(
    *,
    split: str,
    parquet_path: Path = PW_PARQUET_PATH,
) -> PortWatchPanel:
    """Load unified PortWatch parquet with fail-closed sealed-test pushdown filter."""
    cols = [
        "obs_date",
        "entity_kind",
        "entity_id",
        "entity_name",
        "entity_theater",
        "volume_count",
        "tanker_count",
        "container_count",
        "dry_bulk_count",
        "capacity_total",
        "log1p_volume",
        *WEATHER_COLS,
        *PROXY_COLS,
    ]
    if split in ("SEALED_TEST_2025_2026", "STITCHED_OOF_2010_2026"):
        table = pq.read_table(parquet_path, columns=cols)
    else:
        table = pq.read_table(
            parquet_path,
            columns=cols,
            filters=[("obs_date", "<", SEALED_START_DATE)],
        )

    obs_dates_raw: list[date] = table["obs_date"].to_pylist()
    assert_no_sealed_access(obs_dates_raw, split=split, sealed_start=PW_SEALED_START_DATE)

    kinds: list[str] = table["entity_kind"].to_pylist()
    eids: list[str] = table["entity_id"].to_pylist()
    enames: list[str] = table["entity_name"].to_pylist()
    etheaters: list[str | None] = table["entity_theater"].to_pylist()

    uniq_dates = sorted(set(obs_dates_raw))
    date_to_idx = {d: i for i, d in enumerate(uniq_dates)}
    date_iso = [d.isoformat() for d in uniq_dates]
    t_len = len(uniq_dates)

    chokepoint_ids = sorted({eid for k, eid in zip(kinds, eids, strict=True) if k == "chokepoint"})
    port_ids = sorted({eid for k, eid in zip(kinds, eids, strict=True) if k == "port"})
    entity_ids = chokepoint_ids + port_ids
    id_to_row = {eid: i for i, eid in enumerate(entity_ids)}
    n_ent = len(entity_ids)

    entity_names: dict[str, str] = {}
    entity_kinds: dict[str, str] = {}
    entity_theaters: dict[str, str] = {}
    for k, eid, nm, th in zip(kinds, eids, enames, etheaters, strict=True):
        entity_names[eid] = nm
        entity_kinds[eid] = k
        entity_theaters[eid] = th if th is not None else "unknown"

    log1p_vol = np.full((n_ent, t_len), np.nan, dtype=np.float64)
    volume_count = np.full((n_ent, t_len), np.nan, dtype=np.float64)
    tanker_count = np.full((n_ent, t_len), np.nan, dtype=np.float64)
    container_count = np.full((n_ent, t_len), np.nan, dtype=np.float64)
    dry_bulk_count = np.full((n_ent, t_len), np.nan, dtype=np.float64)
    capacity_total = np.full((n_ent, t_len), np.nan, dtype=np.float64)
    weather = np.full((n_ent, t_len, len(WEATHER_COLS)), np.nan, dtype=np.float64)
    proxies = np.full((n_ent, t_len, len(PROXY_COLS)), np.nan, dtype=np.float64)

    r_idx = np.asarray([id_to_row[eid] for eid in eids], dtype=np.int64)
    c_idx = np.asarray([date_to_idx[d] for d in obs_dates_raw], dtype=np.int64)

    log1p_vol[r_idx, c_idx] = table["log1p_volume"].to_numpy(zero_copy_only=False)
    volume_count[r_idx, c_idx] = table["volume_count"].to_numpy(zero_copy_only=False)
    tanker_count[r_idx, c_idx] = table["tanker_count"].to_numpy(zero_copy_only=False)
    container_count[r_idx, c_idx] = table["container_count"].to_numpy(zero_copy_only=False)
    dry_bulk_count[r_idx, c_idx] = table["dry_bulk_count"].to_numpy(zero_copy_only=False)
    capacity_total[r_idx, c_idx] = table["capacity_total"].to_numpy(zero_copy_only=False)

    for j, wc in enumerate(WEATHER_COLS):
        weather[r_idx, c_idx, j] = table[wc].to_numpy(zero_copy_only=False)
    for j, pc in enumerate(PROXY_COLS):
        proxies[r_idx, c_idx, j] = table[pc].to_numpy(zero_copy_only=False)

    dow = np.asarray([d.weekday() for d in uniq_dates], dtype=np.int64)
    month = np.asarray([d.month for d in uniq_dates], dtype=np.int64)
    doy = np.asarray([d.timetuple().tm_yday for d in uniq_dates], dtype=np.int64)
    last_pub_idx = np.empty(t_len, dtype=np.int64)
    pub_age_days = np.empty(t_len, dtype=np.int64)
    for i, d in enumerate(uniq_dates):
        lp_d = portwatch_last_published_obs_date(d)
        pub_age_days[i] = (d - lp_d).days
        if lp_d in date_to_idx:
            last_pub_idx[i] = date_to_idx[lp_d]
        elif lp_d < uniq_dates[0]:
            last_pub_idx[i] = -1
        else:
            last_pub_idx[i] = bisect.bisect_right(uniq_dates, lp_d) - 1

    n_cp_rows = sum(1 for k in kinds if k == "chokepoint")
    n_pt_rows = sum(1 for k in kinds if k == "port")

    return PortWatchPanel(
        dates=uniq_dates,
        date_iso=date_iso,
        date_to_idx=date_to_idx,
        dow=dow,
        month=month,
        doy=doy,
        last_pub_idx=last_pub_idx,
        pub_age_days=pub_age_days,
        chokepoint_ids=chokepoint_ids,
        port_ids=port_ids,
        entity_ids=entity_ids,
        entity_names=entity_names,
        entity_kinds=entity_kinds,
        entity_theaters=entity_theaters,
        id_to_row=id_to_row,
        log1p_vol=log1p_vol,
        volume_count=volume_count,
        tanker_count=tanker_count,
        container_count=container_count,
        dry_bulk_count=dry_bulk_count,
        capacity_total=capacity_total,
        weather=weather,
        proxies=proxies,
        n_chokepoint_rows_loaded=n_cp_rows,
        n_port_rows_loaded=n_pt_rows,
    )


def _load_spillover_links(
    panel: PortWatchPanel,
    edges_path: Path = SPILLOVER_EDGES_PATH,
) -> tuple[dict[int, list[SpilloverLink]], dict[str, int]]:
    """Resolve JSON spillover edges onto panel rows (both upstream & linked port edges)."""
    raw = json.loads(edges_path.read_text(encoding="utf-8"))
    name_to_id = {nm: eid for eid, nm in panel.entity_names.items()}

    def _resolve(name: str, portid: str | None) -> str | None:
        if portid is not None and portid in panel.id_to_row:
            return portid
        canon = _NAME_ALIASES.get(name, name)
        if canon in name_to_id:
            return name_to_id[canon]
        return None

    links_by_cp: dict[int, list[SpilloverLink]] = {
        panel.id_to_row[cid]: [] for cid in panel.chokepoint_ids
    }
    n_cp_cp = 0
    n_cp_port = 0
    used_ports: set[str] = set()

    for edge in raw.get("edges", []):
        src_id = _resolve(edge["source"], edge.get("source_portid"))
        dst_id = _resolve(edge["target"], edge.get("target_portid"))
        if src_id is None or dst_id is None:
            continue
        lag_d = max(1, round(float(edge.get("lag_days_mid", 3.0))))
        role = str(edge.get("corridor_role", ""))
        src_row = panel.id_to_row[src_id]
        dst_row = panel.id_to_row[dst_id]
        src_kind = panel.entity_kinds[src_id]
        dst_kind = panel.entity_kinds[dst_id]

        if dst_kind == "chokepoint":
            links_by_cp[dst_row].append(
                SpilloverLink(
                    neighbor_row=src_row,
                    neighbor_id=src_id,
                    neighbor_kind=src_kind,
                    lag_days=lag_d,
                    is_upstream=True,
                    corridor_role=role,
                )
            )
            if src_kind == "port":
                n_cp_port += 1
                used_ports.add(src_id)
            else:
                n_cp_cp += 1

        if src_kind == "chokepoint" and dst_kind == "port":
            links_by_cp[src_row].append(
                SpilloverLink(
                    neighbor_row=dst_row,
                    neighbor_id=dst_id,
                    neighbor_kind="port",
                    lag_days=lag_d,
                    is_upstream=False,
                    corridor_role=role,
                )
            )
            n_cp_port += 1
            used_ports.add(dst_id)

    if "chokepoint8" in panel.id_to_row and "port332" in panel.id_to_row:
        g_cp = panel.id_to_row["chokepoint8"]
        g_pt = panel.id_to_row["port332"]
        if not any(lk.neighbor_row == g_pt for lk in links_by_cp[g_cp]):
            links_by_cp[g_cp].append(
                SpilloverLink(
                    neighbor_row=g_pt,
                    neighbor_id="port332",
                    neighbor_kind="port",
                    lag_days=1,
                    is_upstream=False,
                    corridor_role="gibraltar_hub",
                )
            )
            n_cp_port += 1
            used_ports.add("port332")

    stats = {
        "n_edges_total_json": len(raw.get("edges", [])),
        "n_resolved_cp_cp_links": n_cp_cp,
        "n_resolved_cp_port_links": n_cp_port,
        "n_unique_linked_ports": len(used_ports),
    }
    return links_by_cp, stats


def _compute_7d_targets(
    log1p_vol: FloatArray,
    dates: list[date],
    *,
    observed_through: date,
) -> FloatArray:
    """Target y_7d(t) = mean_{h=0..6} log1p_volume(t + h), right-censored at observed_through."""
    n_ent, t_len = log1p_vol.shape
    targets = np.full((n_ent, t_len), np.nan, dtype=np.float64)
    cutoff = observed_through - timedelta(days=HORIZON_DAYS - 1)
    for t in range(t_len):
        if dates[t] > cutoff or t + HORIZON_DAYS > t_len:
            continue
        block = log1p_vol[:, t : t + HORIZON_DAYS]
        ok = np.all(np.isfinite(block), axis=1)
        targets[ok, t] = np.mean(block[ok], axis=1)
    return targets


def _rolling_pub_mean(series: FloatArray, last_pub_idx: IntArray, window: int) -> FloatArray:
    """Strictly causal rolling mean of series[lp - window + 1 .. lp] (obs_date <= last_pub)."""
    t_len = series.size
    out = np.full(t_len, np.nan, dtype=np.float64)
    fin = np.isfinite(series)
    vals = np.where(fin, series, 0.0)
    cnts = fin.astype(np.float64)
    cs_v = np.concatenate(([0.0], np.cumsum(vals)))
    cs_c = np.concatenate(([0.0], np.cumsum(cnts)))
    for t in range(t_len):
        lp = int(last_pub_idx[t])
        if lp < 0:
            continue
        end = lp + 1
        start = max(0, end - window)
        c = cs_c[end] - cs_c[start]
        if c > 0.0:
            out[t] = (cs_v[end] - cs_v[start]) / c
    return out


def _rolling_pub_ema(series: FloatArray, last_pub_idx: IntArray, span: float) -> FloatArray:
    """Strictly causal EMA evaluated at last_pub_idx[t] (obs_date <= last_pub)."""
    t_len = series.size
    ema_daily = np.full(t_len, np.nan, dtype=np.float64)
    alpha = 2.0 / (span + 1.0)
    cur = math.nan
    for d in range(t_len):
        v = float(series[d])
        if math.isfinite(v):
            cur = v if not math.isfinite(cur) else (alpha * v + (1.0 - alpha) * cur)
        ema_daily[d] = cur
    out = np.full(t_len, np.nan, dtype=np.float64)
    for t in range(t_len):
        lp = int(last_pub_idx[t])
        if lp >= 0:
            out[t] = ema_daily[lp]
    return out


def _fill_cols_with_median(x: FloatArray, ref_mask: NDArray[np.bool_]) -> FloatArray:
    """Fill non-finite values column-wise using training-mask medians (0.0 fallback)."""
    out = x.copy()
    for j in range(out.shape[1]):
        col = out[:, j]
        bad = ~np.isfinite(col)
        if np.any(bad):
            ref = col[ref_mask & ~bad]
            fill = float(np.median(ref)) if ref.size > 0 else 0.0
            out[bad, j] = fill
    return out


def _build_b0_features(panel: PortWatchPanel, row: int) -> FloatArray:
    """B0 feature matrix for one chokepoint: 7 published lags + DoW/Month sin/cos + pub_age."""
    t_len = len(panel.dates)
    y = panel.log1p_vol[row]
    feats = np.full((t_len, 12), np.nan, dtype=np.float64)
    for t in range(t_len):
        lp = int(panel.last_pub_idx[t])
        if lp < 6:
            continue
        lags = y[lp - 6 : lp + 1][::-1]  # last_pub - 0 .. last_pub - 6
        if not np.all(np.isfinite(lags)):
            continue
        feats[t, :7] = lags
    w_d = 2.0 * math.pi * panel.dow.astype(np.float64) / 7.0
    w_m = 2.0 * math.pi * panel.month.astype(np.float64) / 12.0
    feats[:, 7] = np.sin(w_d)
    feats[:, 8] = np.cos(w_d)
    feats[:, 9] = np.sin(w_m)
    feats[:, 10] = np.cos(w_m)
    feats[:, 11] = panel.pub_age_days.astype(np.float64)
    return feats


def _build_entity_state_features(
    panel: PortWatchPanel,
    links_by_cp: dict[int, list[SpilloverLink]],
    train_mask_time: NDArray[np.bool_],
) -> dict[str, Any]:
    """Fit strictly-on-train baselines, run Tuesday-batched Kalman (linear T1 + robust T3)
    for all 47 entities, and build scale-invariant deviation features for T2 and T3.
    """
    n_ent = len(panel.entity_ids)
    n_cp = len(panel.chokepoint_ids)
    t_len = len(panel.dates)
    lp_idx = panel.last_pub_idx

    s_daily = np.zeros((n_ent, t_len), dtype=np.float64)
    z_deseas = np.full((n_ent, t_len), np.nan, dtype=np.float64)
    wx_std_all = np.zeros((n_ent, t_len, len(WEATHER_COLS)), dtype=np.float64)
    kf_lin: list[KalmanRunResult] = []
    kf_rob: list[KalmanRunResult] = []
    kf_imm: list[IMMKalmanRunResult] = []

    for e in range(n_ent):
        y_e = panel.log1p_vol[e]
        sd_e, _ = _fit_seasonal_baseline(y_e, panel.dow, panel.doy, train_mask_time)
        s_daily[e] = sd_e
        z_deseas[e] = y_e - sd_e
        w_e = _standardize_weather(panel.weather[e], train_mask_time)
        wx_std_all[e] = w_e
        b_wx = _fit_weather_obs_beta(z_deseas[e], w_e, train_mask_time)
        r_obs = _estimate_obs_var(z_deseas[e], train_mask_time)

        res_lin = run_kalman_filter_for_entity(
            y_e,
            sd_e,
            w_e,
            lp_idx,
            weather_beta=b_wx,
            r_obs=r_obs,
            q_to_r_ratio=0.004,
            robust=False,
        )
        res_rob = run_kalman_filter_for_entity(
            y_e,
            sd_e,
            w_e,
            lp_idx,
            weather_beta=b_wx,
            r_obs=r_obs,
            q_to_r_ratio=0.004,
            robust=True,
            huber_c=4.0,
            block_nu_threshold=1.2,
            block_q_gain=4.0,
            max_q_scale=25.0,
        )
        res_imm = run_imm_kalman_filter_for_entity(
            y_e,
            sd_e,
            w_e,
            lp_idx,
            weather_beta=b_wx,
            r_obs=r_obs,
            q_to_r_ratio=0.004,
            q_disr_mult=16.0,
            p_stay_calm=0.98,
            p_stay_disr=0.90,
        )
        kf_lin.append(res_lin)
        kf_rob.append(res_rob)
        kf_imm.append(res_imm)

    # Strictly causal published MA/EMA anchors on deseasonalized deviations for ALL 47 entities
    ma7_z = np.zeros((n_ent, t_len), dtype=np.float64)
    ma14_z = np.zeros((n_ent, t_len), dtype=np.float64)
    ma28_z = np.zeros((n_ent, t_len), dtype=np.float64)
    ma56_z = np.zeros((n_ent, t_len), dtype=np.float64)
    ema7_z = np.zeros((n_ent, t_len), dtype=np.float64)
    ema14_z = np.zeros((n_ent, t_len), dtype=np.float64)
    ema28_z = np.zeros((n_ent, t_len), dtype=np.float64)
    for e in range(n_ent):
        ma7_z[e] = _rolling_pub_mean(z_deseas[e], lp_idx, 7)
        ma14_z[e] = _rolling_pub_mean(z_deseas[e], lp_idx, 14)
        ma28_z[e] = _rolling_pub_mean(z_deseas[e], lp_idx, 28)
        ma56_z[e] = _rolling_pub_mean(z_deseas[e], lp_idx, 56)
        ema7_z[e] = _rolling_pub_ema(z_deseas[e], lp_idx, 7.0)
        ema14_z[e] = _rolling_pub_ema(z_deseas[e], lp_idx, 14.0)
        ema28_z[e] = _rolling_pub_ema(z_deseas[e], lp_idx, 28.0)

    # Cross-sectional published chokepoint & portcall deviations (strictly <= last_pub)
    cp_ma7 = ma7_z[:n_cp]
    cp_ma28 = ma28_z[:n_cp]
    cp_mom = cp_ma7 - cp_ma28
    pt_ma7 = ma7_z[n_cp:]
    pt_ma28 = ma28_z[n_cp:]
    pt_mom = pt_ma7 - pt_ma28

    global_port_mean7 = np.nan_to_num(_safe_nanmean(pt_ma7, axis=0), nan=0.0)
    global_port_med7 = np.nan_to_num(_safe_nanmedian(pt_ma7), nan=0.0)
    global_port_mom = np.nan_to_num(_safe_nanmean(pt_mom, axis=0), nan=0.0)
    global_cp_med7 = np.nan_to_num(_safe_nanmedian(cp_ma7), nan=0.0)

    # Vessel-class mix shifts strictly <= last_pub(t)
    tot_safe = np.where(
        np.isfinite(panel.volume_count) & (panel.volume_count > 0.0), panel.volume_count, np.nan
    )
    tanker_sh = panel.tanker_count / tot_safe
    cont_sh = panel.container_count / tot_safe
    bulk_sh = panel.dry_bulk_count / tot_safe
    cap_log = np.log1p(np.maximum(np.nan_to_num(panel.capacity_total, nan=0.0), 0.0))

    t2_feats: list[FloatArray] = []
    t3_extra: list[FloatArray] = []
    t4_extra: list[FloatArray] = []
    kf_base_t1: list[FloatArray] = []
    kf_base_t3: list[FloatArray] = []
    kf_base_t4: list[FloatArray] = []

    pub_age_norm = (panel.pub_age_days.astype(np.float64) - 5.0) / 3.0
    port_feature_count = 5  # linked_port_dev7/mom + global_port_mean7/med7/mom

    for c in range(n_cp):
        kr_l = kf_lin[c]
        kr_r = kf_rob[c]
        kr_i = kf_imm[c]
        kf_base_t1.append(kr_l.kf_pred_7d)
        kf_base_t3.append(kr_r.kf_pred_7d)
        kf_base_t4.append(kr_i.kf_pred_7d)

        other_cp_mask = np.ones(n_cp, dtype=bool)
        other_cp_mask[c] = False
        loo_cp_dev7 = np.nan_to_num(_safe_nanmean(cp_ma7[other_cp_mask], axis=0), nan=0.0)
        loo_cp_mom = np.nan_to_num(_safe_nanmean(cp_mom[other_cp_mask], axis=0), nan=0.0)

        th = panel.entity_theaters[panel.chokepoint_ids[c]]
        same_th_rows = [
            j
            for j in range(n_cp)
            if j != c and panel.entity_theaters[panel.chokepoint_ids[j]] == th and th != "unknown"
        ]
        if same_th_rows:
            th_dev7 = np.nan_to_num(_safe_nanmean(cp_ma7[same_th_rows], axis=0), nan=0.0)
            th_mom = np.nan_to_num(_safe_nanmean(cp_mom[same_th_rows], axis=0), nan=0.0)
        else:
            th_dev7 = loo_cp_dev7
            th_mom = loo_cp_mom

        # Graph spillover: voyage-lagged upstream chokepoints & linked strategic ports
        links = links_by_cp.get(c, [])
        up_cp_links = [lk for lk in links if lk.neighbor_kind == "chokepoint" and lk.is_upstream]
        port_links = [lk for lk in links if lk.neighbor_kind == "port"]

        up_cp_dev = np.zeros(t_len, dtype=np.float64)
        if up_cp_links:
            vals = np.full((len(up_cp_links), t_len), np.nan, dtype=np.float64)
            for li, lk in enumerate(up_cp_links):
                for t in range(t_len):
                    lp = int(lp_idx[t])
                    if lp < 0:
                        continue
                    src_d = min(lp, max(0, t - lk.lag_days))
                    vals[li, t] = z_deseas[lk.neighbor_row, src_d]
            up_cp_dev = np.nan_to_num(_safe_nanmean(vals, axis=0), nan=0.0)

        linked_port_dev7 = global_port_mean7.copy()
        linked_port_mom = global_port_mom.copy()
        if port_links:
            p_rows = sorted({lk.neighbor_row for lk in port_links})
            lp_d7 = _safe_nanmean(ma7_z[p_rows], axis=0)
            lp_mm = _safe_nanmean(ma7_z[p_rows] - ma28_z[p_rows], axis=0)
            linked_port_dev7 = np.where(np.isfinite(lp_d7), lp_d7, global_port_mean7)
            linked_port_mom = np.where(np.isfinite(lp_mm), lp_mm, global_port_mom)

        # Vessel-class mix shifts strictly <= last_pub(t)
        tk7 = _rolling_pub_mean(tanker_sh[c], lp_idx, 7)
        tk28 = _rolling_pub_mean(tanker_sh[c], lp_idx, 28)
        ct7 = _rolling_pub_mean(cont_sh[c], lp_idx, 7)
        ct28 = _rolling_pub_mean(cont_sh[c], lp_idx, 28)
        bk7 = _rolling_pub_mean(bulk_sh[c], lp_idx, 7)
        bk28 = _rolling_pub_mean(bulk_sh[c], lp_idx, 28)
        cap7 = _rolling_pub_mean(cap_log[c], lp_idx, 7)
        cap28 = _rolling_pub_mean(cap_log[c], lp_idx, 28)

        # Strictly scale-invariant deviation/gap features for pooled residual learning
        gap_ma7_kf = np.nan_to_num(ma7_z[c] - kr_l.kf_level, nan=0.0)
        gap_ma14_kf = np.nan_to_num(ma14_z[c] - kr_l.kf_level, nan=0.0)
        gap_ma28_kf = np.nan_to_num(ma28_z[c] - kr_l.kf_level, nan=0.0)
        gap_ma56_kf = np.nan_to_num(ma56_z[c] - kr_l.kf_level, nan=0.0)
        gap_ema7_ema28 = np.nan_to_num(ema7_z[c] - ema28_z[c], nan=0.0)
        gap_ema14_kf = np.nan_to_num(ema14_z[c] - kr_l.kf_level, nan=0.0)
        mom_7_28 = np.nan_to_num(ma7_z[c] - ma28_z[c], nan=0.0)

        x2_c = np.column_stack(
            [
                gap_ma7_kf,
                gap_ma14_kf,
                gap_ma28_kf,
                gap_ma56_kf,
                gap_ema7_ema28,
                gap_ema14_kf,
                mom_7_28,
                mom_7_28 * pub_age_norm,
                gap_ma7_kf * pub_age_norm,
                pub_age_norm,
                kr_l.kf_last_innov,
                loo_cp_dev7,
                loo_cp_mom,
                global_cp_med7,
                th_dev7,
                th_mom,
                up_cp_dev,
                linked_port_dev7,
                linked_port_mom,
                global_port_mean7,
                global_port_med7,
                global_port_mom,
                np.nan_to_num(tk7 - tk28, nan=0.0),
                np.nan_to_num(ct7 - ct28, nan=0.0),
                np.nan_to_num(bk7 - bk28, nan=0.0),
                np.nan_to_num(cap7 - cap28, nan=0.0),
                wx_std_all[c],  # 4 cols
            ]
        )
        t2_feats.append(x2_c)

        px_c = np.nan_to_num(panel.proxies[c], nan=0.0)
        tk_w = np.nan_to_num(tk28, nan=0.0)
        ct_w = np.nan_to_num(ct28, nan=0.0)
        bk_w = np.nan_to_num(bk28, nan=0.0)
        x3_c = np.column_stack(
            [
                kr_r.kf_pred_7d - kr_l.kf_pred_7d,
                kr_r.kf_last_innov,
                kr_r.kf_max_abs_innov_7d,
                kr_r.kf_q_scale_mean_7d,
                np.nan_to_num(ma7_z[c] - kr_r.kf_level, nan=0.0),
                np.nan_to_num(ema14_z[c] - kr_r.kf_level, nan=0.0),
                px_c,  # 12 cols
                tk_w * px_c[:, 4],
                ct_w * px_c[:, 5],
                bk_w * px_c[:, 1],
            ]
        )
        t3_extra.append(x3_c)
        x4_c = np.column_stack(
            [
                kr_i.kf_pred_7d - kr_l.kf_pred_7d,
                kr_i.p_disr,
                kr_i.kf_std,
                np.nan_to_num(ma7_z[c] - kr_i.kf_level, nan=0.0),
                np.nan_to_num(ema14_z[c] - kr_i.kf_level, nan=0.0),
                px_c,
                tk_w * px_c[:, 4],
                ct_w * px_c[:, 5],
                bk_w * px_c[:, 1],
            ]
        )
        t4_extra.append(x4_c)

    return {
        "kf_lin": kf_lin,
        "kf_rob": kf_rob,
        "kf_imm": kf_imm,
        "kf_base_t1": kf_base_t1,
        "kf_base_t3": kf_base_t3,
        "kf_base_t4": kf_base_t4,
        "t2_feats": t2_feats,
        "t3_extra": t3_extra,
        "t4_extra": t4_extra,
        "port_feature_count": port_feature_count,
    }


def _eval_predictions(
    y_true_mat: FloatArray,
    pred_mat: FloatArray,
    bench_mat: FloatArray,
    date_iso: list[str],
    eval_mask_time: NDArray[np.bool_],
    chokepoint_ids: list[str],
) -> dict[str, Any]:
    """Compute exact panel RMSE, MAE, delta %, panel DM (HAC 14 & 21), and % entities improved."""
    n_cp = len(chokepoint_ids)
    t_eval = np.flatnonzero(eval_mask_time)
    yt_list: list[float] = []
    pm_list: list[float] = []
    pb_list: list[float] = []
    dt_list: list[str] = []

    improved_rmse = 0
    improved_mae = 0
    per_entity: list[dict[str, float | str]] = []

    for c in range(n_cp):
        yt = y_true_mat[c, t_eval]
        pm = pred_mat[c, t_eval]
        pb = bench_mat[c, t_eval]
        ok = np.isfinite(yt) & np.isfinite(pm) & np.isfinite(pb)
        if int(np.sum(ok)) < 5:
            continue
        em = pm[ok] - yt[ok]
        eb = pb[ok] - yt[ok]
        rmse_m = math.sqrt(float(np.mean(em * em)))
        rmse_b = math.sqrt(float(np.mean(eb * eb)))
        mae_m = float(np.mean(np.abs(em)))
        mae_b = float(np.mean(np.abs(eb)))
        if rmse_m < rmse_b:
            improved_rmse += 1
        if mae_m < mae_b:
            improved_mae += 1
        per_entity.append(
            {
                "entity_id": chokepoint_ids[c],
                "rmse": rmse_m,
                "rmse_b0": rmse_b,
                "mae": mae_m,
                "mae_b0": mae_b,
                "delta_rmse_pct": (rmse_m - rmse_b) / max(rmse_b, 1e-12) * 100.0,
                "delta_mae_pct": (mae_m - mae_b) / max(mae_b, 1e-12) * 100.0,
            }
        )
        yt_list.extend(yt[ok].tolist())
        pm_list.extend(pm[ok].tolist())
        pb_list.extend(pb[ok].tolist())
        dt_list.extend([date_iso[int(t_eval[int(k)])] for k in np.flatnonzero(ok)])

    yt_a = np.asarray(yt_list, dtype=np.float64)
    pm_a = np.asarray(pm_list, dtype=np.float64)
    pb_a = np.asarray(pb_list, dtype=np.float64)
    se_m = (pm_a - yt_a) ** 2
    se_b = (pb_a - yt_a) ** 2
    ae_m = np.abs(pm_a - yt_a)
    ae_b = np.abs(pb_a - yt_a)

    rmse_m_all = math.sqrt(float(np.mean(se_m)))
    rmse_b_all = math.sqrt(float(np.mean(se_b)))
    mae_m_all = float(np.mean(ae_m))
    mae_b_all = float(np.mean(ae_b))

    dm14_sq = panel_dm(se_m, se_b, dt_list, hac_lag=14)
    dm21_sq = panel_dm(se_m, se_b, dt_list, hac_lag=21)
    dm14_abs = panel_dm(ae_m, ae_b, dt_list, hac_lag=14)
    dm21_abs = panel_dm(ae_m, ae_b, dt_list, hac_lag=21)
    n_valid_ent = max(1, len(per_entity))

    return {
        "n_obs": int(yt_a.size),
        "n_entities": len(per_entity),
        "rmse": rmse_m_all,
        "mae": mae_m_all,
        "delta_rmse_pct": (rmse_m_all - rmse_b_all) / max(rmse_b_all, 1e-12) * 100.0,
        "delta_mae_pct": (mae_m_all - mae_b_all) / max(mae_b_all, 1e-12) * 100.0,
        "pct_entities_improved_rmse": 100.0 * improved_rmse / n_valid_ent,
        "pct_entities_improved_mae": 100.0 * improved_mae / n_valid_ent,
        "dm_sq_lag14_stat": dm14_sq["dm_stat"],
        "dm_sq_lag14_p": dm14_sq["p_one_sided"],
        "dm_sq_lag21_stat": dm21_sq["dm_stat"],
        "dm_sq_lag21_p": dm21_sq["p_one_sided"],
        "dm_abs_lag14_stat": dm14_abs["dm_stat"],
        "dm_abs_lag14_p": dm14_abs["p_one_sided"],
        "dm_abs_lag21_stat": dm21_abs["dm_stat"],
        "dm_abs_lag21_p": dm21_abs["p_one_sided"],
        "per_entity_summary": per_entity,
    }


def _fit_predict_fold_all_tiers(
    panel: PortWatchPanel,
    links_by_cp: dict[int, list[SpilloverLink]],
    targets: FloatArray,
    train_mask_time: NDArray[np.bool_],
    eval_mask_time: NDArray[np.bool_],
    *,
    lgb_blend_weight: float = 0.25,
) -> dict[str, Any]:
    """Fit B0, T1, T2, T3 strictly on train_mask_time and predict on eval_mask_time."""
    n_cp = len(panel.chokepoint_ids)
    t_len = len(panel.dates)

    # 1. Rival B0: per-chokepoint Ridge(alpha=10.0) on last 7 published lags + harmonics + pub_age
    pred_b0 = np.full((n_cp, t_len), np.nan, dtype=np.float64)
    for c in range(n_cp):
        xb = _build_b0_features(panel, c)
        yb = targets[c]
        tr = train_mask_time & np.isfinite(yb) & np.all(np.isfinite(xb), axis=1)
        ev = eval_mask_time & np.all(np.isfinite(xb), axis=1)
        if int(np.sum(tr)) < 30 or not np.any(ev):
            continue
        scaler = StandardScaler()
        reg = Ridge(alpha=10.0)
        reg.fit(scaler.fit_transform(xb[tr]), yb[tr])
        pred_b0[c, ev] = reg.predict(scaler.transform(xb[ev]))

    # 2. Causal Tuesday-batched Kalman states & scale-invariant deviation features
    st = _build_entity_state_features(panel, links_by_cp, train_mask_time)
    kf_base_t1: list[FloatArray] = st["kf_base_t1"]
    kf_base_t3: list[FloatArray] = st["kf_base_t3"]
    kf_base_t4: list[FloatArray] = st["kf_base_t4"]
    t2_feats: list[FloatArray] = st["t2_feats"]
    t3_extra: list[FloatArray] = st["t3_extra"]
    t4_extra: list[FloatArray] = st["t4_extra"]

    pred_t1 = np.full((n_cp, t_len), np.nan, dtype=np.float64)
    for c in range(n_cp):
        ev = eval_mask_time & np.isfinite(kf_base_t1[c])
        pred_t1[c, ev] = np.maximum(0.0, kf_base_t1[c][ev])

    # Pooled scale-invariant residual datasets for T2, T3, and T4
    x2_tr_parts: list[FloatArray] = []
    y2_tr_parts: list[FloatArray] = []
    x2_ev_parts: list[tuple[int, NDArray[np.bool_], FloatArray]] = []
    x3_tr_parts: list[FloatArray] = []
    y3_tr_parts: list[FloatArray] = []
    x3_ev_parts: list[tuple[int, NDArray[np.bool_], FloatArray]] = []
    x4_tr_parts: list[FloatArray] = []
    y4_tr_parts: list[FloatArray] = []
    x4_ev_parts: list[tuple[int, NDArray[np.bool_], FloatArray]] = []

    for c in range(n_cp):
        x2 = _fill_cols_with_median(t2_feats[c], train_mask_time)
        x3 = _fill_cols_with_median(np.hstack([x2, t3_extra[c]]), train_mask_time)
        x4 = _fill_cols_with_median(np.hstack([x2, t4_extra[c]]), train_mask_time)
        y_c = targets[c]
        b1 = kf_base_t1[c]
        b3 = kf_base_t3[c]
        b4 = kf_base_t4[c]
        tr = (
            train_mask_time & np.isfinite(y_c) & np.isfinite(b1) & np.isfinite(b3) & np.isfinite(b4)
        )
        ev = eval_mask_time & np.isfinite(b1) & np.isfinite(b3) & np.isfinite(b4)
        if np.any(tr):
            x2_tr_parts.append(x2[tr])
            y2_tr_parts.append(y_c[tr] - b1[tr])
            x3_tr_parts.append(x3[tr])
            y3_tr_parts.append(y_c[tr] - b3[tr])
            x4_tr_parts.append(x4[tr])
            y4_tr_parts.append(y_c[tr] - b4[tr])
        if np.any(ev):
            x2_ev_parts.append((c, ev, x2[ev]))
            x3_ev_parts.append((c, ev, x3[ev]))
            x4_ev_parts.append((c, ev, x4[ev]))

    pred_t2 = np.full((n_cp, t_len), np.nan, dtype=np.float64)
    pred_t3 = np.full((n_cp, t_len), np.nan, dtype=np.float64)
    pred_t4 = np.full((n_cp, t_len), np.nan, dtype=np.float64)

    if x2_tr_parts:
        x2_tr = np.vstack(x2_tr_parts)
        y2_tr = np.concatenate(y2_tr_parts)
        sc2 = StandardScaler()
        reg2 = Ridge(alpha=25000.0)
        reg2.fit(sc2.fit_transform(x2_tr), y2_tr)
        for c, ev_mask, x2_ev in x2_ev_parts:
            delta = np.clip(reg2.predict(sc2.transform(x2_ev)), -0.10, 0.10)
            pred_t2[c, ev_mask] = np.maximum(0.0, kf_base_t1[c][ev_mask] + delta)

    if x3_tr_parts:
        x3_tr = np.vstack(x3_tr_parts)
        y3_tr = np.concatenate(y3_tr_parts)
        sc3 = StandardScaler()
        reg3 = Ridge(alpha=25000.0)
        reg3.fit(sc3.fit_transform(x3_tr), y3_tr)

        gbm = lgb.LGBMRegressor(
            objective="regression",
            n_estimators=80,
            learning_rate=0.015,
            num_leaves=7,
            max_depth=3,
            min_child_samples=250,
            subsample=0.8,
            subsample_freq=1,
            colsample_bytree=0.8,
            reg_alpha=5.0,
            reg_lambda=100.0,
            random_state=42,
            n_jobs=4,
            verbose=-1,
        )
        gbm.fit(x3_tr, y3_tr)
        w_gbm = float(np.clip(lgb_blend_weight, 0.0, 1.0))
        w_lin = 1.0 - w_gbm
        for c, ev_mask, x3_ev in x3_ev_parts:
            p_lin = np.asarray(reg3.predict(sc3.transform(x3_ev)), dtype=np.float64)
            p_gbm = np.asarray(gbm.predict(x3_ev), dtype=np.float64)
            delta = np.clip(w_lin * p_lin + w_gbm * p_gbm, -0.08, 0.08)
            pred_t3[c, ev_mask] = np.maximum(0.0, kf_base_t3[c][ev_mask] + delta)

    if x4_tr_parts:
        x4_tr = np.vstack(x4_tr_parts)
        y4_tr = np.concatenate(y4_tr_parts)
        sc4 = StandardScaler()
        reg4 = Ridge(alpha=50000.0)
        reg4.fit(sc4.fit_transform(x4_tr), y4_tr)
        for c, ev_mask, x4_ev in x4_ev_parts:
            delta4 = np.clip(
                np.asarray(reg4.predict(sc4.transform(x4_ev)), dtype=np.float64), -0.06, 0.06
            )
            pred_t4[c, ev_mask] = np.maximum(0.0, kf_base_t4[c][ev_mask] + delta4)

    n_robust_triggers = sum(r.n_robust_triggers for r in st["kf_rob"][:n_cp])
    n_kf_updates = sum(r.n_updates for r in st["kf_rob"][:n_cp])
    mean_imm_p_disr = float(
        np.mean([float(np.mean(r.p_disr[eval_mask_time])) for r in st["kf_imm"][:n_cp]])
    )

    return {
        "B0": pred_b0,
        "T1": pred_t1,
        "T2": pred_t2,
        "T3": pred_t3,
        "T4": pred_t4,
        "n_robust_triggers": n_robust_triggers,
        "n_kf_updates": n_kf_updates,
        "mean_imm_p_disr": mean_imm_p_disr,
        "port_feature_count": int(st["port_feature_count"]),
    }


def _check_gate(metrics: dict[str, Any]) -> bool:
    return (
        float(metrics["delta_rmse_pct"]) <= GATE_DELTA_RMSE_PCT
        and float(metrics["delta_mae_pct"]) <= GATE_DELTA_MAE_PCT
        and float(metrics["dm_sq_lag14_p"]) < GATE_DM_PVAL
        and float(metrics["dm_sq_lag21_p"]) < GATE_DM_PVAL
        and float(metrics["pct_entities_improved_rmse"]) >= GATE_PCT_ENTITIES_IMPROVED
    )


def run_engine_c(
    *,
    split: str = "DEV_VAL_ESCALATION",
    tier: str | None = None,
    parquet_path: Path = PW_PARQUET_PATH,
    edges_path: Path = SPILLOVER_EDGES_PATH,
    lgb_blend_weight: float = 0.10,
) -> dict[str, Any]:
    """Run Engine C on PW_DEV + PW_VAL (or single-shot SEALED_TEST_2025_2026)."""
    panel = _load_portwatch_panel(split=split, parquet_path=parquet_path)
    links_by_cp, link_stats = _load_spillover_links(panel, edges_path=edges_path)

    n_cp = len(panel.chokepoint_ids)
    t_len = len(panel.dates)
    dates_arr = np.asarray(panel.dates, dtype=object)
    all_tiers = ("B0", "T1", "T2", "T3", "T4")

    spec_payload = {
        "engine": ENGINE_NAME,
        "version": "v6.3",
        "b0": "per_chokepoint_ridge_a10_7pub_lags_dow_month_pubage",
        "t1": "kalman_rw_q_to_r_0.004_obs_transitory_wx_t1_seasonal",
        "t2": "t1_plus_19ports_spillover_vessel_mix_ma_ema_pooled_resid_ridge_a25000",
        "t3": "t2_plus_block_huber_1.2_gain4_step_4.0_maxq25_proxies_ridge_lgb_blend",
        "t4": "imm_2state_q16_p98_p90_obs_wx_19ports_proxies_ridge_a50000",
        "lgb_blend_weight": lgb_blend_weight,
        "horizon_days": HORIZON_DAYS,
        "n_cv_splits": N_CV_SPLITS,
        "embargo_days": EMBARGO_DAYS,
        "pw_dev": [PW_DEV_START_DATE.isoformat(), PW_DEV_END_DATE.isoformat()],
        "pw_val": [PW_VAL_START_DATE.isoformat(), PW_VAL_END_DATE.isoformat()],
    }
    hypothesis_hash = compute_hypothesis_hash(spec_payload)

    if split == "SEALED_TEST_2025_2026":
        sealed_end = min(panel.dates[-1], PW_SEALED_END_DATE)
        targets = _compute_7d_targets(
            panel.log1p_vol[:n_cp], panel.dates, observed_through=sealed_end
        )
        tr_mask = (dates_arr >= PW_DEV_START_DATE) & (
            dates_arr <= PW_VAL_END_DATE - timedelta(days=HORIZON_DAYS - 1)
        )
        ev_mask = (dates_arr >= PW_SEALED_START_DATE) & (
            dates_arr <= sealed_end - timedelta(days=HORIZON_DAYS - 1)
        )
        fold_out = _fit_predict_fold_all_tiers(
            panel, links_by_cp, targets, tr_mask, ev_mask, lgb_blend_weight=lgb_blend_weight
        )
        res_sealed: dict[str, Any] = {}
        for t_name in all_tiers:
            res_sealed[t_name] = _eval_predictions(
                targets,
                fold_out[t_name],
                fold_out["B0"],
                panel.date_iso,
                ev_mask,
                panel.chokepoint_ids,
            )
            res_sealed[t_name]["gate_pass"] = (
                _check_gate(res_sealed[t_name]) if t_name != "B0" else False
            )
        selected_tier = tier if tier in all_tiers else "T4"
        return {
            "engine": ENGINE_NAME,
            "split": split,
            "selected_tier": selected_tier,
            "hypothesis_hash": hypothesis_hash,
            "sealed_metrics": res_sealed,
            "mean_imm_p_disr_sealed": float(fold_out["mean_imm_p_disr"]),
            "link_stats": link_stats,
            "n_chokepoint_rows_loaded": panel.n_chokepoint_rows_loaded,
            "n_port_rows_loaded": panel.n_port_rows_loaded,
        }

    # --- 1. PW_DEV (2019-01-01 .. 2023-12-31) Purged Walk-Forward CV ---
    targets_dev = _compute_7d_targets(
        panel.log1p_vol[:n_cp], panel.dates, observed_through=PW_DEV_END_DATE
    )
    dev_indices = np.flatnonzero(
        (dates_arr >= PW_DEV_START_DATE) & (dates_arr <= PW_DEV_END_DATE)
    ).astype(np.int64)
    dev_date_slice = [panel.date_iso[int(i)] for i in dev_indices]
    cv_splits = purged_date_splits(
        dev_date_slice,
        n_splits=N_CV_SPLITS,
        horizon_days=HORIZON_DAYS,
        embargo_days=EMBARGO_DAYS,
        expanding=True,
    )

    oof_preds: dict[str, FloatArray] = {
        t_name: np.full((n_cp, t_len), np.nan, dtype=np.float64) for t_name in all_tiers
    }
    oof_eval_mask = np.zeros(t_len, dtype=bool)
    dev_robust_triggers = 0
    dev_kf_updates = 0
    dev_p_disr_list: list[float] = []
    port_feat_cnt = 0

    for tr_loc, va_loc in cv_splits:
        tr_mask = np.zeros(t_len, dtype=bool)
        va_mask = np.zeros(t_len, dtype=bool)
        tr_mask[dev_indices[tr_loc]] = True
        va_mask[dev_indices[va_loc]] = True
        v_start = panel.dates[int(dev_indices[va_loc[0]])]
        tr_mask &= dates_arr <= (v_start - timedelta(days=HORIZON_DAYS))
        fold_out = _fit_predict_fold_all_tiers(
            panel, links_by_cp, targets_dev, tr_mask, va_mask, lgb_blend_weight=lgb_blend_weight
        )
        for t_name in all_tiers:
            oof_preds[t_name][:, va_mask] = fold_out[t_name][:, va_mask]
        oof_eval_mask |= va_mask
        dev_robust_triggers += int(fold_out["n_robust_triggers"])
        dev_kf_updates += int(fold_out["n_kf_updates"])
        dev_p_disr_list.append(float(fold_out["mean_imm_p_disr"]))
        port_feat_cnt = int(fold_out["port_feature_count"])

    dev_metrics: dict[str, Any] = {}
    for t_name in all_tiers:
        m = _eval_predictions(
            targets_dev,
            oof_preds[t_name],
            oof_preds["B0"],
            panel.date_iso,
            oof_eval_mask,
            panel.chokepoint_ids,
        )
        m["gate_pass"] = _check_gate(m) if t_name != "B0" else False
        dev_metrics[t_name] = m

    # --- 2. PW_VAL (2024-01-01 .. 2024-12-31) Locked Holdout ---
    targets_val = _compute_7d_targets(
        panel.log1p_vol[:n_cp], panel.dates, observed_through=PW_VAL_END_DATE
    )
    tr_dev_full = (dates_arr >= PW_DEV_START_DATE) & (
        dates_arr <= PW_DEV_END_DATE - timedelta(days=HORIZON_DAYS - 1)
    )
    va_2024_mask = (dates_arr >= PW_VAL_START_DATE) & (
        dates_arr <= PW_VAL_END_DATE - timedelta(days=HORIZON_DAYS - 1)
    )
    val_out = _fit_predict_fold_all_tiers(
        panel,
        links_by_cp,
        targets_val,
        tr_dev_full,
        va_2024_mask,
        lgb_blend_weight=lgb_blend_weight,
    )
    val_metrics: dict[str, Any] = {}
    for t_name in all_tiers:
        m = _eval_predictions(
            targets_val,
            val_out[t_name],
            val_out["B0"],
            panel.date_iso,
            va_2024_mask,
            panel.chokepoint_ids,
        )
        m["gate_pass"] = _check_gate(m) if t_name != "B0" else False
        val_metrics[t_name] = m

    passing_both = [
        t
        for t in ("T4", "T3", "T2", "T1")
        if dev_metrics[t]["gate_pass"] and val_metrics[t]["gate_pass"]
    ]
    if passing_both:
        winning_tier = passing_both[0]
    else:
        winning_tier = min(
            ("T1", "T2", "T3", "T4"),
            key=lambda t: 0.5 * (dev_metrics[t]["rmse"] + val_metrics[t]["rmse"]),
        )

    return {
        "engine": ENGINE_NAME,
        "split": split,
        "hypothesis_hash": hypothesis_hash,
        "spec": spec_payload,
        "winning_tier": tier if tier in all_tiers else winning_tier,
        "passed_both_dev_val_gate": bool(passing_both),
        "n_cv_splits": len(cv_splits),
        "n_chokepoints": n_cp,
        "n_ports": len(panel.port_ids),
        "n_chokepoint_rows_loaded": panel.n_chokepoint_rows_loaded,
        "n_port_rows_loaded": panel.n_port_rows_loaded,
        "n_port_features_t2_t3": port_feat_cnt,
        "link_stats": link_stats,
        "dev_robust_triggers": dev_robust_triggers,
        "dev_kf_updates": dev_kf_updates,
        "dev_mean_imm_p_disr": float(np.mean(dev_p_disr_list)) if dev_p_disr_list else 0.0,
        "val_robust_triggers": int(val_out["n_robust_triggers"]),
        "val_kf_updates": int(val_out["n_kf_updates"]),
        "val_mean_imm_p_disr": float(val_out["mean_imm_p_disr"]),
        "pw_dev_metrics": dev_metrics,
        "pw_val_metrics": val_metrics,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Run Neton v6 TITAN Engine C (PortWatch Kalman).")
    parser.add_argument("--split", default="DEV_VAL_ESCALATION")
    parser.add_argument("--out", type=Path, default=RESULTS_JSON_PATH)
    parser.add_argument("--lgb-blend", type=float, default=0.10)
    args = parser.parse_args()

    res = run_engine_c(split=str(args.split), lgb_blend_weight=float(args.lgb_blend))
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(res, indent=2), encoding="utf-8")

    print(f"=== Engine C ({res['engine']}) hash={res['hypothesis_hash']} ===")
    print(
        f"Loaded cp_rows={res['n_chokepoint_rows_loaded']}, "
        f"port_rows={res['n_port_rows_loaded']}, "
        f"port_features={res.get('n_port_features_t2_t3', 0)}, "
        f"links={res['link_stats']}"
    )
    if "pw_dev_metrics" in res:
        for label, key in (
            ("PW_DEV (2019-2023)", "pw_dev_metrics"),
            ("PW_VAL (2024)", "pw_val_metrics"),
        ):
            print(f"\n--- {label} ---")
            print(
                f"{'Tier':4s} {'RMSE':>8s} {'dRMSE%':>8s} {'MAE':>8s} {'dMAE%':>8s} "
                f"{'DM14p':>10s} {'DM21p':>10s} {'Abs14p':>10s} {'%ImpR':>7s} {'Gate':>5s}"
            )
            for t in ("B0", "T1", "T2", "T3", "T4"):
                m = res[key][t]
                print(
                    f"{t:4s} {m['rmse']:8.4f} {m['delta_rmse_pct']:+7.2f}% "
                    f"{m['mae']:8.4f} {m['delta_mae_pct']:+7.2f}% "
                    f"{m['dm_sq_lag14_p']:10.2e} {m['dm_sq_lag21_p']:10.2e} "
                    f"{m['dm_abs_lag14_p']:10.2e} "
                    f"{m['pct_entities_improved_rmse']:6.1f}% {m['gate_pass']!s:>5s}"
                )
        print(
            f"\nIMM mean p_disr: DEV={res['dev_mean_imm_p_disr']:.3f}, "
            f"VAL={res['val_mean_imm_p_disr']:.3f}"
        )
        print(
            f"Winning tier: {res['winning_tier']} "
            f"(passed_both_dev_val_gate={res['passed_both_dev_val_gate']})"
        )


if __name__ == "__main__":
    main()
