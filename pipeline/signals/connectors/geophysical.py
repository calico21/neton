"""GEOPHYSICAL domain connector: USGS & EMSC FDSN shallow seismic / blast screening."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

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

USGS_FDSN_URL = "https://earthquake.usgs.gov/fdsnws/event/1/query"
EMSC_FDSN_URL = "https://www.seismicportal.eu/fdsnws/event/1/query"

_BLAST_TYPE_TOKENS = ("explosion", "quarry", "mining", "chemical", "sonic boom", "collapse")


def classify_seismic_event(ev: dict[str, Any]) -> dict[str, Any]:
    """Screen a seismic event to separate natural deep tectonics from shallow/blast anomalies."""
    ev_type = str(ev.get("event_type") or "earthquake").strip().lower()
    depth_raw = ev.get("depth_km")
    depth_km = float(depth_raw) if depth_raw is not None else None
    mag_raw = ev.get("mag")
    mag = float(mag_raw) if mag_raw is not None else 0.0

    is_labeled_blast = any(tok in ev_type for tok in _BLAST_TYPE_TOKENS)
    is_shallow = depth_km is not None and depth_km <= 5.0
    is_very_shallow = depth_km is not None and depth_km <= 2.5

    if is_labeled_blast:
        cls = "LABELED_BLAST"
        score = clamp_score(min(0.95, 0.72 + 0.06 * max(0.0, mag)))
    elif is_very_shallow and mag >= 2.0:
        cls = "SHALLOW_ANOMALY"
        score = clamp_score(min(0.85, 0.50 + 0.08 * (mag - 1.5)))
    elif is_shallow and mag >= 2.5:
        cls = "SHALLOW_CANDIDATE"
        score = clamp_score(min(0.70, 0.35 + 0.06 * (mag - 2.0)))
    else:
        cls = "TECTONIC_NATURAL"
        score = 0.0

    return {
        "classification": cls,
        "is_anomaly": cls != "TECTONIC_NATURAL",
        "anomaly_score": score,
        "depth_km": depth_km,
        "mag": mag,
        "event_type": ev_type,
    }


def fetch_seismic_events(
    bbox: list[float],
    *,
    start_utc: datetime,
    end_utc: datetime,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    min_mag: float = 1.5,
    timeout_s: float = 10.0,
) -> list[dict[str, Any]]:
    """Fetch USGS FDSN seismic events inside `bbox` and `[start_utc, end_utc]`."""
    if len(bbox) != 4:
        return []
    s_u = as_utc(start_utc)
    e_u = as_utc(end_utc)
    key = f"usgs:{[round(x, 2) for x in bbox]}:{s_u.date()}:{e_u.date()}:{min_mag}"
    cpath = cache_dir / f"usgs_{slug_hash(key)}.json"
    cached = cache_read(cpath, max_age_s=0.0)
    if cached and isinstance(cached.get("events"), list):
        return list(cached["events"])
    if not allow_network or cb_is_open("usgs_fdsn"):
        return []

    try:
        resp = httpx.get(
            USGS_FDSN_URL,
            params={
                "format": "geojson",
                "starttime": s_u.strftime("%Y-%m-%dT%H:%M:%S"),
                "endtime": e_u.strftime("%Y-%m-%dT%H:%M:%S"),
                "minlatitude": bbox[1],
                "maxlatitude": bbox[3],
                "minlongitude": bbox[0],
                "maxlongitude": bbox[2],
                "minmagnitude": min_mag,
                "limit": 200,
            },
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        feats = (resp.json() or {}).get("features") or []
        events: list[dict[str, Any]] = []
        for ft in feats:
            if not isinstance(ft, dict):
                continue
            props = ft.get("properties") or {}
            geom = ft.get("geometry") or {}
            coords = geom.get("coordinates") or []
            t_ms = props.get("time")
            ev_dt = (
                datetime.fromtimestamp(float(t_ms) / 1000.0, tz=UTC).isoformat()
                if t_ms is not None
                else None
            )
            events.append(
                {
                    "id": f"usgs:{ft.get('id')}",
                    "event_time": ev_dt,
                    "mag": props.get("mag"),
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
        cb_record_ok("usgs_fdsn")
        cache_write(cpath, {"fetched_at": datetime.now(UTC).isoformat(), "events": events})
        return events
    except Exception:
        cb_record_fail("usgs_fdsn")
        return []


def evaluate_geophysical_readings(
    events: list[dict[str, Any]],
    *,
    t_v: datetime,
    t_k: datetime,
    window_hours: int = 48,
) -> tuple[list[SignalReading], dict[str, Any]]:
    """Screen seismic events strictly <= `(t_v, t_k)` and emit `GEOPHYSICAL` readings."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    win_start = tv - timedelta(hours=window_hours)

    anomalies: list[dict[str, Any]] = []
    natural_count = 0
    for ev in events:
        raw_t = ev.get("event_time")
        if not raw_t:
            continue
        dt_u = as_utc(datetime.fromisoformat(str(raw_t).replace("Z", "+00:00")))
        if dt_u > tv or dt_u < win_start:
            continue
        scr = classify_seismic_event(ev)
        if scr["is_anomaly"]:
            anomalies.append({**ev, **scr})
        else:
            natural_count += 1

    readings: list[SignalReading] = []
    if anomalies:
        top = max(anomalies, key=lambda a: float(a["anomaly_score"]))
        readings.append(
            SignalReading(
                connector_id="usgs_fdsn",
                domain=DomainId.GEOPHYSICAL,
                sub_signal="seismic_shallow_anomaly",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.PRIMARY_VOTE,
                value=float(top["mag"]),
                baseline_days=14.0,
                baseline_mode=BaselineMode.FLAT_14D,
                anomaly_score=float(top["anomaly_score"]),
                direction=Direction.ESCALATING,
                status=ConnectorStatus.LIVE,
                event_time=as_utc(
                    datetime.fromisoformat(str(top["event_time"]).replace("Z", "+00:00"))
                ),
                ingested_at=tk,
                evidence_ids=[str(a["id"]) for a in anomalies[:4]],
            )
        )

    return readings, {
        "anomaly_count": len(anomalies),
        "natural_tectonic_count": natural_count,
        "top_anomaly": anomalies[0] if anomalies else None,
    }
