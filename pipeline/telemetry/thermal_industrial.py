"""Industrial thermal anomaly, persistent flare mask, and Sentinel-5P NO2 coupling.

Strict secret hygiene:
- Loads ``FIRMS_MAP_KEY`` exclusively via ``load_dotenv_if_present()``.
- NEVER prints, logs, returns, or stores ``FIRMS_MAP_KEY`` or raw FIRMS URLs.
- All URI sanitization redacts both query keys (via ``sanitize_uri``) AND
  FIRMS path-embedded keys (``/api/area/csv/<REDACTED>/...``).
"""

from __future__ import annotations

import math
import os
import re
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import h3
import httpx
import yaml

from pipeline.bronze import sanitize_uri
from pipeline.signals.connectors._common import (
    USER_AGENT,
    as_utc,
    load_dotenv_if_present,
)
from pipeline.signals.connectors.energy_thermal import (
    fetch_firms_area_csv,
    fetch_s5p_no2_stats,
    has_firms_key,
)
from pipeline.signals.connectors.sar import get_cdse_access_token

EONET_EVENTS_URL = "https://eonet.gsfc.nasa.gov/api/v3/events"
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
AOIS_CONFIG_PATH = Path("configs/aois.yaml")

_FIRMS_PATH_KEY_RE = re.compile(r"(/api/area/csv/)([^/]+)(/)", re.IGNORECASE)
_NATURAL_EONET_TOKENS = ("wildfire", "volcan", "fire")
_EARTH_RADIUS_KM = 6371.0088


def _sanitize_thermal_uri(uri: str) -> str:
    """Redact both query-string secrets and FIRMS path-embedded map keys."""
    return _FIRMS_PATH_KEY_RE.sub(r"\1[REDACTED]\3", sanitize_uri(uri))


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = (
        math.sin(dphi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    )
    return 2.0 * _EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(a)))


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


def _hotspot_event_time(row: dict[str, Any]) -> datetime | None:
    et = _parse_iso_utc(row.get("event_time"))
    if et is not None:
        return et
    acq_date = str(row.get("acq_date") or "").strip()
    acq_time = str(row.get("acq_time") or "0000").strip().zfill(4)
    if len(acq_date) == 10 and len(acq_time) == 4:
        try:
            return datetime.strptime(f"{acq_date} {acq_time}", "%Y-%m-%d %H%M").replace(
                tzinfo=UTC
            )
        except ValueError:
            return None
    return None


def build_persistent_flare_mask(
    history_hotspots: list[dict[str, Any]],
    *,
    reference_time_utc: datetime,
    lookback_days: int = 90,
    min_active_days: int = 5,
    t_k: datetime | None = None,
) -> dict[str, dict[str, float]]:
    """Build an H3 res-7 persistent gas-flare / industrial baseline mask.

    Strictly ignores hotspots with ``event_time >= reference_time_utc`` or
    ``ingested_at > t_k`` (when ``t_k`` is supplied) to prevent temporal leakage.
    Returns ``{h3_res7_hex: {"mean_frp": ..., "std_frp": ..., "active_days": ...}}``.
    """
    ref_utc = as_utc(reference_time_utc)
    win_start = ref_utc - timedelta(days=max(1, int(lookback_days)))
    tk_utc = as_utc(t_k) if t_k is not None else None

    cell_frps: dict[str, list[float]] = defaultdict(list)
    cell_days: dict[str, set[str]] = defaultdict(set)

    for hs in history_hotspots:
        et = _hotspot_event_time(hs)
        if et is None or et >= ref_utc or et < win_start:
            continue
        if tk_utc is not None:
            it = _parse_iso_utc(hs.get("ingested_at"))
            if it is not None and it > tk_utc:
                continue
        try:
            lat = float(hs["lat"])
            lon = float(hs["lon"])
            frp = float(hs["frp"])
        except (KeyError, TypeError, ValueError):
            continue
        cell = str(h3.latlng_to_cell(lat, lon, 7))
        cell_frps[cell].append(frp)
        cell_days[cell].add(et.date().isoformat())

    mask: dict[str, dict[str, float]] = {}
    for cell, frps in cell_frps.items():
        active_days = len(cell_days[cell])
        if active_days < min_active_days:
            continue
        mean_frp = sum(frps) / len(frps)
        if len(frps) >= 2:
            var = sum((x - mean_frp) ** 2 for x in frps) / (len(frps) - 1)
            std_frp = math.sqrt(max(0.0, var))
        else:
            std_frp = 0.0
        mask[cell] = {
            "mean_frp": round(mean_frp, 4),
            "std_frp": round(std_frp, 4),
            "active_days": float(active_days),
        }
    return mask


def _is_eonet_natural_match(
    lat: float,
    lon: float,
    event_time: datetime | None,
    eonet_events: list[dict[str, Any]],
    *,
    radius_km: float = 50.0,
    max_time_delta_hours: float = 96.0,
) -> bool:
    for ev in eonet_events:
        if not isinstance(ev, dict):
            continue
        cats = ev.get("categories") or []
        cat_text = " ".join(
            str(c.get("id") or c.get("title") or "") if isinstance(c, dict) else str(c)
            for c in cats
        ).lower()
        if not cat_text:
            cat_text = str(ev.get("category") or ev.get("title") or "").lower()
        if not any(tok in cat_text for tok in _NATURAL_EONET_TOKENS):
            continue

        # Support both raw NASA EONET geometry list and flat lat/lon dicts
        geoms = ev.get("geometry") or []
        matched_space = False
        matched_time = event_time is None

        if isinstance(geoms, list) and geoms:
            for g in geoms:
                if not isinstance(g, dict):
                    continue
                coords = g.get("coordinates")
                if isinstance(coords, list) and len(coords) >= 2:
                    g_lon, g_lat = float(coords[0]), float(coords[1])
                    if _haversine_km(lat, lon, g_lat, g_lon) <= radius_km:
                        matched_space = True
                        g_dt = _parse_iso_utc(g.get("date"))
                        if (
                            g_dt is None
                            or event_time is None
                            or abs((event_time - g_dt).total_seconds()) / 3600.0
                            <= max_time_delta_hours
                        ):
                            matched_time = True
        elif ev.get("lat") is not None and ev.get("lon") is not None:
            g_lat, g_lon = float(ev["lat"]), float(ev["lon"])
            if _haversine_km(lat, lon, g_lat, g_lon) <= radius_km:
                matched_space = True
                g_dt = _parse_iso_utc(ev.get("event_time") or ev.get("date"))
                if (
                    g_dt is None
                    or event_time is None
                    or abs((event_time - g_dt).total_seconds()) / 3600.0
                    <= max_time_delta_hours
                ):
                    matched_time = True

        if matched_space and matched_time:
            return True
    return False


def _is_fire_weather_scrubbed(
    lat: float,
    lon: float,
    weather_obs: list[dict[str, Any]] | dict[str, Any] | None,
    *,
    radius_km: float = 100.0,
) -> bool:
    """Return True if lightning or extreme fire weather explains natural ignition."""
    if not weather_obs:
        return False
    obs_list = [weather_obs] if isinstance(weather_obs, dict) else list(weather_obs)
    for w in obs_list:
        if not isinstance(w, dict):
            continue
        if w.get("lat") is not None and w.get("lon") is not None:
            dist = _haversine_km(lat, lon, float(w["lat"]), float(w["lon"]))
            if dist > float(w.get("radius_km") or radius_km):
                continue
        lightning = bool(w.get("lightning_present") or float(w.get("lightning_count") or 0) > 0)
        fwi = w.get("fire_weather_index")
        if fwi is None:
            fwi = w.get("fwi")
        temp_c = float(w["temp_c"]) if w.get("temp_c") is not None else None
        rh = float(w["humidity_pct"]) if w.get("humidity_pct") is not None else None
        wind = float(w["wind_speed_ms"]) if w.get("wind_speed_ms") is not None else None
        extreme_fwi = fwi is not None and float(fwi) >= 30.0
        hot_dry_windy = (
            temp_c is not None
            and rh is not None
            and wind is not None
            and temp_c >= 32.0
            and rh <= 25.0
            and wind >= 7.0
        )
        if lightning or extreme_fwi or hot_dry_windy:
            return True
    return False


def score_thermal_anomalies(
    current_hotspots: list[dict[str, Any]],
    flare_mask: dict[str, dict[str, float]],
    *,
    eonet_events: list[dict[str, Any]] | None = None,
    weather_obs: list[dict[str, Any]] | dict[str, Any] | None = None,
    min_frp: float = 15.0,
    z_thresh: float = 2.5,
    t_k: datetime | None = None,
) -> dict[str, Any]:
    """Score thermal anomalies above H3 res-7 flare baselines with natural-hazard scrubbing.

    - Steady flares matching their historical H3 baseline yield ``frp_excess_z`` near 0.
    - High-confidence ignitions in previously cold H3 cells populate ``novel_hotspot_h3``.
    - Hotspots explained by EONET wildfires/volcanoes or fire-weather/lightning receive
      ``0`` false-positive votes and increment ``scrubbed_natural_count``.
    """
    tk_utc = as_utc(t_k) if t_k is not None else None
    eonet_list = list(eonet_events or [])

    anomalies: list[dict[str, Any]] = []
    scrubbed: list[dict[str, Any]] = []
    novel_cells: set[str] = set()
    suppressed_flare_count = 0
    max_excess_z = 0.0
    evaluated_count = 0

    for hs in current_hotspots:
        if tk_utc is not None:
            it = _parse_iso_utc(hs.get("ingested_at"))
            if it is not None and it > tk_utc:
                continue
        try:
            lat = float(hs["lat"])
            lon = float(hs["lon"])
            frp = float(hs["frp"])
        except (KeyError, TypeError, ValueError):
            continue
        if frp < min_frp:
            continue
        evaluated_count += 1
        et = _hotspot_event_time(hs)
        conf = str(hs.get("confidence") or "").strip().lower()
        cell = str(h3.latlng_to_cell(lat, lon, 7))

        baseline = flare_mask.get(cell)
        if baseline is not None:
            b_mean = float(baseline["mean_frp"])
            b_std = max(5.0, float(baseline["std_frp"]), 0.15 * b_mean)
            frp_excess_z = (frp - b_mean) / b_std
            is_novel = False
        else:
            # Cold H3 cell: excess above nominal ignition floor
            frp_excess_z = (frp - min_frp) / max(10.0, min_frp * 0.5)
            is_novel = conf in ("h", "high", "n", "nominal", "") and frp >= min_frp

        eonet_hit = _is_eonet_natural_match(lat, lon, et, eonet_list)
        weather_hit = _is_fire_weather_scrubbed(lat, lon, weather_obs)
        if eonet_hit or weather_hit:
            scrubbed.append(
                {
                    "h3_res7": cell,
                    "lat": lat,
                    "lon": lon,
                    "frp": round(frp, 2),
                    "frp_excess_z": round(frp_excess_z, 3),
                    "scrub_reason": (
                        "EONET_NATURAL_HAZARD" if eonet_hit else "FIRE_WEATHER_LIGHTNING"
                    ),
                }
            )
            continue

        if baseline is not None and frp_excess_z < z_thresh:
            suppressed_flare_count += 1
            continue

        if is_novel and frp_excess_z >= 0.0:
            novel_cells.add(cell)

        is_anomalous = frp_excess_z >= z_thresh or (is_novel and frp >= min_frp * 1.5)
        if is_anomalous or (is_novel and frp >= min_frp):
            max_excess_z = max(max_excess_z, frp_excess_z)
            anomalies.append(
                {
                    "h3_res7": cell,
                    "lat": lat,
                    "lon": lon,
                    "frp": round(frp, 2),
                    "frp_excess_z": round(frp_excess_z, 3),
                    "is_novel_cell": is_novel,
                    "is_flare_excess": baseline is not None and frp_excess_z >= z_thresh,
                    "event_time": et.isoformat() if et else None,
                    "confidence": conf,
                }
            )

    votes = 1 if anomalies else 0
    return {
        "status": "OK",
        "evaluated_count": evaluated_count,
        "anomaly_count": len(anomalies),
        "votes": votes,
        "max_frp_excess_z": round(max_excess_z, 3),
        "novel_hotspot_h3": sorted(novel_cells),
        "suppressed_flare_count": suppressed_flare_count,
        "scrubbed_natural_count": len(scrubbed),
        "anomalies": anomalies,
        "scrubbed_hotspots": scrubbed,
    }


def fetch_and_couple_s5p_no2(
    aoi_id: str,
    bbox: list[float] | tuple[float, float, float, float],
    *,
    target_time_utc: datetime,
    days_back: int = 30,
    wind_speed_ms: float | None = None,
) -> dict[str, Any]:
    """Fetch Sentinel-5P NO2 statistics via CDSE OAuth and compute wind-adjusted z-score.

    Distinguishes kinetic fires / emissions surges (``NO2 up > +2.5 sigma``) from
    industrial or grid shutdowns (``NO2 down < -2.5 sigma``).
    """
    load_dotenv_if_present()
    target_utc = as_utc(target_time_utc)
    start_utc = target_utc - timedelta(days=max(7, int(days_back)))

    auth_status, token = get_cdse_access_token()
    if auth_status != "OK" or not token:
        return {
            "status": auth_status,
            "aoi_id": aoi_id,
            "no2_z_score": None,
            "raw_no2_z_score": None,
            "wind_speed_ms": wind_speed_ms,
            "coupling_regime": "UNAVAILABLE",
            "observations": 0,
        }

    st, rows = fetch_s5p_no2_stats(
        aoi_id,
        bbox,
        access_token=token,
        start_utc=start_utc,
        end_utc=target_utc,
    )
    if st != "OK":
        return {
            "status": st,
            "aoi_id": aoi_id,
            "no2_z_score": None,
            "raw_no2_z_score": None,
            "wind_speed_ms": wind_speed_ms,
            "coupling_regime": "UNAVAILABLE",
            "observations": 0,
        }

    parsed: list[tuple[datetime, float]] = []
    for r in rows:
        dt = _parse_iso_utc(r.get("event_time"))
        val = r.get("no2_mean")
        if dt is None or val is None or dt > target_utc:
            continue
        parsed.append((dt, float(val)))
    parsed.sort(key=lambda x: x[0])

    if len(parsed) < 4:
        return {
            "status": "INSUFFICIENT_HISTORY",
            "aoi_id": aoi_id,
            "no2_z_score": None,
            "raw_no2_z_score": None,
            "wind_speed_ms": wind_speed_ms,
            "coupling_regime": "INSUFFICIENT_HISTORY",
            "observations": len(parsed),
        }

    baseline_vals = [v for _, v in parsed[:-1]]
    latest_dt, latest_val = parsed[-1]
    b_mean = sum(baseline_vals) / len(baseline_vals)
    b_var = sum((x - b_mean) ** 2 for x in baseline_vals) / max(1, len(baseline_vals) - 1)
    b_std = max(1e-6, math.sqrt(max(0.0, b_var)))

    raw_z = (latest_val - b_mean) / b_std
    # Ventilation adjustment: higher wind disperses NO2 -> adjust observed column upward
    vent_factor = (
        max(0.4, min(2.5, float(wind_speed_ms) / 4.0))
        if wind_speed_ms is not None and wind_speed_ms >= 0.0
        else 1.0
    )
    adj_latest = latest_val * vent_factor
    adj_z = (adj_latest - b_mean) / b_std

    if adj_z < -2.5:
        regime = "INDUSTRIAL_GRID_SHUTDOWN"
    elif adj_z > 2.5:
        regime = "PLUME_FIRE_EMISSIONS"
    else:
        regime = "BASELINE_NORMAL"

    return {
        "status": "OK",
        "aoi_id": aoi_id,
        "latest_observation_utc": latest_dt.isoformat(),
        "observations": len(parsed),
        "baseline_no2_mean": round(b_mean, 8),
        "baseline_no2_std": round(b_std, 8),
        "latest_no2_mean": round(latest_val, 8),
        "wind_speed_ms": wind_speed_ms,
        "ventilation_factor": round(vent_factor, 4),
        "raw_no2_z_score": round(raw_z, 3),
        "no2_z_score": round(adj_z, 3),
        "coupling_regime": regime,
    }


def _load_aoi_bbox(aoi_id: str) -> list[float] | None:
    if not AOIS_CONFIG_PATH.exists():
        return None
    raw = yaml.safe_load(AOIS_CONFIG_PATH.read_text(encoding="utf-8")) or {}
    for aoi in raw.get("aois") or []:
        if str(aoi.get("aoi_id")) == aoi_id and len(aoi.get("bbox") or []) == 4:
            return [float(x) for x in aoi["bbox"]]
    return None


def run_live_thermal_probe(aoi_id: str = "hormuz_gulf") -> dict[str, Any]:
    """Run a sanitized live thermal + EONET + S5P NO2 probe on an active AOI."""
    load_dotenv_if_present()
    bbox = _load_aoi_bbox(aoi_id) or [54.0, 24.8, 58.2, 27.6]
    now_utc = datetime.now(UTC)

    firms_configured = has_firms_key()
    firms_status, hotspots = fetch_firms_area_csv(
        bbox, source="VIIRS_NOAA20_NRT", day_range=5, min_frp=15.0, timeout_s=20.0
    )

    # Fetch NASA EONET open wildfire/volcano events for automatic natural scrubbing
    eonet_status = "NO_DATA"
    eonet_events: list[dict[str, Any]] = []
    try:
        r_eo = httpx.get(
            EONET_EVENTS_URL,
            params={"status": "open", "days": 14, "category": "wildfires,volcanoes"},
            headers={"User-Agent": USER_AGENT},
            timeout=12.0,
        )
        r_eo.raise_for_status()
        eonet_events = list((r_eo.json() or {}).get("events") or [])
        eonet_status = "OK"
    except Exception as exc:
        eonet_status = f"DEGRADED:{type(exc).__name__}"

    # Split 5d hotspots into earlier baseline (older than 48h) and recent (last 48h)
    split_utc = now_utc - timedelta(hours=48)
    hist_hs = [
        h for h in hotspots if (_hotspot_event_time(h) or now_utc) < split_utc
    ]
    curr_hs = [
        h for h in hotspots if (_hotspot_event_time(h) or now_utc) >= split_utc
    ]
    flare_mask = build_persistent_flare_mask(
        hist_hs, reference_time_utc=split_utc, lookback_days=90, min_active_days=2
    )
    anomaly_summary = score_thermal_anomalies(
        curr_hs,
        flare_mask,
        eonet_events=eonet_events,
        min_frp=15.0,
        z_thresh=2.5,
        t_k=now_utc,
    )

    # Optional quick Open-Meteo wind speed for S5P coupling
    mid_lat = (bbox[1] + bbox[3]) / 2.0
    mid_lon = (bbox[0] + bbox[2]) / 2.0
    wind_ms: float | None = None
    try:
        r_w = httpx.get(
            OPEN_METEO_URL,
            params={
                "latitude": round(mid_lat, 3),
                "longitude": round(mid_lon, 3),
                "current": "wind_speed_10m",
                "wind_speed_unit": "ms",
            },
            headers={"User-Agent": USER_AGENT},
            timeout=8.0,
        )
        r_w.raise_for_status()
        ws = ((r_w.json() or {}).get("current") or {}).get("wind_speed_10m")
        if ws is not None:
            wind_ms = float(ws)
    except Exception:
        wind_ms = None

    s5p = fetch_and_couple_s5p_no2(
        aoi_id,
        bbox,
        target_time_utc=now_utc,
        days_back=21,
        wind_speed_ms=wind_ms,
    )

    return {
        "aoi_id": aoi_id,
        "bbox": bbox,
        "probed_at_utc": now_utc.isoformat(),
        "firms_key_configured": firms_configured,
        "firms_status": firms_status,
        "firms_uri_sanitized": _sanitize_thermal_uri(
            f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/[REDACTED]/"
            f"VIIRS_NOAA20_NRT/{bbox[0]},{bbox[1]},{bbox[2]},{bbox[3]}/5"
        ),
        "total_hotspots_5d": len(hotspots),
        "history_hotspots": len(hist_hs),
        "current_hotspots_48h": len(curr_hs),
        "flare_mask_cells": len(flare_mask),
        "eonet_status": eonet_status,
        "eonet_open_events": len(eonet_events),
        "anomaly_summary": {
            "evaluated_count": anomaly_summary["evaluated_count"],
            "anomaly_count": anomaly_summary["anomaly_count"],
            "votes": anomaly_summary["votes"],
            "max_frp_excess_z": anomaly_summary["max_frp_excess_z"],
            "novel_hotspot_h3_count": len(anomaly_summary["novel_hotspot_h3"]),
            "suppressed_flare_count": anomaly_summary["suppressed_flare_count"],
            "scrubbed_natural_count": anomaly_summary["scrubbed_natural_count"],
        },
        "s5p_no2_coupling": s5p,
        "env_flags": {
            "has_cdse_oauth": bool(
                os.environ.get("CDSE_CLIENT_ID", "").strip()
                and os.environ.get("CDSE_CLIENT_SECRET", "").strip()
            ),
        },
    }
