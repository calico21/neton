"""Copy-on-Write counterfactual What-If scenario branching engine for Neton v4.

Runs scenario shocks and optional branch-local edge overrides without ever
mutating live ``branch_id=None`` edges or baseline CSR matrices.
"""

from __future__ import annotations

import hashlib
from collections.abc import Collection, Mapping
from datetime import datetime
from typing import Any

from pipeline.contracts_v4 import CausalChannel, require_utc
from pipeline.graph.leontief_shock import CausalPath, propagate_leontief_shock
from pipeline.graph.repository import GraphRepository, PostgresGraphRepository

BUILTIN_SCENARIOS: dict[str, dict[str, Any]] = {
    "hormuz_disruption_14d": {
        "scenario_id": "hormuz_disruption_14d",
        "name": "Strait of Hormuz 14-Day Maritime Disruption",
        "description": (
            "Severe 14-day transit constriction across the Strait of Hormuz affecting "
            "global seaborne crude, LNG cargoes, freight rates, energy equities, and "
            "downstream semiconductor/index input costs."
        ),
        "duration_days": 14,
        "initial_shocks": {
            "CHOKEPOINT_HORMUZ": 1.0,
        },
        "channels": None,
    },
    "taiwan_blockade_30d": {
        "scenario_id": "taiwan_blockade_30d",
        "name": "Taiwan Strait 30-Day Blockade",
        "description": (
            "30-day maritime and air-cargo blockade across the Taiwan Strait cascading "
            "through Hsinchu/Tainan fabs, TSMC CoWoS packaging, AI accelerators, "
            "semiconductor ETFs, and US equity index futures."
        ),
        "duration_days": 30,
        "initial_shocks": {
            "CHOKEPOINT_TAIWAN_STRAIT": 1.0,
        },
        "channels": None,
    },
    "red_sea_cable_reroute": {
        "scenario_id": "red_sea_cable_reroute",
        "name": "Red Sea / Bab el-Mandeb Transit & Cable Reroute",
        "description": (
            "Prolonged Bab el-Mandeb and Suez disruption forcing Cape of Good Hope "
            "rerouting, elevating dry bulk/tanker ton-miles, EU gas/crude risk premia, "
            "and aviation fuel/routing stress."
        ),
        "duration_days": 21,
        "initial_shocks": {
            "CHOKEPOINT_SUEZ_BAB": 0.90,
        },
        "channels": None,
    },
    "euv_hbm_export_control": {
        "scenario_id": "euv_hbm_export_control",
        "name": "EUV Lithography & HBM Export Control Tightening",
        "description": (
            "Coordinated export restriction shock hitting EUV lithography tools and "
            "high-bandwidth memory supply chains across ASML, SK hynix, Micron, TSMC, "
            "and leading AI compute designers."
        ),
        "duration_days": 60,
        "initial_shocks": {
            "EUV_LITHOGRAPHY": 0.85,
            "HBM_MEMORY": 0.75,
        },
        "channels": [
            CausalChannel.REGULATORY_ACCESS.value,
            CausalChannel.SUPPLY_VOLUME.value,
            CausalChannel.INPUT_COST.value,
            CausalChannel.REVENUE_DEMAND.value,
            CausalChannel.LIQUIDITY_FUNDING.value,
        ],
    },
}


def _serialize_causal_paths(paths: list[CausalPath]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for path in paths:
        out.append(
            {
                "source_entity_id": path.source_entity_id,
                "target_entity_id": path.target_entity_id,
                "total_contribution": round(path.total_contribution, 6),
                "hops": [
                    {
                        "edge_id": h.edge_id,
                        "src": h.src,
                        "dst": h.dst,
                        "channel": h.channel.value,
                        "artifact_id": h.artifact_id,
                        "effective_weight": h.effective_weight,
                        "contribution": round(h.contribution, 6),
                    }
                    for h in path.hops
                ],
            }
        )
    return out


def _make_branch_id(scenario_id: str, t_v: datetime, t_k: datetime) -> str:
    digest = hashlib.sha256(
        f"{scenario_id}|{t_v.isoformat()}|{t_k.isoformat()}".encode()
    ).hexdigest()[:12]
    return f"whatif_{scenario_id}_{digest}"


def run_what_if_scenario(
    repo: GraphRepository,
    scenario_id_or_shocks: str | Mapping[str, float],
    *,
    t_v: datetime,
    t_k: datetime,
    branch_id: str | None = None,
    persist: bool = False,
    damping_gamma: float = 0.65,
    kappa: float = 0.5,
    max_rho: float = 0.90,
    dt_hours: float = 0.0,
) -> dict[str, Any]:
    """Execute a non-destructive What-If counterfactual shock branch.

    - Never mutates live ``branch_id=None`` edges or baseline CSR.
    - Computes exact ``delta_x = x_branch - x_baseline``.
    - Persists branch metadata to ``v4_scenario_branches`` ONLY when
      ``persist=True`` and ``repo`` is a ``PostgresGraphRepository``.
    """
    tv = require_utc(t_v, field_name="t_v")
    tk = require_utc(t_k, field_name="t_k")
    assert tv is not None and tk is not None

    scenario_name: str
    scenario_desc: str
    channels: Collection[CausalChannel] | None = None

    if isinstance(scenario_id_or_shocks, str):
        if scenario_id_or_shocks not in BUILTIN_SCENARIOS:
            raise ValueError(
                f"Unknown scenario_id {scenario_id_or_shocks!r}; "
                f"available={sorted(BUILTIN_SCENARIOS)}"
            )
        spec = BUILTIN_SCENARIOS[scenario_id_or_shocks]
        scenario_id = str(spec["scenario_id"])
        scenario_name = str(spec["name"])
        scenario_desc = str(spec["description"])
        shocks: dict[str, float] = {
            str(k): float(v) for k, v in dict(spec["initial_shocks"]).items()
        }
        raw_ch = spec.get("channels")
        if raw_ch is not None:
            channels = tuple(CausalChannel(str(c)) for c in raw_ch)
    else:
        scenario_id = "custom_shocks"
        scenario_name = "Custom What-If Shock Vector"
        scenario_desc = "Ad-hoc counterfactual initial shock vector."
        shocks = {str(k): float(v) for k, v in scenario_id_or_shocks.items()}

    eff_branch_id = branch_id or _make_branch_id(scenario_id, tv, tk)

    # Project live baseline graph (never mutated).
    baseline_proj = repo.project_graph(tv, tk, branch_id=None, channels=channels)
    branch_proj = repo.project_graph(tv, tk, branch_id=eff_branch_id, channels=channels)

    # Determine whether the branch already carries structural edge overrides relative to live.
    has_edge_overrides = branch_id is not None and (
        len(branch_proj.edges) != len(baseline_proj.edges)
        or any(e.branch_id == eff_branch_id for e in branch_proj.edges)
    )

    # When no structural edge overrides exist, compare against an unperturbed live
    # baseline (s_0 = 0) so delta_x = x_branch - x_baseline isolates the full impact.
    baseline_shocks = shocks if has_edge_overrides else {}

    base_res = propagate_leontief_shock(
        baseline_proj,
        baseline_shocks,
        channels=channels,
        damping_gamma=damping_gamma,
        kappa=kappa,
        max_rho=max_rho,
        dt_hours=dt_hours,
    )
    branch_res = propagate_leontief_shock(
        branch_proj,
        shocks,
        channels=channels,
        damping_gamma=damping_gamma,
        kappa=kappa,
        max_rho=max_rho,
        dt_hours=dt_hours,
    )

    all_nodes = sorted(set(base_res.impacts) | set(branch_res.impacts))
    delta_x: dict[str, float] = {
        eid: float(branch_res.impacts.get(eid, 0.0) - base_res.impacts.get(eid, 0.0))
        for eid in all_nodes
    }

    top_deltas = [
        {
            "entity_id": eid,
            "canonical_name": (
                branch_proj.nodes[eid].canonical_name
                if eid in branch_proj.nodes
                else eid
            ),
            "object_type": (
                branch_proj.nodes[eid].object_type.value
                if eid in branch_proj.nodes
                else "unknown"
            ),
            "baseline": round(base_res.impacts.get(eid, 0.0), 6),
            "branch": round(branch_res.impacts.get(eid, 0.0), 6),
            "delta_x": round(delta_x[eid], 6),
        }
        for eid in sorted(all_nodes, key=lambda k: (-abs(delta_x[k]), k))
        if abs(delta_x[eid]) > 1e-9
    ]

    persisted = False
    if persist and isinstance(repo, PostgresGraphRepository):
        repo.create_branch(
            eff_branch_id,
            scenario_name,
            base_t_v=tv,
            base_t_k=tk,
            description=scenario_desc,
            shocks=shocks,
        )
        persisted = True

    return {
        "scenario_id": scenario_id,
        "scenario_name": scenario_name,
        "description": scenario_desc,
        "branch_id": eff_branch_id,
        "persisted": persisted,
        "has_edge_overrides": has_edge_overrides,
        "t_v": tv.isoformat(),
        "t_k": tk.isoformat(),
        "initial_shocks": shocks,
        "baseline_impacts": base_res.impacts,
        "branch_impacts": branch_res.impacts,
        "delta_x": delta_x,
        "top_deltas": top_deltas,
        "rho_raw": branch_res.rho_raw,
        "gamma_requested": branch_res.gamma_requested,
        "gamma_effective": branch_res.gamma_effective,
        "rho_effective": branch_res.rho_effective,
        "spectral_clamped": branch_res.spectral_clamped,
        "converged": branch_res.converged,
        "iterations": branch_res.iterations,
        "residual_norm": branch_res.residual_norm,
        "top_causal_paths": _serialize_causal_paths(branch_res.top_causal_paths),
        "channels": [ch.value for ch in branch_res.channel_set],
    }
