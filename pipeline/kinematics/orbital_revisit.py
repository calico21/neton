"""Orbital reconnaissance revisit windows (SGP4) & maneuver detection (Delta-a/i/e).

Fetches live CelesTrak GP/OMM elements for EO/SAR constellations (Sentinel, Landsat,
Planet, Capella, ICEYE, WorldView/Maxar), propagates 24-hour AOI overpasses using
``sgp4.api.Satrec``, and detects non-drag orbital maneuvers from element deltas.
"""

from __future__ import annotations

import hashlib
import math
from collections import Counter
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import numpy as np
from sgp4 import omm
from sgp4.api import Satrec, jday

from pipeline.contracts_v4 import (
    BackfillMode,
    KinematicAnomaly,
    KinematicAnomalyType,
    OrbitalOverpass,
    require_utc,
)
from pipeline.signals.connectors._common import USER_AGENT, cb_is_open, cb_record_fail, cb_record_ok

CELESTRAK_GP_URL = "https://celestrak.org/NORAD/elements/gp.php"
MU_EARTH_KM3_S2 = 398_600.4418
R_EARTH_KM = 6_378.137
WGS84_E2 = 6.69437999014e-3
OMEGA_EARTH_RAD_S = 7.2921150e-5
SEC_PER_DAY = 86_400.0

_CONSTELLATION_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("SENTINEL", ("SENTINEL", "S1A", "S1B", "S1C", "S1D")),
    ("LANDSAT", ("LANDSAT",)),
    ("PLANET", ("FLOCK", "DOVE", "SKYSAT", "PELICAN", "TANAGER", "PLANET")),
    ("CAPELLA", ("CAPELLA",)),
    ("ICEYE", ("ICEYE",)),
    ("WORLDVIEW_MAXAR", ("WORLDVIEW", "GEOEYE", "LEGION")),
)


def classify_eo_sar_constellation(sat_name: str) -> str | None:
    """Return canonical EO/SAR constellation name or ``None`` if outside filter."""
    up = sat_name.strip().upper()
    if not up:
        return None
    for const, tokens in _CONSTELLATION_RULES:
        if any(tok in up for tok in tokens):
            return const
    return None


def fetch_celestrak_gp_omm(
    groups: tuple[str, ...] = ("resource", "active"),
    *,
    url: str = CELESTRAK_GP_URL,
    timeout_s: float = 20.0,
    eo_sar_only: bool = True,
    max_sats: int = 400,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch live CelesTrak GP/OMM JSON records deduplicated by ``NORAD_CAT_ID``."""
    if cb_is_open("celestrak_gp"):
        return "CIRCUIT_OPEN", []

    deduped: dict[int, dict[str, Any]] = {}
    overall = "OK"
    for grp in groups:
        try:
            resp = httpx.get(
                url,
                params={"GROUP": grp, "FORMAT": "json"},
                timeout=timeout_s,
                headers={"User-Agent": USER_AGENT},
            )
            if resp.status_code == 429:
                cb_record_fail("celestrak_gp", cooldown_s=600.0)
                overall = "DEGRADED_429"
                break
            resp.raise_for_status()
            rows = resp.json()
            if not isinstance(rows, list):
                continue
            for row in rows:
                if not isinstance(row, dict):
                    continue
                name = str(row.get("OBJECT_NAME") or "").strip()
                const = classify_eo_sar_constellation(name)
                if eo_sar_only and const is None:
                    continue
                raw_nid = row.get("NORAD_CAT_ID")
                if raw_nid is None:
                    continue
                nid = int(raw_nid)
                if nid in deduped:
                    continue
                enriched = dict(row)
                enriched["constellation"] = const or "OTHER"
                deduped[nid] = enriched
                if len(deduped) >= max_sats:
                    break
            cb_record_ok("celestrak_gp")
        except Exception as exc:
            cb_record_fail("celestrak_gp")
            overall = f"ERROR:{type(exc).__name__}"
        if len(deduped) >= max_sats:
            break

    return overall, list(deduped.values())


def _parse_utc(value: Any, *, field_name: str = "timestamp") -> datetime:
    if isinstance(value, datetime):
        out = require_utc(value, field_name=field_name)
        assert out is not None
        return out
    if isinstance(value, str):
        s = value.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.astimezone(UTC)
    raise ValueError(f"Unsupported timestamp for {field_name}: {value!r}")


def _build_satrec(entry: dict[str, Any]) -> tuple[Satrec, int, str, str]:
    """Construct ``sgp4.api.Satrec`` from either CelesTrak OMM JSON or TLE lines."""
    if "line1" in entry and "line2" in entry:
        l1 = str(entry["line1"]).strip()
        l2 = str(entry["line2"]).strip()
        sat = Satrec.twoline2rv(l1, l2)
        name = str(entry.get("name") or entry.get("OBJECT_NAME") or f"NORAD-{sat.satnum}").strip()
        nid = int(entry.get("norad_id") or sat.satnum)
        const = str(entry.get("constellation") or classify_eo_sar_constellation(name) or "OTHER")
        return sat, nid, name, const

    sat = Satrec()
    omm.initialize(sat, entry)
    name = str(entry.get("OBJECT_NAME") or entry.get("name") or f"NORAD-{sat.satnum}").strip()
    nid = int(entry.get("NORAD_CAT_ID") or sat.satnum)
    const = str(entry.get("constellation") or classify_eo_sar_constellation(name) or "OTHER")
    return sat, nid, name, const


def _geodetic_to_ecef_km(
    lat_deg: float, lon_deg: float, alt_km: float = 0.0
) -> np.ndarray[Any, Any]:
    phi = math.radians(lat_deg)
    lam = math.radians(lon_deg)
    sin_p = math.sin(phi)
    cos_p = math.cos(phi)
    n_rad = R_EARTH_KM / math.sqrt(max(1e-12, 1.0 - WGS84_E2 * sin_p * sin_p))
    x = (n_rad + alt_km) * cos_p * math.cos(lam)
    y = (n_rad + alt_km) * cos_p * math.sin(lam)
    z = (n_rad * (1.0 - WGS84_E2) + alt_km) * sin_p
    return np.array([x, y, z], dtype=np.float64)


def _gmst_rad_vec(jd_ut1: np.ndarray[Any, Any]) -> np.ndarray[Any, Any]:
    """Compute Greenwich Mean Sidereal Time in radians (Vallado approximation)."""
    t_ut1 = (jd_ut1 - 2451545.0) / 36525.0
    sec = (
        67310.54841
        + (876600.0 * 3600.0 + 8640184.812866) * t_ut1
        + 0.093104 * t_ut1 * t_ut1
        - 6.2e-6 * t_ut1 * t_ut1 * t_ut1
    )
    return np.asarray(np.radians((sec / 240.0) % 360.0), dtype=np.float64)


def _aoi_center(aoi: dict[str, Any]) -> tuple[str, float, float]:
    aid = str(aoi.get("aoi_id") or aoi.get("name") or "aoi")
    if "lat" in aoi and "lon" in aoi:
        return aid, float(aoi["lat"]), float(aoi["lon"])
    bbox = aoi.get("bbox")
    if isinstance(bbox, (list, tuple)) and len(bbox) == 4:
        return aid, 0.5 * (float(bbox[1]) + float(bbox[3])), 0.5 * (float(bbox[0]) + float(bbox[2]))
    raise ValueError(f"AOI {aid!r} requires either (lat, lon) or bbox")


def compute_next_24h_overpasses(
    tles: list[dict[str, Any]],
    aois: list[dict[str, Any]],
    start_utc: datetime,
    *,
    max_off_nadir_deg: float = 45.0,
    step_sec: int = 60,
    horizon_hours: float = 24.0,
    ingested_at: datetime | None = None,
) -> list[OrbitalOverpass]:
    """Propagate SGP4 orbits over ``horizon_hours`` and return AOI overpass windows."""
    t0 = require_utc(start_utc, field_name="start_utc")
    t_ing = require_utc(ingested_at, field_name="ingested_at") or datetime.now(UTC)
    assert t0 is not None
    if step_sec < 10 or horizon_hours <= 0.0 or not tles or not aois:
        return []

    n_steps = round((horizon_hours * 3600.0) / step_sec) + 1
    times = [t0 + timedelta(seconds=i * step_sec) for i in range(n_steps)]
    jd_arr = np.empty(n_steps, dtype=np.float64)
    fr_arr = np.empty(n_steps, dtype=np.float64)
    for i, dt in enumerate(times):
        sec_f = dt.second + dt.microsecond * 1e-6
        jd_i, fr_i = jday(dt.year, dt.month, dt.day, dt.hour, dt.minute, sec_f)
        jd_arr[i] = jd_i
        fr_arr[i] = fr_i

    gmst = _gmst_rad_vec(jd_arr + fr_arr)
    cos_g = np.cos(gmst)
    sin_g = np.sin(gmst)

    aoi_targets = []
    for aoi in aois:
        aid, lat, lon = _aoi_center(aoi)
        r_t = _geodetic_to_ecef_km(lat, lon, 0.0)
        u_t = r_t / max(1e-9, float(np.linalg.norm(r_t)))
        aoi_targets.append((aid, r_t, u_t))

    overpasses: list[OrbitalOverpass] = []
    for entry in tles:
        try:
            sat, nid, name, const = _build_satrec(entry)
            err, r_teme, _ = sat.sgp4_array(jd_arr, fr_arr)
        except Exception:
            continue
        ok_mask = err == 0
        if not np.any(ok_mask):
            continue

        # TEME -> ECEF rotation via GMST.
        rx = r_teme[:, 0]
        ry = r_teme[:, 1]
        rz = r_teme[:, 2]
        ex = cos_g * rx + sin_g * ry
        ey = -sin_g * rx + cos_g * ry
        ez = rz
        r_ecef = np.stack([ex, ey, ez], axis=1)
        r_norm = np.linalg.norm(r_ecef, axis=1)
        nadir_unit = -r_ecef / np.maximum(1e-9, r_norm[:, None])

        for aid, r_t, u_t in aoi_targets:
            los_vec = r_t[None, :] - r_ecef  # satellite -> target
            los_norm = np.linalg.norm(los_vec, axis=1)
            los_unit = los_vec / np.maximum(1e-9, los_norm[:, None])
            # Above local horizon: (r_sat - r_target) dot up_unit > 0.
            above = np.sum((-los_vec) * u_t[None, :], axis=1) > 0.0
            cos_on = np.clip(np.sum(los_unit * nadir_unit, axis=1), -1.0, 1.0)
            off_nadir = np.degrees(np.arccos(cos_on))
            visible = ok_mask & above & (off_nadir <= max_off_nadir_deg)

            idxs = np.flatnonzero(visible)
            if idxs.size == 0:
                continue

            # Partition contiguous visible samples into distinct pass windows.
            splits = np.where(np.diff(idxs) > 1)[0] + 1
            for seg in np.split(idxs, splits):
                aos_i = int(seg[0])
                los_i = int(seg[-1])
                tca_i = int(seg[int(np.argmin(off_nadir[seg]))])
                min_on = float(np.clip(off_nadir[tca_i], 0.0, 90.0))
                aos_t = times[aos_i]
                tca_t = times[tca_i]
                los_t = times[los_i]
                ovp_hash = hashlib.sha256(f"{nid}:{aid}:{tca_t.isoformat()}".encode()).hexdigest()
                oid = f"ovp_{ovp_hash[:20]}"
                overpasses.append(
                    OrbitalOverpass(
                        overpass_id=oid,
                        norad_id=max(1, nid),
                        sat_name=name[:128],
                        constellation=const[:64],
                        aoi_id=aid[:128],
                        aos_utc=aos_t,
                        tca_utc=tca_t,
                        los_utc=los_t,
                        off_nadir_deg=round(min_on, 2),
                        maneuver_detected=False,
                        delta_a_km=None,
                        delta_i_deg=None,
                        delta_e=None,
                        ingested_at=t_ing,
                    )
                )

    overpasses.sort(key=lambda o: (o.tca_utc, o.off_nadir_deg))
    return overpasses


def compute_orbital_elements_from_gp(tle_or_omm: dict[str, Any]) -> dict[str, Any]:
    """Extract classical elements ``(a_km, i_deg, e, perigee_alt_km, epoch_utc)`` from GP/TLE."""
    if "MEAN_MOTION" in tle_or_omm:
        n_rev_day = float(tle_or_omm["MEAN_MOTION"])
        inc_deg = float(tle_or_omm["INCLINATION"])
        ecc = float(tle_or_omm["ECCENTRICITY"])
        nid = int(tle_or_omm.get("NORAD_CAT_ID") or 0)
        name = str(tle_or_omm.get("OBJECT_NAME") or f"NORAD-{nid}").strip()
        epoch_utc = _parse_utc(tle_or_omm["EPOCH"], field_name="EPOCH")
        bstar = float(tle_or_omm.get("BSTAR") or 0.0)
    else:
        sat, nid, name, _ = _build_satrec(tle_or_omm)
        # sat.no_kozai is rad/min
        n_rev_day = float(sat.no_kozai) * 1440.0 / (2.0 * math.pi)
        inc_deg = math.degrees(float(sat.inclo))
        ecc = float(sat.ecco)
        bstar = float(sat.bstar)
        yr = int(sat.epochyr)
        full_yr = yr + (2000 if yr < 57 else 1900)
        epoch_utc = datetime(full_yr, 1, 1, tzinfo=UTC) + timedelta(days=float(sat.epochdays) - 1.0)

    n_rad_s = n_rev_day * (2.0 * math.pi) / SEC_PER_DAY
    if n_rad_s <= 0.0:
        raise ValueError(f"Invalid mean motion: {n_rev_day}")
    a_km = (MU_EARTH_KM3_S2 / (n_rad_s * n_rad_s)) ** (1.0 / 3.0)
    perigee_alt_km = a_km * (1.0 - ecc) - R_EARTH_KM
    return {
        "norad_id": nid,
        "sat_name": name,
        "a_km": a_km,
        "i_deg": inc_deg,
        "e": ecc,
        "perigee_alt_km": perigee_alt_km,
        "bstar": bstar,
        "epoch_utc": epoch_utc,
    }


def detect_orbital_maneuver(
    prev_tle: dict[str, Any],
    curr_tle: dict[str, Any],
    *,
    aoi_id: str = "global",
    da_thresh_km: float = 0.5,
    di_thresh_deg: float = 0.05,
    de_thresh: float = 0.002,
    max_drag_decay_km_per_day: float = 0.35,
    ingested_at: datetime | None = None,
) -> KinematicAnomaly | None:
    """Detect non-drag orbital maneuvers via ``Delta a``, ``Delta i``, ``Delta e``."""
    el_prev = compute_orbital_elements_from_gp(prev_tle)
    el_curr = compute_orbital_elements_from_gp(curr_tle)
    t_ing = require_utc(ingested_at, field_name="ingested_at") or datetime.now(UTC)

    da_km = float(el_curr["a_km"] - el_prev["a_km"])
    di_deg = float(el_curr["i_deg"] - el_prev["i_deg"])
    de = float(el_curr["e"] - el_prev["e"])
    dt_days = max(
        0.01,
        (el_curr["epoch_utc"] - el_prev["epoch_utc"]).total_seconds() / SEC_PER_DAY,
    )

    # Atmospheric drag strictly decays semi-major axis (da < 0) faster at lower perigee.
    perigee_km = min(float(el_prev["perigee_alt_km"]), float(el_curr["perigee_alt_km"]))
    alt_factor = 1.0 if perigee_km >= 550.0 else max(1.0, (600.0 - perigee_km) / 100.0)
    drag_bound_km = max_drag_decay_km_per_day * alt_factor * dt_days
    is_drag_only = (
        da_km <= 0.0
        and abs(da_km) <= max(da_thresh_km, drag_bound_km)
        and abs(di_deg) < di_thresh_deg
        and abs(de) < de_thresh
    )
    if is_drag_only:
        return None

    maneuver_triggered = (
        (da_km > da_thresh_km)
        or (da_km < -max(da_thresh_km, drag_bound_km))
        or (abs(di_deg) >= di_thresh_deg)
        or (abs(de) >= de_thresh)
    )
    if not maneuver_triggered:
        return None

    # Approximate delta-v budget (m/s) from vis-viva semi-major axis & inclination changes.
    a_avg_km = max(R_EARTH_KM + 100.0, 0.5 * (float(el_prev["a_km"]) + float(el_curr["a_km"])))
    v_orb_mps = math.sqrt(MU_EARTH_KM3_S2 / a_avg_km) * 1000.0
    dv_a = 0.5 * v_orb_mps * abs(da_km) / a_avg_km
    dv_i = 2.0 * v_orb_mps * math.sin(math.radians(abs(di_deg)) * 0.5)
    dv_e = 0.5 * v_orb_mps * abs(de)
    est_dv_mps = math.sqrt(dv_a * dv_a + dv_i * dv_i + dv_e * dv_e)

    severity = min(1.0, max(0.35, 0.35 + 0.08 * min(est_dv_mps, 8.0)))
    nid = int(el_curr["norad_id"] or el_prev["norad_id"])
    ev_t: datetime = el_curr["epoch_utc"]
    aid_hash = hashlib.sha256(f"{nid}:{ev_t.isoformat()}:{da_km:.4f}".encode()).hexdigest()[:20]
    return KinematicAnomaly(
        anomaly_id=f"orb_dv_{aid_hash}",
        anomaly_type=KinematicAnomalyType.ORBITAL_MANEUVER_DELTA_V,
        aoi_id=aoi_id,
        track_id=f"norad:{nid}",
        severity=round(severity, 3),
        event_time=ev_t,
        ingested_at=t_ing,
        lat=None,
        lon=None,
        h3_res5=None,
        metrics={
            "norad_id": nid,
            "sat_name": el_curr["sat_name"],
            "delta_a_km": round(da_km, 4),
            "delta_i_deg": round(di_deg, 5),
            "delta_e": round(de, 6),
            "dt_days": round(dt_days, 3),
            "perigee_alt_km": round(perigee_km, 2),
            "drag_bound_km": round(drag_bound_km, 4),
            "estimated_delta_v_mps": round(est_dv_mps, 3),
        },
        artifact_id="",
        backfill_mode=BackfillMode.LIVE,
    )


def run_live_orbital_probe(timeout_s: float = 20.0) -> dict[str, Any]:
    """Fetch live CelesTrak EO/SAR GP/OMM elements and propagate next-24h AOI overpasses."""
    status, sats = fetch_celestrak_gp_omm(
        groups=("resource", "active"),
        timeout_s=timeout_s,
        eo_sar_only=True,
        max_sats=300,
    )
    const_counts = dict(
        sorted(Counter(str(s.get("constellation") or "OTHER") for s in sats).items())
    )
    aois = [
        {"aoi_id": "hormuz_gulf", "lat": 26.5667, "lon": 56.2500},
        {"aoi_id": "gibraltar_wmed", "lat": 35.9500, "lon": -5.6000},
        {"aoi_id": "taiwan_strait", "lat": 24.0000, "lon": 119.5000},
    ]
    start_utc = datetime.now(UTC)
    overpasses = (
        compute_next_24h_overpasses(
            sats[:150],
            aois,
            start_utc,
            max_off_nadir_deg=45.0,
            step_sec=60,
        )
        if sats
        else []
    )
    return {
        "status": status,
        "source_url": CELESTRAK_GP_URL,
        "fetched_at_utc": start_utc.isoformat(),
        "eo_sar_satellites_fetched": len(sats),
        "constellation_counts": const_counts,
        "aois_propagated": [a["aoi_id"] for a in aois],
        "overpasses_next_24h": len(overpasses),
        "earliest_overpasses": [
            {
                "sat_name": o.sat_name,
                "norad_id": o.norad_id,
                "constellation": o.constellation,
                "aoi_id": o.aoi_id,
                "tca_utc": o.tca_utc.isoformat(),
                "off_nadir_deg": o.off_nadir_deg,
            }
            for o in overpasses[:5]
        ],
    }


__all__ = [
    "CELESTRAK_GP_URL",
    "classify_eo_sar_constellation",
    "compute_next_24h_overpasses",
    "compute_orbital_elements_from_gp",
    "detect_orbital_maneuver",
    "fetch_celestrak_gp_omm",
    "run_live_orbital_probe",
]
