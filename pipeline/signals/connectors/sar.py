"""SAR_OPTICAL optional connector: Copernicus CDSE Sentinel-1 GRD (STAC -> Statistical API).

Uses ONLY Sentinel Hub's `Catalogue API` (STAC) and `Statistical API` (compact JSON
backscatter stats — zero OData `.SAFE` downloads, zero full raster tiles).
Never prints, logs, or persists OAuth tokens or secrets. Isolates `AUTH_MISSING`,
`AUTH_INVALID`, and `429` (`DEGRADED`) cleanly from core health.
"""

from __future__ import annotations

import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from pipeline.signals.baseline import clamp_score, compute_mean_std, compute_z_score
from pipeline.signals.connectors._common import (
    BACKFILL_MODE_WARMUP,
    DEFAULT_WARMUP_DIR,
    SIGNAL_CACHE_DIR,
    USER_AGENT,
    as_utc,
    cache_read,
    cache_write,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
    slug_hash,
    write_warmup_parquet,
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

CDSE_TOKEN_URL = (
    "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
)
CDSE_STAC_SEARCH_URL = "https://catalogue.dataspace.copernicus.eu/stac/search"
CDSE_STATISTICS_URL = "https://sh.dataspace.copernicus.eu/api/v1/statistics"

# In-memory OAuth token cache: (access_token, expires_at_mono)
_TOKEN_CACHE: tuple[str, float] | None = None

_S1_DB_EVALSCRIPT = """//VERSION=3
function setup() {
  return {
    input: [{ bands: ["VV", "VH", "dataMask"] }],
    output: [
      { id: "data", bands: 2, sampleType: "FLOAT32" },
      { id: "dataMask", bands: 1 }
    ]
  };
}
function evaluatePixel(s) {
  let vv = s.VV > 0 ? 10 * Math.log10(s.VV) : -30;
  let vh = s.VH > 0 ? 10 * Math.log10(s.VH) : -30;
  return { data: [vv, vh], dataMask: [s.dataMask] };
}"""


def has_cdse_oauth() -> bool:
    """Return True when both CDSE OAuth environment credentials are configured."""
    return bool(
        os.environ.get("CDSE_CLIENT_ID", "").strip()
        and os.environ.get("CDSE_CLIENT_SECRET", "").strip()
    )


def clear_cdse_token_cache() -> None:
    """Clear in-memory OAuth2 token cache (useful for tests or credential rotation)."""
    global _TOKEN_CACHE
    _TOKEN_CACHE = None


def get_cdse_access_token(
    *,
    timeout_s: float = 15.0,
    force_refresh: bool = False,
) -> tuple[str, str | None]:
    """Obtain and cache a short-lived OAuth2 `client_credentials` token (in memory only).

    Returns `(status, token_or_none)` where status is `OK`, `AUTH_MISSING`,
    `AUTH_INVALID`, `DEGRADED`, or `CIRCUIT_OPEN`.
    """
    global _TOKEN_CACHE
    if not has_cdse_oauth():
        return "AUTH_MISSING", None
    if not force_refresh and _TOKEN_CACHE is not None:
        tok, exp_mono = _TOKEN_CACHE
        if time.monotonic() < exp_mono - 60.0:
            return "OK", tok
    if cb_is_open("cdse_oauth"):
        return "CIRCUIT_OPEN", None

    cid = os.environ.get("CDSE_CLIENT_ID", "").strip()
    csec = os.environ.get("CDSE_CLIENT_SECRET", "").strip()
    try:
        resp = httpx.post(
            CDSE_TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "client_id": cid,
                "client_secret": csec,
            },
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        if resp.status_code in (400, 401, 403):
            cb_record_fail("cdse_oauth")
            return "AUTH_INVALID", None
        if resp.status_code == 429:
            cb_record_fail("cdse_oauth", cooldown_s=600.0)
            return "DEGRADED", None
        resp.raise_for_status()
        body = resp.json() or {}
        tok = str(body.get("access_token") or "")
        expires_in = float(body.get("expires_in") or 1800.0)
        if not tok:
            cb_record_fail("cdse_oauth")
            return "AUTH_INVALID", None
        _TOKEN_CACHE = (tok, time.monotonic() + max(120.0, expires_in))
        cb_record_ok("cdse_oauth")
        return "OK", tok
    except Exception:
        cb_record_fail("cdse_oauth")
        return "DEGRADED", None


def query_cdse_sentinel1_scenes(
    bbox: list[float],
    t_start: datetime,
    t_end: datetime,
    *,
    rhetoric_score: float,
    min_rhetoric: float = 0.45,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    limit: int = 20,
    timeout_s: float = 15.0,
) -> dict[str, Any]:
    """Stage 1: CDSE Sentinel-1 GRD STAC metadata hook (extracts orbit geometry)."""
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
    key = f"cdse_s1_stac:{bbox}:{dt_str}:{limit}"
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
        if resp.status_code == 429:
            cb_record_fail("cdse_stac", cooldown_s=600.0)
            return {
                "status": "DEGRADED",
                "auth_status": auth_status,
                "scenes_count": 0,
                "scenes": [],
            }
        resp.raise_for_status()
        feats = (resp.json() or {}).get("features") or []
        scenes: list[dict[str, Any]] = []
        for f in feats[:limit]:
            props = f.get("properties") or {}
            scenes.append(
                {
                    "scene_id": str(f.get("id") or ""),
                    "id": str(f.get("id") or ""),
                    "datetime": str(props.get("datetime") or ""),
                    "platform": str(props.get("platform") or ""),
                    "orbit_state": str(props.get("sat:orbit_state") or "unknown").lower(),
                    "relative_orbit": props.get("sat:relative_orbit"),
                }
            )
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


def parse_cdse_statistics_response(
    payload: dict[str, Any],
    *,
    aoi_id: str,
    fetched_at: str,
    scene_orbit_index: dict[str, tuple[str, int | None]] | None = None,
    backfill_mode: str = BACKFILL_MODE_WARMUP,
) -> list[dict[str, Any]]:
    """Parse Sentinel Hub Statistical API JSON into compact tabular VV/VH dB records."""
    rows: list[dict[str, Any]] = []
    for item in payload.get("data") or []:
        interval = item.get("interval") or {}
        dt_from = str(interval.get("from") or "")
        date_key = dt_from[:10]
        bands = ((item.get("outputs") or {}).get("data") or {}).get("bands") or {}
        vv_stats = (bands.get("B0") or {}).get("stats") or {}
        vh_stats = (bands.get("B1") or {}).get("stats") or {}
        sample_cnt = int(vv_stats.get("sampleCount") or 0)
        no_data = int(vv_stats.get("noDataCount") or 0)
        if sample_cnt <= no_data or vv_stats.get("mean") is None:
            continue
        orbit_state, rel_orbit = (
            scene_orbit_index.get(date_key, ("unknown", None))
            if scene_orbit_index
            else ("unknown", None)
        )
        vv_pct = vv_stats.get("percentiles") or {}
        vh_pct = vh_stats.get("percentiles") or {}
        rows.append(
            {
                "aoi_id": aoi_id,
                "event_time": dt_from,
                "ingested_at": fetched_at,
                "orbit_state": orbit_state,
                "relative_orbit": int(rel_orbit) if rel_orbit is not None else -1,
                "vv_mean_db": round(float(vv_stats["mean"]), 3),
                "vv_std_db": round(float(vv_stats.get("stDev") or 0.0), 3),
                "vv_p50_db": round(float(vv_pct.get("50.0", vv_stats["mean"])), 3),
                "vv_p90_db": round(float(vv_pct.get("90.0", vv_stats["mean"])), 3),
                "vh_mean_db": round(float(vh_stats.get("mean") or -30.0), 3),
                "vh_p50_db": round(float(vh_pct.get("50.0", vh_stats.get("mean") or -30.0)), 3),
                "valid_pixels": max(0, sample_cnt - no_data),
                "backfill_mode": backfill_mode,
            }
        )
    return rows


def fetch_cdse_s1_statistics(
    aoi_id: str,
    bbox: list[float],
    t_start: datetime,
    t_end: datetime,
    *,
    access_token: str,
    scenes: list[dict[str, Any]] | None = None,
    timeout_s: float = 25.0,
    backfill_mode: str = BACKFILL_MODE_WARMUP,
) -> tuple[str, list[dict[str, Any]]]:
    """Stage 2: Request compact VV/VH dB stats via Sentinel Hub Statistical API (0 rasters)."""
    if not access_token:
        return "AUTH_MISSING", []
    if len(bbox) != 4:
        return "INVALID_BBOX", []
    if cb_is_open("cdse_stat"):
        return "CIRCUIT_OPEN", []

    s_u = as_utc(t_start)
    e_u = as_utc(t_end)
    orbit_idx: dict[str, tuple[str, int | None]] = {}
    for sc in scenes or []:
        dk = str(sc.get("datetime") or "")[:10]
        if dk:
            ro = sc.get("relative_orbit")
            orbit_idx[dk] = (
                str(sc.get("orbit_state") or "unknown").lower(),
                int(ro) if isinstance(ro, (int, float)) else None,
            )

    body = {
        "input": {
            "bounds": {
                "bbox": [float(x) for x in bbox],
                "properties": {"crs": "http://www.opengis.net/def/crs/OGC/1.3/CRS84"},
            },
            "data": [
                {
                    "type": "sentinel-1-grd",
                    "dataFilter": {"acquisitionMode": "IW", "polarization": "DV"},
                }
            ],
        },
        "aggregation": {
            "timeRange": {
                "from": s_u.strftime("%Y-%m-%dT00:00:00Z"),
                "to": e_u.strftime("%Y-%m-%dT23:59:59Z"),
            },
            "aggregationInterval": {"of": "P1D"},
            "resx": 0.005,
            "resy": 0.005,
            "evalscript": _S1_DB_EVALSCRIPT,
        },
        "calculations": {
            "default": {"statistics": {"default": {"percentiles": {"k": [50, 90]}}}}
        },
    }
    fetched_at = datetime.now(UTC).isoformat()
    try:
        resp = httpx.post(
            CDSE_STATISTICS_URL,
            json=body,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout=timeout_s,
        )
        if resp.status_code in (401, 403):
            cb_record_fail("cdse_stat")
            return "AUTH_INVALID", []
        if resp.status_code == 429:
            cb_record_fail("cdse_stat", cooldown_s=600.0)
            return "DEGRADED", []
        resp.raise_for_status()
        rows = parse_cdse_statistics_response(
            resp.json() or {},
            aoi_id=aoi_id,
            fetched_at=fetched_at,
            scene_orbit_index=orbit_idx,
            backfill_mode=backfill_mode,
        )
        cb_record_ok("cdse_stat")
        return "OK", rows
    except Exception:
        cb_record_fail("cdse_stat")
        return "DEGRADED", []


def score_sar_matched_orbit_anomaly(
    target_obs: dict[str, Any],
    history_obs: list[dict[str, Any]],
    *,
    t_v: datetime,
    t_k: datetime,
    min_passes: int = 3,
    min_db_shift: float = 1.5,
) -> dict[str, Any]:
    """Compare SAR backscatter ONLY against identical `(orbit_state, relative_orbit)`.

    Never mixes ascending vs. descending passes, and enforces strict bitemporal gating
    (`event_time <= t_v AND ingested_at <= t_k`). Stays in `WARMUP` until `>= min_passes`.
    """
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    tgt_state = str(target_obs.get("orbit_state") or "unknown").lower()
    raw_rel = target_obs.get("relative_orbit")
    tgt_rel = int(raw_rel) if raw_rel is not None else -1
    if tgt_state == "unknown" or tgt_rel < 0:
        return {
            "status": "WARMUP",
            "anomaly": False,
            "anomaly_score": 0.0,
            "matched_passes": 0,
            "reason": "MISSING_ORBIT_GEOMETRY",
        }

    matched_vv: list[float] = []
    for h in history_obs:
        if str(h.get("orbit_state") or "").lower() != tgt_state:
            continue
        h_rel_raw = h.get("relative_orbit")
        h_rel = int(h_rel_raw) if h_rel_raw is not None else -1
        if h_rel != tgt_rel:
            continue
        try:
            et = as_utc(datetime.fromisoformat(str(h["event_time"]).replace("Z", "+00:00")))
            it = as_utc(datetime.fromisoformat(str(h["ingested_at"]).replace("Z", "+00:00")))
        except (KeyError, ValueError):
            continue
        if et >= tv or it > tk:
            continue
        vv = h.get("vv_mean_db")
        if vv is not None:
            matched_vv.append(float(vv))

    if len(matched_vv) < min_passes:
        return {
            "status": "WARMUP",
            "anomaly": False,
            "anomaly_score": 0.0,
            "matched_passes": len(matched_vv),
            "orbit_key": f"{tgt_state}:{tgt_rel}",
            "reason": "INSUFFICIENT_MATCHED_ORBIT_PASSES",
        }

    mean_db, std_db = compute_mean_std(matched_vv, min_std=0.5)
    cur_vv = float(target_obs.get("vv_mean_db") or mean_db)
    delta_db = round(cur_vv - mean_db, 3)
    z = compute_z_score(cur_vv, mean_db, std_db, min_std=0.5)
    is_anom = abs(delta_db) >= min_db_shift and abs(z) >= 2.5
    score = clamp_score(max(abs(z) / 5.0, abs(delta_db) / 4.0)) if is_anom else 0.0
    return {
        "status": "LIVE",
        "anomaly": is_anom,
        "anomaly_score": score,
        "delta_db": delta_db,
        "z_score": z,
        "baseline_mean_db": mean_db,
        "matched_passes": len(matched_vv),
        "orbit_key": f"{tgt_state}:{tgt_rel}",
    }


def fetch_cdse_sar_warmup_aois(
    aois: list[dict[str, Any]],
    *,
    days_back: int = 21,
    warmup_dir: Path = DEFAULT_WARMUP_DIR,
) -> dict[str, Any]:
    """Pull compact 14-30d Sentinel-1 matched-orbit stats into `RETROSPECTIVE_WARMUP`."""
    tok_status, token = get_cdse_access_token()
    if tok_status != "OK" or not token:
        return {"status": tok_status, "aois_queried": 0, "total_scenes": 0, "total_stat_rows": 0}

    end_dt = datetime.now(UTC)
    start_dt = end_dt - timedelta(days=max(14, min(30, days_back)))
    all_rows: list[dict[str, Any]] = []
    by_aoi: dict[str, dict[str, Any]] = {}
    total_scenes = 0
    overall = "OK"

    for aoi in aois:
        aid = str(aoi["aoi_id"])
        raw_bbox = list(aoi["bbox"])
        # Clamp stat query box to <= ~1.5 deg span around center for fast quota-safe stats
        cx = 0.5 * (raw_bbox[0] + raw_bbox[2])
        cy = 0.5 * (raw_bbox[1] + raw_bbox[3])
        hx = min(0.75, 0.5 * (raw_bbox[2] - raw_bbox[0]))
        hy = min(0.75, 0.5 * (raw_bbox[3] - raw_bbox[1]))
        sub_bbox = [round(cx - hx, 3), round(cy - hy, 3), round(cx + hx, 3), round(cy + hy, 3)]

        stac = query_cdse_sentinel1_scenes(
            sub_bbox, start_dt, end_dt, rhetoric_score=1.0, min_rhetoric=0.0, limit=30
        )
        scenes = list(stac.get("scenes") or [])
        total_scenes += len(scenes)
        if stac.get("status") == "DEGRADED":
            overall = "DEGRADED"
            by_aoi[aid] = {"stac_status": "DEGRADED", "scenes": 0, "stat_rows": 0}
            continue
        stat_st, rows = fetch_cdse_s1_statistics(
            aid, sub_bbox, start_dt, end_dt, access_token=token, scenes=scenes
        )
        if stat_st == "AUTH_INVALID":
            overall = "AUTH_INVALID"
            by_aoi[aid] = {
                "stac_status": stac.get("status"),
                "stat_status": stat_st,
                "scenes": len(scenes),
                "stat_rows": 0,
            }
            break
        if stat_st != "OK":
            overall = "DEGRADED"
        all_rows.extend(rows)
        orbits = sorted(
            {
                f"{r['orbit_state']}:{r['relative_orbit']}"
                for r in rows
                if r.get("relative_orbit", -1) >= 0
            }
        )
        by_aoi[aid] = {
            "stac_status": stac.get("status"),
            "stat_status": stat_st,
            "scenes": len(scenes),
            "stat_rows": len(rows),
            "matched_orbits": orbits,
        }

    out_path = (
        write_warmup_parquet(
            all_rows,
            dataset="cdse_sentinel1",
            warmup_dir=warmup_dir,
            filename="s1_matched_orbit_warmup.parquet",
        )
        if all_rows
        else None
    )
    return {
        "status": overall,
        "aois_queried": len(by_aoi),
        "total_scenes": total_scenes,
        "total_stat_rows": len(all_rows),
        "by_aoi": by_aoi,
        "parquet_path": str(out_path) if out_path else None,
        "backfill_mode": BACKFILL_MODE_WARMUP,
    }


def build_cdse_status_reading(
    *,
    status_override: ConnectorStatus | None = None,
    missing_reason: str | None = None,
    matched_passes: int = 0,
    anomaly_score: float = 0.0,
) -> SignalReading:
    """Return an honest optional status reading for `cdse_sentinel1` without failing core."""
    ready = has_cdse_oauth()
    if status_override is not None:
        st = status_override
    elif not ready:
        st = ConnectorStatus.AUTH_MISSING
    elif matched_passes < 3:
        st = ConnectorStatus.WARMUP
    else:
        st = ConnectorStatus.LIVE
    return SignalReading(
        connector_id="cdse_sentinel1",
        domain=DomainId.SAR_OPTICAL,
        sub_signal="sentinel1_grd_matched_orbit",
        cadence=Cadence.SLOW_DAYS,
        role=SignalRole.CORROBORATOR,
        baseline_days=float(matched_passes * 6),
        baseline_mode=BaselineMode.WARMUP_SHRINK if matched_passes < 3 else BaselineMode.FLAT_14D,
        anomaly_score=clamp_score(anomaly_score),
        direction=Direction.ESCALATING if anomaly_score >= 0.50 else Direction.NEUTRAL,
        status=st,
        is_optional=True,
        missing_reason=(
            None
            if ready and st not in (ConnectorStatus.AUTH_INVALID, ConnectorStatus.DEGRADED)
            else (missing_reason or "CDSE_CLIENT_ID / CDSE_CLIENT_SECRET not configured")
        ),
    )
