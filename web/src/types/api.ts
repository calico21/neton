export type WorkspaceMode = "globe" | "graph" | "signals" | "sources" | "omniscience";
export type BasemapMode = "dark" | "satellite" | "offline";

export interface Bookmark {
  id: string;
  label: string;
  t_v: string;
  t_k: string;
  aoi_id: string;
  event_window_days: number;
}

export interface HealthResponse {
  status: string;
  schema_version: string | null;
  counts: Record<string, number>;
  source_counts: Record<string, number>;
  silver_row_counts: Record<string, number>;
  latest_by_source?: Record<string, string | null>;
  data_bounds: {
    min_event_time: string | null;
    max_event_time: string | null;
    min_ingested_at: string | null;
    max_ingested_at: string | null;
  };
  timeline_bookmarks: Bookmark[];
}

export interface AoiInfo {
  aoi_id: string;
  name: string;
  status: string;
  priority: number;
  bbox: [number, number, number, number];
  center: { lat: number; lon: number };
  default_view: { latitude: number; longitude: number; zoom: number };
  sar_enabled?: boolean;
  enabled_layers?: string[];
}

export interface IdentifierPair {
  scheme: string;
  value: string;
}

export interface EntityItem {
  entity_id: string;
  entity_type: string;
  name: string;
  aoi_id: string | null;
  lat: number;
  lon: number;
  h3_r5: string | null;
  geo_precision: string;
  artifact_id: string | null;
  identifiers: IdentifierPair[];
}

export interface CorporateEdgeItem {
  id: string;
  logical_key: string;
  src_entity_id: string;
  src_name: string;
  src_type: string;
  dst_entity_id: string | null;
  dst_name: string | null;
  dst_type: string | null;
  relation_type: string;
  label_value: string | null;
  properties: Record<string, unknown>;
  artifact_id: string;
  ingested_at: string | null;
}

export interface SanctionRecord {
  entry_key: string;
  dataset: string;
  authority: string | null;
  schema_type: string;
  caption: string;
  programs: string[];
  countries?: string[];
  identifiers: Record<string, unknown>;
  artifact_id?: string;
  ingested_at?: string | null;
}

export interface EntityDetailResponse {
  entity_id: string;
  entity_type: string;
  name: string;
  aoi_id: string | null;
  lat: number | null;
  lon: number | null;
  h3_r5: string | null;
  attributes: Record<string, unknown>;
  artifact_id: string | null;
  identifiers: IdentifierPair[];
  linked_events: {
    event_id: string;
    logical_key: string;
    event_type: string;
    event_time: string | null;
    summary: string | null;
    relation_type: string;
    score: number;
    evidence: Record<string, unknown>;
  }[];
  corporate_edges: CorporateEdgeItem[];
  sanctions: SanctionRecord[];
}

export interface EntitySearchResponse {
  query: string;
  t_k: string;
  entities: {
    entity_id: string;
    entity_type: string;
    name: string;
    lat: number | null;
    lon: number | null;
    sanctioned: boolean;
    identifiers: IdentifierPair[];
  }[];
  sanctions: SanctionRecord[];
}

export interface EventItem {
  id: string;
  logical_key: string;
  revision_no: number;
  source_id: string;
  source_record_id: string;
  aoi_id: string | null;
  cluster_key: string | null;
  event_type: string;
  severity: number | null;
  confidence: number | null;
  event_time: string;
  source_event_time: string | null;
  time_precision: string;
  valid_from: string | null;
  valid_to: string | null;
  ingested_at: string;
  knowledge_mode: string;
  lat: number | null;
  lon: number | null;
  geo_precision: string;
  geo_radius_m: number | null;
  h3_r5: string | null;
  summary: string | null;
  payload: Record<string, unknown>;
  artifact_id: string;
  provenance_locator: Record<string, unknown>;
}

export interface ClusterItem {
  id: string;
  logical_key: string;
  revision_no: number;
  title: string;
  method_version: string;
  member_count: number;
  unique_source_count: number;
  representative_event_id: string | null;
  domains: string[];
  member_keys: string[];
}

export interface EventLinkItem {
  id: string;
  logical_key: string;
  relation_type: string;
  score: number;
  method_version: string;
  src_event_id: string;
  dst_event_id: string;
  src_pos: [number, number];
  dst_pos: [number, number];
  ingested_at: string;
  artifact_id: string;
  evidence: Record<string, unknown>;
}

export interface EventEntityLinkItem {
  id: string;
  logical_key: string;
  relation_type: string;
  score: number;
  method_version: string;
  event_id: string;
  entity_id: string;
  src_pos: [number, number];
  dst_pos: [number, number];
  entity_name: string;
  entity_type: string;
  ingested_at: string;
  artifact_id: string;
  evidence: Record<string, unknown>;
}

export interface TrackItem {
  track_id: string;
  kind: "aircraft" | "vessel";
  dataset: string;
  label: string;
  lat: number;
  lon: number;
  event_time: string;
  ingested_at: string;
  altitude_m: number | null;
  velocity: number;
  heading_deg: number;
  squawk: string | null;
  h3_r5: string | null;
  artifact_id: string;
  trail: [number, number][];
}

export interface SnapshotResponse {
  entities: EntityItem[];
  events: EventItem[];
  clusters: ClusterItem[];
  event_links: EventLinkItem[];
  event_entity_links: EventEntityLinkItem[];
  tracks: TrackItem[];
  meta: {
    effective_t_v: string;
    effective_t_k: string;
    aoi_id: string | null;
    track_window_min: number;
    event_window_mode: string;
    event_window_days: number | null;
    query_ms: number;
    truncated: boolean;
    source_summary: Record<string, number>;
    counts: Record<string, number>;
  };
}

export interface ArtifactResponse {
  artifact_id: string;
  source_id: string;
  uri: string;
  content_type: string;
  raw_size_bytes: number;
  stored_size_bytes: number;
  fetched_at: string;
  ingested_at: string;
  knowledge_mode: string;
  snippet: string;
  snippet_truncated: boolean;
}

export interface ImageryScene {
  scene_id: string;
  source_id: string;
  aoi_id: string;
  collection: string;
  platform: string;
  acquisition_time: string;
  cloud_cover_pct: number | null;
  bbox: [number, number, number, number];
  content_type: string;
  byte_size: number;
  artifact_id: string;
  metadata_artifact_id: string;
  ingested_at: string;
}

export interface ImageryLatestResponse {
  aoi_id: string;
  latest: ImageryScene | null;
  scenes: ImageryScene[];
}

export interface OrbitSat {
  norad_id: number;
  name: string;
  constellation: string;
  lat: number;
  lon: number;
  alt_km: number;
  vel_kms: number;
  footprint_radius_m: number;
  ground_track_segments: [number, number][][];
  epoch: string;
  ingested_at: string;
  artifact_id: string;
  tle_line1?: string;
  tle_line2?: string;
}

export interface WeatherPoint {
  grid_id: string;
  lat: number;
  lon: number;
  event_time: string;
  wind_speed_10m_ms: number | null;
  wind_direction_10m_deg: number | null;
  wind_gusts_10m_ms?: number | null;
  wave_height_m: number | null;
  wave_direction_deg?: number | null;
  wave_period_s?: number | null;
  surface_pressure_hpa: number | null;
  visibility_m?: number | null;
  sea_surface_temp_c: number | null;
  pm2_5: number | null;
  no2: number | null;
  so2: number | null;
  artifact_id: string;
}

export interface SarDetection {
  detection_id: string;
  scene_id: string;
  detector_version: string;
  detection_kind: string;
  lat: number;
  lon: number;
  snr_db: number | null;
  score: number;
  artifact_id: string;
  ingested_at: string;
}

export interface SarScene {
  scene_id: string;
  platform: string;
  product_type: string;
  acquired_at: string | null;
  bbox: [number, number, number, number];
  artifact_id: string;
  status: string;
}

export interface IntelFeedResponse {
  advisories: {
    advisory_id: string;
    title: string;
    vendor: string | null;
    product: string | null;
    date_added: string | null;
    ransomware_use: string | null;
    artifact_id: string;
  }[];
  recent_events: {
    logical_key: string;
    source_id: string;
    event_type: string;
    summary: string | null;
    event_time: string;
    geo_precision: string;
  }[];
  scheduler: {
    updated_at: string;
    jobs: Record<string, { status: string; message: string; last_utc: string | null }>;
  } | null;
}

export interface AreaDossierResponse {
  query: { lat: number; lon: number; radius_km: number; t_v: string; t_k: string };
  entities: { entity_id: string; entity_type: string; name: string; distance_km: number }[];
  events: {
    event_id: string;
    logical_key: string;
    source_id: string;
    event_type: string;
    summary: string | null;
    event_time?: string | null;
    geo_precision?: string;
    distance_km: number;
  }[];
  tracks: {
    track_id: string;
    dataset: string;
    label: string;
    distance_km: number;
    event_time?: string | null;
  }[];
  sar_detections: {
    detection_id: string;
    scene_id: string;
    detection_kind?: string;
    snr_db: number | null;
    distance_km: number;
  }[];
  weather: {
    wind_speed_10m_ms: number | null;
    wind_direction_10m_deg: number | null;
    wave_height_m: number | null;
    surface_pressure_hpa: number | null;
    sea_surface_temp_c: number | null;
    distance_km: number;
  } | null;
  overhead_satellites: {
    name: string;
    constellation: string;
    alt_km: number;
    distance_km: number;
  }[];
}

export interface SourceInfo {
  source_id: string;
  display_name: string;
  domain: string;
  ring: string;
  license_tier: string;
  license_spdx: string;
  non_commercial_only: boolean;
  redistribution_allowed: boolean;
  expected_lag_sec: number;
  auth_env_vars: string[];
  missing_env_vars: string[];
  operational_status: string;
  base_url: string | null;
  rate_limit_rpm: number | null;
  enabled: boolean;
  notes: string | null;
  last_run: {
    status: string;
    http_status: number | null;
    rows_written: number;
    duration_ms: number;
    error_msg: string | null;
    finished_at: string | null;
  } | null;
}

export interface FusionAlert {
  id: string;
  alert_key: string;
  alert_type: string;
  severity: string;
  score: number;
  title: string;
  summary: string | null;
  aoi_id: string | null;
  h3_r5: string | null;
  region_label?: string | null;
  lat: number | null;
  lon: number | null;
  evidence: Record<string, unknown>;
  suppressed_reason: string | null;
  rule_version?: "v1" | "v2";
  ingested_at: string;
}

export interface AlertsResponse {
  t_k: string;
  count: number;
  active_v2_count?: number;
  legacy_v1_count?: number;
  alerts: FusionAlert[];
}

export interface AdsbAircraft {
  icao24: string;
  callsign: string | null;
  registration: string | null;
  aircraft_type: string | null;
  is_military: boolean;
  lat: number;
  lon: number;
  alt_baro_ft: number | null;
  gs_kn: number | null;
  track_deg: number | null;
  squawk: string | null;
  nac_p: number | null;
  source_id: string;
  artifact_id: string;
  event_time?: string | null;
  ingested_at?: string | null;
}

export interface GpsJamCell {
  h3_hex: string;
  lat: number;
  lon: number;
  score: number;
  good: number;
  bad: number;
  event_time: string;
}

export interface FeedItem {
  logical_key: string;
  source_id: string;
  domain: string;
  severity: string;
  title: string;
  summary: string | null;
  url: string | null;
  tags: string[];
  source_event_time: string;
  metadata: Record<string, unknown>;
  artifact_id: string;
  ingested_at: string;
}

export interface FeedAnnotation {
  linked_entities: string[];
  chokepoints: string[];
  countries: string[];
  cluster_size: number;
  unique_sources: number;
}

export interface ExtraLayersResponse {
  t_k: string;
  adsb_aircraft: AdsbAircraft[];
  gpsjam_cells: GpsJamCell[];
  space_weather: { kp_index: number; storm_level: string; event_time: string } | null;
  feed_items: FeedItem[];
  feed_annotations?: Record<string, FeedAnnotation>;
}

export type GraphGroup =
  | "sanctions"
  | "ew"
  | "corporate"
  | "seismic_infra"
  | "clusters"
  | "news_web"
  | "geo_cooc";

export interface GraphNode {
  id: string;
  kind:
    | "alert"
    | "sanction"
    | "vessel"
    | "gpsjam"
    | "event"
    | "entity"
    | "company"
    | "ticker"
    | "filing"
    | "lei_entity"
    | "feed_item"
    | "chokepoint"
    | "country"
    | "advisory";
  group: GraphGroup;
  label: string;
  sublabel: string;
  severity: string;
  score: number | null;
  lat: number | null;
  lon: number | null;
  suppressed_reason: string | null;
  artifact_id: string | null;
  ingested_at: string | null;
  meta: Record<string, unknown>;
}

export interface GraphEdge {
  id: string;
  source: string;
  target: string;
  relation: string;
  group: GraphGroup;
  score: number | null;
  confidence?: number;
  match_method?: string;
  artifact_id: string | null;
  evidence: Record<string, unknown>;
}

export interface StoryCluster {
  cluster_id: string;
  title: string;
  member_ids: string[];
  member_count: number;
  independent_sources: string[];
  unique_source_count: number;
  echo_only: boolean;
  latest_time: string | null;
}

export interface SanctionsSummary {
  total_entries: number;
  linked_entities: number;
  by_schema_type: Record<string, number>;
  by_authority: Record<string, number>;
}

export interface GraphResponse {
  t_v: string;
  t_k: string;
  stats: {
    node_count: number;
    edge_count: number;
    sanctions_summary: SanctionsSummary;
    news_stats?: {
      node_count: number;
      edge_count: number;
      cluster_count: number;
      by_relation: Record<string, number>;
    };
    by_relation?: Record<string, number>;
  };
  clusters?: StoryCluster[];
  feed_annotations?: Record<string, FeedAnnotation>;
  nodes: GraphNode[];
  edges: GraphEdge[];
}

export interface SpaceWeatherPoint {
  event_time: string | null;
  kp_index: number;
  a_running: number | null;
  storm_level: string;
  artifact_id: string;
}

export interface EnergyGridGroup {
  country_code: string;
  source_id: string;
  metric: string;
  unit: string;
  total: number;
  latest_time: string | null;
  artifact_id: string | null;
  breakdown: {
    fuel_or_zone: string;
    value: number;
    event_time: string | null;
    artifact_id: string;
  }[];
}

export interface MarketEodItem {
  symbol: string;
  data_tier: "EOD_DELAYED";
  latest_close: number;
  prev_close: number | null;
  change_pct: number | null;
  latest_date: string;
  volume: number;
  artifact_id: string;
  series: { date: string; close: number }[];
}

export interface CftcCotRow {
  market_name: string;
  cftc_contract_code: string;
  report_date: string;
  open_interest: number;
  noncomm_long: number;
  noncomm_short: number;
  comm_long: number;
  comm_short: number;
  net_noncomm: number;
  artifact_id: string;
}

export interface CyberOutageRow {
  country_code: string;
  datasource: string;
  metric: string;
  value: number;
  prev_value?: number | null;
  delta?: number | null;
  delta_pct?: number | null;
  snapshots?: number;
  severity: string;
  event_time: string | null;
  artifact_id: string;
}

export interface CubaTheaterResponse {
  t_v: string;
  t_k: string;
  bbox: [number, number, number, number];
  czib: {
    title: string;
    summary: string | null;
    url: string | null;
    metadata: Record<string, unknown>;
    artifact_id: string;
  } | null;
  airspace: {
    mufh_polygon_loaded: boolean;
    total_aircraft: number;
    mil_count: number;
    tanker_count: number;
    isr_count: number;
    low_nacp_count: number;
    civil_inside_mufh: number;
    civil_outside_mufh: number;
    mil_aircraft: {
      icao24: string | null;
      callsign: string | null;
      aircraft_type: string | null;
      registration: string | null;
      lat: number;
      lon: number;
      alt_baro_ft: number | null;
      in_mufh: boolean;
      is_tanker: boolean;
      is_isr: boolean;
      artifact_id: string;
    }[];
  };
  maritime: {
    ais_vessels: number;
    ofac_cuba_entries: number;
    ofac_cuba_vessels: number;
  };
  cyber: {
    country_code: string;
    asns_ris: number | null;
    prev_asns_ris: number | null;
    delta: number | null;
    snapshots: number;
    observed_at: string | null;
    artifact_id: string | null;
  }[];
  ew: {
    gpsjam_cells: number;
    kp_index: number | null;
    suppressed_by_kp: boolean;
  };
  metars: {
    icao: string;
    flt_cat?: string | null;
    visib?: string | null;
    temp_c?: number | null;
    wdir?: number | null;
    wspd_kt?: number | null;
    raw_ob?: string | null;
    observed_at: string | null;
    artifact_id: string;
  }[];
  overpasses: {
    name: string;
    constellation: string;
    pass_time: string;
    distance_km: number;
    alt_km: number;
  }[];
  imagery_scenes: {
    scene_id: string;
    platform: string;
    acquisition_time: string;
    cloud_cover_pct: number | null;
    bbox: [number, number, number, number];
    artifact_id: string;
  }[];
  s1_latest_note: string;
  gdelt_recent: {
    logical_key: string;
    summary: string | null;
    event_time: string | null;
    lat: number | null;
    lon: number | null;
    artifact_id: string;
  }[];
  alerts: {
    id: string;
    alert_type: string;
    severity: string;
    score: number;
    title: string;
    lat: number | null;
    lon: number | null;
    region_label: string;
    suppressed_reason: string | null;
  }[];
  cameras: { name: string; lat: number; lon: number; url: string | null }[];
  sdr_receivers: { name: string; lat: number; lon: number; url: string | null }[];
  site_matrix: {
    entity_id: string;
    name: string;
    kind: string;
    lat: number;
    lon: number;
    near_mil: number;
    near_ais: number;
    near_news: number;
    metar_icao: string | null;
    flt_cat: string | null;
    visib: string | null;
    latest_s2_date: string | null;
    s2_cloud_pct: number | null;
  }[];
}

export interface MacroResponse {
  t_v: string;
  t_k: string;
  space_weather_series: SpaceWeatherPoint[];
  energy_grid: EnergyGridGroup[];
  market_eod: MarketEodItem[];
  cftc_cot: CftcCotRow[];
  cyber_outages: CyberOutageRow[];
}

export interface HotspotItem {
  hotspot_id: string;
  t_k: string | null;
  t_v: string | null;
  kind: string;
  name: string;
  country_iso2: string | null;
  lat: number;
  lon: number;
  bbox: [number, number, number, number] | null;
  level: string;
  score: number;
  signal_domains: string[];
  event_count: number;
  gpsjam_cells: number;
  mil_aircraft_count: number;
  alert_count: number;
  warmup_baseline?: boolean;
  evidence?: Record<string, unknown>;
  artifact_ids: string[];
}

export interface ConclusionEntityRef {
  name: string;
  type?: string;
}

export interface ConclusionItem {
  conclusion_id: string;
  t_k: string | null;
  t_v: string | null;
  hotspot_id: string | null;
  headline: string;
  confidence_tier: string;
  supporting_signals: Record<string, unknown>[];
  contradicting_or_missing_signals: Record<string, unknown>[];
  linked_entities: ConclusionEntityRef[];
  exposed_infrastructure: ConclusionEntityRef[];
  verified_claims: Record<string, unknown>[];
  downstream_impact_hypothesis: string;
  artifact_ids: string[];
  engine_version: string;
}

export interface DomainAssessmentItem {
  domain: string;
  vote_weight: number;
  active_vote: boolean;
  corroboration_count: number;
  domain_score: number;
  direction: "ESCALATING" | "NEUTRAL" | "STAND_DOWN";
  dominant_cadence: string;
  status: string;
  contributing_connectors: string[];
  evidence_ids: string[];
}

export interface VerdictItem {
  verdict_id: string;
  t_k: string | null;
  t_v: string | null;
  hotspot_id: string | null;
  name: string;
  lat: number | null;
  lon: number | null;
  verdict: string;
  category:
    | "MIL_ACTIVITY"
    | "MARITIME_SANCTION"
    | "AIRSPACE_CLOSURE"
    | "EW_INTERFERENCE"
    | "INFRA_OUTAGE"
    | "DIPLOMATIC_SIGNAL"
    | "DEADLINE_NO_EXECUTION"
    | "STAND_DOWN"
    | "ROUTINE_NOISE"
    | "LIKELY_SPIN_OR_FAKE";
  signal_vs_noise:
    | "CONFIRMED_PHYSICAL"
    | "MIXED"
    | "NARRATIVE_ONLY"
    | "DEADLINE_NO_EXECUTION"
    | "LIKELY_NOISE";
  predicted_next: string;
  p_materialize: number;
  p_noise_or_spin: number;
  horizon_hours: number;
  lead_indicators: string[];
  disqualifiers: string[];
  evidence_ids: string[];
  rhetoric_score?: number;
  physical_commitment_score?: number;
  active_physical_families?: string[];
  domain_assessments?: DomainAssessmentItem[];
  sequence_motifs?: {
    motif: string;
    polarity: string;
    confidence: number;
    steps: string[];
    evidence_ids: string[];
  }[];
  go_nogo_env?: {
    viability_index?: number;
    go_nogo?: string;
    weather_explained?: boolean;
    lunar?: { illumination?: number; visibility_class?: string };
  };
  anti_echo_metrics?: {
    echo_flag?: boolean;
    organic_signal_flag?: boolean;
    domain_entropy_norm?: number;
    unique_cluster_ratio?: number;
  };
  data_coverage_tag?: string | null;
  counter_indicators?: string[];
  prediction_market_signal?: "CONFIRMING" | "DECOUPLING_SPIN" | "NEUTRAL" | "UNAVAILABLE";
  escalation_level?:
    | "L1_WATCH"
    | "L2_ELEVATED"
    | "L3_HIGH"
    | "L4_CONFIRMED"
    | "DEADLINE_NO_EXECUTION"
    | "STAND_DOWN";
  fast_physical_families?: string[];
  slow_physical_families?: string[];
  engine_mode: string;
  guardrail_flags: string[];
  input_hash: string;
  context_summary: Record<string, unknown>;
}

export interface ConnectorHealthItem {
  connector: string;
  domain?: string;
  role?: string;
  cadence?: string;
  ui_badge?: string;
  is_optional?: boolean;
  family: string;
  label: string;
  status: string;
  rows: number;
  baseline_days: number;
  latest_utc: string | null;
}

export interface DomainGroupItem {
  domain: string;
  display_name: string;
  badge: string;
  category: "voting" | "context" | "gate" | "planned";
  max_votes: number;
  can_trigger_high_alert: boolean;
  enabled: boolean;
  description: string;
  planned_sources: string[];
  status: string;
  connectors: ConnectorHealthItem[];
}

export type Selection =
  | { kind: "entity"; data: EntityItem }
  | { kind: "event"; data: EventItem }
  | { kind: "track"; data: TrackItem }
  | { kind: "adsb"; data: AdsbAircraft }
  | { kind: "sar"; data: SarDetection }
  | { kind: "orbit"; data: OrbitSat }
  | { kind: "event_link"; data: EventLinkItem }
  | { kind: "entity_link"; data: EventEntityLinkItem }
  | { kind: "alert"; data: FusionAlert }
  | { kind: "hotspot"; data: HotspotItem }
  | { kind: "graph_node"; data: GraphNode }
  | { kind: "sanction"; data: SanctionRecord }
  | { kind: "feed_item"; data: FeedItem };

export interface ViewState {
  longitude: number;
  latitude: number;
  zoom: number;
  minZoom: number;
  maxZoom: number;
  transitionDuration?: number;
  transitionInterpolator?: unknown;
}
