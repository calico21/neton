"""Continuous-time stochastic & causal inference core for Neton v4 — OMNISCIENCE."""

from __future__ import annotations

from pipeline.inference.bocpd import (
    BOCPDResult,
    GammaPoissonBOCPD,
    NormalInverseGammaBOCPD,
)
from pipeline.inference.conformal_calibrator import (
    ConformalPrediction,
    SplitConformalCalibrator,
    build_state_space_posterior,
)
from pipeline.inference.epistemic_fusion import (
    cluster_and_fuse_log_odds,
    compute_contradiction_entropy,
    compute_simhash,
    hamming_distance,
)
from pipeline.inference.hawkes_cascade import (
    HawkesRegime,
    HawkesResult,
    MultivariateHawkes,
    fit_hawkes_em,
)
from pipeline.inference.regime_hmm import (
    EscalationHMM,
    HMMResult,
    default_prior_hmm,
    fit_supervised,
)
from pipeline.inference.transfer_entropy import (
    TransferEntropyResult,
    compute_granger_f_test,
    compute_transfer_entropy,
)

__all__ = [
    "BOCPDResult",
    "ConformalPrediction",
    "EscalationHMM",
    "GammaPoissonBOCPD",
    "HMMResult",
    "HawkesRegime",
    "HawkesResult",
    "MultivariateHawkes",
    "NormalInverseGammaBOCPD",
    "SplitConformalCalibrator",
    "TransferEntropyResult",
    "build_state_space_posterior",
    "cluster_and_fuse_log_odds",
    "compute_contradiction_entropy",
    "compute_granger_f_test",
    "compute_simhash",
    "compute_transfer_entropy",
    "default_prior_hmm",
    "fit_hawkes_em",
    "fit_supervised",
    "hamming_distance",
]
