"""Phase 1A tests: H3 grid_disk border matching and lake.verify tamper/missing detection."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import h3
import psycopg
import pytest

from collectors.core.ingest import ensure_source_tx, upsert_artifact_tx, write_bronze_first
from lake.bronze import BronzeStore
from lake.verify import audit_bronze
from pipeline.spatial import can_join_at_resolution, compute_h3_cells, grid_disk_ids

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
TEST_DSN = os.environ.get("NETON_TEST_DSN", DEFAULT_DSN)


def test_h3_grid_disk_matches_across_gibraltar_cell_border() -> None:
    base_lat, base_lon = 35.95, -5.60
    base_cell = compute_h3_cells(base_lat, base_lon).h3_r5
    boundary = h3.cell_to_boundary(h3.int_to_str(base_cell))
    v0_lat, v0_lon = boundary[0]
    c_lat, c_lon = h3.cell_to_latlng(h3.int_to_str(base_cell))

    # Step slightly outside the hex vertex along the radial vector to cross the border.
    out_lat = v0_lat + (v0_lat - c_lat) * 0.05
    out_lon = v0_lon + (v0_lon - c_lon) * 0.05
    neighbor_cell = compute_h3_cells(out_lat, out_lon).h3_r5

    assert neighbor_cell != base_cell, "Probe point should sit across H3 cell boundary"
    assert neighbor_cell in grid_disk_ids(base_cell, k=1)

    assert can_join_at_resolution("point", "point", 7) is True
    assert can_join_at_resolution("point", "country", 7) is False
    assert can_join_at_resolution("point", "centroid_fallback", 6) is False
    assert can_join_at_resolution("point", "country", 3) is True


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


@pytest.mark.postgres
def test_lake_verify_detects_missing_and_corrupt_blob(
    pg_tx: psycopg.Connection[Any], tmp_path: Path
) -> None:
    bronze = BronzeStore(tmp_path / "bronze")
    t0 = datetime(2026, 6, 1, 16, 0, tzinfo=UTC)
    ref, _ = write_bronze_first(
        bronze,
        b"verify-me-neton-bronze-payload",
        source_id="verify_test_src",
        uri="https://example.invalid/verify",
        content_type="text/plain",
        fetched_at=t0,
    )
    ensure_source_tx(
        pg_tx, source_id="verify_test_src", display_name="Verify Test", domain="earth_sensor"
    )
    upsert_artifact_tx(pg_tx, ref)

    ok_report = audit_bronze(bronze, pg_tx, artifact_ids={ref.artifact_id})
    assert ok_report.verified_ok == 1
    assert not ok_report.has_integrity_failure

    blob_path = bronze.root / ref.storage_relpath
    os.chmod(blob_path, 0o644)
    original_bytes = blob_path.read_bytes()

    # Flip one byte -> corrupt detected.
    corrupted = bytearray(original_bytes)
    corrupted[-1] ^= 0xFF
    blob_path.write_bytes(bytes(corrupted))
    bad_report = audit_bronze(bronze, pg_tx, artifact_ids={ref.artifact_id})
    assert len(bad_report.corrupt_on_disk) == 1

    # Remove blob -> missing detected.
    blob_path.unlink()
    miss_report = audit_bronze(bronze, pg_tx, artifact_ids={ref.artifact_id})
    assert len(miss_report.missing_on_disk) == 1
