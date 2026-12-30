"""Adversarial test: injecting future observations (T_v+1s or T_k+1s) must leave
detections and z-scores at (T_v, T_k) byte-identical.
"""

from __future__ import annotations

import hashlib
import json

import numpy as np
from shapely.geometry import box, mapping

from pipeline.v7_orbital.vision.corroboration import apply_anti_echo_corroboration
from pipeline.v7_orbital.vision.detectors import ALL_TIER1_DETECTORS
from pipeline.v7_orbital.vision.schemas import (
    AlignedRasters,
    PointObservation,
    PriorMaskFeature,
    RoiPriorMasks,
    VisionDetection,
)


def _canonical_digest(dets: list[VisionDetection]) -> tuple[bytes, str]:
    payload = [d.model_dump(mode="json") for d in dets]
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return raw, hashlib.sha256(raw).hexdigest()


def _make_base_inputs() -> tuple[RoiPriorMasks, AlignedRasters]:
    bbox = (32.25, 30.25, 32.35, 30.35)
    ind_geom = mapping(box(32.28, 30.28, 32.32, 30.32))
    ref_geom = mapping(box(32.255, 30.255, 32.275, 30.275))
    water_geom = mapping(box(32.325, 30.255, 32.345, 30.345))
    masks = RoiPriorMasks(
        roi_id="roi_suez",
        generated_at_utc="2026-12-28T00:00:00Z",
        mask_quality="HIGH",
        osm_sha256="a" * 64,
        water_source="osm_only",
        bbox=bbox,
        features=[
            PriorMaskFeature(
                feature_id="ind_1",
                roi_id="roi_suez",
                prior_class="industrial_unit",
                source="test_fixture",
                area_m2=1_000_000.0,
                geometry=ind_geom,
            ),
            PriorMaskFeature(
                feature_id="ref_1",
                roi_id="roi_suez",
                prior_class="ref_ring",
                source="test_fixture",
                area_m2=500_000.0,
                geometry=ref_geom,
            ),
            PriorMaskFeature(
                feature_id="wat_1",
                roi_id="roi_suez",
                prior_class="water_navigable",
                source="test_fixture",
                area_m2=2_000_000.0,
                geometry=water_geom,
            ),
            PriorMaskFeature(
                feature_id="exp_1",
                roi_id="roi_suez",
                prior_class="expansion_buffer",
                source="test_fixture",
                area_m2=500_000.0,
                geometry=ind_geom,
            ),
        ],
    )
    h, w = 80, 80
    lwir = np.full((h, w), 295.0, dtype=np.float32)
    lwir[25:55, 25:55] = 304.0  # +9 K localized industrial hotspot
    s1 = np.full((h, w), 0.05, dtype=np.float32)
    s1[40:42, 68:70] = 0.85  # valid vessel in water column
    s2_r = np.full((h, w), 0.15, dtype=np.float32)
    s2_n = np.full((h, w), 0.30, dtype=np.float32)
    s2_sw = np.full((h, w), 0.25, dtype=np.float32)
    s2_sw2 = np.full((h, w), 0.45, dtype=np.float32)
    scl = np.full((h, w), 4, dtype=np.int16)

    aligned = AlignedRasters(
        roi_id="roi_suez",
        bbox=bbox,
        gsd_m=60.0,
        shape=(h, w),
        s1_vv=s1,
        s2_red=s2_r,
        s2_nir=s2_n,
        s2_swir16=s2_sw,
        s2_swir22=s2_sw2,
        s2_scl=scl,
        landsat_lwir11=lwir,
        landsat_is_kelvin=True,
        valid_from_by_sensor={
            "sentinel-1": "2026-12-27T08:00:00Z",
            "sentinel-2": "2026-12-27T09:00:00Z",
            "landsat": "2026-12-27T10:00:00Z",
        },
        ingested_at_by_sensor={
            "sentinel-1": "2026-12-27T11:00:00Z",
            "sentinel-2": "2026-12-27T11:00:00Z",
            "landsat": "2026-12-27T11:00:00Z",
        },
        sha256_by_sensor={
            "sentinel-1": "1" * 64,
            "sentinel-2": "2" * 64,
            "landsat": "3" * 64,
        },
    )
    return masks, aligned


def _make_hist_det(det_id: str, valid_from: str, ingested_at: str, metric: float) -> VisionDetection:
    return VisionDetection(
        detection_id=det_id,
        roi_id="roi_suez",
        detector_type="thermal_flaring",
        bbox=(32.25, 30.25, 32.35, 30.35),
        centroid_lonlat=(32.30, 30.30),
        h3_r7="873e62925ffffff",
        confidence=0.8,
        metric_value=metric,
        metric_unit="kelvin_delta",
        sensor_source="LANDSAT_LWIR11",
        sensors=["LANDSAT_LWIR11"],
        evidence_sha256="9" * 64,
        valid_from=valid_from,
        ingested_at=ingested_at,
    )


def test_future_observation_produces_byte_identical_detections() -> None:
    tv = "2026-12-28T12:00:00Z"
    tk = "2026-12-28T14:00:00Z"
    masks, aligned_base = _make_base_inputs()

    hist_base = [
        _make_hist_det("h1", "2026-12-20T09:00:00Z", "2026-12-20T12:00:00Z", 5.0),
        _make_hist_det("h2", "2026-12-24T09:00:00Z", "2026-12-24T12:00:00Z", 6.0),
    ]
    raw_base = [
        d
        for det in ALL_TIER1_DETECTORS
        for d in det.run("roi_suez", masks, aligned_base, tv, tk, hist_base)
    ]
    out_base = apply_anti_echo_corroboration(raw_base, hist_base, tv, tk)
    bytes_base, sha_base = _canonical_digest(out_base)
    assert len(out_base) >= 2

    # Inject future observations at T_v + 1s and T_k + 1s
    hist_with_future = hist_base + [
        _make_hist_det("future_tv", "2026-12-28T12:00:01Z", "2026-12-28T12:05:00Z", 99.0),
        _make_hist_det("future_tk", "2026-12-25T09:00:00Z", "2026-12-28T14:00:01Z", 88.0),
    ]
    _, aligned_with_future = _make_base_inputs()
    aligned_with_future.firms_points.append(
        PointObservation(
            obs_id="f_future_tk",
            source="firms",
            lat=30.30,
            lon=32.30,
            valid_from="2026-12-28T11:00:00Z",
            ingested_at="2026-12-28T14:00:01Z",
            value=1.0,
        )
    )
    aligned_with_future.ais_points.append(
        PointObservation(
            obs_id="ais_future_tv",
            source="ais",
            lat=30.30,
            lon=32.34,
            valid_from="2026-12-28T12:00:01Z",
            ingested_at="2026-12-28T12:05:00Z",
            value=1.0,
        )
    )
    raw_future = [
        d
        for det in ALL_TIER1_DETECTORS
        for d in det.run("roi_suez", masks, aligned_with_future, tv, tk, hist_with_future)
    ]
    out_future = apply_anti_echo_corroboration(raw_future, hist_with_future, tv, tk)
    bytes_future, sha_future = _canonical_digest(out_future)

    assert bytes_base == bytes_future
    assert sha_base == sha_future
