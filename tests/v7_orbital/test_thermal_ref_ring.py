"""Adversarial test: uniform +10 K scene-wide warming (heatwave/seasonality)
must yield ΔT ≈ 0 and ZERO industrial thermal false alarms, while a localized
+12 K hotspot inside `industrial_unit` triggers a detection.
"""

from __future__ import annotations

import numpy as np

from pipeline.v7_orbital.vision.detectors import ThermalFlaringDetector
from pipeline.v7_orbital.vision.schemas import AlignedRasters, RoiPriorMasks


def test_uniform_heatwave_cancels_out_and_local_hotspot_fires() -> None:
    h, w = 80, 80
    bbox = (50.07, 26.56, 50.25, 26.73)
    ind_mask = np.zeros((h, w), dtype=bool)
    ind_mask[30:50, 30:50] = True
    ref_mask = np.zeros((h, w), dtype=bool)
    ref_mask[5:20, 5:75] = True

    masks = RoiPriorMasks(
        roi_id="roi_ras_tanura",
        generated_at_utc="2026-12-28T00:00:00Z",
        mask_quality="HIGH",
        osm_sha256="b" * 64,
        water_source="osm_only",
        bbox=bbox,
    )

    # Convert baseline 295 K + uniform +10 K = 305 K across entire scene
    base_k = np.full((h, w), 305.0, dtype=np.float32)
    aligned = AlignedRasters(
        roi_id="roi_ras_tanura",
        bbox=bbox,
        gsd_m=100.0,
        shape=(h, w),
        landsat_lwir11=base_k,
        landsat_is_kelvin=True,
        raster_masks={"industrial_unit": ind_mask, "ref_ring": ref_mask},
        valid_from_by_sensor={"landsat": "2026-12-28T08:00:00Z"},
        ingested_at_by_sensor={"landsat": "2026-12-28T09:00:00Z"},
        sha256_by_sensor={"landsat": "c" * 64},
    )

    det = ThermalFlaringDetector(delta_t_threshold_k=4.0)
    dets_heatwave = det.run(
        "roi_ras_tanura", masks, aligned, "2026-12-28T12:00:00Z", "2026-12-28T12:00:00Z", []
    )
    assert dets_heatwave == [], f"Uniform +10 K heatwave triggered false alarm: {dets_heatwave}"

    # Verify raw Landsat DN scaling path too: add +12 K localized hotspot inside industrial_unit
    hot_k = base_k.copy()
    hot_k[36:44, 36:44] = 317.0  # +12 K above ref ring
    hot_dn = (hot_k - 149.0) / 0.00341802
    aligned.landsat_lwir11 = hot_dn
    aligned.landsat_is_kelvin = False

    dets_hot = det.run(
        "roi_ras_tanura", masks, aligned, "2026-12-28T12:00:00Z", "2026-12-28T12:00:00Z", []
    )
    assert len(dets_hot) == 1
    assert dets_hot[0].metric_unit == "kelvin_delta"
    assert abs(dets_hot[0].metric_value - 12.0) < 0.25
    assert "LANDSAT_LWIR11" in dets_hot[0].sensors
    assert dets_hot[0].warmup is True

    # Post-warmup z-score gate: trailing baseline mean=13.0 K, std=1.0 K -> z=-1.0 < 2.0
    from pipeline.v7_orbital.vision.schemas import VisionDetection

    hist_warm = [
        VisionDetection(
            detection_id=f"th_{i}",
            roi_id="roi_ras_tanura",
            detector_type="thermal_flaring",
            bbox=bbox,
            centroid_lonlat=(50.15, 26.64),
            h3_r7="873e62925ffffff",
            confidence=0.8,
            metric_value=12.0 + (i % 3),
            metric_unit="kelvin_delta",
            sensor_source="LANDSAT_LWIR11",
            sensors=["LANDSAT_LWIR11"],
            evidence_sha256="d" * 64,
            valid_from=f"2026-12-{10 + i * 2:02d}T08:00:00Z",
            ingested_at=f"2026-12-{10 + i * 2:02d}T10:00:00Z",
        )
        for i in range(5)
    ]
    dets_normal_post_warmup = det.run(
        "roi_ras_tanura", masks, aligned, "2026-12-28T12:00:00Z", "2026-12-28T12:00:00Z", hist_warm
    )
    assert dets_normal_post_warmup == [], (
        f"Expected 0 detections when post-warmup z < 2.0 without NHI/FIRMS, got {dets_normal_post_warmup}"
    )
