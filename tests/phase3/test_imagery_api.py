"""Phase 3B tests for Sentinel-2 imagery API bitemporal gating & image validation."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest
from fastapi.testclient import TestClient

from api.app import create_app
from collectors.sentinel2 import ingest_sentinel2_scene
from contracts.core import load_aoi_configs
from db.migrate import apply_migrations
from lake.bronze import BronzeStore

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"

# Minimal valid 1x1 PNG bytes for deterministic offline unit test only.
_TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x02\x00\x00\x00\x90wS\xde\x00\x00\x00\x0cIDATx\x9cc\xf8\xcf\xc0"
    b"\x00\x00\x03\x01\x01\x00\x18\xdd\x8d\xb0\x00\x00\x00\x00IEND\xaeB`\x82"
)

pytestmark = pytest.mark.postgres


def test_imagery_latest_and_image_endpoint_respect_tk(tmp_path: Path) -> None:
    bronze_dir = tmp_path / "bronze"
    silver_dir = tmp_path / "silver"
    bronze = BronzeStore(bronze_dir)
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    t_early = datetime(2026, 12, 26, 12, 0, tzinfo=UTC)
    t_late = t_early + timedelta(hours=2)

    schema = f"test_img_{uuid4().hex[:8]}"
    with psycopg.connect(DEFAULT_DSN, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
    try:
        with psycopg.connect(DEFAULT_DSN, autocommit=False) as conn:
            apply_migrations(conn, REPO_ROOT / "db" / "migrations", schema=schema)
            feat = {
                "id": "S2B_TEST_GIB_001",
                "bbox": [-6.1, 35.4, -5.0, 36.4],
                "properties": {
                    "datetime": "2026-12-26T11:14:09Z",
                    "eo:cloud_cover": 1.2,
                    "platform": "sentinel-2b",
                },
                "assets": {"thumbnail": {"href": "https://example.invalid/thumb.png"}},
            }
            res = ingest_sentinel2_scene(
                scene_feature=feat,
                image_bytes=_TINY_PNG,
                image_uri="https://example.invalid/thumb.png",
                metadata_uri="https://example.invalid/stac",
                fetched_at=t_late,
                ingested_at=t_late,
                aoi=aoi,
                bronze=bronze,
                conn=conn,
            )
            conn.commit()

        dsn_schema = f"{DEFAULT_DSN}?options=-csearch_path%3D{schema},public"
        client = TestClient(
            create_app(dsn=dsn_schema, bronze_root=bronze_dir, silver_root=silver_dir)
        )

        # Before t_late: latest MUST be None and image MUST return 404.
        r_early = client.get(
            "/api/imagery/latest", params={"aoi_id": aoi.aoi_id, "t_k": t_early.isoformat()}
        )
        assert r_early.status_code == 200
        assert r_early.json()["latest"] is None

        assert (
            client.get(
                f"/api/imagery/{res.artifact_id}/image", params={"t_k": t_early.isoformat()}
            ).status_code
            == 404
        )
        assert client.get("/api/imagery/not-a-sha/image").status_code == 422

        # At t_late: returns scene metadata and exact PNG bytes.
        r_late = client.get(
            "/api/imagery/latest", params={"aoi_id": aoi.aoi_id, "t_k": t_late.isoformat()}
        )
        assert r_late.status_code == 200
        assert r_late.json()["latest"]["scene_id"] == "S2B_TEST_GIB_001"

        r_img = client.get(
            f"/api/imagery/{res.artifact_id}/image", params={"t_k": t_late.isoformat()}
        )
        assert r_img.status_code == 200
        assert r_img.headers["content-type"] == "image/png"
        assert r_img.content == _TINY_PNG
    finally:
        with psycopg.connect(DEFAULT_DSN, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
