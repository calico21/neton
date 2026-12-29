"""Track-level military aviation kinematics & ENU Kalman spoofing detection.

Consumes live ``https://api.adsb.lol/v2/mil`` state snapshots and/or Silver Parquet
tracks from ``data/silver/adsb_states`` to reconstruct per-``icao24`` trajectories,
run a local ENU Constant-Velocity / Constant-Turn-Rate Kalman filter in ``numpy``,
and classify deterministic kinematic anomalies:

- ``TANKER_RACETRACK``: sustained periodic curvature + >=2 heading reversals (180° ± 20°).
- ``ISR_LOITER_ORBIT``: sustained oval/figure-8 loiter by ISR/AEW/MPA airframes.
- ``STRATEGIC_AIRBRIDGE_SURGE``: heavy airlift flow velocity & destination entropy drop.
- ``KINEMATIC_GPS_SPOOFING``: multi-aircraft simultaneous Kalman residual > 3.5-sigma,
  impossible speed/turn jumps, or circular spoofing rings indexed in H3 res-5,
  strictly gated against NOAA SWPC geomagnetic storms (``Kp >= 5.0`` suppressed).
"""

from __future__ import annotations

import hashlib
import math
import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import h3
import httpx
import numpy as np
import pyarrow.parquet as pq

from pipeline.contracts_v4 import (
    BackfillMode,
    KinematicAnomaly,
    KinematicAnomalyType,
    require_utc,
)
from pipeline.signals.connectors._common import USER_AGENT, cb_is_open, cb_record_fail, cb_record_ok
from pipeline.spatial import grid_disk_ids, haversine_m

ADSB_LOL_MIL_URL = "https://api.adsb.lol/v2/mil"
WGS84_A_M = 6_378_137.0
WGS84_E2 = 6.69437999014e-3
KNOTS_TO_MPS = 0.5144444444444445

_TANKER_EXACT_TYPES: frozenset[str] = frozenset(
    {
        "KC135",
        "K35R",
        "K35E",
        "K35T",
        "K35A",
        "KC46",
        "K46",
        "KC46A",
        "A330",
        "A332",
        "A333",
        "A33M",
        "A33MRTT",
        "MRTT",
        "KC30",
        "IL78",
        "IL78M",
        "KC10",
        "DC10",
        "KC130",
        "KC30J",
        "K30J",
        "C130",
        "C130J",
        "C130H",
        "C30J",
        "KC39",
        "KC390",
        "YY20",
        "Y20U",
    }
)
_TANKER_SUBSTRINGS: tuple[str, ...] = (
    "KC135",
    "KC46",
    "A33MRTT",
    "MRTT",
    "IL78",
    "KC10",
    "KC130",
    "K35R",
)

_ISR_EXACT_TYPES: frozenset[str] = frozenset(
    {
        "RC135",
        "R135",
        "RC135V",
        "RC135W",
        "RC135U",
        "RC135S",
        "WC135",
        "OC135",
        "TC135",
        "E3",
        "E3TF",
        "E3CF",
        "E3A",
        "E3B",
        "E3C",
        "E3G",
        "E8",
        "E8C",
        "RQ4",
        "Q4",
        "MQ4",
        "MQ4C",
        "P8",
        "P8A",
        "P8I",
        "G550",
        "GLF5",
        "E550",
        "CAEW",
        "MQ9",
        "Q9",
        "IL20",
        "IL22",
        "A50",
        "A50U",
        "E2",
        "E2C",
        "E2D",
        "EP3",
        "EP3E",
        "P3",
        "P3C",
        "U2",
        "U2S",
        "E6",
        "E6B",
        "CL60",
        "B350",
        "MC12",
        "EC130",
        "RC12",
    }
)
_ISR_PREFIXES: tuple[str, ...] = (
    "RC135",
    "R135",
    "WC135",
    "OC135",
    "E3TF",
    "E3CF",
    "E8C",
    "RQ4",
    "MQ4",
    "MQ9",
    "P8A",
    "EP3",
    "IL20",
    "G550",
    "GLF5",
    "ARTEMIS",
)

_AIRLIFT_EXACT_TYPES: frozenset[str] = frozenset(
    {
        "C17",
        "C17A",
        "C5",
        "C5M",
        "C5B",
        "A124",
        "AN124",
        "IL76",
        "IL76MD",
        "IL76TD",
        "A400",
        "A400M",
        "C130",
        "C130J",
        "C130H",
        "C30J",
        "C2",
        "C390",
        "KC390",
        "Y20",
        "AN12",
        "AN26",
    }
)
# Strictly anchored ICAO type designators (never prefix/substring-match C172, C177, C182).
_AIRLIFT_TYPE_RE = re.compile(
    r"^(?:C17A?|C5[BM]?|A124|AN124|IL76(?:MD|TD)?|A400M?|C130[HJ]?|C30J|C2|K?C390|Y20|AN12|AN26)$"
)

# Routine domestic CONUS training/MAC-hub corridor (used to suppress non-theater surges
# unless ``include_domestic_conus=True`` is explicitly requested).
_CONUS_DOMESTIC_BBOX: tuple[float, float, float, float] = (24.0, -125.0, 50.0, -66.0)


def _is_in_conus_domestic(lat: float, lon: float) -> bool:
    s_lat, w_lon, n_lat, e_lon = _CONUS_DOMESTIC_BBOX
    return s_lat <= lat <= n_lat and w_lon <= lon <= e_lon

_NON_ALNUM_RE = re.compile(r"[^A-Z0-9]+")


@dataclass(frozen=True, slots=True)
class KalmanTrackPoint:
    """Single ENU Kalman filter step output for an aircraft state fix."""

    event_time: datetime
    ingested_at: datetime
    lat: float
    lon: float
    east_m: float
    north_m: float
    vx_mps: float
    vy_mps: float
    speed_mps: float
    turn_rate_radps: float
    innovation_m: float
    mahalanobis_d: float
    nis: float
    dt_s: float
    implied_speed_kn: float
    implied_turn_rate_degps: float


@dataclass(frozen=True, slots=True)
class KalmanFilterResult:
    """Full trajectory ENU Kalman filter output."""

    icao24: str
    ref_lat: float
    ref_lon: float
    points: tuple[KalmanTrackPoint, ...]
    max_mahalanobis_d: float
    max_implied_speed_kn: float
    mean_speed_mps: float


def _norm_code(raw: Any) -> str:
    if raw is None:
        return ""
    return _NON_ALNUM_RE.sub("", str(raw).upper())


def _is_tanker(point: dict[str, Any]) -> bool:
    if point.get("is_tanker") is True:
        return True
    ac_type = _norm_code(point.get("aircraft_type") or point.get("t"))
    reg = _norm_code(point.get("registration") or point.get("r"))
    if ac_type in _TANKER_EXACT_TYPES:
        return True
    if any(sub in ac_type for sub in _TANKER_SUBSTRINGS):
        return True
    return any(sub in reg for sub in ("KC135", "KC46", "MRTT", "IL78"))


def _is_isr_platform(point: dict[str, Any]) -> bool:
    if point.get("is_isr") is True:
        return True
    ac_type = _norm_code(point.get("aircraft_type") or point.get("t"))
    callsign = _norm_code(point.get("callsign") or point.get("flight"))
    if ac_type in _ISR_EXACT_TYPES:
        return True
    if any(ac_type.startswith(p) for p in _ISR_PREFIXES):
        return True
    return callsign.startswith(("FORTE", "JAKE", "HOMER", "OLIVE", "SENTRY", "MAGMA", "NATO"))


def _is_heavy_airlift(point: dict[str, Any]) -> bool:
    if point.get("is_airlift") is True:
        return True
    ac_type = _norm_code(point.get("aircraft_type") or point.get("t"))
    if not ac_type:
        return False
    return ac_type in _AIRLIFT_EXACT_TYPES or bool(_AIRLIFT_TYPE_RE.fullmatch(ac_type))


def _parse_utc(value: Any, *, field_name: str = "timestamp") -> datetime:
    if isinstance(value, datetime):
        out = require_utc(value, field_name=field_name)
        assert out is not None
        return out
    if isinstance(value, (int, float)):
        ts = float(value)
        if abs(ts) > 1e11:
            ts /= 1000.0
        return datetime.fromtimestamp(ts, tz=UTC)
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
    if isinstance(val, str) and val.strip().lower() in ("", "ground", "nan", "none"):
        return 0.0 if val.strip().lower() == "ground" else None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _h3_r5_int(lat: float, lon: float) -> int:
    return int(h3.str_to_int(h3.latlng_to_cell(lat, lon, 5)))


def _anomaly_id(prefix: str, key: str) -> str:
    digest = hashlib.sha256(f"{prefix}:{key}".encode()).hexdigest()[:20]
    return f"{prefix}_{digest}"


def _wrap_angle_diff_deg(a_deg: float, b_deg: float) -> float:
    """Signed minimal angular difference (b - a) in [-180, 180]."""
    return ((b_deg - a_deg + 180.0) % 360.0) - 180.0


def latlon_to_enu_m(
    lat: float,
    lon: float,
    ref_lat: float,
    ref_lon: float,
) -> tuple[float, float]:
    """Convert WGS-84 geodetic coordinates to local ENU meters around ``(ref_lat, ref_lon)``."""
    phi0 = math.radians(ref_lat)
    dphi = math.radians(lat - ref_lat)
    dlam = math.radians(((lon - ref_lon + 180.0) % 360.0) - 180.0)
    sin_p = math.sin(phi0)
    denom = math.sqrt(max(1e-12, 1.0 - WGS84_E2 * sin_p * sin_p))
    n_rad = WGS84_A_M / denom
    m_rad = WGS84_A_M * (1.0 - WGS84_E2) / (denom * denom * denom)
    east_m = dlam * n_rad * math.cos(phi0)
    north_m = dphi * m_rad
    return east_m, north_m


def enu_to_latlon(
    east_m: float,
    north_m: float,
    ref_lat: float,
    ref_lon: float,
) -> tuple[float, float]:
    """Convert local ENU meters back to WGS-84 ``(lat, lon)``."""
    phi0 = math.radians(ref_lat)
    sin_p = math.sin(phi0)
    denom = math.sqrt(max(1e-12, 1.0 - WGS84_E2 * sin_p * sin_p))
    n_rad = WGS84_A_M / denom
    m_rad = WGS84_A_M * (1.0 - WGS84_E2) / (denom * denom * denom)
    lat = ref_lat + math.degrees(north_m / max(1.0, m_rad))
    cos_p = math.cos(phi0)
    lon_scale = max(1.0, n_rad * max(1e-6, abs(cos_p)))
    lon = ((ref_lon + math.degrees(east_m / lon_scale) + 180.0) % 360.0) - 180.0
    lat = max(-90.0, min(90.0, lat))
    return lat, lon


def _normalize_adsb_point(
    raw: dict[str, Any], *, fallback_time: datetime | None = None
) -> dict[str, Any] | None:
    icao = str(raw.get("icao24") or raw.get("hex") or "").strip().lower()
    lat = _to_float(raw.get("lat"))
    lon = _to_float(raw.get("lon"))
    if not icao or lat is None or lon is None:
        return None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None

    ts_raw = raw.get("event_time") or raw.get("timestamp")
    if ts_raw is not None:
        event_time = _parse_utc(ts_raw, field_name="event_time")
    elif fallback_time is not None:
        seen_pos = _to_float(raw.get("seen_pos") or raw.get("seen")) or 0.0
        event_time = fallback_time - timedelta(seconds=max(0.0, seen_pos))
    else:
        return None

    ing_raw = raw.get("ingested_at")
    ingested_at = (
        _parse_utc(ing_raw, field_name="ingested_at") if ing_raw is not None else event_time
    )

    alt_baro = _to_float(raw.get("alt_baro_ft") if "alt_baro_ft" in raw else raw.get("alt_baro"))
    alt_geom = _to_float(raw.get("alt_geom_ft") if "alt_geom_ft" in raw else raw.get("alt_geom"))
    gs_kn = _to_float(raw.get("gs_kn") if "gs_kn" in raw else raw.get("gs"))
    track_deg = _to_float(raw.get("track_deg") if "track_deg" in raw else raw.get("track"))

    out: dict[str, Any] = {
        "icao24": icao,
        "callsign": str(raw.get("callsign") or raw.get("flight") or "").strip(),
        "registration": str(raw.get("registration") or raw.get("r") or "").strip(),
        "aircraft_type": str(raw.get("aircraft_type") or raw.get("t") or "").strip(),
        "category": str(raw.get("category") or "").strip(),
        "is_military": bool(raw.get("is_military", True)),
        "event_time": event_time,
        "ingested_at": ingested_at,
        "lat": lat,
        "lon": lon,
        "alt_baro_ft": alt_baro,
        "alt_geom_ft": alt_geom,
        "gs_kn": gs_kn,
        "track_deg": track_deg,
        "artifact_id": str(raw.get("artifact_id") or "")[:64],
    }
    for opt_key in ("dest_lat", "dest_lon", "destination", "is_tanker", "is_isr", "is_airlift"):
        if opt_key in raw:
            out[opt_key] = raw[opt_key]
    return out


def reconstruct_adsb_tracks(
    states: list[dict[str, Any]] | dict[str, list[dict[str, Any]]],
    *,
    ingested_before_utc: datetime | None = None,
    fallback_time: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Normalize and sort ADS-B state vectors into per-``icao24`` chronological tracks."""
    t_k = require_utc(ingested_before_utc, field_name="ingested_before_utc")
    fb = require_utc(fallback_time, field_name="fallback_time")

    raw_iter: list[dict[str, Any]] = []
    if isinstance(states, dict):
        for icao_key, pts in states.items():
            for p in pts:
                if "icao24" not in p and "hex" not in p:
                    cp = dict(p)
                    cp["icao24"] = icao_key
                    raw_iter.append(cp)
                else:
                    raw_iter.append(p)
    else:
        raw_iter = list(states)

    grouped: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for raw in raw_iter:
        norm = _normalize_adsb_point(raw, fallback_time=fb)
        if norm is None:
            continue
        if t_k is not None and norm["ingested_at"] > t_k:
            continue
        grouped[norm["icao24"]].append(norm)

    tracks: dict[str, list[dict[str, Any]]] = {}
    for icao, pts in grouped.items():
        pts.sort(key=lambda r: (r["event_time"], r["ingested_at"]))
        deduped: list[dict[str, Any]] = []
        for p in pts:
            if deduped and deduped[-1]["event_time"] == p["event_time"]:
                deduped[-1] = p
            else:
                deduped.append(p)
        tracks[icao] = deduped
    return tracks


def load_adsb_tracks_from_silver(
    silver_dir: Path = Path("data/silver/adsb_states"),
    *,
    max_files: int = 40,
    mil_only: bool = False,
    ingested_before_utc: datetime | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Load real ADS-B state tracks from Silver Parquet partitions."""
    if not silver_dir.exists():
        return {}
    files = sorted(silver_dir.rglob("*.parquet"))
    if not files:
        return {}
    selected = files[-max_files:] if max_files > 0 else files
    cols = [
        "icao24",
        "callsign",
        "registration",
        "aircraft_type",
        "category",
        "is_military",
        "event_time",
        "ingested_at",
        "lat",
        "lon",
        "alt_baro_ft",
        "alt_geom_ft",
        "gs_kn",
        "track_deg",
        "artifact_id",
    ]
    rows: list[dict[str, Any]] = []
    for fpath in selected:
        tbl = pq.read_table(fpath, columns=[c for c in cols if c in pq.read_schema(fpath).names])
        for row in tbl.to_pylist():
            if mil_only and not row.get("is_military"):
                continue
            rows.append(row)
    return reconstruct_adsb_tracks(rows, ingested_before_utc=ingested_before_utc)


def fetch_live_adsb_mil_states(
    *,
    url: str = ADSB_LOL_MIL_URL,
    timeout_s: float = 12.0,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch live military ADS-B snapshot from ``api.adsb.lol/v2/mil``."""
    if cb_is_open("adsb_lol_mil"):
        return "CIRCUIT_OPEN", []
    fetched_at = datetime.now(UTC)
    try:
        resp = httpx.get(
            url,
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        if resp.status_code == 429:
            cb_record_fail("adsb_lol_mil", cooldown_s=300.0)
            return "DEGRADED_429", []
        resp.raise_for_status()
        payload = resp.json() or {}
        raw_ac = payload.get("ac") or []
        now_raw = payload.get("now")
        if isinstance(now_raw, (int, float)):
            now_s = float(now_raw)
            if abs(now_s) > 1e11:
                now_s /= 1000.0
            snap_time = datetime.fromtimestamp(now_s, tz=UTC)
        else:
            snap_time = fetched_at
        states: list[dict[str, Any]] = []
        for item in raw_ac:
            if not isinstance(item, dict):
                continue
            norm = _normalize_adsb_point(item, fallback_time=snap_time)
            if norm is not None:
                norm["ingested_at"] = fetched_at
                states.append(norm)
        cb_record_ok("adsb_lol_mil")
        return "OK", states
    except Exception as exc:
        cb_record_fail("adsb_lol_mil")
        return f"ERROR:{type(exc).__name__}", []


def _point_headings_deg(points: list[dict[str, Any]]) -> list[float]:
    """Return track headings in degrees [0, 360), falling back to ENU displacement bearings."""
    if not points:
        return []
    ref_lat = float(points[0]["lat"])
    ref_lon = float(points[0]["lon"])
    en = [latlon_to_enu_m(float(p["lat"]), float(p["lon"]), ref_lat, ref_lon) for p in points]
    headings: list[float] = []
    for idx, p in enumerate(points):
        trk = _to_float(p.get("track_deg"))
        if trk is not None:
            headings.append(trk % 360.0)
            continue
        if idx + 1 < len(points):
            de = en[idx + 1][0] - en[idx][0]
            dn = en[idx + 1][1] - en[idx][1]
        elif idx > 0:
            de = en[idx][0] - en[idx - 1][0]
            dn = en[idx][1] - en[idx - 1][1]
        else:
            headings.append(0.0)
            continue
        if math.hypot(de, dn) < 1e-3:
            headings.append(headings[-1] if headings else 0.0)
        else:
            headings.append(math.degrees(math.atan2(de, dn)) % 360.0)
    return headings


def run_enu_cv_kalman(
    points: list[dict[str, Any]],
    *,
    pos_meas_std_m: float = 75.0,
    accel_std_mps2: float = 4.0,
    use_ctrv: bool = True,
) -> KalmanFilterResult | None:
    """Run a local ENU Constant-Velocity / Constant-Turn-Rate Kalman filter.

    State vector: ``[east_m, north_m, vx_mps, vy_mps]^T``.
    Produces exact Mahalanobis position-innovation distances ``sqrt(y^T S^-1 y)``
    and Normalized Innovation Squared (NIS).
    """
    if len(points) < 2:
        return None
    icao = str(points[0].get("icao24") or "unknown")
    ref_lat = float(points[0]["lat"])
    ref_lon = float(points[0]["lon"])

    p0, p1 = points[0], points[1]
    e0, n0 = latlon_to_enu_m(float(p0["lat"]), float(p0["lon"]), ref_lat, ref_lon)
    e1, n1 = latlon_to_enu_m(float(p1["lat"]), float(p1["lon"]), ref_lat, ref_lon)
    dt0 = max(1e-3, (p1["event_time"] - p0["event_time"]).total_seconds())

    gs0 = _to_float(p0.get("gs_kn"))
    trk0 = _to_float(p0.get("track_deg"))
    if gs0 is not None and trk0 is not None:
        spd0 = gs0 * KNOTS_TO_MPS
        hdg0 = math.radians(trk0)
        vx0 = spd0 * math.sin(hdg0)
        vy0 = spd0 * math.cos(hdg0)
    else:
        vx0 = (e1 - e0) / dt0
        vy0 = (n1 - n0) / dt0

    x = np.array([e0, n0, vx0, vy0], dtype=np.float64)
    p_cov = np.diag([pos_meas_std_m**2, pos_meas_std_m**2, 25.0**2, 25.0**2]).astype(np.float64)
    h_mat = np.array([[1.0, 0.0, 0.0, 0.0], [0.0, 1.0, 0.0, 0.0]], dtype=np.float64)
    r_cov = np.diag([pos_meas_std_m**2, pos_meas_std_m**2]).astype(np.float64)

    out_pts: list[KalmanTrackPoint] = [
        KalmanTrackPoint(
            event_time=p0["event_time"],
            ingested_at=p0["ingested_at"],
            lat=float(p0["lat"]),
            lon=float(p0["lon"]),
            east_m=e0,
            north_m=n0,
            vx_mps=vx0,
            vy_mps=vy0,
            speed_mps=float(math.hypot(vx0, vy0)),
            turn_rate_radps=0.0,
            innovation_m=0.0,
            mahalanobis_d=0.0,
            nis=0.0,
            dt_s=0.0,
            implied_speed_kn=float(math.hypot(vx0, vy0) / KNOTS_TO_MPS),
            implied_turn_rate_degps=0.0,
        )
    ]

    prev_e, prev_n = e0, n0
    prev_t: datetime = p0["event_time"]
    prev_hdg_deg: float | None = trk0 % 360.0 if trk0 is not None else None
    omega_est = 0.0
    max_mahal = 0.0
    max_spd_kn = out_pts[0].implied_speed_kn
    sig_a2 = accel_std_mps2 * accel_std_mps2

    for p in points[1:]:
        cur_t: datetime = p["event_time"]
        dt_raw = (cur_t - prev_t).total_seconds()
        if dt_raw <= 0.0:
            continue
        dt = max(0.5, dt_raw)

        east_m, north_m = latlon_to_enu_m(float(p["lat"]), float(p["lon"]), ref_lat, ref_lon)
        disp_m = math.hypot(east_m - prev_e, north_m - prev_n)
        implied_spd_mps = disp_m / dt_raw
        implied_spd_kn = implied_spd_mps / KNOTS_TO_MPS

        trk_cur = _to_float(p.get("track_deg"))
        if trk_cur is not None:
            hdg_cur = trk_cur % 360.0
        elif disp_m > 10.0:
            hdg_cur = math.degrees(math.atan2(east_m - prev_e, north_m - prev_n)) % 360.0
        else:
            hdg_cur = prev_hdg_deg if prev_hdg_deg is not None else 0.0

        if prev_hdg_deg is not None:
            d_hdg_deg = _wrap_angle_diff_deg(prev_hdg_deg, hdg_cur)
            implied_turn_degps = abs(d_hdg_deg) / dt_raw
            inst_omega = math.radians(d_hdg_deg) / dt
        else:
            implied_turn_degps = 0.0
            inst_omega = 0.0

        # Build CV or exact CTRV state transition matrix F(dt).
        w = omega_est if (use_ctrv and abs(omega_est) > 1e-3 and dt <= 120.0) else 0.0
        if abs(w) > 1e-3 and abs(w * dt) < math.pi * 0.5:
            sw = math.sin(w * dt)
            cw = math.cos(w * dt)
            # Compass heading increases clockwise (east = sin, north = cos).
            f_mat = np.array(
                [
                    [1.0, 0.0, sw / w, (1.0 - cw) / w],
                    [0.0, 1.0, -(1.0 - cw) / w, sw / w],
                    [0.0, 0.0, cw, sw],
                    [0.0, 0.0, -sw, cw],
                ],
                dtype=np.float64,
            )
        else:
            f_mat = np.array(
                [
                    [1.0, 0.0, dt, 0.0],
                    [0.0, 1.0, 0.0, dt],
                    [0.0, 0.0, 1.0, 0.0],
                    [0.0, 0.0, 0.0, 1.0],
                ],
                dtype=np.float64,
            )

        dt2 = dt * dt
        dt3 = dt2 * dt
        dt4 = dt3 * dt
        q_mat = sig_a2 * np.array(
            [
                [0.25 * dt4, 0.0, 0.5 * dt3, 0.0],
                [0.0, 0.25 * dt4, 0.0, 0.5 * dt3],
                [0.5 * dt3, 0.0, dt2, 0.0],
                [0.0, 0.5 * dt3, 0.0, dt2],
            ],
            dtype=np.float64,
        )

        x_pred = f_mat @ x
        p_pred = f_mat @ p_cov @ f_mat.T + q_mat

        z = np.array([east_m, north_m], dtype=np.float64)
        y = z - (h_mat @ x_pred)
        s_cov = h_mat @ p_pred @ h_mat.T + r_cov
        try:
            s_inv = np.linalg.inv(s_cov)
        except np.linalg.LinAlgError:
            s_inv = np.linalg.pinv(s_cov)

        nis = float(max(0.0, float(y.T @ s_inv @ y)))
        mahal = float(math.sqrt(nis))
        innov_m = float(math.hypot(float(y[0]), float(y[1])))

        k_gain = p_pred @ h_mat.T @ s_inv
        x = x_pred + k_gain @ y
        eye4 = np.eye(4, dtype=np.float64)
        i_kh = eye4 - k_gain @ h_mat
        p_cov = i_kh @ p_pred @ i_kh.T + k_gain @ r_cov @ k_gain.T

        # Smooth turn-rate estimate only on physically plausible steps.
        if implied_spd_kn < 1200.0 and implied_turn_degps < 15.0:
            omega_est = 0.65 * omega_est + 0.35 * inst_omega

        max_mahal = max(max_mahal, mahal)
        max_spd_kn = max(max_spd_kn, implied_spd_kn)
        spd_mps = float(math.hypot(float(x[2]), float(x[3])))

        out_pts.append(
            KalmanTrackPoint(
                event_time=cur_t,
                ingested_at=p["ingested_at"],
                lat=float(p["lat"]),
                lon=float(p["lon"]),
                east_m=east_m,
                north_m=north_m,
                vx_mps=float(x[2]),
                vy_mps=float(x[3]),
                speed_mps=spd_mps,
                turn_rate_radps=omega_est,
                innovation_m=innov_m,
                mahalanobis_d=mahal,
                nis=nis,
                dt_s=dt_raw,
                implied_speed_kn=implied_spd_kn,
                implied_turn_rate_degps=implied_turn_degps,
            )
        )
        prev_e, prev_n = east_m, north_m
        prev_t = cur_t
        prev_hdg_deg = hdg_cur

    mean_spd = float(np.mean([pt.speed_mps for pt in out_pts]))
    return KalmanFilterResult(
        icao24=icao,
        ref_lat=ref_lat,
        ref_lon=ref_lon,
        points=tuple(out_pts),
        max_mahalanobis_d=round(max_mahal, 4),
        max_implied_speed_kn=round(max_spd_kn, 2),
        mean_speed_mps=round(mean_spd, 2),
    )


def _count_heading_reversals_180(
    headings_deg: list[float],
    *,
    tolerance_deg: float = 20.0,
) -> tuple[int, float]:
    """Count sustained ~180° (± tolerance) leg reversals and total abs cumulative turn deg."""
    if len(headings_deg) < 3:
        return 0, 0.0
    total_abs_turn = sum(
        abs(_wrap_angle_diff_deg(headings_deg[i - 1], headings_deg[i]))
        for i in range(1, len(headings_deg))
    )

    # Extract stable-bearing legs (runs of >=2 points staying within ±18° of leg anchor).
    legs: list[float] = []
    run_anchor = headings_deg[0]
    run_vecs_x = math.sin(math.radians(run_anchor))
    run_vecs_y = math.cos(math.radians(run_anchor))
    run_len = 1

    def _flush_leg(vx: float, vy: float, count: int) -> None:
        if count >= 2:
            leg_deg = math.degrees(math.atan2(vx, vy)) % 360.0
            if not legs or abs(_wrap_angle_diff_deg(legs[-1], leg_deg)) >= 45.0:
                legs.append(leg_deg)

    for h in headings_deg[1:]:
        if abs(_wrap_angle_diff_deg(run_anchor, h)) <= 18.0:
            run_vecs_x += math.sin(math.radians(h))
            run_vecs_y += math.cos(math.radians(h))
            run_len += 1
            run_anchor = math.degrees(math.atan2(run_vecs_x, run_vecs_y)) % 360.0
        else:
            _flush_leg(run_vecs_x, run_vecs_y, run_len)
            run_anchor = h
            run_vecs_x = math.sin(math.radians(h))
            run_vecs_y = math.cos(math.radians(h))
            run_len = 1
    _flush_leg(run_vecs_x, run_vecs_y, run_len)

    reversals = 0
    for idx in range(1, len(legs)):
        sep = abs(_wrap_angle_diff_deg(legs[idx - 1], legs[idx]))
        if abs(sep - 180.0) <= tolerance_deg:
            reversals += 1

    # Also support smooth oval racetracks with single-point turn apices by checking
    # turning-angle extrema spaced across the full heading trace.
    if reversals < 2:
        cum = [0.0]
        for i in range(1, len(headings_deg)):
            cum.append(cum[-1] + _wrap_angle_diff_deg(headings_deg[i - 1], headings_deg[i]))
        extrema_count = 0
        last_ext = cum[0]
        for val in cum[1:]:
            if abs(val - last_ext) >= (180.0 - tolerance_deg):
                extrema_count += 1
                last_ext = val
        # Only count cumulative-heading reversals if the trajectory actually reverses
        # against a prior leg bearing (prevents a pure slow drift loop from miscounting).
        paired_opp = 0
        if extrema_count >= 2:
            sampled_anchors = [headings_deg[0]]
            for h in headings_deg[1:]:
                if abs(_wrap_angle_diff_deg(sampled_anchors[-1], h)) >= (180.0 - tolerance_deg):
                    paired_opp += 1
                    sampled_anchors.append(h)
        reversals = max(reversals, paired_opp)

    return reversals, total_abs_turn


def _track_spatial_stats(points: list[dict[str, Any]]) -> tuple[float, float, float]:
    """Return ``(path_len_km, net_disp_km, bbox_diag_km)``."""
    if len(points) < 2:
        return 0.0, 0.0, 0.0
    path_m = 0.0
    lats: list[float] = [float(points[0]["lat"])]
    lons: list[float] = [float(points[0]["lon"])]
    for i in range(1, len(points)):
        p0, p1 = points[i - 1], points[i]
        path_m += haversine_m(
            float(p0["lat"]), float(p0["lon"]), float(p1["lat"]), float(p1["lon"])
        )
        lats.append(float(p1["lat"]))
        lons.append(float(p1["lon"]))
    net_m = haversine_m(lats[0], lons[0], lats[-1], lons[-1])
    diag_m = haversine_m(min(lats), min(lons), max(lats), max(lons))
    return path_m / 1000.0, net_m / 1000.0, diag_m / 1000.0


def detect_tanker_racetrack(
    tracks: dict[str, list[dict[str, Any]]] | list[dict[str, Any]],
    *,
    aoi_id: str = "global",
    min_duration_min: float = 20.0,
    alt_min_ft: float = 18_000.0,
    alt_max_ft: float = 34_000.0,
    heading_tol_deg: float = 20.0,
    max_bbox_diag_km: float = 350.0,
) -> list[KinematicAnomaly]:
    """Detect military tanker refueling racetrack orbits.

    Requires sustained periodic curvature + ``>= 2`` heading reversals within
    ``180° ± heading_tol_deg`` inside ``[alt_min_ft, alt_max_ft]`` over ``>= min_duration_min``.
    """
    norm_tracks = reconstruct_adsb_tracks(tracks)
    anomalies: list[KinematicAnomaly] = []

    for icao, pts in norm_tracks.items():
        if len(pts) < 4:
            continue
        if not any(_is_tanker(p) for p in pts):
            continue
        dur_min = (pts[-1]["event_time"] - pts[0]["event_time"]).total_seconds() / 60.0
        if dur_min < min_duration_min:
            continue

        alts = [
            float(a)
            for p in pts
            if (a := _to_float(p.get("alt_baro_ft")) or _to_float(p.get("alt_geom_ft"))) is not None
        ]
        if not alts:
            continue
        med_alt = float(np.median(alts))
        if not (alt_min_ft <= med_alt <= alt_max_ft):
            continue

        headings = _point_headings_deg(pts)
        reversals, total_abs_turn = _count_heading_reversals_180(
            headings, tolerance_deg=heading_tol_deg
        )
        path_km, net_km, diag_km = _track_spatial_stats(pts)
        if reversals < 2 or total_abs_turn < 300.0:
            continue
        if diag_km > max_bbox_diag_km:
            continue

        c_lat = float(np.mean([float(p["lat"]) for p in pts]))
        c_lon = float(np.mean([float(p["lon"]) for p in pts]))
        ev_time: datetime = pts[-1]["event_time"]
        ing_time: datetime = max(p["ingested_at"] for p in pts)
        tortuosity = path_km / max(0.5, net_km)
        severity = min(1.0, max(0.45, 0.35 + 0.15 * min(reversals, 3) + 0.005 * min(dur_min, 60.0)))
        anomalies.append(
            KinematicAnomaly(
                anomaly_id=_anomaly_id("tanker_rt", f"{icao}:{ev_time.isoformat()}"),
                anomaly_type=KinematicAnomalyType.TANKER_RACETRACK,
                aoi_id=aoi_id,
                track_id=icao,
                severity=round(severity, 3),
                event_time=ev_time,
                ingested_at=ing_time,
                lat=round(c_lat, 5),
                lon=round(c_lon, 5),
                h3_res5=_h3_r5_int(c_lat, c_lon),
                metrics={
                    "aircraft_type": pts[0].get("aircraft_type", ""),
                    "callsign": pts[0].get("callsign", ""),
                    "duration_min": round(dur_min, 2),
                    "median_alt_ft": round(med_alt, 1),
                    "heading_reversals": reversals,
                    "total_abs_turn_deg": round(total_abs_turn, 1),
                    "path_km": round(path_km, 2),
                    "bbox_diag_km": round(diag_km, 2),
                    "tortuosity": round(tortuosity, 2),
                    "n_points": len(pts),
                },
                artifact_id=str(pts[-1].get("artifact_id") or "")[:64],
                backfill_mode=BackfillMode.LIVE,
            )
        )
    anomalies.sort(key=lambda a: (a.event_time, -a.severity))
    return anomalies


def _match_nearest_aoi(
    lat: float,
    lon: float,
    aois: list[dict[str, Any]] | None,
    max_dist_km: float,
) -> tuple[str, float] | None:
    if not aois:
        return "global", 0.0
    best_id: str | None = None
    best_dist = float("inf")
    for aoi in aois:
        aid = str(aoi.get("aoi_id") or aoi.get("name") or "unknown")
        bbox = aoi.get("bbox")
        if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
            min_lon, min_lat, max_lon, max_lat = (float(x) for x in bbox)
            clamped_lat = max(min_lat, min(max_lat, lat))
            clamped_lon = max(min_lon, min(max_lon, lon))
            dist_km = haversine_m(lat, lon, clamped_lat, clamped_lon) / 1000.0
        elif "lat" in aoi and "lon" in aoi:
            dist_km = haversine_m(lat, lon, float(aoi["lat"]), float(aoi["lon"])) / 1000.0
        else:
            continue
        if dist_km < best_dist:
            best_dist = dist_km
            best_id = aid
    if best_id is not None and best_dist <= max_dist_km:
        return best_id, best_dist
    return None


def detect_isr_loiter_orbit(
    tracks: dict[str, list[dict[str, Any]]] | list[dict[str, Any]],
    *,
    aois: list[dict[str, Any]] | None = None,
    max_dist_km: float = 150.0,
    min_duration_min: float = 15.0,
    min_total_turn_deg: float = 300.0,
) -> list[KinematicAnomaly]:
    """Detect sustained oval or figure-8 loiter orbits by ISR/AEW/MPA platforms."""
    norm_tracks = reconstruct_adsb_tracks(tracks)
    anomalies: list[KinematicAnomaly] = []

    for icao, pts in norm_tracks.items():
        if len(pts) < 4:
            continue
        if not any(_is_isr_platform(p) for p in pts):
            continue
        dur_min = (pts[-1]["event_time"] - pts[0]["event_time"]).total_seconds() / 60.0
        if dur_min < min_duration_min:
            continue

        headings = _point_headings_deg(pts)
        reversals, total_abs_turn = _count_heading_reversals_180(headings, tolerance_deg=35.0)
        path_km, net_km, diag_km = _track_spatial_stats(pts)
        tortuosity = path_km / max(0.5, net_km)
        if total_abs_turn < min_total_turn_deg and tortuosity < 2.5:
            continue
        if diag_km > 400.0:
            continue

        c_lat = float(np.mean([float(p["lat"]) for p in pts]))
        c_lon = float(np.mean([float(p["lon"]) for p in pts]))
        aoi_hit = _match_nearest_aoi(c_lat, c_lon, aois, max_dist_km=max_dist_km)
        if aoi_hit is None:
            continue
        matched_aoi, dist_km = aoi_hit

        # Distinguish oval vs figure-8 via signed vs absolute cumulative heading change.
        signed_turn = sum(
            _wrap_angle_diff_deg(headings[i - 1], headings[i]) for i in range(1, len(headings))
        )
        turn_balance = abs(signed_turn) / max(1.0, total_abs_turn)
        orbit_shape = "figure8" if turn_balance < 0.45 and total_abs_turn >= 360.0 else "oval"

        ev_time: datetime = pts[-1]["event_time"]
        ing_time: datetime = max(p["ingested_at"] for p in pts)
        severity = min(1.0, max(0.4, 0.35 + 0.008 * min(dur_min, 60.0) + 0.05 * min(reversals, 4)))
        anomalies.append(
            KinematicAnomaly(
                anomaly_id=_anomaly_id("isr_loiter", f"{icao}:{matched_aoi}:{ev_time.isoformat()}"),
                anomaly_type=KinematicAnomalyType.ISR_LOITER_ORBIT,
                aoi_id=matched_aoi,
                track_id=icao,
                severity=round(severity, 3),
                event_time=ev_time,
                ingested_at=ing_time,
                lat=round(c_lat, 5),
                lon=round(c_lon, 5),
                h3_res5=_h3_r5_int(c_lat, c_lon),
                metrics={
                    "aircraft_type": pts[0].get("aircraft_type", ""),
                    "callsign": pts[0].get("callsign", ""),
                    "orbit_shape": orbit_shape,
                    "duration_min": round(dur_min, 2),
                    "total_abs_turn_deg": round(total_abs_turn, 1),
                    "signed_turn_deg": round(signed_turn, 1),
                    "tortuosity": round(tortuosity, 2),
                    "distance_to_aoi_km": round(dist_km, 2),
                    "bbox_diag_km": round(diag_km, 2),
                    "n_points": len(pts),
                },
                artifact_id=str(pts[-1].get("artifact_id") or "")[:64],
                backfill_mode=BackfillMode.LIVE,
            )
        )
    anomalies.sort(key=lambda a: (a.event_time, -a.severity))
    return anomalies


def _shannon_entropy_nats(counts: dict[str, int]) -> float:
    total = sum(counts.values())
    if total <= 0:
        return 0.0
    h_val = 0.0
    for c in counts.values():
        if c > 0:
            p = c / total
            h_val -= p * math.log(p)
    return h_val


def detect_strategic_airbridge_surge(
    tracks: dict[str, list[dict[str, Any]]] | list[dict[str, Any]],
    *,
    aoi_id: str = "global",
    baseline_entropy: float | None = None,
    min_flights: int = 3,
    entropy_drop_thresh: float = 0.25,
    include_domestic_conus: bool = False,
) -> list[KinematicAnomaly]:
    """Detect heavy strategic airlift flow surges via destination Shannon entropy drop.

    By default routine domestic CONUS hub traffic (``24..50N, -125..-66W``) is excluded
    from emitting ``STRATEGIC_AIRBRIDGE_SURGE`` unless ``include_domestic_conus=True``.
    """
    norm_tracks = reconstruct_adsb_tracks(tracks)
    dest_counts: dict[str, int] = defaultdict(int)
    flow_speeds_kn: list[float] = []
    endpoints: list[tuple[float, float]] = []
    latest_event: datetime | None = None
    latest_ingest: datetime | None = None
    flight_ids: list[str] = []
    artifact_id = ""

    for icao, pts in norm_tracks.items():
        if not any(_is_heavy_airlift(p) for p in pts):
            continue
        p_last = pts[-1]
        lat_last = float(p_last["lat"])
        lon_last = float(p_last["lon"])
        if not include_domestic_conus and _is_in_conus_domestic(lat_last, lon_last):
            continue
        flight_ids.append(icao)
        if not artifact_id and p_last.get("artifact_id"):
            artifact_id = str(p_last["artifact_id"])[:64]

        # Destination bucket: explicit label > explicit coords > H3 res-3 cell of final fix.
        dest_key = ""
        if p_last.get("destination"):
            dest_key = str(p_last["destination"]).strip().upper()
        elif (
            _to_float(p_last.get("dest_lat")) is not None
            and _to_float(p_last.get("dest_lon")) is not None
        ):
            dlat = float(p_last["dest_lat"])
            dlon = float(p_last["dest_lon"])
            dest_key = str(h3.latlng_to_cell(dlat, dlon, 3))
        else:
            dest_key = str(h3.latlng_to_cell(float(p_last["lat"]), float(p_last["lon"]), 3))

        dest_counts[dest_key] += 1
        endpoints.append((float(p_last["lat"]), float(p_last["lon"])))

        gs = _to_float(p_last.get("gs_kn"))
        if gs is not None and gs > 0.0:
            flow_speeds_kn.append(gs)
        elif len(pts) >= 2:
            path_km, _, _ = _track_spatial_stats(pts)
            dt_h = max(
                1e-4, (pts[-1]["event_time"] - pts[0]["event_time"]).total_seconds() / 3600.0
            )
            flow_speeds_kn.append((path_km / dt_h) / 1.852)

        et: datetime = p_last["event_time"]
        it: datetime = max(p["ingested_at"] for p in pts)
        if latest_event is None or et > latest_event:
            latest_event = et
        if latest_ingest is None or it > latest_ingest:
            latest_ingest = it

    n_flights = len(flight_ids)
    if n_flights < min_flights or latest_event is None or latest_ingest is None:
        return []

    obs_entropy = _shannon_entropy_nats(dest_counts)
    ref_entropy = (
        float(baseline_entropy) if baseline_entropy is not None else math.log(max(2, n_flights))
    )
    entropy_drop = ref_entropy - obs_entropy
    mean_spd_kn = float(np.mean(flow_speeds_kn)) if flow_speeds_kn else 0.0
    if entropy_drop < entropy_drop_thresh or mean_spd_kn < 120.0:
        return []

    c_lat = float(np.mean([p[0] for p in endpoints]))
    c_lon = float(np.mean([p[1] for p in endpoints]))
    top_dest = max(dest_counts.items(), key=lambda kv: kv[1])[0]
    drop_term = 0.35 * min(1.0, entropy_drop / max(0.5, ref_entropy))
    severity = min(1.0, max(0.35, 0.35 + drop_term + 0.05 * min(n_flights, 6)))
    return [
        KinematicAnomaly(
            anomaly_id=_anomaly_id("airbridge", f"{aoi_id}:{top_dest}:{latest_event.isoformat()}"),
            anomaly_type=KinematicAnomalyType.STRATEGIC_AIRBRIDGE_SURGE,
            aoi_id=aoi_id,
            track_id=f"airlift:{n_flights}",
            severity=round(severity, 3),
            event_time=latest_event,
            ingested_at=latest_ingest,
            lat=round(c_lat, 5),
            lon=round(c_lon, 5),
            h3_res5=_h3_r5_int(c_lat, c_lon),
            metrics={
                "flight_count": n_flights,
                "flight_ids": sorted(flight_ids),
                "dominant_destination": top_dest,
                "destination_counts": dict(dest_counts),
                "observed_entropy_nats": round(obs_entropy, 4),
                "baseline_entropy_nats": round(ref_entropy, 4),
                "entropy_drop_nats": round(entropy_drop, 4),
                "mean_flow_speed_kn": round(mean_spd_kn, 1),
            },
            artifact_id=artifact_id,
            backfill_mode=BackfillMode.LIVE,
        )
    ]


def _normalize_h3_set(cells: set[int] | set[str] | list[int | str] | None) -> set[int]:
    if not cells:
        return set()
    out: set[int] = set()
    for c in cells:
        if isinstance(c, int):
            out.add(c)
        elif isinstance(c, str):
            s = c.strip()
            if s.isdigit():
                out.add(int(s))
            else:
                try:
                    out.add(int(h3.str_to_int(s)))
                except Exception:
                    continue
    return out


def _detect_circular_spoof_ring(
    cluster_tracks: dict[str, list[tuple[float, float]]],
) -> tuple[bool, float | None, float | None]:
    """Detect synthetic circular spoofing rings (multiple aircraft circling a fixed point)."""
    all_pts = [pt for pts in cluster_tracks.values() for pt in pts]
    if len(all_pts) < 6 or len(cluster_tracks) < 2:
        return False, None, None
    c_lat = float(np.mean([p[0] for p in all_pts]))
    c_lon = float(np.mean([p[1] for p in all_pts]))
    radii = np.array([haversine_m(c_lat, c_lon, p[0], p[1]) for p in all_pts], dtype=np.float64)
    mean_r = float(np.mean(radii))
    if not (500.0 <= mean_r <= 50_000.0):
        return False, mean_r, None
    cv = float(np.std(radii) / max(1.0, mean_r))
    return cv <= 0.22, round(mean_r, 1), round(cv, 4)


def detect_kinematic_gps_spoofing(
    tracks: dict[str, list[dict[str, Any]]] | list[dict[str, Any]],
    *,
    kp_index: float | None = None,
    gpsjam_h3_cells: set[int] | set[str] | list[int | str] | None = None,
    sigma_threshold: float = 3.5,
    aoi_id: str = "global",
    time_bucket_sec: float = 300.0,
    max_speed_kn: float = 1200.0,
    max_turn_rate_degps: float = 15.0,
    min_aircraft: int = 2,
) -> list[KinematicAnomaly]:
    """Detect kinematic GNSS spoofing via ENU Kalman innovation & jump clusters.

    Strictly suppresses detections when NOAA SWPC geomagnetic storm index ``kp_index >= 5.0``.
    """
    if kp_index is not None and kp_index >= 5.0:
        return []

    norm_tracks = reconstruct_adsb_tracks(tracks)
    gpsjam_ints = _normalize_h3_set(gpsjam_h3_cells)

    @dataclass
    class _Hit:
        icao24: str
        event_time: datetime
        ingested_at: datetime
        lat: float
        lon: float
        h3_r5: int
        h3_r4: int
        mahal: float
        speed_kn: float
        turn_degps: float
        reasons: tuple[str, ...]
        artifact_id: str

    hits_by_bucket: dict[int, list[_Hit]] = defaultdict(list)

    for icao, pts in norm_tracks.items():
        if len(pts) < 3:
            continue
        kf = run_enu_cv_kalman(pts)
        if kf is None:
            continue
        art = str(pts[-1].get("artifact_id") or "")[:64]
        for pt in kf.points[1:]:
            reasons: list[str] = []
            if pt.dt_s <= 180.0 and pt.mahalanobis_d > sigma_threshold:
                reasons.append("kalman_residual")
            if pt.dt_s >= 0.5 and pt.implied_speed_kn > max_speed_kn:
                reasons.append("impossible_speed")
            if (
                pt.dt_s >= 0.5
                and pt.implied_speed_kn > 120.0
                and pt.implied_turn_rate_degps > max_turn_rate_degps
            ):
                reasons.append("impossible_turn")
            if not reasons:
                continue
            bucket = int(pt.event_time.timestamp() // max(30.0, time_bucket_sec))
            hits_by_bucket[bucket].append(
                _Hit(
                    icao24=icao,
                    event_time=pt.event_time,
                    ingested_at=pt.ingested_at,
                    lat=pt.lat,
                    lon=pt.lon,
                    h3_r5=_h3_r5_int(pt.lat, pt.lon),
                    h3_r4=int(h3.str_to_int(h3.latlng_to_cell(pt.lat, pt.lon, 4))),
                    mahal=pt.mahalanobis_d,
                    speed_kn=pt.implied_speed_kn,
                    turn_degps=pt.implied_turn_rate_degps,
                    reasons=tuple(reasons),
                    artifact_id=art,
                )
            )

    anomalies: list[KinematicAnomaly] = []
    for bucket, bhits in sorted(hits_by_bucket.items()):
        # Group spatially via H3 res-5 1-ring connectivity (never bare cell equality).
        visited: set[int] = set()
        for idx, seed in enumerate(bhits):
            if idx in visited:
                continue
            cluster_idxs = [idx]
            visited.add(idx)
            frontier = {seed.h3_r5}
            changed = True
            while changed:
                changed = False
                neighborhood: set[int] = set()
                for c in frontier:
                    neighborhood |= grid_disk_ids(c, k=1)
                for j, cand in enumerate(bhits):
                    if j in visited:
                        continue
                    if cand.h3_r5 in neighborhood:
                        visited.add(j)
                        cluster_idxs.append(j)
                        frontier.add(cand.h3_r5)
                        changed = True

            cluster = [bhits[i] for i in cluster_idxs]
            aircraft_set = sorted({h.icao24 for h in cluster})
            if len(aircraft_set) < min_aircraft:
                continue

            ring_pts: dict[str, list[tuple[float, float]]] = defaultdict(list)
            for h in cluster:
                ring_pts[h.icao24].append((h.lat, h.lon))
            is_ring, ring_radius_m, ring_cv = _detect_circular_spoof_ring(ring_pts)

            c_lat = float(np.mean([h.lat for h in cluster]))
            c_lon = float(np.mean([h.lon for h in cluster]))
            c_r5 = _h3_r5_int(c_lat, c_lon)
            c_r4 = int(h3.str_to_int(h3.latlng_to_cell(c_lat, c_lon, 4)))
            gpsjam_corrob = bool(
                gpsjam_ints
                and (
                    any(h.h3_r5 in gpsjam_ints or h.h3_r4 in gpsjam_ints for h in cluster)
                    or c_r5 in gpsjam_ints
                    or c_r4 in gpsjam_ints
                )
            )
            max_mahal = max(h.mahal for h in cluster)
            max_spd = max(h.speed_kn for h in cluster)
            ev_time = max(h.event_time for h in cluster)
            ing_time = max(h.ingested_at for h in cluster)
            reason_set = sorted({r for h in cluster for r in h.reasons})
            severity = min(
                1.0,
                max(
                    0.5,
                    0.4
                    + 0.12 * min(len(aircraft_set), 4)
                    + (0.15 if is_ring else 0.0)
                    + (0.15 if gpsjam_corrob else 0.0),
                ),
            )
            anomalies.append(
                KinematicAnomaly(
                    anomaly_id=_anomaly_id(
                        "gps_spoof", f"{bucket}:{c_r5}:{','.join(aircraft_set)}"
                    ),
                    anomaly_type=KinematicAnomalyType.KINEMATIC_GPS_SPOOFING,
                    aoi_id=aoi_id,
                    track_id=f"cluster:{len(aircraft_set)}",
                    severity=round(severity, 3),
                    event_time=ev_time,
                    ingested_at=ing_time,
                    lat=round(c_lat, 5),
                    lon=round(c_lon, 5),
                    h3_res5=c_r5,
                    metrics={
                        "affected_aircraft": aircraft_set,
                        "aircraft_count": len(aircraft_set),
                        "anomaly_events": len(cluster),
                        "max_mahalanobis_d": round(max_mahal, 3),
                        "max_implied_speed_kn": round(max_spd, 1),
                        "sigma_threshold": sigma_threshold,
                        "reasons": reason_set,
                        "circular_ring_detected": is_ring,
                        "ring_radius_m": ring_radius_m,
                        "ring_radial_cv": ring_cv,
                        "kp_index": kp_index,
                        "gpsjam_corroborated": gpsjam_corrob,
                    },
                    artifact_id=cluster[0].artifact_id,
                    backfill_mode=BackfillMode.LIVE,
                )
            )
    anomalies.sort(key=lambda a: (a.event_time, -a.severity))
    return anomalies


def run_live_adsb_kinematics_probe(timeout_s: float = 12.0) -> dict[str, Any]:
    """Run live probe against ``api.adsb.lol/v2/mil`` and report real telemetry counts."""
    status, states = fetch_live_adsb_mil_states(timeout_s=timeout_s)
    tracks = reconstruct_adsb_tracks(states)
    tankers = [icao for icao, pts in tracks.items() if any(_is_tanker(p) for p in pts)]
    isr = [icao for icao, pts in tracks.items() if any(_is_isr_platform(p) for p in pts)]
    airlift = [icao for icao, pts in tracks.items() if any(_is_heavy_airlift(p) for p in pts)]

    # Single snapshot has 1 fix/aircraft; classify multi-point histories only when real
    # multi-fix Silver tracks are present.
    silver_tracks = load_adsb_tracks_from_silver(max_files=16, mil_only=True)
    multi_pt = {k: v for k, v in silver_tracks.items() if len(v) >= 3}
    racetracks = detect_tanker_racetrack(multi_pt) if multi_pt else []
    loiters = detect_isr_loiter_orbit(multi_pt) if multi_pt else []
    surges = detect_strategic_airbridge_surge(tracks) if len(airlift) >= 3 else []
    spoofs = detect_kinematic_gps_spoofing(multi_pt) if multi_pt else []

    return {
        "status": status,
        "source_url": ADSB_LOL_MIL_URL,
        "fetched_at_utc": datetime.now(UTC).isoformat(),
        "live_aircraft_total": len(tracks),
        "live_tanker_count": len(tankers),
        "live_isr_count": len(isr),
        "live_heavy_airlift_count": len(airlift),
        "silver_mil_tracks_loaded": len(silver_tracks),
        "silver_multipoint_tracks": len(multi_pt),
        "tanker_racetrack_anomalies": len(racetracks),
        "isr_loiter_anomalies": len(loiters),
        "airbridge_surge_anomalies": len(surges),
        "gps_spoofing_anomalies": len(spoofs),
    }


__all__ = [
    "ADSB_LOL_MIL_URL",
    "KalmanFilterResult",
    "KalmanTrackPoint",
    "detect_isr_loiter_orbit",
    "detect_kinematic_gps_spoofing",
    "detect_strategic_airbridge_surge",
    "detect_tanker_racetrack",
    "enu_to_latlon",
    "fetch_live_adsb_mil_states",
    "latlon_to_enu_m",
    "load_adsb_tracks_from_silver",
    "reconstruct_adsb_tracks",
    "run_enu_cv_kalman",
    "run_live_adsb_kinematics_probe",
]
