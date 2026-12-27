"""Bitemporal API tests for /api/sources, /api/alerts, /api/layers/extra, /api/entities/search."""

from __future__ import annotations

import os
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fastapi.testclient import TestClient

from api.app import create_app

TEST_DSN = os.environ.get(
    "NETON_TEST_DSN", "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
)


def test_new_api_endpoints_and_bitemporal_tk_gating() -> None:
    app = create_app(
        dsn=TEST_DSN,
        bronze_root=Path("data/bronze"),
        silver_root=Path("data/silver"),
    )
    client = TestClient(app)

    r_src = client.get("/api/sources")
    assert r_src.status_code == 200
    body_src = r_src.json()
    assert body_src["count"] == 53
    assert any(s["source_id"] == "open_waters_ais" for s in body_src["sources"])

    r_src_legacy = client.get("/api/sources", params={"include_legacy": "true"})
    assert r_src_legacy.status_code == 200
    assert r_src_legacy.json()["count"] >= 60

    # Strict (T_v, T_k) gating: query far in past -> 0 alerts, 0 extra feed items, 0 adsb_aircraft
    t_past = datetime(2020, 1, 1, 0, 0, tzinfo=UTC)
    r_past = client.get(
        "/api/alerts", params={"t_v": t_past.isoformat(), "t_k": t_past.isoformat()}
    )
    assert r_past.status_code == 200
    assert r_past.json()["count"] == 0

    t_now = datetime.now(UTC) + timedelta(minutes=5)
    r_now = client.get("/api/alerts", params={"t_v": t_now.isoformat(), "t_k": t_now.isoformat()})
    assert r_now.status_code == 200
    assert isinstance(r_now.json()["alerts"], list)

    # T_v gating even when T_k is current (no live rows bypassing T_v!)
    r_ex_tv_past = client.get(
        "/api/layers/extra", params={"t_v": t_past.isoformat(), "t_k": t_now.isoformat()}
    )
    assert r_ex_tv_past.status_code == 200
    assert r_ex_tv_past.json()["adsb_aircraft"] == []
    assert r_ex_tv_past.json()["gpsjam_cells"] == []
    assert r_ex_tv_past.json()["feed_items"] == []

    r_w_tv_past = client.get(
        "/api/weather",
        params={"aoi_id": "gibraltar_wmed", "t_v": t_past.isoformat(), "t_k": t_now.isoformat()},
    )
    assert r_w_tv_past.status_code == 200
    assert r_w_tv_past.json()["points"] == []

    r_sar_tv_past = client.get(
        "/api/sar",
        params={"aoi_id": "gibraltar_wmed", "t_v": t_past.isoformat(), "t_k": t_now.isoformat()},
    )
    assert r_sar_tv_past.status_code == 200
    assert r_sar_tv_past.json()["scenes"] == []
    assert r_sar_tv_past.json()["detections"] == []

    r_ex = client.get(
        "/api/layers/extra", params={"t_v": t_now.isoformat(), "t_k": t_now.isoformat()}
    )
    assert r_ex.status_code == 200
    assert len(r_ex.json()["feed_items"]) > 0

    r_se = client.get("/api/entities/search", params={"q": "NVIDIA", "t_k": t_now.isoformat()})
    assert r_se.status_code == 200
    assert len(r_se.json()["entities"]) >= 1
