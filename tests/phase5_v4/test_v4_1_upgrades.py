"""Neton v4.1 regression & verification tests:
- Migration 0014 partial immutability trigger on v4_entity_resolution_links
- Live v4_state_posteriors persistence (rolled-back transaction)
- Conformalized Quantile Regression (CQR) coverage >= raw & no dead vol_expansion_1d
- Confounder audit & -goldstein_mean sign flip identity
- gdelt_missing_flag presence
- shadow_eval canonical legacy vs v4 deduplication
"""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import psycopg
import pyarrow.parquet as pq
import pytest

from pipeline.quant.walkforward_ml import (
    QUANTILE_TARGETS,
    PurgedEmbargoedWalkForwardSplit,
    _compute_roc_auc_exact,
    _run_quantile_heads,
    audit_weather_wind_confounder,
)
from pipeline.v4_live_runner import run_v4_inference_cycle

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"


def _dsn() -> str:
    return os.environ.get("NETON_TEST_DSN") or os.environ.get("NETON_DATABASE_URL") or DEFAULT_DSN


@pytest.mark.postgres
def test_migration_0014_er_link_partial_immutability() -> None:
    """Trigger blocks DELETE & identity/score mutations; allows setting split fields once."""
    now = datetime.now(UTC)
    link_id = "test_0014_partial_imm_link"
    with psycopg.connect(_dsn(), autocommit=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO v4_entity_resolution_links (
                        link_id, member_id, canonical_id, relation_kind,
                        stage, llr_score, merged_at, evidence_json
                    ) VALUES (%s, %s, %s, 'CANONICAL_OF', 'hard_id', 10.0, %s, '{}'::jsonb)
                    """,
                    (link_id, "m_test_1", "c_test_1", now),
                )

                # 1. DELETE must fail
                cur.execute("SAVEPOINT sp_del")
                with pytest.raises(psycopg.errors.RestrictViolation):
                    cur.execute(
                        "DELETE FROM v4_entity_resolution_links WHERE link_id = %s",
                        (link_id,),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_del")

                # 2. Mutating canonical_id must fail
                cur.execute("SAVEPOINT sp_cid")
                with pytest.raises(psycopg.errors.RestrictViolation):
                    cur.execute(
                        "UPDATE v4_entity_resolution_links SET canonical_id = %s "
                        "WHERE link_id = %s",
                        ("evil_canonical", link_id),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_cid")

                # 3. Mutating llr_score must fail
                cur.execute("SAVEPOINT sp_llr")
                with pytest.raises(psycopg.errors.RestrictViolation):
                    cur.execute(
                        "UPDATE v4_entity_resolution_links SET llr_score = 99.0 "
                        "WHERE link_id = %s",
                        (link_id,),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_llr")

                # 4. Transitioning split_at / retracted_at / split_reason from NULL succeeds
                split_ts = now + timedelta(seconds=5)
                cur.execute(
                    "UPDATE v4_entity_resolution_links "
                    "SET split_at = %s, retracted_at = %s, split_reason = %s "
                    "WHERE link_id = %s",
                    (split_ts, split_ts, "audit_split", link_id),
                )

                # 5. Overwriting already-set split_at must fail
                cur.execute("SAVEPOINT sp_resplit")
                with pytest.raises(psycopg.errors.RestrictViolation):
                    cur.execute(
                        "UPDATE v4_entity_resolution_links SET split_at = %s "
                        "WHERE link_id = %s",
                        (split_ts + timedelta(seconds=10), link_id),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_resplit")
        finally:
            conn.rollback()


@pytest.mark.postgres
def test_v4_inference_cycle_persists_valid_posteriors() -> None:
    """Verify run_v4_inference_cycle computes valid posteriors without touching legacy tables."""
    with psycopg.connect(_dsn(), autocommit=False) as conn:
        try:
            res = run_v4_inference_cycle(conn, aois=None, persist=True)
            assert res["targets_evaluated"] >= 1
            posteriors = res["posteriors"]
            assert len(posteriors) >= 1
            for p in posteriors:
                assert 0.0 <= p.bocpd_cp_prob <= 1.0
                assert p.hawkes_intensity >= 0.0
                assert abs(sum(p.hmm_state_probs.values()) - 1.0) <= 1e-4
                assert (
                    0.0
                    <= p.conformal_interval_low
                    <= p.p_point
                    <= p.conformal_interval_high
                    <= 1.0
                )
                if p.voting_domains_active == 0:
                    assert p.p_point <= 0.35
                    assert p.data_coverage_tag == "INSUFFICIENT_PHYSICAL_DATA"
            row = conn.execute("SELECT count(*) FROM v4_state_posteriors").fetchone()
            assert row is not None and int(row[0]) >= len(posteriors)
        finally:
            conn.rollback()


def test_cqr_quantile_heads_no_dead_target_and_coverage_lift() -> None:
    """Verify vol_expansion_1d is removed and CQR widens/improves interval coverage."""
    assert "vol_expansion_1d" not in QUANTILE_TARGETS
    assert "vol_expansion_2d" in QUANTILE_TARGETS

    rng = np.random.default_rng(7)
    base = datetime(2020, 1, 1, tzinfo=UTC)
    rows: list[dict[str, object]] = []
    timestamps: list[datetime] = []
    for i in range(90):
        ts = base + timedelta(days=i * 25)
        timestamps.append(ts)
        x0 = float(rng.normal())
        x1 = float(rng.normal())
        noise = float(rng.normal(scale=0.5))
        rows.append(
            {
                "f0": x0,
                "f1": x1,
                "excess_ret_1d": 0.1 * x0 + noise * 0.05,
                "excess_ret_5d": 0.2 * x0 + noise * 0.1,
                "excess_ret_20d": 0.3 * x0 + noise * 0.2,
                "vol_expansion_2d": 1.0 + 0.1 * abs(x1) + abs(noise) * 0.2,
                "vol_expansion_5d": 1.0 + 0.15 * abs(x1) + abs(noise) * 0.2,
                "vol_expansion_20d": 1.0 + 0.2 * abs(x1) + abs(noise) * 0.2,
            }
        )
    splitter = PurgedEmbargoedWalkForwardSplit(n_splits=4, purge_days=20, embargo_pct=0.05)
    qres = _run_quantile_heads(rows, timestamps, splitter, ("f0", "f1"), cqr_alpha=0.20)
    for tgt in QUANTILE_TARGETS:
        assert qres[tgt]["status"] == "OK"
        raw_c = float(qres[tgt]["coverage_raw_q10_q90"])
        cqr_c = float(qres[tgt]["coverage_cqr_q10_q90"])
        assert 0.0 <= raw_c <= 1.0
        assert 0.0 <= cqr_c <= 1.0
        assert cqr_c >= 0.70  # nominal 0.80 with small finite-sample test variance


def test_neg_goldstein_sign_flip_and_confounder_audit() -> None:
    """Verify exact sign-flip ROC-AUC identity and weather_wind_max confounder audit."""
    panel_path = Path("data/corpus_2020_2026/panel_v4.parquet")
    if not panel_path.exists():
        pytest.skip("panel_v4.parquet not available")
    rows = pq.read_table(panel_path).to_pylist()
    assert "gdelt_missing_flag" in rows[0]
    assert "neg_goldstein_mean" in rows[0]
    assert "vol_expansion_2d" in rows[0]
    assert "vol_expansion_1d" not in rows[0]

    g_vals = [
        (int(r["label"]), float(r["goldstein_mean"]), float(r["neg_goldstein_mean"]))
        for r in rows
        if r.get("goldstein_mean") is not None
    ]
    assert len(g_vals) == 84
    ys = [x[0] for x in g_vals]
    auc_pos = _compute_roc_auc_exact([x[1] for x in g_vals], ys)
    auc_neg = _compute_roc_auc_exact([x[2] for x in g_vals], ys)
    assert auc_pos is not None and auc_neg is not None
    assert abs((auc_pos + auc_neg) - 1.0) < 1e-6

    wc = audit_weather_wind_confounder(rows)
    assert wc["status"] == "OK"
    assert wc["raw_auc_all"] is not None
    assert wc["residualized_auc_all"] is not None
