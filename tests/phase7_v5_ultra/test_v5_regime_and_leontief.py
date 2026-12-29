"""Adversarial QA tests for Leontief v5 graph invariants, spectral clamp, and v4.4 freeze."""

from __future__ import annotations

import json
import math
import subprocess
from pathlib import Path

import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as spla

from pipeline.v5_ultra.leontief_v5 import (
    ALL_CHANNELS,
    CausalEdge,
    EntityNode,
    LeontiefV5Graph,
    compute_spectral_radius,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
FROZEN_LEONTIEF_PATH = REPO_ROOT / "data" / "v5_ultra" / "leontief_v5_frozen.json"
FROZEN_TAG = "v4.4-freeze-2027"


def test_leontief_v5_frozen_json_structural_invariants() -> None:
    """leontief_v5_frozen.json has >=50 nodes, >=120 typed edges, no RELATED_TO, rho <= 0.90."""
    assert FROZEN_LEONTIEF_PATH.exists(), f"Missing {FROZEN_LEONTIEF_PATH}"
    data = json.loads(FROZEN_LEONTIEF_PATH.read_text(encoding="utf-8"))

    nodes = data["nodes"]
    edges = data["edges"]
    assert len(nodes) >= 50, f"Expected >=50 nodes, got {len(nodes)}"
    assert len(edges) >= 120, f"Expected >=120 edges, got {len(edges)}"

    node_ids = {str(n["entity_id"]) for n in nodes}
    assert len(node_ids) == len(nodes), "Duplicate entity_id in leontief_v5_frozen.json"
    for n in nodes:
        assert math.isfinite(float(n["lat"]))
        assert math.isfinite(float(n["lon"]))

    allowed_channels = set(ALL_CHANNELS)
    for ed in edges:
        ch = str(ed["channel"])
        assert ch != "RELATED_TO"
        assert "RELATED_TO" not in str(ed.get("rationale", "")).upper()
        assert ch in allowed_channels, f"Unexpected edge channel: {ch}"
        assert str(ed["src"]) in node_ids, f"Dangling src: {ed['src']}"
        assert str(ed["dst"]) in node_ids, f"Dangling dst: {ed['dst']}"
        assert str(ed["src"]) != str(ed["dst"]), f"Self-loop detected: {ed['src']}"

    audit = data["provenance_audit"]
    assert audit["frozen_before_returns"] is True
    assert audit["consulted_historical_returns"] is False
    assert int(audit["generic_related_to_edges"]) == 0

    spec = data["spectral_stats"]
    assert float(spec["spectral_radius_effective"]) <= 0.90 + 1e-9

    # Independently recompute spectral radius from JSON edges and gamma_effective.
    idx_map = {eid: i for i, eid in enumerate(sorted(node_ids))}
    rows = [idx_map[str(ed["dst"])] for ed in edges]
    cols = [idx_map[str(ed["src"])] for ed in edges]
    vals = [float(ed["effective_weight"]) for ed in edges]
    mat = sp.csr_matrix(
        (np.asarray(vals, dtype=np.float64), (rows, cols)),
        shape=(len(node_ids), len(node_ids)),
    )
    mat.sum_duplicates()
    rho_raw = compute_spectral_radius(mat)
    rho_eff_recomputed = float(spec["gamma_effective"]) * rho_raw
    assert rho_eff_recomputed <= 0.90 + 1e-6
    assert math.isclose(
        rho_eff_recomputed,
        float(spec["spectral_radius_effective"]),
        abs_tol=1e-5,
    )


def test_leontief_v5_spectral_clamp_enforced_on_amplified_cycle() -> None:
    """Synthetic strongly amplified 3-node cycle is strictly clamped to rho_eff <= 0.90."""
    nodes = (
        EntityNode("NODE_A", "supply_bottleneck", "A", 0.0, 0.0, 0, "A", 0.0),
        EntityNode("NODE_B", "supply_bottleneck", "B", 1.0, 0.0, 0, "B", 0.0),
        EntityNode("NODE_C", "supply_bottleneck", "C", 0.0, 1.0, 0, "C", 0.0),
    )
    # Weight 1.5 with sigma=0.0, B=0.0 -> effective_weight = 1.5 * 1.5 = 2.25 per hop.
    # Cycle eigenvalues have magnitude 2.25 >> 1.0!
    edges = (
        CausalEdge("NODE_A", "NODE_B", "supply_volume", 1.5, 0.0, 0.0, "cycle A->B"),
        CausalEdge("NODE_B", "NODE_C", "supply_volume", 1.5, 0.0, 0.0, "cycle B->C"),
        CausalEdge("NODE_C", "NODE_A", "supply_volume", 1.5, 0.0, 0.0, "cycle C->A"),
    )
    graph = LeontiefV5Graph(nodes, edges)
    assert graph.rho_unscaled > 2.0

    stats = graph.spectral_stats(gamma=1.0, max_rho=0.90)
    assert stats["spectral_clamped"] is True
    assert float(stats["gamma_effective"]) < 1.0
    assert float(stats["spectral_radius_effective"]) <= 0.90 + 1e-9

    # Independently confirm exact inverse vs Neumann series converges for the clamped cycle.
    w_eff, _ = graph.build_w_eff()
    gamma_w = (float(stats["gamma_effective"]) * w_eff).tocsr()
    s0 = np.array([1.0, 0.0, 0.0], dtype=np.float64)
    exact_x = np.asarray(
        spla.spsolve((sp.eye(3, format="csc") - gamma_w.tocsc()).tocsc(), s0),
        dtype=np.float64,
    )
    neumann_x = s0.copy()
    term = s0.copy()
    for _ in range(300):
        term = gamma_w @ term
        neumann_x += term
        if float(np.linalg.norm(term)) < 1e-10:
            break
    assert np.all(np.isfinite(exact_x))
    assert float(np.max(np.abs(exact_x - neumann_x))) < 1e-6


def test_frozen_v4_4_artifacts_zero_diff_against_tag() -> None:
    """Zero diff against tag v4.4-freeze-2027 on frozen modules, preregistration, and 0001..0015."""
    migrations = sorted(
        p.relative_to(REPO_ROOT).as_posix()
        for p in (REPO_ROOT / "db" / "migrations").glob("*.sql")
        if p.name[:4].isdigit() and 1 <= int(p.name[:4]) <= 15
    )
    assert len(migrations) >= 15, f"Expected migrations 0001..0015, got {len(migrations)}"

    paths = [
        "pipeline/quant/models_v4_2.py",
        "pipeline/verdict.py",
        "docs/PREREGISTRATION_2027.md",
        *migrations,
    ]
    proc = subprocess.run(
        ["git", "diff", FROZEN_TAG, "--", *paths],
        cwd=REPO_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"git diff failed: {proc.stderr}"
    assert proc.stdout == "", f"Frozen v4.4 files modified!\n{proc.stdout[:1000]}"
