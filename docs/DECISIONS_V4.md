# Neton v4 — OMNISCIENCE Architecture & Contract Lock (`DECISIONS_V4.md`)

**Base Commit:** `c385414` (`main`)
**Wall-Clock Lock Date:** `2026-12-29`
**Budget:** `$0` (strictly public/free endpoints & existing `.env` keys; zero live orders, zero wallet signing)
**Hardware Envelope:** WSL2 Ubuntu, i7-13620H, 23 GiB RAM visible (peak `< 18 GB`), RTX 4060 Laptop GPU (8 GB VRAM, strict `/tmp/neton_gpu.lock` `fcntl.flock` mutex)

---

## 1. Global Non-Negotiable Invariants
1. **Zero Fabrication:** Production and backtest data come strictly from real public endpoints, local PostgreSQL/Silver/Bronze stores, or verified caches. Synthetic fixtures live ONLY in `tests/phase5_v4/fixtures/`.
2. **Research & Shadow Only:** Zero trading execution or broker APIs. `Polymarket` is read-only implied-probability telemetry.
3. **No Enterprise Bloat:** PostgreSQL 16+ (`pgvector` + `pg_trgm` + `btree_gist`) + DuckDB/Parquet Silver + SHA-256 Zstd Bronze + in-memory `rustworkx` / `scipy.sparse` CSR. No Kafka/Spark/Flink/Elasticsearch/Neo4j.
4. **GPU Mutex:** `/tmp/neton_gpu.lock` via `fcntl.flock`. `qwen3.5:9b-q4_K_M` runs strictly with `think: false`, `num_ctx: 4096`, `num_predict: 380`, `keep_alive: 0`. Never concurrent with PyTorch.
5. **Non-Destructive DB & Secret Hygiene:** Migrations `0001`–`0012` are immutable. Live rows (`events`, `fusion_alerts`, `verdicts`, `artifacts`, `entities`) are never mutated/deleted. Never print/log/commit any `.env` secret or secret-bearing query URL (`FIRMS_MAP_KEY` redacted by `sanitize_uri`).
6. **Strict Bitemporality `(T_v, T_k)`:** Every query enforces `valid_from <= T_v < valid_to AND ingested_at <= T_k < retracted_at` (`None` = `+∞`). Retrospective downloads carry `backfill_mode = "RETROSPECTIVE_WARMUP"` and never enter live forward `t_k` accuracy metrics.
7. **Neuro-Symbolic Security Boundary:** Untrusted text is wrapped in `<<<UNTRUSTED_ARTIFACT_START>>> ... <<<UNTRUSTED_ARTIFACT_END>>>`, zero tool calling, normalized exact `verbatim_quote` substring verification against Bronze SHA-256 artifacts (0% ungrounded claims). LLMs never overwrite `StateSpacePosterior` probabilities or emit price forecasts.
8. **Evidence Over Vibes (Ablation Cut Rule):** Every signal/model is ablated in Purged & Embargoed Walk-Forward CV with PSR/DSR trial penalties. Any arm failing to improve out-of-sample metrics over simpler baselines is flagged `REJECTED_BY_ABLATION`.

---

## 2. Exclusive Directory Ownership Matrix

| Wave | Agent | Owned Paths (Exclusive) |
|---|---|---|
| 0 | `lead-architect` | `docs/DECISIONS_V4.md`, `pipeline/contracts_v4.py`, `pipeline/bronze.py`, `db/migrations/0013_v4_omniscience_ontology.sql`, `.gitignore`, `pipeline/quant/__init__.py` |
| 1 | `agent-kinematics` | `pipeline/kinematics/` (`__init__.py`, `adsb_tracks.py`, `ais_tracks.py`, `sar_dark_vessel.py`, `orbital_revisit.py`) |
| 1 | `agent-telemetry` | `pipeline/telemetry/` (`__init__.py`, `bgp_microstructure.py`, `thermal_industrial.py`, `geophysical_discrim.py`, `macro_physical.py`) |
| 1 | `agent-ontology-graph` | `pipeline/graph/` (`__init__.py`, `repository.py`, `entity_resolution.py`, `leontief_shock.py`, `what_if_branch.py`, `seed_vertical_slice_1.py`) |
| 1 | `agent-deep-corpus` | `pipeline/quant/corpus/`, `scripts/build_corpus_2020_2026.py` |
| 2 | `agent-bayesian-math` | `pipeline/inference/` (`__init__.py`, `bocpd.py`, `hawkes_cascade.py`, `regime_hmm.py`, `transfer_entropy.py`, `epistemic_fusion.py`, `conformal_calibrator.py`) |
| 2 | `agent-redteam-llm` | `pipeline/llm/` (`__init__.py`, `gpu_client.py`, `quote_extractor.py`, `redteam_ach.py`) |
| 2 | `agent-quant-shadow` | `pipeline/quant/walkforward_ml.py`, `pipeline/quant/dsr_registry.py`, `pipeline/shadow_eval.py`, `scripts/run_deep_ablation_v4.py`, `scripts/run_shadow_eval.py` |
| 3 | `agent-command-ui` | `api/routes_v4.py`, minimal mount in `api/app.py`, `web/vite.config.ts`, `web/src/types/api.ts`, `web/src/App.tsx`, `web/src/components/layout/TopHud.tsx`, `web/src/components/layout/NavRail.tsx`, `web/src/api/v4.ts`, `web/src/components/omniscience/` |
| 3 | `agent-qa-adversarial` | `tests/phase5_v4/` (fixtures + all 7 adversarial suites) — **HARD MERGE-VETO AUTHORITY** |

**DO NOT MODIFY:** `pipeline/signals/connectors/` (enforced 1:1 with `registry.py` by Phase 4 tests), `db/migrations/0001`–`0012`, `data/scheduler_heartbeat.json`, `data/source_probe_latest.json`, `.env`.

---

## 3. Core Mathematical Specifications

### 3.1 Exact Bitemporal Visibility
$$\text{active}(r, T_v, T_k) \iff (r.\text{valid\_from} \le T_v < r.\text{valid\_to}) \land (r.\text{ingested\_at} \le T_k < r.\text{retracted\_at})$$
with `NULL` upper bound interpreted as $+\infty$. Implemented in `pipeline.contracts_v4.is_active_bitemporal`.

### 3.2 BOCPD (Adams & MacKay 2007) — `pipeline/inference/bocpd.py`
- **Continuous streams** (`NormalInverseGammaBOCPD`): Conjugate NIG prior $(\mu_0, \kappa_0, \alpha_0, \beta_0)$ with strict variance floor $\beta_0 > 0$ (prevents zero-variance explosion on flat baselines). Student-$t$ predictive with $\nu = 2\alpha_r$, $\sigma^2 = \beta_r(\kappa_r + 1)/(\alpha_r \kappa_r)$.
- **Count streams** (`GammaPoissonBOCPD`): Conjugate Gamma-Poisson $(\alpha_0, \beta_0)$ with Negative Binomial predictive.
- **Constant hazard:** $H(\tau) = 1 / \lambda_{\text{hazard}}$. Updated strictly in log-space with log-sum-exp normalization guaranteeing $\sum_r P(r_t) = 1.0 \pm 10^{-9}$.
- Outputs `cp_prob_short = sum(P(r_t <= k))`, `run_length_map = argmax_r P(r_t)`. Missing/`NaN` inputs propagate run-length with neutral predictive factor `1.0`.

### 3.3 Multivariate Mutually-Exciting Hawkes Process — `pipeline/inference/hawkes_cascade.py`
$$\lambda_m(t) = \mu_m + \sum_{n=1}^{M} \sum_{t_i^n < t} \alpha_{mn} \beta_{mn} e^{-\beta_{mn}(t - t_i^n)}$$
- $O(N)$ recursive exponential kernel state $R_{mn}(t_k) = e^{-\beta_{mn}\Delta t} (R_{mn}(t_{k-1}) + 1)$.
- Branching matrix $G_{mn} = \alpha_{mn}$ (dimensionless expected offspring count), criticality $\rho(G) = \max_i |\lambda_i(G)|$:
  - $\rho < 0.5$: `DAMPENED`
  - $0.5 \le \rho < 0.9$: `SELF_EXCITING`
  - $\rho \ge 0.9$: `NEAR_CRITICAL`
- L2-regularized EM fit (`fit_hawkes_em`) restricted strictly to training folds.

### 3.4 Forward-Only 5-State Escalation HMM — `pipeline/inference/regime_hmm.py`
- States: `S0_PEACE_BASELINE`, `S1_LOGISTICS_STAGING`, `S2_SHAPING_EW_ISR`, `S3_IMMINENT_EXECUTION`, `S4_BLUFF_DEESCALATION`.
- Strictly causal **Forward Algorithm only**:
  $$\alpha_t(s) \propto P(Y_t \mid S_t = s) \sum_{s'} \alpha_{t-1}(s') A_{s', s}$$
  (NO backward pass, NO Viterbi smoothing). Missing/unobserved modalities contribute likelihood factor `1.0`.

### 3.5 Cross-Domain Directed Transfer Entropy — `pipeline/inference/transfer_entropy.py`
- Finite-sample bias-corrected (shuffle/effective-bias subtracted) $T_{X \to Y}(k, l)$ with lag-matched Granger $F$-test corroboration.

### 3.6 Anti-Echo Epistemic Fusion & Split Conformal — `epistemic_fusion.py`, `conformal_calibrator.py`
- SimHash/MinHash + cosine + temporal burst + `root_attribution_id` clustering; max **1 vote** per independent cluster.
- Sources with empirical reliability $R_s \le 0.50$ receive weight `0.0`.
- Contradiction Entropy $H_{\text{contradict}} = -p_c \ln p_c - (1 - p_c) \ln(1 - p_c)$ widens conformal intervals.
- Strict production invariant: `voting_domains_active == 0` caps `p_point <= 0.35` and tags `INSUFFICIENT_PHYSICAL_DATA`.

### 3.7 Damped Multi-Channel Leontief Shock Propagation — `pipeline/graph/leontief_shock.py`
- Channels: `supply_volume`, `input_cost`, `revenue_demand`, `regulatory_access`, `liquidity_funding`, `physical_proximity`, `epistemic`, `CONTRADICTS`. (`RELATED_TO` forbidden at Pydantic AND PostgreSQL CHECK level.)
- Effective weight:
  $$w^{\text{eff}}_{ij} = w_{ij} \cdot \bigl(1 + \kappa (1 - \sigma_{ij})\bigr) \cdot e^{-\ln(2)\Delta t / \tau_{1/2}} \cdot \frac{1}{1 + B_j}$$
- **Strict Spectral Radius Clamp:** Compute $\rho_{\text{raw}} = \rho(W_{\text{eff}})$ via `scipy.sparse.linalg.eigs` / power iteration. If $\gamma \rho_{\text{raw}} > 0.90$, automatically clamp $\gamma_{\text{eff}} = 0.90 / \rho_{\text{raw}}$, set `spectral_clamped = True`, log a warning, and solve Neumann series $x = \sum_{k=0}^{K} (\gamma_{\text{eff}} W_{\text{eff}})^k s_0$.

### 3.8 Purged & Embargoed Walk-Forward CV + PSR/DSR — `pipeline/quant/`
- Purge window $\ge \max(h)$ calendar days; embargo $\ge 5\%$ of fold span. Zero index overlap; all scalers, BOCPD priors, Hawkes params, HMM emissions, conformal calibrators, and ML models fit strictly inside each training fold.
- Bailey & López de Prado **PSR** & **DSR**:
  $$\text{PSR}(\widehat{SR}^*) = \Phi\!\left(\frac{(\widehat{SR} - \widehat{SR}^*)\sqrt{T-1}}{\sqrt{1 - \hat{\gamma}_3 \widehat{SR} + \frac{\hat{\gamma}_4 - 1}{4}\widehat{SR}^2}}\right)$$
  with expected max Sharpe across $N$ trials:
  $$\widehat{SR}^*_N = \sqrt{\mathbb{V}[\{\widehat{SR}_n\}]} \Bigl((1-\gamma_E)\Phi^{-1}\!\bigl(1 - \tfrac{1}{N}\bigr) + \gamma_E \Phi^{-1}\!\bigl(1 - \tfrac{1}{Ne}\bigr)\Bigr)$$
  guaranteed monotonically non-increasing in $N = \text{n\_trials\_cumulative}$.

---

## 4. Locked Cross-Wave Integration Contracts

- `pipeline.contracts_v4`: `BronzeArtifactRef`, `CanonicalEntity`, `TemporalAssertion`, `TypedCausalEdge`, `KinematicAnomaly`, `DarkVesselDetection`, `OrbitalOverpass`, `StateSpacePosterior`, `ACHHypothesis`, `HypothesisDossier`, `ExperimentRecord`, `CausalChannel`, `ObjectType`, `HardIdScheme`, `EscalationState`, `BackfillMode`, `FeatureCoverage`, `KinematicAnomalyType`, `HypothesisCode`, `ExperimentStatus`, `ALL_ESCALATION_STATES`, `is_active_bitemporal`, `require_utc`.
- `pipeline.bronze`: `BronzeV4Store(root=DEFAULT_BRONZE_V4_ROOT)` with `put_bytes`, `get_bytes`, `get_text`, `verify_quote_span`, `index_in_db`, `sanitize_uri`, `normalize_quote_text`.
- `pipeline.graph.repository`: `GraphRepository` protocol, `InMemoryGraphRepository`, `PostgresGraphRepository`, `GraphProjection(nodes, edges, rx_graph, csr_by_channel, node_to_idx, idx_to_node, t_v, t_k, branch_id)`.
- `pipeline.graph.leontief_shock`: `ShockPropagationResult`, `propagate_leontief_shock(projection, initial_shocks, *, channels=None, damping_gamma=0.65, kappa=0.5, max_rho=0.90, dt_hours=0.0, max_iter=100, tol=1e-7)`.
- `pipeline.graph.what_if_branch`: `BUILTIN_SCENARIOS`, `run_what_if_scenario(repo, scenario_id_or_shocks, *, t_v, t_k, branch_id=None, persist=False)`.
- `pipeline.inference`:
  - `NormalInverseGammaBOCPD`, `GammaPoissonBOCPD`, `BOCPDResult`
  - `MultivariateHawkes`, `HawkesResult`, `fit_hawkes_em`
  - `EscalationHMM`, `HMMResult`
  - `compute_transfer_entropy`, `compute_granger_f_test`
  - `cluster_and_fuse_log_odds`, `compute_contradiction_entropy`
  - `SplitConformalCalibrator`, `ConformalPrediction`
- `pipeline.llm.gpu_client`: `acquire_gpu_lock(timeout_s=0.0)`, `OllamaV4Client` (`DEFAULT_MODEL="qwen3.5:9b-q4_K_M"`), `wrap_untrusted_text(text)`.
- `pipeline.llm.quote_extractor`: `extract_verified_claims(text, artifact_id, bronze_store, *, client=None)`.
- `pipeline.llm.redteam_ach`: `should_invoke_redteam(posterior)`, `generate_ach_dossier(posterior, verified_claims, causal_paths, *, client=None)`.
- `pipeline.quant.dsr_registry`: `compute_psr`, `compute_dsr`, `append_experiment_record`.
- `pipeline.quant.walkforward_ml`: `PurgedEmbargoedWalkForwardSplit`, `run_v4_ablation`.
- `pipeline.shadow_eval`: preserves ALL Phase 4 signatures (`round_trip_cost_bps`, `check_fade_bluff_eligibility`, `check_buildup_long_eligibility`, `select_delayed_fill_bar`, `compute_net_trade_return`, `compute_shadow_summary_stats`, `read_shadow_summary`) plus additive `deduplicate_episodes`, `check_supply_shock_spread_eligibility`, `build_leontief_spread_basket`, `fractional_kelly_size`, `update_source_reliability_history`.
- `api.routes_v4`: `create_v4_router(dsn, bronze_v4_root, shadow_dir, ablation_json_path)` mounted under `/api/v4`.
