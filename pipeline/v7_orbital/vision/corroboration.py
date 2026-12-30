"""Strict bitemporal filtering and anti-echo multi-sensor corroboration.

Rule:
- Trailing baselines use ONLY observations with `valid_from < T_v` AND `ingested_at <= T_k`.
- Current-window detections are filtered to `valid_from <= T_v` AND `ingested_at <= T_k`.
- A detection is marked `corroborated = True` ONLY when:
  (a) >= 2 distinct sensors corroborate the same ROI/H3 neighborhood (k=1 ring) in-window, OR
  (b) the same detector type & H3 neighborhood persisted in >= 2 trailing passes.
"""

from __future__ import annotations

from datetime import UTC, datetime

import h3

from pipeline.v7_orbital.vision.schemas import VisionDetection


def parse_utc(iso: str) -> datetime:
    s = iso.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def filter_trailing_history(
    history: list[VisionDetection],
    tv_utc: str,
    tk_utc: str,
) -> list[VisionDetection]:
    """Strictly select history with `valid_from < T_v` AND `ingested_at <= T_k`."""
    tv = parse_utc(tv_utc)
    tk = parse_utc(tk_utc)
    out: list[VisionDetection] = []
    for d in history:
        if parse_utc(d.valid_from) < tv and parse_utc(d.ingested_at) <= tk:
            out.append(d)
    # Deterministic order for reproducible statistics
    out.sort(key=lambda x: (x.valid_from, x.ingested_at, x.detection_id))
    return out


def filter_current_window(
    detections: list[VisionDetection],
    tv_utc: str,
    tk_utc: str,
) -> list[VisionDetection]:
    """Strictly enforce no-lookahead: `valid_from <= T_v` AND `ingested_at <= T_k`."""
    tv = parse_utc(tv_utc)
    tk = parse_utc(tk_utc)
    out = [
        d
        for d in detections
        if parse_utc(d.valid_from) <= tv and parse_utc(d.ingested_at) <= tk
    ]
    out.sort(key=lambda x: (x.roi_id, x.detector_type, x.detection_id))
    return out


def _neighbor_cells(cell: str) -> set[str]:
    try:
        return set(h3.grid_disk(cell, 1))
    except Exception:
        return {cell}


# Strict phenomenon-sensor compatibility map: cross-phenomenon events
# (e.g., an industrial thermal anomaly) MUST NEVER corroborate a vessel detection.
COMPATIBLE_SENSORS_BY_DETECTOR: dict[str, set[str]] = {
    "thermal_flaring": {"LANDSAT_LWIR11", "S2_NHI", "FIRMS"},
    "vessel_os_cfar": {"S1_VV", "AIS", "S2_OPTICAL_VESSEL"},
    "berth_occupancy": {"S1_VV", "S2_MNDWI"},
    "structural_mining_change": {"S2_NDBI_NDVI", "S1_VV"},
    "tier2_embedding_drift": {"CLAY_EMBEDDING", "S2_NDBI_NDVI", "S1_VV"},
}


def apply_anti_echo_corroboration(
    detections: list[VisionDetection],
    trailing_history: list[VisionDetection],
    tv_utc: str,
    tk_utc: str,
) -> list[VisionDetection]:
    """Mark `corroborated = True` only with compatible >=2 sensors or >=2 trailing passes."""
    valid_history = filter_trailing_history(trailing_history, tv_utc, tk_utc)
    valid_current = filter_current_window(detections, tv_utc, tk_utc)

    results: list[VisionDetection] = []
    for det in valid_current:
        neighborhood = _neighbor_cells(det.h3_r7)
        allowed_sensors = COMPATIBLE_SENSORS_BY_DETECTOR.get(det.detector_type, set(det.sensors))
        sensors_seen = {s for s in det.sensors if s in allowed_sensors}
        if det.detector_type == "vessel_os_cfar" and det.ais_status == "ais_matched":
            sensors_seen.add("AIS")

        # (a) Cross-sensor corroboration strictly within the SAME detector class / phenomenon
        for other in valid_current:
            if other.roi_id != det.roi_id or other.detection_id == det.detection_id:
                continue
            if other.detector_type != det.detector_type:
                continue
            if other.h3_r7 in neighborhood:
                sensors_seen.update(s for s in other.sensors if s in allowed_sensors)

        # (b) Persistence of the SAME detector class across distinct trailing passes (< T_v, <= T_k)
        # Exclude synthetic/metric backfill records from inflating cross-pass corroboration counts
        prior_passes: set[str] = set()
        for prev in valid_history:
            if prev.roi_id != det.roi_id:
                continue
            if prev.metadata.get("backfill"):
                continue
            if prev.detector_type == det.detector_type and prev.h3_r7 in neighborhood:
                prior_passes.add(prev.valid_from[:13])
                sensors_seen.update(s for s in prev.sensors if s in allowed_sensors)

        is_corroborated = (not det.warmup) and (len(sensors_seen) >= 2 or len(prior_passes) >= 2)
        merged_sensors = sorted(sensors_seen or set(det.sensors))
        meta = dict(det.metadata)
        meta["corroboration_reason"] = (
            "warmup_gated"
            if det.warmup
            else (
                "multi_sensor_compatible"
                if len(sensors_seen) >= 2
                else ("multi_pass_persistence" if len(prior_passes) >= 2 else "single_pass_single_sensor")
            )
        )
        meta["prior_matching_passes"] = len(prior_passes)

        results.append(
            det.model_copy(
                update={
                    "corroborated": is_corroborated,
                    "sensors": merged_sensors,
                    "metadata": meta,
                }
            )
        )

    results.sort(key=lambda x: (x.roi_id, x.detector_type, x.detection_id))
    return results
