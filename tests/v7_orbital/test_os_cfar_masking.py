"""Adversarial test: OS-CFAR must return 0 vessel detections for bright metallic
targets on land/piers outside `water_navigable`, while detecting a valid ~120 m
vessel in open water.
"""

from __future__ import annotations

import numpy as np

from pipeline.v7_orbital.vision.detectors import MaritimeVesselCfarDetector
from pipeline.v7_orbital.vision.schemas import AlignedRasters, PointObservation, RoiPriorMasks


def test_os_cfar_masks_land_targets_and_detects_open_water_vessel() -> None:
    h, w = 120, 120
    bbox = (32.25, 30.25, 32.35, 30.35)
    gsd_m = 20.0  # 6 px ~= 120 m ship

    # Left half (cols 0..55) is land/pier; right half (cols 60..119) is eroded navigable water
    water_mask = np.zeros((h, w), dtype=bool)
    water_mask[:, 60:115] = True

    rng = np.random.default_rng(42)
    vv = rng.uniform(0.04, 0.06, size=(h, w)).astype(np.float32)

    # Inject 3 VERY bright metallic land/pier targets (must produce ZERO detections!)
    vv[15:21, 10:16] = 25.0
    vv[50:56, 30:36] = 40.0
    vv[80:84, 56:59] = 35.0  # right on pier edge outside eroded water mask

    masks = RoiPriorMasks(
        roi_id="roi_suez",
        generated_at_utc="2026-12-28T00:00:00Z",
        mask_quality="HIGH",
        osm_sha256="a" * 64,
        water_source="osm_only",
        bbox=bbox,
    )
    aligned = AlignedRasters(
        roi_id="roi_suez",
        bbox=bbox,
        gsd_m=gsd_m,
        shape=(h, w),
        s1_vv=vv,
        raster_masks={"water_navigable": water_mask},
        valid_from_by_sensor={"sentinel-1": "2026-12-28T06:00:00Z"},
        ingested_at_by_sensor={"sentinel-1": "2026-12-28T07:00:00Z"},
        sha256_by_sensor={"sentinel-1": "1" * 64},
    )

    det = MaritimeVesselCfarDetector()
    dets_land_only = det.run(
        "roi_suez", masks, aligned, "2026-12-28T12:00:00Z", "2026-12-28T12:00:00Z", []
    )
    assert dets_land_only == [], f"Expected 0 detections on land/pier, got {dets_land_only}"

    # Inject 1 valid ~120 m vessel in open water (cols 85..91, rows 55..57)
    vv[55:57, 85:91] = 3.5
    aligned.s1_vv = vv
    dets_with_ship = det.run(
        "roi_suez", masks, aligned, "2026-12-28T12:00:00Z", "2026-12-28T12:00:00Z", []
    )
    assert len(dets_with_ship) == 1
    ship = dets_with_ship[0]
    # No AIS feed covers this bbox -> MUST be `unmatched_no_ais_coverage` (NOT `dark_candidate`)
    assert ship.ais_coverage == "NO_COVERAGE"
    assert ship.ais_status == "unmatched_no_ais_coverage"
    assert 50.0 <= float(ship.metadata["est_length_m"]) <= 400.0

    # Add a distant AIS ping inside the same region (~5 km away) -> COVERED, so unmatched vessel is `dark_candidate`
    lon, lat = ship.centroid_lonlat
    aligned.ais_points.append(
        PointObservation(
            obs_id="ais_far",
            source="ais",
            lat=lat + 0.05,
            lon=lon + 0.05,
            valid_from="2026-12-28T06:05:00Z",
            ingested_at="2026-12-28T06:10:00Z",
        )
    )
    dets_dark = det.run(
        "roi_suez", masks, aligned, "2026-12-28T12:00:00Z", "2026-12-28T12:00:00Z", []
    )
    assert len(dets_dark) == 1
    assert dets_dark[0].ais_coverage == "COVERED"
    assert dets_dark[0].ais_status == "dark_candidate"
    assert dets_dark[0].corroborated is False

    # Add matching AIS ping -> should flip to ais_matched & corroborated
    aligned.ais_points.append(
        PointObservation(
            obs_id="ais_1",
            source="ais",
            lat=lat,
            lon=lon,
            valid_from="2026-12-28T06:05:00Z",
            ingested_at="2026-12-28T06:10:00Z",
        )
    )
    dets_matched = det.run(
        "roi_suez", masks, aligned, "2026-12-28T12:00:00Z", "2026-12-28T12:00:00Z", []
    )
    assert len(dets_matched) == 1
    assert dets_matched[0].ais_status == "ais_matched"
    assert dets_matched[0].corroborated is True
