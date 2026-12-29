export type CausalChannel =
  | "supply_volume"
  | "input_cost"
  | "revenue_demand"
  | "regulatory_access"
  | "liquidity_funding"
  | "physical_proximity"
  | "epistemic"
  | "CONTRADICTS";

export interface V4Entity {
  entity_id: string;
  object_type: string;
  canonical_name: string;
  hard_ids: Record<string, string>;
  lat: number | null;
  lon: number | null;
  h3_res3: string | null;
  h3_res4: string | null;
  h3_res5: string | null;
  h3_res6: string | null;
  h3_res7: string | null;
  geo_precision: string;
  valid_from: string;
  valid_to: string | null;
  ingested_at: string;
  provenance_artifact_id: string;
  attributes: Record<string, unknown>;
}

export interface V4Assertion {
  assertion_id: string;
  subject_entity_id: string;
  predicate: string;
  object_value: string | null;
  object_entity_id: string | null;
  confidence: number;
  valid_from: string;
  valid_to: string | null;
  ingested_at: string;
  artifact_id: string;
  provenance_span_hash: string;
  verbatim_quote: string;
  h3_res5: string | null;
  backfill_mode: string;
}

export interface V4Posterior {
  posterior_id: string;
  aoi_id: string;
  t_v: string;
  t_k: string;
  bocpd_cp_prob: number;
  bocpd_run_length_map: number;
  hawkes_intensity: number;
  hawkes_branching_ratio: number;
  hawkes_regime: "DAMPENED" | "SELF_EXCITING" | "NEAR_CRITICAL" | string;
  hmm_state_probs: Record<string, number>;
  dominant_state: string;
  p_point: number;
  conformal_interval_low: number;
  conformal_interval_high: number;
  contradiction_entropy_H: number;
  voting_domains_active: number;
  data_coverage_tag: string;
  evidence_ids: string[];
}

export interface V4LayerPoint {
  id: string;
  lat: number;
  lon: number;
  h3_r5?: string | null;
  scene_id?: string;
  kind?: string;
  snr_db?: number | null;
  score?: number | null;
  source_id?: string;
  event_type?: string;
  aoi_id?: string | null;
  event_time?: string | null;
  severity?: number | string | null;
  title?: string;
  summary?: string;
  alert_type?: string;
  artifact_id?: string;
  ingested_at?: string | null;
}

export interface V4BuiltinScenario {
  scenario_id: string;
  name: string;
  description: string;
  duration_days: number;
  initial_shocks: Record<string, number>;
}

export interface V4WorldStateResponse {
  t_v: string;
  t_k: string;
  entities: V4Entity[];
  assertions: V4Assertion[];
  posteriors: V4Posterior[];
  layers: {
    sar_dark_vessels: V4LayerPoint[];
    thermal_hotspots: V4LayerPoint[];
    recent_events: V4LayerPoint[];
    kinematic_alerts: V4LayerPoint[];
    orbital_overpasses: V4LayerPoint[];
  };
  counts: {
    entities: number;
    assertions: number;
    posteriors: number;
    sar_dark_vessels: number;
    thermal_hotspots: number;
    kinematic_alerts: number;
    orbital_overpasses: number;
    recent_events: number;
  };
  builtin_scenarios: V4BuiltinScenario[];
}

export interface V4GraphNode {
  id: string;
  label: string;
  object_type: string;
  hard_ids: Record<string, string>;
  lat: number | null;
  lon: number | null;
  geo_precision: string;
  degree: number;
  provenance_artifact_id: string;
  attributes: Record<string, unknown>;
}

export interface V4GraphEdge {
  id: string;
  source: string;
  target: string;
  channel: CausalChannel;
  weight: number;
  slack_buffer_B: number;
  substitutability_sigma: number;
  half_life_hours: number;
  artifact_id: string;
}

export interface V4GraphResponse {
  t_v: string;
  t_k: string;
  channel_filter: string;
  nodes: V4GraphNode[];
  edges: V4GraphEdge[];
  spectral_summary: {
    node_count: number;
    edge_count: number;
    csr_nnz_total: number;
    channels_active: string[];
    edge_counts_by_channel: Record<string, number>;
  };
  available_channels: CausalChannel[];
}

export interface V4CausalPathHop {
  edge_id: string;
  src: string;
  dst: string;
  channel: string;
  artifact_id: string;
  effective_weight: number;
  contribution: number;
}

export interface V4CausalPath {
  source_entity_id: string;
  target_entity_id: string;
  total_contribution: number;
  hops: V4CausalPathHop[];
}

export interface V4DeltaItem {
  entity_id: string;
  canonical_name: string;
  object_type: string;
  baseline: number;
  branch: number;
  delta_x: number;
}

export interface V4WhatIfRequest {
  scenario_id?: string;
  initial_shocks?: Record<string, number>;
  t_v?: string;
  t_k?: string;
  damping_gamma?: number;
  kappa?: number;
  dt_hours?: number;
  persist?: boolean;
}

export interface V4WhatIfResponse {
  scenario_id: string;
  scenario_name: string;
  description: string;
  branch_id: string;
  persisted: boolean;
  has_edge_overrides: boolean;
  t_v: string;
  t_k: string;
  initial_shocks: Record<string, number>;
  baseline_impacts: Record<string, number>;
  branch_impacts: Record<string, number>;
  delta_x: Record<string, number>;
  top_deltas: V4DeltaItem[];
  rho_raw: number;
  gamma_requested: number;
  gamma_effective: number;
  rho_effective: number;
  spectral_clamped: boolean;
  converged: boolean;
  iterations: number;
  residual_norm: number;
  top_causal_paths: V4CausalPath[];
  channels: string[];
}

export interface V4ACHHypothesis {
  hypothesis_code: string;
  summary: string;
  supporting_evidence_ids: string[];
  contradicting_evidence_ids: string[];
  falsifying_observables_next_6h_24h: string[];
}

export interface V4VerifiedQuote {
  artifact_id: string;
  span_hash: string;
  verbatim_quote: string;
  assertion_id?: string;
  subject_entity_id?: string;
  predicate?: string;
  confidence?: number;
  channel?: string;
}

export interface V4DossierResponse {
  dossier_id: string;
  aoi_id: string;
  t_v: string;
  t_k: string;
  posterior_id: string | null;
  posterior: V4Posterior;
  hypotheses: V4ACHHypothesis[];
  strongest_benign_counterargument: string;
  verified_evidence_ids: string[];
  verified_quotes: V4VerifiedQuote[];
  disconfirming_observables: string[];
  model_id: string;
  grounding_rejection_rate: number;
  source_mode: string;
}

export interface V4AblationArm {
  experiment_id: string;
  arm_name: string;
  model_family: string;
  n_features?: number;
  n_folds?: number;
  n_trials_cumulative: number;
  status: string;
  conformal_coverage: number | null;
  reason?: string | null;
  metrics: {
    roc_auc: number | null;
    pr_auc: number | null;
    brier_score: number | null;
    bss: number | null;
    log_loss: number | null;
    net_sharpe: number | null;
    sortino: number | null;
    calmar: number | null;
    max_drawdown: number | null;
    psr: number | null;
    dsr: number | null;
  };
}

export interface V4ContinuityRow {
  arm: string;
  roc_auc: number | null;
  brier_score: number | null;
  bss_050: number | null;
  log_loss: number | null;
}

export interface V4ExperimentRow {
  experiment_id: string;
  created_at_utc: string;
  git_hash: string;
  arm_name: string;
  model_family: string;
  target_name: string;
  n_folds: number;
  n_episodes: number;
  n_trials_cumulative: number;
  roc_auc: number | null;
  pr_auc: number | null;
  brier_score: number | null;
  bss: number | null;
  log_loss: number | null;
  conformal_coverage: number | null;
  net_sharpe: number | null;
  sortino: number | null;
  calmar: number | null;
  max_drawdown: number | null;
  psr: number | null;
  dsr: number | null;
  status: string;
  notes: string;
}

export interface V4QuantAblationResponse {
  available: boolean;
  ablation: {
    generated_at_utc: string;
    git_hash: string;
    n_episodes: number;
    n_2026_benchmark: number;
    cv: { n_splits: number; purge_days: number; embargo_pct: number };
    arms: V4AblationArm[];
    benchmark_2026_continuity?: V4ContinuityRow[];
    ablation_cut_flags?: string[];
  } | null;
  experiment_registry: V4ExperimentRow[];
}

export interface V4ShadowBook {
  n_trades: number;
  n_pending_open: number;
  n_resolved: number;
  sample_status: string;
  min_resolved_required: number;
  brier_skill_vs_polymarket: number | null;
  net_return: number | null;
  hit_rate: number | null;
  sharpe: number | null;
  sortino: number | null;
  max_drawdown: number | null;
  note: string;
}

export interface V4ReliabilityRow {
  record_id: number;
  source_id: string;
  evaluated_at: string;
  n_resolved: number;
  brier_score: number | null;
  brier_skill: number | null;
  reliability_r_s: number;
  window_days: number;
  notes: string;
}

export interface V4ShadowLedgerResponse {
  available: boolean;
  report: {
    generated_at: string;
    mode: string;
    watchlist_reachable: number;
    watchlist_unavailable: number;
    verdict_snapshots_total: number;
    episodes_kept: number;
    episodes_suppressed_cooldown: number;
    sample_status: string;
    execution_assumptions: Record<string, number>;
    books: Record<string, V4ShadowBook>;
  } | null;
  source_reliability_history: V4ReliabilityRow[];
}

export interface V4ArtifactResponse {
  artifact_id: string;
  source_id: string;
  uri: string;
  fetched_at_utc: string;
  content_type: string;
  byte_len: number;
  backfill_mode: string;
  sha256_verified: boolean;
  snippet: string;
  snippet_truncated: boolean;
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const res = await fetch(url, init);
  if (!res.ok) {
    let detail = `${res.status} ${res.statusText}`;
    try {
      const body = (await res.json()) as { detail?: string };
      if (body.detail) detail = body.detail;
    } catch {
      // ignore non-json error body
    }
    throw new Error(detail);
  }
  return (await res.json()) as T;
}

export function fetchV4WorldState(t_v: string, t_k: string): Promise<V4WorldStateResponse> {
  const qs = new URLSearchParams({ t_v, t_k });
  return fetchJson<V4WorldStateResponse>(`/api/v4/world-state?${qs.toString()}`);
}

export function fetchV4Graph(
  t_v: string,
  t_k: string,
  channel?: string
): Promise<V4GraphResponse> {
  const qs = new URLSearchParams({ t_v, t_k });
  if (channel && channel !== "ALL") qs.set("channel", channel);
  return fetchJson<V4GraphResponse>(`/api/v4/graph?${qs.toString()}`);
}

export function simulateV4WhatIf(payload: V4WhatIfRequest): Promise<V4WhatIfResponse> {
  return fetchJson<V4WhatIfResponse>("/api/v4/what-if/simulate", {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(payload),
  });
}

export function fetchV4Dossier(
  aoiId: string,
  t_v: string,
  t_k: string
): Promise<V4DossierResponse> {
  const qs = new URLSearchParams({ t_v, t_k });
  return fetchJson<V4DossierResponse>(
    `/api/v4/dossiers/${encodeURIComponent(aoiId)}?${qs.toString()}`
  );
}

export function fetchV4QuantAblation(): Promise<V4QuantAblationResponse> {
  return fetchJson<V4QuantAblationResponse>("/api/v4/quant/ablation");
}

export function fetchV4ShadowLedger(): Promise<V4ShadowLedgerResponse> {
  return fetchJson<V4ShadowLedgerResponse>("/api/v4/shadow/ledger");
}

export function fetchV4Artifact(artifactId: string): Promise<V4ArtifactResponse> {
  return fetchJson<V4ArtifactResponse>(
    `/api/v4/artifacts/${encodeURIComponent(artifactId)}`
  );
}
