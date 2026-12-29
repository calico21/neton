"""Adversarial Suite 4: Kinematics, SAR physics, orbital maneuver, thermal & seismic invariants."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from pipeline.contracts_v4 import KinematicAnomalyType
from pipeline.kinematics.adsb_tracks import (
    detect_isr_loiter_orbit,
    detect_kinematic_gps_spoofing,
    detect_tanker_racetrack,
)
from pipeline.kinematics.orbital_revisit import detect_orbital_maneuver
from pipeline.kinematics.sar_dark_vessel import (
    detect_dark_vessels_cfar,
    score_matched_orbit_group,
)
from pipeline.telemetry.geophysical_discrim import discriminate_surface_blast
from pipeline.telemetry.thermal_industrial import (
    build_persistent_flare_mask,
    score_thermal_anomalies,
)
from tests.phase5_v4.fixtures.geometry import (
    build_gps_spoofed_cluster,
    build_isr_loiter_track,
    build_sample_omm_pair,
    build_sar_cfar_scene,
    build_straight_cruise_track,
    build_tanker_racetrack_track,
)


def test_tanker_racetrack_detected_and_straight_cruise_rejected() -> None:
    racetrack = build_tanker_racetrack_track(alt_ft=25_000.0, n_laps=1.5)
    dur_min = (racetrack[-1]["event_time"] - racetrack[0]["event_time"]).total_seconds() / 60.0
    assert dur_min >= 30.0

    rt_hits = detect_tanker_racetrack(racetrack, aoi_id="hormuz_gulf")
    assert len(rt_hits) == 1
    assert rt_hits[0].anomaly_type is KinematicAnomalyType.TANKER_RACETRACK
    assert int(rt_hits[0].metrics["heading_reversals"]) >= 2

    straight = build_straight_cruise_track(alt_ft=25_000.0, n_points=35)
    assert detect_tanker_racetrack(straight, aoi_id="hormuz_gulf") == []


def test_isr_loiter_orbit_detected_near_aoi() -> None:
    aois = [{"aoi_id": "hormuz_gulf", "lat": 26.5667, "lon": 56.2500, "radius_km": 90.0}]
    loiter = build_isr_loiter_track(center_lat=26.57, center_lon=56.25, n_orbits=2.0)
    hits = detect_isr_loiter_orbit(loiter, aois=aois, max_dist_km=150.0)
    assert len(hits) == 1
    assert hits[0].anomaly_type is KinematicAnomalyType.ISR_LOITER_ORBIT
    assert hits[0].aoi_id == "hormuz_gulf"

    # Far away from AOI -> ignored
    far_hits = detect_isr_loiter_orbit(
        build_isr_loiter_track(center_lat=10.0, center_lon=10.0, n_orbits=2.0),
        aois=aois,
        max_dist_km=150.0,
    )
    assert far_hits == []


def test_kinematic_gps_spoofing_kp_gate() -> None:
    tracks = build_gps_spoofed_cluster(n_aircraft=3)

    # Quiet geomagnetic field (Kp = 2.0 < 5.0) -> MUST detect spoofing
    hits_quiet = detect_kinematic_gps_spoofing(tracks, kp_index=2.0, aoi_id="hormuz_gulf")
    assert len(hits_quiet) >= 1
    assert hits_quiet[0].anomaly_type is KinematicAnomalyType.KINEMATIC_GPS_SPOOFING
    assert int(hits_quiet[0].metrics["aircraft_count"]) >= 2
    assert float(hits_quiet[0].metrics["max_mahalanobis_d"]) > 3.5

    # Geomagnetic storm (Kp = 5.0 and Kp = 7.3) -> MUST suppress completely
    assert detect_kinematic_gps_spoofing(tracks, kp_index=5.0, aoi_id="hormuz_gulf") == []
    assert detect_kinematic_gps_spoofing(tracks, kp_index=7.3, aoi_id="hormuz_gulf") == []


def test_sar_orbit_strict_non_mixing() -> None:
    t_v = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    t_k = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)
    target = {
        "orbit_state": "ascending",
        "relative_orbit": 108,
        "event_time": t_v.isoformat(),
        "ingested_at": t_k.isoformat(),
        "vv_mean_db": -9.0,
    }
    mixed_history = [
        {
            "orbit_state": "ascending",
            "relative_orbit": 108,
            "event_time": (t_v - timedelta(days=12)).isoformat(),
            "ingested_at": (t_k - timedelta(days=12)).isoformat(),
            "vv_mean_db": -12.0,
        },
        {
            "orbit_state": "descending",
            "relative_orbit": 108,
            "event_time": (t_v - timedelta(days=6)).isoformat(),
            "ingested_at": (t_k - timedelta(days=6)).isoformat(),
            "vv_mean_db": -12.5,
        },
    ]
    with pytest.raises(ValueError, match="ORBIT_MISMATCH"):
        score_matched_orbit_group(target, mixed_history, t_v=t_v, t_k=t_k, strict_raise=True)

    rejected = score_matched_orbit_group(
        target, mixed_history, t_v=t_v, t_k=t_k, strict_raise=False
    )
    assert rejected["status"] == "ORBIT_MISMATCH"
    assert rejected["anomaly"] is False


def test_sar_cfar_dark_vessel_ais_subtraction() -> None:
    bbox = (56.0, 26.2, 56.25, 26.45)
    t_sense = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    grid, coords = build_sar_cfar_scene(
        bbox=bbox,
        target_pixels=[(28, 28), (52, 60), (70, 35)],
    )
    # 1 vessel reported AIS 10 min earlier sailing straight east; dead-reckoning matches target 0
    lat0, lon0 = coords[0]
    ais_tracks = [
        {
            "mmsi": "422000111",
            "event_time": (t_sense - timedelta(minutes=10)).isoformat(),
            "ingested_at": (t_sense - timedelta(minutes=9)).isoformat(),
            "lat": lat0,
            "lon": lon0 - 0.002,
            "sog_kn": 0.65,
            "cog_deg": 90.0,
        }
    ]
    det = detect_dark_vessels_cfar(
        grid,
        bbox,
        scene_id="S1A_CFAR_QA",
        aoi_id="hormuz_gulf",
        orbit_state="descending",
        relative_orbit=35,
        sensing_time=t_sense,
        ingested_at=t_sense + timedelta(minutes=5),
        ais_tracks=ais_tracks,
        match_tol_m=1000.0,
    )
    assert det.total_cfar_targets == 3
    assert det.matched_ais_targets == 1
    assert det.dark_vessel_excess == 2
    assert len(det.h3_res5_cells) >= 1


def test_orbital_maneuver_delta_a_detected_and_drag_ignored() -> None:
    # Orbit raise (Delta a > 0.5 km) -> MUST detect
    prev_raise, curr_raise = build_sample_omm_pair(
        mean_motion_prev=14.5919,
        mean_motion_curr=14.5400,
    )
    hit = detect_orbital_maneuver(prev_raise, curr_raise, aoi_id="taiwan_strait")
    assert hit is not None
    assert hit.anomaly_type is KinematicAnomalyType.ORBITAL_MANEUVER_DELTA_V
    assert float(hit.metrics["delta_a_km"]) > 0.5

    # Negligible atmospheric drag decay (tiny negative Delta a over 1 day) -> ignored
    prev_drag, curr_drag = build_sample_omm_pair(
        mean_motion_prev=14.5919,
        mean_motion_curr=14.5920,
    )
    assert detect_orbital_maneuver(prev_drag, curr_drag, aoi_id="taiwan_strait") is None


def test_thermal_persistent_flare_suppressed_novel_fires_and_eonet_scrubbed() -> None:
    ref = datetime(2026, 12, 15, 0, 0, tzinfo=UTC)
    refinery_lat, refinery_lon = 26.55, 56.25
    cold_lat, cold_lon = 26.85, 56.65
    wildfire_lat, wildfire_lon = 26.10, 56.80

    # 90-day steady refinery flare
    hist = [
        {
            "lat": refinery_lat,
            "lon": refinery_lon,
            "frp": 50.0 + (d % 3),
            "event_time": (ref - timedelta(days=d)).isoformat(),
            "ingested_at": (ref - timedelta(days=d)).isoformat(),
        }
        for d in range(1, 90)
    ]
    mask = build_persistent_flare_mask(
        hist, reference_time_utc=ref, lookback_days=90, min_active_days=5, t_k=ref
    )
    assert len(mask) == 1

    current = [
        # Steady refinery flare -> suppressed
        {
            "lat": refinery_lat,
            "lon": refinery_lon,
            "frp": 51.0,
            "event_time": ref.isoformat(),
            "ingested_at": ref.isoformat(),
            "confidence": "high",
        },
        # Cold cell novel FRP spike -> fires
        {
            "lat": cold_lat,
            "lon": cold_lon,
            "frp": 140.0,
            "event_time": ref.isoformat(),
            "ingested_at": ref.isoformat(),
            "confidence": "high",
        },
        # EONET wildfire -> scrubbed to 0 votes
        {
            "lat": wildfire_lat,
            "lon": wildfire_lon,
            "frp": 220.0,
            "event_time": ref.isoformat(),
            "ingested_at": ref.isoformat(),
            "confidence": "high",
        },
    ]
    eonet_events = [
        {
            "categories": [{"id": "wildfires", "title": "Wildfires"}],
            "geometry": [
                {
                    "date": ref.isoformat(),
                    "coordinates": [wildfire_lon, wildfire_lat],
                }
            ],
        }
    ]

    res = score_thermal_anomalies(current, mask, eonet_events=eonet_events, t_k=ref)
    assert res["suppressed_flare_count"] == 1
    assert res["scrubbed_natural_count"] == 1
    assert res["anomaly_count"] == 1
    assert res["votes"] == 1
    assert len(res["novel_hotspot_h3"]) == 1

    # Wildfire alone MUST emit 0 votes
    wf_only = score_thermal_anomalies([current[2]], mask, eonet_events=eonet_events, t_k=ref)
    assert wf_only["votes"] == 0
    assert wf_only["anomaly_count"] == 0
    assert wf_only["scrubbed_natural_count"] == 1


@pytest.mark.parametrize("depth_km", [15.01, 22.0, 75.0, 350.0])
def test_geophysical_deep_earthquakes_never_surface_blasts(depth_km: float) -> None:
    ev = {
        "id": f"qa_eq_{depth_km}",
        "event_time": "2026-12-10T12:00:00+00:00",
        "lat": 39.0,
        "lon": -95.0,
        "depth_km": depth_km,
        "mag": 3.5,
        "event_type": "explosion",  # Even if mislabeled!
    }
    verdict = discriminate_surface_blast(
        ev,
        industrial_zones=[{"lat": 39.0, "lon": -95.0}],
    )
    assert verdict["surface_blast_candidate"] is False
    assert verdict["blast_score"] == 0.0
    assert verdict["reason"] == "DEEP_TECTONIC_NATURAL"
