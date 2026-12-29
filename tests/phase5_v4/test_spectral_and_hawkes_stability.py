"""Adversarial Suite 5: Leontief spectral clamp, What-If isolation, BOCPD, Hawkes & fusion."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime
from typing import Any

import numpy as np

from pipeline.contracts_v4 import CanonicalEntity, CausalChannel, ObjectType, TypedCausalEdge
from pipeline.graph.leontief_shock import propagate_leontief_shock
from pipeline.graph.repository import InMemoryGraphRepository
from pipeline.graph.what_if_branch import run_what_if_scenario
from pipeline.inference.bocpd import GammaPoissonBOCPD, NormalInverseGammaBOCPD
from pipeline.inference.epistemic_fusion import cluster_and_fuse_log_odds
from pipeline.inference.hawkes_cascade import MultivariateHawkes
from tests.phase5_v4.fixtures.geometry import make_sha256_id


def _proj_fingerprint(proj: Any) -> bytes:
    return json.dumps(
        {
            "nodes": {k: v.model_dump(mode="json") for k, v in proj.nodes.items()},
            "edges": [e.model_dump(mode="json") for e in proj.edges],
            "csr": {
                ch.value: {
                    "data": m.data.tolist(),
                    "indices": m.indices.tolist(),
                    "indptr": m.indptr.tolist(),
                }
                for ch, m in sorted(proj.csr_by_channel.items(), key=lambda kv: kv[0].value)
            },
        },
        sort_keys=True,
    ).encode("utf-8")


def _build_cyclic_repo(weight: float = 1.6) -> tuple[InMemoryGraphRepository, datetime]:
    t0 = datetime(2026, 12, 1, tzinfo=UTC)
    art = make_sha256_id("cyclic-spectral")
    repo = InMemoryGraphRepository()
    ids = ["A", "B", "C"]
    for eid in ids:
        repo.upsert_entity(
            CanonicalEntity(
                entity_id=eid,
                object_type=ObjectType.FACILITY,
                canonical_name=f"Node {eid}",
                valid_from=t0,
                ingested_at=t0,
                provenance_artifact_id=art,
            )
        )
    # 3-cycle + mutual edges -> high unscaled spectral radius rho >= 2.4
    edges = [
        ("e_ab", "A", "B"),
        ("e_bc", "B", "C"),
        ("e_ca", "C", "A"),
        ("e_ba", "B", "A"),
    ]
    for eid, src, dst in edges:
        repo.upsert_edge(
            TypedCausalEdge(
                edge_id=eid,
                src_entity_id=src,
                dst_entity_id=dst,
                channel=CausalChannel.SUPPLY_VOLUME,
                weight=weight,
                substitutability_sigma=0.5,
                slack_buffer_B=0.0,
                valid_from=t0,
                ingested_at=t0,
                artifact_id=art,
            )
        )
    return repo, t0


def test_leontief_spectral_clamp_and_what_if_non_destructive() -> None:
    repo, t0 = _build_cyclic_repo(weight=1.6)
    proj_before = repo.project_graph(t0, t0)
    fp_before = _proj_fingerprint(proj_before)

    # Check high max_iter=250 guarantees full convergence at exact rho_effective=0.90 boundary
    res_250 = propagate_leontief_shock(
        proj_before, {"A": 1.0}, damping_gamma=0.95, max_rho=0.90, max_iter=250
    )
    assert res_250.rho_raw >= 2.4
    assert res_250.spectral_clamped is True
    assert res_250.rho_effective <= 0.90 + 1e-12
    assert res_250.converged is True
    assert all(math.isfinite(v) for v in res_250.impacts.values())

    # Check default call also clamps cleanly with finite impacts
    res_default = propagate_leontief_shock(proj_before, {"A": 1.0}, damping_gamma=0.95)
    assert res_default.spectral_clamped is True
    assert res_default.rho_effective <= 0.90 + 1e-12
    assert all(math.isfinite(v) for v in res_default.impacts.values())

    # What-If branch overlay MUST leave live baseline nodes/edges/CSR byte-identical
    out = run_what_if_scenario(
        repo,
        {"A": 1.0},
        t_v=t0,
        t_k=t0,
        branch_id="qa_branch_overlay",
        persist=False,
    )
    assert out["persisted"] is False
    assert out["spectral_clamped"] is True
    assert out["rho_effective"] <= 0.90 + 1e-12

    proj_after = repo.project_graph(t0, t0)
    assert _proj_fingerprint(proj_after) == fp_before


def test_bocpd_numerical_stability_zero_var_extreme_shock_and_missing() -> None:
    # Continuous NIG: constant zero baseline + extreme ±1e10 shocks + None/NaN
    nig_series: list[float | None] = [
        *([0.0] * 30),
        1e10,
        None,
        float("nan"),
        -1e10,
        0.0,
        None,
        *([5.0] * 10),
    ]
    nig = NormalInverseGammaBOCPD(hazard_lambda=25.0, beta0=1.0)
    res_nig = nig.run(nig_series)
    assert res_nig.max_sum_deviation <= 1e-9
    row_sums = np.sum(res_nig.posterior_matrix, axis=1)
    assert np.allclose(row_sums, 1.0, atol=1e-9)
    assert np.all(np.isfinite(res_nig.cp_probs))
    assert np.all(np.isfinite(res_nig.posterior_matrix))

    # Count Gamma-Poisson: constant zeros + large spike + None/NaN
    gp_series: list[float | None] = [
        *([0.0] * 25),
        10_000.0,
        None,
        float("nan"),
        0.0,
        15.0,
    ]
    gp = GammaPoissonBOCPD(hazard_lambda=25.0, alpha0=1.0, beta0=1.0)
    res_gp = gp.run(gp_series)
    assert res_gp.max_sum_deviation <= 1e-9
    gp_sums = np.sum(res_gp.posterior_matrix, axis=1)
    assert np.allclose(gp_sums, 1.0, atol=1e-9)
    assert np.all(np.isfinite(res_gp.cp_probs))
    assert np.all(np.isfinite(res_gp.posterior_matrix))


def test_hawkes_positivity_simultaneous_non_self_excitation_and_regimes() -> None:
    # 1. DAMPENED regime (rho < 0.5)
    h_damp = MultivariateHawkes(
        mu=[0.2, 0.3],
        alpha=[[0.2, 0.1], [0.1, 0.2]],
        beta=[[1.0, 1.0], [1.0, 1.0]],
    )
    assert h_damp.branching_ratio() < 0.5
    assert h_damp.classify_regime() == "DAMPENED"

    # Simultaneous timestamps t=1.0 MUST NOT excite each other
    ev = [(1.0, 0), (1.0, 1), (1.5, 0), (2.0, 1)]
    r_damp = h_damp.evaluate(ev)
    assert np.all(np.isfinite(r_damp.intensities))
    assert np.all(r_damp.intensities > 0.0)
    assert np.allclose(r_damp.intensities[0], [0.2, 0.3])
    assert np.allclose(r_damp.intensities[1], [0.2, 0.3])
    # Strictly after t=1.0, excitation kicks in
    assert r_damp.intensities[2, 0] > 0.2

    # 2. SELF_EXCITING regime (0.5 <= rho < 0.9)
    h_self = MultivariateHawkes(
        mu=[0.1, 0.1],
        alpha=[[0.4, 0.3], [0.3, 0.4]],
        beta=[[1.0, 1.0], [1.0, 1.0]],
    )
    assert 0.5 <= h_self.branching_ratio() < 0.9
    assert h_self.classify_regime() == "SELF_EXCITING"

    # 3. NEAR_CRITICAL regime (rho >= 0.9)
    h_crit = MultivariateHawkes(
        mu=[0.1, 0.1],
        alpha=[[0.5, 0.45], [0.45, 0.5]],
        beta=[[1.0, 1.0], [1.0, 1.0]],
    )
    assert h_crit.branching_ratio() >= 0.9
    assert h_crit.classify_regime() == "NEAR_CRITICAL"


def test_epistemic_fusion_echo_collapse_reliability_gate_and_zero_domain_cap() -> None:
    t0 = "2026-12-10T12:00:00+00:00"
    echo_text = "Major naval exercise reported near Strait of Hormuz maritime lane today"
    artifacts = [
        {
            "artifact_id": f"echo_{i}",
            "source_id": f"outlet_{i}",
            "text": echo_text,
            "timestamp": t0,
            "root_attribution_id": "wire_reuters_001",
            "confidence": 0.95,
            "reliability": 0.90,
        }
        for i in range(5)
    ]
    # Add two unreliable sources (R_s == 0.50 and R_s == 0.20) -> MUST get 0 weight
    artifacts.append(
        {
            "artifact_id": "low_rel_eq",
            "source_id": "rumor_eq",
            "text": "Completely unrelated breaking report about port closures",
            "timestamp": t0,
            "confidence": 0.99,
            "reliability": 0.50,
        }
    )
    artifacts.append(
        {
            "artifact_id": "low_rel_lt",
            "source_id": "rumor_lt",
            "text": "Another distinct rumor claiming total blockade imminent",
            "timestamp": t0,
            "confidence": 0.99,
            "reliability": 0.20,
        }
    )

    # Zero physical domains active -> p_fused capped at <= 0.35 + INSUFFICIENT_PHYSICAL_DATA
    fused = cluster_and_fuse_log_odds(
        artifacts,
        prior_prob=0.20,
        voting_domains_active=0,
        strict_production=True,
    )
    assert fused["n_clusters"] == 1
    assert fused["clusters"][0]["member_count"] == 5
    assert fused["clusters"][0]["vote_count"] == 1
    assert fused["n_rejected_low_reliability"] == 2
    assert all(r["weight"] == 0.0 for r in fused["rejected_low_reliability"])
    assert fused["p_fused"] <= 0.35
    assert fused["data_coverage_tag"] == "INSUFFICIENT_PHYSICAL_DATA"
