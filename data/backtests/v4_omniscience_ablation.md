# Neton v4 — OMNISCIENCE 4-Arm Ablation Report

- Generated UTC: `2026-12-29T16:47:15.211332+00:00` | Git: `1f26ec4`
- Panel: `/home/alexr/Neton/data/corpus_2020_2026/panel_v4.parquet` (`n=88`, `2026_benchmark=14`)
- CV: Purged & Embargoed Walk-Forward (`n_splits=5`, `purge_days=20`, `embargo_pct=0.05`)

## 4-Arm Out-of-Fold Ablation Matrix

| Arm | Status | ROC-AUC | PR-AUC | Brier | BSS | LogLoss | Sharpe | Sortino | MaxDD | PSR | DSR | Conformal Cov |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `ARM_A_BASELINE` | `BENCHMARK_ARM` | `0.523244` | `0.491505` | `0.266314` | `-0.065255` | `0.731625` | `-0.101666` | `-0.124279` | `0.71245` | `0.159122` | `4.3e-05` | `None` |
| `ARM_B_NARRATIVE` | `BENCHMARK_ARM` | `0.478822` | `0.525983` | `0.282343` | `-0.129371` | `0.764224` | `-0.051479` | `-0.063921` | `0.641396` | `0.3107` | `0.000152` | `None` |
| `ARM_C_NETON_V4_CORE` | `PROMOTED_DEFAULT` | `0.551136` | `0.619552` | `0.261201` | `-0.044805` | `0.718152` | `0.040178` | `0.052356` | `0.593745` | `0.640876` | `0.002957` | `0.9536` |
  - Note (`ARM_C_NETON_V4_CORE`): `stochastic_backend=pipeline.inference`
| `ARM_C_PLUS_NEG_GOLDSTEIN` | `BENCHMARK_ARM` | `0.558368` | `0.629973` | `0.264753` | `-0.059014` | `0.729286` | `0.100681` | `0.13507` | `0.538552` | `0.803756` | `0.012454` | `0.9307` |
  - Note (`ARM_C_PLUS_NEG_GOLDSTEIN`): `stochastic_backend=pipeline.inference`
| `ARM_D_OPTIONAL_TORCH` | `REJECTED_BY_ABLATION` | `None` | `None` | `None` | `None` | `None` | `None` | `None` | `None` | `None` | `None` | `None` |
  - Note (`ARM_D_OPTIONAL_TORCH`): `TORCH_NOT_INSTALLED_CPU_LIGHTGBM_DEFAULT`

## 14-Case 2026 Benchmark Continuity vs Locked v3.2 (`c385414`)

| Model / Arm | ROC-AUC (2026 n=14) | Brier | BSS (0.50) | LogLoss |
|---|---:|---:|---:|---:|
| `v3.2::v3_0f2ef5e_det (ref)` | `0.7041` | `0.374` | `-0.4959` | `1.1804` |
| `v3.2::country_mean_std (prop + pfx>=0.25%)` | `0.6531` | `0.3941` | `-0.5764` | `1.2654` |
| `v3.2::qwen_bd(country_mu, prop+pfx>=0.25%)` | `0.5714` | `0.3729` | `-0.4916` | `1.1024` |
| `v4::ARM_A_BASELINE` | `0.571429` | `0.24357` | `0.025721` | `0.680228` |
| `v4::ARM_B_NARRATIVE` | `0.469388` | `0.282138` | `-0.128552` | `0.763816` |
| `v4::ARM_C_NETON_V4_CORE` | `0.469388` | `0.273036` | `-0.092143` | `0.743363` |
| `v4::ARM_C_PLUS_NEG_GOLDSTEIN` | `0.612245` | `0.254283` | `-0.017132` | `0.706236` |

## Forward Quantile Heads (LightGBM `q10`/`q50`/`q90` + CQR)

| Target | Status | n_valid | Raw Cov | CQR Cov (0.80 nom) | Q_hat | Pinball q50 | MAE q50 |
|---|---|---:|---:|---:|---:|---:|---:|
| `excess_ret_1d` | `OK` | 87 | `0.6437` | `0.908` | `0.032756` | `0.008719` | `0.017437` |
| `excess_ret_5d` | `OK` | 87 | `0.6782` | `0.908` | `0.066371` | `0.018015` | `0.036031` |
| `excess_ret_20d` | `OK` | 87 | `0.6552` | `0.8851` | `0.056696` | `0.031685` | `0.06337` |
| `vol_expansion_2d` | `OK` | 87 | `0.5977` | `0.9425` | `0.385076` | `0.190421` | `0.380842` |
| `vol_expansion_5d` | `OK` | 87 | `0.7471` | `0.8276` | `0.193371` | `0.144677` | `0.289354` |
| `vol_expansion_20d` | `OK` | 87 | `0.6552` | `0.9425` | `0.260935` | `0.113535` | `0.22707` |

## `weather_wind_max` Confounder Audit (Theater FE + Month sin/cos)

- `n_obs=88`, `n_theaters=6`, `R²(controls->wind)=0.4807`
- Raw AUC (all / ex-2026): `0.6446` / `0.6333`
- Residualized AUC (all / ex-2026): **`0.6862`** / **`0.6833`** (`Δ=0.0416`)
- Std Logit Coef raw vs controlled: `0.487` -> `0.6591` | Verdict: **`PARTIALLY_SURVIVES_CONTROLS`**

## Strict Blind Temporal Holdout (`2020-2025 -> 2026`, Zero 2026 in Train/Cal)

- Train `n=74` (`<=2025`), Blind Test `n=14` (`2026`), `ln(2)=0.693147`

| Arm | ROC-AUC | Brier | BSS(0.50) | LogLoss | Mean `p` | Std `p` | [Min, Max] |
|---|---:|---:|---:|---:|---:|---:|---|
| `ARM_A_BASELINE` | `0.612245` | `0.232396` | `0.070418` | `0.658119` | `0.5586` | `0.1134` | `[0.2861, 0.7094]` |
| `ARM_B_NARRATIVE` | `0.44898` | `0.299908` | `-0.199634` | `0.795247` | `0.5732` | `0.1346` | `[0.3288, 0.7612]` |
| `ARM_C_NETON_V4_CORE` | `0.591837` | `0.25262` | `-0.010478` | `0.714713` | `0.4994` | `0.1753` | `[0.2394, 0.8683]` |
| `ARM_C_PLUS_NEG_GOLDSTEIN` | `0.653061` | `0.243008` | `0.027967` | `0.693605` | `0.5188` | `0.1658` | `[0.2639, 0.8629]` |

## Ablation Cut Flags (`AUC_excl_2026 < 0.52`)

- `brent_ret_5d: AUC_ex26=0.4668 (only26=0.7755) -> DEGRADED_OOS_CUT_CANDIDATE`
- `vix_level: AUC_ex26=0.4690 (only26=0.2041) -> DEGRADED_OOS_CUT_CANDIDATE`
- `ovx_level: AUC_ex26=0.4251 (only26=0.2041) -> INVERTED_DEGRADED_OOS`
- `spy_ret_5d: AUC_ex26=0.3996 (only26=0.5918) -> INVERTED_DEGRADED_OOS`
- `ttf_ret_5d: AUC_ex26=0.3915 (only26=0.6327) -> INVERTED_DEGRADED_OOS`
- `basket_pre_ret_5d: AUC_ex26=0.4580 (only26=0.7347) -> DEGRADED_OOS_CUT_CANDIDATE`
- `alfred_brent_level: AUC_ex26=0.4953 (only26=0.0000) -> DEGRADED_OOS_CUT_CANDIDATE`
- `alfred_vix_level: AUC_ex26=0.4690 (only26=0.2041) -> DEGRADED_OOS_CUT_CANDIDATE`
- `KinAcc: AUC_ex26=0.4599 (only26=0.8571) -> DEGRADED_OOS_CUT_CANDIDATE`
- `KinAcc_T0: AUC_ex26=0.4414 (only26=0.7347) -> INVERTED_DEGRADED_OOS`
- `ClustR: AUC_ex26=0.3575 (only26=0.5510) -> INVERTED_DEGRADED_OOS`
- `Deesc24h: AUC_ex26=0.4333 (only26=0.5306) -> INVERTED_DEGRADED_OOS`
- `LocActΔ: AUC_ex26=0.4390 (only26=0.3878) -> INVERTED_DEGRADED_OOS`
- `gdelt_event_count: AUC_ex26=0.4238 (only26=0.3061) -> INVERTED_DEGRADED_OOS`
- `gdelt_coop_share: AUC_ex26=0.4046 (only26=0.3469) -> INVERTED_DEGRADED_OOS`
- `goldstein_mean: AUC_ex26=0.3620 (only26=0.3061) -> INVERTED_DEGRADED_OOS`
- `gdelt_domain_entropy_norm: AUC_ex26=0.4222 (only26=0.5102) -> INVERTED_DEGRADED_OOS`
- `gdelt_novel_source_rate: AUC_ex26=0.5086 (only26=0.7551) -> DEGRADED_OOS_CUT_CANDIDATE`
- `ioda_drop: AUC_ex26=0.3713 (only26=0.3265) -> INVERTED_DEGRADED_OOS`
- `seismic_shallow_count: AUC_ex26=0.4653 (only26=0.2449) -> DEGRADED_OOS_CUT_CANDIDATE`

## Standalone Feature ROC-AUC Table (Top 15 + Key Narrative)

| Feature | n_valid | AUC (All) | AUC (ex-2026) | AUC (2026 only) | Flag |
|---|---:|---:|---:|---:|---|
| `neg_goldstein_mean` | 84 | `0.6415` | `0.638` | `0.6939` | `SIGNAL_CANDIDATE` |
| `weather_wind_max` | 88 | `0.6446` | `0.6333` | `0.7245` | `SIGNAL_CANDIDATE` |
| `alfred_dgs10_level` | 88 | `0.5651` | `0.6012` | `0.4286` | `SIGNAL_CANDIDATE` |
| `gold_ret_5d` | 88 | `0.5888` | `0.5763` | `0.7143` | `MODEST_OOS` |
| `weather_precip_sum` | 88 | `0.5429` | `0.5712` | `0.3878` | `MODEST_OOS` |
| `kp_max` | 88 | `0.5183` | `0.565` | `0.1837` | `MODEST_OOS` |
| `gdelt_conflict_share` | 84 | `0.5614` | `0.5569` | `0.5714` | `MODEST_OOS` |
| `gdelt_missing_flag` | 88 | `0.5455` | `0.5541` | `0.5` | `MODEST_OOS` |
| `KinAcc_Tminus1d` | 84 | `0.5568` | `0.5479` | `0.7347` | `MODEST_OOS` |
| `kp_mean_24h` | 88 | `0.5222` | `0.5453` | `0.449` | `MODEST_OOS` |
| `asn_drop_pct` | 88 | `0.5137` | `0.5405` | `0.398` | `MODEST_OOS` |
| `pfx_drop_pct` | 88 | `0.5085` | `0.5281` | `0.4286` | `MODEST_OOS` |
| `alfred_brent_ret_5d` | 88 | `0.5475` | `0.5274` | `0.5918` | `MODEST_OOS` |
| `brent_ret_20d` | 88 | `0.5207` | `0.5274` | `0.4082` | `MODEST_OOS` |
| `alfred_dgs10_chg_5d` | 88 | `0.5292` | `0.5208` | `0.5306` | `MODEST_OOS` |
| `gdelt_novel_source_rate` | 84 | `0.5148` | `0.5086` | `0.7551` | `DEGRADED_OOS_CUT_CANDIDATE` |
| `seismic_max_mag` | 49 | `0.4685` | `0.5032` | `0.381` | `DEGRADED_OOS_CUT_CANDIDATE` |
| `alfred_brent_level` | 88 | `0.4158` | `0.4953` | `0.0` | `DEGRADED_OOS_CUT_CANDIDATE` |
| `cdse_s1_scene_count` | 88 | `0.4819` | `0.4752` | `0.5102` | `DEGRADED_OOS_CUT_CANDIDATE` |
| `alfred_vix_level` | 88 | `0.437` | `0.469` | `0.2041` | `DEGRADED_OOS_CUT_CANDIDATE` |
