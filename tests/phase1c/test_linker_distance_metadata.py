"""Phase 1C tests: verify event_entity_links records exact haversine_m evidence."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg.types.range import TimestamptzRange

from collectors.core.ingest import (
    ensure_aoi_tx,
    ensure_source_tx,
    upsert_entity_with_identifiers_tx,
)
from contracts.core import load_aoi_configs
from pipeline.linker import link_event_to_infra_and_cooccurrences
from pipeline.spatial import compute_h3_cells, haversine_m

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
TEST_DSN = os.environ.get("NETON_TEST_DSN", DEFAULT_DSN)

pytestmark = pytest.mark.postgres


@pytest.fixture
def pg_tx() -> Iterator[psycopg.Connection[Any]]:
    try:
        conn = psycopg.connect(TEST_DSN, autocommit=False, connect_timeout=3)
    except Exception as exc:
        pytest.skip(f"PostgreSQL unreachable ({exc})")
    try:
        with conn.transaction(force_rollback=True):
            yield conn
    finally:
        conn.close()


def test_event_entity_link_records_exact_haversine_m(pg_tx: psycopg.Connection[Any]) -> None:
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    tag = uuid4().hex[:8]
    src = f"dist_{tag}"
    ensure_source_tx(pg_tx, source_id=src, display_name=src, domain="earth_sensor")
    ensure_aoi_tx(pg_tx, aoi)
    art = hashlib.sha256(f"d-{tag}".encode()).hexdigest()
    t0 = datetime(2026, 12, 27, 10, 0, tzinfo=UTC)
    pg_tx.execute(
        """
        INSERT INTO artifacts (
            artifact_id, source_id, uri, storage_relpath, compression, content_type,
            raw_size_bytes, stored_size_bytes, stored_sha256, fetched_at
        ) VALUES (%s, %s, 'https://example.invalid', %s, 'zstd', 'application/json', 1, 1, %s, %s)
        """,
        (art, src, f"{art[:2]}/{art[2:4]}/{art}.zst", art, t0),
    )

    ent_lat, ent_lon = 36.1275, -5.4397
    ev_lat, ev_lon = 36.1500, -5.4500
    expected_m = round(haversine_m(ev_lat, ev_lon, ent_lat, ent_lon), 1)
    cells = compute_h3_cells(ev_lat, ev_lon)

    ent_id, _ = upsert_entity_with_identifiers_tx(
        pg_tx,
        entity_type="port",
        canonical_name=f"Port-{tag}",
        aoi_id=aoi.aoi_id,
        lat=ent_lat,
        lon=ent_lon,
        geo_precision="point",
        source_artifact_id=art,
        attributes={},
        identifiers=[("CUSTOM", f"distport:{tag}")],
    )
    ev_row = pg_tx.execute(
        """
        INSERT INTO events (
            logical_key, revision_no, record_kind, source_id, source_record_id, aoi_id,
            event_type, event_time, valid_range, ingested_at,
            lat, lon, geo_precision, h3_r3, h3_r4, h3_r5, h3_r6, h3_r7,
            artifact_id, provenance_locator
        ) VALUES (
            %s, 1, 'assert', %s, %s, %s, 'earthquake', %s, %s, %s,
            %s, %s, 'point', %s, %s, %s, %s, %s, %s, '{"p":"$"}'
        ) RETURNING id
        """,
        (
            f"ev_d_{tag}",
            src,
            f"ev_d_{tag}",
            aoi.aoi_id,
            t0,
            TimestamptzRange(t0, t0 + timedelta(hours=1), "[)"),
            t0,
            ev_lat,
            ev_lon,
            cells.h3_r3,
            cells.h3_r4,
            cells.h3_r5,
            cells.h3_r6,
            cells.h3_r7,
            art,
        ),
    ).fetchone()
    assert ev_row is not None
    link_event_to_infra_and_cooccurrences(pg_tx, UUID(str(ev_row[0])), as_of_tk=t0)

    row = pg_tx.execute(
        """
        SELECT evidence->>'haversine_m', score
        FROM event_entity_links
        WHERE event_id = %s AND entity_id = %s
        """,
        (ev_row[0], ent_id),
    ).fetchone()
    assert row is not None
    assert float(row[0]) == pytest.approx(expected_m, abs=0.2)
    assert 0.1 <= float(row[1]) <= 1.0
