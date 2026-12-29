"""Damped multi-channel Leontief shock propagation engine for Neton v4.

Effective directed edge weight (``src -> dst``):
    w_eff(e) = weight * (1 + kappa * (1 - sigma_ij))
                      * exp(-ln(2) * dt_hours / half_life_hours)
                      * (1 / (1 + B_j))

Hard spectral stability clamp:
    Compute dominant eigenvalue magnitude ``rho_raw = rho(W_eff)``.
    If ``damping_gamma * rho_raw > max_rho`` (default ``0.90``), automatically
    clamp ``gamma_eff = max_rho / rho_raw``, set ``spectral_clamped=True``, and
    log a warning so ``rho_effective = gamma_eff * rho_raw <= max_rho``.

Solves the convergent damped Neumann series:
    x = sum_{k=0}^{K} (gamma_eff * W_eff)^k s_0
until ``||(gamma_eff * W_eff)^k s_0||_2 < tol`` or ``k == max_iter``.
``CONTRADICTS`` edges are strictly excluded from shock transmission flow.
"""

from __future__ import annotations

import logging
import math
from collections.abc import Collection, Mapping
from dataclasses import dataclass

import numpy as np
import scipy.sparse as sp
import scipy.sparse.linalg as spla

from pipeline.contracts_v4 import CausalChannel
from pipeline.graph.repository import GraphProjection

logger = logging.getLogger(__name__)
_LN2 = math.log(2.0)


@dataclass(frozen=True)
class CausalPathHop:
    """Single directed hop inside an attributed Leontief causal transmission path."""

    edge_id: str
    src: str
    dst: str
    channel: CausalChannel
    artifact_id: str
    effective_weight: float
    contribution: float


@dataclass(frozen=True)
class CausalPath:
    """Attributed multi-hop causal transmission path from source to target."""

    source_entity_id: str
    target_entity_id: str
    hops: tuple[CausalPathHop, ...]
    total_contribution: float


@dataclass(frozen=True)
class ShockPropagationResult:
    """Output of damped multi-channel Leontief shock propagation."""

    impacts: dict[str, float]
    initial_shocks: dict[str, float]
    rho_raw: float
    gamma_requested: float
    gamma_effective: float
    rho_effective: float
    spectral_clamped: bool
    converged: bool
    iterations: int
    residual_norm: float
    top_causal_paths: list[CausalPath]
    channel_set: tuple[CausalChannel, ...]
    dt_hours: float


@dataclass(frozen=True)
class _ActiveEdge:
    edge_id: str
    src_idx: int
    dst_idx: int
    src_id: str
    dst_id: str
    channel: CausalChannel
    artifact_id: str
    w_eff: float


def _effective_weight(
    weight: float,
    *,
    kappa: float,
    sigma: float,
    dt_hours: float,
    half_life_hours: float,
    slack_buffer_b: float,
) -> float:
    bottleneck = 1.0 + kappa * (1.0 - sigma)
    decay = math.exp(-_LN2 * dt_hours / half_life_hours) if dt_hours > 0.0 else 1.0
    slack_damp = 1.0 / (1.0 + slack_buffer_b)
    return float(weight * bottleneck * decay * slack_damp)


def _power_iteration_spectral_radius(
    mat: sp.csr_matrix,
    *,
    max_iter: int = 200,
    tol: float = 1e-8,
) -> float:
    n = int(mat.shape[0])
    if n == 0 or mat.nnz == 0:
        return 0.0
    rng = np.random.default_rng(42)
    vec = rng.uniform(0.5, 1.5, size=n).astype(np.float64)
    norm = float(np.linalg.norm(vec))
    if norm == 0.0:
        return 0.0
    vec /= norm
    prev_est = 0.0
    for _ in range(max_iter):
        nxt = mat @ vec
        nxt_norm = float(np.linalg.norm(nxt))
        if nxt_norm == 0.0 or not math.isfinite(nxt_norm):
            return 0.0
        vec = nxt / nxt_norm
        if abs(nxt_norm - prev_est) < tol * max(1.0, nxt_norm):
            return nxt_norm
        prev_est = nxt_norm
    return prev_est


def _compute_spectral_radius(mat: sp.csr_matrix) -> float:
    """Compute dominant eigenvalue magnitude ``rho(W_eff)`` robustly."""
    n = int(mat.shape[0])
    if n == 0 or mat.nnz == 0:
        return 0.0

    # For compact graphs, exact dense eigvals avoids ARPACK miss on degenerate/complex cycles.
    if n <= 128:
        eigvals = np.linalg.eigvals(mat.toarray())
        rho_exact = float(np.max(np.abs(eigvals))) if eigvals.size > 0 else 0.0
        return rho_exact if math.isfinite(rho_exact) else 0.0

    rho_est = _power_iteration_spectral_radius(mat)
    if n >= 4:
        try:
            vals = spla.eigs(mat, k=1, which="LM", return_eigenvectors=False, tol=1e-7)
            if len(vals) > 0:
                rho_eigs = float(np.max(np.abs(vals)))
                if math.isfinite(rho_eigs):
                    rho_est = max(rho_est, rho_eigs)
        except (spla.ArpackError, spla.ArpackNoConvergence, ValueError, RuntimeError):
            pass
    return rho_est


def _extract_top_causal_paths(
    active_edges: list[_ActiveEdge],
    idx_to_node: list[str],
    initial_shocks: dict[str, float],
    node_to_idx: dict[str, int],
    gamma_eff: float,
    *,
    top_k: int = 5,
    max_depth: int = 5,
    beam_width: int = 64,
) -> list[CausalPath]:
    """Bounded deterministic beam search returning top-K attributed causal paths."""
    adj: dict[int, list[_ActiveEdge]] = {}
    for ae in active_edges:
        if abs(ae.w_eff) > 0.0:
            adj.setdefault(ae.src_idx, []).append(ae)
    for lst in adj.values():
        lst.sort(key=lambda e: (-abs(e.w_eff), e.edge_id))

    frontier: list[tuple[int, int, tuple[int, ...], tuple[CausalPathHop, ...], float]] = []
    for eid, shock_val in sorted(initial_shocks.items()):
        if abs(shock_val) == 0.0:
            continue
        idx = node_to_idx.get(eid)
        if idx is not None:
            frontier.append((idx, idx, (idx,), (), float(shock_val)))

    completed: list[CausalPath] = []
    for _depth in range(max_depth):
        if not frontier:
            break
        next_frontier: list[
            tuple[int, int, tuple[int, ...], tuple[CausalPathHop, ...], float]
        ] = []
        for src_idx, cur_idx, visited, hops, contrib in frontier:
            for ae in adj.get(cur_idx, ()):
                if ae.dst_idx in visited:
                    continue
                hop_contrib = contrib * (gamma_eff * ae.w_eff)
                if abs(hop_contrib) < 1e-12:
                    continue
                hop = CausalPathHop(
                    edge_id=ae.edge_id,
                    src=ae.src_id,
                    dst=ae.dst_id,
                    channel=ae.channel,
                    artifact_id=ae.artifact_id,
                    effective_weight=round(ae.w_eff, 8),
                    contribution=float(hop_contrib),
                )
                new_hops = (*hops, hop)
                completed.append(
                    CausalPath(
                        source_entity_id=idx_to_node[src_idx],
                        target_entity_id=ae.dst_id,
                        hops=new_hops,
                        total_contribution=float(hop_contrib),
                    )
                )
                next_frontier.append(
                    (src_idx, ae.dst_idx, (*visited, ae.dst_idx), new_hops, float(hop_contrib))
                )
        next_frontier.sort(
            key=lambda item: (
                -abs(item[4]),
                idx_to_node[item[0]],
                idx_to_node[item[1]],
                tuple(h.edge_id for h in item[3]),
            )
        )
        frontier = next_frontier[:beam_width]

    completed.sort(
        key=lambda p: (
            -abs(p.total_contribution),
            p.source_entity_id,
            p.target_entity_id,
            tuple(h.edge_id for h in p.hops),
        )
    )
    return completed[:top_k]


def propagate_leontief_shock(
    projection: GraphProjection,
    initial_shocks: Mapping[str, float],
    *,
    channels: Collection[CausalChannel] | None = None,
    damping_gamma: float = 0.65,
    kappa: float = 0.5,
    max_rho: float = 0.90,
    dt_hours: float = 0.0,
    max_iter: int = 150,
    tol: float = 1e-7,
) -> ShockPropagationResult:
    """Propagate ``initial_shocks`` across ``projection`` via damped Leontief Neumann series."""
    if damping_gamma < 0.0:
        raise ValueError(f"damping_gamma must be >= 0, got {damping_gamma}")
    if kappa < 0.0:
        raise ValueError(f"kappa must be >= 0, got {kappa}")
    if not (0.0 < max_rho < 1.0):
        raise ValueError(f"max_rho must be in (0, 1), got {max_rho}")
    if dt_hours < 0.0:
        raise ValueError(f"dt_hours must be >= 0, got {dt_hours}")
    if max_iter < 1:
        raise ValueError(f"max_iter must be >= 1, got {max_iter}")
    if tol <= 0.0:
        raise ValueError(f"tol must be > 0, got {tol}")

    if channels is None:
        active_channels = tuple(ch for ch in CausalChannel if ch != CausalChannel.CONTRADICTS)
    else:
        active_channels = tuple(ch for ch in channels if ch != CausalChannel.CONTRADICTS)
    active_ch_set = set(active_channels)

    n = len(projection.idx_to_node)
    rows: list[int] = []
    cols: list[int] = []
    vals: list[float] = []
    active_edges: list[_ActiveEdge] = []

    for edge in projection.edges:
        if edge.channel not in active_ch_set:
            continue
        src_idx = projection.node_to_idx.get(edge.src_entity_id)
        dst_idx = projection.node_to_idx.get(edge.dst_entity_id)
        if src_idx is None or dst_idx is None:
            continue
        w_eff = _effective_weight(
            edge.weight,
            kappa=kappa,
            sigma=edge.substitutability_sigma,
            dt_hours=dt_hours,
            half_life_hours=edge.half_life_hours,
            slack_buffer_b=edge.slack_buffer_B,
        )
        rows.append(dst_idx)
        cols.append(src_idx)
        vals.append(w_eff)
        active_edges.append(
            _ActiveEdge(
                edge_id=edge.edge_id,
                src_idx=src_idx,
                dst_idx=dst_idx,
                src_id=edge.src_entity_id,
                dst_id=edge.dst_entity_id,
                channel=edge.channel,
                artifact_id=edge.artifact_id,
                w_eff=w_eff,
            )
        )

    if rows and n > 0:
        w_mat = sp.csr_matrix(
            (
                np.asarray(vals, dtype=np.float64),
                (np.asarray(rows, dtype=np.int32), np.asarray(cols, dtype=np.int32)),
            ),
            shape=(n, n),
            dtype=np.float64,
        )
        w_mat.sum_duplicates()
    else:
        w_mat = sp.csr_matrix((n, n), dtype=np.float64)

    rho_raw = _compute_spectral_radius(w_mat)
    spectral_clamped = False
    gamma_eff = damping_gamma
    if rho_raw > 0.0 and damping_gamma * rho_raw > max_rho:
        gamma_eff = max_rho / rho_raw
        spectral_clamped = True
        logger.warning(
            "Leontief spectral radius clamp engaged: rho_raw=%.6f gamma_requested=%.4f "
            "-> gamma_effective=%.6f (max_rho=%.4f)",
            rho_raw,
            damping_gamma,
            gamma_eff,
            max_rho,
        )
    rho_effective = gamma_eff * rho_raw

    s0 = np.zeros(n, dtype=np.float64)
    clean_shocks: dict[str, float] = {}
    for eid, val in initial_shocks.items():
        idx = projection.node_to_idx.get(eid)
        if idx is not None:
            fv = float(val)
            s0[idx] += fv
            clean_shocks[eid] = clean_shocks.get(eid, 0.0) + fv

    x = s0.copy()
    term = s0.copy()
    residual_norm = float(np.linalg.norm(term))
    converged = residual_norm == 0.0 or w_mat.nnz == 0
    iterations = 0

    if not converged:
        for k in range(1, max_iter + 1):
            iterations = k
            term = gamma_eff * (w_mat @ term)
            x += term
            residual_norm = float(np.linalg.norm(term))
            if residual_norm < tol:
                converged = True
                break

    impacts = {eid: float(x[idx]) for idx, eid in enumerate(projection.idx_to_node)}
    top_paths = _extract_top_causal_paths(
        active_edges,
        projection.idx_to_node,
        clean_shocks,
        projection.node_to_idx,
        gamma_eff,
        top_k=5,
    )

    return ShockPropagationResult(
        impacts=impacts,
        initial_shocks=clean_shocks,
        rho_raw=rho_raw,
        gamma_requested=damping_gamma,
        gamma_effective=gamma_eff,
        rho_effective=rho_effective,
        spectral_clamped=spectral_clamped,
        converged=converged,
        iterations=iterations,
        residual_norm=residual_norm,
        top_causal_paths=top_paths,
        channel_set=active_channels,
        dt_hours=dt_hours,
    )
