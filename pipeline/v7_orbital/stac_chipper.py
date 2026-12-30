"""Strict ROI-clipped Earth Observation STAC chipper for Neton v7.

Fetches compact 256x256 windowed COG reads from Element84 Earth Search
(`sentinel-2-l2a` / `landsat-c2-l2`) and optionally CDSE Process API for
geometry-matched Sentinel-1 GRD VV/VH pairs — NEVER downloading full tiles.

Dual-time discipline:
- `acquired_at_utc` (`T_v`) preserved distinctly from `published_at_utc` (`T_k`)
  and `ingested_at_utc` (`T_k`).
- Cloud honesty: reads real Sentinel-2 `SCL` band (3, 8, 9, 10) and marks
  `optical_occluded=True` whenever `cloud_fraction > 0.40` (zero interpolation).
- Secret hygiene: loads `/home/alexr/Neton/.env` silently inside runtime helper;
  never prints, logs, or embeds secret values.
"""

from __future__ import annotations

import json
import math
import os
import tempfile
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import rasterio
from numpy.typing import NDArray
from rasterio.enums import Resampling
from rasterio.io import MemoryFile
from rasterio.warp import transform_bounds
from rasterio.windows import from_bounds

from pipeline.v7_orbital.cog_renderer import (
    render_diff_webp,
    render_rgb_webp,
    render_sar_diff_webp,
    render_sar_vv_webp,
    render_swir_webp,
    save_webp_with_sha256,
)
from pipeline.v7_orbital.contracts import (
    ChipArtifact,
    ChipManifestPayload,
    ChipPair,
    PassDirection,
    PhysicalFeatureRecord,
    RoiDefinition,
    RoiDetectionsPayload,
    parse_utc,
)
from pipeline.v7_orbital.detectors_physical import (
    build_roi_detections_payload,
    compute_ndwi_water_mask,
    compute_sar_cfar_vessels,
    compute_sar_delta_sigma0,
    compute_structural_footprint_change,
    compute_swir_thermal_score,
    compute_tank_shadow_proxy,
)
from pipeline.v7_orbital.rois_h3 import build_roi_registry
from pipeline.v7_orbital.storage_adapter import sha256_bytes

EARTH_SEARCH_URL = "https://earth-search.aws.element84.com/v1/search"
CDSE_TOKEN_URL = (
    "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
)
CDSE_CATALOG_URL = "https://sh.dataspace.copernicus.eu/api/v1/catalog/1.0.0/search"
CDSE_PROCESS_URL = "https://sh.dataspace.copernicus.eu/api/v1/process"
DEFAULT_DOTENV_PATH = Path("/home/alexr/Neton/.env")
CLOUD_OCCLUSION_THRESHOLD = 0.40
CLOUD_FALLBACK_MODALITIES = ["SAR_VV_VH", "NO2_PLUME", "FIRMS_VIIRS", "OPEN_METEO"]
SCL_CLOUD_VALUES = (3, 8, 9, 10)  # shadow, medium, high, thin cirrus

STARTER_ROI_IDS: tuple[str, ...] = (
    "roi_hormuz",
    "roi_suez",
    "roi_rotterdam_approach",
    "roi_tsmc_arizona",
    "roi_ras_tanura",
    "roi_cushing_tanks",
    "roi_sabine_pass",
    "roi_escondida_mine",
)

DEFAULT_S1_ROI_IDS: tuple[str, ...] = (
    "roi_hormuz",
    "roi_rotterdam_approach",
)

FloatArray = NDArray[np.float32]
BoolArray = NDArray[np.bool_]


@dataclass(frozen=True)
class S2ChipBundle:
    artifact: ChipArtifact
    red: FloatArray
    green: FloatArray
    blue: FloatArray
    nir: FloatArray
    swir1: FloatArray
    swir2: FloatArray
    valid_mask: BoolArray
    bytes_written: int


@dataclass(frozen=True)
class S1ChipBundle:
    artifact: ChipArtifact
    vv_db: FloatArray
    vh_db: FloatArray
    bytes_written: int


def _load_dotenv_silent(dotenv_path: Path = DEFAULT_DOTENV_PATH) -> dict[str, str]:
    """Silently read key=value pairs from dotenv without logging any value."""
    values: dict[str, str] = {}
    if not dotenv_path.exists():
        return values
    for raw in dotenv_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        values[k.strip()] = v.strip().strip('"').strip("'")
    return values


def _get_env_secret(key: str, dotenv_path: Path = DEFAULT_DOTENV_PATH) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    return _load_dotenv_silent(dotenv_path).get(key, "").strip()


def _bbox_gsd_m(bbox: tuple[float, float, float, float], width_px: int, height_px: int) -> float:
    min_lon, min_lat, max_lon, max_lat = bbox
    mid_lat = 0.5 * (min_lat + max_lat)
    w_m = abs(max_lon - min_lon) * 111_320.0 * max(math.cos(math.radians(mid_lat)), 0.1)
    h_m = abs(max_lat - min_lat) * 111_320.0
    return round(0.5 * ((w_m / max(width_px, 1)) + (h_m / max(height_px, 1))), 2)


def _normalize_pass_direction(raw: str | None) -> PassDirection:
    val = (raw or "").strip().upper()
    if val.startswith("ASC"):
        return "ASC"
    if val.startswith("DESC"):
        return "DESC"
    return "NADIR"


def _seasonal_doy_delta(dt_a: datetime, dt_b: datetime) -> int:
    diff = abs(dt_a.timetuple().tm_yday - dt_b.timetuple().tm_yday)
    return min(diff, 365 - diff)


def validate_chip_pair_geometry(
    prev_chip: ChipArtifact,
    curr_chip: ChipArtifact,
) -> tuple[bool, str]:
    """Validate bitemporal pair compatibility.

    For SAR (`sentinel-1` / `SAR_C`), enforces identical `relative_orbit` AND
    identical `pass_direction` (`ASC` != `DESC`). Raises `ValueError` on mismatch.
    """
    sensor_l = f"{prev_chip.sensor} {curr_chip.sensor} {curr_chip.stac_collection}".lower()
    is_sar = "sar" in sensor_l or "sentinel-1" in sensor_l
    if is_sar:
        if prev_chip.relative_orbit is None or curr_chip.relative_orbit is None:
            raise ValueError(
                "SAR geometry mismatch: missing relative_orbit "
                f"(prev={prev_chip.relative_orbit}, curr={curr_chip.relative_orbit})"
            )
        if prev_chip.relative_orbit != curr_chip.relative_orbit:
            raise ValueError(
                "SAR geometry mismatch: relative_orbit "
                f"{prev_chip.relative_orbit} != {curr_chip.relative_orbit}"
            )
        if prev_chip.pass_direction != curr_chip.pass_direction:
            raise ValueError(
                "SAR geometry mismatch: pass_direction "
                f"{prev_chip.pass_direction} != {curr_chip.pass_direction}"
            )
        return (
            True,
            f"SAR matched: orbit={curr_chip.relative_orbit}, dir={curr_chip.pass_direction}",
        )

    if prev_chip.stac_collection != curr_chip.stac_collection:
        raise ValueError(
            "Optical collection mismatch: "
            f"{prev_chip.stac_collection} != {curr_chip.stac_collection}"
        )
    dt_prev = parse_utc(prev_chip.acquired_at_utc)
    dt_curr = parse_utc(curr_chip.acquired_at_utc)
    doy_delta = _seasonal_doy_delta(dt_prev, dt_curr)
    day_span = abs((dt_curr - dt_prev).days)
    return (
        True,
        f"Same collection ({curr_chip.stac_collection}); span={day_span}d, DOY delta={doy_delta}d",
    )


def compute_scl_cloud_fraction(
    scl_arr: NDArray[Any] | None,
    *,
    item_cloud_cover_pct: float | None = None,
) -> tuple[float, bool, str | None, str]:
    """Compute exact cloud fraction from S2 SCL band (fallback to item metadata)."""
    if scl_arr is not None and scl_arr.size > 0:
        valid = scl_arr != 0  # 0 = NO_DATA
        n_valid = int(np.count_nonzero(valid))
        if n_valid >= 32:
            cloudy = np.isin(scl_arr, SCL_CLOUD_VALUES) & valid
            frac = float(np.count_nonzero(cloudy) / n_valid)
            source = "SCL"
        else:
            frac = float(np.clip((item_cloud_cover_pct or 0.0) / 100.0, 0.0, 1.0))
            source = "eo:cloud_cover"
    else:
        frac = float(np.clip((item_cloud_cover_pct or 0.0) / 100.0, 0.0, 1.0))
        source = "eo:cloud_cover"

    frac = round(frac, 4)
    occluded = frac > CLOUD_OCCLUSION_THRESHOLD
    reason = f"optical_cloud_fraction={frac:.2f} > 0.40" if occluded else None
    return (frac, occluded, reason, source)


SCL_NON_CLEAR_VALUES = (0, 1, 3, 8, 9, 10)  # nodata, saturated, shadow, med/high cloud, cirrus


def build_scl_clear_mosaic(
    scenes: list[tuple[str, datetime, NDArray[Any], NDArray[Any]]],
    *,
    t_v_utc: datetime,
    window_days: int = 30,
) -> dict[str, Any]:
    """Pixel-wise clearest-recent Sentinel-2 mosaic using real SCL masks (zero inpainting).

    Args:
        scenes: Sequence of `(item_id, acquired_at_utc, rgb_hwc_float, scl_hw)` tuples.
        t_v_utc: Valid-time upper cutoff (scenes after `t_v_utc` or older than
            `t_v_utc - window_days` are strictly excluded).
        window_days: Lookback window in days (default 30).

    Returns:
        Dictionary containing:
        - `rgb`: float32 `(H, W, 3)` mosaic (NaN where no clear pixel exists).
        - `pixel_age_days`: int16 `(H, W)` age in days from `t_v_utc` (-1 where unfilled).
        - `clear_mask`: bool `(H, W)` indicating pixels filled by a real clear observation.
        - `clear_fraction`: float fraction of pixels filled with clear observations.
        - `median_age_days`: float | None median age of filled pixels.
        - `max_age_days`: int | None max age of filled pixels.
        - `source_items`: list[str] item IDs that contributed at least one pixel.
    """
    if not scenes:
        raise ValueError("build_scl_clear_mosaic requires at least one scene")

    first_rgb = np.asarray(scenes[0][2], dtype=np.float32)
    if first_rgb.ndim != 3 or first_rgb.shape[2] != 3:
        raise ValueError(f"Expected HxWx3 RGB array, got {first_rgb.shape}")
    h, w, _ = first_rgb.shape

    mosaic = np.full((h, w, 3), np.nan, dtype=np.float32)
    pixel_age = np.full((h, w), -1, dtype=np.int16)
    filled = np.zeros((h, w), dtype=bool)
    source_items: list[str] = []

    cutoff_min = t_v_utc.timestamp() - window_days * 86400.0
    cutoff_max = t_v_utc.timestamp()

    # Process strictly newest -> oldest so each pixel receives its freshest clear observation.
    eligible = [
        s for s in scenes if cutoff_min <= s[1].timestamp() <= cutoff_max
    ]
    eligible.sort(key=lambda s: s[1].timestamp(), reverse=True)

    for item_id, acq_dt, rgb_arr, scl_arr in eligible:
        rgb = np.asarray(rgb_arr, dtype=np.float32)
        scl = np.asarray(scl_arr)
        if rgb.shape != (h, w, 3) or scl.shape != (h, w):
            continue
        is_clear = (~np.isin(scl, SCL_NON_CLEAR_VALUES)) & np.all(np.isfinite(rgb), axis=-1)
        take = is_clear & (~filled)
        if int(np.count_nonzero(take)) == 0:
            continue
        mosaic[take] = rgb[take]
        age_days = max(0, int((cutoff_max - acq_dt.timestamp()) // 86400.0))
        pixel_age[take] = age_days
        filled[take] = True
        source_items.append(item_id)
        if bool(np.all(filled)):
            break

    n_filled = int(np.count_nonzero(filled))
    clear_frac = round(float(n_filled / max(1, h * w)), 4)
    if n_filled > 0:
        ages = pixel_age[filled]
        median_age: float | None = float(np.median(ages))
        max_age: int | None = int(np.max(ages))
    else:
        median_age = None
        max_age = None

    return {
        "rgb": mosaic,
        "pixel_age_days": pixel_age,
        "clear_mask": filled,
        "clear_fraction": clear_frac,
        "median_age_days": median_age,
        "max_age_days": max_age,
        "source_items": source_items,
    }


def _gdal_env() -> dict[str, str]:
    return {
        "GDAL_DISABLE_READDIR_ON_OPEN": "EMPTY_DIR",
        "CPL_VSIL_CURL_ALLOWED_EXTENSIONS": ".tif",
        "GDAL_HTTP_TIMEOUT": "20",
        "GDAL_HTTP_MAX_RETRY": "2",
        "VSI_CACHE": "TRUE",
        "AWS_NO_SIGN_REQUEST": "YES",
    }


def _read_cog_window(
    url: str,
    bbox: tuple[float, float, float, float],
    chip_size: int,
    *,
    resampling: Resampling = Resampling.bilinear,
) -> NDArray[Any]:
    vsi_path = url if url.startswith("/vsicurl/") else f"/vsicurl/{url}"
    with rasterio.Env(**_gdal_env()), rasterio.open(vsi_path) as src:
        left, bottom, right, top = transform_bounds("EPSG:4326", src.crs, *bbox)
        win = from_bounds(left, bottom, right, top, src.transform)
        arr: NDArray[Any] = src.read(
            1,
            window=win,
            out_shape=(chip_size, chip_size),
            resampling=resampling,
            boundless=True,
            fill_value=0,
        )
        return arr


def _dn_to_reflectance(arr: NDArray[Any]) -> FloatArray:
    out = arr.astype(np.float32) / 10_000.0
    clipped: FloatArray = np.clip(out, 0.0, 1.2).astype(np.float32)
    return clipped


def search_earth_search_stac(
    bbox: tuple[float, float, float, float],
    *,
    collection: str = "sentinel-2-l2a",
    limit: int = 30,
    lookback_days: int = 120,
    timeout_s: float = 25.0,
) -> list[dict[str, Any]]:
    """Query Element84 Earth Search v1 STAC API for public COGs (zero auth)."""
    end_dt = datetime.now(UTC)
    start_dt = end_dt - timedelta(days=lookback_days)
    payload: dict[str, Any] = {
        "collections": [collection],
        "bbox": list(bbox),
        "datetime": (
            f"{start_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}/"
            f"{end_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
        ),
        "limit": limit,
    }
    resp = httpx.post(EARTH_SEARCH_URL, json=payload, timeout=timeout_s)
    resp.raise_for_status()
    feats = resp.json().get("features", [])
    return list(feats) if isinstance(feats, list) else []


def select_s2_pair(
    features: list[dict[str, Any]],
    *,
    min_gap_days: int = 4,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    """Pick a real historical Sentinel-2 pair (prev, curr) on the same MGRS grid.

    Prefers low nodata, same MGRS grid tile, and a clear baseline `prev`.
    Allows a recent cloudy `curr` pass honestly so `optical_occluded` is surfaced
    rather than silently discarded.
    """
    if len(features) < 2:
        return None

    # Deduplicate by UTC calendar date keeping lowest nodata.
    by_grid: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for feat in features:
        props = feat.get("properties", {})
        nodata = float(props.get("s2:nodata_pixel_percentage", 0.0) or 0.0)
        if nodata > 25.0:
            continue
        assets = feat.get("assets", {})
        if not all(k in assets for k in ("red", "green", "blue", "nir", "swir16", "swir22")):
            continue
        grid = str(props.get("grid:code") or "UNKNOWN")
        by_grid[grid].append(feat)

    if not by_grid:
        return None

    # Choose grid tile with most high-coverage scenes.
    best_grid = max(by_grid.keys(), key=lambda g: len(by_grid[g]))
    items = sorted(
        by_grid[best_grid],
        key=lambda f: str(f.get("properties", {}).get("datetime", "")),
        reverse=True,
    )
    if len(items) < 2:
        return None

    curr = items[0]
    curr_dt = parse_utc(str(curr["properties"]["datetime"]))

    candidates_prev: list[dict[str, Any]] = []
    for cand in items[1:]:
        cand_dt = parse_utc(str(cand["properties"]["datetime"]))
        if (curr_dt - cand_dt).days >= min_gap_days:
            candidates_prev.append(cand)
    if not candidates_prev:
        candidates_prev = items[1:]

    # Choose clearest baseline among recent ~60-day candidates (falling back to overall clearest).
    recent_prev = [
        f
        for f in candidates_prev
        if (curr_dt - parse_utc(str(f["properties"]["datetime"]))).days <= 65
    ]
    pool = recent_prev if recent_prev else candidates_prev
    prev = min(
        pool,
        key=lambda f: float(f.get("properties", {}).get("eo:cloud_cover", 100.0) or 100.0),
    )
    return (prev, curr)


def clip_s2_chip(
    item: dict[str, Any],
    roi: RoiDefinition,
    out_dir: Path,
    *,
    chip_size: int = 256,
    bundle_root: Path | None = None,
) -> S2ChipBundle:
    """Clip a real Sentinel-2 L2A COG item strictly to `roi.bbox` via `/vsicurl/`."""
    props = item.get("properties", {})
    assets = item.get("assets", {})
    item_id = str(item["id"])
    acquired_utc = str(props["datetime"])
    published_utc = str(props.get("created") or props.get("updated") or acquired_utc)
    ingested_utc = datetime.now(UTC).isoformat()

    red_raw = _read_cog_window(str(assets["red"]["href"]), roi.bbox, chip_size)
    green_raw = _read_cog_window(str(assets["green"]["href"]), roi.bbox, chip_size)
    blue_raw = _read_cog_window(str(assets["blue"]["href"]), roi.bbox, chip_size)
    nir_raw = _read_cog_window(str(assets["nir"]["href"]), roi.bbox, chip_size)
    swir1_raw = _read_cog_window(str(assets["swir16"]["href"]), roi.bbox, chip_size)
    swir2_raw = _read_cog_window(str(assets["swir22"]["href"]), roi.bbox, chip_size)

    scl_arr: NDArray[Any] | None = None
    bands_avail = ["B02", "B03", "B04", "B08", "B11", "B12"]
    if "scl" in assets:
        scl_arr = _read_cog_window(
            str(assets["scl"]["href"]),
            roi.bbox,
            chip_size,
            resampling=Resampling.nearest,
        )
        bands_avail.append("SCL")

    red = _dn_to_reflectance(red_raw)
    green = _dn_to_reflectance(green_raw)
    blue = _dn_to_reflectance(blue_raw)
    nir = _dn_to_reflectance(nir_raw)
    swir1 = _dn_to_reflectance(swir1_raw)
    swir2 = _dn_to_reflectance(swir2_raw)

    valid_mask: BoolArray = (red_raw > 0) | (green_raw > 0) | (blue_raw > 0)
    if scl_arr is not None:
        valid_mask = valid_mask & (scl_arr != 0)

    item_cc = props.get("eo:cloud_cover")
    cloud_frac, occluded, fallback_reason, _cloud_src = compute_scl_cloud_fraction(
        scl_arr,
        item_cloud_cover_pct=float(item_cc) if item_cc is not None else None,
    )

    chip_id = f"{roi.roi_id}_s2_{item_id}"
    chip_dir = out_dir / roi.roi_id / item_id
    rgb_bytes = render_rgb_webp(red, green, blue, valid_mask=valid_mask)
    swir_bytes = render_swir_webp(swir2, swir1, nir, valid_mask=valid_mask)

    rgb_path = chip_dir / "rgb.webp"
    swir_path = chip_dir / "swir.webp"
    rgb_sha = save_webp_with_sha256(rgb_path, rgb_bytes)
    save_webp_with_sha256(swir_path, swir_bytes)

    rel_root = bundle_root if bundle_root is not None else out_dir
    overlay_paths = {
        "rgb": str(rgb_path.relative_to(rel_root)),
        "swir": str(swir_path.relative_to(rel_root)),
    }

    gsd_m = _bbox_gsd_m(roi.bbox, chip_size, chip_size)
    rel_orbit_raw = props.get("sat:relative_orbit")
    rel_orbit = int(rel_orbit_raw) if rel_orbit_raw is not None else None
    pass_dir = _normalize_pass_direction(props.get("sat:orbit_state"))

    artifact = ChipArtifact(
        chip_id=chip_id,
        roi_id=roi.roi_id,
        sensor="OPTICAL_MSI",
        platform=str(props.get("platform") or "sentinel-2"),
        stac_collection="sentinel-2-l2a",
        item_id=item_id,
        acquired_at_utc=acquired_utc,
        published_at_utc=published_utc,
        ingested_at_utc=ingested_utc,
        bbox=roi.bbox,
        width_px=chip_size,
        height_px=chip_size,
        gsd_m=gsd_m,
        relative_orbit=rel_orbit,
        pass_direction=pass_dir,
        cloud_fraction=cloud_frac,
        optical_occluded=occluded,
        fallback_reason=fallback_reason,
        bands_available=bands_avail,
        overlay_paths=overlay_paths,
        sha256=rgb_sha,
        source_url=str(assets["red"]["href"]),
        is_real_imagery=True,
    )
    return S2ChipBundle(
        artifact=artifact,
        red=red,
        green=green,
        blue=blue,
        nir=nir,
        swir1=swir1,
        swir2=swir2,
        valid_mask=valid_mask,
        bytes_written=len(rgb_bytes) + len(swir_bytes),
    )


def _fetch_cdse_token() -> str | None:
    cid = _get_env_secret("CDSE_CLIENT_ID")
    csec = _get_env_secret("CDSE_CLIENT_SECRET")
    if not cid or not csec:
        return None
    resp = httpx.post(
        CDSE_TOKEN_URL,
        data={
            "grant_type": "client_credentials",
            "client_id": cid,
            "client_secret": csec,
        },
        timeout=20.0,
    )
    if resp.status_code != 200:
        return None
    tok = resp.json().get("access_token")
    return str(tok) if tok else None


def _search_cdse_s1_matched_pair(
    token: str,
    bbox: tuple[float, float, float, float],
    *,
    lookback_days: int = 45,
) -> tuple[dict[str, Any], dict[str, Any]] | None:
    end_dt = datetime.now(UTC)
    start_dt = end_dt - timedelta(days=lookback_days)
    resp = httpx.post(
        CDSE_CATALOG_URL,
        headers={"Authorization": f"Bearer {token}"},
        json={
            "collections": ["sentinel-1-grd"],
            "bbox": list(bbox),
            "datetime": (
                f"{start_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}/"
                f"{end_dt.strftime('%Y-%m-%dT%H:%M:%SZ')}"
            ),
            "limit": 25,
        },
        timeout=25.0,
    )
    if resp.status_code != 200:
        return None
    feats = resp.json().get("features", [])
    if not isinstance(feats, list):
        return None

    groups: dict[tuple[int, str], list[dict[str, Any]]] = defaultdict(list)
    for feat in feats:
        props = feat.get("properties", {})
        orb = props.get("sat:relative_orbit")
        pdir = _normalize_pass_direction(props.get("sat:orbit_state"))
        pols = props.get("sar:polarizations") or []
        if orb is None or pdir == "NADIR" or "VV" not in pols:
            continue
        groups[(int(orb), pdir)].append(feat)

    best_pair: tuple[dict[str, Any], dict[str, Any]] | None = None
    best_curr_dt: datetime | None = None
    for group_items in groups.values():
        sorted_items = sorted(
            group_items,
            key=lambda f: str(f.get("properties", {}).get("datetime", "")),
            reverse=True,
        )
        # Ensure two distinct calendar dates.
        curr = sorted_items[0]
        curr_dt = parse_utc(str(curr["properties"]["datetime"]))
        prev = next(
            (
                cand
                for cand in sorted_items[1:]
                if (curr_dt - parse_utc(str(cand["properties"]["datetime"]))).total_seconds()
                >= 86_400
            ),
            None,
        )
        if prev is None:
            continue
        if best_curr_dt is None or curr_dt > best_curr_dt:
            best_curr_dt = curr_dt
            best_pair = (prev, curr)
    return best_pair


_CDSE_S1_EVALSCRIPT = """//VERSION=3
function setup() {
  return {
    input: ["VV", "VH", "dataMask"],
    output: { bands: 3, sampleType: "FLOAT32" }
  };
}
function evaluatePixel(sample) {
  return [sample.VV, sample.VH, sample.dataMask];
}
"""


def _fetch_cdse_s1_chip(
    token: str,
    item: dict[str, Any],
    roi: RoiDefinition,
    out_dir: Path,
    *,
    chip_size: int = 256,
    bundle_root: Path | None = None,
) -> S1ChipBundle | None:
    props = item.get("properties", {})
    item_id = str(item["id"])
    acq_str = str(props["datetime"])
    acq_dt = parse_utc(acq_str)
    t_from = (acq_dt - timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    t_to = (acq_dt + timedelta(minutes=30)).strftime("%Y-%m-%dT%H:%M:%SZ")
    rel_orbit = int(props["sat:relative_orbit"])
    pass_dir = _normalize_pass_direction(props.get("sat:orbit_state"))
    orbit_filter = "ASCENDING" if pass_dir == "ASC" else "DESCENDING"

    body = {
        "input": {
            "bounds": {
                "bbox": list(roi.bbox),
                "properties": {"crs": "http://www.opengis.net/def/crs/EPSG/0/4326"},
            },
            "data": [
                {
                    "type": "sentinel-1-grd",
                    "dataFilter": {
                        "timeRange": {"from": t_from, "to": t_to},
                        "acquisitionMode": "IW",
                        "polarization": "DV",
                        "orbitDirection": orbit_filter,
                    },
                    "processing": {"backCoeff": "GAMMA0_ELLIPSOID", "orthorectify": False},
                }
            ],
        },
        "output": {
            "width": chip_size,
            "height": chip_size,
            "responses": [{"identifier": "default", "format": {"type": "image/tiff"}}],
        },
        "evalscript": _CDSE_S1_EVALSCRIPT,
    }
    resp = httpx.post(
        CDSE_PROCESS_URL,
        headers={"Authorization": f"Bearer {token}", "Accept": "image/tiff"},
        json=body,
        timeout=35.0,
    )
    if resp.status_code != 200 or not resp.content:
        return None

    with MemoryFile(resp.content) as mem, mem.open() as ds:
        vv_lin = ds.read(1).astype(np.float32)
        vh_lin = ds.read(2).astype(np.float32)
        mask = ds.read(3).astype(np.float32) > 0.5

    vv_db = np.where(mask & (vv_lin > 0.0), 10.0 * np.log10(np.maximum(vv_lin, 1e-6)), np.nan)
    vh_db = np.where(mask & (vh_lin > 0.0), 10.0 * np.log10(np.maximum(vh_lin, 1e-6)), np.nan)
    vv_db = vv_db.astype(np.float32)
    vh_db = vh_db.astype(np.float32)

    if int(np.count_nonzero(np.isfinite(vv_db))) < 64:
        return None

    cfar = compute_sar_cfar_vessels(vv_db, roi.bbox)
    sar_bytes = render_sar_vv_webp(vv_db, detections=cfar["targets"])
    safe_id = item_id.replace(".SAFE", "")
    chip_dir = out_dir / roi.roi_id / safe_id
    sar_path = chip_dir / "sar_vv.webp"
    sar_sha = save_webp_with_sha256(sar_path, sar_bytes)

    rel_root = bundle_root if bundle_root is not None else out_dir
    published_utc = str(props.get("created") or props.get("updated") or acq_str)
    artifact = ChipArtifact(
        chip_id=f"{roi.roi_id}_s1_{safe_id}",
        roi_id=roi.roi_id,
        sensor="SAR_C",
        platform=str(props.get("platform") or "sentinel-1"),
        stac_collection="sentinel-1-grd",
        item_id=safe_id,
        acquired_at_utc=acq_str,
        published_at_utc=published_utc,
        ingested_at_utc=datetime.now(UTC).isoformat(),
        bbox=roi.bbox,
        width_px=chip_size,
        height_px=chip_size,
        gsd_m=_bbox_gsd_m(roi.bbox, chip_size, chip_size),
        relative_orbit=rel_orbit,
        pass_direction=pass_dir,
        cloud_fraction=None,
        optical_occluded=False,
        fallback_reason=None,
        bands_available=["VV", "VH"],
        overlay_paths={"sar_vv": str(sar_path.relative_to(rel_root))},
        sha256=sar_sha,
        source_url=CDSE_PROCESS_URL,
        is_real_imagery=True,
    )
    return S1ChipBundle(artifact=artifact, vv_db=vv_db, vh_db=vh_db, bytes_written=len(sar_bytes))


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> int:
    data = json.dumps(payload, indent=2, sort_keys=False).encode("utf-8")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
    return len(data)


def fetch_starter_batch(
    out_dir: Path,
    *,
    rois: list[RoiDefinition] | None = None,
    starter_ids: tuple[str, ...] = STARTER_ROI_IDS,
    s1_roi_ids: tuple[str, ...] = DEFAULT_S1_ROI_IDS,
    chip_size: int = 256,
    write_files: bool = True,
) -> tuple[ChipManifestPayload, dict[str, RoiDetectionsPayload]]:
    """Fetch a compact, real starter bundle of 6-8 diverse ROIs (S2 + optional S1)."""
    all_rois = rois if rois is not None else build_roi_registry()
    roi_map = {r.roi_id: r for r in all_rois}
    now_utc = datetime.now(UTC).isoformat()

    pairs_by_roi: dict[str, list[ChipPair]] = {}
    chips_by_id: dict[str, ChipArtifact] = {}
    detections_by_roi: dict[str, RoiDetectionsPayload] = {}
    warnings: list[str] = []
    total_bytes = 0
    occluded_count = 0

    cdse_token: str | None = None
    if s1_roi_ids:
        try:
            cdse_token = _fetch_cdse_token()
            if cdse_token is None:
                warnings.append("CDSE OAuth token unavailable; skipping Sentinel-1 chips.")
        except Exception as exc:
            warnings.append(f"CDSE auth error ({type(exc).__name__}); skipping Sentinel-1 chips.")

    for roi_id in starter_ids:
        roi = roi_map.get(roi_id)
        if roi is None:
            warnings.append(f"Unknown starter ROI: {roi_id}")
            continue

        roi_pairs: list[ChipPair] = []
        roi_features: list[PhysicalFeatureRecord] = []
        roi_geojson: list[dict[str, object]] = []
        summary_counts: dict[str, int] = {}
        fallback_used: list[str] = []
        roi_occluded = False
        latest_acq: str | None = None
        latest_pub: str | None = None

        # --- Sentinel-2 L2A real bitemporal pair ---
        try:
            s2_items = search_earth_search_stac(
                roi.bbox, collection="sentinel-2-l2a", limit=30, lookback_days=120
            )
            picked = select_s2_pair(s2_items, min_gap_days=4)
            if picked is None:
                warnings.append(f"{roi_id}: insufficient Sentinel-2 items in 120d window.")
            else:
                prev_item, curr_item = picked
                prev_b = clip_s2_chip(prev_item, roi, out_dir, chip_size=chip_size)
                curr_b = clip_s2_chip(curr_item, roi, out_dir, chip_size=chip_size)
                total_bytes += prev_b.bytes_written + curr_b.bytes_written

                pair_valid, geom_note = validate_chip_pair_geometry(
                    prev_b.artifact, curr_b.artifact
                )
                rgb_prev = np.stack([prev_b.red, prev_b.green, prev_b.blue], axis=-1)
                rgb_curr = np.stack([curr_b.red, curr_b.green, curr_b.blue], axis=-1)
                both_valid = prev_b.valid_mask & curr_b.valid_mask
                is_occluded = bool(curr_b.artifact.optical_occluded)
                roi_occluded = is_occluded
                if is_occluded:
                    occluded_count += 1
                    fallback_used = list(CLOUD_FALLBACK_MODALITIES)

                diff_bytes = render_diff_webp(
                    rgb_prev, rgb_curr, occluded=is_occluded, valid_mask=both_valid
                )
                diff_path = out_dir / roi.roi_id / "s2_diff.webp"
                diff_sha = save_webp_with_sha256(diff_path, diff_bytes)
                total_bytes += len(diff_bytes)

                s2_pair = ChipPair(
                    roi_id=roi.roi_id,
                    sensor="OPTICAL_MSI",
                    pair_valid=pair_valid,
                    geometry_match_note=geom_note,
                    previous_chip=prev_b.artifact,
                    latest_chip=curr_b.artifact,
                    diff_overlay_path=str(diff_path.relative_to(out_dir)),
                    diff_sha256=diff_sha,
                    optical_occluded=is_occluded,
                    fallback_modalities=list(CLOUD_FALLBACK_MODALITIES) if is_occluded else [],
                )
                roi_pairs.append(s2_pair)
                chips_by_id[prev_b.artifact.chip_id] = prev_b.artifact
                chips_by_id[curr_b.artifact.chip_id] = curr_b.artifact
                latest_acq = curr_b.artifact.acquired_at_utc
                latest_pub = curr_b.artifact.published_at_utc

                # Physical detectors on latest S2 chip.
                ndwi = compute_ndwi_water_mask(
                    curr_b.green,
                    curr_b.nir,
                    gsd_m=curr_b.artifact.gsd_m,
                    valid_mask=curr_b.valid_mask,
                    occluded=is_occluded,
                )
                roi_features.append(
                    PhysicalFeatureRecord(
                        feature_id=f"{curr_b.artifact.chip_id}_ndwi",
                        roi_id=roi.roi_id,
                        chip_id=curr_b.artifact.chip_id,
                        detector_name="ndwi_water_mask",
                        observable_channel="water_fraction",
                        value=float(ndwi["water_fraction"]),
                        unit="fraction",
                        confidence=ndwi["confidence"],
                        physical_scale_note=str(ndwi["physical_scale_note"]),
                        acquired_at_utc=curr_b.artifact.acquired_at_utc,
                        published_at_utc=curr_b.artifact.published_at_utc,
                        source_sha256=curr_b.artifact.sha256,
                        locator=f"sentinel-2-l2a:{curr_b.artifact.item_id}:B03+B08",
                    )
                )

                swir = compute_swir_thermal_score(
                    curr_b.swir1,
                    curr_b.swir2,
                    baseline_swir=prev_b.swir2,
                    valid_mask=curr_b.valid_mask,
                    occluded=is_occluded,
                )
                roi_features.append(
                    PhysicalFeatureRecord(
                        feature_id=f"{curr_b.artifact.chip_id}_swir_thermal",
                        roi_id=roi.roi_id,
                        chip_id=curr_b.artifact.chip_id,
                        detector_name="swir_thermal_score",
                        observable_channel="swir_thermal_index",
                        value=float(swir["score"]),
                        unit="index_0_100",
                        z_score=swir["z_score"],
                        confidence=swir["confidence"],
                        physical_scale_note=str(swir["physical_scale_note"]),
                        acquired_at_utc=curr_b.artifact.acquired_at_utc,
                        published_at_utc=curr_b.artifact.published_at_utc,
                        source_sha256=curr_b.artifact.sha256,
                        locator=f"sentinel-2-l2a:{curr_b.artifact.item_id}:B11+B12",
                    )
                )
                summary_counts["swir_hotspots"] = int(swir["hotspot_pixels"])

                fp = compute_structural_footprint_change(
                    rgb_prev,
                    rgb_curr,
                    gsd_m=curr_b.artifact.gsd_m,
                    occluded=is_occluded,
                    bbox=roi.bbox,
                    valid_mask=both_valid,
                )
                roi_features.append(
                    PhysicalFeatureRecord(
                        feature_id=f"{curr_b.artifact.chip_id}_structural_change",
                        roi_id=roi.roi_id,
                        chip_id=curr_b.artifact.chip_id,
                        detector_name="structural_footprint_change",
                        observable_channel="changed_area_m2",
                        value=float(fp["changed_area_m2"]),
                        unit="m2",
                        confidence=fp["confidence"],
                        physical_scale_note=str(fp["physical_scale_note"]),
                        acquired_at_utc=curr_b.artifact.acquired_at_utc,
                        published_at_utc=curr_b.artifact.published_at_utc,
                        source_sha256=diff_sha,
                        locator=f"sentinel-2-l2a:{prev_b.artifact.item_id}->{curr_b.artifact.item_id}",
                    )
                )
                summary_counts["structural_polygons"] = int(fp["polygon_count"])
                roi_geojson.extend(fp["polygons_geojson"])

                if roi.has_large_tanks:
                    tank = compute_tank_shadow_proxy(
                        curr_b.red,
                        curr_b.nir,
                        has_large_tanks=True,
                        occluded=is_occluded,
                        gsd_m=curr_b.artifact.gsd_m,
                    )
                    if tank.get("fill_proxy_index") is not None:
                        roi_features.append(
                            PhysicalFeatureRecord(
                                feature_id=f"{curr_b.artifact.chip_id}_tank_shadow",
                                roi_id=roi.roi_id,
                                chip_id=curr_b.artifact.chip_id,
                                detector_name="tank_shadow_proxy",
                                observable_channel="tank_fill_proxy",
                                value=float(tank["fill_proxy_index"]),
                                unit="index_0_1",
                                confidence=tank["confidence"],
                                physical_scale_note=str(tank["physical_scale_note"]),
                                acquired_at_utc=curr_b.artifact.acquired_at_utc,
                                published_at_utc=curr_b.artifact.published_at_utc,
                                source_sha256=curr_b.artifact.sha256,
                                locator=f"sentinel-2-l2a:{curr_b.artifact.item_id}:B04+B08",
                            )
                        )
        except Exception as exc:
            warnings.append(f"{roi_id}: S2 fetch error ({type(exc).__name__}: {exc})")

        # --- Optional Sentinel-1 GRD real geometry-matched pair via CDSE ---
        if cdse_token is not None and roi_id in s1_roi_ids:
            try:
                s1_picked = _search_cdse_s1_matched_pair(cdse_token, roi.bbox)
                if s1_picked is None:
                    warnings.append(f"{roi_id}: no geometry-matched S1 pair found in 45d.")
                else:
                    s1_prev_item, s1_curr_item = s1_picked
                    s1_prev = _fetch_cdse_s1_chip(
                        cdse_token, s1_prev_item, roi, out_dir, chip_size=chip_size
                    )
                    s1_curr = _fetch_cdse_s1_chip(
                        cdse_token, s1_curr_item, roi, out_dir, chip_size=chip_size
                    )
                    if s1_prev is not None and s1_curr is not None:
                        total_bytes += s1_prev.bytes_written + s1_curr.bytes_written
                        pair_valid, geom_note = validate_chip_pair_geometry(
                            s1_prev.artifact, s1_curr.artifact
                        )
                        s1_delta = compute_sar_delta_sigma0(
                            s1_prev.vv_db,
                            s1_curr.vv_db,
                            s1_prev.artifact.relative_orbit,
                            s1_curr.artifact.relative_orbit,
                            s1_prev.artifact.pass_direction,
                            s1_curr.artifact.pass_direction,
                        )
                        s1_diff_bytes = render_sar_diff_webp(s1_prev.vv_db, s1_curr.vv_db)
                        s1_diff_path = out_dir / roi.roi_id / "s1_diff.webp"
                        s1_diff_sha = save_webp_with_sha256(s1_diff_path, s1_diff_bytes)
                        total_bytes += len(s1_diff_bytes)

                        cfar = compute_sar_cfar_vessels(s1_curr.vv_db, roi.bbox)
                        roi_pairs.append(
                            ChipPair(
                                roi_id=roi.roi_id,
                                sensor="SAR_C",
                                pair_valid=pair_valid,
                                geometry_match_note=geom_note,
                                previous_chip=s1_prev.artifact,
                                latest_chip=s1_curr.artifact,
                                diff_overlay_path=str(s1_diff_path.relative_to(out_dir)),
                                diff_sha256=s1_diff_sha,
                                optical_occluded=False,
                                fallback_modalities=[],
                            )
                        )
                        chips_by_id[s1_prev.artifact.chip_id] = s1_prev.artifact
                        chips_by_id[s1_curr.artifact.chip_id] = s1_curr.artifact
                        if "SAR_VV_VH" not in fallback_used and roi_occluded:
                            fallback_used.append("SAR_VV_VH")

                        roi_features.append(
                            PhysicalFeatureRecord(
                                feature_id=f"{s1_curr.artifact.chip_id}_sar_delta_sigma0",
                                roi_id=roi.roi_id,
                                chip_id=s1_curr.artifact.chip_id,
                                detector_name="sar_delta_sigma0",
                                observable_channel="sar_mean_delta_db",
                                value=float(s1_delta["mean_delta_db"]),
                                unit="dB",
                                confidence=s1_delta["confidence"],
                                physical_scale_note=(
                                    f"Geometry-matched S1 orbit={s1_delta['relative_orbit']} "
                                    f"dir={s1_delta['pass_direction']} delta-sigma0."
                                ),
                                acquired_at_utc=s1_curr.artifact.acquired_at_utc,
                                published_at_utc=s1_curr.artifact.published_at_utc,
                                source_sha256=s1_diff_sha,
                                locator=(
                                    f"sentinel-1-grd:{s1_prev.artifact.item_id}"
                                    f"->{s1_curr.artifact.item_id}"
                                ),
                            )
                        )
                        roi_features.append(
                            PhysicalFeatureRecord(
                                feature_id=f"{s1_curr.artifact.chip_id}_cfar_vessels",
                                roi_id=roi.roi_id,
                                chip_id=s1_curr.artifact.chip_id,
                                detector_name="sar_cfar_vessels",
                                observable_channel="vessel_count",
                                value=float(cfar["vessel_count"]),
                                unit="targets",
                                confidence=cfar["confidence"],
                                physical_scale_note=str(cfar["physical_scale_note"]),
                                acquired_at_utc=s1_curr.artifact.acquired_at_utc,
                                published_at_utc=s1_curr.artifact.published_at_utc,
                                source_sha256=s1_curr.artifact.sha256,
                                locator=f"sentinel-1-grd:{s1_curr.artifact.item_id}:VV",
                            )
                        )
                        summary_counts["sar_cfar_vessels"] = int(cfar["vessel_count"])
                        summary_counts["sar_dark_ships_unmatched"] = int(cfar["dark_ship_count"])
                        roi_geojson.extend(cfar["geojson_features"])
                    else:
                        warnings.append(f"{roi_id}: CDSE Process API returned empty S1 chip.")
            except Exception as exc:
                warnings.append(f"{roi_id}: CDSE S1 error ({type(exc).__name__}: {exc})")

        if roi_pairs:
            pairs_by_roi[roi_id] = roi_pairs
            det_payload = build_roi_detections_payload(
                roi_id=roi_id,
                generated_at_utc=now_utc,
                acquired_at_utc=latest_acq or roi_pairs[-1].latest_chip.acquired_at_utc,
                published_at_utc=latest_pub or roi_pairs[-1].latest_chip.published_at_utc,
                optical_occluded=roi_occluded,
                fallback_used=fallback_used,
                features=roi_features,
                geojson_features=roi_geojson,
                summary_counts=summary_counts,
                status="OK",
            )
            detections_by_roi[roi_id] = det_payload
            if write_files:
                total_bytes += _atomic_write_json(
                    out_dir / f"detections_{roi_id}.json",
                    det_payload.model_dump(),
                )

    manifest = ChipManifestPayload(
        generated_at_utc=now_utc,
        total_chips=len(chips_by_id),
        total_bytes=total_bytes,
        optical_occluded_count=occluded_count,
        status="OK" if pairs_by_roi else "NO_RECENT_PASS",
        pairs_by_roi=pairs_by_roi,
        chips_by_id=chips_by_id,
        warnings=warnings,
    )
    if write_files:
        # Write manifest last for atomic visibility.
        manifest_bytes = json.dumps(manifest.model_dump(), indent=2).encode("utf-8")
        out_dir.mkdir(parents=True, exist_ok=True)
        _atomic_write_json(out_dir / "chip_manifest.json", manifest.model_dump())
        _ = sha256_bytes(manifest_bytes)
    return (manifest, detections_by_roi)
