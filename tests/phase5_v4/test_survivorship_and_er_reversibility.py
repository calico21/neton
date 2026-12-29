"""Adversarial Suite 2: Survivorship-free aliases, reversible ER, and RELATED_TO ban."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from pydantic import ValidationError

from pipeline.contracts_v4 import CanonicalEntity, CausalChannel, ObjectType, TypedCausalEdge
from pipeline.graph.entity_resolution import AliasRegistry, EntityResolutionEngine
from tests.phase5_v4.fixtures.geometry import make_sha256_id


def test_alias_registry_survivorship_free_bitemporal_resolution() -> None:
    t0 = datetime(2021, 1, 1, tzinfo=UTC)
    t_rename = datetime(2023, 6, 1, tzinfo=UTC)
    t_delist = datetime(2025, 3, 1, tzinfo=UTC)
    t_ing_old = datetime(2021, 1, 2, tzinfo=UTC)
    t_ing_new = datetime(2023, 6, 2, tzinfo=UTC)

    reg = AliasRegistry()
    # Historical ticker OLDCO valid [2021-01-01, 2023-06-01), ingested 2021-01-02
    reg.register_alias(
        entity_id="ENT_ACME",
        symbol="OLDCO",
        exchange="NYSE",
        figi="BBG000ACME01",
        valid_from=t0,
        valid_to=t_rename,
        ingested_at=t_ing_old,
    )
    # Renamed ticker NEWCO valid [2023-06-01, 2025-03-01), ingested 2023-06-02
    reg.register_alias(
        entity_id="ENT_ACME",
        symbol="NEWCO",
        exchange="NYSE",
        figi="BBG000ACME01",
        valid_from=t_rename,
        valid_to=t_delist,
        ingested_at=t_ing_new,
    )
    # Reused ticker OLDCO reassigned to a completely different entity after 2024-01-01
    t_reuse = datetime(2024, 1, 1, tzinfo=UTC)
    reg.register_alias(
        entity_id="ENT_OTHER",
        symbol="OLDCO",
        exchange="NYSE",
        valid_from=t_reuse,
        valid_to=None,
        ingested_at=t_reuse + timedelta(days=1),
    )

    # At old t_v, OLDCO resolves to ENT_ACME
    assert reg.resolve_symbol_at("OLDCO", datetime(2022, 5, 1, tzinfo=UTC), t_delist) == "ENT_ACME"
    # Exactly at valid_to, half-open interval excludes ENT_ACME -> None
    assert reg.resolve_symbol_at("OLDCO", t_rename, t_delist) is None
    # After reuse, OLDCO resolves to ENT_OTHER
    assert reg.resolve_symbol_at("OLDCO", datetime(2024, 6, 1, tzinfo=UTC), t_delist) == "ENT_OTHER"
    # Future alias NEWCO hidden at t_k = t_ing_new - 1s
    assert (
        reg.resolve_symbol_at(
            "NEWCO", t_rename + timedelta(days=10), t_ing_new - timedelta(seconds=1)
        )
        is None
    )
    # Visible once t_k >= t_ing_new
    assert reg.resolve_symbol_at("NEWCO", t_rename + timedelta(days=10), t_ing_new) == "ENT_ACME"
    # Delisted ticker after valid_to returns None
    assert reg.resolve_symbol_at("NEWCO", t_delist, t_delist + timedelta(days=10)) is None


def test_entity_resolution_merge_and_reversible_split() -> None:
    t_v = datetime(2026, 12, 1, tzinfo=UTC)
    art = make_sha256_id("er-reversible")

    # Pair 1: Hard-ID match (same LEI)
    e1 = CanonicalEntity(
        entity_id="org_tsmc_a",
        object_type=ObjectType.ORGANIZATION,
        canonical_name="Taiwan Semiconductor Manufacturing",
        hard_ids={"LEI": "549300TSMC0000000001"},
        valid_from=t_v,
        ingested_at=t_v,
        provenance_artifact_id=art,
    )
    e2 = CanonicalEntity(
        entity_id="org_tsmc_b",
        object_type=ObjectType.ORGANIZATION,
        canonical_name="TSMC Ltd",
        hard_ids={"LEI": "549300TSMC0000000001"},
        valid_from=t_v,
        ingested_at=t_v,
        provenance_artifact_id=art,
    )
    # Pair 2: Fellegi-Sunter blocking match (high trigram + identical location)
    e3 = CanonicalEntity(
        entity_id="fac_fab18_a",
        object_type=ObjectType.FACILITY,
        canonical_name="TSMC Fab 18 Tainan Complex",
        lat=23.11,
        lon=120.27,
        valid_from=t_v,
        ingested_at=t_v,
        provenance_artifact_id=art,
    )
    e4 = CanonicalEntity(
        entity_id="fac_fab18_b",
        object_type=ObjectType.FACILITY,
        canonical_name="TSMC Fab 18 Tainan Complex",
        lat=23.11,
        lon=120.27,
        valid_from=t_v,
        ingested_at=t_v,
        provenance_artifact_id=art,
    )
    entities = [e1, e2, e3, e4]
    assertions_before = {e.entity_id: f"assert_{e.entity_id}" for e in entities}

    engine = EntityResolutionEngine(merge_threshold=4.0)
    links = engine.resolve(entities, merged_at=t_v)
    stages = {lnk.stage for lnk in links}
    assert "hard_id" in stages
    assert "blocking_fs" in stages

    merged_map = engine.canonical_map()
    assert merged_map["org_tsmc_a"] == merged_map["org_tsmc_b"]
    assert merged_map["fac_fab18_a"] == merged_map["fac_fab18_b"]
    assert merged_map["org_tsmc_a"] != merged_map["fac_fab18_a"]

    # Split both merged pairs -> exact prior singleton partition restored with 0 lost entities
    n_split_1 = engine.split_entity(
        "org_tsmc_b", "audit: separate legal filing", split_at=t_v + timedelta(hours=1)
    )
    n_split_2 = engine.split_entity(
        "fac_fab18_b", "audit: distinct fab phase", split_at=t_v + timedelta(hours=1)
    )
    assert n_split_1 == 1
    assert n_split_2 == 1

    restored = engine.canonical_map()
    assert restored == {
        "fac_fab18_a": "fac_fab18_a",
        "fac_fab18_b": "fac_fab18_b",
        "org_tsmc_a": "org_tsmc_a",
        "org_tsmc_b": "org_tsmc_b",
    }
    # Historical pre-split snapshot remains merged (non-destructive audit trail)
    assert engine.canonical_map(at_t_k=t_v + timedelta(minutes=30))["org_tsmc_a"] == "org_tsmc_a"
    assert engine.canonical_map(at_t_k=t_v + timedelta(minutes=30))["org_tsmc_b"] == "org_tsmc_a"
    # Zero assertions lost
    assert set(restored.keys()) == set(assertions_before.keys())


def test_typed_causal_edge_rejects_related_to_pydantic_and_postgres() -> None:
    t_v = datetime(2026, 12, 1, tzinfo=UTC)
    art = make_sha256_id("reject-related-to")

    # 1. Pydantic validation hard-rejects RELATED_TO (case-insensitive)
    for bad in ("RELATED_TO", "related_to", " Related_To "):
        with pytest.raises(ValidationError, match="RELATED_TO"):
            TypedCausalEdge(
                edge_id="e_bad",
                src_entity_id="A",
                dst_entity_id="B",
                channel=bad,  # type: ignore[arg-type]
                weight=0.5,
                valid_from=t_v,
                ingested_at=t_v,
                artifact_id=art,
            )

    # 2. All allowed CausalChannel members are accepted
    valid_edge = TypedCausalEdge(
        edge_id="e_ok",
        src_entity_id="A",
        dst_entity_id="B",
        channel=CausalChannel.SUPPLY_VOLUME,
        weight=0.5,
        valid_from=t_v,
        ingested_at=t_v,
        artifact_id=art,
    )
    assert valid_edge.channel is CausalChannel.SUPPLY_VOLUME

    # 3. PostgreSQL CHECK constraint rejects RELATED_TO inside a rolled-back transaction
    dsn = os.environ.get("NETON_TEST_DSN")
    if not dsn:
        pytest.skip("NETON_TEST_DSN not set")
    with psycopg.connect(dsn, autocommit=False) as conn:
        try:
            with conn.transaction():
                # Insert ephemeral Bronze artifact row inside rollback-only tx
                conn.execute(
                    """
                    INSERT INTO v4_bronze_artifacts (
                        artifact_id, source_id, uri, fetched_at_utc,
                        content_type, zstd_path, byte_len
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (artifact_id) DO NOTHING
                    """,
                    (
                        art,
                        "qa_test",
                        "https://example.invalid/qa",
                        t_v,
                        "text/plain",
                        "/tmp/qa.zst",
                        1,
                    ),
                )
                with pytest.raises(psycopg.errors.CheckViolation):
                    conn.execute(
                        """
                        INSERT INTO v4_causal_edges (
                            edge_id, src_entity_id, dst_entity_id, channel, weight,
                            valid_from, ingested_at, artifact_id
                        ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                        """,
                        ("qa_bad_edge", "A", "B", "RELATED_TO", 0.5, t_v, t_v, art),
                    )
        finally:
            conn.rollback()
