"""Adversarial QA tests for cumulative DSR math, P3 stress ordering, and PG immutability."""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

import numpy as np
import psycopg
import pytest
from scipy.stats import norm

from pipeline.v5_ultra.cv_utils import v5_cumulative_dsr
from pipeline.v5_ultra.pillar3_portfolio import _run_portfolio_simulation, evaluate_pillar3

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data" / "v5_ultra"
P3_RESULTS_PATH = DATA_DIR / "p3_dev_val_results.json"
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
EULER_GAMMA = 0.5772156649015329


def test_v5_cumulative_dsr_formula_and_monotonicity() -> None:
    """v5_cumulative_dsr uses std_null=1/sqrt(n_eff-1), Euler-Mascheroni max SR, monotone in N."""
    n_obs = 500
    n_eff = 365.4
    sr_hat = 0.08
    n_e_round = round(n_eff)
    expected_std_null = 1.0 / math.sqrt(float(n_e_round - 1))

    trial_counts = [1, 10, 38, 100]
    dsrs: list[float] = []
    max_srs: list[float] = []
    for n_t in trial_counts:
        out = v5_cumulative_dsr(sr_hat, n_obs, n_t, n_eff=n_eff, skew=0.0, kurtosis=3.0)
        assert math.isclose(out["std_null"], expected_std_null, rel_tol=0.0, abs_tol=1e-12)
        assert out["n_eff"] == float(n_e_round)
        if n_t == 1:
            expected_max_sr = 0.0
            assert math.isclose(out["dsr"], out["psr"], abs_tol=1e-12)
        else:
            z1 = float(norm.ppf(1.0 - 1.0 / float(n_t)))
            z2 = float(norm.ppf(1.0 - 1.0 / (float(n_t) * math.e)))
            expected_max_sr = expected_std_null * ((1.0 - EULER_GAMMA) * z1 + EULER_GAMMA * z2)
        assert math.isclose(out["expected_max_sr"], expected_max_sr, rel_tol=0.0, abs_tol=1e-12)
        dsrs.append(out["dsr"])
        max_srs.append(out["expected_max_sr"])

    # Strict monotonicity across N = 1, 10, 38, 100.
    for i in range(len(trial_counts) - 1):
        assert max_srs[i] < max_srs[i + 1], f"expected_max_sr not strictly increasing: {max_srs}"
        assert dsrs[i] > dsrs[i + 1], f"dsr not strictly decreasing: {dsrs}"

    # Verify non-Gaussian skew/kurtosis denominator adjustment matches exact formula.
    skew = -0.75
    kurt = 6.5
    out_fat = v5_cumulative_dsr(sr_hat, n_obs, 38, n_eff=n_eff, skew=skew, kurtosis=kurt)
    denom_sq = 1.0 - skew * sr_hat + ((kurt - 1.0) / 4.0) * (sr_hat**2)
    z_expected = (sr_hat - out_fat["expected_max_sr"]) * math.sqrt(n_e_round - 1) / math.sqrt(
        denom_sq
    )
    assert math.isclose(out_fat["dsr"], float(norm.cdf(z_expected)), abs_tol=1e-12)


def test_p3_stress_math_consistency_synthetic_and_locked_val_2025() -> None:
    """50 bps net Sharpe <= 25 bps net Sharpe when turnover > 0 (synthetic + real P3 VAL)."""
    # 1. Synthetic minimal panel exact fee algebra check.
    n_t, n_s = 60, 3
    rng = np.random.default_rng(11)
    weights = np.zeros((n_t, n_s), dtype=np.float64)
    for t in range(n_t):
        hot = t % n_s
        weights[t, hot] = 0.80
        weights[t, (hot + 1) % n_s] = 0.20
    fwd_ret = rng.normal(0.0005, 0.01, size=(n_t, n_s))
    inv_mask = np.ones((n_t, n_s), dtype=bool)
    dates = [f"2025-01-{i:02d}" for i in range(1, 31)] + [f"2025-02-{i:02d}" for i in range(1, 31)]
    score_mask = np.ones(n_t, dtype=bool)

    _, net_0, to_0 = _run_portfolio_simulation(
        weights, fwd_ret, inv_mask, dates, score_mask, cost_bps=0.0, dd_throttle=False
    )
    _, net_25, to_25 = _run_portfolio_simulation(
        weights, fwd_ret, inv_mask, dates, score_mask, cost_bps=25.0, dd_throttle=False
    )
    _, net_50, to_50 = _run_portfolio_simulation(
        weights, fwd_ret, inv_mask, dates, score_mask, cost_bps=50.0, dd_throttle=False
    )
    assert np.all(to_25 > 0.0)
    np.testing.assert_array_equal(to_0, to_25)
    np.testing.assert_array_equal(to_25, to_50)
    expected_drag = to_25 * ((25.0 / 2.0) / 10000.0)
    np.testing.assert_allclose(net_0 - net_25, expected_drag, atol=1e-12)
    np.testing.assert_allclose(net_25 - net_50, expected_drag, atol=1e-12)

    sr_25 = float(np.mean(net_25) / np.std(net_25, ddof=1) * math.sqrt(252.0))
    sr_50 = float(np.mean(net_50) / np.std(net_50, ddof=1) * math.sqrt(252.0))
    assert sr_50 < sr_25

    # 2. Frozen P3 results JSON audit across all tiers & splits.
    assert P3_RESULTS_PATH.exists(), f"Missing {P3_RESULTS_PATH}"
    payload = json.loads(P3_RESULTS_PATH.read_text(encoding="utf-8"))
    assert payload.get("holdout_2026_touched") is False
    for tier, splits in payload["results"].items():
        for split_name, metrics in splits.items():
            if float(metrics["ann_turnover"]) > 0.0:
                assert float(metrics["net_sharpe_50bps"]) <= float(metrics["net_sharpe_25bps"]), (
                    f"{tier}/{split_name} violated 50bps <= 25bps Sharpe monotonicity"
                )

    # 3. Live LOCKED_VAL_2025 evaluator consistency check (zero 2026 rows accessed).
    r25 = evaluate_pillar3("LOCKED_VAL_2025", "T3", data_dir=DATA_DIR, cost_bps=25.0)
    r50 = evaluate_pillar3("LOCKED_VAL_2025", "T3", data_dir=DATA_DIR, cost_bps=50.0)
    assert r25["date_end"] < "2026-01-01"
    assert r50["date_end"] < "2026-01-01"
    assert float(r25["ann_turnover"]) > 0.0
    assert float(r50["net_sharpe_requested"]) <= float(r25["net_sharpe_requested"])
    assert math.isclose(
        float(r50["net_sharpe_requested"]),
        float(r25["net_sharpe_50bps"]),
        abs_tol=1e-9,
    )


def test_pg_v5_registry_append_only_and_v4_registry_intact() -> None:
    """v5_experiment_registry blocks UPDATE/DELETE via trigger; v4_experiment_registry == 61."""
    dsn = os.environ.get("NETON_TEST_DSN", DEFAULT_DSN)
    try:
        conn = psycopg.connect(dsn, connect_timeout=3)
    except psycopg.OperationalError as exc:
        pytest.skip(f"PostgreSQL unavailable at configured DSN: {exc}")

    with conn:
        with conn.cursor() as cur:
            # Read-only frozen v4 integrity check.
            cur.execute("SELECT COUNT(*) FROM v4_experiment_registry")
            v4_row = cur.fetchone()
            assert v4_row is not None
            assert int(v4_row[0]) == 61, f"Expected 61 v4 registry rows, found {v4_row[0]}"

            # Confirm append-only trigger exists on v5_experiment_registry.
            cur.execute(
                """
                SELECT tgname
                FROM pg_trigger t
                JOIN pg_class c ON c.oid = t.tgrelid
                WHERE c.relname = 'v5_experiment_registry'
                  AND NOT t.tgisinternal
                """
            )
            triggers = [str(r[0]) for r in cur.fetchall()]
            assert triggers, "Missing immutability trigger on v5_experiment_registry!"

            cur.execute("SELECT experiment_key FROM v5_experiment_registry LIMIT 1")
            sample = cur.fetchone()
            assert sample is not None, "Expected at least 1 row in v5_experiment_registry"
            sample_key = str(sample[0])

            # Attempt UPDATE inside savepoint -> MUST raise DB error.
            cur.execute("SAVEPOINT sp_upd")
            with pytest.raises(psycopg.Error):
                cur.execute(
                    "UPDATE v5_experiment_registry SET status = 'TAMPERED' "
                    "WHERE experiment_key = %s",
                    (sample_key,),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_upd")

            # Attempt DELETE inside savepoint -> MUST raise DB error.
            cur.execute("SAVEPOINT sp_del")
            with pytest.raises(psycopg.Error):
                cur.execute(
                    "DELETE FROM v5_experiment_registry WHERE experiment_key = %s",
                    (sample_key,),
                )
            cur.execute("ROLLBACK TO SAVEPOINT sp_del")
        conn.rollback()
