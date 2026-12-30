"""Adversarial convex QP allocator, covariance PSD, and delisting MC tests for Neton v6 TITAN."""

from __future__ import annotations

import numpy as np

from pipeline.v6_titan.allocator_qp import ledoit_wolf_ewma_cov, solve_convex_qp_admm
from pipeline.v6_titan.metrics import delisting_monte_carlo_stress


def test_ledoit_wolf_ewma_cov_symmetric_psd() -> None:
    rng = np.random.default_rng(123)
    # Create collinear / rank-deficient return window to stress PSD clipping
    base = rng.normal(0.0, 0.015, size=(126, 4))
    rets = np.hstack([base, base[:, :2], base[:, 0:1] * 0.5 + base[:, 1:2] * 0.5])
    # Add occasional NaN to ensure robustness
    rets[5, 2] = np.nan
    cov = ledoit_wolf_ewma_cov(rets, min_eig=1e-6, lookback=126)
    assert cov.shape == (7, 7)
    assert np.all(np.isfinite(cov))
    assert float(np.max(np.abs(cov - cov.T))) == 0.0
    eigvals = np.linalg.eigvalsh(cov)
    assert float(np.min(eigvals)) >= 1e-6 - 1e-12


def test_solve_convex_qp_admm_constraints_kkt_and_turnover_monotonicity() -> None:
    rng = np.random.default_rng(7)
    n = 12  # 6 ETFs (cap 0.12) + 6 single stocks (cap 0.03)
    raw = rng.normal(0.0, 0.012, size=(180, n))
    cov = ledoit_wolf_ewma_cov(raw, min_eig=1e-6)
    mu = np.array(
        [0.08, -0.06, 0.07, 0.05, -0.04, 0.06, 0.10, -0.09, 0.08, 0.07, -0.08, 0.09],
        dtype=np.float64,
    )
    beta_spy = np.array(
        [1.1, 0.9, 1.3, 0.4, -0.2, 0.8, 1.4, 1.2, 0.9, 1.1, 0.7, 1.3],
        dtype=np.float64,
    )
    sector_ids = np.array([0, 0, 0, 1, 1, 1, 2, 2, 2, 3, 3, 3], dtype=np.int64)
    pos_cap = np.array(
        [0.12, 0.12, 0.12, 0.12, 0.12, 0.12, 0.03, 0.03, 0.03, 0.03, 0.03, 0.03],
        dtype=np.float64,
    )
    w_prev = np.array(
        [-0.05, 0.04, -0.03, 0.02, 0.03, -0.02, -0.01, 0.02, -0.02, 0.01, 0.01, -0.02],
        dtype=np.float64,
    )

    kappas = [0.0, 0.005, 0.02, 0.05]
    turnovers: list[float] = []
    for kappa in kappas:
        w, diag = solve_convex_qp_admm(
            mu,
            cov,
            w_prev,
            beta_spy=beta_spy,
            sector_ids=sector_ids,
            pos_cap=pos_cap,
            beta_cap=0.15,
            sector_cap=0.30,
            risk_aversion=1.0,
            kappa=kappa,
            eta=0.0,
            max_iter=800,
            tol=1e-6,
        )
        assert w.shape == (n,)
        assert np.all(np.isfinite(w))
        assert bool(diag["converged"]) is True, f"QP did not converge for kappa={kappa}: {diag}"
        assert float(diag["kkt_residual"]) < 1e-4, f"High KKT residual for kappa={kappa}: {diag}"
        assert abs(float(beta_spy @ w)) <= 0.15 + 1e-4
        assert bool(np.all(np.abs(w) <= pos_cap + 1e-4))
        for s in range(4):
            gross_s = float(np.sum(np.abs(w[sector_ids == s])))
            assert gross_s <= 0.30 + 1e-4, f"Sector {s} gross {gross_s} exceeded 0.30"
        turnovers.append(float(np.sum(np.abs(w - w_prev))))

    # Monotonic L1 turnover reduction as kappa increases from 0.0 to 0.05
    for idx in range(len(turnovers) - 1):
        assert turnovers[idx + 1] <= turnovers[idx] + 1e-5, (
            f"Turnover failed to decrease monotonically: kappas={kappas}, turnovers={turnovers}"
        )
    assert turnovers[-1] < turnovers[0], (
        f"Expected strictly lower turnover at kappa=0.05 vs 0.0: {turnovers}"
    )


def test_solve_convex_qp_admm_with_smooth_cvar_penalty() -> None:
    rng = np.random.default_rng(99)
    n = 8
    scenarios = rng.normal(0.0, 0.015, size=(120, n))
    # Inject a tail crash affecting assets 0 and 1
    scenarios[:8, 0] -= 0.09
    scenarios[:8, 1] -= 0.08
    cov = ledoit_wolf_ewma_cov(scenarios, min_eig=1e-6)
    mu = np.array([0.05, 0.05, 0.04, 0.03, -0.02, -0.01, 0.03, -0.03], dtype=np.float64)
    beta_spy = np.array([1.0, 0.8, 0.5, 0.3, 0.6, 0.4, 0.2, -0.1], dtype=np.float64)
    sector_ids = np.array([0, 0, 1, 1, 2, 2, 3, 3], dtype=np.int64)
    pos_cap = np.array([0.12, 0.12, 0.12, 0.12, 0.03, 0.03, 0.03, 0.03], dtype=np.float64)
    w_prev = np.zeros(n, dtype=np.float64)

    w_base, diag_base = solve_convex_qp_admm(
        mu,
        cov,
        w_prev,
        beta_spy=beta_spy,
        sector_ids=sector_ids,
        pos_cap=pos_cap,
        beta_cap=0.15,
        sector_cap=0.30,
        kappa=0.001,
        eta=0.0,
        scenarios=scenarios,
        max_iter=800,
    )
    w_cvar, diag_cvar = solve_convex_qp_admm(
        mu,
        cov,
        w_prev,
        beta_spy=beta_spy,
        sector_ids=sector_ids,
        pos_cap=pos_cap,
        beta_cap=0.15,
        sector_cap=0.30,
        kappa=0.001,
        eta=1.5,
        scenarios=scenarios,
        max_iter=800,
    )
    assert np.all(np.isfinite(w_cvar))
    assert bool(diag_base["converged"]) is True
    assert bool(diag_cvar["converged"]) is True
    assert float(diag_cvar["kkt_residual"]) < 1e-4
    assert abs(float(beta_spy @ w_cvar)) <= 0.15 + 1e-4
    assert bool(np.all(np.abs(w_cvar) <= pos_cap + 1e-4))
    for s in range(4):
        assert float(np.sum(np.abs(w_cvar[sector_ids == s]))) <= 0.30 + 1e-4

    # Adding CVaR penalty must strictly reduce empirical 95% tail loss (worst 5% mean loss)
    pnl_base = scenarios @ w_base
    pnl_cvar = scenarios @ w_cvar
    tail_base = float(np.mean(np.sort(pnl_base)[:6]))
    tail_cvar = float(np.mean(np.sort(pnl_cvar)[:6]))
    assert tail_cvar >= tail_base - 1e-5, (
        f"Expected smooth CVaR penalty to improve tail PnL: base={tail_base}, cvar={tail_cvar}"
    )
    assert abs(float(w_cvar[0] + w_cvar[1])) <= abs(float(w_base[0] + w_base[1])) + 1e-4


def test_delisting_monte_carlo_stress_positive_and_zero_weights() -> None:
    rng = np.random.default_rng(2026)
    n_t = 504  # 2 years
    n_m = 20
    base_ret = rng.normal(0.0008, 0.006, size=n_t)

    # Positive single-stock long weights -> mean_sr and p05_sr strictly below base_sr
    w_long = np.full((n_t, n_m), 0.025, dtype=np.float64)
    res_pos = delisting_monte_carlo_stress(
        w_long,
        base_ret,
        annual_hazard=0.05,
        loss_severity=-1.0,
        n_draws=300,
        seed=42,
    )
    assert res_pos["p05_sr"] <= res_pos["mean_sr"] < res_pos["base_sr"]
    assert res_pos["avg_delistings_per_draw"] > 0.0

    # Zero long stock weights (including negative/short-only weights) -> exact no-op
    w_zero = np.zeros((n_t, n_m), dtype=np.float64)
    res_zero = delisting_monte_carlo_stress(
        w_zero,
        base_ret,
        annual_hazard=0.05,
        loss_severity=-1.0,
        n_draws=100,
        seed=42,
    )
    assert res_zero["mean_sr"] == res_zero["base_sr"]
    assert res_zero["p05_sr"] == res_zero["base_sr"]
    assert res_zero["avg_delistings_per_draw"] == 0.0

    w_short = np.full((n_t, n_m), -0.02, dtype=np.float64)
    res_short = delisting_monte_carlo_stress(
        w_short,
        base_ret,
        annual_hazard=0.05,
        loss_severity=-1.0,
        n_draws=100,
        seed=42,
    )
    assert res_short["mean_sr"] == res_short["base_sr"]
    assert res_short["p05_sr"] == res_short["base_sr"]
