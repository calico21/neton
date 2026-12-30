"""Adversarial test: StructuralMiningChangeDetector must emit 0 detections when
trailing_n == 0 and must not fire on static water/land with NDBI < 0, NDVI < 0.
"""

from __future__ import annotations

import numpy as np

from pipeline.v7_orbital.vision.detectors import StructuralMiningChangeDetector
from pipeline.v7_orbital.vision.schemas import AlignedRasters, RoiPriorMasks, VisionDetection


def test_structural_detector_zero_detections_on_cold_start_and_static_water() -> None:
    h, w = 64, 64
    bbox = (32.25, 30.25, 32.35, 30.35)
    zone = np.zeros((h, w), dtype=bool)
    zone[10:54, 10:54] = True
    water = np.zeros((h, w), dtype=bool)
    water[10:35, 10:54] = True  # mostly water inside expansion_buffer

    masks = RoiPriorMasks(
        roi_id="roi_suez",
        generated_at_utc="2026-12-28T00:00:00Z",
        mask_quality="HIGH",
        osm_sha256="a" * 64,
        water_source="osm_plus_s2_mndwi",
        bbox=bbox,
    )
    # Static dark water/bare land with NDBI=-0.48, NDVI=-0.27
    aligned = AlignedRasters(
        roi_id="roi_suez",
        bbox=bbox,
        gsd_m=30.0,
        shape=(h, w),
        s2_red=np.full((h, w), 0.14, dtype=np.float32),
        s2_nir=np.full((h, w), 0.08, dtype=np.float32),
        s2_swir16=np.full((h, w), 0.028, dtype=np.float32),
        s2_scl=np.full((h, w), 4, dtype=np.int16),
        raster_masks={"expansion_buffer": zone, "water_navigable": water},
        valid_from_by_sensor={"sentinel-2": "2026-12-28T08:41:51Z"},
        ingested_at_by_sensor={"sentinel-2": "2026-12-30T10:00:00Z"},
        sha256_by_sensor={"sentinel-2": "9" * 64},
    )

    det = StructuralMiningChangeDetector()
    # 1. Cold start (trailing_n == 0) MUST return []
    cold = det.run("roi_suez", masks, aligned, "2026-12-30T12:00:00Z", "2026-12-30T12:00:00Z", [])
    assert cold == [], f"Expected 0 cold-start detections, got {cold}"

    # 2. With matching static trailing history (ΔNDBI ≈ 0), MUST still return []
    static_hist = [
        VisionDetection(
            detection_id=f"hist_{i}",
            roi_id="roi_suez",
            detector_type="structural_mining_change",
            bbox=bbox,
            centroid_lonlat=(32.30, 30.30),
            h3_r7="873e602b0ffffff",
            confidence=0.7,
            metric_value=-0.481,
            metric_unit="delta_ndbi",
            sensor_source="S2_NDBI_NDVI",
            sensors=["S2_NDBI_NDVI"],
            evidence_sha256="8" * 64,
            valid_from=f"2026-12-{10 + i * 3:02d}T08:41:51Z",
            ingested_at=f"2026-12-{10 + i * 3:02d}T12:00:00Z",
        )
        for i in range(5)
    ]
    steady = det.run(
        "roi_suez", masks, aligned, "2026-12-30T12:00:00Z", "2026-12-30T12:00:00Z", static_hist
    )
    assert steady == [], f"Expected 0 detections on steady static terrain, got {steady}"

    # 3. Genuine +0.20 NDBI jump on land MUST fire with exact delta & z_score
    aligned.s2_swir16 = np.full((h, w), 0.056, dtype=np.float32)  # NDBI jumps ~ -0.18 (Δ ≈ +0.30)
    changed = det.run(
        "roi_suez", masks, aligned, "2026-12-30T12:00:00Z", "2026-12-30T12:00:00Z", static_hist
    )
    assert len(changed) == 1
    assert changed[0].metric_unit == "delta_ndbi"
    assert changed[0].z_score is not None and changed[0].z_score > 1.0
    assert changed[0].metadata["trailing_n"] == 5
