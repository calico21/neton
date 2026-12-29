"""Maritime AIS kinematics, strict bitemporal dead-reckoning, and chokepoint queues.

Consumes Silver Parquet stores (``data/silver/ais_positions``, ``data/silver/digitraffic_ais``)
or normalized AIS point dicts. Guarantees strict causal visibility:
``event_time <= target_time_utc AND ingested_at <= ingested_before_utc``.
"""

from __future__ import annotations

import hashlib
import math
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import h3
import pyarrow.parquet as pq

from pipeline.contracts_v4 import (
    BackfillMode,
    KinematicAnomaly,
    KinematicAnomalyType,
    require_utc,
)
from pipeline.spatial import EARTH_RADIUS_M, haversine_m

KNOTS_TO_MPS = 0.5144444444444445

DEFAULT_CHOKEPOINTS: tuple[dict[str, Any], ...] = (
    {
        "aoi_id": "hormuz_gulf",
        "name": "Strait of Hormuz",
        "lat": 26.5667,
        "lon": 56.2500,
        "radius_km": 90.0,
        "bbox": [55.20, 25.60, 57.20, 27.30],
    },
    {
        "aoi_id": "suez_red_sea",
        "name": "Suez Canal & Bab el-Mandeb",
        "lat": 29.9668,
        "lon": 32.5498,
        "radius_km": 80.0,
        "bbox": [32.00, 12.20, 44.20, 31.60],
    },
    {
        "aoi_id": "bab_el_mandeb",
        "name": "Bab el-Mandeb Strait",
        "lat": 12.5833,
        "lon": 43.3333,
        "radius_km": 80.0,
        "bbox": [42.60, 11.90, 44.10, 13.40],
    },
    {
        "aoi_id": "malacca_strait",
        "name": "Strait of Malacca",
        "lat": 2.5000,
        "lon": 101.5000,
        "radius_km": 120.0,
        "bbox": [99.80, 1.10, 104.20, 3.80],
    },
    {
        "aoi_id": "taiwan_strait",
        "name": "Taiwan Strait",
        "lat": 24.0000,
        "lon": 119.5000,
        "radius_km": 150.0,
        "bbox": [117.50, 21.80, 122.80, 26.20],
    },
    {
        "aoi_id": "gibraltar_wmed",
        "name": "Strait of Gibraltar",
        "lat": 35.9500,
        "lon": -5.6000,
        "radius_km": 75.0,
        "bbox": [-6.40, 35.40, -4.60, 36.60],
    },
    {
        "aoi_id": "baltic_ais",
        "name": "Baltic Sea (Gulf of Finland)",
        "lat": 60.0000,
        "lon": 24.5000,
        "radius_km": 150.0,
        "bbox": [18.50, 58.50, 29.00, 66.00],
    },
)


def _parse_utc(value: Any, *, field_name: str = "timestamp") -> datetime:
    if isinstance(value, datetime):
        out = require_utc(value, field_name=field_name)
        assert out is not None
        return out
    if isinstance(value, (int, float)):
        return datetime.fromtimestamp(float(value), tz=UTC)
    if isinstance(value, str):
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        out = require_utc(dt, field_name=field_name)
        assert out is not None
        return out
    raise ValueError(f"Unsupported timestamp for {field_name}: {value!r}")


def _to_float(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _h3_r5_int(lat: float, lon: float) -> int:
    return int(h3.str_to_int(h3.latlng_to_cell(lat, lon, 5)))


def _anomaly_id(prefix: str, key: str) -> str:
    return f"{prefix}_{hashlib.sha256(f'{prefix}:{key}'.encode()).hexdigest()[:20]}"


def _destination_point(
    lat_deg: float, lon_deg: float, bearing_deg: float, dist_m: float
) -> tuple[float, float]:
    """Spherical forward great-circle propagation on WGS-84 mean radius."""
    if dist_m <= 0.0:
        return lat_deg, lon_deg
    phi1 = math.radians(lat_deg)
    lam1 = math.radians(lon_deg)
    brng = math.radians(bearing_deg)
    delta = dist_m / EARTH_RADIUS_M
    sin_phi2 = math.sin(phi1) * math.cos(delta) + math.cos(phi1) * math.sin(delta) * math.cos(brng)
    phi2 = math.asin(max(-1.0, min(1.0, sin_phi2)))
    lam2 = lam1 + math.atan2(
        math.sin(brng) * math.sin(delta) * math.cos(phi1),
        math.cos(delta) - math.sin(phi1) * math.sin(phi2),
    )
    lat2 = max(-90.0, min(90.0, math.degrees(phi2)))
    lon2 = ((math.degrees(lam2) + 180.0) % 360.0) - 180.0
    return lat2, lon2


def _initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dl = math.radians(lon2 - lon1)
    y = math.sin(dl) * math.cos(p2)
    x = math.cos(p1) * math.sin(p2) - math.sin(p1) * math.cos(p2) * math.cos(dl)
    return math.degrees(math.atan2(y, x)) % 360.0


def _normalize_ais_point(raw: dict[str, Any]) -> dict[str, Any] | None:
    mmsi = str(raw.get("mmsi") or "").strip()
    lat = _to_float(raw.get("lat"))
    lon = _to_float(raw.get("lon"))
    if not mmsi or lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None
    ts_raw = raw.get("event_time") or raw.get("timestamp")
    if ts_raw is None:
        return None
    event_time = _parse_utc(ts_raw, field_name="event_time")
    ing_raw = raw.get("ingested_at")
    ingested_at = (
        _parse_utc(ing_raw, field_name="ingested_at") if ing_raw is not None else event_time
    )
    sog = _to_float(raw.get("sog_kn") if "sog_kn" in raw else raw.get("sog"))
    cog = _to_float(raw.get("cog_deg") if "cog_deg" in raw else raw.get("cog"))
    hdg_raw = raw.get("true_heading_deg") if "true_heading_deg" in raw else raw.get("heading")
    hdg = _to_float(hdg_raw)
    return {
        "mmsi": mmsi,
        "ship_name": str(raw.get("ship_name") or "").strip(),
        "event_time": event_time,
        "ingested_at": ingested_at,
        "lat": lat,
        "lon": lon,
        "sog_kn": sog,
        "cog_deg": cog,
        "true_heading_deg": hdg,
        "nav_status": raw.get("nav_status"),
        "source_id": str(raw.get("source_id") or ""),
        "artifact_id": str(raw.get("artifact_id") or "")[:64],
    }


def reconstruct_ais_tracks(
    rows: list[dict[str, Any]] | dict[str, list[dict[str, Any]]],
    *,
    ingested_before_utc: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Normalize and sort AIS reports into per-MMSI chronological tracks."""
    t_k = require_utc(ingested_before_utc, field_name="ingested_before_utc")
    raw_iter: list[dict[str, Any]] = []
    if isinstance(rows, dict):
        for mmsi_key, pts in rows.items():
            for p in pts:
                if "mmsi" not in p:
                    cp = dict(p)
                    cp["mmsi"] = mmsi_key
                    raw_iter.append(cp)
                else:
                    raw_iter.append(p)
    else:
        raw_iter = list(rows)

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw in raw_iter:
        norm = _normalize_ais_point(raw)
        if norm is None:
            continue
        if t_k is not None and norm["ingested_at"] > t_k:
            continue
        grouped[norm["mmsi"]].append(norm)

    tracks: dict[str, list[dict[str, Any]]] = {}
    for mmsi, pts in grouped.items():
        pts.sort(key=lambda r: (r["event_time"], r["ingested_at"]))
        deduped: list[dict[str, Any]] = []
        for p in pts:
            if deduped and deduped[-1]["event_time"] == p["event_time"]:
                deduped[-1] = p
            else:
                deduped.append(p)
        tracks[mmsi] = deduped
    return tracks


def load_ais_tracks_from_silver(
    silver_dirs: list[Path] | None = None,
    *,
    max_files_per_dir: int = 30,
    ingested_before_utc: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Load real AIS tracks from ``ais_positions`` and ``digitraffic_ais`` Silver stores."""
    dirs = silver_dirs or [
        Path("data/silver/ais_positions"),
        Path("data/silver/digitraffic_ais"),
    ]
    want_cols = [
        "mmsi",
        "ship_name",
        "event_time",
        "ingested_at",
        "lat",
        "lon",
        "sog_kn",
        "cog_deg",
        "true_heading_deg",
        "nav_status",
        "source_id",
        "artifact_id",
    ]
    rows: list[dict[str, Any]] = []
    for sdir in dirs:
        if not sdir.exists():
            continue
        files = sorted(sdir.rglob("*.parquet"))
        selected = files[-max_files_per_dir:] if max_files_per_dir > 0 else files
        for fpath in selected:
            avail = set(pq.read_schema(fpath).names)
            tbl = pq.read_table(fpath, columns=[c for c in want_cols if c in avail])
            rows.extend(tbl.to_pylist())
    return reconstruct_ais_tracks(rows, ingested_before_utc=ingested_before_utc)


def dead_reckon_ais_position(
    track_points: list[dict[str, Any]],
    target_time_utc: datetime,
    *,
    ingested_before_utc: datetime | None = None,
    max_extrapolation_hours: float = 12.0,
) -> tuple[float, float] | None:
    """Strictly causal bitemporal dead-reckoning to ``target_time_utc``.

    Only considers points with ``event_time <= target_time_utc`` AND
    ``ingested_at <= ingested_before_utc`` (when supplied). Never uses future fixes.
    """
    t_v = require_utc(target_time_utc, field_name="target_time_utc")
    t_k = require_utc(ingested_before_utc, field_name="ingested_before_utc")
    assert t_v is not None

    causal: list[dict[str, Any]] = []
    for raw in track_points:
        norm = _normalize_ais_point(raw)
        if norm is None:
            continue
        if norm["event_time"] > t_v:
            continue
        if t_k is not None and norm["ingested_at"] > t_k:
            continue
        causal.append(norm)

    if not causal:
        return None
    causal.sort(key=lambda r: (r["event_time"], r["ingested_at"]))
    last = causal[-1]
    dt_s = (t_v - last["event_time"]).total_seconds()
    if dt_s < 0.0 or dt_s > max_extrapolation_hours * 3600.0:
        return None
    if dt_s == 0.0:
        return float(last["lat"]), float(last["lon"])

    sog_kn = last["sog_kn"]
    cog_deg = last["cog_deg"] if last["cog_deg"] is not None else last["true_heading_deg"]

    if (sog_kn is None or cog_deg is None) and len(causal) >= 2:
        prev = causal[-2]
        seg_dt = (last["event_time"] - prev["event_time"]).total_seconds()
        if seg_dt > 0.0:
            seg_dist = haversine_m(prev["lat"], prev["lon"], last["lat"], last["lon"])
            if sog_kn is None:
                sog_kn = (seg_dist / seg_dt) / KNOTS_TO_MPS
            if cog_deg is None and seg_dist > 1.0:
                cog_deg = _initial_bearing_deg(prev["lat"], prev["lon"], last["lat"], last["lon"])

    if sog_kn is None or cog_deg is None or sog_kn <= 0.05:
        return float(last["lat"]), float(last["lon"])

    dist_m = max(0.0, sog_kn * KNOTS_TO_MPS * dt_s)
    return _destination_point(
        float(last["lat"]), float(last["lon"]), float(cog_deg) % 360.0, dist_m
    )


def _point_in_bbox(lat: float, lon: float, bbox: list[float] | tuple[float, ...]) -> bool:
    min_lon, min_lat, max_lon, max_lat = (float(x) for x in bbox)
    return min_lat <= lat <= max_lat and min_lon <= lon <= max_lon


def _match_aoi_for_point(
    lat: float,
    lon: float,
    aois: list[dict[str, Any]],
) -> str | None:
    for aoi in aois:
        aid = str(aoi.get("aoi_id") or aoi.get("name") or "unknown")
        bbox = aoi.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            if _point_in_bbox(lat, lon, bbox):
                return aid
        elif "lat" in aoi and "lon" in aoi:
            rad_km = float(aoi.get("radius_km", 100.0))
            if haversine_m(lat, lon, float(aoi["lat"]), float(aoi["lon"])) / 1000.0 <= rad_km:
                return aid
    return None


def detect_ais_dark_gaps(
    tracks: dict[str, list[dict[str, Any]]] | list[dict[str, Any]],
    aois: list[dict[str, Any]],
    *,
    min_gap_hours: float = 4.0,
    ingested_before_utc: datetime | None = None,
) -> list[KinematicAnomaly]:
    """Detect suspicious AIS silence gaps ``>= min_gap_hours`` inside tracked AOIs."""
    norm_tracks = reconstruct_ais_tracks(tracks, ingested_before_utc=ingested_before_utc)
    anomalies: list[KinematicAnomaly] = []

    for mmsi, pts in norm_tracks.items():
        if len(pts) < 2:
            continue
        for i in range(1, len(pts)):
            p0, p1 = pts[i - 1], pts[i]
            gap_h = (p1["event_time"] - p0["event_time"]).total_seconds() / 3600.0
            if gap_h < min_gap_hours:
                continue
            mid_lat = 0.5 * (float(p0["lat"]) + float(p1["lat"]))
            mid_lon = 0.5 * (float(p0["lon"]) + float(p1["lon"]))
            aoi_id = (
                _match_aoi_for_point(mid_lat, mid_lon, aois)
                or _match_aoi_for_point(float(p0["lat"]), float(p0["lon"]), aois)
                or _match_aoi_for_point(float(p1["lat"]), float(p1["lon"]), aois)
            )
            if aoi_id is None:
                continue

            dist_km = haversine_m(p0["lat"], p0["lon"], p1["lat"], p1["lon"]) / 1000.0
            implied_kn = (dist_km * 1000.0 / max(1.0, gap_h * 3600.0)) / KNOTS_TO_MPS

            dr_err_km: float | None = None
            dr_pos = dead_reckon_ais_position(
                pts[:i],
                p1["event_time"],
                ingested_before_utc=ingested_before_utc,
                max_extrapolation_hours=max(24.0, gap_h + 1.0),
            )
            if dr_pos is not None:
                dr_err_m = haversine_m(dr_pos[0], dr_pos[1], p1["lat"], p1["lon"])
                dr_err_km = round(dr_err_m / 1000.0, 2)

            severity = min(
                1.0,
                max(
                    0.35,
                    0.3
                    + 0.04 * min(gap_h, 12.0)
                    + (0.2 if (dr_err_km is not None and dr_err_km > 25.0) else 0.0),
                ),
            )
            ev_t: datetime = p1["event_time"]
            ing_t: datetime = max(p0["ingested_at"], p1["ingested_at"])
            anomalies.append(
                KinematicAnomaly(
                    anomaly_id=_anomaly_id(
                        "ais_dark", f"{mmsi}:{p0['event_time'].isoformat()}:{ev_t.isoformat()}"
                    ),
                    anomaly_type=KinematicAnomalyType.AIS_DARK_GAP,
                    aoi_id=aoi_id,
                    track_id=mmsi,
                    severity=round(severity, 3),
                    event_time=ev_t,
                    ingested_at=ing_t,
                    lat=round(mid_lat, 5),
                    lon=round(mid_lon, 5),
                    h3_res5=_h3_r5_int(mid_lat, mid_lon),
                    metrics={
                        "gap_hours": round(gap_h, 2),
                        "gap_start_utc": p0["event_time"].isoformat(),
                        "gap_end_utc": ev_t.isoformat(),
                        "distance_km": round(dist_km, 2),
                        "implied_speed_kn": round(implied_kn, 2),
                        "dead_reckon_error_km": dr_err_km,
                        "ship_name": p0.get("ship_name") or p1.get("ship_name") or "",
                    },
                    artifact_id=str(p1.get("artifact_id") or p0.get("artifact_id") or "")[:64],
                    backfill_mode=BackfillMode.LIVE,
                )
            )
    anomalies.sort(key=lambda a: (a.event_time, -a.severity))
    return anomalies


def _in_anchorage(
    lat: float,
    lon: float,
    anchorages: list[dict[str, Any]] | None,
) -> bool:
    if not anchorages:
        return False
    for anc in anchorages:
        bbox = anc.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            if _point_in_bbox(lat, lon, bbox):
                return True
        elif "lat" in anc and "lon" in anc:
            rad_m = float(anc.get("radius_m", 2000.0))
            if haversine_m(lat, lon, float(anc["lat"]), float(anc["lon"])) <= rad_m:
                return True
    return False


def _is_slow_point(pt: dict[str, Any], max_speed_kn: float) -> bool:
    sog = pt.get("sog_kn")
    if sog is None:
        return False
    return float(sog) <= max_speed_kn


def detect_sts_rendezvous(
    tracks: dict[str, list[dict[str, Any]]] | list[dict[str, Any]],
    *,
    max_dist_m: float = 500.0,
    max_speed_kn: float = 3.0,
    min_duration_min: float = 90.0,
    anchorages: list[dict[str, Any]] | None = None,
    aoi_id: str = "global",
    time_match_tol_sec: float = 600.0,
    ingested_before_utc: datetime | None = None,
) -> list[KinematicAnomaly]:
    """Detect sustained ship-to-ship (STS) slow close approaches outside anchorages."""
    norm_tracks = reconstruct_ais_tracks(tracks, ingested_before_utc=ingested_before_utc)
    mmsi_list = sorted(norm_tracks.keys())
    anomalies: list[KinematicAnomaly] = []

    # Precompute coarse bounding boxes to prune O(N^2) pairs fast.
    bboxes: dict[str, tuple[float, float, float, float]] = {}
    for mmsi, pts in norm_tracks.items():
        if not pts:
            continue
        lats = [float(p["lat"]) for p in pts]
        lons = [float(p["lon"]) for p in pts]
        bboxes[mmsi] = (min(lats), max(lats), min(lons), max(lons))

    pad_deg = max(0.02, (max_dist_m / 111_000.0) * 2.5)
    for i in range(len(mmsi_list)):
        ma = mmsi_list[i]
        pts_a = norm_tracks[ma]
        if len(pts_a) < 2:
            continue
        ba = bboxes[ma]
        for j in range(i + 1, len(mmsi_list)):
            mb = mmsi_list[j]
            pts_b = norm_tracks[mb]
            if len(pts_b) < 2:
                continue
            bb = bboxes[mb]
            if ba[1] + pad_deg < bb[0] or bb[1] + pad_deg < ba[0]:
                continue
            if ba[3] + pad_deg < bb[2] or bb[3] + pad_deg < ba[2]:
                continue

            # Two-pointer time alignment matching slow reports within time_match_tol_sec.
            b_idx = 0
            matched_windows: list[tuple[datetime, datetime, float, float, float, float]] = []
            for pa in pts_a:
                if not _is_slow_point(pa, max_speed_kn):
                    continue
                ta: datetime = pa["event_time"]
                while (
                    b_idx < len(pts_b)
                    and (ta - pts_b[b_idx]["event_time"]).total_seconds() > time_match_tol_sec
                ):
                    b_idx += 1
                best_dist = float("inf")
                best_pb: dict[str, Any] | None = None
                k = b_idx
                while k < len(pts_b):
                    pb = pts_b[k]
                    dt_s = (pb["event_time"] - ta).total_seconds()
                    if dt_s > time_match_tol_sec:
                        break
                    if _is_slow_point(pb, max_speed_kn):
                        d_m = haversine_m(pa["lat"], pa["lon"], pb["lat"], pb["lon"])
                        if d_m < best_dist:
                            best_dist = d_m
                            best_pb = pb
                    k += 1
                if best_pb is None or best_dist > max_dist_m:
                    continue
                mlat = 0.5 * (float(pa["lat"]) + float(best_pb["lat"]))
                mlon = 0.5 * (float(pa["lon"]) + float(best_pb["lon"]))
                if _in_anchorage(mlat, mlon, anchorages):
                    continue
                spd_avg = 0.5 * (float(pa["sog_kn"] or 0.0) + float(best_pb["sog_kn"] or 0.0))
                ing_max = max(pa["ingested_at"], best_pb["ingested_at"])
                matched_windows.append((ta, ing_max, best_dist, mlat, mlon, spd_avg))

            if len(matched_windows) < 2:
                continue

            # Split into contiguous close-approach episodes.
            episodes: list[list[tuple[datetime, datetime, float, float, float, float]]] = [
                [matched_windows[0]]
            ]
            max_step_s = max(3600.0, 3.0 * time_match_tol_sec)
            for item in matched_windows[1:]:
                if (item[0] - episodes[-1][-1][0]).total_seconds() <= max_step_s:
                    episodes[-1].append(item)
                else:
                    episodes.append([item])

            for ep in episodes:
                dur_min = (ep[-1][0] - ep[0][0]).total_seconds() / 60.0
                if dur_min < min_duration_min:
                    continue
                c_lat = sum(x[3] for x in ep) / len(ep)
                c_lon = sum(x[4] for x in ep) / len(ep)
                min_dist = min(x[2] for x in ep)
                mean_spd = sum(x[5] for x in ep) / len(ep)
                ev_t = ep[-1][0]
                ing_t = max(x[1] for x in ep)
                dist_term = 0.15 * (1.0 - min_dist / max(1.0, max_dist_m))
                severity = min(1.0, max(0.5, 0.45 + 0.004 * min(dur_min, 180.0) + dist_term))
                anomalies.append(
                    KinematicAnomaly(
                        anomaly_id=_anomaly_id("sts", f"{ma}:{mb}:{ep[0][0].isoformat()}"),
                        anomaly_type=KinematicAnomalyType.STS_RENDEZVOUS,
                        aoi_id=aoi_id,
                        track_id=f"{ma}+{mb}",
                        severity=round(severity, 3),
                        event_time=ev_t,
                        ingested_at=ing_t,
                        lat=round(c_lat, 5),
                        lon=round(c_lon, 5),
                        h3_res5=_h3_r5_int(c_lat, c_lon),
                        metrics={
                            "mmsi_a": ma,
                            "mmsi_b": mb,
                            "duration_min": round(dur_min, 2),
                            "min_dist_m": round(min_dist, 1),
                            "mean_speed_kn": round(mean_spd, 2),
                            "matched_samples": len(ep),
                            "start_utc": ep[0][0].isoformat(),
                            "end_utc": ev_t.isoformat(),
                        },
                        artifact_id=str(pts_a[-1].get("artifact_id") or "")[:64],
                        backfill_mode=BackfillMode.LIVE,
                    )
                )
    anomalies.sort(key=lambda a: (a.event_time, -a.severity))
    return anomalies


def _baseline_for(
    val: float | dict[str, float] | None,
    aoi_id: str,
) -> float | None:
    if val is None:
        return None
    if isinstance(val, dict):
        return float(val[aoi_id]) if aoi_id in val else None
    return float(val)


def detect_chokepoint_queue_anomaly(
    tracks: dict[str, list[dict[str, Any]]] | list[dict[str, Any]],
    chokepoints: list[dict[str, Any]] | None = None,
    *,
    baseline_speed_kn: float | dict[str, float] | None = None,
    baseline_count: float | dict[str, float] | None = None,
    queue_speed_thresh_kn: float = 1.5,
    min_vessels: int = 3,
    ingested_before_utc: datetime | None = None,
    eval_time_utc: datetime | None = None,
) -> list[KinematicAnomaly]:
    """Detect vessel queuing / throughput slowdowns across maritime chokepoints."""
    norm_tracks = reconstruct_ais_tracks(tracks, ingested_before_utc=ingested_before_utc)
    t_v = require_utc(eval_time_utc, field_name="eval_time_utc")
    cps = chokepoints if chokepoints is not None else list(DEFAULT_CHOKEPOINTS)

    # Select latest causal report per unique MMSI.
    latest_by_mmsi: dict[str, dict[str, Any]] = {}
    for mmsi, pts in norm_tracks.items():
        cand = [p for p in pts if t_v is None or p["event_time"] <= t_v]
        if cand:
            latest_by_mmsi[mmsi] = cand[-1]

    anomalies: list[KinematicAnomaly] = []
    for cp in cps:
        aid = str(cp.get("aoi_id") or cp.get("name") or "chokepoint")
        bbox = cp.get("bbox")
        cp_lat = float(cp.get("lat", 0.0))
        cp_lon = float(cp.get("lon", 0.0))
        rad_km = float(cp.get("radius_km", 90.0))

        inside: list[dict[str, Any]] = []
        for p in latest_by_mmsi.values():
            plat, plon = float(p["lat"]), float(p["lon"])
            if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
                if _point_in_bbox(plat, plon, bbox):
                    inside.append(p)
            elif haversine_m(plat, plon, cp_lat, cp_lon) / 1000.0 <= rad_km:
                inside.append(p)

        count = len(inside)
        if count < min_vessels:
            continue

        speeds = [float(p["sog_kn"]) for p in inside if p.get("sog_kn") is not None]
        if not speeds:
            continue
        mean_spd = sum(speeds) / len(speeds)
        queued = sum(1 for s in speeds if s <= queue_speed_thresh_kn)
        queue_frac = queued / len(speeds)

        b_spd = _baseline_for(baseline_speed_kn, aid)
        b_cnt = _baseline_for(baseline_count, aid)
        speed_drop_ratio = (
            (b_spd - mean_spd) / max(0.5, b_spd) if b_spd is not None and b_spd > 0 else 0.0
        )
        count_ratio = count / max(1.0, b_cnt) if b_cnt is not None and b_cnt > 0 else 1.0

        triggered = (
            (b_spd is not None and speed_drop_ratio >= 0.35)
            or (b_cnt is not None and count_ratio >= 1.5 and queue_frac >= 0.35)
            or (b_spd is None and b_cnt is None and queue_frac >= 0.55)
        )
        if not triggered:
            continue

        if "lat" in cp and "lon" in cp:
            c_lat = cp_lat
            c_lon = cp_lon
        else:
            c_lat = sum(float(p["lat"]) for p in inside) / count
            c_lon = sum(float(p["lon"]) for p in inside) / count
        ev_t = max(p["event_time"] for p in inside)
        ing_t = max(p["ingested_at"] for p in inside)
        severity = min(
            1.0,
            max(
                0.35,
                0.3
                + 0.4 * max(0.0, speed_drop_ratio)
                + 0.3 * queue_frac
                + 0.1 * max(0.0, count_ratio - 1.0),
            ),
        )
        anomalies.append(
            KinematicAnomaly(
                anomaly_id=_anomaly_id("choke_q", f"{aid}:{ev_t.isoformat()}:{count}"),
                anomaly_type=KinematicAnomalyType.CHOKEPOINT_QUEUE_ANOMALY,
                aoi_id=aid,
                track_id=f"chokepoint:{aid}",
                severity=round(severity, 3),
                event_time=ev_t,
                ingested_at=ing_t,
                lat=round(c_lat, 5),
                lon=round(c_lon, 5),
                h3_res5=_h3_r5_int(c_lat, c_lon),
                metrics={
                    "chokepoint_name": str(cp.get("name") or aid),
                    "vessel_count": count,
                    "speed_samples": len(speeds),
                    "queued_count": queued,
                    "queue_fraction": round(queue_frac, 3),
                    "mean_speed_kn": round(mean_spd, 2),
                    "baseline_speed_kn": b_spd,
                    "baseline_count": b_cnt,
                    "speed_drop_ratio": round(speed_drop_ratio, 3),
                    "count_ratio": round(count_ratio, 3),
                },
                artifact_id=str(inside[0].get("artifact_id") or "")[:64],
                backfill_mode=BackfillMode.LIVE,
            )
        )
    anomalies.sort(key=lambda a: (a.event_time, -a.severity))
    return anomalies


__all__ = [
    "DEFAULT_CHOKEPOINTS",
    "dead_reckon_ais_position",
    "detect_ais_dark_gaps",
    "detect_chokepoint_queue_anomaly",
    "detect_sts_rendezvous",
    "load_ais_tracks_from_silver",
    "reconstruct_ais_tracks",
]
