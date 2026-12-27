"""Phase 1A tests: malformed upstream payloads go to Bronze + dlq_events, never corrupted events."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest

from collectors.firms import ingest_firms_csv
from collectors.usgs import ingest_usgs_payload
from contracts.core import load_aoi_configs
from lake.bronze import BronzeStore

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


def test_malformed_usgs_and_firms_route_to_dlq(
    pg_tx: psycopg.Connection[Any], tmp_path: Path
) -> None:
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    bronze = BronzeStore(tmp_path / "bronze")
    t0 = datetime(2026, 6, 1, 15, 0, tzinfo=UTC)

    bad_usgs = b'{"type":"WrongType","items":[]}'
    u_stats = ingest_usgs_payload(
        raw_bytes=bad_usgs,
        uri="https://earthquake.usgs.gov/fdsnws/event/1/query",
        fetched_at=t0,
        ingested_at=t0,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert u_stats.events_inserted == 0
    assert u_stats.dlq_recorded == 1
    assert bronze.read(u_stats.artifact_id)[0] == bad_usgs

    bad_firms = b"lat,lon,note\n36.1,-5.4,broken_schema\n"
    f_stats = ingest_firms_csv(
        raw_bytes=bad_firms,
        uri="https://firms.modaps.eosdis.nasa.gov/api/area/csv/<REDACTED>",
        product="VIIRS_SNPP_NRT",
        fetched_at=t0,
        ingested_at=t0,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert f_stats.events_inserted == 0
    assert f_stats.dlq_recorded == 1

    dlq_rows = pg_tx.execute(
        "SELECT error_class FROM dlq_events WHERE artifact_id IN (%s, %s)",
        (u_stats.artifact_id, f_stats.artifact_id),
    ).fetchall()
    classes = {r[0] for r in dlq_rows}
    assert classes == {"usgs_schema_drift", "firms_csv_schema_drift"}
