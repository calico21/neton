# Neton v3.1 Precision Benchmark Report

- Generated UTC: `2026-12-29T15:35:29.795949+00:00`

## Comparison Matrix (v3 `0f2ef5e` vs. v3.1 Arms)

| Arm | Brier | BSS(0.5) | BSS(0.35) | LogLoss | AUC pk | AUC T-6h | AUC T0 | mean Δ | med Δ | Rec≥.4 | FPR≥.4 | FPR≥.6 | SD Chain | INSUFF | DNE |
|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|---|---|
| `v3_0f2ef5e_det (ref)` | `0.374` | `-0.4959` | `-0.3724` | `1.1804` | `0.7041` | `0.5714` | `0.4082` | `0.0829` | `0.0` | 3/7 | 1/7 | 0/7 | 6/7s|3/7p | 0s|0p | 7s|7p |
| `v3_0f2ef5e_qwen_raw (ref)` | `0.3671` | `-0.4683` | `-0.3471` | `1.0828` | `0.5918` | `0.6224` | `0.602` | `0.0386` | `0.01` | 1/7 | 1/7 | 0/7 | 4/7s|2/7p | 0s|0p | 7s|7p |
| `country_mean_std (v3.1)` | `0.393` | `-0.5718` | `-0.442` | `1.2625` | `0.6837` | `0.5918` | `0.5204` | `0.1086` | `0.24` | 3/7 | 2/7 | 0/7 | 5/7s|3/7p | 6s|7p | 1s|0p |
| `country_median_mad` | `0.3883` | `-0.5532` | `-0.4249` | `1.2456` | `0.602` | `0.5918` | `0.5204` | `0.0571` | `0.0` | 3/7 | 3/7 | 0/7 | 5/7s|3/7p | 6s|7p | 1s|0p |
| `critical_asn_mean_std` | `0.4324` | `-0.7296` | `-0.5868` | `1.3995` | `0.7143` | `0.5306` | `0.449` | `0.04` | `0.02` | 0/7 | 0/7 | 0/7 | 6/7s|3/7p | 6s|7p | 1s|0p |
| `critical_asn_median_mad` | `0.4324` | `-0.7296` | `-0.5868` | `1.3995` | `0.7143` | `0.5306` | `0.449` | `0.04` | `0.02` | 0/7 | 0/7 | 0/7 | 6/7s|3/7p | 6s|7p | 1s|0p |
| `hybrid_country_asn_mad` | `0.3883` | `-0.5532` | `-0.4249` | `1.2456` | `0.602` | `0.5918` | `0.5204` | `0.0571` | `0.0` | 3/7 | 3/7 | 0/7 | 5/7s|3/7p | 6s|7p | 1s|0p |
| `qwen_bounded_delta (±0.12)` | `0.3539` | `-0.4156` | `-0.2987` | `1.0428` | `0.6122` | `0.6327` | `0.6122` | `0.0429` | `0.01` | 3/7 | 2/7 | 0/7 | 4/7s|2/7p | 6s|7p | 1s|0p |

## Forensic Breakdown (Key `EW_NET` Cases)

| Case | Lbl | Peak h | Pfx% | ASN% | ChurnZ(μ) | ChurnZ(MAD) | ASN dev | Coord | Deesc24h | ClustR | LocActΔ | KinAcc | Wiki24h | SD v3.1 |
|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---|
| `strike_03_iran_july17` | 1 | -96 | 0.57 | 0.83 | 5.94 | 5.9 | 0 | False | 0.278 | 0.426 | 0.019 | 2.454 | 2 | True |
| `strike_04_iran_tunb_july15` | 1 | -48 | 0.57 | 0.85 | 6.37 | 5.9 | 0 | False | 0.152 | 0.727 | 0.34 | 4.889 | 0 | False |
| `strike_07_venezuela_caracas` | 1 | 0 | 0.58 | 3.7 | 2.81 | 2.8 | 0 | False | 0.324 | 0.365 | -0.133 | 6.0 | 0 | True |
| `false_03_mideast_truce_apr21` | 0 | -120 | 0.0 | 0.34 | 0.35 | 1.9 | 0 | False | 0.464 | 0.353 | 0.028 | 0.995 | 0 | True |

## Per-Case Delta — Arm: `qwen_bounded_delta (±0.12)` on `hybrid_country_asn_mad`

| Case | Lbl | Old Peak `p` | New Peak `p` | Δ | Tag | Old SD | New SD |
|---|---:|---:|---:|---:|---|---|---|
| `strike_01_cuba_havana` | 1 | `0.1` | `0.1` | `+0.000` | `DEADLINE_NO_EXECUTION` | True | True |
| `strike_02_iran_july25` | 1 | `0.17` | `0.17` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | False | False |
| `strike_03_iran_july17` | 1 | `0.36` | `0.4` | `+0.040` | `INSUFFICIENT_PHYSICAL_DATA` | True | True |
| `strike_04_iran_tunb_july15` | 1 | `0.42` | `0.42` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | False | False |
| `strike_05_iran_epic_fury` | 1 | `0.19` | `0.17` | `-0.020` | `INSUFFICIENT_PHYSICAL_DATA` | True | True |
| `strike_06_syria_hawkeye` | 1 | `0.27` | `0.18` | `-0.090` | `INSUFFICIENT_PHYSICAL_DATA` | False | False |
| `strike_07_venezuela_caracas` | 1 | `0.2` | `0.4` | `+0.200` | `INSUFFICIENT_PHYSICAL_DATA` | True | True |
| `false_01_hormuz_ultimatum_mar23` | 0 | `0.1` | `0.1` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | False | False |
| `false_02_kharg_deadline_apr06` | 0 | `0.23` | `0.4` | `+0.170` | `INSUFFICIENT_PHYSICAL_DATA` | False | False |
| `false_03_mideast_truce_apr21` | 0 | `0.43` | `0.18` | `-0.250` | `INSUFFICIENT_PHYSICAL_DATA` | True | True |
| `false_04_gulf_cancelled_may18` | 0 | `0.2` | `0.4` | `+0.200` | `INSUFFICIENT_PHYSICAL_DATA` | False | False |
| `false_05_iran_mou_jun11` | 0 | `0.12` | `0.12` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | True | True |
| `false_06_iran_pact_aug17` | 0 | `0.17` | `0.17` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | False | False |
| `false_07_midterms_nov03` | 0 | `0.19` | `0.17` | `-0.020` | `INSUFFICIENT_PHYSICAL_DATA` | False | False |

## Per-Case Delta — Arm: `country_mean_std (v3.1)` vs. `v3_0f2ef5e_det (ref)`

| Case | Lbl | Old Det Peak `p` | New `country_mean_std` Peak `p` | Δ | Tag | SD v3.1 |
|---|---:|---:|---:|---:|---|---|
| `strike_01_cuba_havana` | 1 | `0.16` | `0.08` | `-0.080` | `DEADLINE_NO_EXECUTION` | True |
| `strike_02_iran_july25` | 1 | `0.5` | `0.5` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | True |
| `strike_03_iran_july17` | 1 | `0.44` | `0.44` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | True |
| `strike_04_iran_tunb_july15` | 1 | `0.5` | `0.5` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | False |
| `strike_05_iran_epic_fury` | 1 | `0.38` | `0.06` | `-0.320` | `INSUFFICIENT_PHYSICAL_DATA` | True |
| `strike_06_syria_hawkeye` | 1 | `0.38` | `0.38` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | False |
| `strike_07_venezuela_caracas` | 1 | `0.38` | `0.38` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | True |
| `false_01_hormuz_ultimatum_mar23` | 0 | `0.44` | `0.44` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | False |
| `false_02_kharg_deadline_apr06` | 0 | `0.14` | `0.14` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | False |
| `false_03_mideast_truce_apr21` | 0 | `0.38` | `0.06` | `-0.320` | `INSUFFICIENT_PHYSICAL_DATA` | True |
| `false_04_gulf_cancelled_may18` | 0 | `0.38` | `0.44` | `+0.060` | `INSUFFICIENT_PHYSICAL_DATA` | False |
| `false_05_iran_mou_jun11` | 0 | `0.06` | `0.06` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | True |
| `false_06_iran_pact_aug17` | 0 | `0.38` | `0.38` | `+0.000` | `INSUFFICIENT_PHYSICAL_DATA` | False |
| `false_07_midterms_nov03` | 0 | `0.38` | `0.06` | `-0.320` | `INSUFFICIENT_PHYSICAL_DATA` | True |
