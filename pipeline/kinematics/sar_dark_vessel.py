"""Sentinel-1 SAR matched-orbit CA-CFAR dark-vessel detection for Neton v4.

Reuses OAuth2, STAC, Statistical API, and matched-orbit scoring directly from
``pipeline.signals.connectors.sar`` without printing or logging tokens/secrets.
Adds:
- Strict ``(orbit_state, relative_orbit)`` orbit-geometry enforcement (never mixes
  ascending and descending passes).
- Quota-safe Sentinel Hub Process API micro-tile fetcher strictly capped to
  sub-AOIs ``<= 0.25° x 0.25°`` and ``128 x 128`` PNG with cooldown + 429 breaker.
- Masked 2D Cell-Averaging CFAR over open-water pixels subtracted against strictly
  causal dead-reckoned AIS vessel positions.
"""

from __future__ import annotations

import hashlib
import struct
import time
import zlib
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any, Literal

import h3
import httpx
import numpy as np
from scipy.ndimage import label, uniform_filter

from pipeline.contracts_v4 import BackfillMode, DarkVesselDetection, require_utc
from pipeline.kinematics.ais_tracks import dead_reckon_ais_position, reconstruct_ais_tracks
from pipeline.signals.connectors._common import (
    USER_AGENT,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
    load_dotenv_if_present,
)
from pipeline.signals.connectors.sar import (
    fetch_cdse_s1_statistics,
    get_cdse_access_token,
    has_cdse_oauth,
    query_cdse_sentinel1_scenes,
    score_sar_matched_orbit_anomaly,
)
from pipeline.spatial import haversine_m

CDSE_PROCESS_API_URL = "https://sh.dataspace.copernicus.eu/api/v1/process"
MAX_MICROTILE_SPAN_DEG = 0.25
MAX_MICROTILE_PX = 128

_LAST_PROCESS_CALL_MONO = 0.0

_S1_MICROTILE_EVALSCRIPT = """//VERSION=3
function setup() {
  return {
    input: [{ bands: ["VV", "VH", "dataMask"] }],
    output: { bands: 1, sampleType: "UINT8" }
  };
}
function evaluatePixel(s) {
  if (s.dataMask === 0 || s.VV <= 0) return [0];
  let db = 10 * Math.log10(s.VV);
  let norm = Math.max(0, Math.min(255, Math.round(((db + 25.0) / 30.0) * 255.0)));
  return [norm];
}"""


def _norm_orbit_state(raw: Any) -> Literal["ascending", "descending"]:
    s = str(raw or "").strip().lower()
    if s == "ascending":
        return "ascending"
    if s == "descending":
        return "descending"
    raise ValueError(f"orbit_state must be 'ascending' or 'descending', got {raw!r}")


def validate_matched_orbit_consistency(
    records: list[dict[str, Any]],
) -> tuple[Literal["ascending", "descending"], int]:
    """Enforce that every record shares a single ``(orbit_state, relative_orbit)``."""
    if not records:
        raise ValueError("Cannot validate orbit consistency on empty record list")
    keys: set[tuple[Literal["ascending", "descending"], int]] = set()
    for rec in records:
        ost = _norm_orbit_state(rec.get("orbit_state"))
        raw_rel = rec.get("relative_orbit")
        if raw_rel is None or int(raw_rel) < 0:
            raise ValueError(f"Missing or negative relative_orbit: {raw_rel!r}")
        keys.add((ost, int(raw_rel)))
    if len(keys) > 1:
        raise ValueError(
            f"ORBIT_MISMATCH: refusing to mix SAR passes across orbits {sorted(keys)}"
        )
    return next(iter(keys))


def group_scenes_by_matched_orbit(
    scenes: list[dict[str, Any]],
) -> dict[tuple[Literal["ascending", "descending"], int], list[dict[str, Any]]]:
    """Partition SAR scenes strictly by ``(orbit_state, relative_orbit)``."""
    groups: dict[tuple[Literal["ascending", "descending"], int], list[dict[str, Any]]] = (
        defaultdict(list)
    )
    for sc in scenes:
        raw_ost = str(sc.get("orbit_state") or "").strip().lower()
        raw_rel = sc.get("relative_orbit")
        if raw_ost not in ("ascending", "descending") or raw_rel is None:
            continue
        rel = int(raw_rel)
        if rel < 0:
            continue
        ost: Literal["ascending", "descending"] = (
            "ascending" if raw_ost == "ascending" else "descending"
        )
        groups[(ost, rel)].append(sc)
    return dict(groups)


def score_matched_orbit_group(
    target_obs: dict[str, Any],
    history_obs: list[dict[str, Any]],
    *,
    t_v: datetime,
    t_k: datetime,
    min_passes: int = 3,
    min_db_shift: float = 1.5,
    strict_raise: bool = True,
) -> dict[str, Any]:
    """Wrapper enforcing strict matched-orbit consistency before scoring backscatter."""
    tv = require_utc(t_v, field_name="t_v")
    tk = require_utc(t_k, field_name="t_k")
    assert tv is not None and tk is not None
    try:
        validate_matched_orbit_consistency([target_obs, *history_obs])
    except ValueError as exc:
        if strict_raise:
            raise
        return {
            "status": "ORBIT_MISMATCH",
            "anomaly": False,
            "anomaly_score": 0.0,
            "matched_passes": 0,
            "reason": str(exc),
        }
    return score_sar_matched_orbit_anomaly(
        target_obs,
        history_obs,
        t_v=tv,
        t_k=tk,
        min_passes=min_passes,
        min_db_shift=min_db_shift,
    )


def _decode_png_grayscale(png_bytes: bytes) -> np.ndarray[Any, Any] | None:
    """Pure-Python 8-bit PNG decoder (grayscale/GA/RGB/RGBA, no rasterio needed)."""
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos = 8
    width = 0
    height = 0
    color_type = 0
    idat = bytearray()
    while pos + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        cdata = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", cdata)
            if bit_depth != 8 or interlace != 0:
                return None
        elif ctype == b"IDAT":
            idat.extend(cdata)
        elif ctype == b"IEND":
            break
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color_type)
    if not channels or width <= 0 or height <= 0:
        return None
    raw = zlib.decompress(bytes(idat))
    stride = width * channels
    out = np.zeros((height, stride), dtype=np.uint8)
    idx = 0
    for y in range(height):
        flt = raw[idx]
        idx += 1
        row = np.frombuffer(raw, dtype=np.uint8, count=stride, offset=idx).copy()
        idx += stride
        if flt == 1:
            for x in range(channels, stride):
                row[x] = (int(row[x]) + int(row[x - channels])) & 0xFF
        elif flt == 2 and y > 0:
            row = ((row.astype(np.int16) + out[y - 1].astype(np.int16)) & 0xFF).astype(np.uint8)
        elif flt == 3:
            up = out[y - 1] if y > 0 else np.zeros(stride, dtype=np.uint8)
            for x in range(stride):
                left = int(row[x - channels]) if x >= channels else 0
                row[x] = (int(row[x]) + ((left + int(up[x])) >> 1)) & 0xFF
        elif flt == 4:
            up = out[y - 1] if y > 0 else np.zeros(stride, dtype=np.uint8)
            for x in range(stride):
                a = int(row[x - channels]) if x >= channels else 0
                b = int(up[x])
                c = int(up[x - channels]) if x >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[x] = (int(row[x]) + pr) & 0xFF
        out[y] = row
    if channels == 1:
        return out.astype(np.float64)
    img = out.reshape((height, width, channels)).astype(np.float64)
    if channels == 2:
        return np.asarray(img[:, :, 0], dtype=np.float64)
    gray = 0.299 * img[:, :, 0] + 0.587 * img[:, :, 1] + 0.114 * img[:, :, 2]
    return np.asarray(gray, dtype=np.float64)


def fetch_s1_microtile_process_api(
    bbox: list[float],
    acquisition_time_utc: datetime,
    *,
    access_token: str | None = None,
    width: int = 128,
    height: int = 128,
    orbit_state: str | None = None,
    window_hours: float = 12.0,
    timeout_s: float = 25.0,
    cooldown_s: float = 3.0,
) -> dict[str, Any]:
    """Fetch a quota-safe Sentinel-1 GRD ``<= 0.25° x 0.25°`` micro-tile via Process API.

    Strictly refuses oversized bboxes or resolutions to preserve free CDSE quotas and disk.
    Never logs or returns OAuth tokens.
    """
    global _LAST_PROCESS_CALL_MONO
    if len(bbox) != 4:
        raise ValueError("bbox must be [min_lon, min_lat, max_lon, max_lat]")
    min_lon, min_lat, max_lon, max_lat = (float(x) for x in bbox)
    dlon = max_lon - min_lon
    dlat = max_lat - min_lat
    if dlon <= 0.0 or dlat <= 0.0:
        raise ValueError("bbox max must exceed min")
    if dlon > MAX_MICROTILE_SPAN_DEG + 1e-9 or dlat > MAX_MICROTILE_SPAN_DEG + 1e-9:
        raise ValueError(
            f"Micro-tile bbox ({dlon:.3f}° x {dlat:.3f}°) exceeds cap {MAX_MICROTILE_SPAN_DEG}°"
        )
    if not (16 <= width <= MAX_MICROTILE_PX and 16 <= height <= MAX_MICROTILE_PX):
        raise ValueError(
            f"Micro-tile dimensions must be 16..{MAX_MICROTILE_PX}, got {width}x{height}"
        )

    acq = require_utc(acquisition_time_utc, field_name="acquisition_time_utc")
    assert acq is not None

    if cb_is_open("cdse_process"):
        return {"status": "CIRCUIT_OPEN", "grid": None, "artifact_id": "", "bbox": bbox}

    tok = access_token
    if not tok:
        load_dotenv_if_present()
        st, tok = get_cdse_access_token(timeout_s=min(timeout_s, 15.0))
        if st != "OK" or not tok:
            return {"status": st, "grid": None, "artifact_id": "", "bbox": bbox}

    now_mono = time.monotonic()
    elapsed = now_mono - _LAST_PROCESS_CALL_MONO
    if _LAST_PROCESS_CALL_MONO > 0.0 and elapsed < cooldown_s:
        return {
            "status": "COOLDOWN",
            "grid": None,
            "artifact_id": "",
            "bbox": bbox,
            "retry_after_s": round(cooldown_s - elapsed, 2),
        }

    data_filter: dict[str, Any] = {
        "timeRange": {
            "from": (acq - timedelta(hours=window_hours)).strftime("%Y-%m-%dT%H:%M:%SZ"),
            "to": (acq + timedelta(hours=window_hours)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        "acquisitionMode": "IW",
        "polarization": "DV",
    }
    if orbit_state is not None:
        data_filter["orbitDirection"] = _norm_orbit_state(orbit_state).upper()

    body = {
        "input": {
            "bounds": {
                "bbox": [min_lon, min_lat, max_lon, max_lat],
                "properties": {"crs": "http://www.opengis.net/def/crs/OGC/1.3/CRS84"},
            },
            "data": [{"type": "sentinel-1-grd", "dataFilter": data_filter}],
        },
        "output": {
            "width": width,
            "height": height,
            "responses": [{"identifier": "default", "format": {"type": "image/png"}}],
        },
        "evalscript": _S1_MICROTILE_EVALSCRIPT,
    }
    _LAST_PROCESS_CALL_MONO = time.monotonic()
    try:
        resp = httpx.post(
            CDSE_PROCESS_API_URL,
            json=body,
            headers={
                "Authorization": f"Bearer {tok}",
                "Content-Type": "application/json",
                "Accept": "image/png",
                "User-Agent": USER_AGENT,
            },
            timeout=timeout_s,
        )
        if resp.status_code in (401, 403):
            cb_record_fail("cdse_process")
            return {"status": "AUTH_INVALID", "grid": None, "artifact_id": "", "bbox": bbox}
        if resp.status_code == 429:
            cb_record_fail("cdse_process", cooldown_s=600.0)
            return {"status": "DEGRADED_429", "grid": None, "artifact_id": "", "bbox": bbox}
        resp.raise_for_status()
        raw_bytes = resp.content
        art_id = hashlib.sha256(raw_bytes).hexdigest()
        grid = _decode_png_grayscale(raw_bytes)
        if grid is None:
            return {
                "status": "DECODE_FAILED",
                "grid": None,
                "artifact_id": art_id,
                "bbox": bbox,
                "byte_len": len(raw_bytes),
            }
        cb_record_ok("cdse_process")
        return {
            "status": "OK",
            "grid": grid,
            "artifact_id": art_id,
            "bbox": [min_lon, min_lat, max_lon, max_lat],
            "width": int(grid.shape[1]),
            "height": int(grid.shape[0]),
            "byte_len": len(raw_bytes),
            "content_type": resp.headers.get("content-type", "image/png"),
        }
    except Exception as exc:
        cb_record_fail("cdse_process")
        return {
            "status": f"ERROR:{type(exc).__name__}",
            "grid": None,
            "artifact_id": "",
            "bbox": bbox,
        }


def detect_dark_vessels_cfar(
    intensity_grid: np.ndarray[Any, Any],
    bbox: list[float] | tuple[float, float, float, float],
    *,
    scene_id: str,
    aoi_id: str,
    orbit_state: str,
    relative_orbit: int,
    sensing_time: datetime,
    ais_tracks: dict[str, list[dict[str, Any]]] | list[dict[str, Any]],
    ingested_at: datetime | None = None,
    water_mask: np.ndarray[Any, Any] | None = None,
    match_tol_m: float = 1000.0,
    guard_px: int = 2,
    train_px: int = 6,
    alpha: float = 4.2,
    min_area_px: int = 1,
    max_area_px: int = 60,
    min_target_val: float = 30.0,
    is_db: bool = False,
    artifact_id: str = "",
    backfill_mode: BackfillMode = BackfillMode.LIVE,
) -> DarkVesselDetection:
    """Run masked 2D CA-CFAR over open-water SAR pixels and subtract causal AIS matches."""
    ost = _norm_orbit_state(orbit_state)
    if relative_orbit < 0:
        raise ValueError(f"relative_orbit must be >= 0, got {relative_orbit}")
    t_sense = require_utc(sensing_time, field_name="sensing_time")
    t_ing = require_utc(ingested_at, field_name="ingested_at") or datetime.now(UTC)
    assert t_sense is not None

    if len(bbox) != 4:
        raise ValueError("bbox must be [min_lon, min_lat, max_lon, max_lat]")
    min_lon, min_lat, max_lon, max_lat = (float(x) for x in bbox)
    if max_lon <= min_lon or max_lat <= min_lat:
        raise ValueError("bbox max must exceed min")

    arr = np.asarray(intensity_grid, dtype=np.float64)
    det_key = f"{scene_id}:{aoi_id}:{ost}:{relative_orbit}"
    det_id = f"dv_{hashlib.sha256(det_key.encode()).hexdigest()[:20]}"
    if arr.ndim != 2 or arr.shape[0] < 16 or arr.shape[1] < 16:
        return DarkVesselDetection(
            detection_id=det_id,
            scene_id=scene_id,
            aoi_id=aoi_id,
            orbit_state=ost,
            relative_orbit=relative_orbit,
            sensing_time=t_sense,
            ingested_at=t_ing,
            total_cfar_targets=0,
            matched_ais_targets=0,
            dark_vessel_excess=0,
            h3_res5_cells=[],
            rcs_anomaly_db=None,
            artifact_id=artifact_id[:64],
            backfill_mode=backfill_mode,
        )

    h, w = arr.shape
    if water_mask is not None:
        mask = np.asarray(water_mask, dtype=bool)
        if mask.shape != arr.shape:
            raise ValueError(f"water_mask shape {mask.shape} != intensity_grid shape {arr.shape}")
        valid = mask & np.isfinite(arr)
    else:
        valid = np.isfinite(arr)

    vals = np.where(valid, arr, 0.0)
    wt = valid.astype(np.float64)
    outer_k = 2 * (guard_px + train_px) + 1
    inner_k = 2 * guard_px + 1
    outer_n = float(outer_k * outer_k)
    inner_n = float(inner_k * inner_k)

    # Masked annular ring mean/variance excluding guard window and non-water pixels.
    outer_sum = uniform_filter(vals, size=outer_k, mode="constant", cval=0.0) * outer_n
    inner_sum = uniform_filter(vals, size=inner_k, mode="constant", cval=0.0) * inner_n
    outer_cnt = uniform_filter(wt, size=outer_k, mode="constant", cval=0.0) * outer_n
    inner_cnt = uniform_filter(wt, size=inner_k, mode="constant", cval=0.0) * inner_n
    bg_cnt = np.maximum(1.0, outer_cnt - inner_cnt)
    bg_mean = (outer_sum - inner_sum) / bg_cnt

    outer_sq = uniform_filter(vals * vals, size=outer_k, mode="constant", cval=0.0) * outer_n
    inner_sq = uniform_filter(vals * vals, size=inner_k, mode="constant", cval=0.0) * inner_n
    bg_sq = (outer_sq - inner_sq) / bg_cnt
    std_floor = 0.5 if is_db else 1.0
    bg_std = np.sqrt(np.maximum(std_floor * std_floor, bg_sq - bg_mean * bg_mean))

    threshold = bg_mean + alpha * bg_std
    if is_db:
        hits = valid & (arr > threshold) & ((outer_cnt - inner_cnt) >= 4.0)
    else:
        hits = valid & (arr > threshold) & (arr > min_target_val) & (bg_mean < 180.0)

    margin = min(guard_px + train_px, min(h, w) // 4)
    if margin > 0:
        hits[:margin, :] = False
        hits[-margin:, :] = False
        hits[:, :margin] = False
        hits[:, -margin:] = False

    labeled, num_feats = label(hits)
    targets: list[tuple[float, float, float]] = []  # (lat, lon, snr_db)
    for lbl in range(1, num_feats + 1):
        ys, xs = np.where(labeled == lbl)
        area = len(ys)
        if area < min_area_px or area > max_area_px:
            continue
        r_c = float(np.mean(ys))
        c_c = float(np.mean(xs))
        r_i = min(h - 1, max(0, round(r_c)))
        c_i = min(w - 1, max(0, round(c_c)))
        peak = float(np.max(arr[ys, xs]))
        local_bg = float(bg_mean[r_i, c_i])
        if is_db:
            snr_db = peak - local_bg
        else:
            snr_db = float(10.0 * np.log10(max(1e-3, peak) / max(1.0, local_bg)))
        lat = max_lat - (r_c / max(1, h - 1)) * (max_lat - min_lat)
        lon = min_lon + (c_c / max(1, w - 1)) * (max_lon - min_lon)
        targets.append((lat, lon, round(snr_db, 2)))

    # Dead-reckon active AIS tracks strictly to sensing_time with ingested_at <= t_ing.
    norm_ais = reconstruct_ais_tracks(ais_tracks, ingested_before_utc=t_ing)
    ais_positions: list[tuple[str, float, float]] = []
    for mmsi, pts in norm_ais.items():
        pos = dead_reckon_ais_position(
            pts,
            t_sense,
            ingested_before_utc=t_ing,
            max_extrapolation_hours=12.0,
        )
        if pos is not None:
            ais_positions.append((mmsi, pos[0], pos[1]))

    # Greedy 1-to-1 nearest-neighbor subtraction (one AIS vessel matches at most one target).
    used_ais: set[int] = set()
    dark_targets: list[tuple[float, float, float]] = []
    matched = 0
    for t_lat, t_lon, snr_db in sorted(targets, key=lambda x: x[2], reverse=True):
        best_idx = -1
        best_d = match_tol_m + 1e-6
        for idx, (_, a_lat, a_lon) in enumerate(ais_positions):
            if idx in used_ais:
                continue
            d_m = haversine_m(t_lat, t_lon, a_lat, a_lon)
            if d_m <= match_tol_m and d_m < best_d:
                best_d = d_m
                best_idx = idx
        if best_idx >= 0:
            used_ais.add(best_idx)
            matched += 1
        else:
            dark_targets.append((t_lat, t_lon, snr_db))

    dark_cells = sorted({str(h3.latlng_to_cell(t[0], t[1], 5)) for t in dark_targets})
    rcs_anom = round(float(max(t[2] for t in dark_targets)), 2) if dark_targets else None

    return DarkVesselDetection(
        detection_id=det_id,
        scene_id=scene_id,
        aoi_id=aoi_id,
        orbit_state=ost,
        relative_orbit=relative_orbit,
        sensing_time=t_sense,
        ingested_at=t_ing,
        total_cfar_targets=len(targets),
        matched_ais_targets=matched,
        dark_vessel_excess=len(dark_targets),
        h3_res5_cells=dark_cells,
        rcs_anomaly_db=rcs_anom,
        artifact_id=artifact_id[:64],
        backfill_mode=backfill_mode,
    )


def run_live_sar_probe(
    *,
    aoi_id: str = "hormuz_gulf",
    bbox: list[float] | None = None,
    days_back: int = 21,
) -> dict[str, Any]:
    """Live CDSE STAC + Statistical API probe (zero secret logging, zero full SLC downloads)."""
    load_dotenv_if_present()
    oauth_configured = has_cdse_oauth()
    sub_bbox = bbox or [55.90, 26.20, 56.50, 26.80]
    end_dt = datetime.now(UTC)
    start_dt = end_dt - timedelta(days=max(7, min(30, days_back)))

    stac = query_cdse_sentinel1_scenes(
        sub_bbox,
        start_dt,
        end_dt,
        rhetoric_score=1.0,
        min_rhetoric=0.0,
        limit=15,
    )
    scenes = list(stac.get("scenes") or [])
    grouped = group_scenes_by_matched_orbit(scenes)
    orbit_summary = {
        f"{ost}:{rel}": len(sc_list) for (ost, rel), sc_list in sorted(grouped.items())
    }

    tok_status = "AUTH_MISSING"
    stat_status = "SKIPPED"
    stat_rows_count = 0
    if oauth_configured:
        tok_status, token = get_cdse_access_token(timeout_s=15.0)
        if tok_status == "OK" and token:
            stat_status, rows = fetch_cdse_s1_statistics(
                aoi_id,
                sub_bbox,
                start_dt,
                end_dt,
                access_token=token,
                scenes=scenes,
                timeout_s=25.0,
            )
            stat_rows_count = len(rows)
        else:
            stat_status = f"SKIPPED_{tok_status}"

    overall_status = (
        stat_status
        if stat_status in ("OK", "DEGRADED", "AUTH_INVALID")
        else str(stac.get("status"))
    )
    return {
        "status": overall_status,
        "aoi_id": aoi_id,
        "bbox": sub_bbox,
        "fetched_at_utc": datetime.now(UTC).isoformat(),
        "oauth_configured": oauth_configured,
        "oauth_status": tok_status,
        "stac_status": str(stac.get("status")),
        "scenes_count": len(scenes),
        "matched_orbit_groups": orbit_summary,
        "stat_status": stat_status,
        "stat_rows_count": stat_rows_count,
    }


__all__ = [
    "CDSE_PROCESS_API_URL",
    "MAX_MICROTILE_PX",
    "MAX_MICROTILE_SPAN_DEG",
    "detect_dark_vessels_cfar",
    "fetch_s1_microtile_process_api",
    "group_scenes_by_matched_orbit",
    "run_live_sar_probe",
    "score_matched_orbit_group",
    "validate_matched_orbit_consistency",
]
