"""Scale-honest deterministic physical detectors for Neton v7 EO chips.

Explicit scientific constraints:
- ZERO car/truck/vehicle parking-lot counting detectors anywhere.
- Structural footprint change polygons strictly > 400 m^2.
- Tank shadow proxy runs ONLY when `has_large_tanks == True`, with honest
  confidence ("MEDIUM" or "LOW").
- SAR delta-sigma0 enforces identical relative orbit AND pass direction
  (`ASC` != `DESC`).
- Cloud-occluded scenes return explicit `OCCLUDED` status with zero
  interpolation of cloudy pixels.
"""

from __future__ import annotations

import math
from typing import Any, Literal

import numpy as np
from numpy.typing import NDArray
from scipy import ndimage
from shapely.geometry import Polygon

from pipeline.v7_orbital.contracts import (
    DetectionGeoJson,
    FeedStatus,
    PhysicalFeatureRecord,
    RoiDetectionsPayload,
)

FloatArray = NDArray[np.floating[Any]]
BoolArray = NDArray[np.bool_]


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlam = math.radians(lon2 - lon1)
    a = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dlam / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(1.0 - a, 0.0)))


def _pixel_to_lonlat(
    row: float,
    col: float,
    height: int,
    width: int,
    bbox: tuple[float, float, float, float],
) -> tuple[float, float]:
    min_lon, min_lat, max_lon, max_lat = bbox
    lon = min_lon + (col / max(width, 1)) * (max_lon - min_lon)
    lat = max_lat - (row / max(height, 1)) * (max_lat - min_lat)
    return (round(lon, 6), round(lat, 6))


def compute_ndwi_water_mask(
    green: FloatArray,
    nir: FloatArray,
    *,
    gsd_m: float = 10.0,
    threshold: float = 0.0,
    valid_mask: BoolArray | None = None,
    occluded: bool = False,
) -> dict[str, Any]:
    """Compute McFeeters NDWI `(Green - NIR) / (Green + NIR)` water extent."""
    if green.shape != nir.shape:
        raise ValueError(f"NDWI shape mismatch: {green.shape} vs {nir.shape}")
    if occluded:
        return {
            "water_fraction": 0.0,
            "water_area_km2": 0.0,
            "valid_fraction": 0.0,
            "mask": np.zeros(green.shape, dtype=bool),
            "confidence": "OCCLUDED",
            "occluded": True,
            "physical_scale_note": "Skipped due to optical cloud occlusion (>40% cloud).",
        }

    g = np.asarray(green, dtype=np.float32)
    n = np.asarray(nir, dtype=np.float32)
    denom = g + n
    valid = np.isfinite(g) & np.isfinite(n) & (denom > 1e-4)
    if valid_mask is not None:
        valid = valid & valid_mask

    ndwi = np.zeros_like(g, dtype=np.float32)
    ndwi[valid] = (g[valid] - n[valid]) / denom[valid]
    water_mask: BoolArray = valid & (ndwi > threshold)

    n_valid = int(np.count_nonzero(valid))
    n_water = int(np.count_nonzero(water_mask))
    total_px = max(green.size, 1)
    water_fraction = float(n_water / n_valid) if n_valid > 0 else 0.0
    water_area_km2 = float((n_water * gsd_m * gsd_m) / 1_000_000.0)
    confidence: Literal["HIGH", "MEDIUM", "LOW", "OCCLUDED"] = (
        "HIGH" if n_valid / total_px >= 0.7 else "MEDIUM"
    )
    return {
        "water_fraction": round(water_fraction, 5),
        "water_area_km2": round(water_area_km2, 4),
        "valid_fraction": round(float(n_valid / total_px), 4),
        "mask": water_mask,
        "confidence": confidence,
        "occluded": False,
        "physical_scale_note": f"NDWI>{threshold:.2f} at ~{gsd_m:.1f}m effective chip GSD.",
    }


def compute_swir_thermal_score(
    swir1: FloatArray,
    swir2: FloatArray,
    baseline_swir: FloatArray | float | None = None,
    *,
    valid_mask: BoolArray | None = None,
    occluded: bool = False,
) -> dict[str, Any]:
    """Compute SWIR industrial heat / flaring proxy from B11 (1.6um) & B12 (2.2um)."""
    if swir1.shape != swir2.shape:
        raise ValueError(f"SWIR shape mismatch: {swir1.shape} vs {swir2.shape}")
    if occluded:
        return {
            "score": 0.0,
            "max_b12": 0.0,
            "mean_b12": 0.0,
            "hotspot_fraction": 0.0,
            "hotspot_pixels": 0,
            "z_score": None,
            "confidence": "OCCLUDED",
            "occluded": True,
            "physical_scale_note": "Skipped due to optical cloud occlusion (>40% cloud).",
        }

    b11 = np.asarray(swir1, dtype=np.float32)
    b12 = np.asarray(swir2, dtype=np.float32)
    valid = np.isfinite(b11) & np.isfinite(b12)
    if valid_mask is not None:
        valid = valid & valid_mask

    if int(np.count_nonzero(valid)) < 16:
        return {
            "score": 0.0,
            "max_b12": 0.0,
            "mean_b12": 0.0,
            "hotspot_fraction": 0.0,
            "hotspot_pixels": 0,
            "z_score": None,
            "confidence": "LOW",
            "occluded": False,
            "physical_scale_note": "Insufficient valid SWIR pixels inside ROI.",
        }

    # Physical flaring/thermal proxy: B12 excess relative to B11 + absolute saturation tail.
    excess = b12 - b11
    ratio = b12 / np.maximum(b11, 0.02)
    hot_mask = valid & (((b12 > 0.55) & (excess > 0.12)) | ((b12 > 0.75) & (ratio > 1.20)))

    vals_b12 = b12[valid]
    med_b12 = float(np.median(vals_b12))
    std_b12 = float(np.std(vals_b12))
    p99_b12 = float(np.percentile(vals_b12, 99.0))
    max_b12 = float(np.max(vals_b12))
    n_valid = int(np.count_nonzero(valid))
    n_hot = int(np.count_nonzero(hot_mask))

    z_score: float | None = None
    if isinstance(baseline_swir, np.ndarray) and baseline_swir.shape == b12.shape:
        b_valid = valid & np.isfinite(baseline_swir)
        if int(np.count_nonzero(b_valid)) >= 16:
            diff = b12[b_valid] - baseline_swir[b_valid]
            b_std = max(float(np.std(baseline_swir[b_valid])), 0.02)
            z_score = round(float(np.percentile(diff, 99.0) / b_std), 3)
    elif isinstance(baseline_swir, (int, float)):
        z_score = round(float((p99_b12 - float(baseline_swir)) / max(std_b12, 0.02)), 3)
    else:
        z_score = round(float((p99_b12 - med_b12) / max(std_b12, 0.02)), 3)

    # Bounded 0..100 composite thermal/flaring index.
    score = float(np.clip((max_b12 - 0.25) * 80.0 + (n_hot / max(n_valid, 1)) * 2500.0, 0.0, 100.0))
    return {
        "score": round(score, 3),
        "max_b12": round(max_b12, 4),
        "mean_b12": round(float(np.mean(vals_b12)), 4),
        "hotspot_fraction": round(float(n_hot / max(n_valid, 1)), 5),
        "hotspot_pixels": n_hot,
        "z_score": z_score,
        "confidence": "MEDIUM" if n_hot > 0 else "LOW",
        "occluded": False,
        "physical_scale_note": (
            "S2 B11/B12 (20m native) flaring/heat proxy; no sub-pixel temp claim."
        ),
    }


def compute_structural_footprint_change(
    rgb_prev: FloatArray,
    rgb_curr: FloatArray,
    gsd_m: float,
    *,
    occluded: bool = False,
    bbox: tuple[float, float, float, float] | None = None,
    valid_mask: BoolArray | None = None,
    min_area_m2: float = 400.0,
    delta_threshold: float = 0.14,
    max_polygons: int = 40,
) -> dict[str, Any]:
    """Detect macro construction/earthworks polygons strictly > 400 m^2.

    Excludes fine-grained noise and never counts small objects/vehicles.
    """
    if rgb_prev.shape != rgb_curr.shape:
        raise ValueError(f"Shape mismatch: {rgb_prev.shape} vs {rgb_curr.shape}")
    if occluded:
        return {
            "changed_area_m2": 0.0,
            "changed_fraction": 0.0,
            "polygon_count": 0,
            "polygons_geojson": [],
            "confidence": "OCCLUDED",
            "occluded": True,
            "physical_scale_note": "Skipped due to optical cloud occlusion (>40% cloud).",
        }

    h, w, _ = rgb_curr.shape
    px_area_m2 = float(gsd_m * gsd_m)
    min_pixels = max(1, math.floor(min_area_m2 / max(px_area_m2, 1e-4)) + 1)

    diff = np.linalg.norm(
        np.nan_to_num(rgb_curr - rgb_prev, nan=0.0, posinf=0.0, neginf=0.0), axis=-1
    )
    finite_mask = np.all(np.isfinite(rgb_prev), axis=-1) & np.all(np.isfinite(rgb_curr), axis=-1)
    if valid_mask is not None:
        finite_mask = finite_mask & valid_mask

    raw_mask = finite_mask & (diff >= delta_threshold)
    labeled, n_comp = ndimage.label(raw_mask)
    if n_comp == 0:
        return {
            "changed_area_m2": 0.0,
            "changed_fraction": 0.0,
            "polygon_count": 0,
            "polygons_geojson": [],
            "confidence": "MEDIUM",
            "occluded": False,
            "physical_scale_note": f"Macro footprint filter strictly > {min_area_m2:.0f} m2.",
        }

    sizes = ndimage.sum(raw_mask, labeled, index=range(1, n_comp + 1))
    keep_rows: list[tuple[float, int, tuple[int, int, int, int], float]] = []
    changed_px_total = 0

    for comp_id, count_val in enumerate(sizes, start=1):
        px_count = int(count_val)
        area_m2 = px_count * px_area_m2
        if px_count < min_pixels or area_m2 <= min_area_m2:
            continue
        changed_px_total += px_count
        ys, xs = np.nonzero(labeled == comp_id)
        r0, r1 = int(ys.min()), int(ys.max()) + 1
        c0, c1 = int(xs.min()), int(xs.max()) + 1
        mean_mag = float(np.mean(diff[labeled == comp_id]))
        keep_rows.append((area_m2, comp_id, (r0, c0, r1, c1), mean_mag))

    keep_rows.sort(key=lambda item: item[0], reverse=True)
    polygons_geojson: list[dict[str, Any]] = []
    use_bbox = bbox if bbox is not None else (-1.0, -1.0, 1.0, 1.0)
    for idx, (area_m2, comp_id, (r0, c0, r1, c1), mean_mag) in enumerate(keep_rows[:max_polygons]):
        p0 = _pixel_to_lonlat(r0, c0, h, w, use_bbox)
        p1 = _pixel_to_lonlat(r0, c1, h, w, use_bbox)
        p2 = _pixel_to_lonlat(r1, c1, h, w, use_bbox)
        p3 = _pixel_to_lonlat(r1, c0, h, w, use_bbox)
        poly = Polygon([p0, p1, p2, p3, p0])
        polygons_geojson.append(
            {
                "type": "Feature",
                "geometry": {
                    "type": "Polygon",
                    "coordinates": [[[float(x), float(y)] for x, y in poly.exterior.coords]],
                },
                "properties": {
                    "feature_type": "structural_footprint_change",
                    "component_id": int(comp_id),
                    "rank": idx + 1,
                    "area_m2": round(area_m2, 1),
                    "mean_spectral_delta": round(mean_mag, 4),
                    "gsd_m": round(gsd_m, 2),
                },
            }
        )

    n_valid = max(int(np.count_nonzero(finite_mask)), 1)
    return {
        "changed_area_m2": round(float(changed_px_total * px_area_m2), 1),
        "changed_fraction": round(float(changed_px_total / n_valid), 5),
        "polygon_count": len(keep_rows),
        "polygons_geojson": polygons_geojson,
        "confidence": "MEDIUM" if keep_rows else "LOW",
        "occluded": False,
        "physical_scale_note": (
            f"Macro construction/earthworks polygons strictly > {min_area_m2:.0f} m2 "
            f"(GSD={gsd_m:.1f}m); excludes vehicles/small objects."
        ),
    }


def compute_tank_shadow_proxy(
    red: FloatArray,
    nir: FloatArray,
    has_large_tanks: bool,
    *,
    occluded: bool = False,
    gsd_m: float = 10.0,
) -> dict[str, Any]:
    """Floating-roof crude tank shadow proxy (ONLY when `has_large_tanks=True`).

    Always reports honest confidence ("MEDIUM" or "LOW"), never "HIGH".
    """
    if not has_large_tanks:
        return {
            "status": "SKIPPED",
            "reason": "roi.has_large_tanks is False; tank shadow proxy disabled.",
            "shadow_fraction": None,
            "fill_proxy_index": None,
            "confidence": "LOW",
            "occluded": occluded,
            "physical_scale_note": "Not applicable to ROIs without >=40m floating-roof tanks.",
        }
    if occluded:
        return {
            "status": "OCCLUDED",
            "reason": "optical_occluded=True; tank shadow ratio cannot be computed under clouds.",
            "shadow_fraction": None,
            "fill_proxy_index": None,
            "confidence": "OCCLUDED",
            "occluded": True,
            "physical_scale_note": "Skipped due to optical cloud occlusion (>40% cloud).",
        }
    if red.shape != nir.shape:
        raise ValueError(f"Tank shadow band shape mismatch: {red.shape} vs {nir.shape}")

    r = np.asarray(red, dtype=np.float32)
    n = np.asarray(nir, dtype=np.float32)
    valid = np.isfinite(r) & np.isfinite(n)
    if int(np.count_nonzero(valid)) < 64:
        return {
            "status": "INSUFFICIENT_PIXELS",
            "reason": "Fewer than 64 valid pixels for tank shadow proxy.",
            "shadow_fraction": None,
            "fill_proxy_index": None,
            "confidence": "LOW",
            "occluded": False,
            "physical_scale_note": "Low-resolution 10m proxy requires large tank farms.",
        }

    # Bright flat roof candidates vs adjacent dark interior shadow crescents.
    albedo = 0.5 * (r + n)
    p15 = float(np.percentile(albedo[valid], 15.0))
    p80 = float(np.percentile(albedo[valid], 80.0))
    dark_mask = valid & (albedo < min(0.09, p15 + 0.015)) & (n < 0.14)
    bright_mask = valid & (albedo > max(0.20, p80))
    near_bright = ndimage.binary_dilation(bright_mask, iterations=2)
    shadow_adj = dark_mask & near_bright

    n_valid = int(np.count_nonzero(valid))
    shadow_frac = float(np.count_nonzero(shadow_adj) / max(n_valid, 1))
    # Lower interior crescent shadow adjacent to bright tank walls suggests higher floating roof.
    fill_proxy = float(np.clip(1.0 - (shadow_frac * 8.0), 0.0, 1.0))
    confidence: Literal["MEDIUM", "LOW"] = "MEDIUM" if gsd_m <= 20.0 else "LOW"
    return {
        "status": "OK",
        "reason": "",
        "shadow_fraction": round(shadow_frac, 5),
        "fill_proxy_index": round(fill_proxy, 4),
        "confidence": confidence,
        "occluded": False,
        "physical_scale_note": (
            f"10-20m optical shadow proxy ({gsd_m:.1f}m GSD) for >=40m floating-roof tanks; "
            "requires sun-elevation normalization for volumetric claims."
        ),
    }


def compute_sar_delta_sigma0(
    vv_prev_db: FloatArray,
    vv_curr_db: FloatArray,
    prev_orbit: int | None,
    curr_orbit: int | None,
    prev_dir: str,
    curr_dir: str,
    *,
    change_threshold_db: float = 3.0,
) -> dict[str, Any]:
    """Compute SAR delta-sigma0 backscatter change with strict geometry matching."""
    p_dir = prev_dir.upper().strip()
    c_dir = curr_dir.upper().strip()
    if prev_orbit is None or curr_orbit is None or prev_orbit != curr_orbit or p_dir != c_dir:
        raise ValueError(
            "SAR geometry mismatch: "
            f"prev=(orbit={prev_orbit}, dir={p_dir}) vs curr=(orbit={curr_orbit}, dir={c_dir})"
        )
    if vv_prev_db.shape != vv_curr_db.shape:
        raise ValueError(f"SAR array shape mismatch: {vv_prev_db.shape} vs {vv_curr_db.shape}")

    valid = np.isfinite(vv_prev_db) & np.isfinite(vv_curr_db)
    if int(np.count_nonzero(valid)) == 0:
        return {
            "mean_delta_db": 0.0,
            "median_delta_db": 0.0,
            "std_delta_db": 0.0,
            "pos_change_fraction": 0.0,
            "neg_change_fraction": 0.0,
            "relative_orbit": curr_orbit,
            "pass_direction": c_dir,
            "confidence": "LOW",
        }

    delta = (vv_curr_db[valid] - vv_prev_db[valid]).astype(np.float32)
    return {
        "mean_delta_db": round(float(np.mean(delta)), 4),
        "median_delta_db": round(float(np.median(delta)), 4),
        "std_delta_db": round(float(np.std(delta)), 4),
        "pos_change_fraction": round(float(np.mean(delta >= change_threshold_db)), 5),
        "neg_change_fraction": round(float(np.mean(delta <= -change_threshold_db)), 5),
        "relative_orbit": curr_orbit,
        "pass_direction": c_dir,
        "confidence": "HIGH",
    }


def compute_sar_cfar_vessels(
    vv_db: FloatArray,
    roi_bbox: tuple[float, float, float, float],
    ais_points: list[tuple[float, float]] | None = None,
    *,
    guard_cells: int = 2,
    bg_cells: int = 5,
    k_sigma: float = 4.5,
    min_vv_db: float = -8.0,
    match_tolerance_m: float = 500.0,
    max_targets: int = 80,
) -> dict[str, Any]:
    """2D Cell-Averaging CFAR metallic target detector for Sentinel-1 C-band VV."""
    arr = np.asarray(vv_db, dtype=np.float32)
    h, w = arr.shape
    valid = np.isfinite(arr)
    filled = np.nan_to_num(arr, nan=-25.0)

    outer_sz = 2 * (guard_cells + bg_cells) + 1
    inner_sz = 2 * guard_cells + 1
    kernel = np.ones((outer_sz, outer_sz), dtype=np.float32)
    g0 = bg_cells
    g1 = bg_cells + inner_sz
    kernel[g0:g1, g0:g1] = 0.0
    k_sum = float(np.sum(kernel))

    bg_mean = ndimage.convolve(filled, kernel / k_sum, mode="nearest")
    bg_sq = ndimage.convolve(filled * filled, kernel / k_sum, mode="nearest")
    bg_std = np.sqrt(np.maximum(bg_sq - bg_mean * bg_mean, 1.0))

    # Suppress land clutter via coarse local background ceiling (water is typically < -12 dB).
    sea_bg_ok = bg_mean < -10.5
    detect_mask = valid & sea_bg_ok & (arr >= min_vv_db) & (arr > (bg_mean + k_sigma * bg_std))

    labeled, n_comp = ndimage.label(detect_mask)
    targets: list[dict[str, Any]] = []
    geojson_features: list[dict[str, Any]] = []
    dark_count = 0
    matched_count = 0
    ais_list = ais_points or []

    for comp_id in range(1, n_comp + 1):
        ys, xs = np.nonzero(labeled == comp_id)
        if ys.size == 0 or ys.size > 40:
            # Skip huge coastal crane/building returns > 40 chip pixels.
            continue
        vals = arr[ys, xs]
        peak_idx = int(np.argmax(vals))
        row_f = float(np.mean(ys))
        col_f = float(np.mean(xs))
        peak_db = float(vals[peak_idx])
        lon, lat = _pixel_to_lonlat(row_f, col_f, h, w, roi_bbox)

        min_dist_m: float | None = None
        for a_lat, a_lon in ais_list:
            d = _haversine_m(lat, lon, a_lat, a_lon)
            if min_dist_m is None or d < min_dist_m:
                min_dist_m = d

        is_ais_matched = min_dist_m is not None and min_dist_m <= match_tolerance_m
        dark_ship = not is_ais_matched
        if dark_ship:
            dark_count += 1
        else:
            matched_count += 1

        targets.append(
            {
                "row": round(row_f, 2),
                "col": round(col_f, 2),
                "lat": lat,
                "lon": lon,
                "peak_vv_db": round(peak_db, 2),
                "pixel_count": int(ys.size),
                "nearest_ais_m": round(min_dist_m, 1) if min_dist_m is not None else None,
                "dark_ship": dark_ship,
            }
        )

    targets.sort(key=lambda t: float(t["peak_vv_db"]), reverse=True)
    targets = targets[:max_targets]

    for idx, t in enumerate(targets, start=1):
        geojson_features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [t["lon"], t["lat"]]},
                "properties": {
                    "feature_type": "sar_cfar_vessel",
                    "rank": idx,
                    "peak_vv_db": t["peak_vv_db"],
                    "pixel_count": t["pixel_count"],
                    "dark_ship": t["dark_ship"],
                    "nearest_ais_m": t["nearest_ais_m"],
                },
            }
        )

    return {
        "vessel_count": len(targets),
        "dark_ship_count": sum(1 for t in targets if t["dark_ship"]),
        "ais_matched_count": sum(1 for t in targets if not t["dark_ship"]),
        "ais_available": bool(ais_list),
        "targets": targets,
        "geojson_features": geojson_features,
        "confidence": "HIGH" if ais_list else "MEDIUM",
        "physical_scale_note": (
            f"2D CA-CFAR (k={k_sigma:.1f} sigma, AIS tolerance={match_tolerance_m:.0f}m) on "
            "S1 C-band VV backscatter; dark_ship flag requires AIS feed coverage to interpret."
        ),
    }


def compute_firms_thermal_stats(
    firms_rows: list[dict[str, Any]],
    roi_bbox: tuple[float, float, float, float],
    *,
    baseline_frp_mw: float | None = None,
    baseline_std_mw: float | None = None,
) -> dict[str, Any]:
    """Aggregate NASA FIRMS VIIRS thermal/flaring FRP statistics inside ROI bbox."""
    min_lon, min_lat, max_lon, max_lat = roi_bbox
    hits: list[float] = []
    for row in firms_rows:
        try:
            lat = float(row.get("latitude", row.get("lat", 999.0)))
            lon = float(row.get("longitude", row.get("lon", 999.0)))
            frp = float(row.get("frp", 0.0))
        except (TypeError, ValueError):
            continue
        if min_lon <= lon <= max_lon and min_lat <= lat <= max_lat:
            hits.append(frp)

    count = len(hits)
    total_frp = float(sum(hits))
    max_frp = float(max(hits)) if hits else 0.0
    z_score: float | None = None
    if baseline_frp_mw is not None:
        denom = max(float(baseline_std_mw) if baseline_std_mw else 10.0, 1.0)
        z_score = round((total_frp - baseline_frp_mw) / denom, 3)

    return {
        "hotspot_count": count,
        "total_frp_mw": round(total_frp, 3),
        "max_frp_mw": round(max_frp, 3),
        "z_score": z_score,
        "confidence": "HIGH" if count > 0 else "LOW",
        "physical_scale_note": "VIIRS 375m sub-daily active fire / gas-flaring radiative power.",
    }


def compute_no2_plume_zscore(
    no2_grid: FloatArray,
    baseline_grid: FloatArray,
) -> dict[str, Any]:
    """Compute Sentinel-5P TROPOMI NO2 tropospheric column plume z-score."""
    if no2_grid.shape != baseline_grid.shape:
        raise ValueError(f"NO2 grid shape mismatch: {no2_grid.shape} vs {baseline_grid.shape}")
    valid = np.isfinite(no2_grid) & np.isfinite(baseline_grid)
    if int(np.count_nonzero(valid)) == 0:
        return {
            "mean_no2": 0.0,
            "baseline_mean_no2": 0.0,
            "z_score": 0.0,
            "confidence": "LOW",
            "physical_scale_note": "No valid TROPOMI NO2 pixels available.",
        }
    cur = no2_grid[valid].astype(np.float64)
    base = baseline_grid[valid].astype(np.float64)
    base_mean = float(np.mean(base))
    base_std = max(float(np.std(base)), 1e-6)
    cur_mean = float(np.mean(cur))
    z_score = float((cur_mean - base_mean) / base_std)
    return {
        "mean_no2": round(cur_mean, 6),
        "baseline_mean_no2": round(base_mean, 6),
        "z_score": round(z_score, 3),
        "confidence": "MEDIUM",
        "physical_scale_note": "TROPOMI ~3.5x5.5km tropospheric NO2 plume proxy (cloud-tolerant).",
    }


def build_roi_detections_payload(
    *,
    roi_id: str,
    generated_at_utc: str,
    acquired_at_utc: str | None,
    published_at_utc: str | None,
    optical_occluded: bool,
    fallback_used: list[str],
    features: list[PhysicalFeatureRecord],
    geojson_features: list[dict[str, object]],
    summary_counts: dict[str, int],
    status: FeedStatus = "OK",
) -> RoiDetectionsPayload:
    """Assemble a schema-validated `RoiDetectionsPayload`."""
    return RoiDetectionsPayload(
        roi_id=roi_id,
        generated_at_utc=generated_at_utc,
        acquired_at_utc=acquired_at_utc,
        published_at_utc=published_at_utc,
        optical_occluded=optical_occluded,
        fallback_used=fallback_used,
        physical_features=features,
        summary_counts=summary_counts,
        geojson=DetectionGeoJson(features=geojson_features),
        status=status,
    )
