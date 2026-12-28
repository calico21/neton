# Neton 14-Case 2026 Historical Benchmark v3 (Stepwise Ablation)

- Generated UTC: `2026-12-28T23:18:26.652581+00:00`
- Model: `qwen3.5:9b-q4_K_M` (`think=false`, `num_ctx=4096`, `keep_alive=0`)

## Stepwise Ablation Matrix

| Stage | Samples | Brier | LogLoss | Recall >=0.40 | Recall >=0.60 | FPR >=0.40 | FPR >=0.60 | Fallbacks | Inv IDs | Latency |
|---|---:|---:|---:|---|---|---|---|---:|---:|---:|
| `v2 `deterministic` (strict_production)` | 112 | `0.4024` | `1.2514` | — | — | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `v2 `deterministic` (narrative_only_ablation)` | 112 | `0.3589` | `1.0705` | — | — | 1/7 (14.3%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `v2 `qwen3.5` (strict_production)` | 56 | `0.4004` | `1.1745` | — | — | 0/7 (0.0%) | 0/7 (0.0%) | 2 | 0 | 11.52s |
| `v2 `qwen3.5` (narrative_only_ablation)` | 56 | `0.3592` | `0.9987` | — | — | 0/7 (0.0%) | 0/7 (0.0%) | 2 | 0 | 11.52s |
| `v2_features_det (strict)` | 112 | `0.424` | `1.3399` | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `+ gdelt_anti_echo (strict)` | 112 | `0.4266` | `1.3599` | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `+ wikimedia_revs (strict)` | 112 | `0.4266` | `1.3599` | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `+ metar_wx_lunar (strict)` | 112 | `0.4266` | `1.3599` | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `+ usgs_seismic (strict)` | 112 | `0.4266` | `1.3599` | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `+ ripestat_bgp (strict)` | 112 | `0.372` | `1.1636` | 3/7 (42.9%) | 0/7 (0.0%) | 1/7 (14.3%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `+ polymarket_micro (strict)` | 112 | `0.372` | `1.1636` | 3/7 (42.9%) | 0/7 (0.0%) | 1/7 (14.3%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `full_v3_motifs (strict)` | 112 | `0.374` | `1.1804` | 3/7 (42.9%) | 0/7 (0.0%) | 1/7 (14.3%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `full_v3_motifs (narr_only)` | 112 | `0.4286` | `1.3767` | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 0.0s |
| `full_v3 `qwen3.5:9b-q4_K_M` (strict)` | 56 | `0.3671` | `1.0828` | 1/7 (14.3%) | 0/7 (0.0%) | 1/7 (14.3%) | 0/7 (0.0%) | 0 | 0 | 9.76s |
| `full_v3 `qwen3.5:9b-q4_K_M` (narr_only)` | 56 | `0.398` | `1.2043` | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 9.78s |

## Per-Case Summary (Full v3 Strict)

| Case | Label | Peak `p` | Tag | Lead (h) | Domains | Motifs |
|---|---:|---:|---|---:|---|---|
| `strike_01_cuba_havana` | 1 | `0.1` | `DEADLINE_NO_EXECUTION` | — | — | STAND_DOWN_CHAIN |
| `strike_02_iran_july25` | 1 | `0.17` | `DEADLINE_NO_EXECUTION` | — | — | — |
| `strike_03_iran_july17` | 1 | `0.36` | `DEADLINE_NO_EXECUTION` | — | EW_NET | STAND_DOWN_CHAIN |
| `strike_04_iran_tunb_july15` | 1 | `0.42` | `MIXED` | 6 | EW_NET | — |
| `strike_05_iran_epic_fury` | 1 | `0.19` | `DEADLINE_NO_EXECUTION` | — | — | STAND_DOWN_CHAIN |
| `strike_06_syria_hawkeye` | 1 | `0.27` | `DEADLINE_NO_EXECUTION` | — | — | — |
| `strike_07_venezuela_caracas` | 1 | `0.2` | `DEADLINE_NO_EXECUTION` | — | EW_NET | STAND_DOWN_CHAIN |
| `false_01_hormuz_ultimatum_mar23` | 0 | `0.1` | `DEADLINE_NO_EXECUTION` | — | — | — |
| `false_02_kharg_deadline_apr06` | 0 | `0.23` | `DEADLINE_NO_EXECUTION` | — | — | — |
| `false_03_mideast_truce_apr21` | 0 | `0.43` | `DEADLINE_NO_EXECUTION` | 6 | EW_NET | STAND_DOWN_CHAIN |
| `false_04_gulf_cancelled_may18` | 0 | `0.2` | `DEADLINE_NO_EXECUTION` | — | EW_NET | — |
| `false_05_iran_mou_jun11` | 0 | `0.12` | `DEADLINE_NO_EXECUTION` | — | — | STAND_DOWN_CHAIN |
| `false_06_iran_pact_aug17` | 0 | `0.17` | `DEADLINE_NO_EXECUTION` | — | — | — |
| `false_07_midterms_nov03` | 0 | `0.19` | `DEADLINE_NO_EXECUTION` | — | — | — |
