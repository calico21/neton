"""Phase 1C tests: OpenSky parser, idempotency, malformed vectors, and squawk promotion."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest

from collectors.opensky import ingest_opensky_payload
from contracts.core import load_aoi_configs
from db.migrate import apply_migrations
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.track_events import promote_opensky_squawk_anomalies

REPO_ROOT = Path(__file__).resolve().parents[2]
FIXTURE = REPO_ROOT / "tests" / "fixtures" / "opensky_gibraltar.json"
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
TEST_DSN = os.environ.get("NETON_TEST_DSN", DEFAULT_DSN)

pytestmark = pytest.mark.postgres


@pytest.fixture
def pg_tx() -> Iterator[psycopg.Connection[Any]]:
    schema = f"test_osky_{uuid4().hex[:8]}"
    try:
        conn = psycopg.connect(TEST_DSN, autocommit=False, connect_timeout=3)
    except Exception as exc:
        pytest.skip(f"PostgreSQL unreachable ({exc})")
    try:
        apply_migrations(conn, REPO_ROOT / "db" / "migrations", schema=schema)
        with conn.transaction(force_rollback=True):
            yield conn
    finally:
        conn.rollback()
        conn.close()
        with psycopg.connect(TEST_DSN, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')


def test_opensky_parse_idempotency_and_squawk_promotion(
    pg_tx: psycopg.Connection[Any], tmp_path: Path
) -> None:
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    bronze = BronzeStore(tmp_path / "bronze")
    silver = SilverStore(tmp_path / "silver")
    raw = FIXTURE.read_bytes()
    t0 = datetime(2026, 12, 27, 9, 5, tzinfo=UTC)

    s1 = ingest_opensky_payload(
        raw_bytes=raw,
        uri="https://opensky-network.org/api/states/all",
        fetched_at=t0,
        ingested_at=t0,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=pg_tx,
        fetch_headers={"x-rate-limit-remaining": "398"},
        http_status=200,
    )
    assert s1.total_states == 3
    assert s1.valid_rows == 2
    assert s1.malformed_states == 1
    assert s1.rate_limit_remaining == "398"

    # Second identical ingest creates zero duplicates.
    s2 = ingest_opensky_payload(
        raw_bytes=raw,
        uri="https://opensky-network.org/api/states/all",
        fetched_at=t0 + timedelta(seconds=30),
        ingested_at=t0 + timedelta(seconds=30),
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=pg_tx,
    )
    assert s2.artifact_deduplicated is True
    assert s2.partition_deduplicated is True

    # Promote squawk 7700 -> idempotent PG16 adsb_anomaly event linked to Bronze artifact.
    promoted_1 = promote_opensky_squawk_anomalies(pg_tx, silver, aoi_id=aoi.aoi_id, as_of_tk=t0)
    promoted_2 = promote_opensky_squawk_anomalies(pg_tx, silver, aoi_id=aoi.aoi_id, as_of_tk=t0)
    assert promoted_1 == 1
    assert promoted_2 == 0

    ev = pg_tx.execute(
        "SELECT event_type, artifact_id FROM events "
        "WHERE logical_key LIKE 'opensky:squawk:3462cc:7700:%'"
    ).fetchone()
    assert ev == ("adsb_anomaly", s1.artifact_id)
