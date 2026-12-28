# Neton Historical 2026 Benchmark Backtest

- Generated: `2026-12-28T19:27:48.749479+00:00`
- Cases: `14` (`7` confirmed strikes, `7` postponed/cancelled deadlines)
- Checkpoints: `T-5d, T-4d, T-3d, T-2d, T-1d, T-12h, T-6h, T0`
- Ollama checkpoints: `T-1d, T-3d, T-6h, T0` (`qwen3.5:9b-q4_K_M`)

## Calibration Summary

| Engine | Mode | Samples | Brier (mat) | LogLoss (mat) | Brier (noise) | FPR >= 0.40 | FPR >= 0.60 |
|---|---|---:|---:|---:|---:|---:|---:|
| `deterministic_fallback` | `strict_production` | 112 | `0.3077` | `0.8368` | `0.298` | 0/7 (0.0%) | 0/7 (0.0%) |
| `deterministic_fallback` | `narrative_only_ablation` | 112 | `0.298` | `0.8167` | `0.298` | 1/7 (14.3%) | 0/7 (0.0%) |
| `ollama` | `strict_production` | 56 | `0.303` | `0.8227` | `0.3355` | 0/7 (0.0%) | 0/7 (0.0%) |
| `ollama` | `narrative_only_ablation` | 56 | `0.3295` | `0.8773` | `0.3355` | 7/7 (100.0%) | 7/7 (100.0%) |

## Per-Case Strike Lead Times (`narrative_only_ablation`)

| Strike Case | Det >=0.40 | Det >=0.60 | Det Max p | Ollama >=0.40 | Ollama >=0.60 | Ollama Max p |
|---|---|---|---:|---|---|---:|
| Cuba (Port of Havana) | T-6h | — | 0.51 | T0 | T0 | 0.62 |
| Iran (Military Facilities, Jul 25-26) | — | — | 0.32 | T-3d | T0 | 0.62 |
| Iran (CENTCOM Night 6, Jul 17) | — | — | 0.35 | T-3d | T-3d | 0.62 |
| Iran (Greater Tunb Island, Jul 15) | T-2d | T-2d | 0.62 | T-1d | T-1d | 0.78 |
| Iran (Op Epic Fury, Feb 28) | — | — | 0.30 | T-3d | T0 | 0.62 |
| Syria (Op Hawkeye Strike, Jan 10) | — | — | 0.29 | T-3d | T-3d | 0.62 |
| Venezuela (Op Absolute Resolve, Jan 3) | — | — | 0.36 | T-6h | T0 | 0.62 |

## Top 10 Discrepancies (`deterministic_fallback`, `narrative_only_ablation`)

| Case | Checkpoint | `p_mat` | Actual | Error Type | Verdict |
|---|---|---:|---:|---|---|
| Iran (Op Epic Fury, Feb 28) | T-2d | 0.10 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Venezuela (Op Absolute Resol | T-3d | 0.12 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Venezuela (Caracas) |
| Syria (Op Hawkeye Strike, Ja | T-1d | 0.12 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Syria |
| Syria (Op Hawkeye Strike, Ja | T-6h | 0.12 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Syria |
| Iran (CENTCOM Night 6, Jul 1 | T-2d | 0.12 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (Greater Tunb Island, J | T-4d | 0.12 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran (Greater Tunb Island) |
| Iran (Military Facilities, J | T-12h | 0.14 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (CENTCOM Night 6, Jul 1 | T-1d | 0.14 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (CENTCOM Night 6, Jul 1 | T-12h | 0.15 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (Greater Tunb Island, J | T-3d | 0.15 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran (Greater Tunb Island) |

## Unavailable Historical Physical Feeds

| Case | Data Source | Missing Physical Feeds | GDELT Events Cached |
|---|---|---|---:|
| Cuba (Port of Havana) | `local_postgres_and_gdelt` | ADS-B (pre-2026-12-27 21Z), AIS (pre-2026-12-27 21Z), GPSJam (pre-2026-12-27 21Z) | 2117 |
| Iran (Military Facilities, Jul | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 4747 |
| Iran (CENTCOM Night 6, Jul 17) | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 3517 |
| Iran (Greater Tunb Island, Jul | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 229 |
| Iran (Op Epic Fury, Feb 28) | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 4120 |
| Syria (Op Hawkeye Strike, Jan  | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 498 |
| Venezuela (Op Absolute Resolve | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 1630 |
| Iran / Hormuz (48h Ultimatum P | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 7579 |
| Iran / Kharg Island (Deadline  | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 685 |
| Middle East (2-Week Truce Exte | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 10369 |
| Persian Gulf / Iran (Offensive | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 2048 |
| Iran (Night 3 Called Off, MOU  | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 3194 |
| Iran (60-Day Pact Expired, Aug | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 2336 |
| US / Iran (Midterms Ruled Out, | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 2276 |
