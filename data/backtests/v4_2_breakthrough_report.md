# Neton v4.2 — BREAKTHROUGH Ablation Report

- **Generated (UTC):** `2026-12-29T17:12:08.058725+00:00`
- **Git Hash:** `e3c7a26`
- **Prior `n_trials`:** `9` → **Final `n_trials`:** `42`
- **DEV rows:** `13152` | **SEALED_HOLDOUT_2026 rows:** `2178`
- **Unique daily continuous rows:** DEV `2192` | HOLDOUT `363`
- **Leaked features excluded:** `open_meteo_precip_sum_diag, open_meteo_wind_max_diag, weather_wind_max, weather_wind_z90`

## 1. Stage A — Hazard Models (`DEV_WALKFORWARD`, `onset_next_7d` primary)

| Target | Model | AUC | PR-AUC | Lift | Brier | BSS vs M0 | LogLoss | ECE | FA/TM | ΔAUC vs M0 (p) | ΔAUC vs M1 (p) | Bluff Rej | Verdict |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `onset_next_7d` | `M0_CLIMATOLOGY_PRIOR` | 0.565365 | 0.026002 | 1.141403 | 0.022455 | 0.0 | 0.13157 | 0.01394 | 3.964178 | 0.0 (1.0) | 0.017983 (0.701299) | 0.866667 | `BASELINE_CLIMATOLOGY` |
| `onset_next_7d` | `M1_ARM_A_MACRO_PRICE` | 0.547382 | 0.024484 | 1.074796 | 0.022538 | -0.003707 | 0.1195 | 0.012514 | 1.50042 | -0.017983 (0.701299) | 0.0 (1.0) | 0.966667 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_7d` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.577853 | 0.02751 | 1.20762 | 0.022441 | 0.000616 | 0.119924 | 0.014257 | 1.474845 | 0.012488 (0.707293) | 0.030471 (0.353646) | 0.933333 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_7d` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.589414 | 0.028111 | 1.234013 | 0.022365 | 0.004022 | 0.114802 | 0.011323 | 1.480528 | 0.02405 (0.461538) | 0.042033 (0.251748) | 0.966667 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_7d` | `M4_NESTED_LOG_ODDS_STACKER` | 0.547382 | 0.024484 | 1.074796 | 0.022538 | -0.003707 | 0.1195 | 0.012514 | 1.50042 | -0.017983 (0.701299) | 0.0 (1.0) | 0.966667 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_24h` | `M0_CLIMATOLOGY_PRIOR` | 0.560684 | 0.003991 | 1.221337 | 0.00326 | 0.0 | 0.024856 | 0.001892 | 4.035221 | 0.0 (1.0) | 0.022433 (0.767233) | 0.866667 | `BASELINE_CLIMATOLOGY` |
| `onset_next_24h` | `M1_ARM_A_MACRO_PRICE` | 0.53825 | 0.003772 | 1.154239 | 0.003274 | -0.004171 | 0.023551 | 0.000992 | 1.51747 | -0.022433 (0.767233) | 0.0 (1.0) | 0.966667 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_24h` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.565541 | 0.004549 | 1.392153 | 0.00326 | 4e-05 | 0.023119 | 0.001889 | 1.511787 | 0.004857 (0.943057) | 0.027291 (0.639361) | 0.933333 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_24h` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.585886 | 0.005234 | 1.60176 | 0.00326 | 0.000118 | 0.023064 | 0.001807 | 1.534521 | 0.025202 (0.645355) | 0.047636 (0.347652) | 0.9 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_24h` | `M4_NESTED_LOG_ODDS_STACKER` | 0.53825 | 0.003772 | 1.154239 | 0.003274 | -0.004171 | 0.023551 | 0.000992 | 1.51747 | -0.022433 (0.767233) | 0.0 (1.0) | 0.966667 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_72h` | `M0_CLIMATOLOGY_PRIOR` | 0.55697 | 0.011531 | 1.187627 | 0.009645 | 0.0 | 0.063376 | 0.005583 | 4.009645 | 0.0 (1.0) | 0.034631 (0.585415) | 0.866667 | `BASELINE_CLIMATOLOGY` |
| `onset_next_72h` | `M1_ARM_A_MACRO_PRICE` | 0.522339 | 0.01006 | 1.036088 | 0.009658 | -0.001375 | 0.058329 | 0.004483 | 1.51747 | -0.034631 (0.585415) | 0.0 (1.0) | 0.933333 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_72h` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.576395 | 0.012614 | 1.299114 | 0.009643 | 0.000211 | 0.058169 | 0.005714 | 1.497578 | 0.019425 (0.649351) | 0.054055 (0.253746) | 0.966667 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_72h` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.57813 | 0.013503 | 1.390652 | 0.009633 | 0.001277 | 0.05687 | 0.004774 | 1.514629 | 0.02116 (0.651349) | 0.05579 (0.137862) | 0.9 | `CEILING_HIT_NOT_PROMOTED` |
| `onset_next_72h` | `M4_NESTED_LOG_ODDS_STACKER` | 0.522339 | 0.01006 | 1.036088 | 0.009658 | -0.001375 | 0.058329 | 0.004483 | 1.51747 | -0.034631 (0.585415) | 0.0 (1.0) | 0.933333 | `CEILING_HIT_NOT_PROMOTED` |

## 2. Stage A — Continuous Volatility & Spread Targets (1 Row / Date)

| Target | Model | Spearman IC | NW t (p) | R²_OOS | CQR Cov | Naive Sharpe | VT-Kelly Sharpe | VT-Kelly DSR | Verdict |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | :--- |
| `ovx_expansion_5d` | `M1_ARM_A_MACRO_PRICE` | -0.011564 | -0.24311 (0.80792) | -0.164643 | 0.797919 | 0.824902 | 0.816293 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `ovx_expansion_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | -0.048607 | -1.141519 (0.253654) | -0.096229 | 0.801205 | 0.915862 | 0.979065 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `ovx_expansion_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.059884 | 1.250583 (0.211087) | -0.05942 | 0.788609 | 1.417817 | 1.236059 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `ttf_ng_vol_expansion_5d` | `M1_ARM_A_MACRO_PRICE` | 0.065969 | 1.336731 (0.18131) | -0.053168 | 0.80011 | 1.489968 | 1.312015 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `ttf_ng_vol_expansion_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.002088 | 0.044855 (0.964223) | -0.06504 | 0.807777 | 1.280818 | 0.852379 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `ttf_ng_vol_expansion_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | -0.054442 | -1.304346 (0.192115) | -0.046535 | 0.807777 | 1.420951 | 1.147159 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `bdry_stress_5d` | `M1_ARM_A_MACRO_PRICE` | -0.016067 | -0.325136 (0.745078) | -0.225061 | 0.812158 | -0.605169 | -0.759268 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `bdry_stress_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.006705 | 0.140697 (0.888109) | -0.108464 | 0.799014 | 0.117901 | -0.048293 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `bdry_stress_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.011049 | 0.253753 (0.799687) | -0.028014 | 0.796824 | 0.236598 | -0.368608 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `chokepoint_spread_5d` | `M1_ARM_A_MACRO_PRICE` | 0.00685 | 0.151781 (0.87936) | -0.141307 | 0.749179 | 0.34273 | 0.491131 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `chokepoint_spread_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | -0.025746 | -0.590324 (0.554974) | -0.13625 | 0.736583 | 0.090899 | 0.142717 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `chokepoint_spread_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | -0.088258 | -2.160011 (0.030772) | -0.142341 | 0.754655 | -0.213152 | -0.174478 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `brent_wti_spread_chg_5d` | `M1_ARM_A_MACRO_PRICE` | 0.24817 | 5.579157 (0.0) | 0.029321 | 0.786966 | 1.482391 | 0.891325 | 0.0 | `PROMOTED` |
| `brent_wti_spread_chg_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.24317 | 6.134513 (0.0) | 0.015417 | 0.789157 | 1.368165 | 1.002421 | 0.0 | `PROMOTED` |
| `brent_wti_spread_chg_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | -0.037513 | -0.942135 (0.346123) | -0.083324 | 0.759036 | 0.328488 | 0.073023 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `semis_capex_excess_5d` | `M1_ARM_A_MACRO_PRICE` | 0.033085 | 0.70351 (0.481738) | -0.060164 | 0.761227 | 0.119771 | 0.351214 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `semis_capex_excess_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | -0.00907 | -0.221818 (0.824456) | -0.02458 | 0.757393 | -0.261098 | -0.04921 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |
| `semis_capex_excess_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | -0.084264 | -2.293308 (0.02183) | -0.043252 | 0.763965 | -0.764251 | -0.101899 | 0.0 | `CEILING_HIT_NOT_PROMOTED` |

## 3. Stage B — `SEALED_HOLDOUT_2026` (Frozen, Single-Pass)

### 3.1 Hazard Holdout (`onset_next_7d`)
| Model | AUC | PR-AUC | Brier | BSS vs M0 | LogLoss | Bluff Rej |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `M0_CLIMATOLOGY_PRIOR` | 0.716171 | 0.051048 | 0.014612 | 0.0 | 0.075077 | 0.0 |
| `M1_ARM_A_MACRO_PRICE` | 0.564716 | 0.023991 | 0.014829 | -0.014848 | 0.079532 | 0.428571 |
| `M2_SPARSE_L2_LINEAR_V4_2` | 0.491639 | 0.04495 | 0.014765 | -0.010454 | 0.078479 | 0.285714 |
| `M3_MONOTONIC_SHALLOW_LGBM` | 0.559935 | 0.020049 | 0.014799 | -0.012782 | 0.078913 | 0.714286 |
| `M4_NESTED_LOG_ODDS_STACKER` | 0.564716 | 0.023991 | 0.014829 | -0.014848 | 0.079532 | 0.428571 |

### 3.2 Continuous Holdout (Unique 2026 Dates)
| Target | Model | Spearman IC | NW t (p) | R²_OOS | CQR Cov | VT-Kelly Sharpe |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| `ovx_expansion_5d` | `M1_ARM_A_MACRO_PRICE` | 0.000974 | 0.010245 (0.991826) | -0.225142 | 0.775281 | 1.028492 |
| `ovx_expansion_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | -0.230909 | -2.566768 (0.010265) | -0.11558 | 0.775281 | 0.787365 |
| `ovx_expansion_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.04955 | 0.478058 (0.632609) | -0.029983 | 0.786517 | 2.196304 |
| `ttf_ng_vol_expansion_5d` | `M1_ARM_A_MACRO_PRICE` | 0.023783 | 0.249137 (0.803254) | -0.009805 | 0.766854 | 0.8013 |
| `ttf_ng_vol_expansion_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.0362 | 0.374353 (0.708142) | -0.026716 | 0.766854 | 0.201025 |
| `ttf_ng_vol_expansion_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.108324 | 1.102614 (0.270195) | 0.015501 | 0.758427 | 0.814573 |
| `bdry_stress_5d` | `M1_ARM_A_MACRO_PRICE` | -0.116228 | -1.24549 (0.212952) | -0.162571 | 0.828169 | -1.565659 |
| `bdry_stress_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.02132 | 0.200943 (0.840743) | -0.042316 | 0.828169 | 0.910112 |
| `bdry_stress_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.087774 | 0.848154 (0.396352) | -0.241993 | 0.873239 | -1.003098 |
| `chokepoint_spread_5d` | `M1_ARM_A_MACRO_PRICE` | -0.096111 | -0.973416 (0.330347) | -0.113948 | 0.794366 | -0.330075 |
| `chokepoint_spread_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.086995 | 0.883868 (0.376767) | -0.037209 | 0.794366 | 0.948119 |
| `chokepoint_spread_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.080541 | 0.812964 (0.416239) | 0.028911 | 0.819718 | -0.004203 |
| `brent_wti_spread_chg_5d` | `M1_ARM_A_MACRO_PRICE` | 0.449497 | 3.947928 (7.9e-05) | 0.112828 | 0.357746 | 2.098357 |
| `brent_wti_spread_chg_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.414418 | 3.879667 (0.000105) | 0.070649 | 0.301408 | 2.349188 |
| `brent_wti_spread_chg_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.051384 | 0.632071 (0.527341) | 0.007732 | 0.422535 | 0.138178 |
| `semis_capex_excess_5d` | `M1_ARM_A_MACRO_PRICE` | 0.241547 | 2.726682 (0.006397) | 0.039174 | 0.605634 | 0.666177 |
| `semis_capex_excess_5d` | `M2_SPARSE_L2_LINEAR_V4_2` | 0.160097 | 1.97742 (0.047994) | 0.020081 | 0.605634 | 0.093922 |
| `semis_capex_excess_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | 0.297561 | 3.747319 (0.000179) | 0.047271 | 0.622535 | 1.544364 |

### 3.3 14 Locked 2026 Strike-vs-Postponed Continuity
| Source | Arm | ROC-AUC | Brier | BSS vs 0.50 | LogLoss |
| :--- | :--- | ---: | ---: | ---: | ---: |
| `v3.2_c385414` | `v3_0f2ef5e_det (ref)` | 0.7041 | 0.374 | -0.4959 | 1.1804 |
| `v3.2_c385414` | `country_mean_std (prop + pfx>=0.25%)` | 0.6531 | 0.3941 | -0.5764 | 1.2654 |
| `v3.2_c385414` | `qwen_bd(country_mu, prop+pfx>=0.25%)` | 0.5714 | 0.3729 | -0.4916 | 1.1024 |
| `v4.1_e3c7a26` | `v4.1::ARM_A_BASELINE` | 0.612245 | 0.232396 | 0.070418 | 0.658119 |
| `v4.1_e3c7a26` | `v4.1::ARM_B_NARRATIVE` | 0.44898 | 0.299908 | -0.199634 | 0.795247 |
| `v4.1_e3c7a26` | `v4.1::ARM_C_NETON_V4_CORE` | 0.591837 | 0.25262 | -0.010478 | 0.714713 |
| `v4.1_e3c7a26` | `v4.1::ARM_C_PLUS_NEG_GOLDSTEIN` | 0.653061 | 0.243008 | 0.027967 | 0.693605 |
| `v4.2_breakthrough` | `v4.2::M0_CLIMATOLOGY_PRIOR` | 0.357143 | 0.475994 | -0.903976 | 1.884209 |
| `v4.2_breakthrough` | `v4.2::M1_ARM_A_MACRO_PRICE` | 0.530612 | 0.47587 | -0.903481 | 1.86377 |
| `v4.2_breakthrough` | `v4.2::M2_SPARSE_L2_LINEAR_V4_2` | 0.061224 | 0.48222 | -0.92888 | 2.018249 |
| `v4.2_breakthrough` | `v4.2::M3_MONOTONIC_SHALLOW_LGBM` | 0.693878 | 0.473169 | -0.892677 | 1.834082 |
| `v4.2_breakthrough` | `v4.2::M4_NESTED_LOG_ODDS_STACKER` | 0.530612 | 0.47587 | -0.903481 | 1.86377 |

## 4. Promotion Verdicts

| Group | Target | Best Model | Verdict |
| :--- | :--- | :--- | :--- |
| `hazard` | `onset_next_7d` | `M3_MONOTONIC_SHALLOW_LGBM` | `CEILING_HIT_NOT_PROMOTED` |
| `hazard` | `onset_next_24h` | `M3_MONOTONIC_SHALLOW_LGBM` | `CEILING_HIT_NOT_PROMOTED` |
| `hazard` | `onset_next_72h` | `M3_MONOTONIC_SHALLOW_LGBM` | `CEILING_HIT_NOT_PROMOTED` |
| `continuous` | `ovx_expansion_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | `CEILING_HIT_NOT_PROMOTED` |
| `continuous` | `ttf_ng_vol_expansion_5d` | `M1_ARM_A_MACRO_PRICE` | `CEILING_HIT_NOT_PROMOTED` |
| `continuous` | `bdry_stress_5d` | `M3_MONOTONIC_SHALLOW_LGBM` | `CEILING_HIT_NOT_PROMOTED` |
| `continuous` | `chokepoint_spread_5d` | `M1_ARM_A_MACRO_PRICE` | `CEILING_HIT_NOT_PROMOTED` |
| `continuous` | `brent_wti_spread_chg_5d` | `M1_ARM_A_MACRO_PRICE` | `PROMOTED` |
| `continuous` | `semis_capex_excess_5d` | `M1_ARM_A_MACRO_PRICE` | `CEILING_HIT_NOT_PROMOTED` |
