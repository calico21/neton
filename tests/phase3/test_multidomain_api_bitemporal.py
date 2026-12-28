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
    now_alerts_body = r_now.json()
    assert isinstance(now_alerts_body["alerts"], list)
    assert "active_v2_count" in now_alerts_body
    assert "legacy_v1_count" in now_alerts_body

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

    # Enriched /api/entities/{id} returns corporate_edges for NVIDIA CORP
    nvda_matches = [
        e for e in r_se.json()["entities"] if e["name"] == "NVIDIA CORP"
    ] or r_se.json()["entities"]
    nvda_id = nvda_matches[0]["entity_id"]
    r_ent = client.get(f"/api/entities/{nvda_id}", params={"t_k": t_now.isoformat()})
    assert r_ent.status_code == 200
    ent_body = r_ent.json()
    assert "attributes" in ent_body
    assert "sanctions" in ent_body
    assert len(ent_body["corporate_edges"]) >= 1

    # /api/graph strict bitemporal gating + news_web + filters
    r_g_now = client.get("/api/graph", params={"t_v": t_now.isoformat(), "t_k": t_now.isoformat()})
    assert r_g_now.status_code == 200
    g_now = r_g_now.json()
    assert g_now["stats"]["node_count"] > 0
    assert g_now["stats"]["edge_count"] > 0
    assert g_now["stats"]["sanctions_summary"]["total_entries"] > 0
    assert g_now["stats"]["news_stats"]["edge_count"] > 0
    assert any(e["relation"] == "IMPACTS_CHOKEPOINT" for e in g_now["edges"])

    # Filter by edge_type & min_confidence
    r_g_cp = client.get(
        "/api/graph",
        params={
            "t_v": t_now.isoformat(),
            "t_k": t_now.isoformat(),
            "edge_type": "IMPACTS_CHOKEPOINT",
            "min_confidence": 0.9,
        },
    )
    assert r_g_cp.status_code == 200
    assert all(e["relation"] == "IMPACTS_CHOKEPOINT" for e in r_g_cp.json()["edges"])

    # Strict T_v past with T_k now -> zero post-T_v news/advisory/chokepoint edges
    # (Genuine pre-2020 historical Safecast radiation readings may still appear.)
    r_g_tv_past = client.get(
        "/api/graph", params={"t_v": t_past.isoformat(), "t_k": t_now.isoformat()}
    )
    assert r_g_tv_past.status_code == 200
    past_by_rel = r_g_tv_past.json()["stats"]["news_stats"].get("by_relation", {})
    for rel in (
        "IMPACTS_CHOKEPOINT",
        "AFFECTS_COUNTRY",
        "SAME_STORY_CLUSTER",
        "SUPPLY_CHAIN_EXPOSURE",
        "CORROBORATES",
    ):
        assert past_by_rel.get(rel, 0) == 0

    r_g_past = client.get(
        "/api/graph", params={"t_v": t_past.isoformat(), "t_k": t_past.isoformat()}
    )
    assert r_g_past.status_code == 200
    g_past = r_g_past.json()
    assert g_past["nodes"] == []
    assert g_past["edges"] == []
    assert g_past["stats"]["sanctions_summary"]["total_entries"] == 0

    # /api/snapshot populates real cluster/cooc arcs globally at t_now, empty at t_past
    r_snap_now = client.get(
        "/api/snapshot",
        params={"t_v": t_now.isoformat(), "t_k": t_now.isoformat(), "all_events_up_to_tv": "true"},
    )
    assert r_snap_now.status_code == 200
    assert len(r_snap_now.json()["event_links"]) > 0
    r_snap_past = client.get(
        "/api/snapshot",
        params={"t_v": t_past.isoformat(), "t_k": t_past.isoformat(), "all_events_up_to_tv": "true"},
    )
    assert r_snap_past.status_code == 200
    assert r_snap_past.json()["event_links"] == []

    # /api/macro strict bitemporal gating (including T_v past with T_k now)
    r_m_now = client.get("/api/macro", params={"t_v": t_now.isoformat(), "t_k": t_now.isoformat()})
    assert r_m_now.status_code == 200
    m_now = r_m_now.json()
    assert len(m_now["space_weather_series"]) > 0
    assert len(m_now["energy_grid"]) > 0
    assert len(m_now["market_eod"]) > 0
    assert all(item["data_tier"] == "EOD_DELAYED" for item in m_now["market_eod"])
    assert len(m_now["cftc_cot"]) > 0
    assert len(m_now["cyber_outages"]) > 0

    r_m_past = client.get(
        "/api/macro", params={"t_v": t_past.isoformat(), "t_k": t_now.isoformat()}
    )
    assert r_m_past.status_code == 200
    m_past = r_m_past.json()
    assert m_past["space_weather_series"] == []
    assert m_past["energy_grid"] == []
    assert m_past["market_eod"] == []
    assert m_past["cftc_cot"] == []
    assert m_past["cyber_outages"] == []
