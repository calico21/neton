"""Adversarial tests for v4.2 monotonic LGBM, nested M4 stacker, CQR, and M0 shrinkage."""

from __future__ import annotations

import numpy as np
import pytest

from pipeline.quant.models_v4_2 import (
    COMBINED_12_FEATURES,
    MACRO_CROSS_ASSET_FEATURES,
    MONOTONE_CONSTRAINTS_12,
    OSINT_PHYSICAL_RESIDUAL_FEATURES,
    M0ClimatologyPrior,
    M1ArmAMacroPrice,
    M2SparseL2LinearV42,
    M3MonotonicShallowLGBM,
    M4NestedLogOddsStacker,
    fit_predict_regression_cqr,
)


def _bce(y: np.ndarray, p: np.ndarray) -> float:
    pc = np.clip(p, 1e-7, 1.0 - 1e-7)
    return float(-np.mean(y * np.log(pc) + (1.0 - y) * np.log(1.0 - pc)))


def test_m3_monotonic_lgbm_strictly_obeys_all_plus_one_constraints() -> None:
    """Sweeping ANY +1 constrained feature upward MUST NEVER decrease M3 probability."""
    rng = np.random.default_rng(42)
    n_train = 600
    x_tr = rng.standard_normal((n_train, len(COMBINED_12_FEATURES)))
    # Inject DELIBERATELY ANTI-MONOTONE (negative) signal on several columns to stress-test
    # constraint enforcement aggressively!
    logits = (
        0.9 * x_tr[:, 0]
        - 1.2 * x_tr[:, 1]
        + 0.7 * x_tr[:, 6]
        - 0.8 * x_tr[:, 9]
        - 0.9 * x_tr[:, 11]
        + 0.5 * rng.standard_normal(n_train)
    )
    y_tr = (rng.uniform(size=n_train) < 1.0 / (1.0 + np.exp(-logits))).astype(np.float64)

    model = M3MonotonicShallowLGBM(random_state=42)
    model.fit(x_tr, y_tr)
    assert model.platt_a_ >= 0.0

    # Test sweeps on 5 distinct anchor rows across all 12 features.
    anchors = np.array(
        [
            np.zeros(12),
            np.full(12, -1.0),
            np.full(12, 1.0),
            rng.standard_normal(12),
            rng.standard_normal(12),
        ],
        dtype=np.float64,
    )
    sweep_vals = np.linspace(-3.0, 3.0, 25)
    for j, (feat_name, constraint) in enumerate(
        zip(COMBINED_12_FEATURES, MONOTONE_CONSTRAINTS_12, strict=True)
    ):
        if constraint != 1:
            continue
        for anchor in anchors:
            grid = np.repeat(anchor[None, :], sweep_vals.size, axis=0)
            grid[:, j] = sweep_vals
            probs = model.predict_proba(grid)
            diffs = np.diff(probs)
            assert np.all(diffs >= -1e-12), (
                f"Monotonicity violated on {feat_name} (col {j}): min_diff={float(np.min(diffs))}"
            )


def test_m4_nested_stacker_reverts_to_m1_on_pure_gaussian_noise() -> None:
    """When OSINT residual features are pure noise, M4 MUST revert to M1 (Δlogloss ~ 0)."""
    for seed in (10, 20, 30):
        rng = np.random.default_rng(seed)
        n_tr = 500
        n_va = 300
        x_macro_tr = rng.standard_normal((n_tr, len(MACRO_CROSS_ASSET_FEATURES)))
        x_macro_va = rng.standard_normal((n_va, len(MACRO_CROSS_ASSET_FEATURES)))

        w_true = np.array([1.2, -0.8, 0.7, 0.0, 0.5, -0.4, 0.6, 0.0, 0.0, -0.3])
        p_true_tr = 1.0 / (1.0 + np.exp(-(x_macro_tr @ w_true)))
        p_true_va = 1.0 / (1.0 + np.exp(-(x_macro_va @ w_true)))
        y_tr = rng.binomial(1, p_true_tr).astype(np.float64)
        y_va = rng.binomial(1, p_true_va).astype(np.float64)

        m1 = M1ArmAMacroPrice()
        m1.fit(x_macro_tr, y_tr)
        p_m1_tr = m1.predict_proba(x_macro_tr)
        p_m1_va = m1.predict_proba(x_macro_va)

        # Pure i.i.d. Gaussian noise OSINT residuals
        x_osint_tr = rng.standard_normal((n_tr, len(OSINT_PHYSICAL_RESIDUAL_FEATURES)))
        x_osint_va = rng.standard_normal((n_va, len(OSINT_PHYSICAL_RESIDUAL_FEATURES)))

        m4 = M4NestedLogOddsStacker()
        m4.fit(x_osint_tr, y_tr, p_m1_tr)
        p_m4_va = m4.predict_proba(x_osint_va, p_m1_va)

        loss_m1 = _bce(y_va, p_m1_va)
        loss_m4 = _bce(y_va, p_m4_va)
        assert abs(loss_m4 - loss_m1) < 0.02, (
            f"seed={seed}: M4 overfit pure noise: loss_m1={loss_m1:.4f}, loss_m4={loss_m4:.4f}, "
            f"c_resid={m4.best_c_resid_}"
        )
        assert m4.best_c_resid_ <= 0.05


def test_m4_nested_stacker_activates_on_genuine_orthogonal_signal() -> None:
    """Non-vacuous check: M4 MUST activate and improve logloss when OSINT signal is real."""
    rng = np.random.default_rng(777)
    n_tr, n_va = 600, 300
    x_macro_tr = rng.standard_normal((n_tr, len(MACRO_CROSS_ASSET_FEATURES)))
    x_macro_va = rng.standard_normal((n_va, len(MACRO_CROSS_ASSET_FEATURES)))
    x_osint_tr = rng.standard_normal((n_tr, len(OSINT_PHYSICAL_RESIDUAL_FEATURES)))
    x_osint_va = rng.standard_normal((n_va, len(OSINT_PHYSICAL_RESIDUAL_FEATURES)))

    eta_tr = 0.8 * x_macro_tr[:, 0] + 1.5 * x_osint_tr[:, 0] + 1.1 * x_osint_tr[:, 2]
    eta_va = 0.8 * x_macro_va[:, 0] + 1.5 * x_osint_va[:, 0] + 1.1 * x_osint_va[:, 2]
    y_tr = rng.binomial(1, 1.0 / (1.0 + np.exp(-eta_tr))).astype(np.float64)
    y_va = rng.binomial(1, 1.0 / (1.0 + np.exp(-eta_va))).astype(np.float64)

    m1 = M1ArmAMacroPrice().fit(x_macro_tr, y_tr)
    p_m1_tr = m1.predict_proba(x_macro_tr)
    p_m1_va = m1.predict_proba(x_macro_va)

    m4 = M4NestedLogOddsStacker().fit(x_osint_tr, y_tr, p_m1_tr)
    p_m4_va = m4.predict_proba(x_osint_va, p_m1_va)
    assert m4.best_c_resid_ > 0.0
    assert _bce(y_va, p_m4_va) < _bce(y_va, p_m1_va) - 0.05


@pytest.mark.parametrize("model_kind", ["ridge", "lgbm_mono"])
def test_fit_predict_regression_cqr_coverage_and_non_crossing(model_kind: str) -> None:
    """CQR with alpha=0.20 MUST achieve ~0.80 coverage and enforce non-crossing quantiles."""
    rng = np.random.default_rng(1234)
    n_tr = 400
    n_va = 300
    x_tr = rng.standard_normal((n_tr, 4))
    x_va = rng.standard_normal((n_va, 4))
    noise_tr = (0.6 + 0.3 * np.abs(x_tr[:, 0])) * rng.standard_normal(n_tr)
    noise_va = (0.6 + 0.3 * np.abs(x_va[:, 0])) * rng.standard_normal(n_va)
    y_tr = 1.1 * x_tr[:, 0] + 0.7 * x_tr[:, 1] - 0.4 * x_tr[:, 2] + noise_tr
    y_va = 1.1 * x_va[:, 0] + 0.7 * x_va[:, 1] - 0.4 * x_va[:, 2] + noise_va

    mc = (1, 1, -1, 0) if model_kind == "lgbm_mono" else None
    out = fit_predict_regression_cqr(
        x_tr,
        y_tr,
        x_va,
        model_kind=model_kind,  # type: ignore[arg-type]
        monotone_constraints=mc,
        cqr_alpha=0.20,
        cal_fraction=0.25,
        random_state=42,
    )
    q10 = np.asarray(out["q10"], dtype=np.float64)
    q50 = np.asarray(out["q50"], dtype=np.float64)
    q90 = np.asarray(out["q90"], dtype=np.float64)
    cqr_lo = np.asarray(out["cqr_low"], dtype=np.float64)
    cqr_hi = np.asarray(out["cqr_high"], dtype=np.float64)

    assert np.all(q10 <= q50 + 1e-12)
    assert np.all(q50 <= q90 + 1e-12)
    assert np.all(cqr_lo <= cqr_hi + 1e-12)

    coverage = float(np.mean((y_va >= cqr_lo) & (y_va <= cqr_hi)))
    assert 0.70 <= coverage <= 0.90, f"{model_kind}: unexpected CQR coverage {coverage:.3f}"


def test_m0_climatology_prior_shrinks_small_theater_toward_global_rate() -> None:
    """Empirical-Bayes M0 MUST shrink tiny-count theaters smoothly toward global base rate."""
    # Global: 100 negatives in A, 2 positives in B -> p_glob = 2 / 102
    theaters = ["A"] * 100 + ["B"] * 2
    y = np.array([0.0] * 100 + [1.0] * 2, dtype=np.float64)
    x = np.zeros((102, 1), dtype=np.float64)

    prior_strength = 20.0
    m0 = M0ClimatologyPrior(prior_strength=prior_strength).fit(x, y, theaters=theaters)
    p_glob = 2.0 / 102.0
    expected_b = (2.0 + prior_strength * p_glob) / (2.0 + prior_strength)
    expected_a = (0.0 + prior_strength * p_glob) / (100.0 + prior_strength)

    preds = m0.predict_proba(np.zeros((3, 1)), theaters=["A", "B", "UNSEEN"])
    assert preds[0] == pytest.approx(expected_a, abs=1e-12)
    assert preds[1] == pytest.approx(expected_b, abs=1e-12)
    assert preds[2] == pytest.approx(p_glob, abs=1e-12)
    # Small-count theater B (100% empirical rate) MUST be pulled well below 1.0 toward p_glob.
    assert p_glob < preds[1] < 0.25


def test_m1_m2_handle_nans_and_constant_targets_cleanly() -> None:
    rng = np.random.default_rng(9)
    x = rng.standard_normal((80, len(COMBINED_12_FEATURES)))
    x[0, 3] = np.nan
    x[5, 7] = np.nan
    y = (rng.uniform(size=80) < 0.3).astype(np.float64)

    m2 = M2SparseL2LinearV42().fit(x, y)
    p2 = m2.predict_proba(x)
    assert p2.shape == (80,)
    assert np.all(np.isfinite(p2))
    assert np.all((p2 >= 0.0) & (p2 <= 1.0))

    # Constant-target training set must not crash
    y_const = np.zeros(20, dtype=np.float64)
    m1_c = M1ArmAMacroPrice().fit(x[:20, : len(MACRO_CROSS_ASSET_FEATURES)], y_const)
    p_c = m1_c.predict_proba(x[:5, : len(MACRO_CROSS_ASSET_FEATURES)])
    assert np.all(np.isfinite(p_c))
    assert np.all(p_c < 1e-4)
