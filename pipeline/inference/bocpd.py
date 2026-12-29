"""Exact Bayesian Online Changepoint Detection (Adams & MacKay 2007).

All run-length recursions execute strictly in log-space with log-sum-exp
normalization to guarantee ``sum_r P(r_t = r) == 1.0 ± 1e-9`` even on
constant zero-variance baselines and extreme heavy-tailed shocks.
Missing/``None``/``NaN`` observations propagate run lengths neutrally
with predictive likelihood factor ``1.0`` (log-likelihood ``0.0``).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy.special import gammaln, logsumexp


@dataclass(frozen=True)
class BOCPDResult:
    """Batch causal output from a BOCPD detector."""

    cp_probs: NDArray[np.float64]
    cp_prob_short: NDArray[np.float64]
    run_length_map: NDArray[np.int64]
    posterior_matrix: NDArray[np.float64]
    final_probs: NDArray[np.float64]
    max_sum_deviation: float

    @property
    def run_length_probs(self) -> NDArray[np.float64]:
        """Alias for ``posterior_matrix``."""
        return self.posterior_matrix


def _is_missing(x: float | None) -> bool:
    if x is None:
        return True
    try:
        xf = float(x)
    except (TypeError, ValueError):
        return True
    return not math.isfinite(xf)


def _validate_hazard_and_limits(
    hazard_lambda: float,
    max_run_length: int,
    short_k: int,
) -> tuple[float, float]:
    if not math.isfinite(hazard_lambda) or hazard_lambda < 1.0:
        raise ValueError(f"hazard_lambda must be finite and >= 1.0, got {hazard_lambda!r}")
    if max_run_length < 1:
        raise ValueError(f"max_run_length must be >= 1, got {max_run_length!r}")
    if short_k < 0:
        raise ValueError(f"short_k must be >= 0, got {short_k!r}")
    h = 1.0 / float(hazard_lambda)
    log_h = math.log(h)
    log_1_minus_h = math.log1p(-h) if h < 1.0 else -math.inf
    return log_h, log_1_minus_h


def _advance_log_run_lengths(
    log_r: NDArray[np.float64],
    log_pred: NDArray[np.float64],
    *,
    log_h: float,
    log_1_minus_h: float,
    max_len: int,
) -> NDArray[np.float64]:
    """Perform one log-space Adams & MacKay run-length recursion step."""
    log_joint = log_r + log_pred
    log_growth = log_joint + log_1_minus_h
    log_cp = float(logsumexp(log_joint + log_h))

    new_log_r = np.empty(log_growth.shape[0] + 1, dtype=np.float64)
    new_log_r[0] = log_cp
    new_log_r[1:] = log_growth

    if new_log_r.shape[0] > max_len:
        tail_mass = float(logsumexp(new_log_r[max_len - 1 :]))
        truncated = np.empty(max_len, dtype=np.float64)
        truncated[: max_len - 1] = new_log_r[: max_len - 1]
        truncated[max_len - 1] = tail_mass
        new_log_r = truncated

    log_z = float(logsumexp(new_log_r))
    if not math.isfinite(log_z):
        # Defensive fallback to uniform prior mass only if all upstream values degenerated.
        return np.full(new_log_r.shape[0], -math.log(new_log_r.shape[0]), dtype=np.float64)
    normalized: NDArray[np.float64] = new_log_r - log_z
    return normalized


class NormalInverseGammaBOCPD:
    """Conjugate Normal-Inverse-Gamma BOCPD for continuous real-valued streams.

    Enforces a strict variance floor ``beta0 > 0`` so constant zero-variance
    baselines never produce division-by-zero or exploding scores.
    """

    def __init__(
        self,
        hazard_lambda: float = 50.0,
        mu0: float = 0.0,
        kappa0: float = 1.0,
        alpha0: float = 1.0,
        beta0: float = 1.0,
        max_run_length: int = 256,
        short_k: int = 3,
    ) -> None:
        log_h, log_1_minus_h = _validate_hazard_and_limits(
            hazard_lambda, max_run_length, short_k
        )
        if not math.isfinite(mu0):
            raise ValueError(f"mu0 must be finite, got {mu0!r}")
        if not math.isfinite(kappa0) or kappa0 <= 0.0:
            raise ValueError(f"kappa0 must be finite and > 0, got {kappa0!r}")
        if not math.isfinite(alpha0) or alpha0 <= 0.0:
            raise ValueError(f"alpha0 must be finite and > 0, got {alpha0!r}")
        if not math.isfinite(beta0) or beta0 <= 0.0:
            raise ValueError(f"beta0 must be finite and > 0 (strict variance floor), got {beta0!r}")

        self.hazard_lambda = float(hazard_lambda)
        self.mu0 = float(mu0)
        self.kappa0 = float(kappa0)
        self.alpha0 = float(alpha0)
        self.beta0 = float(beta0)
        self.max_run_length = int(max_run_length)
        self.short_k = int(short_k)
        self._max_len = self.max_run_length + 1
        self._log_h = log_h
        self._log_1_minus_h = log_1_minus_h

        self._log_r: NDArray[np.float64] = np.array([0.0], dtype=np.float64)
        self._mu: NDArray[np.float64] = np.array([self.mu0], dtype=np.float64)
        self._kappa: NDArray[np.float64] = np.array([self.kappa0], dtype=np.float64)
        self._alpha: NDArray[np.float64] = np.array([self.alpha0], dtype=np.float64)
        self._beta: NDArray[np.float64] = np.array([self.beta0], dtype=np.float64)

    def reset(self) -> None:
        """Reset online posterior state back to the prior at ``t = 0``."""
        self._log_r = np.array([0.0], dtype=np.float64)
        self._mu = np.array([self.mu0], dtype=np.float64)
        self._kappa = np.array([self.kappa0], dtype=np.float64)
        self._alpha = np.array([self.alpha0], dtype=np.float64)
        self._beta = np.array([self.beta0], dtype=np.float64)

    def _student_t_logpdf(self, x: float) -> NDArray[np.float64]:
        """Vectorized Student-t predictive log-density across active run lengths."""
        # nu = 2 * alpha, scale_sq = beta * (kappa + 1) / (alpha * kappa)
        # nu * scale_sq = 2 * beta * (kappa + 1) / kappa
        nu_scale_sq = (2.0 * self._beta * (self._kappa + 1.0)) / self._kappa
        nu_scale_sq = np.maximum(nu_scale_sq, 1e-300)
        diff = np.abs(x - self._mu)
        denom = np.sqrt(nu_scale_sq)
        z = diff / denom

        # Avoid float64 squaring overflow on extreme shock magnitudes.
        log_quad = np.where(
            z < 1e100,
            np.log1p(np.square(np.minimum(z, 1e100))),
            2.0 * np.log(np.maximum(z, 1.0)),
        )
        const = (
            gammaln(self._alpha + 0.5)
            - gammaln(self._alpha)
            - 0.5 * (math.log(math.pi) + np.log(nu_scale_sq))
        )
        out: NDArray[np.float64] = const - (self._alpha + 0.5) * log_quad
        return out

    def step(self, x: float | None) -> dict[str, Any]:
        """Ingest one observation and return updated posterior summaries."""
        if _is_missing(x):
            log_pred = np.zeros(self._log_r.shape[0], dtype=np.float64)
            new_log_r = _advance_log_run_lengths(
                self._log_r,
                log_pred,
                log_h=self._log_h,
                log_1_minus_h=self._log_1_minus_h,
                max_len=self._max_len,
            )
            # Shift sufficient stats without corrupting them with missing input.
            n_new = new_log_r.shape[0]
            mu_next = np.empty(n_new, dtype=np.float64)
            kappa_next = np.empty(n_new, dtype=np.float64)
            alpha_next = np.empty(n_new, dtype=np.float64)
            beta_next = np.empty(n_new, dtype=np.float64)
            mu_next[0] = self.mu0
            kappa_next[0] = self.kappa0
            alpha_next[0] = self.alpha0
            beta_next[0] = self.beta0
            copy_len = n_new - 1
            mu_next[1:] = self._mu[:copy_len]
            kappa_next[1:] = self._kappa[:copy_len]
            alpha_next[1:] = self._alpha[:copy_len]
            beta_next[1:] = self._beta[:copy_len]
        else:
            xf = float(x)  # type: ignore[arg-type]
            log_pred = self._student_t_logpdf(xf)
            new_log_r = _advance_log_run_lengths(
                self._log_r,
                log_pred,
                log_h=self._log_h,
                log_1_minus_h=self._log_1_minus_h,
                max_len=self._max_len,
            )
            n_new = new_log_r.shape[0]
            copy_len = n_new - 1
            kappa_prev = self._kappa[:copy_len]
            mu_prev = self._mu[:copy_len]
            alpha_prev = self._alpha[:copy_len]
            beta_prev = self._beta[:copy_len]

            kappa_upd = kappa_prev + 1.0
            mu_upd = (kappa_prev * mu_prev + xf) / kappa_upd
            alpha_upd = alpha_prev + 0.5
            delta = xf - mu_prev
            beta_upd = np.maximum(
                beta_prev + (kappa_prev * np.square(delta)) / (2.0 * kappa_upd),
                self.beta0,
            )

            mu_next = np.empty(n_new, dtype=np.float64)
            kappa_next = np.empty(n_new, dtype=np.float64)
            alpha_next = np.empty(n_new, dtype=np.float64)
            beta_next = np.empty(n_new, dtype=np.float64)
            mu_next[0] = self.mu0
            kappa_next[0] = self.kappa0
            alpha_next[0] = self.alpha0
            beta_next[0] = self.beta0
            mu_next[1:] = mu_upd
            kappa_next[1:] = kappa_upd
            alpha_next[1:] = alpha_upd
            beta_next[1:] = beta_upd

        self._log_r = new_log_r
        self._mu = mu_next
        self._kappa = kappa_next
        self._alpha = alpha_next
        self._beta = beta_next

        probs: NDArray[np.float64] = np.exp(self._log_r)
        sum_dev = abs(float(np.sum(probs)) - 1.0)
        cp_prob = float(probs[0])
        cp_prob_short = float(np.sum(probs[: min(self.short_k + 1, probs.shape[0])]))
        rl_map = int(np.argmax(probs))
        return {
            "cp_prob": cp_prob,
            "cp_prob_short": cp_prob_short,
            "run_length_map": rl_map,
            "probs": probs,
            "sum_deviation": sum_dev,
        }

    def run(
        self,
        series: Sequence[float | None] | NDArray[np.floating[Any]] | NDArray[np.integer[Any]],
    ) -> BOCPDResult:
        """Run strictly causal batch BOCPD over ``series`` starting from prior."""
        self.reset()
        n = len(series)
        cp_probs = np.zeros(n, dtype=np.float64)
        cp_prob_short = np.zeros(n, dtype=np.float64)
        run_length_map = np.zeros(n, dtype=np.int64)
        posterior_matrix = np.zeros((n, self._max_len), dtype=np.float64)
        max_dev = 0.0

        for t in range(n):
            raw_val = series[t]
            val = None if raw_val is None else float(raw_val)
            out = self.step(val)
            probs = out["probs"]
            cp_probs[t] = float(out["cp_prob"])
            cp_prob_short[t] = float(out["cp_prob_short"])
            run_length_map[t] = int(out["run_length_map"])
            posterior_matrix[t, : probs.shape[0]] = probs
            dev = float(out["sum_deviation"])
            if dev > max_dev:
                max_dev = dev

        final_probs = np.exp(self._log_r)
        return BOCPDResult(
            cp_probs=cp_probs,
            cp_prob_short=cp_prob_short,
            run_length_map=run_length_map,
            posterior_matrix=posterior_matrix,
            final_probs=final_probs,
            max_sum_deviation=max_dev,
        )


class GammaPoissonBOCPD:
    """Conjugate Gamma-Poisson BOCPD for non-negative count streams.

    Uses the exact Negative Binomial predictive distribution for count events
    such as ``DARK_VESSEL_EXCESS``, ``TANKER_RACETRACK``, and ``AIS_DARK_GAP``.
    """

    def __init__(
        self,
        hazard_lambda: float = 50.0,
        alpha0: float = 1.0,
        beta0: float = 1.0,
        max_run_length: int = 256,
        short_k: int = 3,
    ) -> None:
        log_h, log_1_minus_h = _validate_hazard_and_limits(
            hazard_lambda, max_run_length, short_k
        )
        if not math.isfinite(alpha0) or alpha0 <= 0.0:
            raise ValueError(f"alpha0 must be finite and > 0, got {alpha0!r}")
        if not math.isfinite(beta0) or beta0 <= 0.0:
            raise ValueError(f"beta0 must be finite and > 0, got {beta0!r}")

        self.hazard_lambda = float(hazard_lambda)
        self.alpha0 = float(alpha0)
        self.beta0 = float(beta0)
        self.max_run_length = int(max_run_length)
        self.short_k = int(short_k)
        self._max_len = self.max_run_length + 1
        self._log_h = log_h
        self._log_1_minus_h = log_1_minus_h

        self._log_r: NDArray[np.float64] = np.array([0.0], dtype=np.float64)
        self._alpha: NDArray[np.float64] = np.array([self.alpha0], dtype=np.float64)
        self._beta: NDArray[np.float64] = np.array([self.beta0], dtype=np.float64)

    def reset(self) -> None:
        """Reset online posterior state back to the prior at ``t = 0``."""
        self._log_r = np.array([0.0], dtype=np.float64)
        self._alpha = np.array([self.alpha0], dtype=np.float64)
        self._beta = np.array([self.beta0], dtype=np.float64)

    def _negbin_logpmf(self, k: float) -> NDArray[np.float64]:
        """Exact Negative Binomial predictive log-mass for count ``k >= 0``."""
        # Gamma(alpha, beta) shape-rate -> NB(r=alpha, p=beta/(beta+1))
        log_p = -np.log1p(1.0 / self._beta)
        log_1_minus_p = -np.log1p(self._beta)
        out: NDArray[np.float64] = (
            gammaln(k + self._alpha)
            - gammaln(self._alpha)
            - gammaln(k + 1.0)
            + self._alpha * log_p
            + k * log_1_minus_p
        )
        return out

    def step(self, x: float | None) -> dict[str, Any]:
        """Ingest one count observation and return updated posterior summaries."""
        if _is_missing(x):
            log_pred = np.zeros(self._log_r.shape[0], dtype=np.float64)
            new_log_r = _advance_log_run_lengths(
                self._log_r,
                log_pred,
                log_h=self._log_h,
                log_1_minus_h=self._log_1_minus_h,
                max_len=self._max_len,
            )
            n_new = new_log_r.shape[0]
            copy_len = n_new - 1
            alpha_next = np.empty(n_new, dtype=np.float64)
            beta_next = np.empty(n_new, dtype=np.float64)
            alpha_next[0] = self.alpha0
            beta_next[0] = self.beta0
            alpha_next[1:] = self._alpha[:copy_len]
            beta_next[1:] = self._beta[:copy_len]
        else:
            kf = float(x)  # type: ignore[arg-type]
            if kf < 0.0:
                raise ValueError(f"GammaPoissonBOCPD count must be >= 0, got {kf!r}")
            log_pred = self._negbin_logpmf(kf)
            new_log_r = _advance_log_run_lengths(
                self._log_r,
                log_pred,
                log_h=self._log_h,
                log_1_minus_h=self._log_1_minus_h,
                max_len=self._max_len,
            )
            n_new = new_log_r.shape[0]
            copy_len = n_new - 1
            alpha_next = np.empty(n_new, dtype=np.float64)
            beta_next = np.empty(n_new, dtype=np.float64)
            alpha_next[0] = self.alpha0
            beta_next[0] = self.beta0
            alpha_next[1:] = self._alpha[:copy_len] + kf
            beta_next[1:] = self._beta[:copy_len] + 1.0

        self._log_r = new_log_r
        self._alpha = alpha_next
        self._beta = beta_next

        probs: NDArray[np.float64] = np.exp(self._log_r)
        sum_dev = abs(float(np.sum(probs)) - 1.0)
        cp_prob = float(probs[0])
        cp_prob_short = float(np.sum(probs[: min(self.short_k + 1, probs.shape[0])]))
        rl_map = int(np.argmax(probs))
        return {
            "cp_prob": cp_prob,
            "cp_prob_short": cp_prob_short,
            "run_length_map": rl_map,
            "probs": probs,
            "sum_deviation": sum_dev,
        }

    def run(
        self,
        series: Sequence[float | None] | NDArray[np.floating[Any]] | NDArray[np.integer[Any]],
    ) -> BOCPDResult:
        """Run strictly causal batch BOCPD over count ``series`` from prior."""
        self.reset()
        n = len(series)
        cp_probs = np.zeros(n, dtype=np.float64)
        cp_prob_short = np.zeros(n, dtype=np.float64)
        run_length_map = np.zeros(n, dtype=np.int64)
        posterior_matrix = np.zeros((n, self._max_len), dtype=np.float64)
        max_dev = 0.0

        for t in range(n):
            raw_val = series[t]
            val = None if raw_val is None else float(raw_val)
            out = self.step(val)
            probs = out["probs"]
            cp_probs[t] = float(out["cp_prob"])
            cp_prob_short[t] = float(out["cp_prob_short"])
            run_length_map[t] = int(out["run_length_map"])
            posterior_matrix[t, : probs.shape[0]] = probs
            dev = float(out["sum_deviation"])
            if dev > max_dev:
                max_dev = dev

        final_probs = np.exp(self._log_r)
        return BOCPDResult(
            cp_probs=cp_probs,
            cp_prob_short=cp_prob_short,
            run_length_map=run_length_map,
            posterior_matrix=posterior_matrix,
            final_probs=final_probs,
            max_sum_deviation=max_dev,
        )
