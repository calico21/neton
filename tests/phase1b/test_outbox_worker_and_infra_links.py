"""Phase 1B tests: SKIP LOCKED worker, grid_disk infra links, country block, and DLQ."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import h3
import psycopg
import pytest
from psycopg.types.json import Jsonb
from psycopg.types.range import TimestamptzRange

from collectors.core.ingest import (
    ensure_aoi_tx,
    ensure_source_tx,
    upsert_entity_with_identifiers_tx,
)
from contracts.core import load_aoi_configs
from pipeline.linker import link_event_to_infra_and_cooccurrences
from pipeline.spatial import compute_h3_cells
from pipeline.worker import run_worker_once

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


def test_infra_link_grid_disk_and_country_centroid_blocked(
    pg_tx: psycopg.Connection[Any],
) -> None:
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    tag = uuid4().hex[:8]
    src = f"lnk_{tag}"
    ensure_source_tx(pg_tx, source_id=src, display_name=src, domain="event_stream")
    ensure_aoi_tx(pg_tx, aoi)

    art = hashlib.sha256(f"art-{tag}".encode()).hexdigest()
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

    # Place port entity inside cell C, and landmark event just across border in neighbor cell C'.
    port_lat, port_lon = 36.1275, -5.4397
    port_cell = compute_h3_cells(port_lat, port_lon).h3_r5
    v0_lat, v0_lon = h3.cell_to_boundary(h3.int_to_str(port_cell))[0]
    c_lat, c_lon = h3.cell_to_latlng(h3.int_to_str(port_cell))
    ev_lat = v0_lat + (v0_lat - c_lat) * 0.05
    ev_lon = v0_lon + (v0_lon - c_lon) * 0.05
    ev_cells = compute_h3_cells(ev_lat, ev_lon)
    assert ev_cells.h3_r5 != port_cell

    ent_id, _ = upsert_entity_with_identifiers_tx(
        pg_tx,
        entity_type="port",
        canonical_name=f"TestPort-{tag}",
        aoi_id=aoi.aoi_id,
        lat=port_lat,
        lon=port_lon,
        geo_precision="point",
        source_artifact_id=art,
        attributes={},
        identifiers=[("CUSTOM", f"port:{tag}")],
    )

    # 1. admin2/city event across hex border MUST create infrastructure_exposure link.
    ev_local = pg_tx.execute(
        """
        INSERT INTO events (
            logical_key, revision_no, record_kind, source_id, source_record_id, aoi_id,
            event_type, event_time, valid_range, ingested_at,
            lat, lon, geo_precision, h3_r3, h3_r4, h3_r5, h3_r6, h3_r7,
            artifact_id, provenance_locator
        ) VALUES (
            %s, 1, 'assert', %s, %s, %s, 'news_incident', %s, %s, %s,
            %s, %s, 'admin2', %s, %s, %s, %s, %s, %s, '{"row":1}'
        ) RETURNING id
        """,
        (
            f"ev_loc_{tag}",
            src,
            f"ev_loc_{tag}",
            aoi.aoi_id,
            t0,
            TimestamptzRange(t0, t0 + timedelta(days=1), "[)"),
            t0,
            ev_lat,
            ev_lon,
            ev_cells.h3_r3,
            ev_cells.h3_r4,
            ev_cells.h3_r5,
            ev_cells.h3_r6,
            ev_cells.h3_r7,
            art,
        ),
    ).fetchone()
    assert ev_local is not None
    res_local = link_event_to_infra_and_cooccurrences(pg_tx, UUID(str(ev_local[0])), as_of_tk=t0)
    assert res_local.infra_links_created >= 1
    found = pg_tx.execute(
        """
        SELECT 1 FROM neton_event_entity_links_at(%s, %s, %s)
        WHERE event_id = %s AND entity_id = %s AND relation_type = 'infrastructure_exposure'
        """,
        (t0, t0, aoi.aoi_id, ev_local[0], ent_id),
    ).fetchone()
    assert found is not None

    # 2. country-level event MUST produce ZERO facility links.
    ev_country = pg_tx.execute(
        """
        INSERT INTO events (
            logical_key, revision_no, record_kind, source_id, source_record_id, aoi_id,
            event_type, event_time, valid_range, ingested_at,
            lat, lon, geo_precision, h3_r3, h3_r4, h3_r5, h3_r6, h3_r7,
            artifact_id, provenance_locator
        ) VALUES (
            %s, 1, 'assert', %s, %s, %s, 'news_incident', %s, %s, %s,
            %s, %s, 'country', %s, %s, %s, %s, %s, %s, '{"row":2}'
        ) RETURNING id
        """,
        (
            f"ev_cty_{tag}",
            src,
            f"ev_cty_{tag}",
            aoi.aoi_id,
            t0,
            TimestamptzRange(t0, t0 + timedelta(days=1), "[)"),
            t0,
            port_lat,
            port_lon,
            compute_h3_cells(port_lat, port_lon).h3_r3,
            compute_h3_cells(port_lat, port_lon).h3_r4,
            port_cell,
            compute_h3_cells(port_lat, port_lon).h3_r6,
            compute_h3_cells(port_lat, port_lon).h3_r7,
            art,
        ),
    ).fetchone()
    assert ev_country is not None
    res_cty = link_event_to_infra_and_cooccurrences(pg_tx, UUID(str(ev_country[0])), as_of_tk=t0)
    assert res_cty.infra_links_created == 0


def test_poison_job_dead_letters_after_max_attempts() -> None:
    tag = uuid4().hex[:8]
    jtype = f"poison_test_{tag}"
    idem = f"{jtype}:1"
    try:
        with psycopg.connect(TEST_DSN, autocommit=True, connect_timeout=3) as conn:
            conn.execute(
                """
                INSERT INTO outbox_jobs (job_type, idempotency_key, payload, max_attempts)
                VALUES (%s, %s, %s, 2)
                """,
                (jtype, idem, Jsonb({"bad": True})),
            )

            def _boom(_c: psycopg.Connection[Any], _jt: str, _p: dict[str, Any]) -> dict[str, int]:
                raise RuntimeError("simulated poison failure")

            # Attempt 1 -> retried
            s1 = run_worker_once(conn, worker_id="w_p1", job_types=(jtype,), handler=_boom)
            assert s1.retried == 1 and s1.dead_lettered == 0

            # Force immediate availability for Attempt 2 -> dead-lettered into dlq_events
            conn.execute(
                "UPDATE outbox_jobs SET available_at = clock_timestamp() - interval '1 second' "
                "WHERE idempotency_key = %s",
                (idem,),
            )
            s2 = run_worker_once(conn, worker_id="w_p1", job_types=(jtype,), handler=_boom)
            assert s2.dead_lettered == 1

            status = conn.execute(
                "SELECT status, attempts FROM outbox_jobs WHERE idempotency_key = %s", (idem,)
            ).fetchone()
            assert status == ("dead", 2)
            dlq = conn.execute(
                "SELECT error_class FROM dlq_events WHERE raw_snippet = %s", (idem,)
            ).fetchone()
            assert dlq == ("RuntimeError",)
    finally:
        with psycopg.connect(TEST_DSN, autocommit=True) as admin:
            admin.execute("DELETE FROM dlq_events WHERE raw_snippet = %s", (idem,))
            admin.execute("DELETE FROM outbox_jobs WHERE idempotency_key = %s", (idem,))
