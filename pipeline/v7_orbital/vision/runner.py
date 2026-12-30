"""End-to-end real-data runner for Prior-Guided Multi-Sensor Detection.

Reads real unsigned AWS COGs from Earth Search (`sentinel-2-l2a`, `sentinel-1-grd`)
and anonymously signed `landsat-c2-l2` `lwir11` from Planetary Computer strictly
within ROI bounding boxes using `rasterio.windows`, executes:
  1. `asset_masks.build_roi_prior_masks` (Overpass + S2 MNDWI, cached + SHA-256)
  2. All 4 Tier 1 detectors implementing `DetectorProtocol`
  3. Strict bitemporal anti-echo corroboration (`< T_v` trailing, `<= T_k` ingest)
  4. Optional Tier 2 GPU adapter (`--enable-gpu-models`, guarded by `gpu_mutex`)

Exports compact GeoJSON & summary artifacts ready for `publish_bundle()` / R2.
"""

from __future__ import annotations

import hashlib
import json
import resource
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import rasterio
from rasterio.enums import Resampling
from rasterio.warp import reproject, transform_bounds
from rasterio.windows import from_bounds as window_from_bounds

from pipeline.v7_orbital.contracts import LiveLayersPayload, RoiDefinition
from pipeline.v7_orbital.vision.asset_masks import DEFAULT_PRIORS_DIR, build_roi_prior_masks
from pipeline.v7_orbital.vision.corroboration import apply_anti_echo_corroboration
from pipeline.v7_orbital.vision.detectors import ALL_TIER1_DETECTORS
from pipeline.v7_orbital.vision.gpu_mutex import query_gpu_status
from pipeline.v7_orbital.vision.schemas import (
    AlignedRasters,
    MaskQuality,
    PointObservation,
    RoiPriorMasks,
    VisionDetection,
    VisionSummaryPayload,
)
from pipeline.v7_orbital.vision.tier2_ai import ClayEmbeddingDriftAdapter, write_ablation_scorecard

EARTH_SEARCH_URL = "https://earth-search.aws.element84.com/v1/search"
MPC_STAC_URL = "https://planetarycomputer.microsoft.com/api/stac/v1/search"
MPC_SAS_URL = "https://planetarycomputer.microsoft.com/api/sas/v1/token"
USER_AGENT = "Neton-v7-Vision-Runner/1.0 (+research-non-commercial)"
DEFAULT_HISTORY_DIR = Path("data/v7_orbital/vision_history")

# Short-lived in-memory SAS token cache (10 min TTL)
_SAS_TOKEN_CACHE: dict[str, tuple[str, float]] = {}
_SAS_TTL_S = 600.0


def _get_mpc_sas_token(collection: str) -> str | None:
    cached = _SAS_TOKEN_CACHE.get(collection)
    if cached and time.monotonic() < cached[1]:
        return cached[0]
    try:
        with httpx.Client(timeout=10.0, headers={"User-Agent": USER_AGENT}) as client:
            r = client.get(f"{MPC_SAS_URL}/{collection}")
        if r.status_code != 200:
            return None
        tok = r.json().get("token")
        if isinstance(tok, str) and tok:
            _SAS_TOKEN_CACHE[collection] = (tok, time.monotonic() + _SAS_TTL_S)
            return tok
    except Exception:
        pass
    return None


def _read_cog_to_grid(
    url: str,
    bbox_wgs84: tuple[float, float, float, float],
    target_shape: tuple[int, int],
    *,
    is_categorical: bool = False,
) -> np.ndarray | None:
    """Read a windowed slice of a remote COG reprojected onto the ROI WGS-84 grid."""
    h, w = target_shape
    dst_tf = rasterio.transform.from_bounds(
        bbox_wgs84[0], bbox_wgs84[1], bbox_wgs84[2], bbox_wgs84[3], w, h
    )
    dtype = np.int16 if is_categorical else np.float32
    dst = np.full((h, w), 0 if is_categorical else np.nan, dtype=dtype)
    try:
        with rasterio.Env(
            GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR",
            AWS_NO_SIGN_REQUEST="YES",
            CPL_VSIL_CURL_ALLOWED_EXTENSIONS=".tif,.tiff",
        ):
            with rasterio.open(url) as src:
                if src.crs is None:
                    return None
                sb = transform_bounds("EPSG:4326", src.crs, *bbox_wgs84, densify_pts=11)
                win = window_from_bounds(*sb, transform=src.transform)
                win = win.intersection(rasterio.windows.Window(0, 0, src.width, src.height))
                if win.width < 2 or win.height < 2:
                    return None
                out_h = max(2, min(h, int(win.height)))
                out_w = max(2, min(w, int(win.width)))
                arr = src.read(
                    1,
                    window=win,
                    out_shape=(out_h, out_w),
                    resampling=Resampling.nearest if is_categorical else Resampling.bilinear,
                )
                src_tf = rasterio.windows.transform(win, src.transform)
                reproject(
                    source=arr.astype(dtype),
                    destination=dst,
                    src_transform=src_tf,
                    src_crs=src.crs,
                    dst_transform=dst_tf,
                    dst_crs="EPSG:4326",
                    resampling=Resampling.nearest if is_categorical else Resampling.bilinear,
                    dst_nodata=0 if is_categorical else np.nan,
                )
        return dst
    except Exception:
        return None


def _search_mpc_items(
    collection: str,
    bbox: tuple[float, float, float, float],
    tv_utc: str,
    *,
    lookback_days: int = 45,
    limit: int = 8,
) -> list[dict[str, Any]]:
    tv_dt = datetime.fromisoformat(tv_utc.replace("Z", "+00:00"))
    start_dt = tv_dt - timedelta(days=lookback_days)
    try:
        with httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}) as client:
            r = client.get(
                MPC_STAC_URL,
                params={
                    "collections": collection,
                    "bbox": ",".join(f"{x:.4f}" for x in bbox),
                    "datetime": f"{start_dt.isoformat()}/{tv_dt.isoformat()}",
                    "limit": str(limit),
                    "sortby": "-datetime",
                },
            )
        if r.status_code != 200:
            return []
        feats = r.json().get("features") or []
        return [
            f
            for f in feats
            if isinstance(f.get("properties", {}).get("datetime"), str)
            and datetime.fromisoformat(f["properties"]["datetime"].replace("Z", "+00:00")) <= tv_dt
        ]
    except Exception:
        return []


def _search_earth_search(
    collection: str,
    bbox: tuple[float, float, float, float],
    tv_utc: str,
    *,
    lookback_days: int = 25,
) -> dict[str, Any] | None:
    tv_dt = datetime.fromisoformat(tv_utc.replace("Z", "+00:00"))
    start_dt = tv_dt - timedelta(days=lookback_days)
    body: dict[str, Any] = {
        "collections": [collection],
        "bbox": list(bbox),
        "datetime": f"{start_dt.isoformat()}/{tv_dt.isoformat()}",
        "limit": 8,
        "sortby": [{"field": "properties.datetime", "direction": "desc"}],
    }
    try:
        with httpx.Client(timeout=15.0, headers={"User-Agent": USER_AGENT}) as client:
            r = client.post(EARTH_SEARCH_URL, json=body)
        if r.status_code != 200:
            return None
        feats = r.json().get("features") or []
        if not feats:
            return None
        if collection == "sentinel-2-l2a":
            clear = [f for f in feats if float(f.get("properties", {}).get("eo:cloud_cover", 100.0)) < 35.0]
            if clear:
                return clear[0]
        return feats[0]
    except Exception:
        return None


def _fetch_mpc_landsat_lwir(
    bbox: tuple[float, float, float, float],
    tv_utc: str,
    *,
    lookback_days: int = 45,
) -> tuple[str | None, str | None, str | None]:
    """Return `(signed_lwir11_url, acquired_iso, item_sha256)` for Landsat C2 L2 <= T_v."""
    feats = _search_mpc_items("landsat-c2-l2", bbox, tv_utc, lookback_days=lookback_days, limit=8)
    if not feats:
        return None, None, None
    clear = [f for f in feats if float(f.get("properties", {}).get("eo:cloud_cover", 100.0)) < 35.0]
    chosen = clear[0] if clear else feats[0]
    href = chosen.get("assets", {}).get("lwir11", {}).get("href")
    if not href:
        return None, None, None
    token = _get_mpc_sas_token("landsat-c2-l2")
    signed = f"{href}?{token}" if token else href
    acq = chosen.get("properties", {}).get("datetime")
    sha = hashlib.sha256(str(chosen.get("id", "")).encode("utf-8")).hexdigest()
    return signed, acq, sha


def _load_or_backfill_history(
    roi: RoiDefinition,
    tv_utc: str,
    tk_utc: str,
    *,
    history_dir: Path = DEFAULT_HISTORY_DIR,
    min_passes: int = 5,
) -> list[VisionDetection]:
    """Load disk-cached trailing detector history (`< T_v`, `<= T_k`), backfilling from real MPC/ES items."""
    history_dir.mkdir(parents=True, exist_ok=True)
    cache_path = history_dir / f"{roi.roi_id}.json"
    tv_dt = datetime.fromisoformat(tv_utc.replace("Z", "+00:00"))
    existing: list[VisionDetection] = []
    if cache_path.exists():
        try:
            raw = json.loads(cache_path.read_text(encoding="utf-8"))
            existing = [VisionDetection.model_validate(x) for x in raw]
            if len([d for d in existing if d.detector_type == "structural_mining_change"]) >= min_passes:
                return existing
        except Exception:
            existing = []

    backfilled: list[VisionDetection] = list(existing)
    seen_ids = {d.detection_id for d in backfilled}

    # Backfill >=5 strictly prior real Sentinel-1 RTC passes (vv_p90) for baseline
    s1_items = _search_mpc_items("sentinel-1-rtc", roi.bbox, (tv_dt - timedelta(days=1)).isoformat(), lookback_days=75, limit=12)
    s1_tok = _get_mpc_sas_token("sentinel-1-rtc")
    s1_added = 0
    for item in s1_items:
        if s1_added >= min_passes:
            break
        iid = str(item.get("id", ""))
        acq = str(item.get("properties", {}).get("datetime", ""))
        vv_href = item.get("assets", {}).get("vv", {}).get("href")
        if not vv_href or not acq:
            continue
        det_id = f"structural_mining_change:{roi.roi_id}:bf_s1_{hashlib.sha256(iid.encode()).hexdigest()[:10]}"
        if det_id in seen_ids:
            s1_added += 1
            continue
        signed = f"{vv_href}?{s1_tok}" if s1_tok else vv_href
        arr = _read_cog_to_grid(signed, roi.bbox, (96, 96))
        if arr is None:
            continue
        valid = arr[np.isfinite(arr) & (arr > 0)]
        if valid.size < 64:
            continue
        p90 = round(float(np.percentile(valid, 90.0)), 4)
        backfilled.append(
            VisionDetection(
                detection_id=det_id,
                roi_id=roi.roi_id,
                detector_type="structural_mining_change",
                bbox=roi.bbox,
                centroid_lonlat=(roi.lon, roi.lat),
                h3_r7=roi.h3_r7,
                confidence=0.75,
                metric_value=p90,
                metric_unit="s1_vv_p90",
                sensor_source="S1_RTC_BACKFILL",
                sensors=["S1_VV"],
                evidence_sha256=hashlib.sha256(iid.encode("utf-8")).hexdigest(),
                valid_from=acq,
                ingested_at=min(acq, tk_utc),
                metadata={"backfill": True, "item_id": iid},
            )
        )
        seen_ids.add(det_id)
        s1_added += 1

    # Also backfill real trailing Landsat thermal passes (ΔT p95-p50 proxy) for thermal baseline
    l_items = _search_mpc_items("landsat-c2-l2", roi.bbox, (tv_dt - timedelta(days=2)).isoformat(), lookback_days=90, limit=8)
    l_tok = _get_mpc_sas_token("landsat-c2-l2")
    l_added = 0
    for item in l_items:
        if l_added >= min_passes:
            break
        cc = float(item.get("properties", {}).get("eo:cloud_cover", 100.0))
        if cc > 45.0:
            continue
        iid = str(item.get("id", ""))
        acq = str(item.get("properties", {}).get("datetime", ""))
        href = item.get("assets", {}).get("lwir11", {}).get("href")
        if not href or not acq:
            continue
        det_id = f"thermal_flaring:{roi.roi_id}:bf_l_{hashlib.sha256(iid.encode()).hexdigest()[:10]}"
        if det_id in seen_ids:
            l_added += 1
            continue
        signed = f"{href}?{l_tok}" if l_tok else href
        arr = _read_cog_to_grid(signed, roi.bbox, (96, 96))
        if arr is None:
            continue
        valid = arr[np.isfinite(arr) & (arr > 0)]
        if valid.size < 64:
            continue
        tk_arr = valid * 0.00341802 + 149.0
        dt_k = round(float(np.percentile(tk_arr, 95.0) - np.median(tk_arr)), 3)
        backfilled.append(
            VisionDetection(
                detection_id=det_id,
                roi_id=roi.roi_id,
                detector_type="thermal_flaring",
                bbox=roi.bbox,
                centroid_lonlat=(roi.lon, roi.lat),
                h3_r7=roi.h3_r7,
                confidence=0.75,
                metric_value=dt_k,
                metric_unit="kelvin_delta",
                sensor_source="LANDSAT_LWIR11_BACKFILL",
                sensors=["LANDSAT_LWIR11"],
                evidence_sha256=hashlib.sha256(iid.encode("utf-8")).hexdigest(),
                valid_from=acq,
                ingested_at=min(acq, tk_utc),
                metadata={"backfill": True, "item_id": iid},
            )
        )
        seen_ids.add(det_id)
        l_added += 1

    cache_path.write_text(
        json.dumps([d.model_dump(mode="json") for d in backfilled], indent=2),
        encoding="utf-8",
    )
    return backfilled


def _extract_context_points(
    live_layers: LiveLayersPayload | None,
    tv_utc: str,
    tk_utc: str,
) -> tuple[list[PointObservation], list[PointObservation]]:
    firms_pts: list[PointObservation] = []
    ais_pts: list[PointObservation] = []
    if live_layers is None:
        return firms_pts, ais_pts
    firms_snap = live_layers.layers.get("firms")
    if firms_snap:
        for it in firms_snap.items:
            firms_pts.append(
                PointObservation(
                    obs_id=it.item_id,
                    source="firms",
                    lat=it.lat,
                    lon=it.lon,
                    valid_from=it.timestamp_utc,
                    ingested_at=min(it.timestamp_utc, tk_utc) if it.timestamp_utc <= tv_utc else tk_utc,
                    value=it.severity,
                    label=it.label,
                )
            )
    for lid in ("ais", "portwatch"):
        snap = live_layers.layers.get(lid)
        if not snap:
            continue
        for it in snap.items:
            ais_pts.append(
                PointObservation(
                    obs_id=it.item_id,
                    source=lid,
                    lat=it.lat,
                    lon=it.lon,
                    valid_from=it.timestamp_utc,
                    ingested_at=min(it.timestamp_utc, tk_utc) if it.timestamp_utc <= tv_utc else tk_utc,
                    value=it.severity,
                    label=it.label,
                )
            )
    return firms_pts, ais_pts


def _fetch_aligned_rasters_for_roi(
    roi: RoiDefinition,
    tv_utc: str,
    tk_utc: str,
    firms_pts: list[PointObservation],
    ais_pts: list[PointObservation],
    *,
    grid_size: int = 256,
) -> AlignedRasters:
    span_m = max(abs(roi.bbox[2] - roi.bbox[0]) * 111_320.0 * abs(np.cos(np.radians(roi.lat))), abs(roi.bbox[3] - roi.bbox[1]) * 111_320.0)
    gsd_m = max(10.0, span_m / float(grid_size))
    aligned = AlignedRasters(
        roi_id=roi.roi_id,
        bbox=roi.bbox,
        gsd_m=gsd_m,
        shape=(grid_size, grid_size),
        firms_points=firms_pts,
        ais_points=ais_pts,
    )

    # 1. Sentinel-1 RTC (MPC orthorectified UTM COGs with anonymous SAS signing)
    s1_items = _search_mpc_items("sentinel-1-rtc", roi.bbox, tv_utc, lookback_days=30, limit=6)
    if s1_items:
        s1_tok = _get_mpc_sas_token("sentinel-1-rtc")
        for s1_item in s1_items:
            assets = s1_item.get("assets", {})
            vv_href = assets.get("vv", {}).get("href")
            vh_href = assets.get("vh", {}).get("href")
            if not vv_href:
                continue
            vv_signed = f"{vv_href}?{s1_tok}" if s1_tok else vv_href
            vv = _read_cog_to_grid(vv_signed, roi.bbox, (grid_size, grid_size))
            if vv is None or not np.any(np.isfinite(vv) & (vv > 0)):
                continue
            aligned.s1_vv = vv
            acq = s1_item.get("properties", {}).get("datetime", tv_utc)
            aligned.valid_from_by_sensor["sentinel-1"] = acq
            aligned.ingested_at_by_sensor["sentinel-1"] = tk_utc
            aligned.sha256_by_sensor["sentinel-1"] = hashlib.sha256(str(s1_item.get("id", "")).encode("utf-8")).hexdigest()
            if vh_href:
                vh_signed = f"{vh_href}?{s1_tok}" if s1_tok else vh_href
                aligned.s1_vh = _read_cog_to_grid(vh_signed, roi.bbox, (grid_size, grid_size))
            break

    # 2. Sentinel-2 L2A (Earth Search unsigned COGs)
    s2_item = _search_earth_search("sentinel-2-l2a", roi.bbox, tv_utc)
    if s2_item:
        assets = s2_item.get("assets", {})
        def _scale_s2(arr: np.ndarray | None) -> np.ndarray | None:
            if arr is None:
                return None
            out = arr.astype(np.float32)
            # DN uint16 scaled 0..10000 -> reflectance 0..1
            med = float(np.nanmedian(out)) if np.any(np.isfinite(out)) else 0.0
            return out / 10000.0 if med > 5.0 else out

        for field_name, asset_key in (
            ("s2_green", "green"),
            ("s2_red", "red"),
            ("s2_nir", "nir"),
            ("s2_swir16", "swir16"),
            ("s2_swir22", "swir22"),
        ):
            href = assets.get(asset_key, {}).get("href")
            if href:
                setattr(aligned, field_name, _scale_s2(_read_cog_to_grid(href, roi.bbox, (grid_size, grid_size))))
        scl_href = assets.get("scl", {}).get("href")
        if scl_href:
            aligned.s2_scl = _read_cog_to_grid(scl_href, roi.bbox, (grid_size, grid_size), is_categorical=True)
        acq = s2_item.get("properties", {}).get("datetime", tv_utc)
        aligned.valid_from_by_sensor["sentinel-2"] = acq
        aligned.ingested_at_by_sensor["sentinel-2"] = tk_utc
        aligned.sha256_by_sensor["sentinel-2"] = hashlib.sha256(str(s2_item.get("id", "")).encode("utf-8")).hexdigest()

    # 3. Landsat C2 L2 thermal `lwir11` (MPC SAS anonymous signing)
    if roi.has_flaring or roi.has_large_tanks or roi.category in ("energy_materials", "semiconductor") or roi.roi_id in ("roi_suez", "roi_rotterdam_approach"):
        l_url, l_acq, l_sha = _fetch_mpc_landsat_lwir(roi.bbox, tv_utc)
        if l_url and l_acq and l_sha:
            lwir = _read_cog_to_grid(l_url, roi.bbox, (grid_size, grid_size))
            if lwir is not None:
                aligned.landsat_lwir11 = lwir
                aligned.landsat_is_kelvin = False
                aligned.valid_from_by_sensor["landsat"] = l_acq
                aligned.ingested_at_by_sensor["landsat"] = tk_utc
                aligned.sha256_by_sensor["landsat"] = l_sha

    return aligned


def run_vision_pipeline(
    rois: list[RoiDefinition],
    *,
    live_layers: LiveLayersPayload | None = None,
    tv_utc: str | None = None,
    tk_utc: str | None = None,
    priors_dir: Path = DEFAULT_PRIORS_DIR,
    trailing_history: list[VisionDetection] | None = None,
    enable_gpu_models: bool = False,
    grid_size: int = 256,
) -> tuple[dict[str, Any], dict[str, Any], VisionSummaryPayload, dict[str, Any]]:
    """Run prior-guided multi-sensor vision pipeline on the requested ROIs.

    Returns `(asset_masks_geojson, vision_detections_geojson, vision_summary, ablation_scorecard)`.
    """
    t0 = time.monotonic()
    now_iso = datetime.now(UTC).isoformat()
    tv = tv_utc or now_iso
    tk = tk_utc or now_iso
    history = list(trailing_history or [])

    firms_pts, ais_pts = _extract_context_points(live_layers, tv, tk)
    all_masks: list[RoiPriorMasks] = []
    all_history: list[VisionDetection] = list(history)
    raw_detections: list[VisionDetection] = []
    tier2_detections: list[VisionDetection] = []
    tier2_meta: dict[str, Any] = {"status": "DISABLED_FLAG_OFF", "latency_ms": 0.0, "vram_used_mib": 0}
    tier2_adapter = ClayEmbeddingDriftAdapter()
    mask_quality_by_roi: dict[str, MaskQuality] = {}

    for roi in rois:
        print(f"[v7-vision] Processing {roi.roi_id}...")
        roi_backfill = _load_or_backfill_history(roi, tv, tk)
        roi_history = history + roi_backfill
        all_history.extend(roi_backfill)
        aligned = _fetch_aligned_rasters_for_roi(roi, tv, tk, firms_pts, ais_pts, grid_size=grid_size)
        if aligned.s1_vv is not None and np.any(np.isfinite(aligned.s1_vv) & (aligned.s1_vv > 0)):
            p90 = float(np.percentile(aligned.s1_vv[np.isfinite(aligned.s1_vv) & (aligned.s1_vv > 0)], 90.0))
            print(f"[v7-vision]   S1 RTC loaded for {roi.roi_id}: vv_p90={p90:.4f}, vh={'yes' if aligned.s1_vh is not None else 'no'}, trailing_hist={len(roi_history)}")
        else:
            print(f"[v7-vision]   S1 RTC unavailable for {roi.roi_id}; trailing_hist={len(roi_history)}")

        mndwi_for_mask = None
        if aligned.s2_green is not None and aligned.s2_swir16 is not None:
            g = aligned.s2_green.astype(np.float32)
            sw = aligned.s2_swir16.astype(np.float32)
            mndwi_for_mask = (g - sw) / np.maximum(g + sw, 1e-4)

        masks = build_roi_prior_masks(roi, priors_dir=priors_dir, mndwi=mndwi_for_mask, scl=aligned.s2_scl)
        all_masks.append(masks)
        mask_quality_by_roi[roi.roi_id] = masks.mask_quality

        for det in ALL_TIER1_DETECTORS:
            raw_detections.extend(det.run(roi.roi_id, masks, aligned, tv, tk, roi_history))

        if enable_gpu_models:
            t2_dets, t2_meta = tier2_adapter.run(roi.roi_id, masks, aligned, tv, tk, roi_history, enabled=True)
            tier2_detections.extend(t2_dets)
            tier2_meta = t2_meta

    t1_ms = (time.monotonic() - t0) * 1000.0
    corroborated = apply_anti_echo_corroboration(raw_detections, all_history, tv, tk)

    counts_by_det: dict[str, int] = {}
    counts_by_roi: dict[str, int] = {}
    for d in corroborated:
        counts_by_det[d.detector_type] = counts_by_det.get(d.detector_type, 0) + 1
        counts_by_roi[d.roi_id] = counts_by_roi.get(d.roi_id, 0) + 1

    asset_masks_geojson = {
        "type": "FeatureCollection",
        "properties": {"generated_at_utc": now_iso, "tv_utc": tv, "tk_utc": tk},
        "features": [
            {
                "type": "Feature",
                "id": f.feature_id,
                "properties": {
                    "feature_id": f.feature_id,
                    "roi_id": f.roi_id,
                    "prior_class": f.prior_class,
                    "source": f.source,
                    "h3_r7": f.h3_r7,
                    "area_m2": f.area_m2,
                    "mask_quality": m.mask_quality,
                    "truncated": bool(m.truncated_by_class.get(f.prior_class, False)),
                    "raw_count": int(m.raw_counts_by_class.get(f.prior_class, 0)),
                },
                "geometry": f.geometry,
            }
            for m in all_masks
            for f in m.features
        ],
    }

    vision_detections_geojson = {
        "type": "FeatureCollection",
        "properties": {"generated_at_utc": now_iso, "tv_utc": tv, "tk_utc": tk},
        "features": [
            {
                "type": "Feature",
                "id": d.detection_id,
                "properties": d.model_dump(exclude={"centroid_lonlat"}),
                "geometry": {
                    "type": "Point",
                    "coordinates": [d.centroid_lonlat[0], d.centroid_lonlat[1]],
                },
            }
            for d in corroborated
        ],
    }

    rss_mb = round(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0, 1)
    gpu_snap = query_gpu_status()
    elapsed_s = round(time.monotonic() - t0, 2)

    summary = VisionSummaryPayload(
        generated_at_utc=now_iso,
        tv_utc=tv,
        tk_utc=tk,
        rois_processed=[r.roi_id for r in rois],
        mask_quality_by_roi=mask_quality_by_roi,
        counts_by_detector=counts_by_det,
        counts_by_roi=counts_by_roi,
        corroborated_count=sum(1 for d in corroborated if d.corroborated),
        dark_vessel_candidates=sum(1 for d in corroborated if d.ais_status == "dark_candidate"),
        detections_count=len(corroborated),
        elapsed_s=elapsed_s,
        rss_peak_mb=rss_mb,
        gpu_status=f"{gpu_snap.name} ({gpu_snap.free_mib}/{gpu_snap.total_mib} MiB free)" if gpu_snap.available else gpu_snap.note,
        tier2_status=str(tier2_meta.get("status", "DISABLED_FLAG_OFF")),
    )

    scorecard = write_ablation_scorecard(
        priors_dir / "ablation_scorecard.json",
        tier1_detections=corroborated,
        tier2_detections=tier2_detections,
        tier1_latency_ms=t1_ms,
        tier2_meta=tier2_meta,
    )
    return asset_masks_geojson, vision_detections_geojson, summary, scorecard
