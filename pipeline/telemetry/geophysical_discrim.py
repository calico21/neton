"""Geophysical tectonic-vs-surface-blast discrimination for Neton v4.

Embeds simplified major tectonic plate boundary polylines (Alpine-Himalayan,
Pacific Ring of Fire, Red Sea / East African Rift, Mid-Atlantic, Caribbean / Cuba,
Anatolian) and enforces the hard physical invariant:

    depth_km > 15.0  ==>  surface_blast_candidate = False,
                          blast_score = 0.0,
                          reason = "DEEP_TECTONIC_NATURAL"
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from pipeline.signals.connectors._common import (
    USER_AGENT,
    as_utc,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
)
from pipeline.signals.connectors.geophysical import USGS_FDSN_URL

_EARTH_RADIUS_KM = 6371.0088
_BLAST_TYPE_TOKENS = (
    "explosion",
    "quarry",
    "mining",
    "chemical",
    "sonic boom",
    "collapse",
    "blast",
)

# Simplified major tectonic plate boundary polyline segments: list of (lat, lon)
TECTONIC_BOUNDARIES: dict[str, list[tuple[float, float]]] = {
    "alpine_himalayan": [
        (36.0, -5.5),
        (36.8, 3.0),
        (38.0, 15.5),
        (37.5, 22.0),
        (36.0, 29.0),
        (38.5, 43.0),
        (36.0, 52.0),
        (28.0, 56.5),
        (25.5, 65.0),
        (34.0, 74.0),
        (29.0, 84.0),
        (27.5, 95.0),
        (18.0, 96.0),
        (-2.0, 100.0),
        (-8.5, 115.0),
    ],
    "pacific_ring_of_fire": [
        (-45.0, 167.0),
        (-36.0, 178.0),
        (-20.0, -174.0),
        (-5.0, 152.0),
        (5.0, 127.0),
        (14.5, 121.0),
        (23.5, 121.5),
        (31.0, 132.0),
        (36.0, 141.5),
        (43.0, 146.0),
        (52.0, 159.0),
        (55.0, 175.0),
        (53.0, -165.0),
        (60.0, -148.0),
        (54.0, -133.0),
        (45.0, -125.0),
        (37.5, -122.5),
        (32.5, -116.5),
        (20.0, -105.0),
        (14.0, -92.0),
        (8.5, -83.5),
        (-1.0, -80.5),
        (-15.0, -76.0),
        (-30.0, -72.0),
        (-45.0, -75.0),
    ],
    "red_sea_east_african_rift": [
        (32.0, 35.5),
        (29.5, 34.9),
        (27.5, 34.0),
        (22.0, 37.5),
        (15.0, 41.5),
        (12.5, 43.5),
        (12.0, 48.0),
        (13.5, 53.0),
        (9.0, 40.0),
        (2.0, 36.5),
        (-6.0, 35.0),
        (-15.0, 35.5),
        (-22.0, 35.0),
    ],
    "mid_atlantic": [
        (78.0, 8.0),
        (65.0, -18.0),
        (54.0, -35.0),
        (40.0, -30.0),
        (28.0, -43.0),
        (15.0, -45.0),
        (0.0, -25.0),
        (-15.0, -14.0),
        (-35.0, -16.0),
        (-54.0, -2.0),
    ],
    "caribbean_cuba": [
        (16.0, -88.0),
        (18.5, -82.0),
        (19.6, -75.5),
        (19.8, -71.0),
        (19.0, -66.0),
        (15.5, -60.5),
        (11.0, -61.0),
        (10.5, -68.0),
        (11.5, -74.5),
        (9.5, -79.5),
    ],
    "anatolian": [
        (39.0, 26.0),
        (40.5, 29.0),
        (40.8, 33.5),
        (40.2, 38.0),
        (39.5, 41.0),
        (37.2, 37.0),
        (36.2, 36.0),
    ],
}


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * _EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


def _point_to_segment_km(
    lat: float,
    lon: float,
    lat1: float,
    lon1: float,
    lat2: float,
    lon2: float,
) -> float:
    """Minimum distance in km from point to polyline segment via 3D unit-sphere vectors."""
    def _to_vec(la: float, lo: float) -> tuple[float, float, float]:
        r_la, r_lo = math.radians(la), math.radians(lo)
        cos_la = math.cos(r_la)
        return (cos_la * math.cos(r_lo), cos_la * math.sin(r_lo), math.sin(r_la))

    p = _to_vec(lat, lon)
    a = _to_vec(lat1, lon1)
    b = _to_vec(lat2, lon2)
    ab = (b[0] - a[0], b[1] - a[1], b[2] - a[2])
    ap = (p[0] - a[0], p[1] - a[1], p[2] - a[2])
    ab2 = ab[0] * ab[0] + ab[1] * ab[1] + ab[2] * ab[2]
    if ab2 <= 1e-12:
        return _haversine_km(lat, lon, lat1, lon1)
    t = (ap[0] * ab[0] + ap[1] * ab[1] + ap[2] * ab[2]) / ab2
    t = max(0.0, min(1.0, t))
    q = (a[0] + t * ab[0], a[1] + t * ab[1], a[2] + t * ab[2])
    q_norm = math.sqrt(q[0] * q[0] + q[1] * q[1] + q[2] * q[2])
    dot = max(-1.0, min(1.0, (p[0] * q[0] + p[1] * q[1] + p[2] * q[2]) / q_norm))
    return _EARTH_RADIUS_KM * math.acos(dot)


def nearest_plate_boundary(lat: float, lon: float) -> tuple[float, str]:
    """Return ``(distance_km, boundary_name)`` to the nearest simplified plate boundary."""
    best_dist = float("inf")
    best_name = "unknown"
    for name, pts in TECTONIC_BOUNDARIES.items():
        for i in range(len(pts) - 1):
            d = _point_to_segment_km(
                lat, lon, pts[i][0], pts[i][1], pts[i + 1][0], pts[i + 1][1]
            )
            if d < best_dist:
                best_dist = d
                best_name = name
    return round(best_dist, 2), best_name


def distance_to_plate_boundary_km(lat: float, lon: float) -> float:
    """Compute great-circle distance in km to nearest embedded tectonic plate boundary."""
    dist, _ = nearest_plate_boundary(lat, lon)
    return dist


def _parse_iso_utc(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return as_utc(raw)
    s = str(raw).strip()
    if not s:
        return None
    try:
        return as_utc(datetime.fromisoformat(s.replace("Z", "+00:00")))
    except ValueError:
        return None


def _min_industrial_distance_km(
    lat: float,
    lon: float,
    industrial_zones: list[dict[str, Any]] | None,
) -> float | None:
    if not industrial_zones:
        return None
    best: float | None = None
    for z in industrial_zones:
        if not isinstance(z, dict):
            continue
        try:
            z_lat = float(z["lat"])
            z_lon = float(z["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        d = _haversine_km(lat, lon, z_lat, z_lon)
        if best is None or d < best:
            best = d
    return round(best, 2) if best is not None else None


def _count_rapid_shallow_cluster(
    event: dict[str, Any],
    nearby_events: list[dict[str, Any]] | None,
    *,
    radius_km: float = 30.0,
    window_hours: float = 6.0,
) -> int:
    if not nearby_events:
        return 0
    try:
        lat = float(event["lat"])
        lon = float(event["lon"])
    except (KeyError, TypeError, ValueError):
        return 0
    ev_id = str(event.get("id") or "")
    ev_dt = _parse_iso_utc(event.get("event_time"))
    count = 0
    for oth in nearby_events:
        if not isinstance(oth, dict):
            continue
        if ev_id and str(oth.get("id") or "") == ev_id:
            continue
        d_raw = oth.get("depth_km")
        if d_raw is None or float(d_raw) > 5.0:
            continue
        try:
            o_lat = float(oth["lat"])
            o_lon = float(oth["lon"])
        except (KeyError, TypeError, ValueError):
            continue
        if _haversine_km(lat, lon, o_lat, o_lon) > radius_km:
            continue
        if ev_dt is not None:
            o_dt = _parse_iso_utc(oth.get("event_time"))
            if o_dt is not None and abs((ev_dt - o_dt).total_seconds()) / 3600.0 > window_hours:
                continue
        count += 1
    return count


def discriminate_surface_blast(
    event: dict[str, Any],
    *,
    nearby_events: list[dict[str, Any]] | None = None,
    industrial_zones: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Discriminate potential surface/industrial blasts from natural tectonic earthquakes.

    Hard physical invariant:
        If ``depth_km > 15.0``, ALWAYS returns:
        ``surface_blast_candidate=False``, ``blast_score=0.0``,
        ``reason="DEEP_TECTONIC_NATURAL"``.
    """
    depth_raw = event.get("depth_km")
    depth_km = float(depth_raw) if depth_raw is not None else None
    ev_type = str(event.get("event_type") or "earthquake").strip().lower()
    is_labeled_blast = any(tok in ev_type for tok in _BLAST_TYPE_TOKENS)

    lat_raw = event.get("lat")
    lon_raw = event.get("lon")
    plate_dist_km: float | None = None
    nearest_boundary: str | None = None
    ind_dist_km: float | None = None
    local_solar_hour: float | None = None
    daytime_window = False

    if lat_raw is not None and lon_raw is not None:
        lat = float(lat_raw)
        lon = float(lon_raw)
        plate_dist_km, nearest_boundary = nearest_plate_boundary(lat, lon)
        ind_dist_km = _min_industrial_distance_km(lat, lon, industrial_zones)
        ev_dt = _parse_iso_utc(event.get("event_time"))
        if ev_dt is not None:
            utc_h = ev_dt.hour + ev_dt.minute / 60.0
            local_solar_hour = round((utc_h + lon / 15.0) % 24.0, 2)
            daytime_window = 7.0 <= local_solar_hour <= 19.0

    # HARD PHYSICAL INVARIANT: deep earthquakes can never be surface blasts
    if depth_km is not None and depth_km > 15.0:
        return {
            "surface_blast_candidate": False,
            "blast_score": 0.0,
            "reason": "DEEP_TECTONIC_NATURAL",
            "depth_km": depth_km,
            "plate_distance_km": plate_dist_km,
            "nearest_boundary": nearest_boundary,
            "local_solar_hour": local_solar_hour,
            "daytime_window": daytime_window,
            "industrial_distance_km": ind_dist_km,
            "shallow_cluster_count": 0,
            "is_labeled_blast": is_labeled_blast,
            "factors": {"depth_gate": "REJECTED_GT_15KM"},
        }

    if depth_km is None and not is_labeled_blast:
        return {
            "surface_blast_candidate": False,
            "blast_score": 0.0,
            "reason": "DEPTH_UNKNOWN",
            "depth_km": None,
            "plate_distance_km": plate_dist_km,
            "nearest_boundary": nearest_boundary,
            "local_solar_hour": local_solar_hour,
            "daytime_window": daytime_window,
            "industrial_distance_km": ind_dist_km,
            "shallow_cluster_count": 0,
            "is_labeled_blast": False,
            "factors": {},
        }

    cluster_cnt = _count_rapid_shallow_cluster(event, nearby_events)

    # Moderate shallow depth (5..15 km): natural crustal unless explicitly labeled
    if depth_km is not None and depth_km > 5.0:
        score = 0.70 if is_labeled_blast else round(min(0.25, 0.05 + 0.04 * cluster_cnt), 4)
        return {
            "surface_blast_candidate": is_labeled_blast,
            "blast_score": score,
            "reason": "LABELED_BLAST" if is_labeled_blast else "CRUSTAL_TECTONIC",
            "depth_km": depth_km,
            "plate_distance_km": plate_dist_km,
            "nearest_boundary": nearest_boundary,
            "local_solar_hour": local_solar_hour,
            "daytime_window": daytime_window,
            "industrial_distance_km": ind_dist_km,
            "shallow_cluster_count": cluster_cnt,
            "is_labeled_blast": is_labeled_blast,
            "factors": {"depth_band": "5_TO_15_KM"},
        }

    # Shallow (depth_km <= 5.0) or labeled surface blast: multi-factor scoring
    # 1. Depth factor (0.0 .. 0.30)
    if depth_km is not None:
        depth_factor = 0.30 if depth_km <= 1.0 else (0.24 if depth_km <= 2.5 else 0.16)
    else:
        depth_factor = 0.15

    # 2. Intraplate distance factor (0.0 .. 0.25): farther from plate boundary => higher
    if plate_dist_km is None:
        plate_factor = 0.05
    elif plate_dist_km >= 350.0:
        plate_factor = 0.25
    elif plate_dist_km >= 150.0:
        plate_factor = 0.18
    elif plate_dist_km >= 75.0:
        plate_factor = 0.08
    else:
        plate_factor = 0.0

    # 3. Daytime local solar window factor (0.0 .. 0.15)
    solar_factor = 0.15 if daytime_window else 0.0

    # 4. Industrial / facility proximity factor (0.0 .. 0.20)
    if ind_dist_km is not None:
        if ind_dist_km <= 5.0:
            ind_factor = 0.20
        elif ind_dist_km <= 20.0:
            ind_factor = 0.14
        elif ind_dist_km <= 50.0:
            ind_factor = 0.06
        else:
            ind_factor = 0.0
    else:
        ind_factor = 0.0

    # 5. Rapid shallow cluster factor (0.0 .. 0.15)
    cluster_factor = min(0.15, 0.05 * cluster_cnt)

    # 6. Catalog label bonus (0.35)
    label_factor = 0.35 if is_labeled_blast else 0.0

    blast_score = round(
        min(
            1.0,
            depth_factor
            + plate_factor
            + solar_factor
            + ind_factor
            + cluster_factor
            + label_factor,
        ),
        4,
    )
    is_candidate = is_labeled_blast or blast_score >= 0.50
    if is_labeled_blast:
        reason = "LABELED_SURFACE_BLAST"
    elif is_candidate:
        reason = "SHALLOW_INTRAPLATE_CANDIDATE"
    else:
        reason = "SHALLOW_TECTONIC_LIKELY"

    return {
        "surface_blast_candidate": is_candidate,
        "blast_score": blast_score,
        "reason": reason,
        "depth_km": depth_km,
        "plate_distance_km": plate_dist_km,
        "nearest_boundary": nearest_boundary,
        "local_solar_hour": local_solar_hour,
        "daytime_window": daytime_window,
        "industrial_distance_km": ind_dist_km,
        "shallow_cluster_count": cluster_cnt,
        "is_labeled_blast": is_labeled_blast,
        "factors": {
            "depth_factor": depth_factor,
            "plate_factor": plate_factor,
            "solar_factor": solar_factor,
            "industrial_factor": ind_factor,
            "cluster_factor": cluster_factor,
            "label_factor": label_factor,
        },
    }


def fetch_live_seismic_discriminated(
    bbox: list[float] | tuple[float, float, float, float],
    *,
    days_back: int = 7,
    min_mag: float = 2.0,
    industrial_zones: list[dict[str, Any]] | None = None,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Fetch live USGS FDSN seismic events inside ``bbox`` and discriminate surface blasts."""
    if len(bbox) != 4:
        return {"status": "INVALID_BBOX", "events": [], "blast_candidates": []}
    if cb_is_open("usgs_fdsn_v4"):
        return {"status": "CIRCUIT_OPEN", "events": [], "blast_candidates": []}

    end_utc = datetime.now(UTC)
    start_utc = end_utc - timedelta(days=max(1, int(days_back)))
    try:
        resp = httpx.get(
            USGS_FDSN_URL,
            params={
                "format": "geojson",
                "starttime": start_utc.strftime("%Y-%m-%dT%H:%M:%S"),
                "endtime": end_utc.strftime("%Y-%m-%dT%H:%M:%S"),
                "minlatitude": float(bbox[1]),
                "maxlatitude": float(bbox[3]),
                "minlongitude": float(bbox[0]),
                "maxlongitude": float(bbox[2]),
                "minmagnitude": float(min_mag),
                "limit": 200,
            },
            headers={"User-Agent": USER_AGENT},
            timeout=timeout_s,
        )
        resp.raise_for_status()
        feats = (resp.json() or {}).get("features") or []
        raw_events: list[dict[str, Any]] = []
        for ft in feats:
            if not isinstance(ft, dict):
                continue
            props = ft.get("properties") or {}
            coords = (ft.get("geometry") or {}).get("coordinates") or []
            t_ms = props.get("time")
            ev_dt = (
                datetime.fromtimestamp(float(t_ms) / 1000.0, tz=UTC).isoformat()
                if t_ms is not None
                else None
            )
            raw_events.append(
                {
                    "id": f"usgs:{ft.get('id')}",
                    "event_time": ev_dt,
                    "mag": float(props["mag"]) if props.get("mag") is not None else None,
                    "depth_km": (
                        float(coords[2])
                        if len(coords) >= 3 and coords[2] is not None
                        else None
                    ),
                    "lat": float(coords[1]) if len(coords) >= 2 else None,
                    "lon": float(coords[0]) if len(coords) >= 2 else None,
                    "place": str(props.get("place") or ""),
                    "event_type": str(props.get("type") or "earthquake"),
                }
            )
        cb_record_ok("usgs_fdsn_v4")
    except Exception as exc:
        cb_record_fail("usgs_fdsn_v4")
        return {
            "status": f"DEGRADED:{type(exc).__name__}",
            "events": [],
            "blast_candidates": [],
        }

    discriminated: list[dict[str, Any]] = []
    candidates: list[dict[str, Any]] = []
    deep_natural = 0
    for ev in raw_events:
        verdict = discriminate_surface_blast(
            ev, nearby_events=raw_events, industrial_zones=industrial_zones
        )
        merged = {**ev, **verdict}
        discriminated.append(merged)
        if verdict["surface_blast_candidate"]:
            candidates.append(merged)
        elif verdict["reason"] == "DEEP_TECTONIC_NATURAL":
            deep_natural += 1

    return {
        "status": "OK",
        "fetched_at_utc": end_utc.isoformat(),
        "bbox": [float(x) for x in bbox],
        "total_events": len(discriminated),
        "deep_natural_rejected": deep_natural,
        "blast_candidate_count": len(candidates),
        "events": discriminated,
        "blast_candidates": candidates,
    }
