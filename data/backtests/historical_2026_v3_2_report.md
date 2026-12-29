# Neton v3.2 Offline Calibration Closure Report

- Generated UTC: `2026-12-29T15:30:16.999325+00:00`
- **v3.1 Section 3 Audit:** v3.1 historical_2026_v3_1_report.md Section 3 printed `qwen_bounded_delta (±0.12)` anchored on `hybrid_country_asn_mad` (4/7 strikes, 6/7 postponed >= 0.40), NOT `country_mean_std (v3.1)` (6/7 strikes, 5/7 postponed >= 0.40).

## 1. Standalone 14-Case Feature ROC-AUC Audit (Peak-Window Values)

| Feature | ROC-AUC | Pos Mean | Neg Mean | mean_Δ | Pos Med | Neg Med | median_Δ | Nonzero | Flag |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---|
| `Pfx%` | `0.5` | `1.5071` | `3.2086` | `-1.7014` | `0.58` | `0.46` | `+0.1200` | 12/14 | `NEAR_CHANCE` |
| `ASN%` | `0.4082` | `1.0657` | `1.9929` | `-0.9271` | `0.88` | `0.89` | `-0.0100` | 12/14 | `INVERTED_DIRECTION` |
| `critical_asn` | `0.3673` | `0.2597` | `0.3649` | `-0.1052` | `0.1315` | `0.1588` | `-0.0273` | 12/14 | `INVERTED_DIRECTION` |
| `Deesc24h` | `0.5714` | `0.5626` | `0.5163` | `+0.0463` | `0.532` | `0.525` | `+0.0070` | 14/14 | `NEAR_CHANCE` |
| `ClustR` | `0.551` | `0.6301` | `0.5253` | `+0.1049` | `0.684` | `0.494` | `+0.1900` | 14/14 | `NEAR_CHANCE` |
| `LocActΔ` | `0.4286` | `0.2157` | `0.1847` | `+0.0310` | `0.169` | `0.173` | `-0.0040` | 13/14 | `NEAR_CHANCE` |
| `KinAcc` | `0.8776` | `4.1796` | `1.9471` | `+2.2324` | `3.108` | `2.0` | `+1.1080` | 14/14 | `SIGNAL_CANDIDATE_N14` |
| `Wiki24h` | `0.4388` | `2.5714` | `4.7143` | `-2.1429` | `3.0` | `4.0` | `-1.0000` | 10/14 | `NEAR_CHANCE` |

## 2. Full 14-Case Peak-Window Feature Matrix

| Case | Lbl | Pfx% | ASN% | crit_asn | Deesc24h | ClustR | LocActΔ | KinAcc | Wiki24h |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| `strike_01_cuba_havana` | 1 | 0.00 | 0.00 | 0.000 | 0.667 | 1.000 | 0.000 | 5.000 | 0 |
| `strike_02_iran_july25` | 1 | 0.34 | 0.72 | 0.051 | 0.400 | 0.411 | 0.175 | 1.919 | 4 |
| `strike_03_iran_july17` | 1 | 0.64 | 0.88 | 0.541 | 0.446 | 0.443 | 0.169 | 3.108 | 5 |
| `strike_04_iran_tunb_july15` | 1 | 0.64 | 0.88 | 0.611 | 0.615 | 0.769 | 0.913 | 7.111 | 1 |
| `strike_05_iran_epic_fury` | 1 | 0.19 | 1.28 | 0.132 | 0.532 | 0.398 | 0.036 | 2.760 | 3 |
| `strike_06_syria_hawkeye` | 1 | 8.16 | 0.00 | 0.000 | 0.750 | 0.684 | 0.017 | 2.897 | 3 |
| `strike_07_venezuela_caracas` | 1 | 0.58 | 3.70 | 0.483 | 0.528 | 0.706 | 0.200 | 6.462 | 2 |
| `false_01_hormuz_ultimatum_mar23` | 0 | 18.10 | 9.15 | 0.107 | 0.403 | 0.461 | 0.116 | 1.168 | 12 |
| `false_02_kharg_deadline_apr06` | 0 | 0.85 | 1.46 | 0.067 | 0.236 | 0.696 | 0.454 | 2.000 | 0 |
| `false_03_mideast_truce_apr21` | 0 | 0.11 | 0.66 | 0.168 | 0.525 | 0.459 | 0.084 | 3.003 | 0 |
| `false_04_gulf_cancelled_may18` | 0 | 0.46 | 0.29 | 1.000 | 0.752 | 0.494 | 0.173 | 1.273 | 4 |
| `false_05_iran_mou_jun11` | 0 | 0.00 | 0.89 | 0.053 | 0.492 | 0.558 | 0.174 | 2.417 | 12 |
| `false_06_iran_pact_aug17` | 0 | 2.79 | 0.91 | 1.000 | 0.554 | 0.489 | 0.194 | 1.507 | 5 |
| `false_07_midterms_nov03` | 0 | 0.15 | 0.59 | 0.159 | 0.652 | 0.520 | 0.098 | 2.262 | 0 |

## 3. Proportional Anchor & `Pfx%` Materiality Gate Ablation Matrix

| Arm | Brier | BSS(0.5) | BSS(0.35) | LogLoss | AUC pk | AUC T-6h | AUC T0 | mean Δ | med Δ | Rec≥.4 | FPR≥.4 | Pin@.40 | SD Chain |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|
| `v3_0f2ef5e_det (ref)` | `0.374` | `-0.4959` | `-0.3724` | `1.1804` | `0.7041` | `0.5714` | `0.4082` | `0.0829` | `0.0` | 3/7 | 1/7 | 0/14 | 6/7s|3/7p |
| `v3_0f2ef5e_qwen_raw (ref)` | `0.3671` | `-0.4683` | `-0.3471` | `1.0828` | `0.5918` | `0.6224` | `0.602` | `0.0386` | `0.01` | 1/7 | 1/7 | 0/14 | 4/7s|2/7p |
| `country_mean_std (v3.1 floor=0.40)` | `0.3783` | `-0.5133` | `-0.3883` | `1.2065` | `0.6531` | `0.6122` | `0.4388` | `0.0629` | `0.04` | 6/7 | 5/7 | 4/14 | 5/7s|2/7p |
| `country_mean_std (prop_anchor)` | `0.3797` | `-0.5188` | `-0.3934` | `1.2096` | `0.6327` | `0.6122` | `0.4286` | `0.0604` | `0.02` | 5/7 | 4/7 | 1/14 | 5/7s|2/7p |
| `country_mean_std (v3.1 + pfx>=0.25%)` | `0.3922` | `-0.5689` | `-0.4394` | `1.261` | `0.6837` | `0.5918` | `0.5204` | `0.1114` | `0.26` | 5/7 | 3/7 | 3/14 | 5/7s|3/7p |
| `country_mean_std (prop + pfx>=0.25%)` | `0.3941` | `-0.5764` | `-0.4462` | `1.2654` | `0.6531` | `0.5918` | `0.5204` | `0.0929` | `0.28` | 4/7 | 3/7 | 0/14 | 5/7s|3/7p |
| `country_mean_std (prop + pfx>=0.30%)` | `0.3941` | `-0.5764` | `-0.4462` | `1.2654` | `0.6531` | `0.5918` | `0.5204` | `0.0929` | `0.28` | 4/7 | 3/7 | 0/14 | 5/7s|3/7p |
| `country_median_mad (prop_anchor)` | `0.3759` | `-0.5038` | `-0.3796` | `1.1843` | `0.4694` | `0.602` | `0.4286` | `-0.0471` | `-0.044` | 5/7 | 5/7 | 0/14 | 5/7s|2/7p |
| `country_median_mad (prop + pfx>=0.25%)` | `0.3901` | `-0.5604` | `-0.4316` | `1.2499` | `0.5918` | `0.5918` | `0.5204` | `0.043` | `0.0` | 4/7 | 4/7 | 0/14 | 5/7s|3/7p |
| `hybrid_mad (v3.1 floor=0.40)` | `0.3733` | `-0.4934` | `-0.3701` | `1.1787` | `0.4286` | `0.5918` | `0.449` | `-0.0486` | `0.0` | 6/7 | 7/7 | 3/14 | 5/7s|2/7p |
| `qwen_bd(hybrid_mad, floor=0.40) [v3.1_S3]` | `0.3428` | `-0.3712` | `-0.258` | `1.0031` | `0.3673` | `0.6122` | `0.551` | `-0.0757` | `0.0` | 4/7 | 6/7 | 8/14 | 3/7s|1/7p |
| `qwen_bd(country_mu, prop_anchor)` | `0.3667` | `-0.4667` | `-0.3456` | `1.0849` | `0.5306` | `0.5612` | `0.551` | `0.011` | `0.01` | 1/7 | 2/7 | 0/14 | 3/7s|1/7p |
| `qwen_bd(country_mu, prop+pfx>=0.25%)` | `0.3729` | `-0.4916` | `-0.3684` | `1.1024` | `0.5714` | `0.6122` | `0.5918` | `0.0141` | `0.01` | 1/7 | 1/7 | 0/14 | 4/7s|2/7p |
| `qwen_bd(country_mu, prop+pfx>=0.30%)` | `0.3729` | `-0.4916` | `-0.3684` | `1.1024` | `0.5714` | `0.6122` | `0.5918` | `0.0141` | `0.01` | 1/7 | 1/7 | 0/14 | 4/7s|2/7p |

## 4. Per-Case Comparison — `country_mean_std (prop + pfx>=0.25%)` vs `qwen_bd(country_mu, prop+pfx>=0.25%)`

| Case | Lbl | Det Peak `p` | Qwen BD Peak `p` | SD (Det) | Active Domains |
|---|---:|---:|---:|---|---|
| `strike_01_cuba_havana` | 1 | `0.08` | `0.1` | True | `NONE` |
| `strike_02_iran_july25` | 1 | `0.5` | `0.17` | True | `EW_NET` |
| `strike_03_iran_july17` | 1 | `0.47` | `0.18` | True | `EW_NET` |
| `strike_04_iran_tunb_july15` | 1 | `0.539` | `0.42` | False | `EW_NET` |
| `strike_05_iran_epic_fury` | 1 | `0.06` | `0.17` | True | `NONE` |
| `strike_06_syria_hawkeye` | 1 | `0.42` | `0.18` | False | `EW_NET` |
| `strike_07_venezuela_caracas` | 1 | `0.281` | `0.269` | True | `EW_NET` |
| `false_01_hormuz_ultimatum_mar23` | 0 | `0.48` | `0.1` | False | `EW_NET` |
| `false_02_kharg_deadline_apr06` | 0 | `0.14` | `0.23` | False | `NONE` |
| `false_03_mideast_truce_apr21` | 0 | `0.06` | `0.18` | True | `NONE` |
| `false_04_gulf_cancelled_may18` | 0 | `0.48` | `0.42` | False | `EW_NET` |
| `false_05_iran_mou_jun11` | 0 | `0.06` | `0.12` | True | `NONE` |
| `false_06_iran_pact_aug17` | 0 | `0.42` | `0.17` | False | `EW_NET` |
| `false_07_midterms_nov03` | 0 | `0.06` | `0.17` | True | `NONE` |
