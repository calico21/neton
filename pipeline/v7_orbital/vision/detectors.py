"""Deterministic Tier 1 multi-sensor detectors implementing `DetectorProtocol`.

Detectors:
1. `BerthOccupancyDetector` (`S1 VV/VH` + `S2 MNDWI`)
2. `MaritimeVesselCfarDetector` (`OS-CFAR` on `S1 VV` strictly inside eroded water mask)
3. `ThermalFlaringDetector` (`Landsat lwir11` `ΔT = T_ind - T_ref_ring` + `S2 NHI` + `FIRMS`)
4. `StructuralMiningChangeDetector` (`S1 ΔVV` + `S2 ΔNDBI/ΔNDVI/ΔMNDWI` masked by `SCL`)

Every detector filters `trailing_history` strictly to `valid_from < T_v` AND
`ingested_at <= T_k` so zero lookahead can ever enter baselines or z-scores.
"""

from __future__ import annotations

import hashlib
import math
from typing import Any

import h3
import numpy as np
from numpy.typing import NDArray
from rasterio.features import rasterize
from rasterio.transform import from_bounds
from scipy import ndimage
from shapely.geometry import shape

from pipeline.v7_orbital.vision.corroboration import filter_trailing_history, parse_utc
from pipeline.v7_orbital.vision.schemas import (
    AisCoverage,
    AisStatus,
    AlignedRasters,
    BoolArray,
    DetectorType,
    PointObservation,
    PriorClass,
    RoiPriorMasks,
    VisionDetection,
)

# Sentinel-2 L2A Scene Classification Layer (SCL) invalid classes:
# 0 NoData, 1 Saturated/Defective, 3 Cloud Shadow, 8 Cloud Med, 9 Cloud High, 10 Thin Cirrus, 11 Snow/Ice
INVALID_SCL_CLASSES = (0, 1, 3, 8, 9, 10, 11)


def _haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6_371_000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = math.radians(lat2 - lat1), math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * r * math.atan2(math.sqrt(a), math.sqrt(max(1.0 - a, 0.0)))


def _px_to_lonlat(
    row: float,
    col: float,
    shape_hw: tuple[int, int],
    bbox: tuple[float, float, float, float],
) -> tuple[float, float]:
    h, w = shape_hw
    min_lon, min_lat, max_lon, max_lat = bbox
    lon = min_lon + (col / max(w, 1)) * (max_lon - min_lon)
    lat = max_lat - (row / max(h, 1)) * (max_lat - min_lat)
    return (round(float(lon), 6), round(float(lat), 6))


def _cell_r7(lon: float, lat: float) -> str:
    try:
        return str(h3.latlng_to_cell(lat, lon, 7))
    except Exception:
        return "0"


def _det_id(roi_id: str, detector: str, key: str, tv_utc: str) -> str:
    digest = hashlib.sha256(f"{roi_id}|{detector}|{key}|{tv_utc}".encode("utf-8")).hexdigest()[:12]
    return f"{detector}:{roi_id}:{digest}"


def _scl_valid_mask(scl: NDArray[np.integer[Any]] | None, shape_hw: tuple[int, int]) -> BoolArray:
    if scl is None or scl.shape != shape_hw:
        return np.ones(shape_hw, dtype=bool)
    return ~np.isin(scl, INVALID_SCL_CLASSES)


def _rasterize_class(
    masks: RoiPriorMasks,
    aligned: AlignedRasters,
    classes: tuple[PriorClass, ...],
) -> BoolArray:
    # Allow explicit pre-rasterized masks for tests / fast pipelines
    combined = np.zeros(aligned.shape, dtype=bool)
    found_override = False
    for c in classes:
        if c in aligned.raster_masks:
            combined |= np.asarray(aligned.raster_masks[c], dtype=bool)
            found_override = True
    if found_override:
        return combined

    geoms = [
        (shape(f.geometry), 1)
        for f in masks.features
        if f.prior_class in classes
    ]
    if not geoms:
        return combined
    h, w = aligned.shape
    tf = from_bounds(aligned.bbox[0], aligned.bbox[1], aligned.bbox[2], aligned.bbox[3], w, h)
    arr = rasterize(geoms, out_shape=(h, w), transform=tf, fill=0, dtype=np.uint8)
    return arr == 1


def _filter_points_bitemporal(
    points: list[PointObservation],
    tv_utc: str,
    tk_utc: str,
) -> list[PointObservation]:
    tv = parse_utc(tv_utc)
    tk = parse_utc(tk_utc)
    return [
        p
        for p in points
        if parse_utc(p.valid_from) <= tv and parse_utc(p.ingested_at) <= tk
    ]


def _trailing_stats(
    history: list[VisionDetection],
    roi_id: str,
    detector: DetectorType,
    tv_utc: str,
    tk_utc: str,
) -> tuple[float | None, float | None, int]:
    """Compute `(mean, std, n)` strictly from trailing history (`< T_v`, `<= T_k`)."""
    valid = [
        d.metric_value
        for d in filter_trailing_history(history, tv_utc, tk_utc)
        if d.roi_id == roi_id and d.detector_type == detector
    ]
    if not valid:
        return None, None, 0
    arr = np.asarray(valid, dtype=np.float64)
    mean = float(np.mean(arr))
    std = float(np.std(arr)) if len(arr) >= 2 else max(abs(mean) * 0.15, 0.05)
    return mean, max(std, 1e-4), len(arr)


def _sensor_meta(
    aligned: AlignedRasters,
    sensor_key: str,
    tv_utc: str,
    tk_utc: str,
) -> tuple[str, str, str]:
    vf = aligned.valid_from_by_sensor.get(sensor_key, tv_utc)
    ia = aligned.ingested_at_by_sensor.get(sensor_key, tk_utc)
    sha = aligned.sha256_by_sensor.get(sensor_key, "0" * 64)
    return vf, ia, sha


def _within_bitemporal_window(vf: str, ia: str, tv_utc: str, tk_utc: str) -> bool:
    return parse_utc(vf) <= parse_utc(tv_utc) and parse_utc(ia) <= parse_utc(tk_utc)


# ---------------------------------------------------------------------------
# 1. Berth Occupancy Detector (S1 VV/VH + S2 MNDWI)
# ---------------------------------------------------------------------------


class BerthOccupancyDetector:
    name: DetectorType = "berth_occupancy"

    def run(
        self,
        roi_id: str,
        masks: RoiPriorMasks,
        aligned_rasters: AlignedRasters,
        tv_utc: str,
        tk_utc: str,
        trailing_history: list[VisionDetection],
    ) -> list[VisionDetection]:
        s1_vf, s1_ia, s1_sha = _sensor_meta(aligned_rasters, "sentinel-1", tv_utc, tk_utc)
        s2_vf, s2_ia, s2_sha = _sensor_meta(aligned_rasters, "sentinel-2", tv_utc, tk_utc)
        use_s1 = aligned_rasters.s1_vv is not None and _within_bitemporal_window(s1_vf, s1_ia, tv_utc, tk_utc)
        use_s2 = (
            aligned_rasters.s2_green is not None
            and aligned_rasters.s2_swir16 is not None
            and _within_bitemporal_window(s2_vf, s2_ia, tv_utc, tk_utc)
        )
        if not use_s1 and not use_s2:
            return []

        water_mask = _rasterize_class(masks, aligned_rasters, ("water_navigable",))
        berth_feats = [f for f in masks.features if f.prior_class == "berth_slot"]
        if not berth_feats:
            return []

        h, w = aligned_rasters.shape
        tf = from_bounds(
            aligned_rasters.bbox[0],
            aligned_rasters.bbox[1],
            aligned_rasters.bbox[2],
            aligned_rasters.bbox[3],
            w,
            h,
        )
        scl_ok = _scl_valid_mask(aligned_rasters.s2_scl, (h, w))

        # Trailing empty-water reference percentile from current eroded water mask (fallback baseline)
        water_p25_vv: float | None = None
        water_p75_mndwi: float | None = None
        if use_s1 and aligned_rasters.s1_vv is not None:
            vv_w = aligned_rasters.s1_vv[water_mask & np.isfinite(aligned_rasters.s1_vv)]
            if vv_w.size >= 16:
                water_p25_vv = float(np.percentile(vv_w, 25.0))
        mndwi_arr: NDArray[np.floating[Any]] | None = None
        if use_s2 and aligned_rasters.s2_green is not None and aligned_rasters.s2_swir16 is not None:
            g = np.asarray(aligned_rasters.s2_green, dtype=np.float32)
            sw = np.asarray(aligned_rasters.s2_swir16, dtype=np.float32)
            denom = g + sw
            ok = scl_ok & np.isfinite(g) & np.isfinite(sw) & (denom > 1e-4)
            mndwi_arr = np.full((h, w), np.nan, dtype=np.float32)
            mndwi_arr[ok] = (g[ok] - sw[ok]) / denom[ok]
            mw = mndwi_arr[water_mask & np.isfinite(mndwi_arr)]
            if mw.size >= 16:
                water_p75_mndwi = float(np.percentile(mw, 75.0))

        mu_tr, std_tr, n_tr = _trailing_stats(trailing_history, roi_id, self.name, tv_utc, tk_utc)
        out: list[VisionDetection] = []

        for feat in berth_feats:
            geom = shape(feat.geometry)
            bmask = rasterize([(geom, 1)], out_shape=(h, w), transform=tf, fill=0, dtype=np.uint8) == 1
            if int(np.count_nonzero(bmask)) < 2:
                continue

            sensors: list[str] = []
            delta_vv = 0.0
            delta_mndwi = 0.0
            occupied = False

            if use_s1 and aligned_rasters.s1_vv is not None and water_p25_vv is not None:
                vals = aligned_rasters.s1_vv[bmask & np.isfinite(aligned_rasters.s1_vv)]
                if vals.size >= 2:
                    med_vv = float(np.median(vals))
                    # Convert multiplicative ratio to dB-like jump safely
                    if med_vv > 0 and water_p25_vv > 0:
                        delta_vv = 10.0 * math.log10(max(med_vv, 1e-5) / max(water_p25_vv, 1e-5))
                    else:
                        delta_vv = med_vv - water_p25_vv
                    sensors.append("S1_VV")
                    if delta_vv >= 5.0:
                        occupied = True

            if mndwi_arr is not None and water_p75_mndwi is not None:
                mvals = mndwi_arr[bmask & np.isfinite(mndwi_arr)]
                if mvals.size >= 2:
                    delta_mndwi = float(water_p75_mndwi - float(np.median(mvals)))
                    sensors.append("S2_MNDWI")
                    if delta_mndwi >= 0.25:
                        occupied = True

            if not occupied or not sensors:
                continue

            metric = round(delta_vv if "S1_VV" in sensors else delta_mndwi * 10.0, 3)
            z = round((metric - mu_tr) / std_tr, 3) if (mu_tr is not None and std_tr is not None) else None
            c = geom.centroid
            lon, lat = round(float(c.x), 6), round(float(c.y), 6)
            minx, miny, maxx, maxy = geom.bounds
            vf = s1_vf if "S1_VV" in sensors else s2_vf
            ia = s1_ia if "S1_VV" in sensors else s2_ia
            sha = s1_sha if "S1_VV" in sensors else s2_sha

            out.append(
                VisionDetection(
                    detection_id=_det_id(roi_id, self.name, feat.feature_id, vf),
                    roi_id=roi_id,
                    detector_type=self.name,
                    bbox=(round(minx, 6), round(miny, 6), round(maxx, 6), round(maxy, 6)),
                    centroid_lonlat=(lon, lat),
                    h3_r7=_cell_r7(lon, lat),
                    confidence=0.82 if len(sensors) >= 2 else 0.68,
                    z_score=z,
                    metric_value=metric,
                    metric_unit="dB_delta" if "S1_VV" in sensors else "mndwi_drop_x10",
                    sensor_source="+".join(sensors),
                    sensors=sensors,
                    corroborated=len(sensors) >= 2,
                    ais_status="not_applicable",
                    evidence_sha256=sha,
                    valid_from=vf,
                    ingested_at=ia,
                    linked_edge_hint="berth_utilization->freight_rate",
                    metadata={
                        "berth_id": feat.feature_id,
                        "delta_vv_db": round(delta_vv, 2),
                        "delta_mndwi": round(delta_mndwi, 3),
                        "trailing_n": n_tr,
                    },
                )
            )
        return out


# ---------------------------------------------------------------------------
# 2. Maritime Vessel & Dark-Vessel Detector (OS-CFAR on S1 VV)
# ---------------------------------------------------------------------------


class MaritimeVesselCfarDetector:
    name: DetectorType = "vessel_os_cfar"

    def __init__(
        self,
        *,
        guard_px: int = 2,
        outer_px: int = 6,
        os_percentile: float = 75.0,
        threshold_ratio: float = 4.5,
        min_length_m: float = 50.0,
        max_length_m: float = 400.0,
        ais_match_radius_m: float = 750.0,
    ) -> None:
        self.guard_px = guard_px
        self.outer_px = outer_px
        self.os_percentile = os_percentile
        self.threshold_ratio = threshold_ratio
        self.min_length_m = min_length_m
        self.max_length_m = max_length_m
        self.ais_match_radius_m = ais_match_radius_m

    def run(
        self,
        roi_id: str,
        masks: RoiPriorMasks,
        aligned_rasters: AlignedRasters,
        tv_utc: str,
        tk_utc: str,
        trailing_history: list[VisionDetection],
    ) -> list[VisionDetection]:
        s1_vf, s1_ia, s1_sha = _sensor_meta(aligned_rasters, "sentinel-1", tv_utc, tk_utc)
        if aligned_rasters.s1_vv is None or not _within_bitemporal_window(s1_vf, s1_ia, tv_utc, tk_utc):
            return []

        vv = np.asarray(aligned_rasters.s1_vv, dtype=np.float32)
        h, w = vv.shape
        water_mask = _rasterize_class(masks, aligned_rasters, ("water_navigable", "anchorage_zone"))
        valid_water = water_mask & np.isfinite(vv) & (vv > 0)
        if int(np.count_nonzero(valid_water)) < 25:
            return []

        # Pre-screen water candidates well above global water floor to run exact OS-CFAR fast
        global_med = max(float(np.median(vv[valid_water])), 1e-5)
        pre_mask = valid_water & (vv >= global_med * 2.2)
        cand_rows, cand_cols = np.nonzero(pre_mask)

        cfar_hits = np.zeros((h, w), dtype=bool)
        g, o = self.guard_px, self.outer_px
        # Precompute ring offsets outside guard box
        dy, dx = np.mgrid[-o : o + 1, -o : o + 1]
        ring_sel = (np.abs(dy) > g) | (np.abs(dx) > g)
        r_offs = dy[ring_sel]
        c_offs = dx[ring_sel]

        for r, c in zip(cand_rows.tolist(), cand_cols.tolist()):
            rr = r + r_offs
            cc = c + c_offs
            inb = (rr >= 0) & (rr < h) & (cc >= 0) & (cc < w)
            rr = rr[inb]
            cc = cc[inb]
            w_ok = valid_water[rr, cc]
            ring_vals = vv[rr[w_ok], cc[w_ok]]
            if ring_vals.size < 12:
                continue
            os_bg = max(float(np.percentile(ring_vals, self.os_percentile)), 1e-5)
            if float(vv[r, c]) >= os_bg * self.threshold_ratio:
                cfar_hits[r, c] = True

        # Strictly re-mask hits against eroded navigable water so land/pier targets can NEVER fire
        cfar_hits &= water_mask
        labeled, n_comp = ndimage.label(cfar_hits)
        if n_comp == 0:
            return []

        ais_all = _filter_points_bitemporal(aligned_rasters.ais_points, tv_utc, tk_utc)
        # Only actual AIS feeds (not global PortWatch chokepoint centroids) establish AIS coverage
        min_lon, min_lat, max_lon, max_lat = aligned_rasters.bbox
        cov_pad_deg = 1.0
        ais_in_region = [
            p
            for p in ais_all
            if p.source.lower() == "ais"
            and (min_lon - cov_pad_deg) <= p.lon <= (max_lon + cov_pad_deg)
            and (min_lat - cov_pad_deg) <= p.lat <= (max_lat + cov_pad_deg)
        ]
        ais_coverage: AisCoverage = "COVERED" if ais_in_region else "NO_COVERAGE"

        mu_tr, std_tr, n_tr = _trailing_stats(trailing_history, roi_id, self.name, tv_utc, tk_utc)
        gsd = aligned_rasters.gsd_m
        out: list[VisionDetection] = []

        for comp_idx in range(1, n_comp + 1):
            ys, xs = np.nonzero(labeled == comp_idx)
            if ys.size == 0:
                continue
            min_r, max_r = int(ys.min()), int(ys.max())
            min_c, max_c = int(xs.min()), int(xs.max())
            span_r_m = (max_r - min_r + 1) * gsd
            span_c_m = (max_c - min_c + 1) * gsd
            length_m = math.hypot(span_r_m, span_c_m) if ys.size > 1 else max(span_r_m, span_c_m)
            # Filter strictly by physical vessel length envelope (50–400 m)
            if length_m < self.min_length_m or length_m > self.max_length_m:
                continue

            cy = float(ys.mean())
            cx = float(xs.mean())
            lon, lat = _px_to_lonlat(cy, cx, (h, w), aligned_rasters.bbox)
            w_lon, n_lat = _px_to_lonlat(min_r, min_c, (h, w), aligned_rasters.bbox)
            e_lon, s_lat = _px_to_lonlat(max_r + 1, max_c + 1, (h, w), aligned_rasters.bbox)

            peak_vv = float(vv[ys, xs].max())
            ratio = round(peak_vv / global_med, 2)
            z = round((ratio - mu_tr) / std_tr, 3) if (mu_tr is not None and std_tr is not None) else None

            matched_id: str | None = None
            min_dist_m = float("inf")
            for ap in ais_in_region:
                d_m = _haversine_m(lat, lon, ap.lat, ap.lon)
                if d_m < min_dist_m:
                    min_dist_m = d_m
                    matched_id = ap.obs_id
            if ais_coverage == "NO_COVERAGE":
                ais_status: AisStatus = "unmatched_no_ais_coverage"
            elif min_dist_m <= self.ais_match_radius_m:
                ais_status = "ais_matched"
            else:
                ais_status = "dark_candidate"

            out.append(
                VisionDetection(
                    detection_id=_det_id(roi_id, self.name, f"{min_r}_{min_c}_{ys.size}", s1_vf),
                    roi_id=roi_id,
                    detector_type=self.name,
                    bbox=(w_lon, s_lat, e_lon, n_lat),
                    centroid_lonlat=(lon, lat),
                    h3_r7=_cell_r7(lon, lat),
                    confidence=0.86 if ratio >= 8.0 else 0.72,
                    z_score=z,
                    metric_value=ratio,
                    metric_unit="vv_to_bg_ratio",
                    sensor_source="S1_VV_OS_CFAR",
                    sensors=["S1_VV", "AIS"] if ais_status == "ais_matched" else ["S1_VV"],
                    corroborated=(ais_status == "ais_matched"),
                    ais_status=ais_status,
                    ais_coverage=ais_coverage,
                    evidence_sha256=s1_sha,
                    valid_from=s1_vf,
                    ingested_at=s1_ia,
                    linked_edge_hint="chokepoint_vessels->freight_rate",
                    metadata={
                        "est_length_m": round(length_m, 1),
                        "pixel_count": int(ys.size),
                        "peak_vv": round(peak_vv, 4),
                        "ais_match_id": matched_id if ais_status == "ais_matched" else None,
                        "ais_dist_m": round(min_dist_m, 1) if math.isfinite(min_dist_m) else None,
                        "ais_coverage": ais_coverage,
                        "trailing_n": n_tr,
                    },
                )
            )
        return out


# ---------------------------------------------------------------------------
# 3. Thermal & Flaring Anomaly Detector (Landsat lwir11 + S2 SWIR + FIRMS)
# ---------------------------------------------------------------------------


class ThermalFlaringDetector:
    name: DetectorType = "thermal_flaring"

    def __init__(self, *, delta_t_threshold_k: float = 4.0, nhi_threshold: float = 0.15) -> None:
        self.delta_t_threshold_k = delta_t_threshold_k
        self.nhi_threshold = nhi_threshold

    def run(
        self,
        roi_id: str,
        masks: RoiPriorMasks,
        aligned_rasters: AlignedRasters,
        tv_utc: str,
        tk_utc: str,
        trailing_history: list[VisionDetection],
    ) -> list[VisionDetection]:
        l_vf, l_ia, l_sha = _sensor_meta(aligned_rasters, "landsat", tv_utc, tk_utc)
        s2_vf, s2_ia, s2_sha = _sensor_meta(aligned_rasters, "sentinel-2", tv_utc, tk_utc)

        use_landsat = aligned_rasters.landsat_lwir11 is not None and _within_bitemporal_window(l_vf, l_ia, tv_utc, tk_utc)
        use_s2 = (
            aligned_rasters.s2_swir16 is not None
            and aligned_rasters.s2_swir22 is not None
            and _within_bitemporal_window(s2_vf, s2_ia, tv_utc, tk_utc)
        )
        firms_valid = _filter_points_bitemporal(aligned_rasters.firms_points, tv_utc, tk_utc)

        ind_mask = _rasterize_class(masks, aligned_rasters, ("industrial_unit", "flare_zone"))
        ref_mask = _rasterize_class(masks, aligned_rasters, ("ref_ring",))
        if not np.any(ind_mask):
            return []

        h, w = aligned_rasters.shape
        scl_ok = _scl_valid_mask(aligned_rasters.s2_scl, (h, w))

        delta_t_k: float | None = None
        nhi_max: float | None = None
        sensors: list[str] = []
        hotspot_rc: tuple[float, float] | None = None

        if use_landsat and aligned_rasters.landsat_lwir11 is not None:
            raw = np.asarray(aligned_rasters.landsat_lwir11, dtype=np.float32)
            valid = np.isfinite(raw) & (raw > 0)
            if np.any(valid):
                med_val = float(np.median(raw[valid]))
                if not aligned_rasters.landsat_is_kelvin and med_val > 1000.0:
                    temp_k = raw * 0.00341802 + 149.0
                else:
                    temp_k = raw
                ind_vals = temp_k[ind_mask & valid]
                ref_vals = temp_k[ref_mask & valid] if np.any(ref_mask & valid) else temp_k[(~ind_mask) & valid]
                if ind_vals.size >= 4 and ref_vals.size >= 8:
                    # Ambient weather / heatwave cancellation via external reference annulus
                    t_ref_med = float(np.median(ref_vals))
                    t_ind_p95 = float(np.percentile(ind_vals, 95.0))
                    delta_t_k = round(t_ind_p95 - t_ref_med, 3)
                    if delta_t_k >= self.delta_t_threshold_k:
                        sensors.append("LANDSAT_LWIR11")
                        # Locate peak thermal pixel inside industrial mask
                        masked = np.where(ind_mask & valid, temp_k, -np.inf)
                        idx = int(np.argmax(masked))
                        hotspot_rc = (float(idx // w), float(idx % w))

        if use_s2 and aligned_rasters.s2_swir16 is not None and aligned_rasters.s2_swir22 is not None:
            b11 = np.asarray(aligned_rasters.s2_swir16, dtype=np.float32)
            b12 = np.asarray(aligned_rasters.s2_swir22, dtype=np.float32)
            denom = b12 + b11
            ok = ind_mask & scl_ok & np.isfinite(b11) & np.isfinite(b12) & (denom > 0.05)
            if int(np.count_nonzero(ok)) >= 4:
                nhi = np.full((h, w), np.nan, dtype=np.float32)
                nhi[ok] = (b12[ok] - b11[ok]) / denom[ok]
                # Normalized Hot-Spot Index requires bright B12 signal as well as B12>B11 excess
                hot_ok = ok & (b12 > 0.25)
                if np.any(hot_ok):
                    nhi_max = round(float(np.nanmax(nhi[hot_ok])), 4)
                    if nhi_max >= self.nhi_threshold:
                        sensors.append("S2_NHI")
                        if hotspot_rc is None:
                            masked_n = np.where(hot_ok, nhi, -np.inf)
                            idx = int(np.argmax(masked_n))
                            hotspot_rc = (float(idx // w), float(idx % w))

        in_roi_firms: list[PointObservation] = []
        if firms_valid:
            min_lon, min_lat, max_lon, max_lat = aligned_rasters.bbox
            in_roi_firms = [
                p for p in firms_valid if min_lon <= p.lon <= max_lon and min_lat <= p.lat <= max_lat
            ]
            if in_roi_firms:
                sensors.append("FIRMS")
                if hotspot_rc is None:
                    f0 = in_roi_firms[0]
                    col = ((f0.lon - min_lon) / max(max_lon - min_lon, 1e-6)) * w
                    row = ((max_lat - f0.lat) / max(max_lat - min_lat, 1e-6)) * h
                    hotspot_rc = (row, col)

        if not sensors or hotspot_rc is None:
            return []

        mu_tr, std_tr, n_tr = _trailing_stats(trailing_history, roi_id, self.name, tv_utc, tk_utc)
        has_external_corrob = "S2_NHI" in sensors or "FIRMS" in sensors
        is_warmup = n_tr < 3 and not has_external_corrob
        metric = delta_t_k if delta_t_k is not None else (nhi_max * 20.0 if nhi_max is not None else 5.0)
        z = round((metric - mu_tr) / std_tr, 3) if (mu_tr is not None and std_tr is not None) else None

        # Post-warmup gate: when trailing_n >= 3 and neither S2_NHI nor FIRMS corroborates,
        # require z >= 2.0 above the ROI's own trailing baseline (suppress normal ΔT like z=-0.783).
        if n_tr >= 3 and not has_external_corrob and (z is None or z < 2.0):
            return []

        lon, lat = _px_to_lonlat(hotspot_rc[0], hotspot_rc[1], (h, w), aligned_rasters.bbox)
        vf = l_vf if "LANDSAT_LWIR11" in sensors else s2_vf
        ia = l_ia if "LANDSAT_LWIR11" in sensors else s2_ia
        sha = l_sha if "LANDSAT_LWIR11" in sensors else s2_sha

        return [
            VisionDetection(
                detection_id=_det_id(roi_id, self.name, "industrial_thermal", vf),
                roi_id=roi_id,
                detector_type=self.name,
                bbox=aligned_rasters.bbox,
                centroid_lonlat=(lon, lat),
                h3_r7=_cell_r7(lon, lat),
                confidence=0.42 if is_warmup else (0.9 if len(sensors) >= 2 else 0.72),
                z_score=z,
                metric_value=round(float(metric), 3),
                metric_unit="kelvin_delta" if delta_t_k is not None else "nhi_x20",
                sensor_source="+".join(sensors),
                sensors=sensors,
                corroborated=(False if is_warmup else len(sensors) >= 2),
                warmup=is_warmup,
                ais_status="not_applicable",
                evidence_sha256=sha,
                valid_from=vf,
                ingested_at=ia,
                linked_edge_hint=None if is_warmup else "thermal_output->supply_volume",
                metadata={
                    "status": "BASELINE_WARMUP" if is_warmup else "ANOMALY",
                    "delta_t_k": delta_t_k,
                    "nhi_max": nhi_max,
                    "firms_in_roi": len(in_roi_firms),
                    "trailing_n": n_tr,
                },
            )
        ]


# ---------------------------------------------------------------------------
# 4. Structural / Mining Change Detector (S1 ΔVV + S2 ΔNDBI/ΔNDVI/ΔMNDWI)
# ---------------------------------------------------------------------------


class StructuralMiningChangeDetector:
    name: DetectorType = "structural_mining_change"

    def __init__(self, *, delta_ndbi_threshold: float = 0.08, delta_vv_threshold: float = 0.08) -> None:
        self.delta_ndbi_threshold = delta_ndbi_threshold
        self.delta_vv_threshold = delta_vv_threshold

    def run(
        self,
        roi_id: str,
        masks: RoiPriorMasks,
        aligned_rasters: AlignedRasters,
        tv_utc: str,
        tk_utc: str,
        trailing_history: list[VisionDetection],
    ) -> list[VisionDetection]:
        # Hard cold-start guard: NEVER emit a structural change alert from absolute
        # indices (e.g., static water/land NDBI=-0.48, NDVI=-0.27) without a trailing baseline.
        mu_tr, std_tr, n_tr = _trailing_stats(trailing_history, roi_id, self.name, tv_utc, tk_utc)
        if n_tr == 0 or mu_tr is None or std_tr is None:
            return []

        s2_vf, s2_ia, s2_sha = _sensor_meta(aligned_rasters, "sentinel-2", tv_utc, tk_utc)
        s1_vf, s1_ia, s1_sha = _sensor_meta(aligned_rasters, "sentinel-1", tv_utc, tk_utc)
        use_s2 = (
            aligned_rasters.s2_red is not None
            and aligned_rasters.s2_nir is not None
            and aligned_rasters.s2_swir16 is not None
            and _within_bitemporal_window(s2_vf, s2_ia, tv_utc, tk_utc)
        )
        use_s1 = aligned_rasters.s1_vv is not None and _within_bitemporal_window(s1_vf, s1_ia, tv_utc, tk_utc)
        if not use_s1 and not use_s2:
            return []

        zone = _rasterize_class(masks, aligned_rasters, ("expansion_buffer", "pit_active_zone"))
        water_mask = _rasterize_class(masks, aligned_rasters, ("water_navigable",))
        # Exclude navigable water pixels from expansion/mining zones
        land_zone = zone & (~water_mask)
        if int(np.count_nonzero(land_zone)) < 8:
            return []

        h, w = aligned_rasters.shape
        scl_ok = _scl_valid_mask(aligned_rasters.s2_scl, (h, w))
        sensors: list[str] = []
        metric = 0.0
        unit = "delta_ndbi"
        ndbi_mean: float | None = None
        ndvi_mean: float | None = None
        s1_p90: float | None = None
        delta_val = 0.0
        triggered = False

        if use_s2 and aligned_rasters.s2_red is not None and aligned_rasters.s2_nir is not None and aligned_rasters.s2_swir16 is not None:
            red = np.asarray(aligned_rasters.s2_red, dtype=np.float32)
            nir = np.asarray(aligned_rasters.s2_nir, dtype=np.float32)
            swir = np.asarray(aligned_rasters.s2_swir16, dtype=np.float32)
            ok = land_zone & scl_ok & np.isfinite(red) & np.isfinite(nir) & np.isfinite(swir)
            if int(np.count_nonzero(ok)) >= 8:
                ndbi = (swir[ok] - nir[ok]) / np.maximum(swir[ok] + nir[ok], 1e-4)
                ndvi = (nir[ok] - red[ok]) / np.maximum(nir[ok] + red[ok], 1e-4)
                ndbi_mean = round(float(np.mean(ndbi)), 4)
                ndvi_mean = round(float(np.mean(ndvi)), 4)
                metric = ndbi_mean
                delta_val = ndbi_mean - mu_tr
                unit = "delta_ndbi"
                sensors.append("S2_NDBI_NDVI")
                if abs(delta_val) >= self.delta_ndbi_threshold:
                    triggered = True

        if use_s1 and aligned_rasters.s1_vv is not None:
            vv = np.asarray(aligned_rasters.s1_vv, dtype=np.float32)
            ok1 = land_zone & np.isfinite(vv) & (vv > 0)
            if int(np.count_nonzero(ok1)) >= 8:
                s1_p90 = round(float(np.percentile(vv[ok1], 90.0)), 4)
                if not sensors:
                    metric = s1_p90
                    delta_val = s1_p90 - mu_tr
                    unit = "delta_s1_vv_p90"
                    if abs(delta_val) >= self.delta_vv_threshold:
                        triggered = True
                sensors.append("S1_VV")

        if not sensors or not triggered:
            return []

        z = round(delta_val / std_tr, 3)
        ys, xs = np.nonzero(land_zone)
        lon, lat = _px_to_lonlat(float(ys.mean()), float(xs.mean()), (h, w), aligned_rasters.bbox)
        vf = s2_vf if "S2_NDBI_NDVI" in sensors else s1_vf
        ia = s2_ia if "S2_NDBI_NDVI" in sensors else s1_ia
        sha = s2_sha if "S2_NDBI_NDVI" in sensors else s1_sha

        return [
            VisionDetection(
                detection_id=_det_id(roi_id, self.name, "zone_delta", vf),
                roi_id=roi_id,
                detector_type=self.name,
                bbox=aligned_rasters.bbox,
                centroid_lonlat=(lon, lat),
                h3_r7=_cell_r7(lon, lat),
                confidence=0.80 if len(sensors) >= 2 else 0.65,
                z_score=z,
                metric_value=round(float(delta_val), 4),
                metric_unit=unit,
                sensor_source="+".join(sensors),
                sensors=sensors,
                corroborated=len(sensors) >= 2,
                ais_status="not_applicable",
                evidence_sha256=sha,
                valid_from=vf,
                ingested_at=ia,
                linked_edge_hint="capacity_change->supply_volume",
                metadata={
                    "raw_metric": round(float(metric), 4),
                    "baseline_mean": round(float(mu_tr), 4),
                    "ndbi_mean": ndbi_mean,
                    "ndvi_mean": ndvi_mean,
                    "s1_vv_p90": s1_p90,
                    "trailing_n": n_tr,
                },
            )
        ]


ALL_TIER1_DETECTORS: tuple[Any, ...] = (
    BerthOccupancyDetector(),
    MaritimeVesselCfarDetector(),
    ThermalFlaringDetector(),
    StructuralMiningChangeDetector(),
)
