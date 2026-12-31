/**
 * Locked TypeScript contracts matching `pipeline/v7_orbital/contracts.py`.
 * Zero secrets, zero trading execution types.
 */

export type FeedStatus =
  | "OK"
  | "DEGRADED"
  | "AUTH_REQUIRED"
  | "RATE_LIMITED"
  | "NO_RECENT_PASS"
  | "INSUFFICIENT_PASSES"
  | "EXCLUDED_POLICY"
  | "OFFLINE_FALLBACK";

export type RoiCategory = "chokepoint" | "semiconductor" | "energy_materials";
export type PassDirection = "ASC" | "DESC" | "NADIR";
export type AssertionRelation = "CORROBORATES" | "CONTRADICTS" | "NEUTRAL";
export type EdgeChannel =
  | "supply_volume"
  | "input_cost"
  | "freight_rate"
  | "regulatory_access"
  | "revenue_demand"
  | "substitutability"
  | "epistemic";

export interface RoiDefinition {
  roi_id: string;
  name: string;
  category: RoiCategory;
  country: string;
  region: string;
  lat: number;
  lon: number;
  bbox: [number, number, number, number];
  h3_r3: string;
  h3_r5: string;
  h3_r7: string;
  h3_r5_boundary: [number, number][];
  linked_node_ids: string[];
  has_large_tanks: boolean;
  has_flaring: boolean;
  is_maritime_chokepoint: boolean;
  primary_observables: string[];
  notes: string;
}

export interface RoisPayload {
  schema_version: string;
  generated_at_utc: string;
  count_total: number;
  count_by_category: Record<string, number>;
  rois: RoiDefinition[];
}

export interface TleRecord {
  norad_id: number;
  name: string;
  constellation: string;
  sensor_class: "SAR_C" | "OPTICAL_MSI" | "THERMAL_TIRS" | "ATMOS_TROPOMI" | "VIIRS_THERMAL";
  nominal_resolution_m: number;
  swath_km: number;
  line1: string;
  line2: string;
  tle_epoch_utc: string;
  tle_age_hours: number;
  is_stale: boolean;
  source_url: string;
  sha256: string;
  ground_track_preview: [number, number, number][];
  pass_direction_now: PassDirection;
}

export interface TlesPayload {
  schema_version: string;
  fetched_at_utc: string;
  ingested_at_utc: string;
  status: FeedStatus;
  source: string;
  satellites: TleRecord[];
  warnings: string[];
}

export interface OverpassEvent {
  pass_id: string;
  roi_id: string;
  norad_id: number;
  satellite_name: string;
  sensor_class: string;
  aos_utc: string;
  tca_utc: string;
  los_utc: string;
  max_elevation_deg: number;
  pass_direction: PassDirection;
  cloud_cover_forecast_pct: number | null;
  recommended_modality: "OPTICAL_OK" | "FORCE_SAR_S5P" | "THERMAL_NIGHT_OK" | "UNKNOWN";
  weather_source: string;
}

export interface PassesPayload {
  schema_version: string;
  generated_at_utc: string;
  horizon_hours: number;
  weather_status: FeedStatus;
  passes: OverpassEvent[];
  next_pass_by_roi: Record<string, OverpassEvent>;
}

export interface ChipArtifact {
  chip_id: string;
  roi_id: string;
  sensor: string;
  platform: string;
  stac_collection: string;
  item_id: string;
  acquired_at_utc: string;
  published_at_utc: string;
  ingested_at_utc: string;
  bbox: [number, number, number, number];
  width_px: number;
  height_px: number;
  gsd_m: number;
  relative_orbit: number | null;
  pass_direction: PassDirection;
  cloud_fraction: number | null;
  optical_occluded: boolean;
  fallback_reason: string | null;
  bands_available: string[];
  overlay_paths: Record<string, string>;
  sha256: string;
  source_url: string;
  is_real_imagery: boolean;
}

export interface ChipPair {
  roi_id: string;
  sensor: string;
  pair_valid: boolean;
  geometry_match_note: string;
  previous_chip: ChipArtifact;
  latest_chip: ChipArtifact;
  diff_overlay_path: string | null;
  diff_sha256: string | null;
  optical_occluded: boolean;
  fallback_modalities: string[];
}

export interface ChipManifestPayload {
  schema_version: string;
  generated_at_utc: string;
  total_chips: number;
  total_bytes: number;
  optical_occluded_count: number;
  status: FeedStatus;
  pairs_by_roi: Record<string, ChipPair[]>;
  chips_by_id: Record<string, ChipArtifact>;
  warnings: string[];
}

export interface PhysicalFeatureRecord {
  feature_id: string;
  roi_id: string;
  chip_id: string;
  detector_name: string;
  observable_channel: string;
  value: number;
  unit: string;
  baseline_value: number | null;
  z_score: number | null;
  confidence: "HIGH" | "MEDIUM" | "LOW" | "OCCLUDED";
  physical_scale_note: string;
  acquired_at_utc: string;
  published_at_utc: string;
  source_sha256: string;
  locator: string;
}

export interface RoiDetectionsPayload {
  schema_version: string;
  roi_id: string;
  generated_at_utc: string;
  acquired_at_utc: string | null;
  published_at_utc: string | null;
  optical_occluded: boolean;
  fallback_used: string[];
  physical_features: PhysicalFeatureRecord[];
  summary_counts: Record<string, number>;
  geojson: {
    type: "FeatureCollection";
    features: Record<string, unknown>[];
  };
  status: FeedStatus;
}

export interface EvidenceCitation {
  evidence_id: string;
  source: string;
  title: string;
  verbatim_quote: string;
  published_at_utc: string;
  valid_at_utc: string;
  artifact_sha256: string;
  locator: string;
  url: string | null;
  cluster_id: string | null;
  direction: AssertionRelation;
}

export interface ChannelPrediction {
  channel: string;
  y_hat: number;
  y_obs: number | null;
  aci_low: number;
  aci_high: number;
  aci_width: number;
  nu_residual: number | null;
  surprise_score: number | null;
  persistence_y_hat: number;
  climatology_y_hat: number | null;
}

export interface ChannelScorecard {
  channel: string;
  n_passes: number;
  status: "SCORED" | "INSUFFICIENT_PASSES";
  rmse_model: number | null;
  rmse_persistence: number | null;
  delta_rmse_pct: number | null;
  mae_model: number | null;
  aci_coverage: number | null;
  nominal_coverage: number;
  model_family: string;
  note: string;
}

export interface HypothesisDossier {
  dossier_id: string;
  roi_id: string;
  generated_at_utc: string;
  badge: "DETERMINISTIC_TEMPLATE" | "LLM_VERIFIED";
  model_name: string | null;
  summary: string;
  key_findings: string[];
  contradictions: string[];
  citations: EvidenceCitation[];
  grounding_rejection_rate: number;
  sha256: string;
}

export interface SurpriseEvent {
  event_id: string;
  roi_id: string;
  chip_id: string | null;
  acquired_at_utc: string;
  predicted_at_utc: string;
  observed_published_at_utc: string;
  max_abs_surprise: number;
  relation: AssertionRelation;
  contradiction_entropy_h: number;
  anti_echo_cluster_count: number;
  channels: ChannelPrediction[];
  evidence: EvidenceCitation[];
  dossier: HypothesisDossier;
  is_retracted: boolean;
  supersedes_event_id: string | null;
}

export interface SurpriseEventsPayload {
  schema_version: string;
  generated_at_utc: string;
  model_status: FeedStatus;
  nominal_aci_coverage: number;
  scorecards: ChannelScorecard[];
  events: SurpriseEvent[];
  latest_by_roi: Record<string, SurpriseEvent>;
  grounding_rejection_rate: number;
}

export interface GraphNode {
  node_id: string;
  node_type: string;
  label: string;
  cluster: string;
  region: string;
  lat: number | null;
  lon: number | null;
  roi_id: string | null;
  baseline_stress: number;
  buffer_b: number;
}

export interface GraphEdge {
  edge_id: string;
  src: string;
  dst: string;
  channel: EdgeChannel;
  signed_weight: number;
  substitutability_sigma: number;
  rationale: string;
  source_sha256: string;
}

export interface GraphCausalPayload {
  schema_version: string;
  generated_at_utc: string;
  source_leontief_sha256: string;
  gamma_damping: number;
  rho_w_eff: number;
  rho_cap: number;
  n_nodes: number;
  n_edges: number;
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export interface LayerItem {
  item_id: string;
  lat: number;
  lon: number;
  label: string;
  severity: number;
  timestamp_utc: string;
  meta: Record<string, string | number | boolean | null>;
}

export interface LiveLayerSnapshot {
  layer_id: string;
  label: string;
  status: FeedStatus;
  fetched_at_utc: string;
  age_s: number;
  cadence_hint: string;
  item_count: number;
  source_url: string;
  note: string;
  items: LayerItem[];
}

export interface LiveLayersPayload {
  schema_version: string;
  generated_at_utc: string;
  layers: Record<string, LiveLayerSnapshot>;
}

export interface SensorHealthRecord {
  feed_id: string;
  category: string;
  status: FeedStatus;
  last_t_k_utc: string | null;
  age_hours: number | null;
  http_status: number | null;
  latency_ms: number | null;
  cloud_fallback_count: number;
  grounding_rejection_rate: number | null;
  delta_rmse_vs_persistence: number | null;
  cadence_note: string;
  detail: string;
}

export interface SensorHealthPayload {
  schema_version: string;
  generated_at_utc: string;
  sensors: SensorHealthRecord[];
}

export interface MarketShadowStrategy {
  strategy_id: string;
  label: string;
  source_commit: string;
  window: string;
  sharpe_net: number | null;
  sortino_net: number | null;
  max_dd_pct: number | null;
  ann_return_pct: number | null;
  note: string;
}

export interface MarketShadowPayload {
  schema_version: string;
  generated_at_utc: string;
  read_only: boolean;
  disclaimer: string;
  aci_vol_ratio_latest: number | null;
  aci_regime_label: string;
  strategies: MarketShadowStrategy[];
  sources: Record<string, string>;
}

export interface ArtifactEntry {
  path: string;
  sha256: string;
  bytes: number;
  updated_at_utc: string;
}

export interface BundleManifest {
  schema_version: string;
  bundle_id: string;
  generated_at_utc: string;
  storage_backend: "local_snapshot" | "cloudflare_r2";
  freshness_summary: Record<string, string>;
  counts: Record<string, number>;
  artifacts: Record<string, ArtifactEntry>;
}

export interface AssetMaskFeatureProperties {
  feature_id: string;
  roi_id: string;
  prior_class: string;
  source: string;
  h3_r7: string | null;
  area_m2: number;
  mask_quality: "HIGH" | "PARTIAL" | "FALLBACK_H3";
}

export interface AssetMasksGeoJson {
  type: "FeatureCollection";
  properties?: Record<string, unknown>;
  features: Array<{
    type: "Feature";
    id?: string;
    properties: AssetMaskFeatureProperties;
    geometry: {
      type: "Polygon" | "MultiPolygon";
      coordinates: unknown;
    };
  }>;
}

export interface VisionDetectionProperties {
  detection_id: string;
  roi_id: string;
  detector_type: string;
  bbox: [number, number, number, number];
  h3_r7: string;
  confidence: number;
  z_score: number | null;
  metric_value: number;
  metric_unit: string;
  sensor_source: string;
  sensors: string[];
  corroborated: boolean;
  warmup?: boolean;
  ais_status: "ais_matched" | "dark_candidate" | "unmatched_no_ais_coverage" | "not_applicable";
  ais_coverage?: "COVERED" | "NO_COVERAGE" | "NOT_APPLICABLE";
  evidence_sha256: string;
  valid_from: string;
  ingested_at: string;
  linked_edge_hint: string | null;
  metadata?: Record<string, string | number | boolean | null>;
}

export interface VisionDetectionsGeoJson {
  type: "FeatureCollection";
  properties?: Record<string, unknown>;
  features: Array<{
    type: "Feature";
    id?: string;
    properties: VisionDetectionProperties;
    geometry: {
      type: "Point";
      coordinates: [number, number];
    };
  }>;
}

export interface VisionSummaryPayload {
  schema_version: string;
  generated_at_utc: string;
  tv_utc: string;
  tk_utc: string;
  rois_processed: string[];
  mask_quality_by_roi: Record<string, "HIGH" | "PARTIAL" | "FALLBACK_H3">;
  counts_by_detector: Record<string, number>;
  counts_by_roi: Record<string, number>;
  corroborated_count: number;
  dark_vessel_candidates: number;
  detections_count: number;
  elapsed_s: number;
  rss_peak_mb: number;
  gpu_status: string;
  tier2_status: string;
}

export interface NetonBundle {
  manifest: BundleManifest | null;
  rois: RoisPayload | null;
  tles: TlesPayload | null;
  passes: PassesPayload | null;
  chips: ChipManifestPayload | null;
  surprise: SurpriseEventsPayload | null;
  graph: GraphCausalPayload | null;
  layers: LiveLayersPayload | null;
  health: SensorHealthPayload | null;
  market: MarketShadowPayload | null;
  assetMasks?: AssetMasksGeoJson | null;
  visionDetections?: VisionDetectionsGeoJson | null;
  visionSummary?: VisionSummaryPayload | null;
}

// -----------------------------------------------------------------------------
// Global Orbital Atlas (320+ real ROIs & 200+ typed routed arcs)
// -----------------------------------------------------------------------------

export type AtlasCategory =
  | "chokepoint"
  | "port"
  | "semiconductor"
  | "energy"
  | "minerals"
  | "ai_power_space";

export type AtlasChannel =
  | "supply_volume"
  | "input_cost"
  | "revenue_demand"
  | "regulatory_access"
  | "liquidity_funding";

export type AtlasEdgeMode =
  | "maritime"
  | "air_equipment"
  | "pipeline"
  | "subsea_power_data"
  | "regulatory";

export type MonitoringTier = "ACTIVE_CHIP" | "STRATEGIC_ATLAS";

export interface AtlasRoi {
  roi_id: string;
  name: string;
  country_iso: string;
  country: string;
  region: string;
  category: AtlasCategory;
  sub_sector: string;
  lat: number;
  lon: number;
  bbox: [number, number, number, number];
  h3_r5: string;
  h3_r7: string;
  monitoring_tier: MonitoringTier;
  importance: 1 | 2 | 3 | 4 | 5;
  default_alt_m: number;
  linked_tickers: string[];
  linked_node_ids: string[];
  un_locode: string | null;
  qid: string | null;
  notes: string;
}

export interface AtlasEdge {
  edge_id: string;
  src: string;
  dst: string;
  channel: AtlasChannel;
  mode: AtlasEdgeMode;
  weight: number;
  substitutability_sigma: number;
  lag_days: number;
  commodity: string;
  rationale: string;
  waypoints?: [number, number][];
}

export interface GlobalAtlasPayload {
  schema_version: string;
  generated_at_utc: string;
  generator: string;
  count_total: number;
  count_by_tier: Record<MonitoringTier, number>;
  count_by_category: Record<AtlasCategory, number>;
  edge_count: number;
  edge_count_by_channel: Record<string, number>;
  edge_count_by_mode: Record<string, number>;
  sha256: string;
  rois: AtlasRoi[];
  edges: AtlasEdge[];
}

export interface HazardEvent {
  event_id: string;
  source: "usgs" | "eonet";
  kind: string;
  title: string;
  lat: number;
  lon: number;
  time_utc: string;
  magnitude: number | null;
  depth_km: number | null;
  url: string | null;
}

export interface HazardsPayload {
  schema_version: string;
  fetched_at_utc: string;
  tv_cutoff_utc?: string | null;
  status: FeedStatus;
  source?: string;
  usgs_status?: FeedStatus;
  eonet_status?: FeedStatus;
  count: number;
  events: HazardEvent[];
}

export interface SubseaCableFeature {
  type: "Feature";
  properties: {
    id: string;
    name: string;
    color?: string;
  };
  geometry: {
    type: "LineString" | "MultiLineString";
    coordinates: number[][] | number[][][];
  };
}

export interface SubseaCablesPayload {
  schema_version: string;
  source: string;
  license_note?: string;
  fetched_at_utc: string;
  sha256?: string;
  count: number;
  type: "FeatureCollection";
  features: SubseaCableFeature[];
}

export type GlobeProjectionMode = "3d" | "columbus" | "2d";

export interface HazardRoiAlert {
  alertId: string;
  hazard: HazardEvent;
  roi: AtlasRoi;
  distanceKm: number;
}
