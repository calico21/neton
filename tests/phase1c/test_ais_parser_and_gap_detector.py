"""Phase 1C tests: AISStream JSONL + CSV importer, sentinel filter, port stop & gap detection."""

from __future__ import annotations

import os
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pytest

from collectors.ais import ingest_ais_csv, ingest_aisstream_jsonl
from contracts.core import load_aoi_configs
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.track_events import detect_and_promote_ais_port_and_gaps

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


def test_aisstream_jsonl_sentinel_filter_port_and_gap(
    pg_tx: psycopg.Connection[Any], tmp_path: Path
) -> None:
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    bronze = BronzeStore(tmp_path / "bronze")
    silver = SilverStore(tmp_path / "silver")
    t0 = datetime(2026, 12, 27, 9, 35, tzinfo=UTC)

    raw = (FIXTURES / "aisstream_gibraltar.jsonl").read_bytes()
    st = ingest_aisstream_jsonl(
        raw_bytes=raw,
        uri="wss://stream.aisstream.io/v0/stream",
        fetched_at=t0,
        ingested_at=t0,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=pg_tx,
    )
    assert st.position_rows == 2  # lat=91 sentinel dropped
    assert st.static_rows == 1
    assert st.dropped_invalid == 2  # 1 sentinel coord + 1 malformed json line
    assert st.dlq_recorded == 1

    port_ev, gap_ev = detect_and_promote_ais_port_and_gaps(
        pg_tx, silver, aoi_id=aoi.aoi_id, as_of_tk=t0, gap_threshold_min=45
    )
    assert port_ev >= 1  # MMSI 224001001 SOG=0.2 near Port of Algeciras
    assert gap_ev == 1  # 90-minute gap between 08:00 and 09:30


def test_ais_csv_archive_importer(pg_tx: psycopg.Connection[Any], tmp_path: Path) -> None:
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    bronze = BronzeStore(tmp_path / "bronze")
    silver = SilverStore(tmp_path / "silver")
    t0 = datetime(2026, 12, 27, 9, 40, tzinfo=UTC)

    st = ingest_ais_csv(
        csv_path=FIXTURES / "ais_archive_gibraltar.csv",
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=pg_tx,
        ingested_at=t0,
    )
    assert st.position_rows == 1
    assert st.dropped_invalid == 1  # sentinel 91/181 dropped
    rows = silver.query_at(pg_tx, dataset="ais_positions", t_k=t0, aoi_id=aoi.aoi_id)
    assert len(rows) == 1 and rows[0]["mmsi"] == "242001002"
