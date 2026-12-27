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
    assert body_src["count"] >= 53
    assert any(s["source_id"] == "open_waters_ais" for s in body_src["sources"])

    # Strict T_k gating: query far in past -> 0 alerts, 0 extra feed items, 0 adsb_aircraft
    t_past = datetime(2020, 1, 1, 0, 0, tzinfo=UTC)
    r_past = client.get("/api/alerts", params={"t_k": t_past.isoformat()})
    assert r_past.status_code == 200
    assert r_past.json()["count"] == 0

    t_now = datetime.now(UTC) + timedelta(minutes=5)
    r_now = client.get("/api/alerts", params={"t_k": t_now.isoformat()})
    assert r_now.status_code == 200
    assert isinstance(r_now.json()["alerts"], list)

    r_ex_past = client.get("/api/layers/extra", params={"t_k": t_past.isoformat()})
    assert r_ex_past.status_code == 200
    assert r_ex_past.json()["adsb_aircraft"] == []
    assert r_ex_past.json()["gpsjam_cells"] == []
    assert r_ex_past.json()["feed_items"] == []

    r_ex = client.get("/api/layers/extra", params={"t_k": t_now.isoformat()})
    assert r_ex.status_code == 200
    assert len(r_ex.json()["feed_items"]) > 0

    r_se = client.get("/api/entities/search", params={"q": "NVIDIA", "t_k": t_now.isoformat()})
    assert r_se.status_code == 200
    assert len(r_se.json()["entities"]) >= 1
