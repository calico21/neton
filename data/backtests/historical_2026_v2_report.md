# Neton Historical 2026 Benchmark v2 — Dual-Axis & AND-Gates

- Generated: `2026-12-28T19:49:04.396569+00:00`
- Model: `qwen3.5:9b-q4_K_M` (`think=false`, `num_ctx=4096`, `keep_alive=0`)
- Baseline Reference: commit `05e9d12` (`historical_2026_comparison.json`)

## Before (`05e9d12`) vs. After (`v2` Dual-Axis)

| Version / Engine | Mode | N | Brier (mat) | LogLoss (mat) | Brier (noise) | FPR >=0.40 | FPR >=0.60 | Fallbacks | Inv IDs | Avg Lat (s) |
|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|
| v1 `deterministic` | `strict_production` | 112 | `0.3077` | `0.8368` | `0.298` | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 0.0 |
| v1 `deterministic` | `narrative_only_ablation` | 112 | `0.298` | `0.8167` | `0.298` | 1/7 (14.3%) | 0/7 (0.0%) | 0 | 0 | 0.0 |
| v1 `qwen3.5` | `strict_production` | 56 | `0.303` | `0.8227` | `0.3355` | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 9.43 |
| v1 `qwen3.5` | `narrative_only_ablation` | 56 | `0.3295` | `0.8773` | `0.3355` | 7/7 (100.0%) | 7/7 (100.0%) | 0 | 0 | 9.43 |
| v2 `deterministic` | `strict_production` | 112 | `0.4024` | `1.2514` | `0.359` | 0/7 (0.0%) | 0/7 (0.0%) | 0 | 0 | 0.0 |
| v2 `deterministic` | `narrative_only_ablation` | 112 | `0.3589` | `1.0705` | `0.3589` | 1/7 (14.3%) | 0/7 (0.0%) | 0 | 0 | 0.0 |
| v2 `qwen3.5` | `strict_production` | 56 | `0.4004` | `1.1745` | `0.3454` | 0/7 (0.0%) | 0/7 (0.0%) | 2 | 0 | 11.52 |
| v2 `qwen3.5` | `narrative_only_ablation` | 56 | `0.3592` | `0.9987` | `0.3454` | 0/7 (0.0%) | 0/7 (0.0%) | 2 | 0 | 11.52 |

## All 7 Postponed / Cancelled Deadlines (`v1` vs. `v2`, `qwen3.5` Ablation)

| Case | v1 Peak `p` | v2 Peak `p` | v2 Tag | v2 Peak Verdict |
|---|---:|---:|---|---|
| Iran / Hormuz (48h Ultimatum Postpon | 0.62 | 0.25 | `DEADLINE_NO_EXECUTION` | Rhetoric loud but kinetic action flat |
| Iran / Kharg Island (Deadline Pushed | 0.62 | 0.18 | `DEADLINE_NO_EXECUTION` | Rhetoric loud but kinetic action flat |
| Middle East (2-Week Truce Extended,  | 0.72 | 0.18 | `DEADLINE_NO_EXECUTION` | Rhetoric high but diplomatic counters block execution |
| Persian Gulf / Iran (Offensive Cance | 0.62 | 0.25 | `DEADLINE_NO_EXECUTION` | Rhetoric high but kinetic action flat |
| Iran (Night 3 Called Off, MOU Talks, | 0.78 | 0.25 | `DEADLINE_NO_EXECUTION` | Rhetoric high but no kinetic action |
| Iran (60-Day Pact Expired, Aug 17) | 0.62 | 0.18 | `DEADLINE_NO_EXECUTION` | Rhetoric loud but kinetic action flat |
| US / Iran (Midterms Ruled Out, Nov 3 | 0.62 | 0.18 | `DEADLINE_NO_EXECUTION` | Rhetoric loud but kinetic action flat |

## All 7 Confirmed Strikes (`v2`, `narrative_only_ablation`)

| Strike Case | Det >=0.40 / >=0.60 (max) | qwen3.5 v2 >=0.40 / >=0.60 (max) |
|---|---|---|
| Cuba (Port of Havana) | T-1d / — (0.47) | — / — (0.25) |
| Iran (Military Facilities, Jul 25-26) | — / — (0.18) | — / — (0.18) |
| Iran (CENTCOM Night 6, Jul 17) | — / — (0.32) | — / — (0.18) |
| Iran (Greater Tunb Island, Jul 15) | T-2d / T-2d (0.61) | — / — (0.18) |
| Iran (Op Epic Fury, Feb 28) | — / — (0.18) | — / — (0.22) |
| Syria (Op Hawkeye Strike, Jan 10) | — / — (0.21) | — / — (0.18) |
| Venezuela (Op Absolute Resolve, Jan 3) | — / — (0.24) | — / — (0.22) |

## Honest Historical Feed Coverage Log

| Signal Feed | 2026 Historical Status | Live Forward Status |
|---|---|---|
| GDELT 2.0 Events (14d baseline) | `AVAILABLE` (879/879 slices, 44,345 events) | `LIVE` |
| EASA CZIB (MUFH) | `AVAILABLE` (Case #1 post-2026-12-28 14:54Z) | `LIVE` |
| FAA KICZ Restrictions | `MISSING_HISTORICAL` (snapshot only) | `LIVE` (`fetch_faa_kicz_advisories`) |
| `adsb.lol` Tanker/ISR & Civil | `AVAILABLE_HEAVY_3GB_DAY` (skipped bulk download) | `LIVE` |
| Maritime `AIS` Evasive / OFAC | `MISSING_HISTORICAL` (Case #1 post-Dec 27) | `LIVE` |
| `GPSJam` Clean (`Kp < 5.0`) | `MISSING_HISTORICAL` (Case #1 post-Dec 27) | `LIVE` |
| Polymarket Odds History | `NO_HISTORY_AT_TC` (slugs found, v2 history empty) | `LIVE` |
| Copernicus CDSE `Sentinel-1 GRD` | `AVAILABLE_METADATA` (STAC, Case #1: 5 scenes) | `LIVE` |
