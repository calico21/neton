"""Adversarial metrics, PostgreSQL append-only registry, and frozen-artifact diff tests."""

from __future__ import annotations

import math
import subprocess
from datetime import UTC, date, datetime, timedelta
from itertools import pairwise

import numpy as np
import psycopg
import pytest

from pipeline.v6_titan.contracts import MAX_V6_TOTAL_TRIALS, V6_DEFAULT_PG_DSN
from pipeline.v6_titan.metrics import analytical_dsr, annualized_sortino, panel_dm


def test_annualized_sortino_exact_full_period_downside_deviation() -> None:
    r = np.array([0.02, -0.01, 0.015, 0.03, -0.02, 0.01, 0.005, -0.005, 0.025, 0.01])
    expected_ann_ret = float(np.mean(r)) * 252.0
    expected_dd = math.sqrt(float(np.mean(np.minimum(r, 0.0) ** 2))) * math.sqrt(252.0)
    expected_sortino = expected_ann_ret / expected_dd

    got = annualized_sortino(r, periods_per_year=252.0)
    assert abs(got - expected_sortino) < 1e-12

    # Must differ cleanly from conditional negative-day RMS when positive days exist
    neg_only = r[r < 0.0]
    cond_dd = math.sqrt(float(np.mean(neg_only**2))) * math.sqrt(252.0)
    cond_sortino = expected_ann_ret / cond_dd
    assert abs(got - cond_sortino) > 0.5


def test_analytical_dsr_monotonic_in_n_trials_and_matches_psr_at_1() -> None:
    dsr_values: list[float] = []
    trials_seq = [1, 5, 19, 42]
    for nt in trials_seq:
        res = analytical_dsr(sr_period=0.06, n_eff=2000.0, skew=-0.2, kurt=4.0, n_trials=nt)
        if nt == 1:
            assert abs(res["dsr"] - res["psr"]) < 1e-12
            assert res["expected_max_sr"] == 0.0
        dsr_values.append(res["dsr"])

    for a, b in pairwise(dsr_values):
        assert b < a, f"DSR failed to decrease monotonically across {trials_seq}: {dsr_values}"


def test_panel_dm_directional_p_values() -> None:
    rng = np.random.default_rng(17)
    n_days = 150
    assets_per_day = 5
    dates = [
        (date(2024, 1, 1) + timedelta(days=i)).isoformat()
        for i in range(n_days)
        for _ in range(assets_per_day)
    ]
    n = n_days * assets_per_day
    loss_bench = 1.0 + rng.normal(0.0, 0.2, size=n)
    loss_better = loss_bench - 0.15 + rng.normal(0.0, 0.05, size=n)
    loss_worse = loss_bench + 0.15 + rng.normal(0.0, 0.05, size=n)

    dm_good = panel_dm(loss_better, loss_bench, dates, hac_lag=14)
    assert dm_good["p_one_sided"] < 0.01
    assert dm_good["mean_diff"] < 0.0

    dm_bad = panel_dm(loss_worse, loss_bench, dates, hac_lag=14)
    assert dm_bad["p_one_sided"] > 0.5
    assert dm_bad["mean_diff"] > 0.0


@pytest.mark.postgres
def test_v6_registry_append_only_trigger_and_exact_live_counts() -> None:
    with psycopg.connect(V6_DEFAULT_PG_DSN, autocommit=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM v4_experiment_registry")
                v4_row = cur.fetchone()
                assert v4_row is not None and int(v4_row[0]) == 61

                cur.execute("SELECT COUNT(*) FROM v5_experiment_registry")
                v5_row = cur.fetchone()
                assert v5_row is not None and int(v5_row[0]) == 42

                cur.execute("SELECT COUNT(*) FROM v6_experiment_registry")
                v6_row = cur.fetchone()
                assert v6_row is not None
                v6_count = int(v6_row[0])
                assert 19 <= v6_count <= MAX_V6_TOTAL_TRIALS, (
                    f"Unexpected v6_experiment_registry count: {v6_count}"
                )

                # Probe INSERT -> UPDATE (must fail) -> DELETE (must fail) inside savepoints
                probe_key = "qa_titan_append_only_probe_rollback"
                cur.execute(
                    """
                    INSERT INTO v6_experiment_registry (
                        experiment_key, engine, tier, hypothesis_hash, git_commit,
                        split, n_obs, n_eff, n_trials_cum, metrics_json,
                        passed_9_of_10, status, created_at_utc
                    ) VALUES (
                        %s, 'ENGINE_A_PORTFOLIO', 'QA_PROBE', 'deadbeefdeadbeef', 'qa0000',
                        'GAUNTLET', 1, 1.0, 1, '{}'::jsonb,
                        false, 'EVALUATED', %s
                    )
                    """,
                    (probe_key, datetime.now(UTC)),
                )

                cur.execute("SAVEPOINT sp_upd")
                with pytest.raises(psycopg.errors.RaiseException, match=r"(?i)append-only"):
                    cur.execute(
                        "UPDATE v6_experiment_registry SET status = 'TAMPERED' "
                        "WHERE experiment_key = %s",
                        (probe_key,),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_upd")

                cur.execute("SAVEPOINT sp_del")
                with pytest.raises(psycopg.errors.RaiseException, match=r"(?i)append-only"):
                    cur.execute(
                        "DELETE FROM v6_experiment_registry WHERE experiment_key = %s",
                        (probe_key,),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_del")
        finally:
            conn.rollback()

    # Confirm rollback left count untouched
    with psycopg.connect(V6_DEFAULT_PG_DSN, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM v6_experiment_registry")
        after_row = cur.fetchone()
        assert after_row is not None and int(after_row[0]) == v6_count


def test_frozen_artifacts_zero_diff_against_freeze_tags() -> None:
    frozen_v4_paths = [
        "pipeline/quant/models_v4_2.py",
        "pipeline/verdict.py",
        "docs/PREREGISTRATION_2027.md",
    ]
    # Also add all migrations 0001..0015
    mig_ls = subprocess.check_output(
        ["git", "ls-tree", "--name-only", "v4.4-freeze-2027", "db/migrations/"],
        text=True,
    ).splitlines()
    for path in mig_ls:
        base = path.rsplit("/", 1)[-1]
        if base[:4].isdigit() and 1 <= int(base[:4]) <= 15:
            frozen_v4_paths.append(path)

    assert len(frozen_v4_paths) >= 18
    diff_v4 = subprocess.check_output(
        ["git", "diff", "v4.4-freeze-2027", "--", *frozen_v4_paths],
        text=True,
    )
    assert diff_v4 == "", f"Frozen v4.4 artifacts modified:\n{diff_v4[:1000]}"

    diff_v5 = subprocess.check_output(
        ["git", "diff", "21dc2ea", "--", "db/migrations/0016_v5_ultra_registry.sql"],
        text=True,
    )
    assert diff_v5 == "", f"Frozen v5 migration modified:\n{diff_v5[:1000]}"
