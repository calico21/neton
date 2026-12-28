"""Phase 6 unit tests: quote verification, dynamic global hotspots, and bitemporal API parity."""

from __future__ import annotations

import os

from fastapi.testclient import TestClient

from api.app import create_app
from pipeline.extraction import (
    filter_verified_claims,
    score_extraction_priority,
    verify_quote_in_text,
)
from pipeline.hotspots import discover_dynamic_hotspots


def test_verbatim_quote_verification_rejects_hallucinations() -> None:
    corpus = (
        "CISA added CVE-2026-9999 affecting ExampleRouter firmware to the KEV catalog "
        "following active exploitation in Southeast Asia."
    )
    ok, loc = verify_quote_in_text("CVE-2026-9999 affecting ExampleRouter firmware", corpus)
    assert ok is True
    assert loc["mode"] == "exact"

    bad, _ = verify_quote_in_text("fabricating missile strike on ExampleRouter", corpus)
    assert bad is False

    kept = filter_verified_claims(
        [
            {
                "subject": "CISA",
                "predicate": "added",
                "object": "CVE-2026-9999",
                "quote": "CVE-2026-9999 affecting ExampleRouter firmware",
            },
            {
                "subject": "CISA",
                "predicate": "reported",
                "object": "fake event",
                "quote": "this quote does not exist anywhere in source text",
            },
            {
                "subject": "CISA",
                "predicate": "short",
                "object": "too short",
                "quote": "CISA",
            },
        ],
        corpus,
    )
    assert len(kept) == 1
    assert kept[0]["object"] == "CVE-2026-9999"
    assert kept[0]["quote_verified"] is True


def test_dynamic_hotspot_promoted_outside_eight_theaters() -> None:
    # South Atlantic / Brazil coordinate — well outside all 8 fixed strategic theaters.
    events = [
        {
            "source_id": "gdelt_events",
            "event_type": "conflict_event",
            "severity": 80,
            "lat": -23.55,
            "lon": -46.63,
            "summary": "PROTEST | 190 | POLICE | Sao Paulo, Brazil",
            "payload": {
                "quad_class": 4,
                "goldstein_scale": -9.0,
                "action_geo_country": "BR",
                "action_geo_fullname": "Sao Paulo, Brazil",
            },
            "artifact_id": "a" * 64,
        },
        {
            "source_id": "gdelt_events",
            "event_type": "conflict_event",
            "severity": 85,
            "lat": -23.54,
            "lon": -46.61,
            "summary": "RIOT | 145 | POLICE | Sao Paulo, Brazil",
            "payload": {
                "quad_class": 4,
                "goldstein_scale": -8.5,
                "action_geo_country": "BR",
                "action_geo_fullname": "Sao Paulo, Brazil",
            },
            "artifact_id": "e" * 64,
        },
        {
            "source_id": "gdacs",
            "event_type": "disaster_alert",
            "severity": 70,
            "lat": -23.58,
            "lon": -46.60,
            "summary": "Flood alert near Sao Paulo",
            "payload": {"country": "BR"},
            "artifact_id": "b" * 64,
        },
    ]
    gpsjam = [
        {
            "lat": -23.56,
            "lon": -46.62,
            "good_count": 20,
            "bad_count": 10,
            "interference_score": 0.30,
            "artifact_id": "c" * 64,
        },
        # Low sample count n_obs < 10 must be ignored!
        {
            "lat": -33.92,
            "lon": 18.42,
            "good_count": 2,
            "bad_count": 3,
            "interference_score": 0.40,
            "artifact_id": "d" * 64,
        },
    ]
    promoted = discover_dynamic_hotspots(events=events, gpsjam_rows=gpsjam, mil_rows=[], alerts=[])
    assert len(promoted) == 1
    hs = promoted[0]
    assert hs["kind"] == "dynamic"
    assert hs["country_iso2"] == "BR"
    assert hs["level"] in ("L2_ELEVATED", "L3_HIGH")
    assert set(hs["signal_domains"]) == {"F_narrative", "F_hazards", "F_rf_space_phys"}


def test_gpsjam_plus_single_gdelt_cannot_hit_l3_and_kp_suppresses() -> None:
    events = [
        {
            "source_id": "gdelt_events",
            "event_type": "conflict_event",
            "severity": 70,
            "lat": 39.93,
            "lon": 32.86,
            "summary": "TURKEY | 112 | CRITICIZE | Ankara, Turkey",
            "payload": {
                "quad_class": 3,
                "goldstein_scale": -4.0,
                "action_geo_country": "TU",
                "action_geo_fullname": "Ankara, Turkey",
            },
            "artifact_id": "a" * 64,
        }
    ]
    gpsjam = [
        {
            "lat": 39.93 + i * 0.02,
            "lon": 32.86,
            "good_count": 30,
            "bad_count": 15,
            "interference_score": 0.45,
            "artifact_id": "b" * 64,
        }
        for i in range(10)
    ]
    alerts = [
        {
            "alert_type": "ew_jamming_candidate",
            "severity": 80,
            "lat": 39.93,
            "lon": 32.86,
            "title": "GPSJam elevated",
        }
    ]
    res = discover_dynamic_hotspots(
        events=events, gpsjam_rows=gpsjam, mil_rows=[], alerts=alerts, latest_kp=2.5
    )
    assert res and res[0]["level"] != "L3_HIGH"
    assert res[0]["signal_domains"] == ["F_narrative", "F_rf_space_phys"]

    # High Kp storm >= 5.0 must suppress GPSJam F_rf_space_phys entirely!
    res_kp = discover_dynamic_hotspots(
        events=events, gpsjam_rows=gpsjam, mil_rows=[], alerts=alerts, latest_kp=6.0
    )
    assert all("F_rf_space_phys" not in h["signal_domains"] for h in res_kp)


def test_extraction_priority_ranks_kinetic_and_kev_above_wildfire() -> None:
    wildfire = {
        "source_id": "gdacs",
        "title": "On 26/12/2026, a forest fire started in Australia",
        "summary": "wildfire alert",
        "severity": "medium",
    }
    kev = {
        "source_id": "cisa_kev",
        "title": "CVE-2026-1234 exploited on maritime pipeline controller",
        "summary": "active exploitation",
    }
    kinetic = {
        "source_id": "gdelt_events",
        "title": "Drone strike near Strait of Hormuz",
        "quad_class": 4,
        "goldstein_scale": -9.5,
        "event_root_code": "19",
    }
    assert score_extraction_priority(kinetic) > score_extraction_priority(wildfire)
    assert score_extraction_priority(kev) > score_extraction_priority(wildfire)


def test_hotspots_and_conclusions_endpoints_zero_leakage_before_epoch() -> None:
    dsn = os.environ.get(
        "NETON_DATABASE_URL", "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
    )
    app = create_app(dsn=dsn)
    client = TestClient(app)

    r_hs = client.get("/api/hotspots?t_k=2020-01-01T00:00:00Z")
    assert r_hs.status_code == 200
    assert r_hs.json()["count"] == 0

    r_cc = client.get("/api/conclusions?t_k=2020-01-01T00:00:00Z")
    assert r_cc.status_code == 200
    assert r_cc.json()["count"] == 0
