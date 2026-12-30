"""Read-only bridge extending the frozen v6 Leontief graph for Neton v7.

Loads `/home/alexr/Neton/data/v6_titan/leontief_v6_frozen.json` strictly
read-only, computes its SHA-256, appends all 35 physical orbital ROIs and
optional tracked satellites as typed nodes with bounded edges, enforces the
spectral radius cap `rho(gamma * W_eff) <= 0.90`, and exposes pure
copy-on-write what-if shock propagation.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
from scipy import sparse

from pipeline.v7_orbital.contracts import (
    EdgeChannel,
    GraphCausalPayload,
    GraphEdge,
    GraphNode,
    RoiDefinition,
    TlesPayload,
)

DEFAULT_LEONTIEF_PATH = Path("/home/alexr/Neton/data/v6_titan/leontief_v6_frozen.json")
DEFAULT_RHO_CAP = 0.90
DEFAULT_GAMMA = 0.65

_VALID_CHANNELS: frozenset[str] = frozenset(
    {
        "supply_volume",
        "input_cost",
        "freight_rate",
        "regulatory_access",
        "revenue_demand",
        "substitutability",
        "epistemic",
    }
)

# Verified WGS-84 coordinates for strategic chokepoints and ports in
# leontief_v6_frozen.json when no direct ROI coordinate overrides them.
_FALLBACK_GEO_COORDS: dict[str, tuple[float, float]] = {
    "CHOKE_HORMUZ": (26.566, 56.250),
    "CHOKE_SUEZ": (30.330, 32.350),
    "CHOKE_BAB_EL_MANDEB": (12.583, 43.333),
    "CHOKE_MALACCA": (1.220, 103.850),
    "CHOKE_PANAMA": (9.120, -79.920),
    "CHOKE_BOSPORUS": (41.120, 29.060),
    "CHOKE_GIBRALTAR": (35.980, -5.500),
    "CHOKE_TAIWAN_STRAIT": (24.000, 119.500),
    "CHOKE_DANISH_STRAITS": (55.680, 12.600),
    "CHOKE_CAPE_GOOD_HOPE": (-34.358, 18.472),
    "PORT_ROTTERDAM": (51.955, 4.015),
    "PORT_SINGAPORE": (1.265, 103.820),
    "PORT_KAOHSIUNG": (22.610, 120.230),
    "PORT_SHANGHAI": (31.230, 121.474),
    "PORT_FUJAIRAH": (25.182, 56.357),
    "PORT_HOUSTON": (29.740, -95.015),
}

_PRIMARY_ROI_NODE_GEO: dict[str, str] = {
    "CHOKE_HORMUZ": "roi_hormuz",
    "CHOKE_SUEZ": "roi_suez",
    "CHOKE_BAB_EL_MANDEB": "roi_bab_el_mandeb",
    "CHOKE_MALACCA": "roi_malacca",
    "CHOKE_PANAMA": "roi_panama",
    "CHOKE_BOSPORUS": "roi_bosporus",
    "CHOKE_GIBRALTAR": "roi_gibraltar",
    "CHOKE_TAIWAN_STRAIT": "roi_taiwan_strait",
    "PORT_ROTTERDAM": "roi_rotterdam_approach",
    "PORT_SINGAPORE": "roi_malacca",
    "PORT_KAOHSIUNG": "roi_taiwan_strait",
    "PORT_FUJAIRAH": "roi_fujairah",
    "PORT_HOUSTON": "roi_houston_ship_channel",
}

_SENSOR_CATEGORY_MAP: dict[str, tuple[str, ...]] = {
    "SAR_C": ("chokepoint", "energy_materials"),
    "OPTICAL_MSI": ("semiconductor", "energy_materials", "chokepoint"),
    "THERMAL_TIRS": ("energy_materials", "semiconductor"),
    "ATMOS_TROPOMI": ("chokepoint", "energy_materials"),
    "VIIRS_THERMAL": ("energy_materials",),
}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _normalize_channel(raw: str | None) -> EdgeChannel:
    cand = (raw or "epistemic").strip().lower()
    if cand == "supply_volume":
        return "supply_volume"
    if cand == "input_cost":
        return "input_cost"
    if cand == "freight_rate":
        return "freight_rate"
    if cand == "regulatory_access":
        return "regulatory_access"
    if cand == "revenue_demand":
        return "revenue_demand"
    if cand == "substitutability":
        return "substitutability"
    return "epistemic"


def _build_adjacency(
    nodes: Sequence[GraphNode],
    edges: Sequence[GraphEdge],
) -> tuple[dict[str, int], sparse.csr_matrix]:
    idx = {node.node_id: i for i, node in enumerate(nodes)}
    n = len(nodes)
    rows: list[int] = []
    cols: list[int] = []
    data: list[float] = []
    for edge in edges:
        if edge.src == edge.dst:
            continue
        src_i = idx.get(edge.src)
        dst_i = idx.get(edge.dst)
        if src_i is None or dst_i is None:
            continue
        # Shock flows src -> dst: x_{t+1}[dst] += gamma * signed_weight * x_t[src]
        rows.append(dst_i)
        cols.append(src_i)
        data.append(float(edge.signed_weight))
    mat = sparse.csr_matrix((data, (rows, cols)), shape=(n, n), dtype=np.float64)
    return idx, mat


def _power_iteration_radius(mat: sparse.csr_matrix, n_iter: int = 200) -> float:
    n = mat.shape[0]
    if n == 0 or mat.nnz == 0:
        return 0.0
    abs_mat = mat.copy()
    abs_mat.data = np.abs(abs_mat.data)
    vec = np.ones(n, dtype=np.float64) / np.sqrt(float(n))
    est = 0.0
    for _ in range(n_iter):
        nxt = abs_mat @ vec
        norm = float(np.linalg.norm(nxt))
        if norm <= 1e-15:
            return 0.0
        est_new = norm
        vec = nxt / norm
        if abs(est_new - est) <= 1e-10 * max(1.0, est_new):
            return est_new
        est = est_new
    return est


def compute_spectral_radius(
    nodes: Sequence[GraphNode],
    edges: Sequence[GraphEdge],
    gamma: float = 1.0,
) -> float:
    """Compute spectral radius rho(gamma * W_eff) using eigvals with sparse fallback."""
    if not nodes or not edges or gamma == 0.0:
        return 0.0
    _, mat = _build_adjacency(nodes, edges)
    if mat.nnz == 0:
        return 0.0
    scaled = mat * float(gamma)
    n = scaled.shape[0]
    if n <= 1024:
        try:
            eigvals = np.linalg.eigvals(scaled.toarray())
            if eigvals.size == 0:
                return 0.0
            rho = float(np.max(np.abs(eigvals)))
            if np.isfinite(rho):
                return rho
        except np.linalg.LinAlgError:
            pass
    return _power_iteration_radius(scaled)


def _resolve_node_coords(
    node_id: str,
    roi_by_id: Mapping[str, RoiDefinition],
) -> tuple[float | None, float | None]:
    roi_id = _PRIMARY_ROI_NODE_GEO.get(node_id)
    if roi_id is not None and roi_id in roi_by_id:
        roi = roi_by_id[roi_id]
        return (roi.lat, roi.lon)
    coords = _FALLBACK_GEO_COORDS.get(node_id)
    if coords is not None:
        return coords
    return (None, None)


def build_graph_causal_payload(
    *,
    leontief_path: Path = DEFAULT_LEONTIEF_PATH,
    rois: Sequence[RoiDefinition] | None = None,
    tles: TlesPayload | None = None,
    initial_gamma: float = DEFAULT_GAMMA,
    rho_cap: float = DEFAULT_RHO_CAP,
) -> GraphCausalPayload:
    """Build immutable `GraphCausalPayload` extending frozen v6 Leontief graph."""
    if not leontief_path.exists():
        raise FileNotFoundError(f"Leontief source file not found: {leontief_path}")
    if rho_cap <= 0.0 or rho_cap >= 1.0:
        raise ValueError(f"rho_cap must be in (0, 1), got {rho_cap}")

    source_sha256 = _sha256_file(leontief_path)
    raw = json.loads(leontief_path.read_text(encoding="utf-8"))

    roi_list = list(rois) if rois is not None else []
    roi_by_id: dict[str, RoiDefinition] = {r.roi_id: r for r in roi_list}

    nodes: list[GraphNode] = []
    seen_node_ids: set[str] = set()

    for item in raw.get("nodes", []):
        node_id = str(item["node_id"])
        if node_id in seen_node_ids:
            continue
        seen_node_ids.add(node_id)
        lat, lon = _resolve_node_coords(node_id, roi_by_id)
        linked_roi_id = _PRIMARY_ROI_NODE_GEO.get(node_id)
        if linked_roi_id not in roi_by_id:
            linked_roi_id = None
        nodes.append(
            GraphNode(
                node_id=node_id,
                node_type=str(item.get("node_type", "unknown")),
                label=str(item.get("name") or item.get("label") or node_id),
                cluster=str(item.get("cluster", "core")),
                region=str(item.get("region", "")),
                lat=lat,
                lon=lon,
                roi_id=linked_roi_id,
                baseline_stress=float(item.get("baseline_stress", 0.0)),
                buffer_b=float(item.get("buffer_b", 0.15)),
            )
        )

    edges: list[GraphEdge] = []
    seen_edge_ids: set[str] = set()

    for idx, item in enumerate(raw.get("edges", [])):
        src = str(item["src"])
        dst = str(item["dst"])
        if src == dst or src not in seen_node_ids or dst not in seen_node_ids:
            continue
        channel = _normalize_channel(item.get("channel"))
        edge_id = f"v6_{idx:04d}_{src}__{dst}__{channel}"
        if edge_id in seen_edge_ids:
            continue
        seen_edge_ids.add(edge_id)
        edges.append(
            GraphEdge(
                edge_id=edge_id,
                src=src,
                dst=dst,
                channel=channel,
                signed_weight=float(item["signed_weight"]),
                substitutability_sigma=float(item.get("substitutability_sigma", 0.25)),
                rationale=str(item.get("rationale", "")),
                source_sha256=source_sha256,
            )
        )

    # Extend with physical orbital ROI nodes linked to their verified v6 nodes.
    roi_nodes_by_category: dict[str, list[str]] = {}
    for roi in roi_list:
        if roi.roi_id in seen_node_ids:
            continue
        seen_node_ids.add(roi.roi_id)
        roi_nodes_by_category.setdefault(roi.category, []).append(roi.roi_id)
        nodes.append(
            GraphNode(
                node_id=roi.roi_id,
                node_type="orbital_roi",
                label=roi.name,
                cluster=f"roi_{roi.category}",
                region=roi.region,
                lat=roi.lat,
                lon=roi.lon,
                roi_id=roi.roi_id,
                baseline_stress=0.0,
                buffer_b=0.10,
            )
        )
        valid_targets = [
            nid for nid in roi.linked_node_ids if nid in seen_node_ids and nid != roi.roi_id
        ]
        if not valid_targets:
            continue
        edge_channel: EdgeChannel = (
            "supply_volume" if roi.category in ("chokepoint", "energy_materials") else "epistemic"
        )
        # Keep ROI outgoing fan-out modest to avoid distorting spectral radius.
        weight = round(min(0.30, 0.45 / max(1, len(valid_targets))), 4)
        for target_id in valid_targets:
            edge_id = f"roi_{roi.roi_id}__{target_id}__{edge_channel}"
            if edge_id in seen_edge_ids:
                continue
            seen_edge_ids.add(edge_id)
            edges.append(
                GraphEdge(
                    edge_id=edge_id,
                    src=roi.roi_id,
                    dst=target_id,
                    channel=edge_channel,
                    signed_weight=weight,
                    substitutability_sigma=0.20,
                    rationale=f"Orbital ROI ({roi.category}) direct physical monitoring link",
                    source_sha256=source_sha256,
                )
            )

    # Extend optionally with tracked satellite nodes linked via lightweight epistemic edges.
    if tles is not None:
        for sat in tles.satellites:
            sat_node_id = f"SAT_{sat.norad_id}"
            if sat_node_id in seen_node_ids:
                continue
            seen_node_ids.add(sat_node_id)
            nodes.append(
                GraphNode(
                    node_id=sat_node_id,
                    node_type="satellite",
                    label=f"{sat.name} (NORAD {sat.norad_id})",
                    cluster="orbital_constellation",
                    region="LEO",
                    lat=None,
                    lon=None,
                    roi_id=None,
                    baseline_stress=0.0,
                    buffer_b=0.25,
                )
            )
            cats = _SENSOR_CATEGORY_MAP.get(sat.sensor_class, ("chokepoint",))
            targets: list[str] = []
            for cat in cats:
                cat_rois = roi_nodes_by_category.get(cat, [])
                if cat_rois:
                    targets.append(cat_rois[0])
            for target_id in targets:
                edge_id = f"sat_{sat_node_id}__{target_id}__epistemic"
                if edge_id in seen_edge_ids or sat_node_id == target_id:
                    continue
                seen_edge_ids.add(edge_id)
                edges.append(
                    GraphEdge(
                        edge_id=edge_id,
                        src=sat_node_id,
                        dst=target_id,
                        channel="epistemic",
                        signed_weight=0.08,
                        substitutability_sigma=0.50,
                        rationale=(
                            f"Bounded epistemic observation link ({sat.sensor_class}, "
                            f"{sat.nominal_resolution_m}m)"
                        ),
                        source_sha256=sat.sha256,
                    )
                )

    rho_unit = compute_spectral_radius(nodes, edges, gamma=1.0)
    gamma_eff = float(max(0.0, initial_gamma))
    if rho_unit > 0.0 and gamma_eff * rho_unit > rho_cap:
        gamma_eff = (rho_cap * 0.999) / rho_unit

    rho_eff = compute_spectral_radius(nodes, edges, gamma=gamma_eff)
    # Guard against tiny floating-point overshoot after scaling.
    if rho_eff > rho_cap and rho_eff > 0.0:
        gamma_eff = gamma_eff * ((rho_cap * 0.999) / rho_eff)
        rho_eff = compute_spectral_radius(nodes, edges, gamma=gamma_eff)

    return GraphCausalPayload(
        generated_at_utc=datetime.now(UTC).isoformat(),
        source_leontief_sha256=source_sha256,
        gamma_damping=round(gamma_eff, 6),
        rho_w_eff=round(min(rho_eff, rho_cap), 6),
        rho_cap=rho_cap,
        n_nodes=len(nodes),
        n_edges=len(edges),
        nodes=nodes,
        edges=edges,
    )


def simulate_what_if(
    payload: GraphCausalPayload,
    shocks: Mapping[str, float],
    *,
    gamma: float | None = None,
    max_iter: int = 80,
    tol: float = 1e-8,
) -> dict[str, float]:
    """Pure copy-on-write Leontief shock propagation returning {node_id: delta_x}.

    Never mutates `payload`. Automatically clamps effective gamma so that
    `rho(gamma_eff * W_eff) <= payload.rho_cap`.
    """
    n = len(payload.nodes)
    if n == 0:
        return {}
    node_idx, mat = _build_adjacency(payload.nodes, payload.edges)
    shock_vec = np.zeros(n, dtype=np.float64)
    for node_id, magnitude in shocks.items():
        idx = node_idx.get(node_id)
        if idx is not None and np.isfinite(magnitude):
            shock_vec[idx] += float(magnitude)

    if not np.any(shock_vec):
        return {node.node_id: 0.0 for node in payload.nodes}

    gamma_eff = float(payload.gamma_damping if gamma is None else max(0.0, gamma))
    rho_unit = compute_spectral_radius(payload.nodes, payload.edges, gamma=1.0)
    if rho_unit > 0.0 and gamma_eff * rho_unit > payload.rho_cap:
        gamma_eff = (payload.rho_cap * 0.999) / rho_unit

    step_mat = mat * gamma_eff
    dx = shock_vec.copy()
    for _ in range(max_iter):
        nxt = shock_vec + (step_mat @ dx)
        diff = float(np.max(np.abs(nxt - dx)))
        dx = nxt
        if diff <= tol:
            break

    return {node.node_id: round(float(dx[i]), 6) for i, node in enumerate(payload.nodes)}
