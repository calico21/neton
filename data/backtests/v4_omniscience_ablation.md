# Neton v4 — OMNISCIENCE 4-Arm Ablation Report

- Generated UTC: `2026-12-29T16:31:06.778486+00:00` | Git: `c385414`
- Panel: `/home/alexr/Neton/data/corpus_2020_2026/panel_v4.parquet` (`n=88`, `2026_benchmark=14`)
- CV: Purged & Embargoed Walk-Forward (`n_splits=5`, `purge_days=20`, `embargo_pct=0.05`)

## 4-Arm Out-of-Fold Ablation Matrix

| Arm | Status | ROC-AUC | PR-AUC | Brier | BSS | LogLoss | Sharpe | Sortino | MaxDD | PSR | DSR | Conformal Cov |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `ARM_A_BASELINE` | `BENCHMARK_ARM` | `0.523244` | `0.491505` | `0.266314` | `-0.065255` | `0.731625` | `-0.101666` | `-0.124279` | `0.71245` | `0.159122` | `0.159122` | `None` |
| `ARM_B_NARRATIVE` | `BENCHMARK_ARM` | `0.478822` | `0.525983` | `0.282343` | `-0.129371` | `0.764224` | `-0.051479` | `-0.063921` | `0.641396` | `0.3107` | `0.04089` | `None` |
| `ARM_C_NETON_V4_CORE` | `PROMOTED_DEFAULT` | `0.526343` | `0.58129` | `0.276569` | `-0.106277` | `0.757218` | `0.022688` | `0.029118` | `0.593745` | `0.581857` | `0.041347` | `0.9444` |
  - Note (`ARM_C_NETON_V4_CORE`): `stochastic_backend=pipeline.inference`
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
| `v4::ARM_C_NETON_V4_CORE` | `0.632653` | `0.248782` | `0.004873` | `0.689796` |

## Forward Quantile Heads (LightGBM `q10`/`q50`/`q90`)

| Target | Status | n_valid | q10-q90 Cov | Pinball q50 | MAE q50 |
|---|---|---:|---:|---:|---:|
| `excess_ret_1d` | `OK` | 87 | `0.7586` | `0.008693` | `0.017386` |
| `excess_ret_5d` | `OK` | 87 | `0.6782` | `0.017445` | `0.034891` |
| `excess_ret_20d` | `OK` | 87 | `0.7126` | `0.031187` | `0.062374` |
| `vol_expansion_1d` | `INSUFFICIENT_SAMPLE` | 0 | `None` | `None` | `None` |
| `vol_expansion_5d` | `OK` | 87 | `0.7471` | `0.150368` | `0.300736` |
| `vol_expansion_20d` | `OK` | 87 | `0.6667` | `0.109307` | `0.218614` |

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
| `weather_wind_max` | 88 | `0.6446` | `0.6333` | `0.7245` | `SIGNAL_CANDIDATE` |
| `alfred_dgs10_level` | 88 | `0.5651` | `0.6012` | `0.4286` | `SIGNAL_CANDIDATE` |
| `gold_ret_5d` | 88 | `0.5888` | `0.5763` | `0.7143` | `MODEST_OOS` |
| `weather_precip_sum` | 88 | `0.5429` | `0.5712` | `0.3878` | `MODEST_OOS` |
| `firms_recent_count` | 20 | `0.57` | `0.57` | `None` | `MODEST_OOS` |
| `kp_max` | 88 | `0.5183` | `0.565` | `0.1837` | `MODEST_OOS` |
| `gdelt_conflict_share` | 84 | `0.5614` | `0.5569` | `0.5714` | `MODEST_OOS` |
| `KinAcc_Tminus1d` | 84 | `0.5568` | `0.5479` | `0.7347` | `MODEST_OOS` |
| `kp_mean_24h` | 88 | `0.5222` | `0.5453` | `0.449` | `MODEST_OOS` |
| `asn_drop_pct` | 88 | `0.5137` | `0.5405` | `0.398` | `MODEST_OOS` |
| `frp_excess_z` | 20 | `0.54` | `0.54` | `None` | `MODEST_OOS` |
| `pfx_drop_pct` | 88 | `0.5085` | `0.5281` | `0.4286` | `MODEST_OOS` |
| `alfred_brent_ret_5d` | 88 | `0.5475` | `0.5274` | `0.5918` | `MODEST_OOS` |
| `brent_ret_20d` | 88 | `0.5207` | `0.5274` | `0.4082` | `MODEST_OOS` |
| `alfred_dgs10_chg_5d` | 88 | `0.5292` | `0.5208` | `0.5306` | `MODEST_OOS` |
| `cdse_s1_scene_count` | 16 | `0.4844` | `0.5102` | `0.0` | `DEGRADED_OOS_CUT_CANDIDATE` |
| `gdelt_novel_source_rate` | 84 | `0.5148` | `0.5086` | `0.7551` | `DEGRADED_OOS_CUT_CANDIDATE` |
| `seismic_max_mag` | 49 | `0.4685` | `0.5032` | `0.381` | `DEGRADED_OOS_CUT_CANDIDATE` |
| `alfred_brent_level` | 88 | `0.4158` | `0.4953` | `0.0` | `DEGRADED_OOS_CUT_CANDIDATE` |
| `alfred_vix_level` | 88 | `0.437` | `0.469` | `0.2041` | `DEGRADED_OOS_CUT_CANDIDATE` |
