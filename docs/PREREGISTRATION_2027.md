# Neton — Clean 2027 Prospective Holdout Preregistration (`PREREGISTRATION_2027.md`)

- **Freeze Effective Window:** `2027-01-01T00:00:00Z .. 2027-12-31T23:59:59Z`
- **Freeze Base Commit:** `d0a1d1c` (patched and tagged **`v4.4-freeze-2027`** upon commit)
- **Status:** **SEALED PROSPECTIVE HOLDOUT** — zero feature edits, zero hyperparameter tuning, and zero threshold adjustments may be evaluated against 2027 outcomes and fed back into `v4.4` models.
- **Registry Counter at Freeze:** `61` cumulative trials (`42` v4–v4.2 + `4` v4.3 audit + `15` v4.4 bugfix rebaseline). Future `v5_physical_traffic` (e.g., PortWatch/GFW) MUST run in a separate branch with its own tracked trial counter and preregistration.

---

## 1. Frozen Feature Whitelists (`weather_wind_max` Permanently Excluded)

- **`MACRO_CROSS_ASSET_FEATURES` (10):** `ovx_vix_ratio`, `ovx_vix_z60`, `brent_wti_spread`, `brent_wti_z60`, `defense_vs_airlines_mom5`, `energy_vs_spy_mom5`, `gold_vs_dgs10_resid`, `freight_vol_ratio`, `semis_rel_mom5`, `alfred_dgs10_chg20`.
- **`OSINT_PHYSICAL_RESIDUAL_FEATURES` (10):** `neg_goldstein_z30`, `neg_goldstein_p10_tail`, `material_conflict_ratio`, `gdelt_event_burst_z30`, `gdelt_missing_flag`, `wiki_burst_z30`, `bgp_pfx_drop_z30`, `novel_hotspot_h3_log` *(excluded from continuous-panel AUC claims until background days are symmetric)*, `bocpd_cp_prob`, `hmm_p_escalated`.
- **`COMBINED_12_FEATURES` (12):** `ovx_vix_z60`, `brent_wti_z60`, `defense_vs_airlines_mom5`, `energy_vs_spy_mom5`, `gold_vs_dgs10_resid`, `freight_vol_ratio`, `neg_goldstein_z30`, `material_conflict_ratio`, `gdelt_missing_flag`, `wiki_burst_z30`, `bgp_pfx_drop_z30`, `bocpd_cp_prob`.
- **`MONOTONE_CONSTRAINTS_12`:** `[+1, +1, +1, +1, +1, +1, +1, +1, 0, +1, +1, +1]`.
- **Demoted Target:** **`brent_wti_spread_chg_5d` → `DEMOTED_ROLL_ARTIFACT`** (failed roll-safe `1..14` mask and `BNO/USO` ETF proxy check in v4.3 `d0a1d1c`).

---

## 2. Frozen Model Configurations (`M0`–`M4`)

- **`M0_CLIMATOLOGY_PRIOR`:** Empirical-Bayes shrunk per-theater prevalence (`prior_strength = 20.0`).
- **`M1_ARM_A_MACRO_PRICE`:** L2 `LogisticRegression`, `c_grid = (0.01, 0.05, 0.1, 0.5, 1.0)`, `inner_splits = 3` via `purged_date_splits(k=3, horizon=h, embargo=20)`.
- **`M2_SPARSE_L2_LINEAR_V4_2`:** Same as `M1` on `COMBINED_12_FEATURES`.
- **`M3_MONOTONIC_SHALLOW_LGBM`:** `max_depth=2, num_leaves=4, n_estimators=60, learning_rate=0.05, reg_lambda=5.0, monotone_constraints=MONOTONE_CONSTRAINTS_12`, monotone Platt calibration on inner `purged_date_splits` OOF predictions.
- **`M4_NESTED_LOG_ODDS_STACKER`:** Frozen strictly out-of-fold `M1` `logit(p_m1_oof)` offsets (`oof_probs`), `c_grid = (0.0, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5)`, **`improvement_margin = 1e-3` (FROZEN)**.
- **Continuous Uncertainty Calibration:** Causal Volatility-Scaled `ACI` (Gibbs & Candès 2021, `cqr_alpha=0.20, aci_gamma=0.05, vol_window=20, label_lag=5` for 5d targets).
- **Evaluation Tests:** `panel_dm(max_lag=14)` (with `21` sensitivity), calendar-month & onset-episode cluster bootstraps, homogeneous period-space `DSR`, right-censored binary labels (`censor_labels`), and `verdict_outcomes` live resolution scoring.

---

## 3. Frozen `Leontief` Causal Graph & Regime Detector Benchmarks

- **Leontief Shock Graph (`pipeline/graph/seed_vertical_slice_1.py`):** Edge weights, slack buffers, substitutability `sigma`, and spectral clamp `rho <= 0.90` are frozen at tag `v4.4-freeze-2027`.
  - **2027 Evaluation Metric:** Cross-sectional **Spearman rank IC** of `delta_x` vs realized `1d` and `5d` abnormal returns (vs `SPY`) strictly on **post-freeze (`>= 2027-01-01`) verified physical shock events**.
- **Regime Detector Benchmark:**
  - **2027 Evaluation Metric:** **Pre-`T0` recall** (`[T0 - 7d, T0)`) at a **fixed operating point of `1.0` false alarm / theater-month**, directly benchmarked against a univariate **GDELT volume `z30` baseline**.

---

## 4. Frozen `shadow_eval` Execution Rules (Zero Live Orders)

- **Canonical Theater -> Instrument Map (`CANONICAL_THEATER_INSTRUMENT_MAP`):**
  - `middle_east_hormuz` → `BZ=F`
  - `red_sea_suez` → `BZ=F`
  - `eastern_europe_black_sea` → `TTF=F`
  - `taiwan_strait_east_asia` → `SMH`
  - `latam_caribbean` → `CL=F`
  - `baltic` → `TTF=F`
- **Hard Gates:**
  - Non-canonical / CONUS US / Ireland dynamic H3 cells (`dyn:*`) are **hard-blocked** (`10` pre-v4.4 rows archived under `shadow_trades_invalid_pre_v4_4.parquet` tagged `INVALID_CONUS_FILTER`).
  - **True elapsed cooldown:** `>= 72.0h` per `(canonical_theater, book, instrument)` against full ISO timestamps (no string-hour truncation).
  - **Minimum score:** `p_materialize >= 0.50` for `BUILDUP_LONG`; `FADE_BLUFF` remains blocked on `INSUFFICIENT_PHYSICAL_DATA`.
  - **Costs & Sizing:** `t_k + 15m` fill latency, `25 bps` RT baseline (`+roll` tracked), `0.25x` Kelly vol-targeted (`10%` ann vol target, `2.0%` max-loss hard stop).
  - **Verdict Outcomes:** Live post-patch `L1`/`L3`/`L4` verdicts are scored additively in `verdict_outcomes` (`0015_verdict_outcomes.sql`) without mutating `verdicts`.
