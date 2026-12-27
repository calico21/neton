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
  identifiers: { scheme: string; value: string }[];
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
}

export interface WeatherPoint {
  grid_id: string;
  lat: number;
  lon: number;
  event_time: string;
  wind_speed_10m_ms: number | null;
  wind_direction_10m_deg: number | null;
  wave_height_m: number | null;
  surface_pressure_hpa: number | null;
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
    distance_km: number;
  }[];
  tracks: { track_id: string; dataset: string; label: string; distance_km: number }[];
  sar_detections: { detection_id: string; scene_id: string; snr_db: number | null; distance_km: number }[];
  weather: {
    wind_speed_10m_ms: number | null;
    wind_direction_10m_deg: number | null;
    wave_height_m: number | null;
    surface_pressure_hpa: number | null;
    sea_surface_temp_c: number | null;
    distance_km: number;
  } | null;
  overhead_satellites: { name: string; constellation: string; alt_km: number; distance_km: number }[];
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
  lat: number | null;
  lon: number | null;
  evidence: Record<string, unknown>;
  suppressed_reason: string | null;
  ingested_at: string;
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

export interface ExtraLayersResponse {
  t_k: string;
  adsb_aircraft: AdsbAircraft[];
  gpsjam_cells: GpsJamCell[];
  space_weather: { kp_index: number; storm_level: string; event_time: string } | null;
  feed_items: FeedItem[];
}

export type BasemapMode = "satellite" | "dark" | "offline";

export type Selection =
  | { kind: "entity"; data: EntityItem }
  | { kind: "event"; data: EventItem }
  | { kind: "track"; data: TrackItem }
  | { kind: "event_link"; data: EventLinkItem }
  | { kind: "entity_link"; data: EventEntityLinkItem };
