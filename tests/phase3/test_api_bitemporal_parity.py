"""Phase 3A tests: FastAPI dual-time replay parity, artifact safety, and validation."""

from __future__ import annotations

import io
import json
import zipfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from collectors.core.ingest import (
    ensure_aoi_tx,
    ensure_source_tx,
    insert_event_versioned_tx,
    write_bronze_first,
)
from contracts.core import load_aoi_configs
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.spatial import compute_h3_cells

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"

pytestmark = pytest.mark.postgres


def test_api_health_validation_and_bitemporal_no_lookahead(tmp_path: Path) -> None:
    bronze_dir = tmp_path / "bronze"
    silver_dir = tmp_path / "silver"
    bronze = BronzeStore(bronze_dir)
    silver = SilverStore(silver_dir)
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    tag = uuid4().hex[:8]
    t_v = datetime(2026, 12, 20, 12, 0, tzinfo=UTC)
    t_k = datetime(2026, 12, 20, 12, 5, tzinfo=UTC)
    t_future = t_k + timedelta(seconds=1)

    # Create isolated test events & zip artifact inside committed tx, cleaned via unique schema?
    # Note: PG tables have immutability triggers, so test uses live read-only API against
    # a dedicated temporary PostgreSQL schema cloned with 0001..0004!
    schema = f"test_api_{tag}"
    with psycopg.connect(DEFAULT_DSN, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
    try:
        from db.migrate import apply_migrations

        with psycopg.connect(DEFAULT_DSN, autocommit=False) as conn:
            apply_migrations(conn, REPO_ROOT / "db" / "migrations", schema=schema)
            ensure_source_tx(conn, source_id="usgs_eq", display_name="USGS", domain="earth_sensor")
            ensure_source_tx(
                conn, source_id="opensky_adsb", display_name="OpenSky", domain="transponder"
            )
            ensure_aoi_tx(conn, aoi)

            raw_json = json.dumps(
                {
                    "type": "FeatureCollection",
                    "features": [{"id": "f0", "properties": {"mag": 4.1}}],
                }
            ).encode("utf-8")
            art1, _ = write_bronze_first(
                bronze,
                raw_json,
                source_id="usgs_eq",
                uri="https://example.invalid/usgs",
                content_type="application/json",
                fetched_at=t_k,
            )
            conn.execute(
                "INSERT INTO artifacts (artifact_id, source_id, uri, storage_relpath, "
                "compression, content_type, raw_size_bytes, stored_size_bytes, stored_sha256, "
                "fetched_at, ingested_at) VALUES (%s, 'usgs_eq', 'x', %s, 'zstd', "
                "'application/json', %s, %s, %s, %s, %s)",
                (
                    art1.artifact_id,
                    art1.storage_relpath,
                    art1.raw_size_bytes,
                    art1.stored_size_bytes,
                    art1.stored_sha256,
                    t_k,
                    t_k,
                ),
            )
            insert_event_versioned_tx(
                conn,
                logical_key="usgs:t1",
                source_id="usgs_eq",
                source_record_id="t1",
                aoi_id=aoi.aoi_id,
                event_type="earthquake",
                severity=40,
                confidence=0.9,
                event_time=t_v - timedelta(minutes=1),
                source_event_time=(t_v - timedelta(minutes=1)).isoformat(),
                time_precision="exact",
                valid_from=t_v - timedelta(minutes=10),
                valid_to=None,
                ingested_at=t_k,
                knowledge_mode="live",
                lat=36.0,
                lon=-5.5,
                geo_precision="point",
                geo_radius_m=None,
                summary="M4.1 test quake",
                payload={"mag": 4.1},
                artifact_id=art1.artifact_id,
                provenance_locator={"json_path": "$.features[0]"},
            )
            conn.commit()

        dsn_schema = f"{DEFAULT_DSN}?options=-csearch_path%3D{schema},public"
        app = create_app(dsn=dsn_schema, bronze_root=bronze_dir, silver_root=silver_dir)
        client = TestClient(app)

        # Health check & bookmarks
        h = client.get("/api/health")
        assert h.status_code == 200
        hdata = h.json()
        assert hdata["counts"]["events"] == 1
        assert len(hdata["timeline_bookmarks"]) >= 1

        # Reject naive timestamps & invalid sha256
        assert (
            client.get("/api/snapshot?t_v=2026-12-20T12:00:00&t_k=2026-12-20T12:05:00Z").status_code
            == 422
        )
        assert client.get("/api/artifacts/../../etc/passwd").status_code in (404, 422)
        assert client.get("/api/artifacts/not-a-sha").status_code == 422

        # Snapshot before future insert
        snap_params = {"t_v": t_v.isoformat(), "t_k": t_k.isoformat(), "aoi_id": aoi.aoi_id}
        resp_before = client.get("/api/snapshot", params=snap_params)
        assert resp_before.status_code == 200, resp_before.text
        before = resp_before.json()
        before["meta"].pop("query_ms", None)

        # Insert future event & Silver partition at t_k + 1s
        with psycopg.connect(dsn_schema, autocommit=False) as conn:
            zbuf = io.BytesIO()
            with zipfile.ZipFile(zbuf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
                zf.writestr(
                    "20261220120500.export.CSV",
                    "123\t20261220\t" + "\t" * 58 + "https://x.test/a\n",
                )
            art2, _ = write_bronze_first(
                bronze,
                zbuf.getvalue(),
                source_id="usgs_eq",
                uri="https://example.invalid/future.zip",
                content_type="application/zip",
                fetched_at=t_future,
            )
            conn.execute(
                """
                INSERT INTO artifacts (
                    artifact_id, source_id, uri, storage_relpath, compression, content_type,
                    raw_size_bytes, stored_size_bytes, stored_sha256, fetched_at, ingested_at
                ) VALUES (%s, 'usgs_eq', 'https://example.invalid/future.zip', %s, 'zstd',
                          'application/zip', %s, %s, %s, %s, %s)
                """,
                (
                    art2.artifact_id,
                    art2.storage_relpath,
                    art2.raw_size_bytes,
                    art2.stored_size_bytes,
                    art2.stored_sha256,
                    t_future,
                    t_future,
                ),
            )
            insert_event_versioned_tx(
                conn,
                logical_key="usgs:future",
                source_id="usgs_eq",
                source_record_id="future",
                aoi_id=aoi.aoi_id,
                event_type="earthquake",
                severity=50,
                confidence=0.9,
                event_time=t_v - timedelta(minutes=2),
                source_event_time=(t_v - timedelta(minutes=2)).isoformat(),
                time_precision="exact",
                valid_from=t_v - timedelta(minutes=10),
                valid_to=None,
                ingested_at=t_future,
                knowledge_mode="live",
                lat=36.05,
                lon=-5.55,
                geo_precision="point",
                geo_radius_m=None,
                summary="Future quake",
                payload={"mag": 5.0},
                artifact_id=art2.artifact_id,
                provenance_locator={"csv_row": 1},
            )
            cells = compute_h3_cells(36.0, -5.5)
            silver.write_and_register(
                conn,
                dataset="opensky_states",
                source_id="opensky_adsb",
                artifact_id=art2.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=[
                    {
                        "icao24": "abc123",
                        "callsign": "FUT1",
                        "origin_country": "Spain",
                        "event_time": t_v - timedelta(minutes=1),
                        "time_source": "time_position",
                        "last_contact": t_v - timedelta(minutes=1),
                        "snapshot_time": t_v,
                        "ingested_at": t_future,
                        "lat": 36.0,
                        "lon": -5.5,
                        "baro_altitude_m": 1000.0,
                        "geo_altitude_m": 1050.0,
                        "velocity_ms": 150.0,
                        "true_track_deg": 90.0,
                        "vertical_rate_ms": 0.0,
                        "on_ground": False,
                        "squawk": "1234",
                        "spi": False,
                        "position_source": 0,
                        "h3_r3": cells.h3_r3,
                        "h3_r4": cells.h3_r4,
                        "h3_r5": cells.h3_r5,
                        "h3_r6": cells.h3_r6,
                        "h3_r7": cells.h3_r7,
                        "source_id": "opensky_adsb",
                        "artifact_id": art2.artifact_id,
                    }
                ],
                ingested_at=t_future,
            )
            conn.commit()

        # Re-query at t_k MUST be JSON-identical (excluding query_ms)
        after = client.get("/api/snapshot", params=snap_params).json()
        after["meta"].pop("query_ms", None)
        assert json.dumps(after, sort_keys=True) == json.dumps(before, sort_keys=True)

        # Artifact ingested at t_future MUST return 404 when queried at t_k
        assert (
            client.get(
                f"/api/artifacts/{art2.artifact_id}", params={"t_k": t_k.isoformat()}
            ).status_code
            == 404
        )

        # Valid artifact snippet extraction (JSON feature + ZIP row)
        r_art1 = client.get(
            f"/api/artifacts/{art1.artifact_id}",
            params={"feature_index": 0, "t_k": t_k.isoformat()},
        )
        assert r_art1.status_code == 200
        assert '"mag": 4.1' in r_art1.json()["snippet"]

        r_art2 = client.get(
            f"/api/artifacts/{art2.artifact_id}",
            params={"row_index": 1, "t_k": t_future.isoformat()},
        )
        assert r_art2.status_code == 200
        assert "20261220" in r_art2.json()["snippet"]

        # Snapshot at t_future DOES include future event & track
        future_snap: dict[str, Any] = client.get(
            "/api/snapshot",
            params={"t_v": t_v.isoformat(), "t_k": t_future.isoformat(), "aoi_id": aoi.aoi_id},
        ).json()
        assert future_snap["meta"]["counts"]["events"] == 2
        assert future_snap["meta"]["counts"]["tracks"] == 1
    finally:
        with psycopg.connect(DEFAULT_DSN, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
