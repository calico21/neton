# Neton v4.2 — BREAKTHROUGH Pre-Registration (`PREREGISTRATION_V4_2.md`)

**Base Commit:** `e3c7a26` (`v4.1`)
**Locked Before Model Training:** `2026-12-29T16:58Z`
**Prior Cumulative `n_trials`:** **`9`** (verified identical in PostgreSQL `v4_experiment_registry` and `data/backtests/experiment_registry.parquet`)
**Primary Rule:** Zero peeking, zero tuning, zero feature selection against `SEALED_HOLDOUT_2026`. Every evaluated model/target trial (including failures) MUST append immutably to `v4_experiment_registry` starting at `n_trials_cumulative = 10`.

---

## 1. Wave 0 Forensic Leakage Audit Verdict (`data/backtests/v4_2_leakage_audit.json`)

### 1.1 `weather_wind_max` → **`LEAKED_OR_CONFOUNDED` (EXCLUDED)**
- **Confirmed code bug:** `pipeline/quant/corpus/panel_builder.py:644` stamps Open-Meteo daily summaries (`wind_speed_10m_max` covering `[00:00, 23:59]` UTC) at `T00:00:00Z`, allowing same-day post-event wind (`12/88` events had same-day wind exceeding prior 6-day max).
- **Results (1,000-shuffle permutation tests):**
  - Leaky daily `<= t0_date`: AUC `0.6446`, global `p = 0.031`.
  - Strict daily `< t0_date`: AUC `0.6482`, `theater × season` interaction `R² = 0.6227`, residualized AUC `0.6183`, within-theater `p = 0.0599` (NOT significant).
  - Strict hourly 7d `< T0`: AUC `0.6426`, `theater × season` `R² = 0.6234`, residualized AUC `0.6046`, within-theater `p = 0.0989` (NOT significant).
  - Strict hourly 24h `< T0`: AUC `0.5850`, `theater × season` `R² = 0.5785`, **residualized AUC `0.5170`, within-theater `p = 0.7672` (pure noise)**.
- **Binding Pre-Registration Action:** `weather_wind_max` / `weather_wind_z90` is **EXCLUDED** from all v4.2 candidate model whitelists.

### 1.2 Market & ALFRED Daily-Bar Shift Audit
- **`39/44` (`88.64%`)** positive onsets occur before `21:00 UTC` (prior to NYSE/COMEX daily close).
- Leaky `<= t0_date` vs strict completed `< t0_date` (`t - 1` completed bar):
  - `gold_ret_5d`: `2026 n=14` AUC **`0.7143 → 0.5714` (`Δ = -0.1429`)**; all `0.5888 → 0.5811`.
  - `brent_ret_5d`: `2026 n=14` AUC `0.7755 → 0.7347` (`Δ = -0.0408`); all `0.5139 → 0.5052`.
  - `vix_level`: all `0.4370 → 0.4145` (`Δ = -0.0225`).
  - `ovx_level`: all `0.3993 → 0.3693` (`Δ = -0.0300`); `2026` `0.2041 → 0.1633`.
  - `alfred_dgs10_level` / `alfred_brent_ret_5d`: `Δ = 0.0000` (already strictly lagged by ALFRED release timing).
- **Binding Pre-Registration Action:** ALL v4.2 daily features (market, ALFRED, Wikimedia, RIPEstat, IODA, GDELT daily aggregates, Open-Meteo if stored for diagnostics only) enforce strict **`obs_date < t_cutoff_date`** (where `t_cutoff = date T00:00:00Z`).

### 1.3 Live `e3c7a26` Health Baseline
- `v4_state_posteriors`: `19` (`2026-12-29T16:41:14Z`)
- `v4_hypothesis_dossiers`: `2` (`2026-12-29T16:41:14Z`)
- `v4_source_reliability_history`: `24` (`16:41:00Z .. 16:41:36Z`)
- `v4_experiment_registry`: `9` (`prior_n_trials = 9`, synced PG & Parquet)
- `data/silver/adsb_rolling/`: `2` files, `0.25 min` span, `0.028 MB`, `162` tracks (`148` multi-point, `0` tracks `>= 20 min`).

---

## 2. Sealed Data Splits & Validation Scheme

- **`DEV_WALKFORWARD`:** `2020-01-01 .. 2025-12-31` (`6` theaters × `2,192` days = `13,152` raw theater-days). ALL feature scaling, winsorizing (p1/p99), hyperparameter `C`/`alpha` tuning, Beta/Platt calibration, CQR quantile fitting, and model design happen **strictly inside training folds of `DEV_WALKFORWARD`**.
  - CV: Expanding/rolling Block-Purged & Embargoed Walk-Forward (`n_splits=5`, `purge_days=10` `>= max(horizon=7d, 10d)`, `embargo_days=20`).
- **`SEALED_HOLDOUT_2026`:** `2026-01-01 .. 2026-12-29` (`6` theaters × `363` days = `2,178` raw theater-days). **Touched ONCE** at final Stage B evaluation with zero tuning.
- **Refractory Mask (Hazard Targets Only):** `in_refractory_7d == True` (`(onset, onset + 7d]`) is excluded from hazard training/eval so continuing multi-day strikes do not masquerade as new surprise onsets.

---

## 3. Pre-Registered Feature Whitelists (Strictly `t - 1` Completed Data, `<= 12` Orthogonal Features per Family)

### 3.1 `MACRO_CROSS_ASSET_FEATURES` (`M1_ARM_A_MACRO_PRICE`, `10` features)
1. `ovx_vix_ratio` — `^OVX / ^VIX` (energy fear stripped of broad equity panic)
2. `ovx_vix_z60` — trailing 60d causal z-score of `ovx_vix_ratio`
3. `brent_wti_spread` — `BZ=F - CL=F` (waterborne/Hormuz supply premium)
4. `brent_wti_z60` — trailing 60d causal z-score of `brent_wti_spread`
5. `defense_vs_airlines_mom5` — 5d delta of `log(ITA / JETS)`
6. `energy_vs_spy_mom5` — 5d delta of `log(XLE / SPY)`
7. `gold_vs_dgs10_resid` — trailing 60d causal OLS residual of `GC=F` 5d return vs ALFRED `DGS10` 5d change
8. `freight_vol_ratio` — `BDRY` 5d realized vol / 20d realized vol
9. `semis_rel_mom5` — 5d delta of `log(SMH / QQQ)`
10. `alfred_dgs10_chg20` — 20-obs change in archival ALFRED `DGS10` (`vintage <= t_cutoff`, `obs < t_cutoff`)

### 3.2 `OSINT_PHYSICAL_RESIDUAL_FEATURES` (`10` orthogonal features — NO `weather_wind_max`!)
1. `neg_goldstein_z30` — within-theater causal 30d z-score of `-goldstein_mean`
2. `neg_goldstein_p10_tail` — negative of 10th-percentile Goldstein tail (extreme coercive events)
3. `material_conflict_ratio` — `QC4 / max(1, QC3 + QC4)` (physical action vs verbal bluster)
4. `gdelt_event_burst_z30` — within-theater causal 30d z-score of `log1p(event_count)`
5. `gdelt_missing_flag` — `1.0` when GDELT day missing/quiet (never drop surprise precursors)
6. `wiki_burst_z30` — within-theater causal 30d z-score of `log1p(strategic_pageviews)`
7. `bgp_pfx_drop_z30` — within-theater causal 30d z-score of RIPEstat prefix drop %
8. `novel_hotspot_h3_log` — `log1p(novel_hotspot_h3_count)` (when event-linked FIRMS observed; honest `NaN` otherwise)
9. `bocpd_cp_prob` — strictly causal forward-only BOCPD changepoint probability (continuous + count stream max)
10. `hmm_p_escalated` — strictly causal forward-only `EscalationHMM` probability `P(S2) + P(S3)`

*(Note: `s1_tail_contrast_db = vv_p99_db - vv_p50_db` is evaluated in dedicated SAR coverage diagnostics when observed, kept honestly `NaN` on days without Sentinel-1 matched-orbit Statistical API coverage.)*

### 3.3 `M2`/`M3`/`M4` Combined Whitelist (`<= 12` orthogonal features for `M2`/`M3`)
Selected strictly from the pre-registered lists above (zero post-hoc peeking):
- `ovx_vix_z60`, `brent_wti_z60`, `defense_vs_airlines_mom5`, `energy_vs_spy_mom5`, `gold_vs_dgs10_resid`, `freight_vol_ratio`, `neg_goldstein_z30`, `material_conflict_ratio`, `gdelt_missing_flag`, `wiki_burst_z30`, `bgp_pfx_drop_z30`, `bocpd_cp_prob` (`12` exact features).
- **`M4_NESTED_LOG_ODDS_STACKER`** uses frozen `logit(M1_ARM_A_MACRO_PRICE)` as offset + heavily shrunk L2 residual over the `10` `OSINT_PHYSICAL_RESIDUAL_FEATURES`.

---

## 4. Pre-Registered Model Families & Physical Monotonic Constraints

1. **`M0_CLIMATOLOGY_PRIOR`:** In-fold theater empirical prevalence $\pi_{\text{theater}}$ (true `BSS` denominator).
2. **`M1_ARM_A_MACRO_PRICE`:** L2-regularized Logistic (classification) / Ridge (regression), `C`/`alpha` via inner purged CV on `MACRO_CROSS_ASSET_FEATURES`.
3. **`M2_SPARSE_L2_LINEAR_V4_2`:** L2-regularized Logistic / ElasticNet on the locked `12`-feature combined whitelist.
4. **`M3_MONOTONIC_SHALLOW_LGBM`:** LightGBM `max_depth=2`, `num_leaves=4`, `min_child_samples=40` (clamped cleanly on tiny `n=88` benchmark), `reg_lambda=5.0`, wrapped in fold-level Platt/Beta calibration, with physical `monotone_constraints`:
   - `ovx_vix_z60: +1`, `brent_wti_z60: +1`, `defense_vs_airlines_mom5: +1`, `energy_vs_spy_mom5: +1`, `gold_vs_dgs10_resid: +1`, `freight_vol_ratio: +1`, `neg_goldstein_z30: +1`, `material_conflict_ratio: +1`, `gdelt_missing_flag: 0`, `wiki_burst_z30: +1`, `bgp_pfx_drop_z30: +1`, `bocpd_cp_prob: +1`.
5. **`M4_NESTED_LOG_ODDS_STACKER`:** Frozen `logit(M1)` offset + L2-shrunk residual logistic/ridge on `OSINT_PHYSICAL_RESIDUAL_FEATURES` (`C_resid` grid includes heavy shrinkage so noise automatically reverts to `M1`).

---

## 5. Pre-Registered Targets (4 Groups)

1. **Discrete-Time Hazard (Theater-Day, `~15,330` rows, 7d refractory excluded):**
   - Primary: `onset_next_7d` (`(t, t+7d]`)
   - Diagnostics: `onset_next_24h` (`(t, t+1d]`), `onset_next_72h` (`(t, t+3d]`)
2. **Continuous Volatility Regimes (`~1,750+` trading days):**
   - `ovx_expansion_5d` = `log(rv_BZ_next5d / rv_BZ_prev20d)` (+ binary `ovx_stress_spike_5d`, top quartile fit strictly in-fold)
   - `ttf_ng_vol_expansion_5d` = `log(rv_TTF_next5d / rv_TTF_prev20d)` (falls back to `NG=F` where `TTF=F` unavailable)
   - `bdry_stress_5d` = `BDRY` 5d excess return vs `SPY` (plus `bdry_vol_ratio_5d`)
3. **Relative-Value Cross-Asset Spreads (`~1,750+` trading days):**
   - `chokepoint_spread_5d` = `0.5*(z(BZ_5d)+z(ITA_5d)) - 0.5*(z(JETS_5d)+z(SPY_5d))` (trailing 60d causal z-scale)
   - `brent_wti_spread_chg_5d` = 5d forward change in `BZ=F - CL=F`
   - `semis_capex_excess_5d` = `ret_5d(SMH) - ret_5d(QQQ)`
4. **Event-Benchmark Continuity & Bluff Rejection:**
   - `14` locked 2026 strike-vs-postponed cases (`v3.2 c385414` vs `v4.1 e3c7a26` vs `v4.2`)
   - `44` matched non-execution / bluff dates (`bluff_deescalation_day`)

---

## 6. Promotion Bar (Honest Ceiling Rule)
A target/model is promoted to production default **ONLY IF** on `DEV_WALKFORWARD` (and confirmed un-peaked on `SEALED_HOLDOUT_2026`):
- Paired block-bootstrap `p < 0.05` vs `M0_CLIMATOLOGY_PRIOR` (and vs `M1` to claim OSINT lift),
- Positive `BSS` vs empirical climatology (for binary targets) or significant positive Spearman IC (`NW p < 0.05`, `R²_OOS > 0`) for continuous targets,
- Honest cumulative `DSR(total_n_trials)` reported beside every Sharpe/Sortino.
If covert surprise onset fails the bar, report **`CEILING_HIT_NOT_PROMOTED`** bluntly and promote the best verified high-power target(s).

---

## 7. Locked Cross-Wave Module Contracts
- `pipeline/telemetry/highsnr_v4_2.py`: `compute_daily_cross_asset_features`, `compute_gdelt_cameo_daily_features`, `retry_missing_firms_and_score_novelty`, `compute_sar_tail_contrast`, `fetch_s1_tail_statistics`, `probe_nga_msi_warnings`, `fetch_wikimedia_pageviews_bulk`, `compute_causal_theater_stochastics`.
- `pipeline/quant/hazard_panel.py`: `THEATERS_6`, `build_hazard_panel_v4_2`, `compute_forward_market_targets`.
- `pipeline/quant/significance.py`: `delong_roc_variance`, `paired_block_bootstrap_delta_auc`, `newey_west_variance`, `diebold_mariano_hac_test`, `effective_sample_size`, `calibration_diagnostics`, `spearman_ic_with_nw_tstat`, `cumulative_dsr_from_registry`.
- `pipeline/quant/models_v4_2.py`: `M0ClimatologyPrior`, `M1ArmAMacroPrice`, `M2SparseL2LinearV42`, `M3MonotonicShallowLGBM`, `M4NestedLogOddsStacker`, `fit_predict_regression_cqr`.
- `pipeline/shadow_eval.py`: preserves ALL existing Phase 4/5 signatures + adds `volatility_targeted_kelly_size`, `check_vol_regime_long_eligibility`.
