"""ORBITAL domain connector: CelesTrak GP element-jump & overpass convergence."""

from __future__ import annotations

import os
from datetime import UTC, datetime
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

CELESTRAK_GP_JSON_URL = "https://celestrak.org/NORAD/elements/gp.php"


def has_spacetrack_creds() -> bool:
    """Return True when Space-Track historical GP credentials are configured."""
    return bool(
        os.environ.get("SPACE_TRACK_USER", "").strip()
        and os.environ.get("SPACE_TRACK_PASS", "").strip()
    )


def detect_orbital_element_jumps(
    prev_elements: list[dict[str, Any]],
    curr_elements: list[dict[str, Any]],
    *,
    min_mean_motion_delta: float = 0.015,
    min_inclination_delta: float = 0.08,
) -> list[dict[str, Any]]:
    """Flag satellites exhibiting sudden maneuver-scale jumps in mean motion or inclination."""
    prev_by_id = {int(e["norad_id"]): e for e in prev_elements if e.get("norad_id") is not None}
    jumps: list[dict[str, Any]] = []
    for cur in curr_elements:
        nid = cur.get("norad_id")
        if nid is None or int(nid) not in prev_by_id:
            continue
        prev = prev_by_id[int(nid)]
        d_mm = abs(float(cur.get("mean_motion") or 0.0) - float(prev.get("mean_motion") or 0.0))
        d_inc = abs(float(cur.get("inclination") or 0.0) - float(prev.get("inclination") or 0.0))
        if d_mm >= min_mean_motion_delta or d_inc >= min_inclination_delta:
            jumps.append(
                {
                    "norad_id": int(nid),
                    "name": str(cur.get("name") or nid),
                    "delta_mean_motion": round(d_mm, 5),
                    "delta_inclination": round(d_inc, 4),
                    "score": clamp_score(max(d_mm / 0.05, d_inc / 0.25)),
                }
            )
    return jumps


def fetch_celestrak_resource_snapshot(
    *,
    group: str = "resource",
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Fetch live CelesTrak GP JSON elements (polite 6h cache)."""
    cpath = cache_dir / f"celestrak_{group}.json"
    cached = cache_read(cpath, max_age_s=6 * 3600.0)
    if cached:
        return cached
    if not allow_network or cb_is_open("celestrak_gp"):
        return {"status": "CACHE_ONLY", "elements": [], "fetched_at": None}

    try:
        resp = httpx.get(
            CELESTRAK_GP_JSON_URL,
            params={"GROUP": group, "FORMAT": "json"},
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        raw = resp.json()
        elems = [
            {
                "norad_id": int(r["NORAD_CAT_ID"]),
                "name": str(r.get("OBJECT_NAME") or ""),
                "epoch": str(r.get("EPOCH") or ""),
                "mean_motion": float(r.get("MEAN_MOTION") or 0.0),
                "inclination": float(r.get("INCLINATION") or 0.0),
                "eccentricity": float(r.get("ECCENTRICITY") or 0.0),
            }
            for r in (raw if isinstance(raw, list) else [])[:400]
            if isinstance(r, dict) and r.get("NORAD_CAT_ID") is not None
        ]
        payload = {
            "status": "OK",
            "fetched_at": datetime.now(UTC).isoformat(),
            "elements_count": len(elems),
            "elements": elems,
        }
        cb_record_ok("celestrak_gp")
        cache_write(cpath, payload)
        return payload
    except Exception as exc:
        cb_record_fail("celestrak_gp")
        return {"status": f"ERROR:{type(exc).__name__}", "elements": [], "fetched_at": None}


def build_orbital_status_reading(
    *,
    jumps: list[dict[str, Any]] | None = None,
    t_v: datetime | None = None,
    t_k: datetime | None = None,
) -> SignalReading:
    """Emit `ORBITAL` corroborator reading (maneuver jumps if detected, else neutral)."""
    now = as_utc(t_v or datetime.now(UTC))
    tk = as_utc(t_k or now)
    active = jumps or []
    if active:
        top = max(active, key=lambda j: float(j["score"]))
        return SignalReading(
            connector_id="celestrak_gp",
            domain=DomainId.ORBITAL,
            sub_signal="ORBITAL_SHIFT",
            cadence=Cadence.SLOW_DAYS,
            role=SignalRole.CORROBORATOR,
            value=float(len(active)),
            baseline_days=0.0,
            baseline_mode=BaselineMode.FLAT_14D,
            anomaly_score=clamp_score(float(top["score"])),
            direction=Direction.ESCALATING,
            status=ConnectorStatus.LIVE,
            is_optional=True,
            event_time=now,
            ingested_at=tk,
            evidence_ids=[f"sat:{j['norad_id']}" for j in active[:4]],
        )
    return SignalReading(
        connector_id="celestrak_gp",
        domain=DomainId.ORBITAL,
        sub_signal="orbital_baseline",
        cadence=Cadence.SLOW_DAYS,
        role=SignalRole.CORROBORATOR,
        baseline_days=0.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=0.0,
        direction=Direction.NEUTRAL,
        status=ConnectorStatus.LIVE if has_spacetrack_creds() else ConnectorStatus.WARMUP,
        is_optional=True,
        event_time=now,
        ingested_at=tk,
        missing_reason=None if has_spacetrack_creds() else "SPACE_TRACK_HIST_AUTH_MISSING",
    )
