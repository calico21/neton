# Neton System Audit Report

- Generated UTC: `2026-12-28T20:07:56.824444+00:00`
- Default Verdict Model: `qwen3.5:9b-q4_K_M` (`think=false`, `num_ctx=4096`, `keep_alive=0`)

## Live Connector Health & Baseline Depth

| Connector | Physical Family | Status | Rows | Baseline (days) | Latest UTC |
|---|---|---|---:|---:|---|
| `adsb_states` | AIR_TANKER_ISR / CIVIL_AIR_AVOIDANCE | `WARMUP` | 14300 | 0.95 | 2026-12-28T20:05:53.502000+00:00 |
| `ais_positions` | MARITIME_EVASIVE | `WARMUP` | 15077 | 0.23 | 2026-12-28T20:06:48.698362+00:00 |
| `digitraffic_ais` | MARITIME_EVASIVE | `WARMUP` | 154245 | 2.43 | 2026-12-28T20:05:28.616000+00:00 |
| `gpsjam_h3` | EW_GNSS_CLEAN | `WARMUP` | 2023 | 1.00 | 2026-12-27T00:00:00+00:00 |
| `cyber_outages` | INFRA_OUTAGE | `WARMUP` | 364 | 0.95 | 2026-12-28T19:57:34.429020+00:00 |
| `macro_vintages` | PREDICTION_MARKET | `WARMUP` | 1054 | 1.17 | 2026-12-28T19:58:00+00:00 |
| `space_weather` | SOLAR_GATE | `LIVE` | 186 | 8.62 | 2026-12-28T15:00:00+00:00 |
| `faa_kicz` | AIRSPACE_ADVISORY | `LIVE` | 4 | 0.00 | 2026-12-28T19:35:35.860347+00:00 |
| `cdse_sentinel1` | SAR_OPTICAL | `CDSE_AUTH_MISSING` | 0 | 0.00 | — |

## Live Forward Backtest Metrics

| Horizon | Resolved | Brier (mat) | LogLoss (mat) | Lead Bonus | False Alarms |
|---|---:|---:|---:|---:|---:|
| `72h` | 14 | `0.2619` | `0.8316` | `0.6935` | 0 |
| `6h` | 17 | `0.1557` | `0.4961` | `0.875` | 1 |
| `24h` | 14 | `0.2619` | `0.8316` | `0.6935` | 0 |

## Per-Family Attribution (Resolved 72h)

| Physical Family | Appearances | True Positives | False Alarms | Earliest Lead (h) |
|---|---:|---:|---:|---:|
| `AIRSPACE_ADVISORY` | 4 | 4 | 0 | 4.0 |
| `AIR_TANKER_ISR` | 6 | 6 | 0 | 4.0 |
| `EW_GNSS_CLEAN` | 7 | 7 | 0 | 20.0 |
| `MARITIME_EVASIVE` | 2 | 2 | 0 | 20.0 |

## Remaining Blind Spots & Highest-Impact Bottlenecks

- `adsb_states` baseline is `0.95d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- `ais_positions` baseline is `0.23d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- `digitraffic_ais` baseline is `2.43d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- `gpsjam_h3` baseline is `1.0d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- `cyber_outages` baseline is `0.95d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- `macro_vintages` baseline is `1.17d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- CDSE Sentinel-1 OAuth (`CDSE_CLIENT_ID` / `CDSE_CLIENT_SECRET`) missing — public STAC metadata works; automated SAR change detection is gated.
- Historical 2026 benchmark dates lack free pre-Dec-2026 archives for ADS-B (3 GB/day), AIS, GPSJam, FAA KICZ, and Polymarket v2 history (`MISSING_HISTORICAL`).
- `qwen3.5:9b-q4_K_M` with `think: true` exceeded the 7-minute budget on the 8-pair mini-ablation (`>90s/call` under reasoning tokens); `think: false` remains default.
