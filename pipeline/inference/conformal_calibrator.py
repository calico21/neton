"""Split Conformal probability calibration and StateSpacePosterior assembly.

Supports monotonic ``beta`` (Kull et al. 2017), ``platt``, and ``isotonic``
(PAVA) calibration fitted strictly on a calibration fold, combined with finite-
sample split conformal quantiles ``q_{1-alpha}``. Intervals widen monotonically
with Contradiction Entropy ``H``.

Strict production invariant: when ``strict_production and voting_domains_active == 0``,
``p_point`` is capped at ``<= 0.35`` and tagged ``INSUFFICIENT_PHYSICAL_DATA``.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy.optimize import minimize

from pipeline.contracts_v4 import StateSpacePosterior
from pipeline.inference.bocpd import BOCPDResult
from pipeline.inference.hawkes_cascade import HawkesResult
from pipeline.inference.regime_hmm import HMMResult

_STRICT_ZERO_DOMAIN_CAP = 0.35
_VALID_METHODS = frozenset({"beta", "platt", "isotonic"})


@dataclass(frozen=True)
class ConformalPrediction:
    """Calibrated point probability with finite-sample conformal interval."""

    p_point: float
    p_low: float
    p_high: float
    coverage_guarantee: float
    data_coverage_tag: str
    entropy_widening: float


def _sigmoid_arr(x: NDArray[np.float64]) -> NDArray[np.float64]:
    clipped = np.clip(x, -40.0, 40.0)
    out: NDArray[np.float64] = 1.0 / (1.0 + np.exp(-clipped))
    return out


def _fit_pava(
    scores: NDArray[np.float64],
    labels: NDArray[np.float64],
) -> tuple[NDArray[np.float64], NDArray[np.float64]]:
    """Pool Adjacent Violators Algorithm for monotonic non-decreasing calibration."""
    order = np.argsort(scores, kind="mergesort")
    sx = scores[order]
    sy = labels[order]

    # Maintain stack of blocks: [sum_y, weight, x_sum].
    blocks: list[list[float]] = []
    for x_val, y_val in zip(sx.tolist(), sy.tolist(), strict=True):
        blocks.append([float(y_val), 1.0, float(x_val)])
        while len(blocks) >= 2:
            prev_mean = blocks[-2][0] / blocks[-2][1]
            curr_mean = blocks[-1][0] / blocks[-1][1]
            if prev_mean <= curr_mean:
                break
            last = blocks.pop()
            blocks[-1][0] += last[0]
            blocks[-1][1] += last[1]
            blocks[-1][2] += last[2]

    xs = np.array([b[2] / b[1] for b in blocks], dtype=np.float64)
    ys = np.array([min(max(b[0] / b[1], 0.0), 1.0) for b in blocks], dtype=np.float64)
    return xs, ys


class SplitConformalCalibrator:
    """Distribution-free split conformal calibrator with entropy widening."""

    def __init__(
        self,
        alpha: float = 0.10,
        method: str = "beta",
        *,
        entropy_scale: float = 0.25,
        l2_reg: float = 1e-2,
    ) -> None:
        if not math.isfinite(alpha) or not (0.0 < alpha < 1.0):
            raise ValueError(f"alpha must be in (0, 1), got {alpha!r}")
        if method not in _VALID_METHODS:
            raise ValueError(f"method must be one of {sorted(_VALID_METHODS)}, got {method!r}")
        if not math.isfinite(entropy_scale) or entropy_scale < 0.0:
            raise ValueError(f"entropy_scale must be finite and >= 0, got {entropy_scale!r}")
        if not math.isfinite(l2_reg) or l2_reg < 0.0:
            raise ValueError(f"l2_reg must be finite and >= 0, got {l2_reg!r}")

        self.alpha = float(alpha)
        self.method = str(method)
        self.entropy_scale = float(entropy_scale)
        self.l2_reg = float(l2_reg)
        self.q_hat: float = 0.5
        self._fitted: bool = False

        # Parametric weights (beta: [a, b, c]; platt: [a, b]).
        self._params: NDArray[np.float64] = np.array([1.0, 1.0, 0.0], dtype=np.float64)
        self._iso_x: NDArray[np.float64] = np.array([0.0, 1.0], dtype=np.float64)
        self._iso_y: NDArray[np.float64] = np.array([0.0, 1.0], dtype=np.float64)

    def _calibrate_array(self, scores: NDArray[np.float64]) -> NDArray[np.float64]:
        s = np.clip(scores.astype(np.float64, copy=False), 1e-6, 1.0 - 1e-6)
        if self.method == "beta":
            a, b, c = float(self._params[0]), float(self._params[1]), float(self._params[2])
            logits = a * np.log(s) - b * np.log(1.0 - s) + c
            return _sigmoid_arr(logits)
        if self.method == "platt":
            a, c = float(self._params[0]), float(self._params[1])
            return _sigmoid_arr(a * scores + c)
        # isotonic
        interp: NDArray[np.float64] = np.interp(scores, self._iso_x, self._iso_y).astype(np.float64)
        return np.clip(interp, 0.0, 1.0)

    def fit(
        self,
        scores: Sequence[float] | NDArray[np.floating[Any]],
        labels: Sequence[int | float] | NDArray[np.floating[Any]] | NDArray[np.integer[Any]],
    ) -> SplitConformalCalibrator:
        """Fit calibrator and finite-sample nonconformity quantile on a calibration fold."""
        s_arr = np.asarray(scores, dtype=np.float64)
        y_arr = np.asarray(labels, dtype=np.float64)
        if s_arr.ndim != 1 or y_arr.ndim != 1 or s_arr.shape[0] != y_arr.shape[0]:
            raise ValueError("scores and labels must be 1D sequences of equal length")
        n = s_arr.shape[0]
        if n < 2:
            raise ValueError(f"Need at least 2 calibration samples, got {n}")
        if not np.all(np.isfinite(s_arr)) or not np.all(np.isfinite(y_arr)):
            raise ValueError("scores and labels must be finite")
        if not np.all((y_arr == 0.0) | (y_arr == 1.0)):
            raise ValueError("labels must be strictly binary in {0, 1}")

        if self.method == "beta":
            sc = np.clip(s_arr, 1e-6, 1.0 - 1e-6)
            f1 = np.log(sc)
            f2 = -np.log(1.0 - sc)

            def _loss_beta(theta: NDArray[np.float64]) -> float:
                a, b, c = float(theta[0]), float(theta[1]), float(theta[2])
                z = np.clip(a * f1 + b * f2 + c, -40.0, 40.0)
                nll = float(np.mean(np.logaddexp(0.0, z) - y_arr * z))
                reg = 0.5 * self.l2_reg * ((a - 1.0) ** 2 + (b - 1.0) ** 2 + c**2)
                return nll + reg

            res = minimize(
                _loss_beta,
                x0=np.array([1.0, 1.0, 0.0], dtype=np.float64),
                method="L-BFGS-B",
                bounds=[(0.0, 10.0), (0.0, 10.0), (-10.0, 10.0)],
            )
            self._params = np.asarray(res.x, dtype=np.float64)

        elif self.method == "platt":

            def _loss_platt(theta: NDArray[np.float64]) -> float:
                a, c = float(theta[0]), float(theta[1])
                z = np.clip(a * s_arr + c, -40.0, 40.0)
                nll = float(np.mean(np.logaddexp(0.0, z) - y_arr * z))
                reg = 0.5 * self.l2_reg * ((a - 1.0) ** 2 + c**2)
                return nll + reg

            res = minimize(
                _loss_platt,
                x0=np.array([1.0, 0.0], dtype=np.float64),
                method="L-BFGS-B",
                bounds=[(0.0, 20.0), (-20.0, 20.0)],
            )
            self._params = np.asarray(res.x, dtype=np.float64)

        else:
            self._iso_x, self._iso_y = _fit_pava(s_arr, y_arr)

        cal_probs = self._calibrate_array(s_arr)
        residuals = np.abs(y_arr - cal_probs)
        q_level = min(1.0, math.ceil((n + 1) * (1.0 - self.alpha)) / float(n))
        self.q_hat = float(np.clip(np.quantile(residuals, q_level, method="higher"), 0.0, 1.0))
        self._fitted = True
        return self

    def predict(
        self,
        score: float,
        *,
        contradiction_entropy_h: float = 0.0,
        voting_domains_active: int = 1,
        strict_production: bool = True,
    ) -> ConformalPrediction:
        """Emit calibrated probability and finite-sample conformal interval."""
        if not self._fitted:
            raise RuntimeError("SplitConformalCalibrator must be fitted before calling predict()")
        if not math.isfinite(score):
            raise ValueError(f"score must be finite, got {score!r}")
        if voting_domains_active < 0:
            raise ValueError(f"voting_domains_active must be >= 0, got {voting_domains_active!r}")

        ent_h = (
            max(0.0, float(contradiction_entropy_h))
            if math.isfinite(contradiction_entropy_h)
            else 0.0
        )
        cal_val = self._calibrate_array(np.array([score], dtype=np.float64))[0]
        p_raw = float(np.clip(cal_val, 0.0, 1.0))
        entropy_widening = float(self.entropy_scale * ent_h)
        half_width = self.q_hat + entropy_widening

        p_low = float(np.clip(p_raw - half_width, 0.0, 1.0))
        p_high = float(np.clip(p_raw + half_width, 0.0, 1.0))

        if strict_production and voting_domains_active == 0:
            p_point = min(p_raw, _STRICT_ZERO_DOMAIN_CAP)
            p_low = min(p_low, p_point)
            p_high = max(p_high, p_point)
            coverage_tag = "INSUFFICIENT_PHYSICAL_DATA"
        elif voting_domains_active >= 2:
            p_point = p_raw
            coverage_tag = "SUFFICIENT_PHYSICAL_DATA"
        elif voting_domains_active == 1:
            p_point = p_raw
            coverage_tag = "SINGLE_DOMAIN_PHYSICAL"
        else:
            p_point = p_raw
            coverage_tag = "UNCONSTRAINED_NON_STRICT"

        return ConformalPrediction(
            p_point=p_point,
            p_low=p_low,
            p_high=p_high,
            coverage_guarantee=1.0 - self.alpha,
            data_coverage_tag=coverage_tag,
            entropy_widening=entropy_widening,
        )

    def evaluate_coverage(
        self,
        scores: Sequence[float] | NDArray[np.floating[Any]],
        labels: Sequence[int | float] | NDArray[np.floating[Any]] | NDArray[np.integer[Any]],
    ) -> float:
        """Compute empirical conformal interval coverage on a held-out fold."""
        if not self._fitted:
            raise RuntimeError("SplitConformalCalibrator must be fitted before evaluate_coverage()")
        s_arr = np.asarray(scores, dtype=np.float64)
        y_arr = np.asarray(labels, dtype=np.float64)
        if s_arr.shape[0] == 0 or s_arr.shape[0] != y_arr.shape[0]:
            raise ValueError("scores and labels must be non-empty with equal length")
        cal_probs = self._calibrate_array(s_arr)
        lows = np.clip(cal_probs - self.q_hat, 0.0, 1.0)
        highs = np.clip(cal_probs + self.q_hat, 0.0, 1.0)
        covered = (y_arr >= lows) & (y_arr <= highs)
        return float(np.mean(covered))


def build_state_space_posterior(
    *,
    posterior_id: str,
    aoi_id: str,
    t_v: datetime,
    t_k: datetime,
    bocpd_result: BOCPDResult,
    hawkes_result: HawkesResult,
    hmm_result: HMMResult,
    conformal_pred: ConformalPrediction,
    contradiction_entropy_h: float,
    voting_domains_active: int,
    evidence_ids: Sequence[str] | None = None,
) -> StateSpacePosterior:
    """Assemble a validated ``pipeline.contracts_v4.StateSpacePosterior``."""
    from pipeline.contracts_v4 import ALL_ESCALATION_STATES

    cp_prob = float(bocpd_result.cp_prob_short[-1]) if bocpd_result.cp_prob_short.size > 0 else 0.0
    cp_prob = float(np.clip(cp_prob, 0.0, 1.0))
    rl_map = int(bocpd_result.run_length_map[-1]) if bocpd_result.run_length_map.size > 0 else 0

    vec = hmm_result.final_state_probs.astype(np.float64, copy=False)
    vec_sum = float(np.sum(vec))
    norm_vec = vec / vec_sum if vec_sum > 0.0 else np.full(len(ALL_ESCALATION_STATES), 0.2)
    hmm_probs = {
        state_name: float(norm_vec[i]) for i, state_name in enumerate(ALL_ESCALATION_STATES)
    }

    return StateSpacePosterior(
        posterior_id=posterior_id,
        aoi_id=aoi_id,
        t_v=t_v,
        t_k=t_k,
        bocpd_cp_prob=cp_prob,
        bocpd_run_length_map=max(0, rl_map),
        hawkes_intensity=max(0.0, float(hawkes_result.final_intensity_total)),
        hawkes_branching_ratio=max(0.0, float(hawkes_result.branching_ratio)),
        hmm_state_probs=hmm_probs,
        dominant_state=hmm_result.dominant_state,
        p_point=conformal_pred.p_point,
        conformal_interval_low=conformal_pred.p_low,
        conformal_interval_high=conformal_pred.p_high,
        contradiction_entropy_H=max(0.0, float(contradiction_entropy_h)),
        voting_domains_active=max(0, int(voting_domains_active)),
        data_coverage_tag=conformal_pred.data_coverage_tag,
        evidence_ids=list(evidence_ids) if evidence_ids is not None else [],
    )
