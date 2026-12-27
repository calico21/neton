"""Phase 1B tests: ZIP bomb/traversal guards, GDELT 2.0 61-col parsing & idempotency."""

from __future__ import annotations

import io
import os
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
import pytest

from collectors.core.archive import ZipSafetyError, safe_extract_single_zip_member
from collectors.gdelt import ingest_gdelt_zip, map_action_geo_type, normalize_source_url
from contracts.core import load_aoi_configs
from lake.bronze import BronzeStore
from pipeline.spatial import can_join_at_resolution

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
TEST_DSN = os.environ.get("NETON_TEST_DSN", DEFAULT_DSN)


def _make_gdelt_row(
    geid: str,
    *,
    sqldate: str = "20261227",
    dateadded: str = "20261227090000",
    action_geo_type: str = "4",
    geo_name: str = "Algeciras, Andalucia, Spain",
    lat: float = 36.13,
    lon: float = -5.45,
    actor1_code: str = "ESP",
    actor1_name: str = "SPAIN",
    actor2_code: str = "MAR",
    actor2_name: str = "MOROCCO",
    event_code: str = "040",
    event_root: str = "04",
    quad_class: str = "1",
    goldstein: str = "1.0",
    source_url: str = "https://example.org/news/algeciras-port-vessel-traffic-disruption?utm_source=x&fbclid=123",
) -> str:
    cols = [""] * 61
    cols[0] = geid
    cols[1] = sqldate
    cols[5] = actor1_code
    cols[6] = actor1_name
    cols[7] = actor1_code
    cols[15] = actor2_code
    cols[16] = actor2_name
    cols[17] = actor2_code
    cols[26] = event_code
    cols[28] = event_root
    cols[29] = quad_class
    cols[30] = goldstein
    cols[31] = "4"
    cols[32] = "1"
    cols[33] = "4"
    cols[34] = "-1.2"
    cols[51] = action_geo_type
    cols[52] = geo_name
    cols[53] = "SP"
    cols[56] = f"{lat:.4f}"
    cols[57] = f"{lon:.4f}"
    cols[59] = dateadded
    cols[60] = source_url
    return "\t".join(cols)


def _zip_single(member_name: str, body: bytes) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(member_name, body)
    return buf.getvalue()


def test_zip_safety_rejects_bomb_traversal_and_corrupt() -> None:
    # Traversal
    traversal = _zip_single("../../etc/passwd.CSV", b"bad")
    with pytest.raises(ZipSafetyError, match="Unsafe ZIP member path"):
        safe_extract_single_zip_member(traversal, expected_suffix=".CSV")

    # Zip bomb (high compression zeros exceeding max_uncompressed_bytes)
    bomb = _zip_single("20261227090000.export.CSV", b"0" * (2 * 1024 * 1024))
    with pytest.raises(ZipSafetyError, match="exceeds cap"):
        safe_extract_single_zip_member(
            bomb, expected_suffix=".CSV", max_uncompressed_bytes=64 * 1024
        )

    # Corrupt archive
    with pytest.raises(ZipSafetyError, match="Invalid or corrupt"):
        safe_extract_single_zip_member(b"not-a-zip", expected_suffix=".CSV")


def test_action_geo_mapping_and_url_normalization() -> None:
    assert map_action_geo_type("1") == ("country", 250_000.0)
    assert map_action_geo_type("2") == ("admin1", 75_000.0)
    assert map_action_geo_type("5") == ("admin1", 75_000.0)
    assert map_action_geo_type("3") == ("admin2", 15_000.0)
    assert map_action_geo_type("4") == ("admin2", 15_000.0)
    assert map_action_geo_type("0") == ("unknown", None)

    assert not can_join_at_resolution("country", "point", 6)
    assert not can_join_at_resolution("admin1", "point", 7)

    norm, domain = normalize_source_url(
        "https://www.ExampleNews.org/path/story/?utm_source=rss&fbclid=abc&keep=1#frag"
    )
    assert domain == "examplenews.org"
    assert "utm_" not in norm and "fbclid" not in norm and "keep=1" in norm and "#" not in norm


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
def test_gdelt_parse_timestamps_idempotency_and_corrupt_dlq(
    pg_tx: psycopg.Connection[Any], tmp_path: Path
) -> None:
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    bronze = BronzeStore(tmp_path / "bronze")
    t_ingest = datetime(2026, 12, 27, 9, 10, 0, tzinfo=UTC)

    lines = [
        _make_gdelt_row("990000101", action_geo_type="4", lat=36.13, lon=-5.45),
        _make_gdelt_row("990000102", action_geo_type="1", lat=36.00, lon=-5.50, geo_name="Spain"),
        _make_gdelt_row("990000103", action_geo_type="4", lat=48.85, lon=2.35, geo_name="Paris"),
    ]
    zbytes = _zip_single("20261227090000.export.CSV", ("\n".join(lines) + "\n").encode("utf-8"))

    s1 = ingest_gdelt_zip(
        raw_zip_bytes=zbytes,
        uri="https://data.gdeltproject.org/gdeltv2/20261227090000.export.CSV.zip",
        fetched_at=t_ingest,
        ingested_at=t_ingest,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert s1.total_rows_parsed == 3
    assert s1.rows_in_aoi == 2
    assert s1.rows_outside_aoi == 1
    assert s1.events_inserted == 2

    # Check SQLDATE vs DATEADDED vs ingested_at separation.
    row = pg_tx.execute(
        """
        SELECT time_precision, source_event_time, ingested_at, geo_precision,
               payload->>'source_added_at', valid_range
        FROM events WHERE logical_key = 'gdelt:ev:990000101'
        """
    ).fetchone()
    assert row is not None
    assert row[0] == "day"
    assert row[1] == "20261227"
    assert row[2] == t_ingest
    assert row[3] == "admin2"
    assert row[4] == "2026-12-27T09:00:00+00:00"
    assert row[5].upper - row[5].lower == timedelta(days=1)

    # Double ingest is strictly idempotent.
    s2 = ingest_gdelt_zip(
        raw_zip_bytes=zbytes,
        uri="https://data.gdeltproject.org/gdeltv2/20261227090000.export.CSV.zip",
        fetched_at=t_ingest + timedelta(minutes=5),
        ingested_at=t_ingest + timedelta(minutes=5),
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert s2.artifact_deduplicated is True
    assert s2.events_inserted == 0
    assert s2.events_unchanged == 2

    # Corrupt zip stores Bronze + DLQ record cleanly.
    s_bad = ingest_gdelt_zip(
        raw_zip_bytes=b"corrupt-zip-data",
        uri="https://data.gdeltproject.org/gdeltv2/bad.export.CSV.zip",
        fetched_at=t_ingest,
        ingested_at=t_ingest,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    assert s_bad.dlq_recorded == 1
    assert s_bad.events_inserted == 0
