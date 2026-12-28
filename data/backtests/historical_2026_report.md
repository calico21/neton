# Neton Historical 2026 Benchmark Backtest

- Generated: `2026-12-28T18:56:25.671050+00:00`
- Cases: `14` (`7` confirmed strikes, `7` postponed/cancelled deadlines)
- Checkpoints: `T-5d, T-4d, T-3d, T-2d, T-1d, T-12h, T-6h, T0`
- Ollama checkpoints: `T-1d, T-3d, T-6h, T0` (`qwen2.5-coder:7b`)

## Calibration Summary

| Engine | Mode | Samples | Brier (mat) | LogLoss (mat) | Brier (noise) | FPR >= 0.40 | FPR >= 0.60 |
|---|---|---:|---:|---:|---:|---:|---:|
| `deterministic_fallback` | `strict_production` | 112 | `0.2964` | `0.8081` | `0.259` | 0/7 (0.0%) | 0/7 (0.0%) |
| `deterministic_fallback` | `narrative_only_ablation` | 112 | `0.259` | `0.7304` | `0.259` | 6/7 (85.7%) | 1/7 (14.3%) |
| `ollama` | `strict_production` | 56 | `0.3322` | `0.9042` | `0.3322` | 0/7 (0.0%) | 0/7 (0.0%) |
| `ollama` | `narrative_only_ablation` | 56 | `0.3322` | `0.9042` | `0.3322` | 0/7 (0.0%) | 0/7 (0.0%) |

## Per-Case Strike Lead Times (`narrative_only_ablation`)

| Strike Case | Det >=0.40 | Det >=0.60 | Det Max p | Ollama >=0.40 | Ollama >=0.60 | Ollama Max p |
|---|---|---|---:|---|---|---:|
| Cuba (Port of Havana) | T-5d | T-5d | 0.72 | — | — | 0.32 |
| Iran (Military Facilities, Jul 25-26) | T-5d | T-5d | 0.76 | — | — | 0.30 |
| Iran (CENTCOM Night 6, Jul 17) | T-5d | T-5d | 0.61 | — | — | 0.25 |
| Iran (Greater Tunb Island, Jul 15) | T-5d | T-5d | 0.71 | — | — | 0.25 |
| Iran (Op Epic Fury, Feb 28) | T-5d | T-5d | 0.63 | — | — | 0.30 |
| Syria (Op Hawkeye Strike, Jan 10) | T-5d | T-5d | 0.70 | — | — | 0.35 |
| Venezuela (Op Absolute Resolve, Jan 3) | T-5d | T-4d | 0.67 | — | — | 0.30 |

## Top 10 Discrepancies (`deterministic_fallback`, `narrative_only_ablation`)

| Case | Checkpoint | `p_mat` | Actual | Error Type | Verdict |
|---|---|---:|---:|---|---|
| Venezuela (Op Absolute Resol | T-3d | 0.12 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Venezuela (Caracas) |
| Syria (Op Hawkeye Strike, Ja | T-1d | 0.12 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Syria |
| Syria (Op Hawkeye Strike, Ja | T-6h | 0.12 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Syria |
| Iran (CENTCOM Night 6, Jul 1 | T-1d | 0.13 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (CENTCOM Night 6, Jul 1 | T-2d | 0.14 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (CENTCOM Night 6, Jul 1 | T-12h | 0.14 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (CENTCOM Night 6, Jul 1 | T-6h | 0.15 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (Military Facilities, J | T-12h | 0.15 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (Military Facilities, J | T-6h | 0.15 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |
| Iran (Military Facilities, J | T0 | 0.16 | 1 | `MISSED_EARLY` | Steady rhetoric without baseline breakout in Iran |

## Unavailable Historical Physical Feeds

| Case | Data Source | Missing Physical Feeds | GDELT Events Cached |
|---|---|---|---:|
| Cuba (Port of Havana) | `local_postgres_and_gdelt` | ADS-B (pre-2026-12-27 21Z), AIS (pre-2026-12-27 21Z), GPSJam (pre-2026-12-27 21Z) | 1838 |
| Iran (Military Facilities, Jul | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 2411 |
| Iran (CENTCOM Night 6, Jul 17) | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 2201 |
| Iran (Greater Tunb Island, Jul | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 157 |
| Iran (Op Epic Fury, Feb 28) | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 2856 |
| Syria (Op Hawkeye Strike, Jan  | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 297 |
| Venezuela (Op Absolute Resolve | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 1230 |
| Iran / Hormuz (48h Ultimatum P | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 3922 |
| Iran / Kharg Island (Deadline  | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 411 |
| Middle East (2-Week Truce Exte | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 5298 |
| Persian Gulf / Iran (Offensive | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 1145 |
| Iran (Night 3 Called Off, MOU  | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 1930 |
| Iran (60-Day Pact Expired, Aug | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 1301 |
| US / Iran (Midterms Ruled Out, | `gdelt_archive` | ADS-B, AIS, GPSJam, IODA/BGP, Sentinel-2, NOTAM/CZIB | 1378 |
