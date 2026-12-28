"""SAR_OPTICAL optional connector: Copernicus CDSE Sentinel-1 GRD STAC metadata hook."""

from __future__ import annotations

import os
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from pipeline.signals.connectors._common import (
    SIGNAL_CACHE_DIR,
    USER_AGENT,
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

CDSE_STAC_SEARCH_URL = "https://catalogue.dataspace.copernicus.eu/stac/search"


def has_cdse_oauth() -> bool:
    """Return True when both CDSE OAuth environment credentials are configured."""
    return bool(
        os.environ.get("CDSE_CLIENT_ID", "").strip()
        and os.environ.get("CDSE_CLIENT_SECRET", "").strip()
    )


def query_cdse_sentinel1_scenes(
    bbox: list[float],
    t_start: datetime,
    t_end: datetime,
    *,
    rhetoric_score: float,
    min_rhetoric: float = 0.45,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    limit: int = 5,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Lightweight CDSE Sentinel-1 GRD STAC metadata hook (gated by rhetoric_score)."""
    auth_status = "CDSE_OAUTH_READY" if has_cdse_oauth() else "CDSE_AUTH_MISSING"

    if rhetoric_score < min_rhetoric:
        return {
            "status": "SKIPPED_LOW_RHETORIC",
            "auth_status": auth_status,
            "scenes_count": 0,
            "scenes": [],
        }
    if len(bbox) != 4:
        return {
            "status": "NO_BBOX",
            "auth_status": auth_status,
            "scenes_count": 0,
            "scenes": [],
        }

    dt_str = (
        f"{t_start.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}/"
        f"{t_end.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}"
    )
    key = f"cdse:{bbox}:{dt_str}"
    cpath = cache_dir / f"cdse_{slug_hash(key)}.json"
    cached = cache_read(cpath, max_age_s=0.0)
    if cached:
        cached["auth_status"] = auth_status
        return cached
    if cb_is_open("cdse_stac"):
        return {
            "status": "CIRCUIT_OPEN",
            "auth_status": auth_status,
            "scenes_count": 0,
            "scenes": [],
        }

    try:
        resp = httpx.post(
            CDSE_STAC_SEARCH_URL,
            json={
                "collections": ["sentinel-1-grd"],
                "bbox": bbox,
                "datetime": dt_str,
                "limit": limit,
            },
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        feats = (resp.json() or {}).get("features") or []
        scenes = [
            {
                "id": str(f.get("id") or ""),
                "datetime": str((f.get("properties") or {}).get("datetime") or ""),
                "platform": str((f.get("properties") or {}).get("platform") or ""),
            }
            for f in feats[:limit]
        ]
        payload: dict[str, Any] = {
            "status": "OK",
            "auth_status": auth_status,
            "fetched_at": datetime.now(UTC).isoformat(),
            "scenes_count": len(scenes),
            "scenes": scenes,
        }
        cb_record_ok("cdse_stac")
        cache_write(cpath, payload)
        return payload
    except Exception as exc:
        cb_record_fail("cdse_stac")
        return {
            "status": f"ERROR:{type(exc).__name__}",
            "auth_status": auth_status,
            "scenes_count": 0,
            "scenes": [],
        }


def build_cdse_status_reading(*, missing_reason: str | None = None) -> SignalReading:
    """Return an honest optional status reading for `cdse_sentinel1` without failing core."""
    ready = has_cdse_oauth()
    return SignalReading(
        connector_id="cdse_sentinel1",
        domain=DomainId.SAR_OPTICAL,
        sub_signal="sentinel1_grd_stac",
        cadence=Cadence.SLOW_DAYS,
        role=SignalRole.CORROBORATOR,
        baseline_days=0.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=0.0,
        direction=Direction.NEUTRAL,
        status=ConnectorStatus.LIVE if ready else ConnectorStatus.AUTH_MISSING,
        is_optional=True,
        missing_reason=None
        if ready
        else (missing_reason or "CDSE_CLIENT_ID / CDSE_CLIENT_SECRET not configured"),
    )
