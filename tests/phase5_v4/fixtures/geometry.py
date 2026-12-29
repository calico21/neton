"""Deterministic pure-geometry fixtures for adversarial Neton v4 verification.

Zero production imports or fabrication: these helpers exist strictly under
``tests/phase5_v4/fixtures/`` to stress-test mathematical/physical invariants.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import numpy as np
from numpy.typing import NDArray

from pipeline.kinematics.adsb_tracks import enu_to_latlon, latlon_to_enu_m


def make_sha256_id(seed: str) -> str:
    """Deterministic 64-char lowercase hex string for synthetic test artifacts."""
    import hashlib

    return hashlib.sha256(seed.encode("utf-8")).hexdigest()


def build_tanker_racetrack_track(
    *,
    icao24: str = "ae0001",
    callsign: str = "GOLD11",
    aircraft_type: str = "KC135",
    ref_lat: float = 26.55,
    ref_lon: float = 56.25,
    alt_ft: float = 25_000.0,
    start_time: datetime | None = None,
    leg_length_m: float = 40_000.0,
    turn_radius_m: float = 6_000.0,
    n_laps: float = 1.5,
) -> list[dict[str, Any]]:
    """Generate a FL250 tanker refueling racetrack spanning > 30 min with >=2 180° reversals."""
    t0 = start_time or datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    dt_s = 60.0  # 1-minute samples
    pts: list[dict[str, Any]] = []
    step = 0

    def _emit(east_m: float, north_m: float, track_deg: float, gs_kn: float = 280.0) -> None:
        nonlocal step
        lat, lon = enu_to_latlon(east_m, north_m, ref_lat, ref_lon)
        ev_t = t0 + timedelta(seconds=step * dt_s)
        pts.append(
            {
                "icao24": icao24,
                "callsign": callsign,
                "aircraft_type": aircraft_type,
                "is_military": True,
                "event_time": ev_t,
                "ingested_at": ev_t,
                "lat": lat,
                "lon": lon,
                "alt_baro_ft": alt_ft,
                "gs_kn": gs_kn,
                "track_deg": track_deg % 360.0,
            }
        )
        step += 1

    full_laps = int(n_laps)
    extra_half = (n_laps - full_laps) >= 0.5
    for lap in range(full_laps):
        # Eastbound straight leg (6 min, heading 90°)
        for i in range(6):
            frac = i / 5.0
            _emit(-leg_length_m / 2 + frac * leg_length_m, -turn_radius_m, 90.0)
        # Right/north U-turn (180° reversal from 90° -> 270° via 0°)
        for deg in (45.0, 0.0, 315.0):
            ang = math.radians(deg)
            _emit(
                leg_length_m / 2 + turn_radius_m * math.cos(ang - math.pi / 2),
                turn_radius_m * math.sin(ang - math.pi / 2),
                deg,
            )
        # Westbound straight leg (6 min, heading 270°)
        for i in range(6):
            frac = i / 5.0
            _emit(leg_length_m / 2 - frac * leg_length_m, turn_radius_m, 270.0)
        # Left/south U-turn (180° reversal from 270° -> 90° via 180°)
        if lap < full_laps - 1 or extra_half:
            for deg in (225.0, 180.0, 135.0):
                ang = math.radians(deg)
                _emit(
                    -leg_length_m / 2 + turn_radius_m * math.cos(ang - math.pi / 2),
                    turn_radius_m * math.sin(ang - math.pi / 2),
                    deg,
                )

    if extra_half:
        for i in range(6):
            frac = i / 5.0
            _emit(-leg_length_m / 2 + frac * leg_length_m, -turn_radius_m, 90.0)
        for deg in (45.0, 0.0, 315.0):
            _emit(leg_length_m / 2 + turn_radius_m * 0.5, 0.0, deg)
        for i in range(6):
            frac = i / 5.0
            _emit(leg_length_m / 2 - frac * leg_length_m, turn_radius_m, 270.0)

    return pts


def build_straight_cruise_track(
    *,
    icao24: str = "ae0002",
    callsign: str = "GOLD12",
    aircraft_type: str = "KC135",
    ref_lat: float = 26.55,
    ref_lon: float = 56.25,
    alt_ft: float = 25_000.0,
    start_time: datetime | None = None,
    n_points: int = 35,
    heading_deg: float = 90.0,
    speed_kn: float = 350.0,
    dt_s: float = 60.0,
) -> list[dict[str, Any]]:
    """Generate a straight constant-velocity tanker cruise track (0 reversals)."""
    t0 = start_time or datetime(2026, 12, 1, 10, 0, tzinfo=UTC)
    spd_mps = speed_kn * 0.5144444444444445
    hdg_rad = math.radians(heading_deg)
    pts: list[dict[str, Any]] = []
    for i in range(n_points):
        dist = i * dt_s * spd_mps
        lat, lon = enu_to_latlon(
            dist * math.sin(hdg_rad), dist * math.cos(hdg_rad), ref_lat, ref_lon
        )
        ev_t = t0 + timedelta(seconds=i * dt_s)
        pts.append(
            {
                "icao24": icao24,
                "callsign": callsign,
                "aircraft_type": aircraft_type,
                "is_military": True,
                "event_time": ev_t,
                "ingested_at": ev_t,
                "lat": lat,
                "lon": lon,
                "alt_baro_ft": alt_ft,
                "gs_kn": speed_kn,
                "track_deg": heading_deg,
            }
        )
    return pts


def build_isr_loiter_track(
    *,
    icao24: str = "ae0101",
    callsign: str = "HOMER11",
    aircraft_type: str = "RC135",
    center_lat: float = 26.57,
    center_lon: float = 56.25,
    rx_m: float = 22_000.0,
    ry_m: float = 10_000.0,
    n_points: int = 36,
    n_orbits: float = 2.0,
    start_time: datetime | None = None,
    dt_s: float = 60.0,
) -> list[dict[str, Any]]:
    """Generate an RC-135 oval ISR loiter orbit centered near an AOI."""
    t0 = start_time or datetime(2026, 12, 1, 11, 0, tzinfo=UTC)
    pts: list[dict[str, Any]] = []
    for i in range(n_points):
        theta = (2.0 * math.pi * n_orbits * i) / max(1, n_points - 1)
        east_m = rx_m * math.cos(theta)
        north_m = ry_m * math.sin(theta)
        de = -rx_m * math.sin(theta)
        dn = ry_m * math.cos(theta)
        hdg = math.degrees(math.atan2(de, dn)) % 360.0
        lat, lon = enu_to_latlon(east_m, north_m, center_lat, center_lon)
        ev_t = t0 + timedelta(seconds=i * dt_s)
        pts.append(
            {
                "icao24": icao24,
                "callsign": callsign,
                "aircraft_type": aircraft_type,
                "is_military": True,
                "event_time": ev_t,
                "ingested_at": ev_t,
                "lat": lat,
                "lon": lon,
                "alt_baro_ft": 31_000.0,
                "gs_kn": 310.0,
                "track_deg": hdg,
            }
        )
    return pts


def build_gps_spoofed_cluster(
    *,
    ref_lat: float = 26.55,
    ref_lon: float = 56.25,
    n_aircraft: int = 3,
    jump_east_m: float = 45_000.0,
    jump_north_m: float = 25_000.0,
    start_time: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Generate multi-aircraft simultaneous >3.5-sigma Kalman jump cluster."""
    t0 = start_time or datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    tracks: dict[str, list[dict[str, Any]]] = {}
    for a_idx in range(n_aircraft):
        icao = f"sp00{a_idx:02x}"
        base_e = a_idx * 500.0
        base_n = a_idx * 500.0
        pts: list[dict[str, Any]] = []
        for step in range(6):
            ev_t = t0 + timedelta(seconds=step * 20)
            if step == 4:
                east_m = base_e + jump_east_m
                north_m = base_n + jump_north_m
            else:
                east_m = base_e + step * 4_500.0
                north_m = base_n
            lat, lon = enu_to_latlon(east_m, north_m, ref_lat, ref_lon)
            pts.append(
                {
                    "icao24": icao,
                    "callsign": f"SPOOF{a_idx}",
                    "aircraft_type": "C17",
                    "is_military": True,
                    "event_time": ev_t,
                    "ingested_at": ev_t,
                    "lat": lat,
                    "lon": lon,
                    "alt_baro_ft": 30_000.0,
                    "gs_kn": 435.0,
                    "track_deg": 90.0,
                }
            )
        tracks[icao] = pts
    return tracks


def build_sar_cfar_scene(
    *,
    height: int = 96,
    width: int = 96,
    bbox: tuple[float, float, float, float] = (56.0, 26.2, 56.25, 26.45),
    target_pixels: Sequence[tuple[int, int]] = ((30, 30), (65, 65)),
    bg_level: float = 20.0,
    target_val: float = 240.0,
) -> tuple[NDArray[np.float64], list[tuple[float, float]]]:
    """Generate a uniform water SAR grid with bright point targets and exact lat/lon."""
    min_lon, min_lat, max_lon, max_lat = bbox
    grid = np.full((height, width), bg_level, dtype=np.float64)
    rng = np.random.default_rng(7)
    grid += rng.uniform(-1.5, 1.5, size=(height, width))
    grid = np.clip(grid, 1.0, 255.0)
    coords: list[tuple[float, float]] = []
    for r, c in target_pixels:
        grid[r, c] = target_val
        lat = max_lat - (r / max(1, height - 1)) * (max_lat - min_lat)
        lon = min_lon + (c / max(1, width - 1)) * (max_lon - min_lon)
        coords.append((lat, lon))
    return grid, coords


def build_sample_omm_pair(
    *,
    norad_id: int = 55001,
    sat_name: str = "SENTINEL-TEST-1",
    epoch_prev: str = "2026-12-01T00:00:00.000000",
    epoch_curr: str = "2026-12-02T00:00:00.000000",
    mean_motion_prev: float = 14.5919,
    mean_motion_curr: float = 14.5400,
    inclination_prev: float = 98.18,
    inclination_curr: float = 98.18,
    ecc_prev: float = 0.00014,
    ecc_curr: float = 0.00014,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Build deterministic CelesTrak-style GP/OMM element pairs."""
    prev = {
        "OBJECT_NAME": sat_name,
        "NORAD_CAT_ID": norad_id,
        "EPOCH": epoch_prev,
        "MEAN_MOTION": mean_motion_prev,
        "ECCENTRICITY": ecc_prev,
        "INCLINATION": inclination_prev,
        "BSTAR": 0.00005,
    }
    curr = {
        "OBJECT_NAME": sat_name,
        "NORAD_CAT_ID": norad_id,
        "EPOCH": epoch_curr,
        "MEAN_MOTION": mean_motion_curr,
        "ECCENTRICITY": ecc_curr,
        "INCLINATION": inclination_curr,
        "BSTAR": 0.00005,
    }
    return prev, curr


__all__ = [
    "build_gps_spoofed_cluster",
    "build_isr_loiter_track",
    "build_sample_omm_pair",
    "build_sar_cfar_scene",
    "build_straight_cruise_track",
    "build_tanker_racetrack_track",
    "latlon_to_enu_m",
    "make_sha256_id",
]
