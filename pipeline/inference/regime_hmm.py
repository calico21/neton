"""Strictly causal Forward-Only 5-State Escalation HMM.

Covers all five ``EscalationState`` regimes:
``S0_PEACE_BASELINE``, ``S1_LOGISTICS_STAGING``, ``S2_SHAPING_EW_ISR``,
``S3_IMMINENT_EXECUTION``, and ``S4_BLUFF_DEESCALATION``.

Runs strictly the Forward algorithm:
    alpha_t(s) proportional to P(Y_t | S_t = s) * sum_{s'} alpha_{t-1}(s') A_{s', s}
NO backward pass, NO Viterbi smoother. Missing/``None``/``NaN`` features are
marginalized cleanly (likelihood factor ``1.0``), never imputed as zero.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import numpy as np
from numpy.typing import NDArray
from scipy.special import logsumexp

from pipeline.contracts_v4 import EscalationState

_STATES: tuple[EscalationState, ...] = (
    EscalationState.S0_PEACE_BASELINE,
    EscalationState.S1_LOGISTICS_STAGING,
    EscalationState.S2_SHAPING_EW_ISR,
    EscalationState.S3_IMMINENT_EXECUTION,
    EscalationState.S4_BLUFF_DEESCALATION,
)
_N_STATES = 5
_STATE_TO_IDX: dict[EscalationState, int] = {s: i for i, s in enumerate(_STATES)}
_DEFAULT_FEATURE_NAMES: tuple[str, ...] = (
    "logistics_score",
    "isr_ew_score",
    "kinetic_score",
    "deescalation_score",
    "anomaly_count_z",
)


@dataclass(frozen=True)
class HMMResult:
    """Strictly causal forward-filtered posterior over escalation states."""

    state_probs_seq: NDArray[np.float64]
    final_state_probs: NDArray[np.float64]
    dominant_state: EscalationState
    log_likelihood: float


def _parse_state_label(label: EscalationState | str | int) -> int:
    if isinstance(label, EscalationState):
        return _STATE_TO_IDX[label]
    if isinstance(label, int) and not isinstance(label, bool):
        if 0 <= label < _N_STATES:
            return label
        raise ValueError(f"State integer index out of range [0, 4]: {label}")
    if isinstance(label, str):
        try:
            return _STATE_TO_IDX[EscalationState(label)]
        except ValueError as exc:
            raise ValueError(f"Unknown EscalationState label: {label!r}") from exc
    raise ValueError(f"Unsupported state label type: {type(label).__name__}")


def _to_obs_matrix(
    obs_seq: (
        NDArray[np.floating[Any]]
        | Sequence[Sequence[float | None]]
        | Sequence[Mapping[str, float | None]]
    ),
    n_features: int,
    feature_names: tuple[str, ...] | None,
) -> NDArray[np.float64]:
    if isinstance(obs_seq, np.ndarray):
        arr = np.asarray(obs_seq, dtype=np.float64)
        if arr.ndim != 2 or arr.shape[1] != n_features:
            raise ValueError(f"obs_seq array must have shape (T, {n_features}), got {arr.shape}")
        return arr

    t_len = len(obs_seq)
    out = np.full((t_len, n_features), np.nan, dtype=np.float64)
    for t, row in enumerate(obs_seq):
        if isinstance(row, Mapping):
            if feature_names is None:
                raise ValueError(
                    "Mapping observations require feature_names to be set on EscalationHMM"
                )
            for d, name in enumerate(feature_names):
                val = row.get(name)
                if val is not None:
                    vf = float(val)
                    if math.isfinite(vf):
                        out[t, d] = vf
        else:
            if len(row) != n_features:
                raise ValueError(f"Observation row {t} length {len(row)} != {n_features}")
            for d, val in enumerate(row):
                if val is not None:
                    vf = float(val)
                    if math.isfinite(vf):
                        out[t, d] = vf
    return out


class EscalationHMM:
    """Strictly causal 5-state diagonal-Gaussian Hidden Markov Model."""

    def __init__(
        self,
        init_probs: Sequence[float] | NDArray[np.floating[Any]],
        transition_matrix: Sequence[Sequence[float]] | NDArray[np.floating[Any]],
        means: Sequence[Sequence[float]] | NDArray[np.floating[Any]],
        variances: Sequence[Sequence[float]] | NDArray[np.floating[Any]],
        feature_names: Sequence[str] | None = None,
    ) -> None:
        pi = np.asarray(init_probs, dtype=np.float64)
        trans = np.asarray(transition_matrix, dtype=np.float64)
        mu = np.asarray(means, dtype=np.float64)
        var = np.asarray(variances, dtype=np.float64)

        if pi.shape != (_N_STATES,):
            raise ValueError(f"init_probs must have shape ({_N_STATES},), got {pi.shape}")
        if not np.all(np.isfinite(pi)) or not np.all(pi >= 0.0) or float(np.sum(pi)) <= 0.0:
            raise ValueError("init_probs must be finite, non-negative, with positive sum")
        pi = pi / float(np.sum(pi))

        if trans.shape != (_N_STATES, _N_STATES):
            raise ValueError(
                f"transition_matrix must have shape ({_N_STATES}, {_N_STATES}), got {trans.shape}"
            )
        if not np.all(np.isfinite(trans)) or not np.all(trans >= 0.0):
            raise ValueError("transition_matrix must be finite and non-negative")
        row_sums = np.sum(trans, axis=1, keepdims=True)
        if not np.all(row_sums > 0.0):
            raise ValueError("Every row of transition_matrix must have positive sum")
        trans = trans / row_sums

        if mu.ndim != 2 or mu.shape[0] != _N_STATES or mu.shape[1] < 1:
            raise ValueError(f"means must have shape ({_N_STATES}, D>=1), got {mu.shape}")
        d = int(mu.shape[1])
        if var.shape != (_N_STATES, d):
            raise ValueError(f"variances must have shape ({_N_STATES}, {d}), got {var.shape}")
        if not np.all(np.isfinite(mu)):
            raise ValueError("means must be finite")
        if not np.all(np.isfinite(var)) or not np.all(var > 0.0):
            raise ValueError("variances must be finite and strictly > 0")

        names: tuple[str, ...] | None = None
        if feature_names is not None:
            if len(feature_names) != d:
                raise ValueError(
                    f"feature_names length {len(feature_names)} != n_features {d}"
                )
            names = tuple(str(f) for f in feature_names)

        self.states: tuple[EscalationState, ...] = _STATES
        self.n_states: int = _N_STATES
        self.n_features: int = d
        self.feature_names: tuple[str, ...] | None = names
        self.init_probs: NDArray[np.float64] = pi.copy()
        self.transition_matrix: NDArray[np.float64] = trans.copy()
        self.means: NDArray[np.float64] = mu.copy()
        self.variances: NDArray[np.float64] = var.copy()

        self._log_pi: NDArray[np.float64] = np.where(
            pi > 0.0, np.log(np.maximum(pi, 1e-300)), -np.inf
        )
        self._log_trans: NDArray[np.float64] = np.where(
            trans > 0.0, np.log(np.maximum(trans, 1e-300)), -np.inf
        )
        self._log_norm_const: NDArray[np.float64] = -0.5 * (
            math.log(2.0 * math.pi) + np.log(self.variances)
        )

    def _emission_log_likelihood(self, obs_row: NDArray[np.float64]) -> NDArray[np.float64]:
        """Compute per-state log-likelihood, marginalizing missing/NaN features as 1.0."""
        finite_mask = np.isfinite(obs_row)
        if not np.any(finite_mask):
            return np.zeros(_N_STATES, dtype=np.float64)
        y = obs_row[finite_mask][None, :]
        mu = self.means[:, finite_mask]
        var = self.variances[:, finite_mask]
        c = self._log_norm_const[:, finite_mask]
        ll = np.sum(c - 0.5 * np.square(y - mu) / var, axis=1)
        out: NDArray[np.float64] = ll.astype(np.float64, copy=False)
        return out

    def forward(
        self,
        obs_seq: (
            NDArray[np.floating[Any]]
            | Sequence[Sequence[float | None]]
            | Sequence[Mapping[str, float | None]]
        ),
    ) -> HMMResult:
        """Run strictly causal forward filtering over ``obs_seq``."""
        y_mat = _to_obs_matrix(obs_seq, self.n_features, self.feature_names)
        t_len = y_mat.shape[0]
        if t_len == 0:
            probs = self.init_probs.copy()
            dom = _STATES[int(np.argmax(probs))]
            return HMMResult(
                state_probs_seq=np.zeros((0, _N_STATES), dtype=np.float64),
                final_state_probs=probs,
                dominant_state=dom,
                log_likelihood=0.0,
            )

        state_probs_seq = np.zeros((t_len, _N_STATES), dtype=np.float64)
        total_ll = 0.0

        log_emit = self._emission_log_likelihood(y_mat[0])
        log_alpha_u = self._log_pi + log_emit
        log_z = float(logsumexp(log_alpha_u))
        if not math.isfinite(log_z):
            log_alpha = np.full(_N_STATES, -math.log(_N_STATES), dtype=np.float64)
        else:
            log_alpha = log_alpha_u - log_z
            total_ll += log_z
        state_probs_seq[0] = np.exp(log_alpha)

        for t in range(1, t_len):
            # log_pred[s] = logsumexp_{s'} (log_alpha[s'] + log A[s', s])
            log_pred = logsumexp(log_alpha[:, None] + self._log_trans, axis=0)
            log_emit = self._emission_log_likelihood(y_mat[t])
            log_alpha_u = log_pred + log_emit
            log_z = float(logsumexp(log_alpha_u))
            if not math.isfinite(log_z):
                log_alpha = np.full(_N_STATES, -math.log(_N_STATES), dtype=np.float64)
            else:
                log_alpha = log_alpha_u - log_z
                total_ll += log_z
            state_probs_seq[t] = np.exp(log_alpha)

        final_probs = state_probs_seq[-1].copy()
        dominant = _STATES[int(np.argmax(final_probs))]
        return HMMResult(
            state_probs_seq=state_probs_seq,
            final_state_probs=final_probs,
            dominant_state=dominant,
            log_likelihood=total_ll,
        )

    def probs_dict(self, probs: NDArray[np.float64] | None = None) -> dict[str, float]:
        """Convert a length-5 state vector into a dict keyed by ``EscalationState``."""
        vec = self.init_probs if probs is None else probs
        if vec.shape != (_N_STATES,):
            raise ValueError(f"Expected vector of shape ({_N_STATES},), got {vec.shape}")
        norm = vec / float(np.sum(vec))
        return {state.value: float(norm[i]) for i, state in enumerate(_STATES)}


def default_prior_hmm(
    feature_names: Sequence[str] | None = None,
) -> EscalationHMM:
    """Return a weakly informative prior 5-state Escalation HMM."""
    names = tuple(feature_names) if feature_names is not None else _DEFAULT_FEATURE_NAMES
    d = len(names)
    if d < 1:
        raise ValueError("feature_names must be non-empty")

    init_probs = np.array([0.70, 0.14, 0.08, 0.03, 0.05], dtype=np.float64)
    trans = np.array(
        [
            [0.86, 0.08, 0.02, 0.01, 0.03],  # S0_PEACE_BASELINE
            [0.10, 0.72, 0.10, 0.02, 0.06],  # S1_LOGISTICS_STAGING
            [0.05, 0.08, 0.69, 0.10, 0.08],  # S2_SHAPING_EW_ISR
            [0.02, 0.04, 0.12, 0.74, 0.08],  # S3_IMMINENT_EXECUTION
            [0.24, 0.08, 0.06, 0.02, 0.60],  # S4_BLUFF_DEESCALATION
        ],
        dtype=np.float64,
    )

    # Canonical 5-feature centers: [logistics, isr_ew, kinetic, deescalation, anomaly_z]
    canonical_means = np.array(
        [
            [0.10, 0.10, 0.05, 0.25, 0.00],  # S0
            [0.65, 0.25, 0.10, 0.15, 0.80],  # S1
            [0.70, 0.78, 0.28, 0.10, 1.80],  # S2
            [0.85, 0.88, 0.85, 0.05, 3.00],  # S3
            [0.45, 0.40, 0.12, 0.78, 0.60],  # S4
        ],
        dtype=np.float64,
    )
    if d == 5:
        means = canonical_means
    elif d < 5:
        means = canonical_means[:, :d]
    else:
        means = np.zeros((_N_STATES, d), dtype=np.float64)
        means[:, :5] = canonical_means
        means[:, 5:] = np.array([[0.0], [0.4], [0.8], [1.4], [0.3]], dtype=np.float64)

    variances = np.full((_N_STATES, d), 0.25, dtype=np.float64)
    return EscalationHMM(
        init_probs=init_probs,
        transition_matrix=trans,
        means=means,
        variances=variances,
        feature_names=names,
    )


def fit_supervised(
    obs_list: (
        NDArray[np.floating[Any]]
        | Sequence[Sequence[float | None]]
        | Sequence[Mapping[str, float | None]]
    ),
    state_labels: Sequence[EscalationState | str | int],
    *,
    reg_var: float = 0.1,
    smoothing: float = 1.0,
    feature_names: Sequence[str] | None = None,
) -> EscalationHMM:
    """Supervised MLE fit (training-fold only) for the 5-state Escalation HMM.

    Missing/``None``/``NaN`` entries are excluded cleanly from per-feature mean
    and variance estimates. Unobserved states fall back to ``default_prior_hmm``
    emission parameters regularized by ``reg_var``.
    """
    if not math.isfinite(reg_var) or reg_var <= 0.0:
        raise ValueError(f"reg_var must be finite and > 0, got {reg_var!r}")
    if not math.isfinite(smoothing) or smoothing <= 0.0:
        raise ValueError(f"smoothing must be finite and > 0, got {smoothing!r}")

    n_obs = len(obs_list)
    if n_obs == 0 or n_obs != len(state_labels):
        raise ValueError("obs_list and state_labels must be non-empty with equal length")

    names_tuple: tuple[str, ...] | None
    if isinstance(obs_list, np.ndarray):
        if obs_list.ndim != 2 or obs_list.shape[1] < 1:
            raise ValueError("obs_list ndarray must have shape (T, D>=1)")
        d = int(obs_list.shape[1])
        names_tuple = tuple(feature_names) if feature_names is not None else None
        y_mat = np.asarray(obs_list, dtype=np.float64)
    elif isinstance(obs_list[0], Mapping):
        if feature_names is not None:
            names_tuple = tuple(feature_names)
        else:
            seen_keys: list[str] = []
            for row in obs_list:
                if isinstance(row, Mapping):
                    for k in row:
                        if k not in seen_keys:
                            seen_keys.append(str(k))
            names_tuple = tuple(seen_keys)
        if not names_tuple:
            raise ValueError("Cannot infer feature_names from empty mapping observations")
        d = len(names_tuple)
        y_mat = _to_obs_matrix(obs_list, d, names_tuple)
    else:
        d = len(obs_list[0])
        if d < 1:
            raise ValueError("Observation vectors must have at least 1 feature")
        names_tuple = tuple(feature_names) if feature_names is not None else None
        y_mat = _to_obs_matrix(obs_list, d, names_tuple)

    labels = np.array([_parse_state_label(lbl) for lbl in state_labels], dtype=np.int64)
    prior_names = names_tuple if names_tuple is not None else [f"f{i}" for i in range(d)]
    prior = default_prior_hmm(prior_names)

    init_counts = np.full(_N_STATES, smoothing, dtype=np.float64)
    init_counts[labels[0]] += 1.0
    init_probs = init_counts / float(np.sum(init_counts))

    trans_counts = np.full((_N_STATES, _N_STATES), smoothing, dtype=np.float64)
    for t in range(n_obs - 1):
        trans_counts[labels[t], labels[t + 1]] += 1.0
    trans_mat = trans_counts / np.sum(trans_counts, axis=1, keepdims=True)

    means = prior.means.copy()
    variances = np.maximum(prior.variances.copy(), reg_var)
    for s in range(_N_STATES):
        mask_s = labels == s
        if not np.any(mask_s):
            continue
        sub = y_mat[mask_s]
        for j in range(d):
            col = sub[:, j]
            valid = col[np.isfinite(col)]
            if valid.size == 0:
                continue
            mu_j = float(np.mean(valid))
            var_j = float(np.var(valid)) if valid.size > 1 else 0.0
            means[s, j] = mu_j
            variances[s, j] = var_j + reg_var

    return EscalationHMM(
        init_probs=init_probs,
        transition_matrix=trans_mat,
        means=means,
        variances=variances,
        feature_names=names_tuple,
    )
