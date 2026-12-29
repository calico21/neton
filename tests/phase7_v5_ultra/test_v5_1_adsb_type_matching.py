"""Neton v5.1 regression tests for strict ICAO airlift matching & CONUS hub filtering."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from typing import Any

import pytest

from pipeline.kinematics.adsb_tracks import (
    _is_heavy_airlift,
    detect_strategic_airbridge_surge,
)


@pytest.mark.parametrize(
    ("ac_type", "expected"),
    [
        ("C17", True),
        ("C17A", True),
        ("C-17", True),
        ("C-17A", True),
        ("c17a", True),
        ("C5M", True),
        ("A124", True),
        ("AN124", True),
        ("IL76", True),
        ("IL76MD", True),
        ("A400M", True),
        ("C130J", True),
        ("C30J", True),
        # Civil lookalikes MUST be rejected (fixes v4.4/v5 C172 -> C17 false positive)
        ("C172", False),
        ("C172S", False),
        ("C172P", False),
        ("C175", False),
        ("C177", False),
        ("C182", False),
        ("C182T", False),
        ("C208", False),
        ("C172R", False),
        ("C130T", False),
        ("A320", False),
        ("B738", False),
        ("", False),
    ],
)
def test_strict_anchored_airlift_type_matching(ac_type: str, expected: bool) -> None:
    """Anchored ICAO designators reject C172/C177/C182 while keeping C17/C17A."""
    assert _is_heavy_airlift({"aircraft_type": ac_type}) is expected
    assert _is_heavy_airlift({"t": ac_type}) is expected


def _make_airlift_tracks(
    lat: float,
    lon: float,
    *,
    ac_type: str = "C17A",
    n_flights: int = 4,
    destination: str = "HUB1",
) -> dict[str, list[dict[str, Any]]]:
    t0 = datetime(2026, 12, 29, 12, 0, 0, tzinfo=UTC)
    tracks: dict[str, list[dict[str, Any]]] = {}
    for i in range(n_flights):
        icao = f"AE000{i}"
        tracks[icao] = [
            {
                "icao24": icao,
                "callsign": f"RCH10{i}",
                "aircraft_type": ac_type,
                "is_military": True,
                "event_time": t0,
                "ingested_at": t0,
                "lat": lat - 0.5,
                "lon": lon - 0.5,
                "alt_baro_ft": 32_000.0,
                "gs_kn": 440.0,
                "destination": destination,
            },
            {
                "icao24": icao,
                "callsign": f"RCH10{i}",
                "aircraft_type": ac_type,
                "is_military": True,
                "event_time": t0 + timedelta(minutes=25),
                "ingested_at": t0 + timedelta(minutes=25),
                "lat": lat,
                "lon": lon,
                "alt_baro_ft": 28_000.0,
                "gs_kn": 420.0,
                "destination": destination,
            },
        ]
    return tracks


def test_airbridge_surge_ignores_c172_and_routine_conus_hubs() -> None:
    """C172 traffic never surges; CONUS hubs require explicit opt-in flag."""
    # 1) C172 converging outside CONUS (e.g., eastern Med) -> MUST emit 0 anomalies
    c172_tracks = _make_airlift_tracks(34.9, 33.6, ac_type="C172", destination="LCA")
    assert detect_strategic_airbridge_surge(c172_tracks, aoi_id="east_med") == []

    # 2) C17A converging on routine CONUS hub (Charleston SC: 32.89, -80.04)
    conus_tracks = _make_airlift_tracks(32.89, -80.04, ac_type="C17A", destination="KCHS")
    assert detect_strategic_airbridge_surge(conus_tracks, aoi_id="global") == []
    flagged = detect_strategic_airbridge_surge(
        conus_tracks, aoi_id="global", include_domestic_conus=True
    )
    assert len(flagged) == 1
    assert flagged[0].metrics["flight_count"] == 4

    # 3) C17A converging outside CONUS (e.g., Al Udeid QA: 25.12, 51.32) -> triggers normally
    theater_tracks = _make_airlift_tracks(25.12, 51.32, ac_type="C17A", destination="OTBH")
    theater_surges = detect_strategic_airbridge_surge(theater_tracks, aoi_id="hormuz")
    assert len(theater_surges) == 1
    assert theater_surges[0].metrics["dominant_destination"] == "OTBH"
