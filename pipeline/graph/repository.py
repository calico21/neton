"""Bitemporal graph repository and projection engine for Neton v4 — OMNISCIENCE.

Enforces exact half-open bitemporal visibility:
    valid_from <= t_v < valid_to AND ingested_at <= t_k < retracted_at

Latest ``version_seq`` (tie-broken after ``ingested_at``) per natural ID with
``ingested_at <= t_k`` is selected *before* dropping retracted rows and *before*
filtering ``valid_from <= t_v < valid_to``. Consequently:
  - Assertions/entities/edges inserted at ``t_k + 1s`` never appear in ``G(t_v, t_k)``.
  - Retractions at ``t_r <= t_k`` hide earlier non-retracted versions at ``t_k`` while
    preserving visibility at ``t_k < t_r``.
  - Copy-on-Write scenario branches override/add edges exclusively inside ``branch_id``
    without mutating live ``branch_id=None`` edges.

Matrix orientation invariant:
  ``csr_by_channel[channel][dst_idx, src_idx]`` accumulates raw ``edge.weight`` for
  directed edges ``src -> dst`` so forward shock propagation satisfies
  ``(M @ s)[dst] = sum_src M[dst, src] * s[src]``.
"""

from __future__ import annotations

import json
import os
from collections.abc import Collection
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol, runtime_checkable

import numpy as np
import psycopg
import rustworkx as rx
import scipy.sparse as sp

from pipeline.contracts_v4 import (
    BackfillMode,
    CanonicalEntity,
    CausalChannel,
    ObjectType,
    TemporalAssertion,
    TypedCausalEdge,
    require_utc,
)

_INF_DT = datetime.max.replace(tzinfo=UTC)


def _norm_utc(dt: datetime, field_name: str) -> datetime:
    out = require_utc(dt, field_name=field_name)
    assert out is not None
    return out


def _is_valid_at(valid_from: datetime, valid_to: datetime | None, t_v: datetime) -> bool:
    upper = valid_to if valid_to is not None else _INF_DT
    return valid_from <= t_v < upper


def _is_not_retracted_at(retracted_at: datetime | None, t_k: datetime) -> bool:
    upper = retracted_at if retracted_at is not None else _INF_DT
    return t_k < upper


def _default_database_url() -> str:
    return os.environ.get(
        "NETON_DATABASE_URL",
        os.environ.get(
            "DATABASE_URL",
            "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo",
        ),
    )


@dataclass
class GraphProjection:
    """Materialized bitemporal graph snapshot at ``(t_v, t_k)``."""

    nodes: dict[str, CanonicalEntity]
    edges: list[TypedCausalEdge]
    rx_graph: rx.PyDiGraph[str, TypedCausalEdge]
    csr_by_channel: dict[CausalChannel, sp.csr_matrix]
    node_to_idx: dict[str, int]
    idx_to_node: list[str]
    t_v: datetime
    t_k: datetime
    branch_id: str | None = None
    assertions: list[TemporalAssertion] = field(default_factory=list)


def build_graph_projection(
    nodes: dict[str, CanonicalEntity],
    edges: list[TypedCausalEdge],
    *,
    t_v: datetime,
    t_k: datetime,
    branch_id: str | None = None,
    channels: Collection[CausalChannel] | None = None,
    assertions: list[TemporalAssertion] | None = None,
) -> GraphProjection:
    """Assemble deterministic ``rustworkx`` digraph and per-channel CSR matrices."""
    tv = _norm_utc(t_v, "t_v")
    tk = _norm_utc(t_k, "t_k")

    allowed_channels = (
        tuple(channels) if channels is not None else tuple(CausalChannel)
    )
    allowed_set = set(allowed_channels)

    idx_to_node = sorted(nodes.keys())
    node_to_idx = {eid: idx for idx, eid in enumerate(idx_to_node)}
    n = len(idx_to_node)

    rx_graph: rx.PyDiGraph[str, TypedCausalEdge] = rx.PyDiGraph()
    for eid in idx_to_node:
        rx_graph.add_node(eid)

    filtered_edges = [
        edge
        for edge in edges
        if edge.channel in allowed_set
    ]
    filtered_edges.sort(
        key=lambda e: (e.edge_id, e.src_entity_id, e.dst_entity_id, e.channel.value)
    )

    rows_by_ch: dict[CausalChannel, list[int]] = {ch: [] for ch in allowed_channels}
    cols_by_ch: dict[CausalChannel, list[int]] = {ch: [] for ch in allowed_channels}
    vals_by_ch: dict[CausalChannel, list[float]] = {ch: [] for ch in allowed_channels}

    for edge in filtered_edges:
        src_idx = node_to_idx.get(edge.src_entity_id)
        dst_idx = node_to_idx.get(edge.dst_entity_id)
        if src_idx is None or dst_idx is None:
            continue
        rx_graph.add_edge(src_idx, dst_idx, edge)
        # Orientation: W[dst, src] += weight so (W @ s)[dst] sums incoming shocks.
        rows_by_ch[edge.channel].append(dst_idx)
        cols_by_ch[edge.channel].append(src_idx)
        vals_by_ch[edge.channel].append(float(edge.weight))

    csr_by_channel: dict[CausalChannel, sp.csr_matrix] = {}
    for ch in allowed_channels:
        rows = rows_by_ch[ch]
        if rows and n > 0:
            csr = sp.csr_matrix(
                (
                    np.asarray(vals_by_ch[ch], dtype=np.float64),
                    (
                        np.asarray(rows, dtype=np.int32),
                        np.asarray(cols_by_ch[ch], dtype=np.int32),
                    ),
                ),
                shape=(n, n),
                dtype=np.float64,
            )
            csr.sum_duplicates()
        else:
            csr = sp.csr_matrix((n, n), dtype=np.float64)
        csr_by_channel[ch] = csr

    sorted_assertions = sorted(
        assertions or [],
        key=lambda a: (a.assertion_id, a.subject_entity_id, a.predicate),
    )
    return GraphProjection(
        nodes=dict(sorted(nodes.items())),
        edges=filtered_edges,
        rx_graph=rx_graph,
        csr_by_channel=csr_by_channel,
        node_to_idx=node_to_idx,
        idx_to_node=idx_to_node,
        t_v=tv,
        t_k=tk,
        branch_id=branch_id,
        assertions=sorted_assertions,
    )


@runtime_checkable
class GraphRepository(Protocol):
    """Protocol for bitemporal ontology & multi-channel causal graph storage."""

    def upsert_entity(self, entity: CanonicalEntity) -> None: ...

    def upsert_assertion(self, assertion: TemporalAssertion) -> None: ...

    def upsert_edge(self, edge: TypedCausalEdge) -> None: ...

    def create_branch(
        self,
        branch_id: str,
        name: str,
        *,
        base_t_v: datetime,
        base_t_k: datetime,
        description: str = "",
        shocks: dict[str, float] | None = None,
    ) -> None: ...

    def project_graph(
        self,
        t_v: datetime,
        t_k: datetime,
        *,
        branch_id: str | None = None,
        channels: Collection[CausalChannel] | None = None,
    ) -> GraphProjection: ...


class InMemoryGraphRepository:
    """Fast deterministic append-only in-memory bitemporal graph repository."""

    def __init__(self) -> None:
        self._seq: int = 0
        self._entities: list[tuple[int, CanonicalEntity]] = []
        self._assertions: list[tuple[int, TemporalAssertion]] = []
        self._edges: list[tuple[int, TypedCausalEdge]] = []
        self._branches: dict[str, dict[str, Any]] = {}

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def upsert_entity(self, entity: CanonicalEntity) -> None:
        self._entities.append((self._next_seq(), entity))

    def upsert_assertion(self, assertion: TemporalAssertion) -> None:
        self._assertions.append((self._next_seq(), assertion))

    def upsert_edge(self, edge: TypedCausalEdge) -> None:
        self._edges.append((self._next_seq(), edge))

    def create_branch(
        self,
        branch_id: str,
        name: str,
        *,
        base_t_v: datetime,
        base_t_k: datetime,
        description: str = "",
        shocks: dict[str, float] | None = None,
    ) -> None:
        if not branch_id.strip():
            raise ValueError("branch_id must be non-empty")
        bv = _norm_utc(base_t_v, "base_t_v")
        bk = _norm_utc(base_t_k, "base_t_k")
        if branch_id in self._branches:
            return
        self._branches[branch_id] = {
            "branch_id": branch_id,
            "name": name,
            "description": description,
            "base_t_v": bv,
            "base_t_k": bk,
            "shocks": dict(shocks or {}),
            "created_at": datetime.now(UTC),
        }

    def list_branches(self) -> list[dict[str, Any]]:
        return list(self._branches.values())

    def project_graph(
        self,
        t_v: datetime,
        t_k: datetime,
        *,
        branch_id: str | None = None,
        channels: Collection[CausalChannel] | None = None,
    ) -> GraphProjection:
        tv = _norm_utc(t_v, "t_v")
        tk = _norm_utc(t_k, "t_k")

        # 1. Entities: select latest (ingested_at, version_seq) with ingested_at <= tk,
        #    THEN drop retracted rows, THEN filter valid_from <= tv < valid_to.
        latest_entities: dict[str, tuple[datetime, int, CanonicalEntity]] = {}
        for seq, ent in self._entities:
            if ent.ingested_at > tk:
                continue
            key = (ent.ingested_at, seq)
            prev = latest_entities.get(ent.entity_id)
            if prev is None or key > (prev[0], prev[1]):
                latest_entities[ent.entity_id] = (ent.ingested_at, seq, ent)

        active_nodes: dict[str, CanonicalEntity] = {
            eid: ent
            for eid, (_, _, ent) in latest_entities.items()
            if _is_not_retracted_at(ent.retracted_at, tk)
            and _is_valid_at(ent.valid_from, ent.valid_to, tv)
        }

        # 2. Assertions: same strict ordering.
        latest_assertions: dict[str, tuple[datetime, int, TemporalAssertion]] = {}
        for seq, asrt in self._assertions:
            if asrt.ingested_at > tk:
                continue
            key = (asrt.ingested_at, seq)
            prev_a = latest_assertions.get(asrt.assertion_id)
            if prev_a is None or key > (prev_a[0], prev_a[1]):
                latest_assertions[asrt.assertion_id] = (asrt.ingested_at, seq, asrt)

        active_assertions = [
            asrt
            for _, _, asrt in latest_assertions.values()
            if _is_not_retracted_at(asrt.retracted_at, tk)
            and _is_valid_at(asrt.valid_from, asrt.valid_to, tv)
        ]

        # 3. Edges: branch overrides live edges with same edge_id; never mutates live.
        latest_edges: dict[str, tuple[int, datetime, int, TypedCausalEdge]] = {}
        for seq, edge in self._edges:
            if edge.ingested_at > tk:
                continue
            if branch_id is None:
                if edge.branch_id is not None:
                    continue
                branch_rank = 0
            else:
                if edge.branch_id is None:
                    branch_rank = 0
                elif edge.branch_id == branch_id:
                    branch_rank = 1
                else:
                    continue
            ekey = (branch_rank, edge.ingested_at, seq)
            prev_e = latest_edges.get(edge.edge_id)
            if prev_e is None or ekey > (prev_e[0], prev_e[1], prev_e[2]):
                latest_edges[edge.edge_id] = (branch_rank, edge.ingested_at, seq, edge)

        active_edges = [
            edge
            for _, _, _, edge in latest_edges.values()
            if _is_not_retracted_at(edge.retracted_at, tk)
            and _is_valid_at(edge.valid_from, edge.valid_to, tv)
        ]

        return build_graph_projection(
            active_nodes,
            active_edges,
            t_v=tv,
            t_k=tk,
            branch_id=branch_id,
            channels=channels,
            assertions=active_assertions,
        )


class PostgresGraphRepository:
    """PostgreSQL 16 bitemporal graph repository over migration ``0013`` tables."""

    def __init__(self, dsn: str | None = None) -> None:
        self.dsn = dsn or _default_database_url()

    def _connect(self) -> psycopg.Connection[Any]:
        return psycopg.connect(self.dsn)

    def upsert_entity(self, entity: CanonicalEntity) -> None:
        hard_ids_json = json.dumps(entity.hard_ids, sort_keys=True)
        attrs_json = json.dumps(entity.attributes, sort_keys=True)
        with self._connect() as conn:
            # Idempotency guard: skip inserting an exact duplicate latest version.
            row = conn.execute(
                """
                SELECT object_type, canonical_name, hard_ids, lat, lon,
                       valid_from, valid_to, ingested_at, retracted_at,
                       provenance_artifact_id, provenance_span_hash, attributes
                FROM v4_entities
                WHERE entity_id = %s
                ORDER BY ingested_at DESC, version_seq DESC
                LIMIT 1
                """,
                (entity.entity_id,),
            ).fetchone()
            if row is not None and (
                row[0] == entity.object_type.value
                and row[1] == entity.canonical_name
                and dict(row[2] or {}) == entity.hard_ids
                and row[3] == entity.lat
                and row[4] == entity.lon
                and row[5] == entity.valid_from
                and row[6] == entity.valid_to
                and row[7] == entity.ingested_at
                and row[8] == entity.retracted_at
                and str(row[9]).strip() == entity.provenance_artifact_id
                and row[10] == entity.provenance_span_hash
                and dict(row[11] or {}) == entity.attributes
            ):
                return
            conn.execute(
                """
                INSERT INTO v4_entities (
                    entity_id, object_type, canonical_name, hard_ids,
                    lat, lon, h3_res3, h3_res4, h3_res5, h3_res6, h3_res7,
                    geo_precision, valid_from, valid_to, ingested_at, retracted_at,
                    provenance_artifact_id, provenance_span_hash, attributes
                ) VALUES (
                    %s, %s, %s, %s::jsonb,
                    %s, %s, %s, %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s, %s::jsonb
                )
                """,
                (
                    entity.entity_id,
                    entity.object_type.value,
                    entity.canonical_name,
                    hard_ids_json,
                    entity.lat,
                    entity.lon,
                    entity.h3_res3,
                    entity.h3_res4,
                    entity.h3_res5,
                    entity.h3_res6,
                    entity.h3_res7,
                    entity.geo_precision,
                    entity.valid_from,
                    entity.valid_to,
                    entity.ingested_at,
                    entity.retracted_at,
                    entity.provenance_artifact_id,
                    entity.provenance_span_hash,
                    attrs_json,
                ),
            )
            conn.commit()

    def upsert_assertion(self, assertion: TemporalAssertion) -> None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT subject_entity_id, predicate, object_value, object_entity_id,
                       confidence, valid_from, valid_to, ingested_at, retracted_at,
                       artifact_id, provenance_span_hash, verbatim_quote, backfill_mode
                FROM v4_assertions
                WHERE assertion_id = %s
                ORDER BY ingested_at DESC, version_seq DESC
                LIMIT 1
                """,
                (assertion.assertion_id,),
            ).fetchone()
            if row is not None and (
                row[0] == assertion.subject_entity_id
                and row[1] == assertion.predicate
                and row[2] == assertion.object_value
                and row[3] == assertion.object_entity_id
                and float(row[4]) == assertion.confidence
                and row[5] == assertion.valid_from
                and row[6] == assertion.valid_to
                and row[7] == assertion.ingested_at
                and row[8] == assertion.retracted_at
                and str(row[9]).strip() == assertion.artifact_id
                and row[10] == assertion.provenance_span_hash
                and row[11] == assertion.verbatim_quote
                and row[12] == assertion.backfill_mode.value
            ):
                return
            conn.execute(
                """
                INSERT INTO v4_assertions (
                    assertion_id, subject_entity_id, predicate,
                    object_value, object_entity_id, confidence,
                    valid_from, valid_to, ingested_at, retracted_at,
                    artifact_id, provenance_span_hash, verbatim_quote,
                    h3_res3, h3_res4, h3_res5, h3_res6, h3_res7, backfill_mode
                ) VALUES (
                    %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    assertion.assertion_id,
                    assertion.subject_entity_id,
                    assertion.predicate,
                    assertion.object_value,
                    assertion.object_entity_id,
                    assertion.confidence,
                    assertion.valid_from,
                    assertion.valid_to,
                    assertion.ingested_at,
                    assertion.retracted_at,
                    assertion.artifact_id,
                    assertion.provenance_span_hash,
                    assertion.verbatim_quote,
                    assertion.h3_res3,
                    assertion.h3_res4,
                    assertion.h3_res5,
                    assertion.h3_res6,
                    assertion.h3_res7,
                    assertion.backfill_mode.value,
                ),
            )
            conn.commit()

    def upsert_edge(self, edge: TypedCausalEdge) -> None:
        with self._connect() as conn:
            row = conn.execute(
                """
                SELECT src_entity_id, dst_entity_id, channel, weight,
                       slack_buffer_b, substitutability_sigma, half_life_hours,
                       branch_id, valid_from, valid_to, ingested_at, retracted_at,
                       artifact_id, provenance_span_hash
                FROM v4_causal_edges
                WHERE edge_id = %s
                  AND branch_id IS NOT DISTINCT FROM %s
                ORDER BY ingested_at DESC, version_seq DESC
                LIMIT 1
                """,
                (edge.edge_id, edge.branch_id),
            ).fetchone()
            if row is not None and (
                row[0] == edge.src_entity_id
                and row[1] == edge.dst_entity_id
                and row[2] == edge.channel.value
                and float(row[3]) == edge.weight
                and float(row[4]) == edge.slack_buffer_B
                and float(row[5]) == edge.substitutability_sigma
                and float(row[6]) == edge.half_life_hours
                and row[7] == edge.branch_id
                and row[8] == edge.valid_from
                and row[9] == edge.valid_to
                and row[10] == edge.ingested_at
                and row[11] == edge.retracted_at
                and str(row[12]).strip() == edge.artifact_id
                and row[13] == edge.provenance_span_hash
            ):
                return
            conn.execute(
                """
                INSERT INTO v4_causal_edges (
                    edge_id, src_entity_id, dst_entity_id, channel, weight,
                    slack_buffer_b, substitutability_sigma, half_life_hours,
                    branch_id, valid_from, valid_to, ingested_at, retracted_at,
                    artifact_id, provenance_span_hash
                ) VALUES (
                    %s, %s, %s, %s, %s,
                    %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s
                )
                """,
                (
                    edge.edge_id,
                    edge.src_entity_id,
                    edge.dst_entity_id,
                    edge.channel.value,
                    edge.weight,
                    edge.slack_buffer_B,
                    edge.substitutability_sigma,
                    edge.half_life_hours,
                    edge.branch_id,
                    edge.valid_from,
                    edge.valid_to,
                    edge.ingested_at,
                    edge.retracted_at,
                    edge.artifact_id,
                    edge.provenance_span_hash,
                ),
            )
            conn.commit()

    def create_branch(
        self,
        branch_id: str,
        name: str,
        *,
        base_t_v: datetime,
        base_t_k: datetime,
        description: str = "",
        shocks: dict[str, float] | None = None,
    ) -> None:
        if not branch_id.strip():
            raise ValueError("branch_id must be non-empty")
        bv = _norm_utc(base_t_v, "base_t_v")
        bk = _norm_utc(base_t_k, "base_t_k")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO v4_scenario_branches (
                    branch_id, name, description, base_t_v, base_t_k, shocks_json
                ) VALUES (%s, %s, %s, %s, %s, %s::jsonb)
                ON CONFLICT (branch_id) DO NOTHING
                """,
                (
                    branch_id,
                    name,
                    description,
                    bv,
                    bk,
                    json.dumps(shocks or {}, sort_keys=True),
                ),
            )
            conn.commit()

    def list_branches(self) -> list[dict[str, Any]]:
        with self._connect() as conn:
            rows = conn.execute(
                """
                SELECT branch_id, name, description, base_t_v, base_t_k, shocks_json, created_at
                FROM v4_scenario_branches
                ORDER BY created_at DESC
                """
            ).fetchall()
        return [
            {
                "branch_id": r[0],
                "name": r[1],
                "description": r[2],
                "base_t_v": r[3],
                "base_t_k": r[4],
                "shocks": dict(r[5] or {}),
                "created_at": r[6],
            }
            for r in rows
        ]

    def project_graph(
        self,
        t_v: datetime,
        t_k: datetime,
        *,
        branch_id: str | None = None,
        channels: Collection[CausalChannel] | None = None,
    ) -> GraphProjection:
        tv = _norm_utc(t_v, "t_v")
        tk = _norm_utc(t_k, "t_k")
        ch_filter = [c.value for c in channels] if channels is not None else None

        with self._connect() as conn:
            entity_rows = conn.execute(
                """
                SELECT entity_id, object_type, canonical_name, hard_ids,
                       lat, lon, h3_res3, h3_res4, h3_res5, h3_res6, h3_res7,
                       geo_precision, valid_from, valid_to, ingested_at, retracted_at,
                       provenance_artifact_id, provenance_span_hash, attributes
                FROM (
                    SELECT DISTINCT ON (entity_id)
                           entity_id, object_type, canonical_name, hard_ids,
                           lat, lon, h3_res3, h3_res4, h3_res5, h3_res6, h3_res7,
                           geo_precision, valid_from, valid_to, ingested_at, retracted_at,
                           provenance_artifact_id, provenance_span_hash, attributes
                    FROM v4_entities
                    WHERE ingested_at <= %s
                    ORDER BY entity_id, ingested_at DESC, version_seq DESC
                ) latest
                WHERE (retracted_at IS NULL OR %s < retracted_at)
                  AND valid_from <= %s
                  AND (valid_to IS NULL OR %s < valid_to)
                """,
                (tk, tk, tv, tv),
            ).fetchall()

            assertion_rows = conn.execute(
                """
                SELECT assertion_id, subject_entity_id, predicate,
                       object_value, object_entity_id, confidence,
                       valid_from, valid_to, ingested_at, retracted_at,
                       artifact_id, provenance_span_hash, verbatim_quote,
                       h3_res3, h3_res4, h3_res5, h3_res6, h3_res7, backfill_mode
                FROM (
                    SELECT DISTINCT ON (assertion_id)
                           assertion_id, subject_entity_id, predicate,
                           object_value, object_entity_id, confidence,
                           valid_from, valid_to, ingested_at, retracted_at,
                           artifact_id, provenance_span_hash, verbatim_quote,
                           h3_res3, h3_res4, h3_res5, h3_res6, h3_res7, backfill_mode
                    FROM v4_assertions
                    WHERE ingested_at <= %s
                    ORDER BY assertion_id, ingested_at DESC, version_seq DESC
                ) latest
                WHERE (retracted_at IS NULL OR %s < retracted_at)
                  AND valid_from <= %s
                  AND (valid_to IS NULL OR %s < valid_to)
                """,
                (tk, tk, tv, tv),
            ).fetchall()

            if branch_id is None:
                edge_sql = """
                    SELECT edge_id, src_entity_id, dst_entity_id, channel, weight,
                           slack_buffer_b, substitutability_sigma, half_life_hours,
                           branch_id, valid_from, valid_to, ingested_at, retracted_at,
                           artifact_id, provenance_span_hash
                    FROM (
                        SELECT DISTINCT ON (edge_id)
                               edge_id, src_entity_id, dst_entity_id, channel, weight,
                               slack_buffer_b, substitutability_sigma, half_life_hours,
                               branch_id, valid_from, valid_to, ingested_at, retracted_at,
                               artifact_id, provenance_span_hash
                        FROM v4_causal_edges
                        WHERE branch_id IS NULL
                          AND ingested_at <= %s
                        ORDER BY edge_id, ingested_at DESC, version_seq DESC
                    ) latest
                    WHERE (retracted_at IS NULL OR %s < retracted_at)
                      AND valid_from <= %s
                      AND (valid_to IS NULL OR %s < valid_to)
                """
                edge_params: tuple[Any, ...] = (tk, tk, tv, tv)
            else:
                edge_sql = """
                    SELECT edge_id, src_entity_id, dst_entity_id, channel, weight,
                           slack_buffer_b, substitutability_sigma, half_life_hours,
                           branch_id, valid_from, valid_to, ingested_at, retracted_at,
                           artifact_id, provenance_span_hash
                    FROM (
                        SELECT DISTINCT ON (edge_id)
                               edge_id, src_entity_id, dst_entity_id, channel, weight,
                               slack_buffer_b, substitutability_sigma, half_life_hours,
                               branch_id, valid_from, valid_to, ingested_at, retracted_at,
                               artifact_id, provenance_span_hash
                        FROM v4_causal_edges
                        WHERE (branch_id IS NULL OR branch_id = %s)
                          AND ingested_at <= %s
                        ORDER BY
                            edge_id,
                            (branch_id IS NOT NULL) DESC,
                            ingested_at DESC,
                            version_seq DESC
                    ) latest
                    WHERE (retracted_at IS NULL OR %s < retracted_at)
                      AND valid_from <= %s
                      AND (valid_to IS NULL OR %s < valid_to)
                """
                edge_params = (branch_id, tk, tk, tv, tv)

            if ch_filter is not None:
                edge_sql += " AND channel = ANY(%s)"
                edge_params = (*edge_params, ch_filter)

            edge_rows = conn.execute(edge_sql, edge_params).fetchall()

        nodes: dict[str, CanonicalEntity] = {}
        for r in entity_rows:
            ent = CanonicalEntity(
                entity_id=str(r[0]),
                object_type=ObjectType(str(r[1])),
                canonical_name=str(r[2]),
                hard_ids=dict(r[3] or {}),
                lat=float(r[4]) if r[4] is not None else None,
                lon=float(r[5]) if r[5] is not None else None,
                h3_res3=int(r[6]) if r[6] is not None else None,
                h3_res4=int(r[7]) if r[7] is not None else None,
                h3_res5=int(r[8]) if r[8] is not None else None,
                h3_res6=int(r[9]) if r[9] is not None else None,
                h3_res7=int(r[10]) if r[10] is not None else None,
                geo_precision=str(r[11]),
                valid_from=r[12],
                valid_to=r[13],
                ingested_at=r[14],
                retracted_at=r[15],
                provenance_artifact_id=str(r[16]).strip(),
                provenance_span_hash=str(r[17]),
                attributes=dict(r[18] or {}),
            )
            nodes[ent.entity_id] = ent

        assertions = [
            TemporalAssertion(
                assertion_id=str(r[0]),
                subject_entity_id=str(r[1]),
                predicate=str(r[2]),
                object_value=str(r[3]) if r[3] is not None else None,
                object_entity_id=str(r[4]) if r[4] is not None else None,
                confidence=float(r[5]),
                valid_from=r[6],
                valid_to=r[7],
                ingested_at=r[8],
                retracted_at=r[9],
                artifact_id=str(r[10]).strip(),
                provenance_span_hash=str(r[11]),
                verbatim_quote=str(r[12]),
                h3_res3=int(r[13]) if r[13] is not None else None,
                h3_res4=int(r[14]) if r[14] is not None else None,
                h3_res5=int(r[15]) if r[15] is not None else None,
                h3_res6=int(r[16]) if r[16] is not None else None,
                h3_res7=int(r[17]) if r[17] is not None else None,
                backfill_mode=BackfillMode(str(r[18])),
            )
            for r in assertion_rows
        ]

        edges = [
            TypedCausalEdge(
                edge_id=str(r[0]),
                src_entity_id=str(r[1]),
                dst_entity_id=str(r[2]),
                channel=CausalChannel(str(r[3])),
                weight=float(r[4]),
                slack_buffer_B=float(r[5]),
                substitutability_sigma=float(r[6]),
                half_life_hours=float(r[7]),
                branch_id=str(r[8]) if r[8] is not None else None,
                valid_from=r[9],
                valid_to=r[10],
                ingested_at=r[11],
                retracted_at=r[12],
                artifact_id=str(r[13]).strip(),
                provenance_span_hash=str(r[14]),
            )
            for r in edge_rows
        ]

        return build_graph_projection(
            nodes,
            edges,
            t_v=tv,
            t_k=tk,
            branch_id=branch_id,
            channels=channels,
            assertions=assertions,
        )
