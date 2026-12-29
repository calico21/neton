"""ENVIRONMENTAL_GATE connectors: SWPC Kp, METAR/SIGMET/marine wx, lunar illumination (0 votes)."""

from __future__ import annotations

import csv
import io
import math
import os
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import psycopg

from pipeline.signals.baseline import clamp_score
from pipeline.signals.connectors._common import (
    SIGNAL_CACHE_DIR,
    USER_AGENT,
    as_utc,
    cache_read,
    cache_write,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
    slug_hash,
)
from pipeline.signals.contract import (
    BaselineMode,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)

KP_STORM_THRESHOLD = 5.0
AWC_METAR_URL = "https://aviationweather.gov/api/data/metar"
AWC_SIGMET_URL = "https://aviationweather.gov/api/data/isigmet"
IEM_ASOS_URL = "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py"
OPEN_METEO_MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"
NASA_EONET_URL = "https://eonet.gsfc.nasa.gov/api/v3/events"
NASA_DONKI_GST_URL = "https://api.nasa.gov/DONKI/GST"

_CONVECTIVE_WX_RE = re.compile(r"\b(TS|TSRA|\+TS|FC|VA|SQ|DS|SS|GR|CB|SEV|TURB|ICE)\b", re.I)

# Representative ICAO METAR stations per theater country code
THEATER_METAR_STATIONS: dict[str, tuple[str, ...]] = {
    "CU": ("MUHA",),
    "IR": ("OIII", "OIKB", "OIFM"),
    "SY": ("OSDI",),
    "VE": ("SVMI",),
    "IL": ("LLBG",),
    "LB": ("OLBA",),
    "RU": ("UUEE",),
    "AE": ("OMDB",),
}


def compute_lunar_illumination(dt: datetime) -> dict[str, Any]:
    """Deterministic astronomical lunar illumination fraction [0.0, 1.0] & phase (zero API)."""
    u = as_utc(dt)
    # Synodic month calculation referenced to known New Moon (2000-01-06T18:14:00Z)
    ref_nm = datetime(2000, 1, 6, 18, 14, tzinfo=UTC)
    synodic_days = 29.530588853
    days_since = (u - ref_nm).total_seconds() / 86400.0
    phase_cycle = (days_since % synodic_days) / synodic_days  # 0=new, 0.5=full
    illum = 0.5 * (1.0 - math.cos(2.0 * math.pi * phase_cycle))
    if illum <= 0.25:
        label = "DARK_NIGHT_FAVORABLE"
    elif illum >= 0.75:
        label = "FULL_MOON"
    else:
        label = "PARTIAL_MOON"
    return {
        "illumination": round(max(0.0, min(1.0, illum)), 3),
        "phase_cycle": round(phase_cycle, 3),
        "visibility_class": label,
    }


def compute_weather_viability(
    *,
    visibility_sm: float | None = None,
    ceiling_ft: float | None = None,
    wind_kt: float | None = None,
    gust_kt: float | None = None,
    wx_codes: str = "",
    wave_height_m: float | None = None,
    sigmet_hazard: bool = False,
) -> dict[str, Any]:
    """Compute transparent tactical weather viability index in `[0.0, 1.0]` & scrub flag."""
    penalty = 0.0
    reasons: list[str] = []

    if sigmet_hazard:
        penalty += 0.55
        reasons.append("SIGMET_ACTIVE")
    if wx_codes and _CONVECTIVE_WX_RE.search(wx_codes):
        penalty += 0.40
        reasons.append(f"WX_CODE:{wx_codes.strip()[:16]}")
    if visibility_sm is not None:
        if visibility_sm < 1.0:
            penalty += 0.40
            reasons.append("LOW_VIS_IFR")
        elif visibility_sm < 3.0:
            penalty += 0.20
            reasons.append("MARGINAL_VIS")
    if ceiling_ft is not None:
        if ceiling_ft < 500.0:
            penalty += 0.35
            reasons.append("LOW_CEIL_LIFR")
        elif ceiling_ft < 1500.0:
            penalty += 0.15
            reasons.append("MARGINAL_CEIL")
    eff_wind = max(wind_kt or 0.0, gust_kt or 0.0)
    if eff_wind >= 35.0:
        penalty += 0.35
        reasons.append("HIGH_WIND_GUST")
    elif eff_wind >= 22.0:
        penalty += 0.15
        reasons.append("MODERATE_WIND")
    if wave_height_m is not None:
        if wave_height_m >= 3.5:
            penalty += 0.30
            reasons.append("ROUGH_SEA")
        elif wave_height_m >= 2.0:
            penalty += 0.10
            reasons.append("CHOPPY_SEA")

    viability = round(max(0.0, min(1.0, 1.0 - penalty)), 3)
    weather_explained = bool(
        sigmet_hazard
        or (wx_codes and bool(_CONVECTIVE_WX_RE.search(wx_codes)))
        or (visibility_sm is not None and visibility_sm < 1.0)
        or eff_wind >= 38.0
    )
    return {
        "viability_index": viability,
        "go_nogo": "NO_GO" if viability < 0.40 else ("MARGINAL" if viability < 0.70 else "GO"),
        "weather_explained": weather_explained,
        "reasons": reasons,
    }


def fetch_iem_metar_history(
    station: str,
    *,
    start_utc: datetime,
    end_utc: datetime,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 10.0,
) -> list[dict[str, Any]]:
    """Fetch 2026 historical ASOS/METAR observations from Iowa Environmental Mesonet."""
    s_u = as_utc(start_utc)
    e_u = as_utc(end_utc)
    key = f"iem:{station}:{s_u.date().isoformat()}:{e_u.date().isoformat()}"
    cpath = cache_dir / f"iem_{slug_hash(key)}.json"
    cached = cache_read(cpath, max_age_s=0.0)
    if cached and isinstance(cached.get("obs"), list):
        return list(cached["obs"])
    if not allow_network or cb_is_open("iem_asos"):
        return []

    try:
        resp = httpx.get(
            IEM_ASOS_URL,
            params={
                "station": station.upper(),
                "data": "vsby,sknt,gust,wxcodes,skyl1",
                "year1": str(s_u.year),
                "month1": str(s_u.month),
                "day1": str(s_u.day),
                "year2": str(e_u.year),
                "month2": str(e_u.month),
                "day2": str(e_u.day),
                "tz": "Etc/UTC",
                "format": "onlycomma",
                "report_type": "3",
            },
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        reader = csv.DictReader(io.StringIO(resp.text))
        obs: list[dict[str, Any]] = []
        for row in reader:
            valid = str(row.get("valid") or "").strip()
            if not valid:
                continue
            def _flt(k: str, _row: dict[str | Any, str | Any] = row) -> float | None:
                v = str(_row.get(k) or "").strip()
                if not v or v.upper() in ("M", "NA", "NULL"):
                    return None
                try:
                    return float(v)
                except ValueError:
                    return None
            obs.append(
                {
                    "station": station.upper(),
                    "valid": valid.replace(" ", "T") + "+00:00",
                    "vsby_sm": _flt("vsby"),
                    "wind_kt": _flt("sknt"),
                    "gust_kt": _flt("gust"),
                    "ceiling_ft": _flt("skyl1"),
                    "wx_codes": str(row.get("wxcodes") or "").replace("M", "").strip(),
                }
            )
        cb_record_ok("iem_asos")
        cache_write(
            cpath,
            {"fetched_at": datetime.now(UTC).isoformat(), "station": station.upper(), "obs": obs},
        )
        return obs
    except Exception:
        cb_record_fail("iem_asos")
        return []


def fetch_awc_live_sigmets(
    *,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 8.0,
) -> list[dict[str, Any]]:
    """Fetch live international SIGMET advisories from NOAA Aviation Weather Center."""
    cpath = cache_dir / "awc_sigmets.json"
    cached = cache_read(cpath, max_age_s=1800.0)
    if cached and isinstance(cached.get("sigmets"), list):
        return list(cached["sigmets"])
    if not allow_network or cb_is_open("awc_sigmet"):
        return []

    try:
        resp = httpx.get(
            AWC_SIGMET_URL,
            params={"format": "json"},
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        raw = resp.json()
        sigmets = raw if isinstance(raw, list) else []
        compact = [
            {
                "icao_id": str(s.get("icaoId") or ""),
                "fir_id": str(s.get("firId") or ""),
                "hazard": str(s.get("hazard") or ""),
                "qualifier": str(s.get("qualifier") or ""),
                "valid_from": s.get("validTimeFrom"),
                "valid_to": s.get("validTimeTo"),
                "coords": s.get("coords") or [],
            }
            for s in sigmets[:150]
            if isinstance(s, dict)
        ]
        cb_record_ok("awc_sigmet")
        cache_write(
            cpath,
            {"fetched_at": datetime.now(UTC).isoformat(), "sigmets": compact},
        )
        return compact
    except Exception:
        cb_record_fail("awc_sigmet")
        return []


def fetch_marine_wave_history(
    lat: float,
    lon: float,
    *,
    start_utc: datetime,
    end_utc: datetime,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 8.0,
) -> list[dict[str, Any]]:
    """Fetch hourly marine wave heights from Open-Meteo Marine API (free 2026 history)."""
    s_u = as_utc(start_utc)
    e_u = as_utc(end_utc)
    key = f"marine:{round(lat, 2)}:{round(lon, 2)}:{s_u.date()}:{e_u.date()}"
    cpath = cache_dir / f"marine_{slug_hash(key)}.json"
    cached = cache_read(cpath, max_age_s=0.0)
    if cached and isinstance(cached.get("hours"), list):
        return list(cached["hours"])
    if not allow_network or cb_is_open("open_meteo_marine"):
        return []

    try:
        resp = httpx.get(
            OPEN_METEO_MARINE_URL,
            params={
                "latitude": round(lat, 3),
                "longitude": round(lon, 3),
                "hourly": "wave_height",
                "start_date": s_u.date().isoformat(),
                "end_date": e_u.date().isoformat(),
            },
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        hourly = (resp.json() or {}).get("hourly") or {}
        times = hourly.get("time") or []
        waves = hourly.get("wave_height") or []
        out = [
            {"time": f"{t}:00+00:00", "wave_height_m": float(w) if w is not None else None}
            for t, w in zip(times, waves, strict=False)
        ]
        cb_record_ok("open_meteo_marine")
        cache_write(cpath, {"fetched_at": datetime.now(UTC).isoformat(), "hours": out})
        return out
    except Exception:
        cb_record_fail("open_meteo_marine")
        return []


def sigmet_overlaps_bbox(sigmets: list[dict[str, Any]], bbox: list[float]) -> bool:
    """Return True if any active convective/ash/turb SIGMET coordinate falls in `bbox`."""
    if len(bbox) != 4:
        return False
    min_lon, min_lat, max_lon, max_lat = bbox
    for sm in sigmets:
        haz = str(sm.get("hazard") or "").upper()
        if not any(h in haz for h in ("TS", "CONV", "VA", "ASH", "TURB", "ICE", "TC")):
            continue
        for pt in sm.get("coords") or []:
            if not isinstance(pt, dict):
                continue
            lat = pt.get("lat")
            lon = pt.get("lon")
            if lat is None or lon is None:
                continue
            if min_lat <= float(lat) <= max_lat and min_lon <= float(lon) <= max_lon:
                return True
    return False


def evaluate_weather_gate(
    *,
    bbox: list[float],
    country_iso2: str | None,
    t_v: datetime,
    metar_obs: list[dict[str, Any]] | None = None,
    sigmets: list[dict[str, Any]] | None = None,
    marine_hours: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Assemble combined `go_nogo_env` dict (`METAR` + `SIGMET` + marine wave + lunar)."""
    tv = as_utc(t_v)
    lunar = compute_lunar_illumination(tv)

    # Select latest METAR <= tv within 6h
    best_obs: dict[str, Any] | None = None
    best_ts: datetime | None = None
    for ob in metar_obs or []:
        raw_t = ob.get("valid")
        if not raw_t:
            continue
        try:
            dt_u = as_utc(datetime.fromisoformat(str(raw_t).replace("Z", "+00:00")))
        except ValueError:
            continue
        if dt_u <= tv and dt_u >= tv - timedelta(hours=6) and (best_ts is None or dt_u > best_ts):
            best_ts = dt_u
            best_obs = ob

    wave_m: float | None = None
    for mh in marine_hours or []:
        raw_t = mh.get("time")
        if not raw_t:
            continue
        try:
            dt_u = as_utc(datetime.fromisoformat(str(raw_t).replace("Z", "+00:00")))
        except ValueError:
            continue
        if dt_u <= tv and dt_u >= tv - timedelta(hours=3) and mh.get("wave_height_m") is not None:
            wave_m = float(mh["wave_height_m"])

    sig_hit = sigmet_overlaps_bbox(sigmets or [], bbox)
    wx = compute_weather_viability(
        visibility_sm=best_obs.get("vsby_sm") if best_obs else None,
        ceiling_ft=best_obs.get("ceiling_ft") if best_obs else None,
        wind_kt=best_obs.get("wind_kt") if best_obs else None,
        gust_kt=best_obs.get("gust_kt") if best_obs else None,
        wx_codes=str(best_obs.get("wx_codes") or "") if best_obs else "",
        wave_height_m=wave_m,
        sigmet_hazard=sig_hit,
    )
    _ = country_iso2
    return {
        **wx,
        "sigmet_overlap": sig_hit,
        "wave_height_m": wave_m,
        "metar_station": best_obs.get("station") if best_obs else None,
        "lunar": lunar,
    }


def query_latest_kp(cur: psycopg.Cursor[Any], t_v: datetime, t_k: datetime) -> float | None:
    """Return latest NOAA SWPC Kp index strictly <= (t_v, t_k)."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    cur.execute(
        """
        SELECT metadata->>'kp_index'
        FROM feed_items
        WHERE source_id = 'noaa_swpc'
          AND ingested_at <= %s
          AND (source_event_time IS NULL OR source_event_time <= %s)
        ORDER BY source_event_time DESC NULLS LAST, ingested_at DESC
        LIMIT 1
        """,
        (tk, tv),
    )
    row = cur.fetchone()
    if not row or row[0] is None:
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def build_space_weather_gate_reading(
    kp_index: float | None,
    *,
    t_v: datetime,
    t_k: datetime,
) -> SignalReading:
    """Build strict `ENVIRONMENTAL_GATE` reading (0 votes, never an alert domain)."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    if kp_index is None:
        return SignalReading(
            connector_id="space_weather",
            domain=DomainId.ENVIRONMENTAL_GATE,
            sub_signal="kp_geomagnetic_gate",
            cadence=Cadence.FILTER_GATE,
            role=SignalRole.FILTER_GATE,
            value=None,
            baseline_days=0.0,
            baseline_mode=BaselineMode.FLAT_14D,
            anomaly_score=0.0,
            direction=Direction.NEUTRAL,
            status=ConnectorStatus.WARMUP,
            event_time=tv,
            ingested_at=tk,
            missing_reason="NO_KP_SAMPLE_AT_TK",
        )
    return SignalReading(
        connector_id="space_weather",
        domain=DomainId.ENVIRONMENTAL_GATE,
        sub_signal="kp_geomagnetic_gate",
        cadence=Cadence.FILTER_GATE,
        role=SignalRole.FILTER_GATE,
        value=round(float(kp_index), 2),
        baseline_days=7.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=clamp_score(float(kp_index) / 9.0),
        direction=Direction.STAND_DOWN if kp_index >= KP_STORM_THRESHOLD else Direction.NEUTRAL,
        status=ConnectorStatus.LIVE,
        event_time=tv,
        ingested_at=tk,
    )


def build_weather_gate_reading(
    go_nogo_env: dict[str, Any],
    *,
    t_v: datetime,
    t_k: datetime,
) -> SignalReading:
    """Build strict `ENVIRONMENTAL_GATE` reading for METAR/SIGMET/marine wx (0 votes)."""
    viability = float(go_nogo_env.get("viability_index", 1.0))
    return SignalReading(
        connector_id="metar_sigmet_wx",
        domain=DomainId.ENVIRONMENTAL_GATE,
        sub_signal="tactical_wx_gate",
        cadence=Cadence.FILTER_GATE,
        role=SignalRole.FILTER_GATE,
        value=viability,
        baseline_days=0.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=clamp_score(1.0 - viability),
        direction=(
            Direction.STAND_DOWN
            if bool(go_nogo_env.get("weather_explained"))
            else Direction.NEUTRAL
        ),
        status=ConnectorStatus.LIVE if go_nogo_env.get("metar_station") else ConnectorStatus.WARMUP,
        event_time=as_utc(t_v),
        ingested_at=as_utc(t_k),
    )


def _haversine_km_gate(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def fetch_nasa_eonet_events(
    *,
    status: str = "open",
    limit: int = 30,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 12.0,
) -> list[dict[str, Any]]:
    """Fetch open natural hazards from NASA EONET v3 (read-only false-positive scrubber)."""
    cpath = cache_dir / "nasa_eonet_open.json"
    cached = cache_read(cpath, max_age_s=1800.0)
    if cached and isinstance(cached.get("events"), list):
        return list(cached["events"])
    if not allow_network or cb_is_open("nasa_eonet"):
        return []
    try:
        resp = httpx.get(
            NASA_EONET_URL,
            params={"status": status, "limit": limit},
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        out: list[dict[str, Any]] = []
        for ev in (resp.json() or {}).get("events") or []:
            cats = [str(c.get("id") or "") for c in (ev.get("categories") or [])]
            geoms = ev.get("geometry") or []
            latest = geoms[-1] if geoms else {}
            coords = latest.get("coordinates") or []
            if len(coords) >= 2 and isinstance(coords[0], (int, float)):
                out.append(
                    {
                        "id": str(ev.get("id") or ""),
                        "title": str(ev.get("title") or ""),
                        "categories": cats,
                        "lon": float(coords[0]),
                        "lat": float(coords[1]),
                        "date": str(latest.get("date") or ""),
                    }
                )
        cb_record_ok("nasa_eonet")
        cache_write(cpath, {"fetched_at": datetime.now(UTC).isoformat(), "events": out})
        return out
    except Exception:
        cb_record_fail("nasa_eonet")
        return []


def check_eonet_natural_hazard(
    lat: float,
    lon: float,
    eonet_events: list[dict[str, Any]],
    *,
    radius_km: float = 100.0,
) -> dict[str, Any]:
    """Scrub thermal/airspace anomalies explained by natural wildfires, volcanoes, or storms."""
    natural_cats = {"wildfires", "volcanoes", "severeStorms", "dustHaze"}
    matches: list[dict[str, Any]] = []
    for ev in eonet_events:
        cats = set(str(c) for c in (ev.get("categories") or []))
        if not (cats & natural_cats):
            continue
        elat = ev.get("lat")
        elon = ev.get("lon")
        if elat is None or elon is None:
            continue
        dist = _haversine_km_gate(lat, lon, float(elat), float(elon))
        if dist <= radius_km:
            matches.append(
                {
                    "id": ev.get("id"),
                    "title": ev.get("title"),
                    "categories": sorted(cats & natural_cats),
                    "distance_km": round(dist, 1),
                }
            )
    return {
        "natural_hazard_explained": len(matches) > 0,
        "matches": matches[:5],
    }


def fetch_nasa_donki_gst(
    *,
    days_back: int = 5,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Fetch NASA DONKI geomagnetic storms as additive corroborator alongside NOAA SWPC Kp."""
    api_key = os.environ.get("NASA_API_KEY", "").strip()
    if not api_key:
        return {"status": "AUTH_MISSING", "storms": [], "max_kp": None}
    cpath = cache_dir / "nasa_donki_gst.json"
    cached = cache_read(cpath, max_age_s=3600.0)
    if cached and isinstance(cached.get("storms"), list):
        return cached
    if not allow_network or cb_is_open("nasa_donki"):
        return {"status": "CACHE_ONLY", "storms": [], "max_kp": None}

    end_d = datetime.now(UTC).date()
    start_d = end_d - timedelta(days=max(1, days_back))
    try:
        resp = httpx.get(
            NASA_DONKI_GST_URL,
            params={"startDate": str(start_d), "endDate": str(end_d), "api_key": api_key},
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        if resp.status_code in (401, 403):
            cb_record_fail("nasa_donki")
            return {"status": "AUTH_INVALID", "storms": [], "max_kp": None}
        if resp.status_code == 404:
            payload: dict[str, Any] = {
                "status": "OK",
                "fetched_at": datetime.now(UTC).isoformat(),
                "storms": [],
                "max_kp": None,
            }
            cb_record_ok("nasa_donki")
            cache_write(cpath, payload)
            return payload
        resp.raise_for_status()
        raw = resp.json()
        storms = raw if isinstance(raw, list) else []
        max_kp: float | None = None
        compact: list[dict[str, Any]] = []
        for s in storms:
            kps = [
                float(k["kpIndex"])
                for k in (s.get("allKpIndex") or [])
                if isinstance(k, dict) and k.get("kpIndex") is not None
            ]
            top_kp = max(kps) if kps else None
            if top_kp is not None and (max_kp is None or top_kp > max_kp):
                max_kp = top_kp
            compact.append(
                {
                    "gst_id": str(s.get("gstID") or ""),
                    "start_time": str(s.get("startTime") or ""),
                    "max_kp": top_kp,
                }
            )
        payload = {
            "status": "OK",
            "fetched_at": datetime.now(UTC).isoformat(),
            "storms": compact,
            "max_kp": max_kp,
        }
        cb_record_ok("nasa_donki")
        cache_write(cpath, payload)
        return payload
    except Exception:
        cb_record_fail("nasa_donki")
        return {"status": "DEGRADED", "storms": [], "max_kp": None}


def build_eonet_gate_reading(
    hazard_check: dict[str, Any],
    *,
    t_v: datetime,
    t_k: datetime,
) -> SignalReading:
    """Build strict `ENVIRONMENTAL_GATE` reading for NASA EONET natural hazards (0 votes)."""
    explained = bool(hazard_check.get("natural_hazard_explained"))
    return SignalReading(
        connector_id="metar_sigmet_wx",
        domain=DomainId.ENVIRONMENTAL_GATE,
        sub_signal="eonet_natural_hazard_gate",
        cadence=Cadence.FILTER_GATE,
        role=SignalRole.FILTER_GATE,
        value=float(len(hazard_check.get("matches") or [])),
        baseline_days=0.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=1.0 if explained else 0.0,
        direction=Direction.STAND_DOWN if explained else Direction.NEUTRAL,
        status=ConnectorStatus.LIVE,
        event_time=as_utc(t_v),
        ingested_at=as_utc(t_k),
        evidence_ids=[f"eonet:{m['id']}" for m in (hazard_check.get("matches") or [])[:3]],
    )
