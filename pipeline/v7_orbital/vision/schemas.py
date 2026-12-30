"""Strict Pydantic v2 schemas and DetectorProtocol for Neton v7 Vision.

Enforces bitemporal lineage `(T_v, T_k)`, SHA-256 provenance, H3 res 7
spatial indexing, and zero arbitrary unvalidated fields.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol, runtime_checkable

import numpy as np
from numpy.typing import NDArray
from pydantic import BaseModel, ConfigDict, Field

MaskQuality = Literal["HIGH", "PARTIAL", "FALLBACK_H3"]
PriorClass = Literal[
    "water_navigable",
    "anchorage_zone",
    "berth_slot",
    "industrial_unit",
    "flare_zone",
    "ref_ring",
    "expansion_buffer",
    "pit_active_zone",
]
DetectorType = Literal[
    "berth_occupancy",
    "vessel_os_cfar",
    "thermal_flaring",
    "structural_mining_change",
    "tier2_embedding_drift",
]
AisStatus = Literal["ais_matched", "dark_candidate", "unmatched_no_ais_coverage", "not_applicable"]
AisCoverage = Literal["COVERED", "NO_COVERAGE", "NOT_APPLICABLE"]


class StrictVisionModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


class PriorMaskFeature(StrictVisionModel):
    feature_id: str
    roi_id: str
    prior_class: PriorClass
    source: str
    osm_id: str | None = None
    h3_r7: str | None = None
    area_m2: float = Field(ge=0.0)
    geometry: dict[str, Any]


class RoiPriorMasks(StrictVisionModel):
    schema_version: str = "neton-v7-prior-masks-1.0.0"
    roi_id: str
    generated_at_utc: str
    mask_quality: MaskQuality
    osm_sha256: str
    water_source: str
    bbox: tuple[float, float, float, float]
    counts_by_class: dict[str, int] = Field(default_factory=dict)
    raw_counts_by_class: dict[str, int] = Field(default_factory=dict)
    truncated_by_class: dict[str, bool] = Field(default_factory=dict)
    features: list[PriorMaskFeature] = Field(default_factory=list)
    notes: list[str] = Field(default_factory=list)


class VisionDetection(StrictVisionModel):
    detection_id: str
    roi_id: str
    detector_type: DetectorType
    bbox: tuple[float, float, float, float]
    centroid_lonlat: tuple[float, float]
    h3_r7: str
    confidence: float = Field(ge=0.0, le=1.0)
    z_score: float | None = None
    metric_value: float
    metric_unit: str
    sensor_source: str
    sensors: list[str]
    corroborated: bool = False
    warmup: bool = False
    ais_status: AisStatus = "not_applicable"
    ais_coverage: AisCoverage = "NOT_APPLICABLE"
    evidence_sha256: str
    valid_from: str  # T_v
    ingested_at: str  # T_k
    linked_edge_hint: str | None = None
    metadata: dict[str, str | float | int | bool | None] = Field(default_factory=dict)


class VisionSummaryPayload(StrictVisionModel):
    schema_version: str = "neton-v7-vision-summary-1.0.0"
    generated_at_utc: str
    tv_utc: str
    tk_utc: str
    rois_processed: list[str]
    mask_quality_by_roi: dict[str, MaskQuality]
    counts_by_detector: dict[str, int]
    counts_by_roi: dict[str, int]
    corroborated_count: int
    dark_vessel_candidates: int
    detections_count: int
    elapsed_s: float
    rss_peak_mb: float
    gpu_status: str
    tier2_status: str


FloatArray = NDArray[np.floating[Any]]
BoolArray = NDArray[np.bool_]


@dataclass(frozen=True)
class PointObservation:
    """Timestamped AIS, PortWatch, or FIRMS point observation for matching."""

    obs_id: str
    source: str
    lat: float
    lon: float
    valid_from: str  # T_v
    ingested_at: str  # T_k
    value: float = 0.0
    label: str = ""


@dataclass
class AlignedRasters:
    """Co-registered rasters over an ROI bounding box."""

    roi_id: str
    bbox: tuple[float, float, float, float]  # (min_lon, min_lat, max_lon, max_lat)
    gsd_m: float
    shape: tuple[int, int]  # (height, width)
    s1_vv: FloatArray | None = None
    s1_vh: FloatArray | None = None
    s2_green: FloatArray | None = None  # B03
    s2_red: FloatArray | None = None  # B04
    s2_nir: FloatArray | None = None  # B08
    s2_swir16: FloatArray | None = None  # B11
    s2_swir22: FloatArray | None = None  # B12
    s2_scl: NDArray[np.integer[Any]] | None = None
    landsat_lwir11: FloatArray | None = None  # DN uint16 or Kelvin
    landsat_is_kelvin: bool = False
    firms_points: list[PointObservation] = field(default_factory=list)
    ais_points: list[PointObservation] = field(default_factory=list)
    valid_from_by_sensor: dict[str, str] = field(default_factory=dict)
    ingested_at_by_sensor: dict[str, str] = field(default_factory=dict)
    sha256_by_sensor: dict[str, str] = field(default_factory=dict)
    # Optional explicit prior masks raster override for tests or precomputed masks
    raster_masks: dict[str, BoolArray] = field(default_factory=dict)


@runtime_checkable
class DetectorProtocol(Protocol):
    """Unified detector contract for Tier 1 and Tier 2 orbital detectors."""

    name: DetectorType

    def run(
        self,
        roi_id: str,
        masks: RoiPriorMasks,
        aligned_rasters: AlignedRasters,
        tv_utc: str,
        tk_utc: str,
        trailing_history: list[VisionDetection],
    ) -> list[VisionDetection]:
        ...
