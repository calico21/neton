"""Neton v4 — OMNISCIENCE bitemporal graph, reversible ER, and Leontief shock engine."""

from pipeline.graph.entity_resolution import (
    HARD_ID_SCHEMES,
    AliasRecord,
    AliasRegistry,
    EntityResolutionEngine,
    ERCandidateScore,
    ERLink,
    load_er_links,
    persist_er_links,
    resolve_symbol_at_postgres,
)
from pipeline.graph.leontief_shock import (
    CausalPath,
    CausalPathHop,
    ShockPropagationResult,
    propagate_leontief_shock,
)
from pipeline.graph.repository import (
    GraphProjection,
    GraphRepository,
    InMemoryGraphRepository,
    PostgresGraphRepository,
    build_graph_projection,
)
from pipeline.graph.what_if_branch import (
    BUILTIN_SCENARIOS,
    run_what_if_scenario,
)

__all__ = [
    "BUILTIN_SCENARIOS",
    "HARD_ID_SCHEMES",
    "AliasRecord",
    "AliasRegistry",
    "CausalPath",
    "CausalPathHop",
    "ERCandidateScore",
    "ERLink",
    "EntityResolutionEngine",
    "GraphProjection",
    "GraphRepository",
    "InMemoryGraphRepository",
    "PostgresGraphRepository",
    "ShockPropagationResult",
    "build_graph_projection",
    "load_er_links",
    "persist_er_links",
    "propagate_leontief_shock",
    "resolve_symbol_at_postgres",
    "run_what_if_scenario",
]
