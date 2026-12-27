"""Phase 1C tests: Silver dual-time DuckDB consistency, orphan & tamper detection."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from collectors.core.ingest import ensure_aoi_tx, ensure_source_tx
from contracts.core import load_aoi_configs
from lake.silver import OPENSKY_SCHEMA, SilverStore
from lake.verify import audit_silver
from pipeline.spatial import compute_h3_cells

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


def _mk_row(icao: str, ev_t: datetime, ing_t: datetime, art_id: str) -> dict[str, Any]:
    c = compute_h3_cells(36.12, -5.44)
    return {
        "icao24": icao,
        "callsign": "TST1",
        "origin_country": "Spain",
        "event_time": ev_t,
        "time_source": "time_position",
        "last_contact": ev_t,
        "snapshot_time": ev_t,
        "ingested_at": ing_t,
        "lat": 36.12,
        "lon": -5.44,
        "baro_altitude_m": 1000.0,
        "geo_altitude_m": 1050.0,
        "velocity_ms": 120.0,
        "true_track_deg": 90.0,
        "vertical_rate_ms": 0.0,
        "on_ground": False,
        "squawk": "1234",
        "spi": False,
        "position_source": 0,
        "h3_r3": c.h3_r3,
        "h3_r4": c.h3_r4,
        "h3_r5": c.h3_r5,
        "h3_r6": c.h3_r6,
        "h3_r7": c.h3_r7,
        "source_id": "opensky_adsb",
        "artifact_id": art_id,
    }


def _seed_art(conn: psycopg.Connection[Any], src: str, tag: str, ts: datetime) -> str:
    art = hashlib.sha256(tag.encode()).hexdigest()
    conn.execute(
        """
        INSERT INTO artifacts (
            artifact_id, source_id, uri, storage_relpath, compression, content_type,
            raw_size_bytes, stored_size_bytes, stored_sha256, fetched_at
        ) VALUES (%s, %s, %s, %s, 'zstd', 'application/json', 10, 10, %s, %s)
        ON CONFLICT (artifact_id) DO NOTHING
        """,
        (art, src, f"https://example.invalid/{tag}", f"{art[:2]}/{art[2:4]}/{art}.zst", art, ts),
    )
    return art


def test_silver_dual_time_no_lookahead_and_verify(
    pg_tx: psycopg.Connection[Any], tmp_path: Path
) -> None:
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    ensure_source_tx(pg_tx, source_id="opensky_adsb", display_name="OpenSky", domain="transponder")
    ensure_aoi_tx(pg_tx, aoi)

    silver = SilverStore(tmp_path / "silver")
    t_k = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
    t_future = t_k + timedelta(seconds=1)
    tag = uuid4().hex[:8]
    a1 = _seed_art(pg_tx, "opensky_adsb", f"p1-{tag}", t_k)
    a2 = _seed_art(pg_tx, "opensky_adsb", f"p2-{tag}", t_future)

    w1 = silver.write_and_register(
        pg_tx,
        dataset="opensky_states",
        source_id="opensky_adsb",
        artifact_id=a1,
        aoi_id=aoi.aoi_id,
        rows=[_mk_row("aaa111", t_k - timedelta(seconds=5), t_k, a1)],
        ingested_at=t_k,
    )
    # Double write with same (dataset, artifact_id, schema_version) deduplicates cleanly.
    w1_dup = silver.write_and_register(
        pg_tx,
        dataset="opensky_states",
        source_id="opensky_adsb",
        artifact_id=a1,
        aoi_id=aoi.aoi_id,
        rows=[_mk_row("aaa111", t_k - timedelta(seconds=5), t_future, a1)],
        ingested_at=t_future,
    )
    assert w1_dup.deduplicated is True
    assert w1_dup.relpath == w1.relpath

    # Future partition p2 at T_k + 1s + unregistered orphan parquet file on disk.
    w2 = silver.write_and_register(
        pg_tx,
        dataset="opensky_states",
        source_id="opensky_adsb",
        artifact_id=a2,
        aoi_id=aoi.aoi_id,
        rows=[_mk_row("bbb222", t_k - timedelta(seconds=2), t_future, a2)],
        ingested_at=t_future,
    )
    orphan_path = silver.root / "opensky_states" / "dt=2026-12-27" / "orphan_unregistered.parquet"
    pq.write_table(
        pa.Table.from_pylist([_mk_row("ccc333", t_k, t_k, a1)], schema=OPENSKY_SCHEMA),
        orphan_path,
        compression="zstd",
    )

    # Query at T_k sees ONLY aaa111 (never p2 bbb222 or orphan ccc333).
    rows_tk = silver.query_at(pg_tx, dataset="opensky_states", t_k=t_k, aoi_id=aoi.aoi_id)
    assert [r["icao24"] for r in rows_tk] == ["aaa111"]

    # Query at T_k + 1s sees aaa111 + bbb222 (still NEVER orphan ccc333).
    rows_tf = silver.query_at(pg_tx, dataset="opensky_states", t_k=t_future, aoi_id=aoi.aoi_id)
    assert {r["icao24"] for r in rows_tf} == {"aaa111", "bbb222"}

    # lake.verify catches the unregistered orphan AND detects a flipped byte in w1.
    rep_orphan = audit_silver(silver.root, pg_tx, relpaths_filter={w1.relpath, w2.relpath})
    assert rep_orphan.silver_verified_ok == 2
    assert "opensky_states/dt=2026-12-27/orphan_unregistered.parquet" in rep_orphan.silver_orphans

    w1_path = silver.root / w1.relpath
    os.chmod(w1_path, 0o644)
    buf = bytearray(w1_path.read_bytes())
    buf[-1] ^= 0xFF
    w1_path.write_bytes(bytes(buf))
    rep_corrupt = audit_silver(silver.root, pg_tx, relpaths_filter={w1.relpath, w2.relpath})
    assert len(rep_corrupt.silver_corrupt) == 1
