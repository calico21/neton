"""Phase 1A tests for collector idempotency, revisions, and non-duplicating ingests."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from collectors.firms import ingest_firms_csv
from collectors.osm_infra import ingest_overpass_payload
from collectors.usgs import ingest_usgs_payload
from contracts.core import AoiConfig, load_aoi_configs
from lake.bronze import BronzeStore

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURES = REPO_ROOT / "tests" / "fixtures"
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


def _gibraltar_aoi() -> AoiConfig:
    return next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )


def test_usgs_idempotency_and_revision_chain(
    pg_tx: psycopg.Connection[Any], tmp_path: Path
) -> None:
    aoi = _gibraltar_aoi()
    bronze = BronzeStore(tmp_path / "bronze")
    raw_v1 = (FIXTURES / "usgs_gibraltar_v1.json").read_bytes()
    raw_v2 = (FIXTURES / "usgs_gibraltar_v2.json").read_bytes()
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=10)

    s1 = ingest_usgs_payload(
        raw_bytes=raw_v1,
        uri="https://earthquake.usgs.gov/fdsnws/event/1/query",
        fetched_at=t0,
        ingested_at=t0,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert s1.events_inserted == 2
    assert s1.events_superseded == 0
    assert s1.outbox_enqueued == 2

    # Second identical ingest MUST insert zero new rows and leave ingested_at unchanged.
    s2 = ingest_usgs_payload(
        raw_bytes=raw_v1,
        uri="https://earthquake.usgs.gov/fdsnws/event/1/query",
        fetched_at=t1,
        ingested_at=t1,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert s2.artifact_deduplicated is True
    assert s2.events_inserted == 0
    assert s2.events_unchanged == 2
    assert s2.outbox_enqueued == 0

    # Revised upstream feature (same id, mag 3.4 -> 3.7) emits revision_no=2.
    s3 = ingest_usgs_payload(
        raw_bytes=raw_v2,
        uri="https://earthquake.usgs.gov/fdsnws/event/1/query",
        fetched_at=t1,
        ingested_at=t1,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert s3.events_superseded == 1

    # Replay at T0 still returns v1 (M3.4); replay at T1 returns v2 (M3.7).
    t_v = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    r0 = pg_tx.execute(
        "SELECT summary FROM neton_events_at(%s, %s, %s) WHERE logical_key = 'usgs:us_gib_0001'",
        (t_v, t0, aoi.aoi_id),
    ).fetchone()
    r1 = pg_tx.execute(
        "SELECT summary FROM neton_events_at(%s, %s, %s) WHERE logical_key = 'usgs:us_gib_0001'",
        (t_v, t1, aoi.aoi_id),
    ).fetchone()
    assert r0 is not None and "M3.4" in str(r0[0])
    assert r1 is not None and "M3.7" in str(r1[0])


def test_firms_and_overpass_idempotency(pg_tx: psycopg.Connection[Any], tmp_path: Path) -> None:
    aoi = _gibraltar_aoi()
    bronze = BronzeStore(tmp_path / "bronze")
    t0 = datetime(2026, 6, 1, 14, 0, tzinfo=UTC)

    firms_raw = (FIXTURES / "firms_gibraltar.csv").read_bytes()
    f1 = ingest_firms_csv(
        raw_bytes=firms_raw,
        uri="https://firms.modaps.eosdis.nasa.gov/api/area/csv/<REDACTED>",
        product="VIIRS_SNPP_NRT",
        fetched_at=t0,
        ingested_at=t0,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    f2 = ingest_firms_csv(
        raw_bytes=firms_raw,
        uri="https://firms.modaps.eosdis.nasa.gov/api/area/csv/<REDACTED>",
        product="VIIRS_SNPP_NRT",
        fetched_at=t0 + timedelta(minutes=5),
        ingested_at=t0 + timedelta(minutes=5),
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert f1.events_inserted == 2
    assert f2.events_inserted == 0
    assert f2.events_unchanged == 2

    osm_raw = (FIXTURES / "overpass_gibraltar.json").read_bytes()
    o1 = ingest_overpass_payload(
        raw_bytes=osm_raw,
        uri="https://overpass-api.de/api/interpreter",
        fetched_at=t0,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    o2 = ingest_overpass_payload(
        raw_bytes=osm_raw,
        uri="https://overpass-api.de/api/interpreter",
        fetched_at=t0 + timedelta(minutes=5),
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert o1.entities_upserted == 2
    assert o1.identifiers_upserted >= 1  # Live Gibraltar seed may already hold ESALG/LXGB.
    assert o2.identifiers_upserted == 0
