"""Neton v6 TITAN (Wave 2B): Causal Shrinkage Covariance & Convex QP Portfolio Allocator.

Combines orthogonal sleeves (E1..E5) into ``ENGINE_A_PORTFOLIO`` via:
1. Causal shrinkage covariance: 50% ``sklearn.covariance.LedoitWolf`` (126d) +
   25% fast EWMA (``lambda=0.94``) + 25% slow EWMA (``lambda=0.985``), symmetrized
   and eigval-clipped to ``>= 1e-6`` (guaranteed symmetric PSD).
2. Exact 3-block consensus ADMM solver (pure NumPy, zero cvxpy/osqp) for:
       min_w  0.5 * risk_aversion * w^T Sigma w - mu^T w
              + kappa * ||w - w_prev||_1
              + eta * CVaR_95_smooth(w)
       s.t.   |w_i| <= pos_cap_i        (0.12 ETFs, 0.03 single stocks)
              |beta_spy^T w| <= beta_cap (0.15 portfolio level)
              sum_{i in s} |w_i| <= sector_cap (0.30 per asset class/sector group)
   with exact Dykstra projection onto the constraint intersection and exact
   closed-form L1 soft-thresholding proximal operator.
3. Three pre-registered Engine A escalation tiers evaluated strictly on DEV (2010-2022)
   and VAL (2023-2024) with ZERO 2025-2026 access:
     - T1: E4_T3 + E1 (LW+EWMA + QP, kappa calibrated to 25 bps RT, eta=0)
     - T2: T1 + E2 + E3 (causal trailing-252d net-edge gating + single-stock cap 0.03)
     - T3: T2 + E5 (driven by actual Engine D aci_width_ratio_mkt) + smooth CVaR_95
           tail penalty (eta > 0) + causal ACI width throttle & DD governor.

IRON RULE — ZERO 2025-2026 ACCESS:
Whenever ``split`` is not ``"SEALED_TEST_2025_2026"`` or ``"STITCHED_OOF_2010_2026"``,
all rows with ``date >= "2025-01-01"`` are filtered out at load time AND verified
via ``assert_no_sealed_access(...)``.
"""

from __future__ import annotations

import argparse
import json
import math
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray
from sklearn.covariance import LedoitWolf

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
from pipeline.v6_titan.leontief_v6 import DEFAULT_FROZEN_PATH, load_leontief_v6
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
from pipeline.v6_titan.sleeves_macro_vol import (
    ASSET_CLASS_ORDER,
    MACRO_PARQUET_PATH,
    build_e5_weights,
    compute_all_sleeves,
    compute_rolling_spy_beta,
    load_macro_panel,
)
from pipeline.v6_titan.sleeves_macro_vol import OUT_NPZ_PATH as MACRO_SLEEVES_NPZ_PATH
from pipeline.v6_titan.sleeves_micro_event import (
    ENGINE_B_OUT_JSON,
    _load_audited_shocks,
    _load_edgar_events,
    load_panel_data,
    run_sleeve_e2,
    run_sleeve_e2_t4,
    run_sleeve_e3,
    run_sleeve_e3_t4,
)
from pipeline.v6_titan.sleeves_micro_event import SLEEVES_NPZ_OUT as MICRO_SLEEVES_NPZ_PATH

FloatArray = NDArray[np.float64]
IntArray = NDArray[np.int64]
BoolArray = NDArray[np.bool_]

ENGINE_NAME = "ENGINE_A_PORTFOLIO"
ENGINE_D_ACI_PARQUET = V6_DATA_DIR / "engine_d_aci_dev_val.parquet"
OUT_RESULTS_JSON = V6_DATA_DIR / "engine_a_dev_val_results.json"

_SEALED_SPLITS = frozenset({"SEALED_TEST_2025_2026", "STITCHED_OOF_2010_2026"})

# Pre-registered institutional constraints & Engine A defaults
ETF_POS_CAP = 0.12
STOCK_POS_CAP = 0.03
PORTFOLIO_BETA_CAP = 0.15
SECTOR_GROSS_CAP = 0.30
RT_BPS_BASE = 25.0
RT_BPS_STRESS = 50.0
ONE_WAY_COST_25 = 0.5 * RT_BPS_BASE * 1e-4  # 0.00125
COV_LOOKBACK = 126
CVAR_LOOKBACK = 60
META_LOOKBACK = 252
CORR_PRUNE_THRESHOLD = 0.45
HYPOTHETICAL_N_TRIALS = 16


# ---------------------------------------------------------------------------
# 1. Causal Shrinkage Covariance (Ledoit-Wolf + Dual EWMA)
# ---------------------------------------------------------------------------


def ledoit_wolf_ewma_cov(
    returns_window: FloatArray,
    *,
    lambda_fast: float = 0.94,
    lambda_slow: float = 0.985,
    lw_weight: float = 0.50,
    fast_weight: float = 0.25,
    slow_weight: float = 0.25,
    min_eig: float = 1e-6,
    lookback: int = COV_LOOKBACK,
) -> FloatArray:
    """Compute causal blended covariance guaranteed symmetric PSD.

    Blends ``sklearn.covariance.LedoitWolf`` (50%) with fast EWMA (25%,
    ``lambda_fast=0.94``) and slow EWMA (25%, ``lambda_slow=0.985``),
    symmetrizes, and clips eigenvalues to ``>= min_eig``.
    """
    arr = np.asarray(returns_window, dtype=np.float64)
    if arr.ndim != 2:
        raise ValueError(f"returns_window must be 2D (T, N), got shape {arr.shape}")
    if lookback > 0 and arr.shape[0] > lookback:
        arr = arr[-lookback:]
    n_t, n_s = arr.shape
    clean = np.nan_to_num(arr, nan=0.0, posinf=0.0, neginf=0.0)
    if n_s == 0:
        return np.empty((0, 0), dtype=np.float64)
    if n_t < 3:
        return np.eye(n_s, dtype=np.float64) * max(float(min_eig), 1e-4)

    # Ledoit-Wolf shrinkage covariance
    std_cols = np.std(clean, axis=0)
    active = std_cols > 1e-12
    sigma_lw = np.zeros((n_s, n_s), dtype=np.float64)
    if int(np.sum(active)) >= 1:
        sub = clean[:, active]
        try:
            lw = LedoitWolf(assume_centered=False).fit(sub)
            cov_sub = np.asarray(lw.covariance_, dtype=np.float64)
        except Exception:
            cov_sub = np.cov(sub, rowvar=False, ddof=1)
            if cov_sub.ndim == 0:
                cov_sub = np.asarray([[float(cov_sub)]], dtype=np.float64)
        idx = np.flatnonzero(active)
        sigma_lw[np.ix_(idx, idx)] = cov_sub

    def _ewma_cov(lam: float) -> FloatArray:
        exps = np.arange(n_t - 1, -1, -1, dtype=np.float64)
        w = np.power(float(lam), exps)
        w_sum = float(np.sum(w))
        if w_sum <= 1e-15:
            w = np.full(n_t, 1.0 / float(n_t), dtype=np.float64)
        else:
            w /= w_sum
        mean_w = w @ clean
        centered = clean - mean_w[None, :]
        # Guaranteed PSD weighted covariance matrix
        return np.asarray((centered * w[:, None]).T @ centered, dtype=np.float64)

    sigma_fast = _ewma_cov(lambda_fast)
    sigma_slow = _ewma_cov(lambda_slow)

    total_w = float(lw_weight + fast_weight + slow_weight)
    if total_w <= 1e-12:
        raise ValueError("Covariance blend weights must sum to a positive number")
    cov = (
        float(lw_weight) * sigma_lw
        + float(fast_weight) * sigma_fast
        + float(slow_weight) * sigma_slow
    ) / total_w

    cov = 0.5 * (cov + cov.T)
    eigvals, eigvecs = np.linalg.eigh(cov)
    eigvals_clipped = np.maximum(eigvals, float(min_eig))
    cov_psd = (eigvecs * eigvals_clipped[None, :]) @ eigvecs.T
    return np.asarray(0.5 * (cov_psd + cov_psd.T), dtype=np.float64)


# ---------------------------------------------------------------------------
# 2. Exact Projections, Proximal Operators & 3-Block Consensus ADMM QP Solver
# ---------------------------------------------------------------------------


def _project_simplex_nonneg(v: FloatArray, radius: float) -> FloatArray:
    """Exact Duchi et al. (2008) projection of non-negative ``v`` onto ``sum <= radius``."""
    if radius <= 0.0:
        return np.zeros_like(v)
    if float(np.sum(v)) <= radius:
        return v.copy()
    u = np.sort(v)[::-1]
    cssv = np.cumsum(u) - radius
    ind = np.arange(1, u.size + 1, dtype=np.float64)
    cond = u - cssv / ind > 0.0
    if not np.any(cond):
        return np.zeros_like(v)
    rho = int(np.flatnonzero(cond)[-1])
    theta = float(cssv[rho] / float(rho + 1))
    return np.maximum(v - theta, 0.0)


def _project_l1_ball(v: FloatArray, radius: float) -> FloatArray:
    """Exact Euclidean projection of ``v`` onto ``{x : ||x||_1 <= radius}``."""
    if radius <= 0.0:
        return np.zeros_like(v)
    av = np.abs(v)
    if float(np.sum(av)) <= radius:
        return v.copy()
    u = _project_simplex_nonneg(av, radius)
    return np.sign(v) * u


def _project_beta_slab(w: FloatArray, beta: FloatArray, beta_cap: float) -> FloatArray:
    """Exact Euclidean projection onto ``{x : |beta^T x| <= beta_cap}``."""
    bn2 = float(np.dot(beta, beta))
    if bn2 <= 1e-18:
        return w.copy()
    bw = float(np.dot(beta, w))
    if abs(bw) <= beta_cap:
        return w.copy()
    target = math.copysign(beta_cap, bw)
    return w - ((bw - target) / bn2) * beta


def _project_box_and_sector(
    w: FloatArray,
    pos_cap_vec: FloatArray,
    sector_groups: list[IntArray],
    sector_cap: float,
) -> FloatArray:
    """Exact Euclidean projection onto ``box ∩ sector_L1`` (separable across sectors!).

    When ``sector_groups`` partitions ``{0..N-1}``, box and L1-ball projections
    are solved per sector via exact 1D bisection on the soft-thresholding parameter ``tau``:
        x_i(tau) = sign(w_i) * min(pos_cap_i, max(0, |w_i| - tau)).
    """
    out = np.clip(w, -pos_cap_vec, pos_cap_vec)
    if not sector_groups or sector_cap <= 0.0:
        return out
    for idx in sector_groups:
        sub = w[idx]
        cap_s = pos_cap_vec[idx]
        clipped = np.clip(sub, -cap_s, cap_s)
        if float(np.sum(np.abs(clipped))) <= sector_cap + 1e-13:
            out[idx] = clipped
            continue
        abs_sub = np.abs(sub)
        lo = 0.0
        hi = float(np.max(abs_sub))
        for _ in range(28):
            mid = 0.5 * (lo + hi)
            g = float(np.sum(np.minimum(cap_s, np.maximum(abs_sub - mid, 0.0))))
            if g > sector_cap:
                lo = mid
            else:
                hi = mid
            if hi - lo < 1e-9:
                break
        tau = 0.5 * (lo + hi)
        out[idx] = np.sign(sub) * np.minimum(cap_s, np.maximum(abs_sub - tau, 0.0))
    return out


def _project_constraints_dykstra(
    v: FloatArray,
    pos_cap_vec: FloatArray,
    sector_groups: list[IntArray],
    sector_cap: float,
    beta_spy: FloatArray | None,
    beta_cap: float,
    *,
    max_iters: int = 80,
    tol: float = 1e-11,
) -> FloatArray:
    """Exact Dykstra projection onto ``box ∩ sector_L1 ∩ beta_slab``."""
    has_beta = beta_spy is not None and float(np.dot(beta_spy, beta_spy)) > 1e-18
    if not has_beta:
        return _project_box_and_sector(v, pos_cap_vec, sector_groups, sector_cap)
    assert beta_spy is not None

    # Fast path if single pass already satisfies everything
    x1 = _project_box_and_sector(v, pos_cap_vec, sector_groups, sector_cap)
    if abs(float(np.dot(beta_spy, x1))) <= beta_cap + tol:
        return x1

    x = v.copy()
    p1 = np.zeros_like(v)
    p2 = np.zeros_like(v)
    for _ in range(max_iters):
        x_old = x
        y = _project_box_and_sector(x + p1, pos_cap_vec, sector_groups, sector_cap)
        p1 = x + p1 - y
        x = _project_beta_slab(y + p2, beta_spy, beta_cap)
        p2 = y + p2 - x
        if float(np.linalg.norm(x - x_old)) <= tol and (
            float(np.max(np.abs(x) - pos_cap_vec)) <= tol
            and abs(float(np.dot(beta_spy, x))) <= beta_cap + tol
        ):
            break

    # Final feasibility polish ensuring zero box, sector, or beta violation.
    for _ in range(40):
        x = _project_box_and_sector(x, pos_cap_vec, sector_groups, sector_cap)
        b_abs = abs(float(np.dot(beta_spy, x)))
        if b_abs <= beta_cap + 1e-10:
            break
        x = _project_beta_slab(x, beta_spy, beta_cap)
    # Exact convex guarantee: if box/sector clipping left |beta^T x| > beta_cap,
    # scaling x by beta_cap / |beta^T x| in (0, 1) strictly preserves box and sector L1 caps.
    x = _project_box_and_sector(x, pos_cap_vec, sector_groups, sector_cap)
    b_abs = abs(float(np.dot(beta_spy, x)))
    if b_abs > beta_cap and b_abs > 1e-12:
        x = x * (beta_cap / b_abs)
    return x


def _soft_threshold(x: FloatArray, thresh: float) -> FloatArray:
    if thresh <= 0.0:
        return x.copy()
    return np.sign(x) * np.maximum(np.abs(x) - thresh, 0.0)


def _cvar_smooth_val_grad(
    w: FloatArray,
    scenarios: FloatArray,
    *,
    alpha: float = 0.95,
    smooth: float = 0.002,
) -> tuple[float, FloatArray]:
    """Smooth Rockafellar-Uryasev CVaR value and exact gradient via envelope theorem.

    Minimizes ``v + 1/((1-alpha)*M) * sum_m softplus(L_m(w) - v; smooth)`` over ``v``
    using guarded 1D Newton iterations, where ``L_m(w) = -scenarios[m] @ w``.
    """
    m = scenarios.shape[0]
    if m == 0:
        return 0.0, np.zeros_like(w)
    tail = max(1e-4, 1.0 - float(alpha))
    tau = max(1e-5, float(smooth))
    scale = 1.0 / (tail * float(m))
    losses = -(scenarios @ w)  # (M,)
    v = float(np.quantile(losses, float(alpha)))

    for _ in range(12):
        z = np.clip((losses - v) / tau, -40.0, 40.0)
        sig = 1.0 / (1.0 + np.exp(-z))
        g_v = 1.0 - scale * float(np.sum(sig))
        if abs(g_v) < 1e-10:
            break
        h_v = (scale / tau) * float(np.sum(sig * (1.0 - sig)))
        if h_v <= 1e-14:
            break
        step = float(np.clip(g_v / h_v, -5.0 * tau, 5.0 * tau))
        v -= step

    z = np.clip((losses - v) / tau, -40.0, 40.0)
    sig = 1.0 / (1.0 + np.exp(-z))
    # Numerically stable softplus: max(z, 0) + log1p(exp(-|z|))
    softplus = tau * (np.maximum(z, 0.0) + np.log1p(np.exp(-np.abs(z))))
    val = v + scale * float(np.sum(softplus))
    grad = -scale * (scenarios.T @ sig)
    return float(val), np.asarray(grad, dtype=np.float64)


def _solve_smooth_subproblem_cvar(
    x_init: FloatArray,
    q_mat: FloatArray,
    mu: FloatArray,
    center: FloatArray,
    rho: float,
    eta: float,
    scenarios: FloatArray,
    *,
    cvar_alpha: float,
    cvar_smooth: float,
    max_inner: int = 8,
    step_safe_hint: float | None = None,
) -> FloatArray:
    """Solve strongly convex smooth subproblem (quadratic + smooth CVaR) via BB line search."""
    x = x_init.copy()
    n = x.size
    q_reg = q_mat + float(rho) * np.eye(n, dtype=np.float64)
    lin_base = -mu - float(rho) * center
    if step_safe_hint is None:
        lip_q = float(np.max(np.sum(np.abs(q_reg), axis=1)))
        scen_norm_sq = float(np.sum(scenarios * scenarios)) / max(1.0, float(scenarios.shape[0]))
        lip_cvar = float(eta) * scen_norm_sq / max(1e-6, 4.0 * cvar_smooth * (1.0 - cvar_alpha))
        step_safe = 1.0 / max(1e-6, lip_q + 0.25 * lip_cvar)
    else:
        step_safe = step_safe_hint

    def _obj_grad(xv: FloatArray) -> tuple[float, FloatArray]:
        qx = q_reg @ xv
        g_q = qx + lin_base
        f_q = 0.5 * float(np.dot(xv, qx)) + float(np.dot(lin_base, xv))
        f_c, g_c = _cvar_smooth_val_grad(xv, scenarios, alpha=cvar_alpha, smooth=cvar_smooth)
        return f_q + float(eta) * f_c, g_q + float(eta) * g_c

    f_x, g_x = _obj_grad(x)
    x_prev: FloatArray | None = None
    g_prev: FloatArray | None = None
    for _ in range(max_inner):
        gnorm = float(np.linalg.norm(g_x))
        if gnorm < 1e-6:
            break
        if x_prev is not None and g_prev is not None:
            s = x - x_prev
            y = g_x - g_prev
            sy = float(np.dot(s, y))
            ss = float(np.dot(s, s))
            step = (ss / sy) if sy > 1e-14 else step_safe
            step = float(np.clip(step, 1e-6, 25.0 * step_safe))
        else:
            step = step_safe
        x_prev = x
        g_prev = g_x
        gg = float(np.dot(g_x, g_x))
        accepted = False
        cur_step = step
        for _bt in range(6):
            x_cand = x - cur_step * g_x
            f_cand, g_cand = _obj_grad(x_cand)
            if f_cand <= f_x - 1e-4 * cur_step * gg:
                x, f_x, g_x = x_cand, f_cand, g_cand
                accepted = True
                break
            cur_step *= 0.4
        if not accepted:
            break
    return x


def _build_sector_groups(sector_ids: IntArray | None, n: int) -> list[IntArray]:
    if sector_ids is None:
        return []
    sec = np.asarray(sector_ids, dtype=np.int64).reshape(-1)
    if sec.size != n:
        raise ValueError(f"sector_ids length {sec.size} != asset count {n}")
    groups: list[IntArray] = []
    for s_val in np.unique(sec):
        if int(s_val) < 0:
            continue
        idx = np.flatnonzero(sec == s_val).astype(np.int64)
        if idx.size > 0:
            groups.append(idx)
    return groups


def solve_convex_qp_admm(
    mu: FloatArray,
    cov: FloatArray,
    w_prev: FloatArray | None = None,
    *,
    beta_spy: FloatArray | None = None,
    sector_ids: IntArray | None = None,
    pos_cap: float | FloatArray = ETF_POS_CAP,
    beta_cap: float = PORTFOLIO_BETA_CAP,
    sector_cap: float = SECTOR_GROSS_CAP,
    risk_aversion: float = 1.0,
    kappa: float = ONE_WAY_COST_25,
    eta: float = 0.0,
    scenarios: FloatArray | None = None,
    cvar_alpha: float = 0.95,
    cvar_smooth: float = 0.002,
    max_iter: int = 400,
    tol: float = 1e-6,
) -> tuple[FloatArray, dict[str, Any]]:
    """Solve the strictly convex daily QP portfolio allocation problem via consensus ADMM.

    Objective:
        min_w  0.5 * risk_aversion * w^T cov w - mu^T w
               + kappa * ||w - w_prev||_1
               + eta * CVaR_95_smooth(w)
        s.t.   |w_i| <= pos_cap_i
               |beta_spy^T w| <= beta_cap
               sum_{i in s} |w_i| <= sector_cap

    Returns ``(w_opt, diag)`` where ``diag`` reports KKT stationarity/consensus residual,
    iteration count, convergence flag, realized beta, max |w_i|, and max sector gross.
    """
    mu_v = np.nan_to_num(np.asarray(mu, dtype=np.float64).reshape(-1), nan=0.0)
    n = int(mu_v.size)
    if n == 0:
        return np.empty(0, dtype=np.float64), {
            "kkt_residual": 0.0,
            "primal_residual": 0.0,
            "dual_residual": 0.0,
            "n_iters": 0,
            "converged": True,
            "beta_realized": 0.0,
            "max_abs_w": 0.0,
            "max_sector_gross": 0.0,
            "objective": 0.0,
            "cvar_95": 0.0,
            "turnover_l1": 0.0,
        }

    cov_m = np.asarray(cov, dtype=np.float64)
    if cov_m.shape != (n, n):
        raise ValueError(f"cov shape {cov_m.shape} incompatible with mu length {n}")
    cov_sym = 0.5 * (cov_m + cov_m.T)

    if w_prev is None:
        wp = np.zeros(n, dtype=np.float64)
    else:
        wp = np.nan_to_num(np.asarray(w_prev, dtype=np.float64).reshape(-1), nan=0.0)
        if wp.size != n:
            raise ValueError(f"w_prev length {wp.size} != mu length {n}")

    if np.ndim(pos_cap) == 0:
        pos_cap_vec = np.full(n, max(0.0, float(pos_cap)), dtype=np.float64)
    else:
        pos_cap_vec = np.maximum(0.0, np.asarray(pos_cap, dtype=np.float64).reshape(-1))
        if pos_cap_vec.size != n:
            raise ValueError(f"pos_cap length {pos_cap_vec.size} != mu length {n}")

    beta_v: FloatArray | None = None
    if beta_spy is not None:
        beta_v = np.nan_to_num(np.asarray(beta_spy, dtype=np.float64).reshape(-1), nan=0.0)
        if beta_v.size != n:
            raise ValueError(f"beta_spy length {beta_v.size} != mu length {n}")

    sector_groups = _build_sector_groups(sector_ids, n)
    use_cvar = float(eta) > 0.0 and scenarios is not None and scenarios.shape[0] >= 5
    scen_m: FloatArray | None = None
    if use_cvar and scenarios is not None:
        scen_m = np.nan_to_num(np.asarray(scenarios, dtype=np.float64), nan=0.0)
        if scen_m.shape[1] != n:
            raise ValueError(f"scenarios width {scen_m.shape[1]} != asset count {n}")

    ra = max(1e-8, float(risk_aversion))
    q_mat = ra * cov_sym
    kap = max(0.0, float(kappa))
    eta_f = float(eta) if use_cvar else 0.0
    b_cap = max(0.0, float(beta_cap))
    s_cap = max(0.0, float(sector_cap))

    # Scale-aware initial ADMM penalty rho (balances quadratic curvature & L1 turnover kink)
    q_diag_mean = float(np.mean(np.diag(q_mat)))
    mu_rms = float(np.linalg.norm(mu_v)) / max(1.0, math.sqrt(float(n)))
    rho = max(1e-4, min(1e3, max(2.5 * q_diag_mean, 0.5 * kap, 0.1 * mu_rms)))
    alpha_kkt = 1.0 / max(1e-4, q_diag_mean + rho)

    # Pre-factor Cholesky for quadratic-only x1 updates
    chol: FloatArray | None = None
    chol_rho = -1.0

    def _solve_x1_quad(center: FloatArray) -> FloatArray:
        nonlocal chol, chol_rho
        if chol is None or abs(chol_rho - rho) > 1e-12:
            a_mat = q_mat + float(rho) * np.eye(n, dtype=np.float64)
            chol = np.linalg.cholesky(a_mat)
            chol_rho = float(rho)
        rhs = mu_v + float(rho) * center
        y = np.linalg.solve(chol, rhs)
        return np.asarray(np.linalg.solve(chol.T, y), dtype=np.float64)

    # Warm start at constrained previous weights
    x_bar = _project_constraints_dykstra(wp, pos_cap_vec, sector_groups, s_cap, beta_v, b_cap)
    x1 = x_bar.copy()
    x2 = x_bar.copy()
    x3 = x_bar.copy()
    u1 = np.zeros(n, dtype=np.float64)
    u2 = np.zeros(n, dtype=np.float64)
    u3 = np.zeros(n, dtype=np.float64)

    r_pri = math.inf
    r_dual = math.inf
    kkt_res = math.inf
    converged = False
    n_iters = 0

    # Proper smooth-CVaR conditioning (use exact BB subproblem solver when eta > 0)
    cvar_lip_est = 0.0
    if use_cvar and scen_m is not None:
        scen_norm_sq = float(np.sum(scen_m * scen_m)) / max(1.0, float(scen_m.shape[0]))
        cvar_lip_est = eta_f * scen_norm_sq / max(1e-6, 4.0 * cvar_smooth * (1.0 - cvar_alpha))
        rho = max(rho, min(5e2, 0.25 * cvar_lip_est))
        alpha_kkt = 1.0 / max(1e-4, q_diag_mean + rho)

    for it in range(1, max(1, int(max_iter)) + 1):
        n_iters = it
        if use_cvar and scen_m is not None:
            x1 = _solve_smooth_subproblem_cvar(
                x1,
                q_mat,
                mu_v,
                x_bar - u1,
                rho,
                eta_f,
                scen_m,
                cvar_alpha=cvar_alpha,
                cvar_smooth=cvar_smooth,
                max_inner=12,
            )
        else:
            x1 = _solve_x1_quad(x_bar - u1)

        x2 = wp + _soft_threshold(x_bar - u2 - wp, kap / rho) if kap > 0.0 else x_bar - u2

        x3 = _project_constraints_dykstra(
            x_bar - u3, pos_cap_vec, sector_groups, s_cap, beta_v, b_cap
        )

        x_bar_new = (x1 + x2 + x3) / 3.0
        u1 += x1 - x_bar_new
        u2 += x2 - x_bar_new
        u3 += x3 - x_bar_new

        r_pri = math.sqrt(
            float(np.sum((x1 - x_bar_new) ** 2))
            + float(np.sum((x2 - x_bar_new) ** 2))
            + float(np.sum((x3 - x_bar_new) ** 2))
        )
        r_dual = math.sqrt(3.0) * rho * float(np.linalg.norm(x_bar_new - x_bar))
        x_bar = x_bar_new

        if r_pri <= tol and r_dual <= tol:
            # Verify true KKT optimality residual (dual multipliers lam_i = rho * u_i)
            lam1 = rho * u1
            lam2 = rho * u2
            lam3 = rho * u3
            grad_f = (q_mat @ x1) - mu_v
            if use_cvar and scen_m is not None:
                _, g_cvar = _cvar_smooth_val_grad(x1, scen_m, alpha=cvar_alpha, smooth=cvar_smooth)
                grad_f = grad_f + eta_f * g_cvar
            res1 = float(np.linalg.norm(grad_f + lam1))
            if kap > 0.0:
                p2 = wp + _soft_threshold((x2 - alpha_kkt * lam2) - wp, alpha_kkt * kap)
                res2 = float(np.linalg.norm(x2 - p2) / alpha_kkt)
            else:
                res2 = float(np.linalg.norm(lam2))
            p3 = _project_constraints_dykstra(
                x3 - alpha_kkt * lam3, pos_cap_vec, sector_groups, s_cap, beta_v, b_cap
            )
            res3 = float(np.linalg.norm(x3 - p3) / alpha_kkt)
            kkt_res = math.sqrt(res1 * res1 + res2 * res2 + res3 * res3 + r_pri * r_pri)
            if kkt_res <= max(tol * 20.0, 1e-5):
                converged = True
                break

        # Adaptive residual balancing (Boyd et al. 2011) during warm-up only (prevents kink cycling)
        if it % 10 == 0 and it <= 200:
            if r_pri > 10.0 * r_dual and rho < 1e4:
                rho *= 2.0
                u1 *= 0.5
                u2 *= 0.5
                u3 *= 0.5
            elif r_dual > 10.0 * r_pri and rho > 1e-5:
                rho *= 0.5
                u1 *= 2.0
                u2 *= 2.0
                u3 *= 2.0
            alpha_kkt = 1.0 / max(1e-4, q_diag_mean + rho)

    if not converged:
        lam1 = rho * u1
        lam2 = rho * u2
        lam3 = rho * u3
        grad_f = (q_mat @ x1) - mu_v
        if use_cvar and scen_m is not None:
            _, g_cvar = _cvar_smooth_val_grad(x1, scen_m, alpha=cvar_alpha, smooth=cvar_smooth)
            grad_f = grad_f + eta_f * g_cvar
        res1 = float(np.linalg.norm(grad_f + lam1))
        if kap > 0.0:
            p2 = wp + _soft_threshold((x2 - alpha_kkt * lam2) - wp, alpha_kkt * kap)
            res2 = float(np.linalg.norm(x2 - p2) / alpha_kkt)
        else:
            res2 = float(np.linalg.norm(lam2))
        p3 = _project_constraints_dykstra(
            x3 - alpha_kkt * lam3, pos_cap_vec, sector_groups, s_cap, beta_v, b_cap
        )
        res3 = float(np.linalg.norm(x3 - p3) / alpha_kkt)
        kkt_res = math.sqrt(res1 * res1 + res2 * res2 + res3 * res3 + r_pri * r_pri)

    # Return strictly feasible point x3
    w_opt = x3.copy()
    beta_real = float(np.dot(beta_v, w_opt)) if beta_v is not None else 0.0
    max_abs = float(np.max(np.abs(w_opt)))
    max_sec = 0.0
    for idx in sector_groups:
        max_sec = max(max_sec, float(np.sum(np.abs(w_opt[idx]))))

    cvar_val = 0.0
    if use_cvar and scen_m is not None:
        cvar_val, _ = _cvar_smooth_val_grad(w_opt, scen_m, alpha=cvar_alpha, smooth=cvar_smooth)
    to_l1 = float(np.sum(np.abs(w_opt - wp)))
    obj = (
        0.5 * float(w_opt @ q_mat @ w_opt)
        - float(np.dot(mu_v, w_opt))
        + kap * to_l1
        + eta_f * cvar_val
    )

    diag: dict[str, Any] = {
        "kkt_residual": float(kkt_res),
        "primal_residual": float(r_pri),
        "dual_residual": float(r_dual),
        "n_iters": int(n_iters),
        "converged": bool(converged),
        "beta_realized": float(beta_real),
        "max_abs_w": float(max_abs),
        "max_sector_gross": float(max_sec),
        "objective": float(obj),
        "cvar_95": float(cvar_val),
        "turnover_l1": float(to_l1),
    }
    return w_opt, diag


# ---------------------------------------------------------------------------
# 3. Data Loading (Strict Zero-2025-2026 Sealed Guard)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class EngineAData:
    """Aligned daily panel for Engine A (63 macro ETFs + 145 supply-chain stocks + ACI)."""

    split: str
    dates: NDArray[np.str_]
    symbols: NDArray[np.str_]
    asset_classes: NDArray[np.str_]
    sector_ids: IntArray
    sym_to_idx: dict[str, int]
    spy_idx: int
    tlt_idx: int
    ret_etf: FloatArray
    is_inv_etf: BoolArray
    beta_spy_etf: FloatArray
    w_e1: FloatArray
    w_e4_t3: FloatArray
    w_e4_t4: FloatArray
    w_e5_aci: FloatArray
    tickers: NDArray[np.str_]
    hedge_etfs: NDArray[np.str_]
    hedge_to_macro_idx: IntArray
    ret_stk: FloatArray
    beta_spy_stk: FloatArray
    w_e2_stk: FloatArray
    w_e2_hedge: FloatArray
    w_e3_stk: FloatArray
    w_e3_hedge: FloatArray
    w_e2_t4_stk: FloatArray
    w_e2_t4_hedge: FloatArray
    w_e3_t4_stk: FloatArray
    w_e3_t4_hedge: FloatArray
    aci_width_ratio_mkt: FloatArray
    aci_coverage_fraction: float


def _load_etf_asset_classes(
    symbols: NDArray[np.str_], split: str
) -> tuple[NDArray[np.str_], IntArray]:
    filters: list[tuple[str, str, str]] | None = None
    if split not in _SEALED_SPLITS:
        filters = [("date", "<", SEALED_START_DATE.isoformat())]
    tbl = pq.read_table(MACRO_PARQUET_PATH, columns=["symbol", "asset_class"], filters=filters)
    syms_l = tbl["symbol"].to_pylist()
    acs_l = tbl["asset_class"].to_pylist()
    mapping: dict[str, str] = {}
    for s_val, ac_val in zip(syms_l, acs_l, strict=True):
        if s_val not in mapping:
            mapping[str(s_val)] = str(ac_val)
    ac_to_id = {ac: i for i, ac in enumerate(ASSET_CLASS_ORDER)}
    acs = np.asarray([mapping.get(str(s), "unknown") for s in symbols], dtype=str)
    sids = np.asarray([ac_to_id.get(str(ac), len(ac_to_id)) for ac in acs], dtype=np.int64)
    return acs, sids


def _load_aligned_aci_ratio(
    dates: NDArray[np.str_],
    rv5_rv22_fallback: FloatArray,
    *,
    split: str,
    aci_parquet_path: Path = ENGINE_D_ACI_PARQUET,
) -> tuple[FloatArray, float]:
    """Load causal market-wide ``aci_width_ratio_mkt`` aligned to ``dates``.

    Falls back strictly causally to SPY ``rv_5d / rv_22d`` on early warmup dates
    before Engine D's OOS start (2014-06-30) or if the ACI parquet is unavailable
    for a future sealed run.
    """
    n_t = int(dates.size)
    out = np.where(np.isfinite(rv5_rv22_fallback), np.clip(rv5_rv22_fallback, 0.5, 3.5), 1.0)
    if not aci_parquet_path.exists():
        return out, 0.0

    filters: list[tuple[str, str, str]] | None = None
    if split not in _SEALED_SPLITS:
        filters = [("date", "<", SEALED_START_DATE.isoformat())]
    tbl = pq.read_table(aci_parquet_path, columns=["date", "aci_width_ratio_mkt"], filters=filters)
    raw_d = [str(x)[:10] for x in tbl["date"].to_pylist()]
    assert_no_sealed_access(raw_d, split=split)
    raw_r = np.asarray(tbl["aci_width_ratio_mkt"].to_numpy(zero_copy_only=False), dtype=np.float64)

    by_date: dict[str, float] = {}
    for d_s, r_v in zip(raw_d, raw_r, strict=True):
        if math.isfinite(float(r_v)) and d_s not in by_date:
            by_date[d_s] = float(np.clip(r_v, 0.4, 3.5))

    # Forward-fill strictly causally from last known published ratio
    n_matched = 0
    last_val: float | None = None
    for t in range(n_t):
        d_s = str(dates[t])
        if d_s in by_date:
            last_val = by_date[d_s]
            out[t] = last_val
            n_matched += 1
        elif last_val is not None:
            out[t] = last_val
    return out, float(n_matched) / float(max(1, n_t))


def load_engine_a_data(
    *,
    split: str = "DEV_VAL_ESCALATION",
    aci_override: FloatArray | None = None,
    aci_parquet_path: Path = ENGINE_D_ACI_PARQUET,
    frozen_alpha: float | None = None,
) -> EngineAData:
    """Load all sleeve weight matrices & return panels cleanly for any authorized split.

    For DEV/VAL splits, loads cached Wave 2A NPZs for fast execution while recomputing
    ``E5`` with Engine D's actual ``aci_width_ratio_mkt``. For ``SEALED_TEST_2025_2026``
    or ``STITCHED_OOF_2010_2026``, dynamically invokes Wave 2A sleeve builders.
    """
    is_sealed = split in _SEALED_SPLITS
    use_cached = (
        not is_sealed and MACRO_SLEEVES_NPZ_PATH.exists() and MICRO_SLEEVES_NPZ_PATH.exists()
    )

    macro_panel = load_macro_panel(split=split, parquet_path=MACRO_PARQUET_PATH)
    beta_spy_macro = compute_rolling_spy_beta(macro_panel.ret_1d_lag, macro_panel.spy_idx)

    if aci_override is not None:
        if aci_override.shape[0] != macro_panel.dates.size:
            raise ValueError("aci_override length mismatch with macro panel dates")
        aci_mkt = np.where(np.isfinite(aci_override), aci_override, 1.0)
        aci_cov = float(np.mean(np.isfinite(aci_override)))
    else:
        aci_mkt, aci_cov = _load_aligned_aci_ratio(
            macro_panel.dates,
            macro_panel.rv5_rv22_ratio_spy,
            split=split,
            aci_parquet_path=aci_parquet_path,
        )

    if use_cached:
        mz = np.load(MACRO_SLEEVES_NPZ_PATH, allow_pickle=False)
        dates = mz["dates"].astype(str)
        assert_no_sealed_access(dates, split=split)
        symbols = mz["symbols"].astype(str)
        ret_etf = mz["ret_matrix"].astype(np.float64)
        is_inv_etf = mz["is_investable"].astype(bool)
        beta_spy_etf = mz["beta_spy_matrix"].astype(np.float64)
        w_e1 = mz["weights_e1"].astype(np.float64)
        w_e4_t3 = mz["weights_e4_t3"].astype(np.float64)
        if "weights_e4_t4" in mz.files:
            w_e4_t4 = mz["weights_e4_t4"].astype(np.float64)
        else:
            w_e4_t4 = np.zeros_like(w_e4_t3)

        # Always recompute E5 using Engine D's actual causal aci_width_ratio_mkt!
        if np.array_equal(macro_panel.dates.astype(str), dates):
            w_e5_aci = build_e5_weights(macro_panel, beta_spy_macro, aci_width_ratio_mkt=aci_mkt)
        else:
            raise ValueError("Cached macro NPZ dates mismatch live macro parquet dates")

        ez = np.load(MICRO_SLEEVES_NPZ_PATH, allow_pickle=False)
        dates_e = ez["dates"].astype(str)
        assert_no_sealed_access(dates_e, split=split)
        if not np.array_equal(dates, dates_e):
            raise ValueError("Micro sleeves NPZ dates mismatch macro sleeves NPZ dates")
        tickers = ez["tickers"].astype(str)
        hedge_etfs = ez["hedge_etfs"].astype(str)
        ret_stk = ez["equity_ret_matrix"].astype(np.float64)
        beta_spy_stk = ez["equity_beta_spy"].astype(np.float64)
        w_e2_stk = ez["e2_stock_weights"].astype(np.float64)
        w_e2_hedge = ez["e2_hedge_weights"].astype(np.float64)
        w_e3_stk = ez["e3_stock_weights"].astype(np.float64)
        w_e3_hedge = ez["e3_hedge_weights"].astype(np.float64)
        if "e2_t4_stock_weights" in ez.files:
            w_e2_t4_stk = ez["e2_t4_stock_weights"].astype(np.float64)
            w_e2_t4_hedge = ez["e2_t4_hedge_weights"].astype(np.float64)
        else:
            w_e2_t4_stk = np.zeros_like(w_e2_stk)
            w_e2_t4_hedge = np.zeros_like(w_e2_hedge)
        if "e3_t4_stock_weights" in ez.files:
            w_e3_t4_stk = ez["e3_t4_stock_weights"].astype(np.float64)
            w_e3_t4_hedge = ez["e3_t4_hedge_weights"].astype(np.float64)
        else:
            w_e3_t4_stk = np.zeros_like(w_e3_stk)
            w_e3_t4_hedge = np.zeros_like(w_e3_hedge)
    else:
        # Full dynamic build for SEALED_TEST_2025_2026 / STITCHED_OOF_2010_2026
        _, beta_spy_etf, macro_w = compute_all_sleeves(
            split=split, aci_width_ratio_mkt=aci_mkt, parquet_path=MACRO_PARQUET_PATH
        )
        dates = macro_panel.dates.astype(str)
        assert_no_sealed_access(dates, split=split)
        symbols = macro_panel.symbols.astype(str)
        ret_etf = macro_panel.ret_matrix.astype(np.float64)
        is_inv_etf = macro_panel.is_investable.astype(bool)
        w_e1 = macro_w["E1"].astype(np.float64)
        w_e4_t3 = macro_w["E4_T3"].astype(np.float64)
        w_e4_t4 = macro_w["E4_T4"].astype(np.float64)
        w_e5_aci = macro_w["E5"].astype(np.float64)

        alpha_star = frozen_alpha
        if alpha_star is None and ENGINE_B_OUT_JSON.exists():
            eb = json.loads(ENGINE_B_OUT_JSON.read_text(encoding="utf-8"))
            alpha_star = float(eb.get("frozen_alpha_dev", 1.5))
        if alpha_star is None:
            alpha_star = 1.5

        graph = load_leontief_v6(DEFAULT_FROZEN_PATH)
        panel_eq = load_panel_data(split=split)
        shocks = _load_audited_shocks(split=split)
        edgar_events = _load_edgar_events(split=split)
        e2_res = run_sleeve_e2(panel_eq, graph, shocks, alpha_frozen=alpha_star)
        e3_res = run_sleeve_e3(panel_eq, graph, edgar_events, alpha_frozen=alpha_star)
        e2_t4_res = run_sleeve_e2_t4(panel_eq, graph, shocks, alpha_frozen=alpha_star)
        e3_t4_res = run_sleeve_e3_t4(panel_eq, graph, edgar_events, alpha_frozen=alpha_star)

        eq_dates = np.asarray(panel_eq.dates, dtype=str)
        assert_no_sealed_access(eq_dates, split=split)
        if not np.array_equal(dates, eq_dates):
            # Reindex equity arrays onto macro dates safely
            date_map = {d: i for i, d in enumerate(eq_dates)}
            idx_e = np.asarray([date_map.get(d, -1) for d in dates], dtype=np.int64)
            valid_e = idx_e >= 0

            def _reindex(mat: FloatArray) -> FloatArray:
                out_m = np.zeros((dates.size, mat.shape[1]), dtype=np.float64)
                out_m[valid_e] = mat[idx_e[valid_e]]
                return out_m

            ret_stk = _reindex(panel_eq.eq_ret_close_t)
            beta_spy_stk = _reindex(panel_eq.eq_beta_spy)
            w_e2_stk = _reindex(e2_res["stock_weights"])
            w_e2_hedge = _reindex(e2_res["hedge_weights"])
            w_e3_stk = _reindex(e3_res["stock_weights"])
            w_e3_hedge = _reindex(e3_res["hedge_weights"])
            w_e2_t4_stk = _reindex(e2_t4_res["stock_weights"])
            w_e2_t4_hedge = _reindex(e2_t4_res["hedge_weights"])
            w_e3_t4_stk = _reindex(e3_t4_res["stock_weights"])
            w_e3_t4_hedge = _reindex(e3_t4_res["hedge_weights"])
        else:
            ret_stk = panel_eq.eq_ret_close_t.astype(np.float64)
            beta_spy_stk = panel_eq.eq_beta_spy.astype(np.float64)
            w_e2_stk = e2_res["stock_weights"].astype(np.float64)
            w_e2_hedge = e2_res["hedge_weights"].astype(np.float64)
            w_e3_stk = e3_res["stock_weights"].astype(np.float64)
            w_e3_hedge = e3_res["hedge_weights"].astype(np.float64)
            w_e2_t4_stk = e2_t4_res["stock_weights"].astype(np.float64)
            w_e2_t4_hedge = e2_t4_res["hedge_weights"].astype(np.float64)
            w_e3_t4_stk = e3_t4_res["stock_weights"].astype(np.float64)
            w_e3_t4_hedge = e3_t4_res["hedge_weights"].astype(np.float64)

        tickers = np.asarray(panel_eq.tickers, dtype=str)
        hedge_etfs = np.asarray(panel_eq.hedge_etfs, dtype=str)

    sym_to_idx = {str(s): i for i, s in enumerate(symbols)}
    hedge_to_macro_idx = np.asarray([sym_to_idx[str(h)] for h in hedge_etfs], dtype=np.int64)
    asset_classes, sector_ids = _load_etf_asset_classes(symbols, split)

    return EngineAData(
        split=split,
        dates=dates,
        symbols=symbols,
        asset_classes=asset_classes,
        sector_ids=sector_ids,
        sym_to_idx=sym_to_idx,
        spy_idx=sym_to_idx["SPY"],
        tlt_idx=sym_to_idx["TLT"],
        ret_etf=ret_etf,
        is_inv_etf=is_inv_etf,
        beta_spy_etf=beta_spy_etf,
        w_e1=w_e1,
        w_e4_t3=w_e4_t3,
        w_e4_t4=w_e4_t4,
        w_e5_aci=w_e5_aci,
        tickers=tickers,
        hedge_etfs=hedge_etfs,
        hedge_to_macro_idx=hedge_to_macro_idx,
        ret_stk=ret_stk,
        beta_spy_stk=beta_spy_stk,
        w_e2_stk=w_e2_stk,
        w_e2_hedge=w_e2_hedge,
        w_e3_stk=w_e3_stk,
        w_e3_hedge=w_e3_hedge,
        w_e2_t4_stk=w_e2_t4_stk,
        w_e2_t4_hedge=w_e2_t4_hedge,
        w_e3_t4_stk=w_e3_t4_stk,
        w_e3_t4_hedge=w_e3_t4_hedge,
        aci_width_ratio_mkt=aci_mkt,
        aci_coverage_fraction=aci_cov,
    )


# ---------------------------------------------------------------------------
# 4. Sleeve Returns, 5x5 Correlation Matrix & Benchmarks
# ---------------------------------------------------------------------------


def _sleeve_net_returns(
    w_etf: FloatArray,
    ret_etf: FloatArray,
    *,
    w_stk: FloatArray | None = None,
    ret_stk: FloatArray | None = None,
    rt_bps: float = RT_BPS_BASE,
) -> tuple[FloatArray, FloatArray]:
    gross = np.sum(w_etf * ret_etf, axis=1)
    prev_etf = np.vstack([np.zeros((1, w_etf.shape[1]), dtype=np.float64), w_etf[:-1]])
    to_l1 = np.sum(np.abs(w_etf - prev_etf), axis=1)
    if w_stk is not None and ret_stk is not None:
        gross = gross + np.sum(w_stk * ret_stk, axis=1)
        prev_stk = np.vstack([np.zeros((1, w_stk.shape[1]), dtype=np.float64), w_stk[:-1]])
        to_l1 = to_l1 + np.sum(np.abs(w_stk - prev_stk), axis=1)
    net = gross - (0.5 * float(rt_bps) * 1e-4) * to_l1
    return net, to_l1


def _embed_hedge_weights(
    w_hedge: FloatArray, hedge_to_macro_idx: IntArray, n_macro: int
) -> FloatArray:
    out = np.zeros((w_hedge.shape[0], n_macro), dtype=np.float64)
    for j, m_idx in enumerate(hedge_to_macro_idx):
        out[:, int(m_idx)] += w_hedge[:, j]
    return out


def compute_5x5_corr(
    ret_dict: dict[str, FloatArray],
    mask: BoolArray,
) -> dict[str, dict[str, float]]:
    names = list(ret_dict.keys())
    mat = np.column_stack([ret_dict[k][mask] for k in names])
    # Protect against zero-variance columns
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


def build_benchmarks(data: EngineAData) -> dict[str, FloatArray]:
    """Build causal benchmarks: SPY B&H, 60/40 (SPY/TLT monthly rebal), EW Risk Parity."""
    n_t, n_s = data.ret_etf.shape
    spy_r = data.ret_etf[:, data.spy_idx].copy()
    tlt_r = data.ret_etf[:, data.tlt_idx].copy()

    # 60/40 monthly rebalanced (strictly causal)
    w_6040 = np.zeros((n_t, 2), dtype=np.float64)
    cur_s, cur_t = 0.60, 0.40
    for t in range(n_t):
        if t > 0 and str(data.dates[t])[:7] != str(data.dates[t - 1])[:7]:
            cur_s, cur_t = 0.60, 0.40
        w_6040[t, 0] = cur_s
        w_6040[t, 1] = cur_t
        eq_s = cur_s * (1.0 + spy_r[t])
        eq_t = cur_t * (1.0 + tlt_r[t])
        tot = max(1e-12, eq_s + eq_t)
        cur_s, cur_t = eq_s / tot, eq_t / tot
    r_6040 = w_6040[:, 0] * spy_r + w_6040[:, 1] * tlt_r

    # Equal-Weight Risk Parity using strictly causal t-1 22d realized vol across investable ETFs
    w_rp = np.zeros((n_t, n_s), dtype=np.float64)
    for t in range(n_t):
        if t < 22:
            inv_mask = data.is_inv_etf[t]
            cnt = int(np.sum(inv_mask))
            if cnt > 0:
                w_rp[t, inv_mask] = 1.0 / float(cnt)
            continue
        hist = data.ret_etf[t - 22 : t]
        vols = np.std(hist, axis=0, ddof=1) * math.sqrt(252.0)
        ok = data.is_inv_etf[t] & np.isfinite(vols) & (vols > 0.02)
        if not np.any(ok):
            continue
        inv_v = 1.0 / vols[ok]
        w_rp[t, ok] = inv_v / float(np.sum(inv_v))
    r_rp_net25, _ = _sleeve_net_returns(w_rp, data.ret_etf, rt_bps=RT_BPS_BASE)
    r_rp_gross = np.sum(w_rp * data.ret_etf, axis=1)

    return {
        "SPY_BH": spy_r,
        "B60_40": r_6040,
        "EW_RISK_PARITY_GROSS": r_rp_gross,
        "EW_RISK_PARITY_NET25": r_rp_net25,
    }


# ---------------------------------------------------------------------------
# 5. Strictly Causal Meta-Allocator & Engine A Escalation Tiers (T1, T2, T3)
# ---------------------------------------------------------------------------


def _causal_sleeve_weights(
    sleeve_rets_25: dict[str, FloatArray],
    sleeve_names: list[str],
    *,
    prior_budgets: dict[str, float],
    lookback: int = META_LOOKBACK,
    corr_prune: float = CORR_PRUNE_THRESHOLD,
    gate_negative_edge: bool = True,
    gate_macro_sleeves: bool = True,
    smooth_span: float = 10.0,
) -> FloatArray:
    """Strictly causal trailing-252d inverse-vol x shrinkage-Sharpe meta-allocator.

    Uses only returns ``[max(0, t - lookback) .. t - 1]`` — ZERO look-ahead.
    - Prunes/downweights any sleeve with pairwise correlation ``> corr_prune``
      against a higher-trailing-Sharpe sleeve.
    - For ``gate_negative_edge=True``, multiplies budget by ``clip(sr_shrunk / 0.35, 0, 1.5)``
      so persistent negative-net-edge churn sleeves (e.g. raw E2/E3 at 25 bps)
      are cleanly shrunk toward zero rather than destroying portfolio Sharpe.
    - Applies slow causal EMA smoothing to prevent meta-allocation whipsaw turnover.
    """
    n_t = sleeve_rets_25[sleeve_names[0]].size
    n_k = len(sleeve_names)
    mat = np.column_stack([sleeve_rets_25[k] for k in sleeve_names])
    priors = np.asarray([prior_budgets[k] for k in sleeve_names], dtype=np.float64)
    priors /= max(1e-12, float(np.sum(priors)))

    alloc = np.zeros((n_t, n_k), dtype=np.float64)
    alpha_ema = 2.0 / (float(smooth_span) + 1.0)
    cur = priors.copy()
    # Micro-event sleeves (E2, E3, E2_T4, E3_T4) start at 0 until positive causal net edge
    for j, name in enumerate(sleeve_names):
        if name in ("E2", "E3", "E2_T4", "E3_T4"):
            cur[j] = 0.0
    if float(np.sum(cur)) > 1e-12:
        cur /= float(np.sum(cur))

    for t in range(n_t):
        if t < 63:
            alloc[t] = cur
            continue
        start = max(0, t - lookback)
        hist = mat[start:t]
        n_obs = float(hist.shape[0])
        means = np.mean(hist, axis=0)
        stds = np.std(hist, axis=0, ddof=1)
        vols = np.maximum(stds * math.sqrt(252.0), 0.025)
        sr_raw = np.divide(means, stds, out=np.zeros_like(means), where=stds > 1e-12) * math.sqrt(
            252.0
        )
        # James-Stein-like shrinkage toward 0 using sample length
        shrink = n_obs / (n_obs + 126.0)
        sr_sh = sr_raw * shrink

        # Pairwise correlation pruning (strictly causal)
        prune_mult = np.ones(n_k, dtype=np.float64)
        if n_k >= 2 and hist.shape[0] >= 63:
            ok = stds > 1e-12
            if int(np.sum(ok)) >= 2:
                corr = np.eye(n_k, dtype=np.float64)
                idx_ok = np.flatnonzero(ok)
                corr[np.ix_(idx_ok, idx_ok)] = np.asarray(
                    np.corrcoef(hist[:, idx_ok], rowvar=False), dtype=np.float64
                )
                for i in range(n_k):
                    for j in range(i + 1, n_k):
                        if float(corr[i, j]) > corr_prune:
                            if sr_sh[i] >= sr_sh[j]:
                                prune_mult[j] *= 0.25
                            else:
                                prune_mult[i] *= 0.25

        # Inverse-vol x prior x causal positive-edge gate
        target_vol = 0.06
        inv_vol = np.clip(target_vol / vols, 0.25, 1.75)
        if gate_negative_edge:
            # Smooth positive-edge multiplier: 0 when trailing shrunk SR <= 0, ramps smoothly to 1.0
            edge_mult = np.clip(sr_sh / 0.35, 0.0, 1.40)
            for j, name in enumerate(sleeve_names):
                if name in ("E2", "E3", "E2_T4", "E3_T4"):
                    # Always gate micro-event satellites honestly on trailing net edge
                    continue
                if not gate_macro_sleeves:
                    # Causal inverse-vol ERC on orthogonal macro pillars (avoids buy-high/sell-low)
                    edge_mult[j] = 1.0
                elif name == "E5":
                    # Crisis tail sleeve retains a small structural floor in calm bull markets
                    edge_mult[j] = max(edge_mult[j], 0.35)
                elif name in ("E1", "E4_T3", "E4_T4") and float(np.sum(edge_mult)) < 1e-6:
                    edge_mult[j] = 0.5
        else:
            edge_mult = np.ones(n_k, dtype=np.float64)

        raw = priors * inv_vol * prune_mult * edge_mult
        raw_sum = float(np.sum(raw))
        if raw_sum > 1e-12:
            # Preserve cash/de-risking when trailing edge shrinks below prior strength
            eff_scale = min(1.0, raw_sum)
            tgt = (raw / raw_sum) * eff_scale
        else:
            tgt = np.zeros(n_k, dtype=np.float64)

        # Update only weekly (every 5 trading days) with EMA smoothing for low turnover
        if t % 5 == 0:
            cur = (1.0 - alpha_ema) * cur + alpha_ema * tgt
        alloc[t] = cur

    return alloc


def run_engine_a_tier(
    data: EngineAData,
    tier: str,
    *,
    kappa_one_way: float = ONE_WAY_COST_25,
    risk_aversion: float = 5.0,
    eta_cvar: float = 0.0,
    use_aci_throttle: bool = False,
    use_dd_governor: bool = False,
    target_port_vol: float | None = None,
    max_gross_target: float = 2.5,
    max_vt_scale: float = 1.8,
    spy_as_beta_hedge: bool = False,
    spy_hedge_cap: float = 0.60,
    pos_cap_etf: float = ETF_POS_CAP,
    pos_cap_stk: float = STOCK_POS_CAP,
    beta_cap: float = PORTFOLIO_BETA_CAP,
    sector_cap: float = SECTOR_GROSS_CAP,
    rebal_k: int = 5,
    n_trials_cum: int = HYPOTHETICAL_N_TRIALS,
    delist_draws: int = 500,
    precomputed_covs: dict[int, FloatArray] | None = None,
) -> dict[str, Any]:
    """Run one Engine A escalation tier cleanly via full 63-ETF Convex QP (ADMM).

    Uses exact **annualized** institutional utility units so ``kappa_one_way = 0.00125``
    corresponds directly to ``25 bps`` round-trip cost:
        ``Sigma_ann = 252.0 * ledoit_wolf_ewma_cov(ret_etf[t-126:t])``
        ``mu_ann    = risk_aversion * Sigma_ann @ w_tgt_t``
        ``scen_ann  = sqrt(252.0) * ret_etf[t-60:t]``
    """
    assert_no_sealed_access(data.dates, split=data.split)
    n_t, n_s = data.ret_etf.shape
    n_m = data.ret_stk.shape[1]

    # Build individual sleeve net-25bps return series for strictly causal meta-allocation
    r_e1_25, _ = _sleeve_net_returns(data.w_e1, data.ret_etf, rt_bps=RT_BPS_BASE)
    r_e4_25, _ = _sleeve_net_returns(data.w_e4_t3, data.ret_etf, rt_bps=RT_BPS_BASE)
    r_e4_t4_25, _ = _sleeve_net_returns(data.w_e4_t4, data.ret_etf, rt_bps=RT_BPS_BASE)
    r_e5_25, _ = _sleeve_net_returns(data.w_e5_aci, data.ret_etf, rt_bps=RT_BPS_BASE)
    w_e2_h_emb = _embed_hedge_weights(data.w_e2_hedge, data.hedge_to_macro_idx, n_s)
    w_e3_h_emb = _embed_hedge_weights(data.w_e3_hedge, data.hedge_to_macro_idx, n_s)
    w_e2_t4_h_emb = _embed_hedge_weights(data.w_e2_t4_hedge, data.hedge_to_macro_idx, n_s)
    w_e3_t4_h_emb = _embed_hedge_weights(data.w_e3_t4_hedge, data.hedge_to_macro_idx, n_s)
    r_e2_25, _ = _sleeve_net_returns(
        w_e2_h_emb, data.ret_etf, w_stk=data.w_e2_stk, ret_stk=data.ret_stk, rt_bps=RT_BPS_BASE
    )
    r_e3_25, _ = _sleeve_net_returns(
        w_e3_h_emb, data.ret_etf, w_stk=data.w_e3_stk, ret_stk=data.ret_stk, rt_bps=RT_BPS_BASE
    )
    r_e2_t4_25, _ = _sleeve_net_returns(
        w_e2_t4_h_emb,
        data.ret_etf,
        w_stk=data.w_e2_t4_stk,
        ret_stk=data.ret_stk,
        rt_bps=RT_BPS_BASE,
    )
    r_e3_t4_25, _ = _sleeve_net_returns(
        w_e3_t4_h_emb,
        data.ret_etf,
        w_stk=data.w_e3_t4_stk,
        ret_stk=data.ret_stk,
        rt_bps=RT_BPS_BASE,
    )

    sleeve_rets_map = {
        "E1": r_e1_25,
        "E2": r_e2_25,
        "E3": r_e3_25,
        "E4_T3": r_e4_25,
        "E2_T4": r_e2_t4_25,
        "E3_T4": r_e3_t4_25,
        "E4_T4": r_e4_t4_25,
        "E5": r_e5_25,
    }

    if tier == "T1":
        sleeve_names = ["E1", "E4_T3"]
        prior_budgets = {"E1": 0.55, "E4_T3": 0.45}
    elif tier == "T2":
        sleeve_names = ["E1", "E4_T3", "E2", "E3"]
        prior_budgets = {"E1": 0.45, "E4_T3": 0.35, "E2": 0.10, "E3": 0.10}
    elif tier == "T3":
        sleeve_names = ["E1", "E4_T3", "E2", "E3", "E5"]
        prior_budgets = {"E1": 0.40, "E4_T3": 0.28, "E2": 0.06, "E3": 0.06, "E5": 0.20}
    elif tier == "T4":
        sleeve_names = ["E1", "E4_T4", "E2_T4", "E3_T4", "E5"]
        prior_budgets = {"E1": 0.36, "E4_T4": 0.34, "E2_T4": 0.06, "E3_T4": 0.06, "E5": 0.18}
    else:
        raise ValueError(f"Unknown Engine A tier: {tier!r}")

    meta_alloc = _causal_sleeve_weights(
        sleeve_rets_map,
        sleeve_names,
        prior_budgets=prior_budgets,
        lookback=META_LOOKBACK,
        corr_prune=CORR_PRUNE_THRESHOLD,
        gate_negative_edge=True,
        gate_macro_sleeves=(tier != "T4"),
        smooth_span=10.0,
    )
    name_to_col = {k: i for i, k in enumerate(sleeve_names)}

    # Assemble raw target ETF weights + single-stock weights (with hard 0.03 cap)
    w_raw_etf = np.zeros((n_t, n_s), dtype=np.float64)
    w_stk = np.zeros((n_t, n_m), dtype=np.float64)
    for name in sleeve_names:
        a = meta_alloc[:, name_to_col[name]]
        if name == "E1":
            w_raw_etf += a[:, None] * data.w_e1
        elif name == "E4_T3":
            w_raw_etf += a[:, None] * data.w_e4_t3
        elif name == "E4_T4":
            w_raw_etf += a[:, None] * data.w_e4_t4
        elif name == "E5":
            w_raw_etf += a[:, None] * data.w_e5_aci
        elif name == "E2":
            w_raw_etf += a[:, None] * w_e2_h_emb
            w_stk += a[:, None] * data.w_e2_stk
        elif name == "E3":
            w_raw_etf += a[:, None] * w_e3_h_emb
            w_stk += a[:, None] * data.w_e3_stk
        elif name == "E2_T4":
            w_raw_etf += a[:, None] * w_e2_t4_h_emb
            w_stk += a[:, None] * data.w_e2_t4_stk
        elif name == "E3_T4":
            w_raw_etf += a[:, None] * w_e3_t4_h_emb
            w_stk += a[:, None] * data.w_e3_t4_stk

    # Scale raw ETF target to institutional leverage compatible with box/sector caps
    w_raw_etf = np.where(data.is_inv_etf, w_raw_etf, 0.0)
    w_stk = np.clip(w_stk, -pos_cap_stk, pos_cap_stk)

    # Pre-allocate outputs
    w_etf = np.zeros((n_t, n_s), dtype=np.float64)
    w_stk_exec = np.zeros((n_t, n_m), dtype=np.float64)
    kkt_hist = np.zeros(n_t, dtype=np.float64)
    beta_hist = np.zeros(n_t, dtype=np.float64)
    beta_rebal_hist = np.zeros(n_t, dtype=np.float64)
    is_rebal_hist = np.zeros(n_t, dtype=bool)
    max_w_hist = np.zeros(n_t, dtype=np.float64)
    max_sec_hist = np.zeros(n_t, dtype=np.float64)
    conv_hist = np.zeros(n_t, dtype=bool)
    dd_mult_hist = np.ones(n_t, dtype=np.float64)
    aci_mult_hist = np.ones(n_t, dtype=np.float64)
    vt_scale_hist = np.ones(n_t, dtype=np.float64)

    # Daily causal QP loop (re-estimates covariance weekly, solves QP cleanly)
    w_prev_etf = np.zeros(n_s, dtype=np.float64)
    w_prev_stk = np.zeros(n_m, dtype=np.float64)
    eq_curve = 1.0
    eq_peak = 1.0
    dd_mult_cur = 1.0
    vt_scale_cur = 1.0

    # Build QP sector_ids: optionally treat SPY as the portfolio beta-hedge overlay
    # (excluded from single-name alpha cap 0.12 and asset-class L1 cap 0.30)
    qp_sector_ids = data.sector_ids.copy()
    if spy_as_beta_hedge:
        qp_sector_ids[data.spy_idx] = -1

    last_cov: FloatArray | None = None
    for t in range(n_t):
        # Strictly causal ACI width throttle (scales non-E5 offensive exposure when ACI spikes)
        aci_m = 1.0
        if use_aci_throttle:
            ratio_t = float(data.aci_width_ratio_mkt[t])
            aci_m = float(np.clip(1.0 - 0.28 * max(0.0, ratio_t - 1.25), 0.55, 1.0))
        aci_mult_hist[t] = aci_m

        # Strictly causal drawdown governor (uses equity realized through t-1 ONLY)
        if use_dd_governor:
            dd_t = max(0.0, 1.0 - eq_curve / max(1e-12, eq_peak))
            dd_tgt = 1.0 if dd_t <= 0.05 else max(0.35, 1.0 - (dd_t - 0.05) / 0.1 * 0.65)
            # Fast de-risking, smooth recovery
            alpha_dd = 0.35 if dd_tgt < dd_mult_cur else 0.10
            dd_mult_cur = (1.0 - alpha_dd) * dd_mult_cur + alpha_dd * dd_tgt
        dd_mult_hist[t] = dd_mult_cur

        # Separate crisis-alpha sleeve E5 from offensive throttle so shield works in drawdowns!
        w_e5_t = (
            meta_alloc[t, name_to_col["E5"]] * data.w_e5_aci[t]
            if "E5" in name_to_col
            else np.zeros(n_s, dtype=np.float64)
        )
        w_off_t = w_raw_etf[t] - w_e5_t
        risk_mult = aci_m * dd_mult_cur
        w_tgt_t = risk_mult * w_off_t + w_e5_t
        w_stk_t = risk_mult * w_stk[t]

        if t < 20:
            w_etf[t] = 0.0
            w_stk_exec[t] = 0.0
            continue

        # Update annualized Ledoit-Wolf + dual EWMA covariance strictly using returns <= t-1
        if precomputed_covs is not None and t in precomputed_covs:
            last_cov = precomputed_covs[t]
        elif last_cov is None or t % 5 == 0:
            cov_start = max(0, t - COV_LOOKBACK)
            last_cov = 252.0 * ledoit_wolf_ewma_cov(
                data.ret_etf[cov_start:t], lookback=COV_LOOKBACK
            )
        cov_t = last_cov

        # Enforce investability mask cleanly by zeroing pos_cap for un-investable ETFs
        pos_cap_vec = np.where(data.is_inv_etf[t], float(pos_cap_etf), 0.0)
        if spy_as_beta_hedge and data.is_inv_etf[t, data.spy_idx]:
            pos_cap_vec[data.spy_idx] = float(spy_hedge_cap)
        beta_t = np.where(data.is_inv_etf[t], data.beta_spy_etf[t], 0.0)
        w_tgt_t = np.where(data.is_inv_etf[t], w_tgt_t, 0.0)

        # Causal portfolio-level volatility targeting (scales combined target toward target_vol)
        if target_port_vol is not None and target_port_vol > 0.0:
            gross_raw = float(np.sum(np.abs(w_tgt_t)))
            if gross_raw > 1e-6:
                ex_ante_var = float(w_tgt_t @ cov_t @ w_tgt_t)
                ex_ante_vol = math.sqrt(max(ex_ante_var, 1e-8))
                max_scale_g = min(float(max_vt_scale), float(max_gross_target) / gross_raw)
                vt_tgt = float(np.clip(target_port_vol / ex_ante_vol, 0.25, max_scale_g))
                vt_scale_cur = 0.80 * vt_scale_cur + 0.20 * vt_tgt
                vt_eff = float(min(vt_scale_cur, max_scale_g))
                w_tgt_t = w_tgt_t * vt_eff
                w_stk_t = w_stk_t * vt_eff
                vt_scale_hist[t] = vt_eff
            else:
                vt_scale_hist[t] = 1.0

        # Inverse-optimization annualized expected return mu_t = risk_aversion * Sigma_ann @ w_tgt_t
        mu_t = risk_aversion * (cov_t @ w_tgt_t)

        # Rolling 60d scenarios (annualized vol-equivalent scale) for smooth CVaR_95 penalty
        scen_t: FloatArray | None = None
        if eta_cvar > 0.0 and t >= 20:
            sc_start = max(0, t - CVAR_LOOKBACK)
            scen_t = math.sqrt(252.0) * data.ret_etf[sc_start:t]

        if t % rebal_k == 0 or t == 20:
            w_opt, diag = solve_convex_qp_admm(
                mu_t,
                cov_t,
                w_prev_etf,
                beta_spy=beta_t,
                sector_ids=qp_sector_ids,
                pos_cap=pos_cap_vec,
                beta_cap=beta_cap,
                sector_cap=sector_cap,
                risk_aversion=risk_aversion,
                kappa=kappa_one_way,
                eta=eta_cvar,
                scenarios=scen_t,
                cvar_smooth=0.03,
                max_iter=220,
                tol=1.5e-5,
            )
            w_etf[t] = w_opt
            w_stk_exec[t] = np.clip(w_stk_t, -pos_cap_stk, pos_cap_stk)
            kkt_hist[t] = float(diag["kkt_residual"])
            conv_hist[t] = bool(diag["converged"])
            max_w_hist[t] = float(diag["max_abs_w"])
            max_sec_hist[t] = float(diag["max_sector_gross"])
            beta_rebal_hist[t] = float(diag["beta_realized"])
            is_rebal_hist[t] = True
        else:
            w_etf[t] = w_prev_etf
            w_stk_exec[t] = w_prev_stk
            kkt_hist[t] = kkt_hist[t - 1]
            conv_hist[t] = conv_hist[t - 1]
            max_w_hist[t] = float(np.max(np.abs(w_etf[t])))
            max_sec_hist[t] = max_sec_hist[t - 1]

        # Realized combined ex-ante SPY beta (ETFs + single stocks)
        b_etf = float(np.dot(beta_t, w_etf[t]))
        b_stk = float(np.dot(data.beta_spy_stk[t], w_stk_exec[t]))
        beta_hist[t] = b_etf + b_stk

        # Realized day-t net return (25 bps RT) to update strictly causal DD governor for t+1
        to_etf_t = float(np.sum(np.abs(w_etf[t] - w_prev_etf)))
        to_stk_t = float(np.sum(np.abs(w_stk_exec[t] - w_prev_stk)))
        gross_t = float(np.dot(w_etf[t], data.ret_etf[t])) + float(
            np.dot(w_stk_exec[t], data.ret_stk[t])
        )
        net_t = gross_t - ONE_WAY_COST_25 * (to_etf_t + to_stk_t)
        eq_curve *= max(1e-6, 1.0 + net_t)
        if eq_curve > eq_peak:
            eq_peak = eq_curve

        w_prev_etf = w_etf[t]
        w_prev_stk = w_stk_exec[t]

    # Exact daily net return vectors at 0, 25, 50 bps RT
    r_0, to_1w = _sleeve_net_returns(
        w_etf, data.ret_etf, w_stk=w_stk_exec, ret_stk=data.ret_stk, rt_bps=0.0
    )
    r_25, _ = _sleeve_net_returns(
        w_etf, data.ret_etf, w_stk=w_stk_exec, ret_stk=data.ret_stk, rt_bps=RT_BPS_BASE
    )
    r_50, _ = _sleeve_net_returns(
        w_etf, data.ret_etf, w_stk=w_stk_exec, ret_stk=data.ret_stk, rt_bps=RT_BPS_STRESS
    )

    # +1 full trading day execution delay stress: w_delayed[t] = w[t-1]
    w_etf_del = np.vstack([np.zeros((1, n_s), dtype=np.float64), w_etf[:-1]])
    w_stk_del = np.vstack([np.zeros((1, n_m), dtype=np.float64), w_stk_exec[:-1]])
    r_25_del, _ = _sleeve_net_returns(
        w_etf_del, data.ret_etf, w_stk=w_stk_del, ret_stk=data.ret_stk, rt_bps=RT_BPS_BASE
    )

    stk_long = np.maximum(w_stk_exec, 0.0)
    bms = build_benchmarks(data)
    spy_r = bms["SPY_BH"]
    rp_r = bms["EW_RISK_PARITY_NET25"]

    windows: list[tuple[str, BoolArray]] = [
        ("DEV", data.dates <= DEV_END_DATE.isoformat()),
        (
            "VAL",
            (data.dates >= VAL_START_DATE.isoformat()) & (data.dates <= VAL_END_DATE.isoformat()),
        ),
    ]
    if data.split in _SEALED_SPLITS:
        windows.append(("SEALED", data.dates >= SEALED_START_DATE.isoformat()))
        windows.append(("FULL", np.ones(n_t, dtype=bool)))
    else:
        windows.append(("DEV_VAL", np.ones(n_t, dtype=bool)))

    scorecards: dict[str, Any] = {}
    for w_label, mask in windows:
        if not np.any(mask):
            continue
        d_sub = data.dates[mask]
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
        sr_0 = annualized_sharpe(r_0[mask])
        sr_25 = float(p25["sharpe"])
        sr_del = annualized_sharpe(r_25_del[mask])
        del_ret = (sr_del / sr_25) if abs(sr_25) > 1e-9 else 0.0
        drop3 = drop_top_k_months_retention(r_25[mask], d_sub, k=3)
        delist_mc = delisting_monte_carlo_stress(
            stk_long[mask],
            r_25[mask],
            annual_hazard=0.02,
            loss_severity=-1.0,
            n_draws=delist_draws,
            seed=42,
        )
        avg_meta = {
            nm: round(float(np.mean(meta_alloc[mask, name_to_col[nm]])), 4) for nm in sleeve_names
        }
        scorecards[w_label] = {
            "n_obs": int(np.sum(mask)),
            "gross_sharpe": round(sr_0, 4),
            "net_25bps": {k: (round(v, 5) if isinstance(v, float) else v) for k, v in p25.items()},
            "net_50bps": {k: (round(v, 5) if isinstance(v, float) else v) for k, v in p50.items()},
            "delay_1d_sharpe_25bps": round(sr_del, 4),
            "delay_1d_retention": round(del_ret, 4),
            "drop_top3m_retention": round(float(drop3["retention_ratio"]), 4),
            "drop_top3m_sr": round(float(drop3["dropped_sr"]), 4),
            "ann_turnover_1w": round(float(np.mean(to_1w[mask]) * 252.0), 4),
            "avg_gross_etf": round(float(np.mean(np.sum(np.abs(w_etf[mask]), axis=1))), 4),
            "avg_gross_stk": round(float(np.mean(np.sum(np.abs(w_stk_exec[mask]), axis=1))), 4),
            "avg_meta_alloc": avg_meta,
            "delisting_mc_500_net25": {k: round(float(v), 5) for k, v in delist_mc.items()},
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
                "max_abs_w_etf": round(float(np.max(np.abs(w_etf[mask]))), 6),
                "max_abs_w_alpha_etf": round(
                    float(
                        np.max(
                            np.abs(
                                np.delete(w_etf[mask], data.spy_idx, axis=1)
                                if spy_as_beta_hedge
                                else w_etf[mask]
                            )
                        )
                    ),
                    6,
                ),
                "max_abs_w_spy_hedge": round(float(np.max(np.abs(w_etf[mask, data.spy_idx]))), 6),
                "max_abs_w_stk": round(float(np.max(np.abs(w_stk_exec[mask]))), 6),
                "max_sector_gross": round(float(np.max(max_sec_hist[mask])), 6),
                "avg_aci_mult": round(float(np.mean(aci_mult_hist[mask])), 4),
                "avg_dd_mult": round(float(np.mean(dd_mult_hist[mask])), 4),
                "avg_vt_scale": round(float(np.mean(vt_scale_hist[mask])), 4),
            },
        }

    return {
        "tier": tier,
        "sleeve_names": sleeve_names,
        "prior_budgets": prior_budgets,
        "params": {
            "kappa_one_way": kappa_one_way,
            "risk_aversion": risk_aversion,
            "eta_cvar": eta_cvar,
            "use_aci_throttle": use_aci_throttle,
            "use_dd_governor": use_dd_governor,
            "target_port_vol": target_port_vol,
            "max_gross_target": max_gross_target,
            "max_vt_scale": max_vt_scale,
            "spy_as_beta_hedge": spy_as_beta_hedge,
            "spy_hedge_cap": spy_hedge_cap,
            "pos_cap_etf": pos_cap_etf,
            "pos_cap_stk": pos_cap_stk,
            "beta_cap": beta_cap,
            "sector_cap": sector_cap,
            "rebal_k": rebal_k,
            "cov_lookback": COV_LOOKBACK,
            "cvar_lookback": CVAR_LOOKBACK,
            "meta_lookback": META_LOOKBACK,
            "corr_prune_threshold": CORR_PRUNE_THRESHOLD,
        },
        "scorecards": scorecards,
        "_returns_0": r_0,
        "_returns_25": r_25,
        "_returns_50": r_50,
        "_returns_25_delayed": r_25_del,
        "_w_etf": w_etf,
        "_w_stk": w_stk_exec,
        "_meta_alloc": meta_alloc,
    }


def _summarize_benchmarks(data: EngineAData, *, n_trials_cum: int = 1) -> dict[str, Any]:
    bms = build_benchmarks(data)
    spy_r = bms["SPY_BH"]
    rp_r = bms["EW_RISK_PARITY_NET25"]
    windows: list[tuple[str, BoolArray]] = [
        ("DEV", data.dates <= DEV_END_DATE.isoformat()),
        (
            "VAL",
            (data.dates >= VAL_START_DATE.isoformat()) & (data.dates <= VAL_END_DATE.isoformat()),
        ),
    ]
    if data.split in _SEALED_SPLITS:
        windows.append(("SEALED", data.dates >= SEALED_START_DATE.isoformat()))
        windows.append(("FULL", np.ones(data.dates.size, dtype=bool)))
    else:
        windows.append(("DEV_VAL", np.ones(data.dates.size, dtype=bool)))

    out: dict[str, Any] = {}
    for bm_name, r_bm in bms.items():
        bm_res: dict[str, Any] = {}
        for w_label, mask in windows:
            if not np.any(mask):
                continue
            d_sub = data.dates[mask]
            r_sub = r_bm[mask]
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
                "capm_beta": round(capm["beta"], 5),
                "ir_vs_ewrp": round(ir["ir_ann"], 5),
                "drop_top3m_retention": round(
                    float(drop_top_k_months_retention(r_sub, d_sub, k=3)["retention_ratio"]), 4
                ),
            }
        out[bm_name] = bm_res
    _ = n_trials_cum
    return out


def run_engine_a_all(
    *,
    split: str = "DEV_VAL_ESCALATION",
    save_json: bool = True,
    out_json_path: Path = OUT_RESULTS_JSON,
    n_trials_cum: int = HYPOTHETICAL_N_TRIALS,
    delist_draws: int = 500,
    aci_override: FloatArray | None = None,
    frozen_alpha: float | None = None,
) -> dict[str, Any]:
    """Run all 3 pre-registered Engine A tiers (T1, T2, T3) + 5x5 corr + benchmarks."""
    data = load_engine_a_data(split=split, aci_override=aci_override, frozen_alpha=frozen_alpha)
    assert_no_sealed_access(data.dates, split=split)

    # 5x5 pairwise sleeve net-25bps return correlation matrices (legacy T3 & Wave 2C T4)
    n_s = data.ret_etf.shape[1]
    r_e1, _ = _sleeve_net_returns(data.w_e1, data.ret_etf, rt_bps=RT_BPS_BASE)
    r_e4, _ = _sleeve_net_returns(data.w_e4_t3, data.ret_etf, rt_bps=RT_BPS_BASE)
    r_e4_t4, _ = _sleeve_net_returns(data.w_e4_t4, data.ret_etf, rt_bps=RT_BPS_BASE)
    r_e5, _ = _sleeve_net_returns(data.w_e5_aci, data.ret_etf, rt_bps=RT_BPS_BASE)
    w_e2_h = _embed_hedge_weights(data.w_e2_hedge, data.hedge_to_macro_idx, n_s)
    w_e3_h = _embed_hedge_weights(data.w_e3_hedge, data.hedge_to_macro_idx, n_s)
    w_e2_t4_h = _embed_hedge_weights(data.w_e2_t4_hedge, data.hedge_to_macro_idx, n_s)
    w_e3_t4_h = _embed_hedge_weights(data.w_e3_t4_hedge, data.hedge_to_macro_idx, n_s)
    r_e2, _ = _sleeve_net_returns(
        w_e2_h, data.ret_etf, w_stk=data.w_e2_stk, ret_stk=data.ret_stk, rt_bps=RT_BPS_BASE
    )
    r_e3, _ = _sleeve_net_returns(
        w_e3_h, data.ret_etf, w_stk=data.w_e3_stk, ret_stk=data.ret_stk, rt_bps=RT_BPS_BASE
    )
    r_e2_t4, _ = _sleeve_net_returns(
        w_e2_t4_h, data.ret_etf, w_stk=data.w_e2_t4_stk, ret_stk=data.ret_stk, rt_bps=RT_BPS_BASE
    )
    r_e3_t4, _ = _sleeve_net_returns(
        w_e3_t4_h, data.ret_etf, w_stk=data.w_e3_t4_stk, ret_stk=data.ret_stk, rt_bps=RT_BPS_BASE
    )
    corr_inputs = {"E1": r_e1, "E2": r_e2, "E3": r_e3, "E4_T3": r_e4, "E5": r_e5}
    corr_inputs_t4 = {
        "E1": r_e1,
        "E2_T4": r_e2_t4,
        "E3_T4": r_e3_t4,
        "E4_T4": r_e4_t4,
        "E5": r_e5,
    }
    dev_mask = data.dates <= DEV_END_DATE.isoformat()
    val_mask = (data.dates >= VAL_START_DATE.isoformat()) & (data.dates <= VAL_END_DATE.isoformat())

    corr_5x5: dict[str, Any] = {
        "DEV": compute_5x5_corr(corr_inputs, dev_mask) if np.any(dev_mask) else {},
        "VAL": compute_5x5_corr(corr_inputs, val_mask) if np.any(val_mask) else {},
    }
    corr_5x5_t4: dict[str, Any] = {
        "DEV": compute_5x5_corr(corr_inputs_t4, dev_mask) if np.any(dev_mask) else {},
        "VAL": compute_5x5_corr(corr_inputs_t4, val_mask) if np.any(val_mask) else {},
    }

    # Standalone E5 (with Engine D ACI) diagnostic
    e5_aci_dev = (
        portfolio_summary(
            r_e5[dev_mask],
            data.dates[dev_mask],
            benchmark_spy=data.ret_etf[dev_mask, data.spy_idx],
        )
        if np.any(dev_mask)
        else {}
    )
    e5_aci_val = (
        portfolio_summary(
            r_e5[val_mask],
            data.dates[val_mask],
            benchmark_spy=data.ret_etf[val_mask, data.spy_idx],
        )
        if np.any(val_mask)
        else {}
    )

    # Precompute weekly causal shrinkage covariances once across all 3 tiers (strictly <= t-1)
    precomputed_covs: dict[int, FloatArray] = {}
    for t in range(20, data.dates.size):
        if t % 5 == 0 or t == 20:
            cov_start = max(0, t - COV_LOOKBACK)
            precomputed_covs[t] = 252.0 * ledoit_wolf_ewma_cov(
                data.ret_etf[cov_start:t], lookback=COV_LOOKBACK
            )

    # Three pre-registered Engine A escalation tiers (annualized utility, exact kappa=25 bps RT)
    t1 = run_engine_a_tier(
        data,
        "T1",
        kappa_one_way=ONE_WAY_COST_25,
        risk_aversion=5.0,
        eta_cvar=0.0,
        use_aci_throttle=False,
        use_dd_governor=False,
        rebal_k=5,
        n_trials_cum=n_trials_cum,
        delist_draws=delist_draws,
        precomputed_covs=precomputed_covs,
    )
    t2 = run_engine_a_tier(
        data,
        "T2",
        kappa_one_way=ONE_WAY_COST_25,
        risk_aversion=5.0,
        eta_cvar=0.0,
        use_aci_throttle=False,
        use_dd_governor=False,
        rebal_k=5,
        n_trials_cum=n_trials_cum,
        delist_draws=delist_draws,
        precomputed_covs=precomputed_covs,
    )
    t3 = run_engine_a_tier(
        data,
        "T3",
        kappa_one_way=ONE_WAY_COST_25,
        risk_aversion=5.0,
        eta_cvar=0.01,
        use_aci_throttle=True,
        use_dd_governor=True,
        rebal_k=5,
        n_trials_cum=n_trials_cum,
        delist_draws=delist_draws,
        precomputed_covs=precomputed_covs,
    )
    t4 = run_engine_a_tier(
        data,
        "T4",
        kappa_one_way=ONE_WAY_COST_25,
        risk_aversion=5.0,
        eta_cvar=0.01,
        use_aci_throttle=True,
        use_dd_governor=True,
        target_port_vol=0.08,
        max_gross_target=2.5,
        max_vt_scale=1.8,
        spy_as_beta_hedge=True,
        spy_hedge_cap=0.60,
        rebal_k=5,
        n_trials_cum=n_trials_cum,
        delist_draws=delist_draws,
        precomputed_covs=precomputed_covs,
    )

    # Strip heavy private numpy arrays before serializing JSON
    def _clean(res: dict[str, Any]) -> dict[str, Any]:
        return {k: v for k, v in res.items() if not k.startswith("_")}

    tiers_clean = {
        "T1": _clean(t1),
        "T2": _clean(t2),
        "T3": _clean(t3),
        "T4": _clean(t4),
    }

    # Winning tier selection strictly on DEV net-25bps Sharpe (never peeking at VAL!)
    dev_srs = {
        tk: float(tiers_clean[tk]["scorecards"]["DEV"]["net_25bps"]["sharpe"])
        for tk in ("T1", "T2", "T3", "T4")
        if "DEV" in tiers_clean[tk]["scorecards"]
    }
    winning_tier = max(dev_srs, key=lambda k: dev_srs[k]) if dev_srs else "T4"

    spec_payload: dict[str, Any] = {
        "engine": ENGINE_NAME,
        "version": "v6.3_t4_erc_spy_hedge",
        "winning_tier_dev": winning_tier,
        "tiers": {
            tk: {
                "sleeves": tiers_clean[tk]["sleeve_names"],
                "prior_budgets": tiers_clean[tk]["prior_budgets"],
                "params": tiers_clean[tk]["params"],
            }
            for tk in ("T1", "T2", "T3", "T4")
        },
        "cov_estimator": "50%_LedoitWolf_126d + 25%_EWMA_0.94 + 25%_EWMA_0.985 + eig_clip_1e-6",
        "qp_solver": "3-block_consensus_ADMM_exact_dykstra_soft_threshold_smooth_CVaR95",
        "dev_range": [DEV_START_DATE.isoformat(), DEV_END_DATE.isoformat()],
        "val_range": [VAL_START_DATE.isoformat(), VAL_END_DATE.isoformat()],
        "hypothetical_n_trials": n_trials_cum,
    }
    hyp_hash = compute_hypothesis_hash(spec_payload)

    bms_summary = _summarize_benchmarks(data, n_trials_cum=n_trials_cum)

    # Check vol-matched EW Risk Parity comparison for DEV & VAL
    vol_matched_ewrp: dict[str, Any] = {}
    bms_raw = build_benchmarks(data)
    rp_net = bms_raw["EW_RISK_PARITY_NET25"]
    r_win_25 = {"T1": t1, "T2": t2, "T3": t3, "T4": t4}[winning_tier]["_returns_25"]
    for label, mask in (("DEV", dev_mask), ("VAL", val_mask)):
        if not np.any(mask):
            continue
        rp_v = annualized_vol(rp_net[mask])
        ea_v = annualized_vol(r_win_25[mask])
        scale = (ea_v / rp_v) if rp_v > 1e-9 else 1.0
        rp_scaled = rp_net[mask] * scale
        vol_matched_ewrp[label] = {
            "scale_factor": round(scale, 4),
            "target_vol": round(ea_v, 5),
            "cagr": round(annualized_cagr(rp_scaled), 5),
            "sharpe": round(annualized_sharpe(rp_scaled), 5),
            "max_dd": round(max_drawdown(rp_scaled), 5),
        }

    result: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "engine": ENGINE_NAME,
        "split": split,
        "date_min": str(data.dates[0]),
        "date_max": str(data.dates[-1]),
        "n_days": int(data.dates.size),
        "n_etfs": int(data.symbols.size),
        "n_stocks": int(data.tickers.size),
        "aci_coverage_fraction": round(data.aci_coverage_fraction, 4),
        "hypothesis_hash": hyp_hash,
        "winning_tier_dev": winning_tier,
        "spec": spec_payload,
        "corr_5x5_net25": corr_5x5,
        "corr_5x5_t4_net25": corr_5x5_t4,
        "e5_with_engine_d_aci_net25": {
            "DEV": {k: (round(v, 5) if isinstance(v, float) else v) for k, v in e5_aci_dev.items()},
            "VAL": {k: (round(v, 5) if isinstance(v, float) else v) for k, v in e5_aci_val.items()},
        },
        "tiers": tiers_clean,
        "benchmarks": bms_summary,
        "ew_risk_parity_vol_matched_to_winner": vol_matched_ewrp,
    }

    if save_json:
        out_json_path.parent.mkdir(parents=True, exist_ok=True)
        out_json_path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")

    return result


def _fmt_score(label: str, sc: dict[str, Any]) -> str:
    m25 = sc["net_25bps"]
    m50 = sc["net_50bps"]
    qa = sc["qp_audit"]
    dm = sc["delisting_mc_500_net25"]
    return (
        f"  {label:8s} | SR25={m25['sharpe']:+6.3f} | SR50={m50['sharpe']:+6.3f} | "
        f"Sort={m25['sortino']:+6.3f} | Cal={m25['calmar']:+6.3f} | "
        f"MDD={m25['max_dd'] * 100:5.2f}% | Vol={m25['vol'] * 100:5.2f}% | "
        f"Beta={m25['capm_beta']:+5.2f} | DSR={m25['dsr']:.3f} | "
        f"TO={sc['ann_turnover_1w']:4.1f}x | Del1d={sc['delay_1d_retention'] * 100:5.1f}% | "
        f"D3m={sc['drop_top3m_retention'] * 100:5.1f}% | "
        f"DelMC_p05={dm['p05_sr']:+6.3f} | KKT={qa['mean_kkt_residual']:.1e} | "
        f"max|b|={qa['max_abs_beta_ex_ante']:.3f} | max|w|={qa['max_abs_w_etf']:.3f} | "
        f"maxSec={qa['max_sector_gross']:.3f}"
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Neton v6 TITAN Engine A Allocator QP")
    parser.add_argument("--split", default="DEV_VAL_ESCALATION")
    parser.add_argument("--n-trials", type=int, default=HYPOTHETICAL_N_TRIALS)
    parser.add_argument("--delist-draws", type=int, default=500)
    args = parser.parse_args()

    res = run_engine_a_all(
        split=args.split,
        save_json=True,
        n_trials_cum=args.n_trials,
        delist_draws=args.delist_draws,
    )
    print(
        f"Saved {OUT_RESULTS_JSON} | split={res['split']} | "
        f"{res['date_min']}..{res['date_max']} ({res['n_days']}d) | "
        f"ACI cov={res['aci_coverage_fraction'] * 100:.1f}% | "
        f"winner(DEV)={res['winning_tier_dev']} | hash={res['hypothesis_hash']}"
    )
    for w in ("DEV", "VAL", "DEV_VAL", "SEALED", "FULL"):
        if w not in res["tiers"]["T1"]["scorecards"]:
            continue
        print(f"\n=== {w} ===")
        for tk in ("T1", "T2", "T3", "T4"):
            print(_fmt_score(tk, res["tiers"][tk]["scorecards"][w]))
        for bm in ("SPY_BH", "B60_40", "EW_RISK_PARITY_NET25"):
            mb = res["benchmarks"][bm][w]
            print(
                f"  {bm:20s} | SR={mb['sharpe']:+6.3f} | Sort={mb['sortino']:+6.3f} | "
                f"Cal={mb['calmar']:+6.3f} | MDD={mb['max_dd'] * 100:5.2f}% | "
                f"Vol={mb['vol'] * 100:5.2f}% | CAGR={mb['cagr'] * 100:+6.2f}% | "
                f"Beta={mb['capm_beta']:+5.2f}"
            )
    for w in ("DEV", "VAL"):
        c = res["corr_5x5_t4_net25"].get(w, {})
        if not c:
            continue
        print(f"\n=== 5x5 Sleeve Correlation T4 ({w}, 25 bps) ===")
        for k, row in c.items():
            print(f"  {k:6s}: " + "  ".join(f"{j}={v:+.3f}" for j, v in row.items()))


if __name__ == "__main__":
    main()


__all__ = [
    "COV_LOOKBACK",
    "ENGINE_NAME",
    "ETF_POS_CAP",
    "OUT_RESULTS_JSON",
    "PORTFOLIO_BETA_CAP",
    "SECTOR_GROSS_CAP",
    "STOCK_POS_CAP",
    "EngineAData",
    "build_benchmarks",
    "compute_5x5_corr",
    "ledoit_wolf_ewma_cov",
    "load_engine_a_data",
    "run_engine_a_all",
    "run_engine_a_tier",
    "solve_convex_qp_admm",
]
