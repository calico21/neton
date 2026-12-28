"""Causal, zero-lookahead change-point detectors (pure numpy).

Implements:
- Two-sided tabular CUSUM for gradual ramps & sustained shifts.
- Truncated Bayesian Online Change-Point Detection (Adams & MacKay, 2007)
  using a Normal-Inverse-Gamma conjugate predictive distribution in O(R_max) per step.
"""

from __future__ import annotations

import math
from dataclasses import dataclass

import numpy as np


@dataclass(frozen=True, slots=True)
class CusumState:
    pos: float
    neg: float
    triggered_pos: bool
    triggered_neg: bool


def two_sided_cusum(
    values: list[float],
    *,
    baseline_mean: float,
    baseline_std: float,
    k: float = 0.5,
    h: float = 5.0,
) -> list[CusumState]:
    """Run causal two-sided CUSUM on a sequence of observations."""
    sigma = max(baseline_std, 1e-6)
    s_pos = 0.0
    s_neg = 0.0
    out: list[CusumState] = []
    for x in values:
        z = (x - baseline_mean) / sigma
        s_pos = max(0.0, s_pos + z - k)
        s_neg = max(0.0, s_neg - z - k)
        tp = s_pos >= h
        tn = s_neg >= h
        out.append(
            CusumState(pos=round(s_pos, 4), neg=round(s_neg, 4), triggered_pos=tp, triggered_neg=tn)
        )
    return out


def bocpd_changepoint_probs(
    values: list[float],
    *,
    hazard: float = 1.0 / 72.0,
    max_run_length: int = 96,
    mu0: float = 0.0,
    kappa0: float = 0.5,
    alpha0: float = 1.5,
    beta0: float = 1.0,
) -> list[float]:
    """Return causal posterior probability P(run_length <= 2 | x_{1:t}) for each t."""
    if not values:
        return []
    r_probs = np.array([1.0], dtype=np.float64)
    mu = np.array([mu0], dtype=np.float64)
    kappa = np.array([kappa0], dtype=np.float64)
    alpha = np.array([alpha0], dtype=np.float64)
    beta = np.array([beta0], dtype=np.float64)

    cp_probs: list[float] = []
    log_h = math.log(max(min(hazard, 0.99), 1e-6))
    log_1mh = math.log(max(1.0 - hazard, 1e-6))

    for x in values:
        # Student-t predictive density for each current run length
        df = 2.0 * alpha
        scale2 = beta * (kappa + 1.0) / (alpha * kappa)
        scale2 = np.maximum(scale2, 1e-8)
        z2 = ((x - mu) ** 2) / (df * scale2)
        log_pred = (
            np.vectorize(math.lgamma)((df + 1.0) / 2.0)
            - np.vectorize(math.lgamma)(df / 2.0)
            - 0.5 * (np.log(df * math.pi) + np.log(scale2))
            - ((df + 1.0) / 2.0) * np.log1p(z2)
        )
        # Stabilized growth + changepoint probabilities
        log_r = np.log(np.maximum(r_probs, 1e-300))
        growth_log = log_r + log_pred + log_1mh
        cp_log = float(np.logaddexp.reduce(log_r + log_pred + log_h))
        new_log = np.concatenate(([cp_log], growth_log))
        norm = float(np.logaddexp.reduce(new_log))
        r_probs = np.exp(new_log - norm)

        # Truncate to max_run_length
        if r_probs.size > max_run_length:
            r_probs = r_probs[:max_run_length]
            r_probs /= float(r_probs.sum())

        # Conjugate Normal-Inverse-Gamma posterior updates
        kappa_new = np.concatenate(([kappa0], kappa + 1.0))[:max_run_length]
        mu_new = np.concatenate(([mu0], (kappa * mu + x) / (kappa + 1.0)))[:max_run_length]
        alpha_new = np.concatenate(([alpha0], alpha + 0.5))[:max_run_length]
        beta_new = np.concatenate(
            ([beta0], beta + (kappa * (x - mu) ** 2) / (2.0 * (kappa + 1.0)))
        )[:max_run_length]
        mu, kappa, alpha, beta = mu_new, kappa_new, alpha_new, beta_new

        # Probability that a change point occurred within the last 3 steps
        p_cp = float(r_probs[: min(3, r_probs.size)].sum())
        cp_probs.append(round(p_cp, 4))

    return cp_probs
