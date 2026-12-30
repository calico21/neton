"""Adversarial QA tests: bitemporal invariants, SAR geometry, clouds & ROI H3 discipline."""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime

import h3
import numpy as np
import pytest

from pipeline.v7_orbital.contracts import (
    ChipArtifact,
    HypothesisDossier,
    SurpriseEvent,
)
from pipeline.v7_orbital.detectors_physical import (
    compute_ndwi_water_mask,
    compute_sar_delta_sigma0,
    compute_structural_footprint_change,
    compute_swir_thermal_score,
    compute_tank_shadow_proxy,
)
from pipeline.v7_orbital.rois_h3 import (
    DEFAULT_LEONTIEF_PATH,
    build_roi_registry,
    validate_against_leontief,
)
from pipeline.v7_orbital.stac_chipper import (
    CLOUD_FALLBACK_MODALITIES,
    compute_scl_cloud_fraction,
    validate_chip_pair_geometry,
)
from pipeline.v7_orbital.surprise_model import (
    PortWatchContextRow,
    latest_portwatch_row,
    resolve_bitemporal_events,
)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    radius_km = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * radius_km * math.atan2(math.sqrt(a), math.sqrt(max(1.0 - a, 0.0)))


def _make_event(
    event_id: str,
    *,
    acquired_at: str,
    observed_published_at: str,
    predicted_at: str | None = None,
    is_retracted: bool = False,
    supersedes_event_id: str | None = None,
    max_abs_surprise: float = 0.5,
) -> SurpriseEvent:
    pred = predicted_at or acquired_at
    dossier = HypothesisDossier(
        dossier_id=f"dos_{event_id}",
        roi_id="roi_hormuz",
        generated_at_utc=observed_published_at,
        badge="DETERMINISTIC_TEMPLATE",
        summary=f"event {event_id}",
        key_findings=[],
        contradictions=[],
        citations=[],
        grounding_rejection_rate=0.0,
        sha256="a" * 64,
    )
    return SurpriseEvent(
        event_id=event_id,
        roi_id="roi_hormuz",
        chip_id=f"chip_{event_id}",
        acquired_at_utc=acquired_at,
        predicted_at_utc=pred,
        observed_published_at_utc=observed_published_at,
        max_abs_surprise=max_abs_surprise,
        relation="NEUTRAL",
        contradiction_entropy_h=0.0,
        anti_echo_cluster_count=0,
        channels=[],
        evidence=[],
        dossier=dossier,
        is_retracted=is_retracted,
        supersedes_event_id=supersedes_event_id,
    )


def _make_chip(
    chip_id: str,
    *,
    sensor: str = "sentinel-1-grd",
    stac_collection: str = "sentinel-1-grd",
    relative_orbit: int | None = 130,
    pass_direction: str = "ASC",
    acquired_at_utc: str = "2026-12-20T02:00:00+00:00",
    published_at_utc: str = "2026-12-20T04:00:00+00:00",
    cloud_fraction: float | None = None,
    optical_occluded: bool = False,
    fallback_reason: str | None = None,
) -> ChipArtifact:
    return ChipArtifact(
        chip_id=chip_id,
        roi_id="roi_hormuz",
        sensor=sensor,
        platform="S1A",
        stac_collection=stac_collection,
        item_id=chip_id,
        acquired_at_utc=acquired_at_utc,
        published_at_utc=published_at_utc,
        ingested_at_utc=published_at_utc,
        bbox=(56.1, 26.4, 56.4, 26.7),
        width_px=256,
        height_px=256,
        gsd_m=10.0,
        relative_orbit=relative_orbit,
        pass_direction=pass_direction,  # type: ignore[arg-type]
        cloud_fraction=cloud_fraction,
        optical_occluded=optical_occluded,
        fallback_reason=fallback_reason,
        bands_available=["VV", "VH"],
        overlay_paths={"vv": f"roi_hormuz/{chip_id}.webp"},
        sha256="b" * 64,
        source_url="https://earth-search.aws.element84.com/v1/search",
        is_real_imagery=True,
    )


def _serialize_events(events: list[SurpriseEvent]) -> bytes:
    return json.dumps(
        [ev.model_dump(mode="json") for ev in events],
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def test_bitemporal_no_lookahead_byte_identical() -> None:
    t_v = "2026-12-20T12:00:00+00:00"
    t_k = "2026-12-20T18:00:00+00:00"
    t_k_plus_1s = "2026-12-20T18:00:01+00:00"

    base = [
        _make_event(
            "ev_1",
            acquired_at="2026-12-19T10:00:00+00:00",
            observed_published_at="2026-12-19T14:00:00+00:00",
            max_abs_surprise=1.2,
        ),
        _make_event(
            "ev_2",
            acquired_at="2026-12-20T09:00:00+00:00",
            observed_published_at=t_k,  # Exact boundary <= T_k IS visible
            max_abs_surprise=2.1,
        ),
    ]
    with_future = [
        *base,
        _make_event(
            "ev_future_1s",
            acquired_at="2026-12-20T08:00:00+00:00",  # Earlier T_v, but published AFTER T_k
            observed_published_at=t_k_plus_1s,
            max_abs_surprise=9.9,
        ),
        _make_event(
            "ev_future_retract",
            acquired_at="2026-12-19T10:00:00+00:00",
            observed_published_at=t_k_plus_1s,
            is_retracted=True,
            supersedes_event_id="ev_1",
        ),
    ]

    view_base = resolve_bitemporal_events(base, t_v, t_k)
    view_future = resolve_bitemporal_events(with_future, t_v, t_k)
    assert [e.event_id for e in view_base] == ["ev_1", "ev_2"]
    assert _serialize_events(view_base) == _serialize_events(view_future)


def test_bitemporal_retraction_and_tv_order_invariant() -> None:
    t_v = "2026-12-20T12:00:00+00:00"
    t_k = "2026-12-20T18:00:00+00:00"

    events = [
        # Lineage A: retracted BEFORE T_k -> must vanish
        _make_event(
            "a_v1",
            acquired_at="2026-12-18T10:00:00+00:00",
            observed_published_at="2026-12-18T12:00:00+00:00",
        ),
        _make_event(
            "a_v2_retract",
            acquired_at="2026-12-18T10:00:00+00:00",
            observed_published_at="2026-12-19T12:00:00+00:00",
            is_retracted=True,
            supersedes_event_id="a_v1",
        ),
        # Lineage B: retracted AFTER T_k -> v1 MUST still survive at T_k
        _make_event(
            "b_v1",
            acquired_at="2026-12-18T11:00:00+00:00",
            observed_published_at="2026-12-18T13:00:00+00:00",
        ),
        _make_event(
            "b_v2_future_retract",
            acquired_at="2026-12-18T11:00:00+00:00",
            observed_published_at="2026-12-20T18:00:01+00:00",
            is_retracted=True,
            supersedes_event_id="b_v1",
        ),
        # Lineage C: v1 valid at T_v, superseded at T_k-1h by v2 whose T_v > t_v
        # Latest at T_k MUST win first (v2), THEN T_v filter drops v2 (never fall back to v1).
        _make_event(
            "c_v1",
            acquired_at="2026-12-19T06:00:00+00:00",
            observed_published_at="2026-12-19T08:00:00+00:00",
        ),
        _make_event(
            "c_v2_moved_tv_future",
            acquired_at="2026-12-21T00:00:00+00:00",
            observed_published_at="2026-12-20T17:00:00+00:00",
            supersedes_event_id="c_v1",
            max_abs_surprise=4.4,
        ),
        # Lineage D: v1 retracted at T_k-2h, v2 re-issued correction at T_k-1h -> v2 survives
        _make_event(
            "d_v1_retracted",
            acquired_at="2026-12-19T04:00:00+00:00",
            observed_published_at="2026-12-19T05:00:00+00:00",
            is_retracted=True,
        ),
        _make_event(
            "d_v2_restored",
            acquired_at="2026-12-19T04:00:00+00:00",
            observed_published_at="2026-12-20T16:00:00+00:00",
            is_retracted=False,
            supersedes_event_id="d_v1_retracted",
        ),
    ]

    survivors = resolve_bitemporal_events(events, t_v, t_k)
    survivor_ids = [ev.event_id for ev in survivors]
    assert survivor_ids == ["b_v1", "d_v2_restored"]


def test_latest_portwatch_row_strictly_causal() -> None:
    rows = [
        PortWatchContextRow(
            entity_id="chokepoint6",
            obs_date="2026-12-19",
            published_t_k=datetime(2026, 12, 19, 12, 0, tzinfo=UTC),
            volume_count=90.0,
            tanker_count=40.0,
            container_count=10.0,
            dry_bulk_count=15.0,
            wind_speed_10m_max=8.0,
            wave_height_max=1.2,
            shock_local_cnt_7d=0.0,
            shock_global_sev_7d=0.0,
            source_sha256="c" * 64,
        ),
        PortWatchContextRow(
            entity_id="chokepoint6",
            obs_date="2026-12-20",
            published_t_k=datetime(2026, 12, 20, 12, 0, 1, tzinfo=UTC),
            volume_count=10.0,
            tanker_count=2.0,
            container_count=1.0,
            dry_bulk_count=2.0,
            wind_speed_10m_max=20.0,
            wave_height_max=4.0,
            shock_local_cnt_7d=3.0,
            shock_global_sev_7d=2.0,
            source_sha256="d" * 64,
        ),
    ]
    picked = latest_portwatch_row(rows, datetime(2026, 12, 20, 12, 0, 0, tzinfo=UTC))
    assert picked is not None
    assert picked.obs_date == "2026-12-19"
    assert picked.volume_count == 90.0


def test_sar_geometry_enforcement_raises_on_mismatch() -> None:
    arr = np.full((32, 32), -15.0, dtype=np.float32)

    # ASC vs DESC with same orbit -> MUST raise in both validators
    chip_asc = _make_chip("c_asc", relative_orbit=130, pass_direction="ASC")
    chip_desc = _make_chip("c_desc", relative_orbit=130, pass_direction="DESC")
    with pytest.raises(ValueError, match="pass_direction"):
        validate_chip_pair_geometry(chip_asc, chip_desc)
    with pytest.raises(ValueError, match="geometry mismatch"):
        compute_sar_delta_sigma0(arr, arr, 130, 130, "ASC", "DESC")

    # Different relative orbit with same ASC -> MUST raise in both validators
    chip_orb_131 = _make_chip("c_131", relative_orbit=131, pass_direction="ASC")
    with pytest.raises(ValueError, match="relative_orbit"):
        validate_chip_pair_geometry(chip_asc, chip_orb_131)
    with pytest.raises(ValueError, match="geometry mismatch"):
        compute_sar_delta_sigma0(arr, arr, 130, 131, "ASC", "ASC")

    # Missing orbit -> MUST raise in both validators
    chip_no_orb = _make_chip("c_none", relative_orbit=None, pass_direction="ASC")
    with pytest.raises(ValueError, match="missing relative_orbit"):
        validate_chip_pair_geometry(chip_asc, chip_no_orb)
    with pytest.raises(ValueError, match="geometry mismatch"):
        compute_sar_delta_sigma0(arr, arr, None, 130, "ASC", "ASC")

    # Matched orbit + direction -> succeeds
    ok, note = validate_chip_pair_geometry(chip_asc, _make_chip("c_asc2", relative_orbit=130))
    assert ok is True
    assert "130" in note
    res = compute_sar_delta_sigma0(arr, arr + 4.0, 130, 130, "ASC", "ASC")
    assert res["mean_delta_db"] == pytest.approx(4.0, abs=1e-4)
    assert res["pos_change_fraction"] == pytest.approx(1.0, abs=1e-5)


def test_cloud_honesty_occlusion_and_fallback() -> None:
    # 85% cloudy via SCL mask (values 8, 9, 10 = cloud; 4 = clear vegetation)
    scl = np.full((100, 100), 4, dtype=np.uint8)
    scl[:85, :] = 9
    frac, occluded, reason, source = compute_scl_cloud_fraction(scl, item_cloud_cover_pct=5.0)
    assert source == "SCL"
    assert frac == pytest.approx(0.85, abs=1e-4)
    assert occluded is True
    assert reason is not None
    assert "0.85" in reason
    assert "SAR_VV_VH" in CLOUD_FALLBACK_MODALITIES
    assert "NO2_PLUME" in CLOUD_FALLBACK_MODALITIES

    # Boundary check via metadata fallback: 40% clear, 41% occluded
    frac_40, occ_40, reason_40, src_40 = compute_scl_cloud_fraction(None, item_cloud_cover_pct=40.0)
    assert src_40 == "eo:cloud_cover"
    assert frac_40 == pytest.approx(0.40, abs=1e-4)
    assert occ_40 is False
    assert reason_40 is None

    frac_85, occ_85, reason_85, _ = compute_scl_cloud_fraction(None, item_cloud_cover_pct=85.0)
    assert frac_85 == pytest.approx(0.85, abs=1e-4)
    assert occ_85 is True
    assert reason_85 is not None and "0.85" in reason_85

    # All optical detectors MUST report OCCLUDED with zero silent interpolation
    band = np.full((32, 32), 0.5, dtype=np.float32)
    rgb = np.full((32, 32, 3), 0.5, dtype=np.float32)

    ndwi = compute_ndwi_water_mask(band, band, occluded=True)
    assert ndwi["occluded"] is True
    assert ndwi["confidence"] == "OCCLUDED"
    assert ndwi["valid_fraction"] == 0.0
    assert not np.any(ndwi["mask"])

    swir = compute_swir_thermal_score(band, band + 0.3, occluded=True)
    assert swir["occluded"] is True
    assert swir["confidence"] == "OCCLUDED"
    assert swir["hotspot_pixels"] == 0

    struct = compute_structural_footprint_change(rgb, rgb + 0.4, gsd_m=10.0, occluded=True)
    assert struct["occluded"] is True
    assert struct["confidence"] == "OCCLUDED"
    assert struct["polygon_count"] == 0

    tank = compute_tank_shadow_proxy(band, band, has_large_tanks=True, occluded=True)
    assert tank["occluded"] is True
    assert tank["status"] == "OCCLUDED"
    assert tank["confidence"] == "OCCLUDED"
    assert tank["fill_proxy_index"] is None


def test_strict_roi_bbox_h3_and_leontief_discipline() -> None:
    rois = build_roi_registry()
    assert len(rois) == 35
    ids = [r.roi_id for r in rois]
    assert len(set(ids)) == 35

    for roi in rois:
        min_lon, min_lat, max_lon, max_lat = roi.bbox
        assert min_lon < max_lon
        assert min_lat < max_lat
        ew_km = _haversine_km(roi.lat, min_lon, roi.lat, max_lon)
        ns_km = _haversine_km(min_lat, roi.lon, max_lat, roi.lon)
        assert ew_km <= 26.0, f"{roi.roi_id} EW span {ew_km:.2f} km > 26 km"
        assert ns_km <= 26.0, f"{roi.roi_id} NS span {ns_km:.2f} km > 26 km"

        assert h3.is_valid_cell(roi.h3_r3) and h3.get_resolution(roi.h3_r3) == 3
        assert h3.is_valid_cell(roi.h3_r5) and h3.get_resolution(roi.h3_r5) == 5
        assert h3.is_valid_cell(roi.h3_r7) and h3.get_resolution(roi.h3_r7) == 7
        assert len(roi.h3_r5_boundary) >= 4
        assert roi.h3_r5_boundary[0] == roi.h3_r5_boundary[-1]

    assert DEFAULT_LEONTIEF_PATH.exists(), f"Missing {DEFAULT_LEONTIEF_PATH}"
    validation = validate_against_leontief(rois, DEFAULT_LEONTIEF_PATH)
    assert validation["missing_nodes"] == []
