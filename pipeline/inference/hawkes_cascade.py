"""Multivariate mutually-exciting Hawkes process with exponential kernels.

Implements exact ``O(N)`` recursive intensity evaluation:
    lambda_m(t) = mu_m + sum_{n=1}^M sum_{t_i^n < t}
        alpha_{mn} * beta_{mn} * exp(-beta_{mn} * (t - t_i^n))
Strictly causal: simultaneous events at ``t_j == t_i`` NEVER excite each other.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray

HawkesRegime = Literal["DAMPENED", "SELF_EXCITING", "NEAR_CRITICAL"]


@dataclass(frozen=True)
class HawkesResult:
    """Evaluated causal Hawkes process trajectory and criticality diagnostics."""

    intensities: NDArray[np.float64]
    times: NDArray[np.float64]
    branching_ratio: float
    regime: HawkesRegime
    final_intensity_total: float
    channel_names: tuple[str, ...]


def _classify_branching_ratio(rho: float) -> HawkesRegime:
    if rho < 0.5:
        return "DAMPENED"
    if rho < 0.9:
        return "SELF_EXCITING"
    return "NEAR_CRITICAL"


class MultivariateHawkes:
    """M-channel mutually-exciting Hawkes process with exponential kernels."""

    def __init__(
        self,
        mu: Sequence[float] | NDArray[np.floating[Any]],
        alpha: Sequence[Sequence[float]] | NDArray[np.floating[Any]],
        beta: Sequence[Sequence[float]] | NDArray[np.floating[Any]],
        channel_names: Sequence[str] | None = None,
    ) -> None:
        mu_arr = np.asarray(mu, dtype=np.float64)
        alpha_arr = np.asarray(alpha, dtype=np.float64)
        beta_arr = np.asarray(beta, dtype=np.float64)

        if mu_arr.ndim != 1 or mu_arr.shape[0] < 1:
            raise ValueError(f"mu must be a non-empty 1D array, got shape {mu_arr.shape}")
        m = int(mu_arr.shape[0])
        if alpha_arr.shape != (m, m):
            raise ValueError(f"alpha must have shape ({m}, {m}), got {alpha_arr.shape}")
        if beta_arr.shape != (m, m):
            raise ValueError(f"beta must have shape ({m}, {m}), got {beta_arr.shape}")

        if not np.all(np.isfinite(mu_arr)) or not np.all(mu_arr > 0.0):
            raise ValueError("All baseline intensities mu_m must be finite and strictly > 0")
        if not np.all(np.isfinite(alpha_arr)) or not np.all(alpha_arr >= 0.0):
            raise ValueError("All branching weights alpha_mn must be finite and >= 0")
        if not np.all(np.isfinite(beta_arr)) or not np.all(beta_arr > 0.0):
            raise ValueError("All decay rates beta_mn must be finite and strictly > 0")

        if channel_names is None:
            names = tuple(f"ch_{i}" for i in range(m))
        else:
            if len(channel_names) != m:
                raise ValueError(
                    f"channel_names length {len(channel_names)} != n_channels {m}"
                )
            names = tuple(str(c) for c in channel_names)

        self.mu: NDArray[np.float64] = mu_arr.copy()
        self.alpha: NDArray[np.float64] = alpha_arr.copy()
        self.beta: NDArray[np.float64] = beta_arr.copy()
        self.n_channels: int = m
        self.channel_names: tuple[str, ...] = names
        self._ab: NDArray[np.float64] = self.alpha * self.beta

    def branching_ratio(self) -> float:
        """Return spectral radius ``rho(G)`` where ``G_mn = alpha_mn``."""
        eigvals = np.linalg.eigvals(self.alpha)
        rho = float(np.max(np.abs(eigvals))) if eigvals.size > 0 else 0.0
        return rho if math.isfinite(rho) else 0.0

    def classify_regime(self) -> HawkesRegime:
        """Classify cascade criticality regime from spectral radius ``rho(G)``."""
        return _classify_branching_ratio(self.branching_ratio())

    def evaluate(self, events: Sequence[tuple[float, int]]) -> HawkesResult:
        """Strictly causal ``O(N)`` evaluation at each event timestamp.

        Events with identical timestamps are evaluated simultaneously against
        the strictly prior kernel state ``t_j < t_i`` before updating ``R``.
        """
        rho = self.branching_ratio()
        regime = _classify_branching_ratio(rho)
        m = self.n_channels

        if not events:
            return HawkesResult(
                intensities=np.zeros((0, m), dtype=np.float64),
                times=np.zeros(0, dtype=np.float64),
                branching_ratio=rho,
                regime=regime,
                final_intensity_total=float(np.sum(self.mu)),
                channel_names=self.channel_names,
            )

        validated: list[tuple[float, int]] = []
        for t_raw, ch_raw in events:
            tf = float(t_raw)
            ch = int(ch_raw)
            if not math.isfinite(tf):
                raise ValueError(f"Event timestamp must be finite, got {t_raw!r}")
            if ch < 0 or ch >= m:
                raise ValueError(f"Channel index {ch} out of range [0, {m})")
            validated.append((tf, ch))

        # Stable sort by timestamp ascending.
        validated.sort(key=lambda item: item[0])
        n = len(validated)
        times = np.empty(n, dtype=np.float64)
        intensities = np.empty((n, m), dtype=np.float64)
        r_state = np.zeros((m, m), dtype=np.float64)

        idx = 0
        t_prev = validated[0][0]
        while idx < n:
            t_curr = validated[idx][0]
            dt = t_curr - t_prev
            if dt > 0.0:
                r_state *= np.exp(-self.beta * dt)

            # Evaluate lambda(t_curr) using strictly prior state (t_j < t_curr).
            lam_curr = self.mu + np.sum(self._ab * r_state, axis=1)
            end = idx
            while end < n and validated[end][0] == t_curr:
                times[end] = t_curr
                intensities[end] = lam_curr
                end += 1

            # Now incorporate all simultaneous events at t_curr into R.
            for j in range(idx, end):
                r_state[:, validated[j][1]] += 1.0

            t_prev = t_curr
            idx = end

        final_total = float(np.sum(intensities[-1]))
        return HawkesResult(
            intensities=intensities,
            times=times,
            branching_ratio=rho,
            regime=regime,
            final_intensity_total=final_total,
            channel_names=self.channel_names,
        )


def fit_hawkes_em(
    events: Sequence[tuple[float, int]],
    *,
    n_channels: int,
    t_end: float,
    beta_init: float | Sequence[Sequence[float]] | NDArray[np.floating[Any]] = 1.0,
    l2_reg: float = 1e-2,
    max_iter: int = 40,
    tol: float = 1e-5,
) -> MultivariateHawkes:
    """L2-regularized EM fit for exponential-kernel multivariate Hawkes.

    Intended strictly for training folds. Enforces ``mu_m > 0``, ``alpha_mn >= 0``,
    and rescales ``alpha`` gently if needed to guarantee spectral stability
    (``rho(G) < 0.99``).
    """
    if n_channels < 1:
        raise ValueError(f"n_channels must be >= 1, got {n_channels!r}")
    if not math.isfinite(t_end) or t_end <= 0.0:
        raise ValueError(f"t_end must be finite and > 0, got {t_end!r}")
    if not math.isfinite(l2_reg) or l2_reg < 0.0:
        raise ValueError(f"l2_reg must be finite and >= 0, got {l2_reg!r}")
    if max_iter < 1:
        raise ValueError(f"max_iter must be >= 1, got {max_iter!r}")
    if not math.isfinite(tol) or tol < 0.0:
        raise ValueError(f"tol must be finite and >= 0, got {tol!r}")

    m = int(n_channels)
    if np.ndim(beta_init) == 0:
        b_scalar = float(beta_init)  # type: ignore[arg-type]
        if not math.isfinite(b_scalar) or b_scalar <= 0.0:
            raise ValueError(f"beta_init must be finite and > 0, got {beta_init!r}")
        beta = np.full((m, m), b_scalar, dtype=np.float64)
    else:
        beta = np.asarray(beta_init, dtype=np.float64).copy()
        if beta.shape != (m, m):
            raise ValueError(f"beta_init must have shape ({m}, {m}), got {beta.shape}")
        if not np.all(np.isfinite(beta)) or not np.all(beta > 0.0):
            raise ValueError("All beta_init entries must be finite and > 0")

    sorted_events: list[tuple[float, int]] = []
    for t_raw, ch_raw in events:
        tf = float(t_raw)
        ch = int(ch_raw)
        if not math.isfinite(tf):
            raise ValueError(f"Event timestamp must be finite, got {t_raw!r}")
        if ch < 0 or ch >= m:
            raise ValueError(f"Channel index {ch} out of range [0, {m})")
        if tf <= t_end:
            sorted_events.append((tf, ch))

    sorted_events.sort(key=lambda item: item[0])
    mu_floor = 1e-6

    if not sorted_events:
        return MultivariateHawkes(
            mu=np.full(m, max(1e-3, mu_floor), dtype=np.float64),
            alpha=np.zeros((m, m), dtype=np.float64),
            beta=beta,
        )

    t0 = min(0.0, sorted_events[0][0])
    horizon = max(float(t_end) - t0, 1e-6)
    times = np.array([e[0] - t0 for e in sorted_events], dtype=np.float64)
    channels = np.array([e[1] for e in sorted_events], dtype=np.int64)
    n = times.shape[0]

    # Precompute strictly causal decayed history sums R_pre[i, n] for channel m_i
    # and the compensator integrals B[m, n] = sum_{t_j^n <= T} (1 - exp(-beta_mn * (T - t_j^n))).
    r_pre = np.zeros((n, m), dtype=np.float64)
    r_state = np.zeros((m, m), dtype=np.float64)
    idx = 0
    t_prev = times[0]
    while idx < n:
        t_curr = times[idx]
        dt = t_curr - t_prev
        if dt > 0.0:
            r_state *= np.exp(-beta * dt)
        end = idx
        while end < n and times[end] == t_curr:
            ch_i = channels[end]
            r_pre[end] = r_state[ch_i]
            end += 1
        for j in range(idx, end):
            r_state[:, channels[j]] += 1.0
        t_prev = t_curr
        idx = end

    b_comp = np.zeros((m, m), dtype=np.float64)
    for ch_src in range(m):
        src_times = times[channels == ch_src]
        if src_times.size > 0:
            rem = np.maximum(horizon - src_times, 0.0)
            # For each target channel m_dst
            b_comp[:, ch_src] = np.sum(
                -np.expm1(-beta[:, ch_src : ch_src + 1] * rem[None, :]),
                axis=1,
            )

    counts = np.bincount(channels, minlength=m).astype(np.float64)
    mu = np.maximum(0.5 * counts / horizon, mu_floor)
    alpha = np.full((m, m), 0.1 / m, dtype=np.float64)

    for _ in range(max_iter):
        ab = alpha * beta
        # Excitation contributions per event: shape (n, m)
        exc = ab[channels] * r_pre
        lam = np.maximum(mu[channels] + np.sum(exc, axis=1), 1e-300)

        p_bg = mu[channels] / lam
        p_ex = exc / lam[:, None]

        mu_new = np.empty(m, dtype=np.float64)
        s_mat = np.zeros((m, m), dtype=np.float64)
        for ch_dst in range(m):
            mask = channels == ch_dst
            if np.any(mask):
                mu_new[ch_dst] = max(float(np.sum(p_bg[mask])) / horizon, mu_floor)
                s_mat[ch_dst] = np.sum(p_ex[mask], axis=0)
            else:
                mu_new[ch_dst] = mu_floor

        if l2_reg > 0.0:
            # Closed-form positive root of l2_reg * a^2 + B * a - S = 0.
            disc = np.square(b_comp) + 4.0 * l2_reg * s_mat
            alpha_new = (-b_comp + np.sqrt(np.maximum(disc, 0.0))) / (2.0 * l2_reg)
            alpha_new = np.maximum(alpha_new, 0.0)
        else:
            alpha_new = np.where(b_comp > 1e-12, s_mat / np.maximum(b_comp, 1e-12), 0.0)

        diff = max(
            float(np.max(np.abs(mu_new - mu))),
            float(np.max(np.abs(alpha_new - alpha))),
        )
        mu = mu_new
        alpha = alpha_new
        if diff < tol:
            break

    # Enforce strict stationarity/stability bound rho(G) < 0.99.
    rho = float(np.max(np.abs(np.linalg.eigvals(alpha))))
    if math.isfinite(rho) and rho >= 0.99:
        alpha = alpha * (0.98 / rho)

    return MultivariateHawkes(mu=mu, alpha=alpha, beta=beta)
