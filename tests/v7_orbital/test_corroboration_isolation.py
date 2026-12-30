"""Adversarial test: an industrial thermal_flaring event in the exact same H3 cell
MUST NOT corroborate a vessel_os_cfar detection in water.
"""

from __future__ import annotations

from pipeline.v7_orbital.vision.corroboration import apply_anti_echo_corroboration
from pipeline.v7_orbital.vision.schemas import VisionDetection


def test_thermal_event_does_not_corroborate_vessel() -> None:
    cell = "873e60398ffffff"
    bbox = (32.25, 30.25, 32.35, 30.35)
    vessel = VisionDetection(
        detection_id="vessel_1",
        roi_id="roi_suez",
        detector_type="vessel_os_cfar",
        bbox=bbox,
        centroid_lonlat=(32.30, 30.30),
        h3_r7=cell,
        confidence=0.86,
        metric_value=47.6,
        metric_unit="vv_to_bg_ratio",
        sensor_source="S1_VV_OS_CFAR",
        sensors=["S1_VV"],
        corroborated=False,
        ais_status="unmatched_no_ais_coverage",
        ais_coverage="NO_COVERAGE",
        evidence_sha256="1" * 64,
        valid_from="2026-12-27T03:44:05Z",
        ingested_at="2026-12-30T22:00:00Z",
    )
    thermal = VisionDetection(
        detection_id="thermal_1",
        roi_id="roi_suez",
        detector_type="thermal_flaring",
        bbox=bbox,
        centroid_lonlat=(32.30, 30.30),
        h3_r7=cell,  # identical H3 cell
        confidence=0.72,
        z_score=2.5,
        metric_value=8.0,
        metric_unit="kelvin_delta",
        sensor_source="LANDSAT_LWIR11",
        sensors=["LANDSAT_LWIR11"],
        corroborated=False,
        evidence_sha256="2" * 64,
        valid_from="2026-12-27T08:24:04Z",
        ingested_at="2026-12-30T22:00:00Z",
    )

    out = apply_anti_echo_corroboration(
        [vessel, thermal],
        [],
        "2026-12-30T22:30:00Z",
        "2026-12-30T22:30:00Z",
    )
    by_id = {d.detection_id: d for d in out}
    assert by_id["vessel_1"].corroborated is False
    assert by_id["vessel_1"].sensors == ["S1_VV"]
    assert by_id["thermal_1"].corroborated is False
    assert by_id["thermal_1"].sensors == ["LANDSAT_LWIR11"]
