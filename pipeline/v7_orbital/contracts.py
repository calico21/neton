"""Locked Pydantic v2 schemas for Neton v7 Orbital World Model.

Shared JSON contract between Python (`pipeline/v7_orbital/`) and the
Next.js Vercel frontend (`web_v7/lib/types.ts`). Every observation,
chip, detection, prediction, and assertion enforces strict bitemporal
lineage `(T_v, T_k)` and SHA-256 provenance.
"""

from __future__ import annotations

from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

FeedStatus = Literal[
    "OK",
    "DEGRADED",
    "AUTH_REQUIRED",
    "RATE_LIMITED",
    "NO_RECENT_PASS",
    "INSUFFICIENT_PASSES",
    "EXCLUDED_POLICY",
    "OFFLINE_FALLBACK",
]

RoiCategory = Literal["chokepoint", "semiconductor", "energy_materials"]

Modality = Literal[
    "OPTICAL_RGB",
    "SWIR_THERMAL",
    "THERMAL_TIRS",
    "SAR_VV_VH",
    "NO2_PLUME",
    "FIRMS_VIIRS",
]

PassDirection = Literal["ASC", "DESC", "NADIR"]

EdgeChannel = Literal[
    "supply_volume",
    "input_cost",
    "freight_rate",
    "regulatory_access",
    "revenue_demand",
    "substitutability",
    "epistemic",
]

AssertionRelation = Literal["CORROBORATES", "CONTRADICTS", "NEUTRAL"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)


# ---------------------------------------------------------------------------
# 1. ROI Registry (`rois.json`)
# ---------------------------------------------------------------------------


class RoiDefinition(StrictModel):
    roi_id: str
    name: str
    category: RoiCategory
    country: str
    region: str
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    # [min_lon, min_lat, max_lon, max_lat] WGS-84, clipped <= ~25 km span
    bbox: tuple[float, float, float, float]
    h3_r3: str
    h3_r5: str
    h3_r7: str
    h3_r5_boundary: list[tuple[float, float]]  # [[lon, lat], ...] closed ring
    linked_node_ids: list[str]
    has_large_tanks: bool = False
    has_flaring: bool = False
    is_maritime_chokepoint: bool = False
    primary_observables: list[str]
    notes: str = ""


class RoisPayload(StrictModel):
    schema_version: str = "neton-v7-rois-1.0.0"
    generated_at_utc: str
    count_total: int
    count_by_category: dict[str, int]
    rois: list[RoiDefinition]


# ---------------------------------------------------------------------------
# 2. Orbital TLEs & Overpass Planner (`tles.json`, `passes.json`)
# ---------------------------------------------------------------------------


class TleRecord(StrictModel):
    norad_id: int
    name: str
    constellation: str
    sensor_class: Literal["SAR_C", "OPTICAL_MSI", "THERMAL_TIRS", "ATMOS_TROPOMI", "VIIRS_THERMAL"]
    nominal_resolution_m: float
    swath_km: float
    line1: str
    line2: str
    tle_epoch_utc: str
    tle_age_hours: float
    is_stale: bool
    source_url: str
    sha256: str
    ground_track_preview: list[tuple[float, float, float]] = Field(
        default_factory=list
    )  # [lon, lat, alt_km] from -45m to +90m
    pass_direction_now: PassDirection = "NADIR"


class TlesPayload(StrictModel):
    schema_version: str = "neton-v7-tles-1.0.0"
    fetched_at_utc: str
    ingested_at_utc: str
    status: FeedStatus
    source: str
    satellites: list[TleRecord]
    warnings: list[str] = Field(default_factory=list)


class OverpassEvent(StrictModel):
    pass_id: str
    roi_id: str
    norad_id: int
    satellite_name: str
    sensor_class: str
    aos_utc: str
    tca_utc: str
    los_utc: str
    max_elevation_deg: float
    pass_direction: PassDirection
    cloud_cover_forecast_pct: float | None = None
    recommended_modality: Literal["OPTICAL_OK", "FORCE_SAR_S5P", "THERMAL_NIGHT_OK", "UNKNOWN"]
    weather_source: str = "open-meteo"


class PassesPayload(StrictModel):
    schema_version: str = "neton-v7-passes-1.0.0"
    generated_at_utc: str
    horizon_hours: int
    weather_status: FeedStatus
    passes: list[OverpassEvent]
    next_pass_by_roi: dict[str, OverpassEvent]


# ---------------------------------------------------------------------------
# 3. Imagery Chips & Physical Detections (`chip_manifest.json`, `detections_<roi>.json`)
# ---------------------------------------------------------------------------


class ChipArtifact(StrictModel):
    chip_id: str
    roi_id: str
    sensor: str
    platform: str
    stac_collection: str
    item_id: str
    acquired_at_utc: str  # T_v
    published_at_utc: str  # T_k (provider publication)
    ingested_at_utc: str  # T_k (local ingest)
    bbox: tuple[float, float, float, float]
    width_px: int
    height_px: int
    gsd_m: float
    relative_orbit: int | None = None
    pass_direction: PassDirection = "NADIR"
    cloud_fraction: float | None = Field(default=None, ge=0.0, le=1.0)
    optical_occluded: bool = False
    fallback_reason: str | None = None
    bands_available: list[str]
    overlay_paths: dict[str, str]  # band_key -> relative path inside bundle
    sha256: str
    source_url: str
    is_real_imagery: bool = True


class ChipPair(StrictModel):
    roi_id: str
    sensor: str
    pair_valid: bool
    geometry_match_note: str
    previous_chip: ChipArtifact
    latest_chip: ChipArtifact
    diff_overlay_path: str | None = None
    diff_sha256: str | None = None
    optical_occluded: bool = False
    fallback_modalities: list[str] = Field(default_factory=list)


class ChipManifestPayload(StrictModel):
    schema_version: str = "neton-v7-chips-1.0.0"
    generated_at_utc: str
    total_chips: int
    total_bytes: int
    optical_occluded_count: int
    status: FeedStatus
    pairs_by_roi: dict[str, list[ChipPair]]
    chips_by_id: dict[str, ChipArtifact]
    warnings: list[str] = Field(default_factory=list)


class PhysicalFeatureRecord(StrictModel):
    feature_id: str
    roi_id: str
    chip_id: str
    detector_name: str
    observable_channel: str
    value: float
    unit: str
    baseline_value: float | None = None
    z_score: float | None = None
    confidence: Literal["HIGH", "MEDIUM", "LOW", "OCCLUDED"]
    physical_scale_note: str
    acquired_at_utc: str  # T_v
    published_at_utc: str  # T_k
    source_sha256: str
    locator: str


class DetectionGeoJson(StrictModel):
    type: Literal["FeatureCollection"] = "FeatureCollection"
    features: list[dict[str, object]] = Field(default_factory=list)


class RoiDetectionsPayload(StrictModel):
    schema_version: str = "neton-v7-detections-1.0.0"
    roi_id: str
    generated_at_utc: str
    acquired_at_utc: str | None = None  # T_v
    published_at_utc: str | None = None  # T_k
    optical_occluded: bool = False
    fallback_used: list[str] = Field(default_factory=list)
    physical_features: list[PhysicalFeatureRecord] = Field(default_factory=list)
    summary_counts: dict[str, int] = Field(default_factory=dict)
    geojson: DetectionGeoJson = Field(default_factory=DetectionGeoJson)
    status: FeedStatus = "OK"


# ---------------------------------------------------------------------------
# 4. Surprise Model, Evidence & HypothesisDossier (`surprise_events.json`)
# ---------------------------------------------------------------------------


class EvidenceCitation(StrictModel):
    evidence_id: str
    source: str
    title: str
    verbatim_quote: str
    published_at_utc: str  # T_k
    valid_at_utc: str  # T_v
    artifact_sha256: str
    locator: str
    url: str | None = None
    cluster_id: str | None = None
    direction: AssertionRelation = "NEUTRAL"


class ChannelPrediction(StrictModel):
    channel: str
    y_hat: float
    y_obs: float | None = None
    aci_low: float
    aci_high: float
    aci_width: float
    nu_residual: float | None = None
    surprise_score: float | None = None
    persistence_y_hat: float
    climatology_y_hat: float | None = None


class ChannelScorecard(StrictModel):
    channel: str
    n_passes: int
    status: Literal["SCORED", "INSUFFICIENT_PASSES"]
    rmse_model: float | None = None
    rmse_persistence: float | None = None
    delta_rmse_pct: float | None = None
    mae_model: float | None = None
    aci_coverage: float | None = None
    nominal_coverage: float = 0.80
    model_family: str = "persistence_fallback"
    note: str = ""


class HypothesisDossier(StrictModel):
    dossier_id: str
    roi_id: str
    generated_at_utc: str
    badge: Literal["DETERMINISTIC_TEMPLATE", "LLM_VERIFIED"]
    model_name: str | None = None
    summary: str
    key_findings: list[str]
    contradictions: list[str]
    citations: list[EvidenceCitation]
    grounding_rejection_rate: float = 0.0
    sha256: str


class SurpriseEvent(StrictModel):
    event_id: str
    roi_id: str
    chip_id: str | None = None
    acquired_at_utc: str  # T_v
    predicted_at_utc: str  # T_k <= t_k
    observed_published_at_utc: str  # T_k of sat observation
    max_abs_surprise: float
    relation: AssertionRelation
    contradiction_entropy_h: float
    anti_echo_cluster_count: int
    channels: list[ChannelPrediction]
    evidence: list[EvidenceCitation]
    dossier: HypothesisDossier
    is_retracted: bool = False
    supersedes_event_id: str | None = None


class SurpriseEventsPayload(StrictModel):
    schema_version: str = "neton-v7-surprise-1.0.0"
    generated_at_utc: str
    model_status: FeedStatus
    nominal_aci_coverage: float = 0.80
    scorecards: list[ChannelScorecard]
    events: list[SurpriseEvent]
    latest_by_roi: dict[str, SurpriseEvent]
    grounding_rejection_rate: float = 0.0


# ---------------------------------------------------------------------------
# 5. Causal Supply-Chain Graph (`graph_causal.json`)
# ---------------------------------------------------------------------------


class GraphNode(StrictModel):
    node_id: str
    node_type: str
    label: str
    cluster: str
    region: str = ""
    lat: float | None = None
    lon: float | None = None
    roi_id: str | None = None
    baseline_stress: float = 0.0
    buffer_b: float = 0.15


class GraphEdge(StrictModel):
    edge_id: str
    src: str
    dst: str
    channel: EdgeChannel
    signed_weight: float
    substitutability_sigma: float = 0.25
    rationale: str = ""
    source_sha256: str = ""


class GraphCausalPayload(StrictModel):
    schema_version: str = "neton-v7-graph-1.0.0"
    generated_at_utc: str
    source_leontief_sha256: str
    gamma_damping: float
    rho_w_eff: float
    rho_cap: float = 0.90
    n_nodes: int
    n_edges: int
    nodes: list[GraphNode]
    edges: list[GraphEdge]


# ---------------------------------------------------------------------------
# 6. Live Layers, Sensor Health & Market Shadow
# ---------------------------------------------------------------------------


class LayerItem(StrictModel):
    item_id: str
    lat: float
    lon: float
    label: str
    severity: float = 0.0
    timestamp_utc: str
    meta: dict[str, str | float | int | bool | None] = Field(default_factory=dict)


class LiveLayerSnapshot(StrictModel):
    layer_id: str
    label: str
    status: FeedStatus
    fetched_at_utc: str
    age_s: float
    cadence_hint: str
    item_count: int
    source_url: str
    note: str = ""
    items: list[LayerItem] = Field(default_factory=list)


class LiveLayersPayload(StrictModel):
    schema_version: str = "neton-v7-layers-1.0.0"
    generated_at_utc: str
    layers: dict[str, LiveLayerSnapshot]


class SensorHealthRecord(StrictModel):
    feed_id: str
    category: str
    status: FeedStatus
    last_t_k_utc: str | None = None
    age_hours: float | None = None
    http_status: int | None = None
    latency_ms: float | None = None
    cloud_fallback_count: int = 0
    grounding_rejection_rate: float | None = None
    delta_rmse_vs_persistence: float | None = None
    cadence_note: str
    detail: str = ""


class SensorHealthPayload(StrictModel):
    schema_version: str = "neton-v7-health-1.0.0"
    generated_at_utc: str
    sensors: list[SensorHealthRecord]


class MarketShadowStrategy(StrictModel):
    strategy_id: str
    label: str
    source_commit: str
    window: str
    sharpe_net: float | None = None
    sortino_net: float | None = None
    max_dd_pct: float | None = None
    ann_return_pct: float | None = None
    note: str = ""


class MarketShadowPayload(StrictModel):
    schema_version: str = "neton-v7-market-shadow-1.0.0"
    generated_at_utc: str
    read_only: bool = True
    disclaimer: str = (
        "Strictly read-only contextual shadow ledger. Neton v7 is an orbital & "
        "multi-source intelligence network, NOT a trading bot."
    )
    aci_vol_ratio_latest: float | None = None
    aci_regime_label: str = "UNKNOWN"
    strategies: list[MarketShadowStrategy]
    sources: dict[str, str] = Field(default_factory=dict)


# ---------------------------------------------------------------------------
# 7. Atomic Bundle Manifest (`manifest.json`)
# ---------------------------------------------------------------------------


class ArtifactEntry(StrictModel):
    path: str
    sha256: str
    bytes: int
    updated_at_utc: str


class BundleManifest(StrictModel):
    schema_version: str = "neton-v7-manifest-1.0.0"
    bundle_id: str
    generated_at_utc: str
    storage_backend: Literal["local_snapshot", "cloudflare_r2"]
    freshness_summary: dict[str, str]
    counts: dict[str, int]
    artifacts: dict[str, ArtifactEntry]


def parse_utc(ts: str) -> datetime:
    """Parse an ISO-8601 UTC timestamp strictly."""
    normalized = ts.replace("Z", "+00:00")
    dt = datetime.fromisoformat(normalized)
    if dt.tzinfo is None:
        raise ValueError(f"Timestamp missing timezone info: {ts!r}")
    return dt
