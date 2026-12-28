# Neton System Audit Report

- Generated UTC: `2026-12-28T22:43:31.085436+00:00`
- Default Verdict Model: `qwen3.5:9b-q4_K_M` (`think=false`, `num_ctx=4096`, `keep_alive=0`)

## Live Connector Health & Baseline Depth

| Connector | Physical Family | Status | Rows | Baseline (days) | Latest UTC |
|---|---|---|---:|---:|---|
| `adsb_states` | AIR | `WARMUP` | 16321 | 1.00 | 2026-12-28T21:14:10+00:00 |
| `easa_czib` | AIR | `LIVE` | 1 | 0.00 | 2026-12-28T14:54:13.289836+00:00 |
| `faa_kicz` | AIR | `LIVE` | 4 | 0.00 | 2026-12-28T19:35:35.860347+00:00 |
| `ais_positions` | MARITIME | `WARMUP` | 18077 | 0.28 | 2026-12-28T21:14:01.691461+00:00 |
| `digitraffic_ais` | MARITIME | `WARMUP` | 187395 | 2.48 | 2026-12-28T21:12:38.624000+00:00 |
| `ofac_sdn` | MARITIME | `LIVE` | 2 | 0.00 | 2026-12-27T21:38:36.175532+00:00 |
| `marad_msci` | MARITIME | `LIVE` | 0 | 0.00 | 2026-12-28T22:43:30.933438+00:00 |
| `gpsjam_h3` | EW_NET | `WARMUP` | 2023 | 1.00 | 2026-12-27T00:00:00+00:00 |
| `cyber_outages` | EW_NET | `WARMUP` | 463 | 1.06 | 2026-12-28T22:41:32.298699+00:00 |
| `ripestat_bgp` | EW_NET | `LIVE` | 0 | 0.00 | 2026-12-28T22:43:30.933438+00:00 |
| `ripe_atlas` | EW_NET | `LIVE` | 0 | 0.00 | 2026-12-28T22:43:30.933438+00:00 |
| `kiwisdr_band_activity` | EW_NET | `OPTIONAL_DISABLED` | 0 | 0.00 | — |
| `usgs_fdsn` | GEOPHYSICAL | `LIVE` | 0 | 0.00 | 2026-12-28T22:43:30.933438+00:00 |
| `cdse_sentinel1` | SAR_OPTICAL | `AUTH_MISSING` | 0 | 0.00 | — |
| `celestrak_gp` | ORBITAL | `LIVE` | 0 | 0.00 | 2026-12-28T22:43:30.933438+00:00 |
| `macro_vintages` | MARKETS_BEHAVIOR | `WARMUP` | 1463 | 1.21 | 2026-12-28T21:03:00+00:00 |
| `gdelt` | CONTEXT | `LIVE` | 5889 | 0.00 | 2026-12-28T21:14:12.855538+00:00 |
| `wikimedia_revisions` | CONTEXT | `LIVE` | 0 | 0.00 | 2026-12-28T22:43:30.933438+00:00 |
| `space_weather` | ENVIRONMENTAL_GATE | `LIVE` | 249 | 8.75 | 2026-12-28T18:00:00+00:00 |
| `metar_sigmet_wx` | ENVIRONMENTAL_GATE | `LIVE` | 0 | 0.00 | 2026-12-28T22:43:30.933438+00:00 |
| `nasa_firms` | ENERGY_THERMAL | `AUTH_MISSING` | 0 | 0.00 | — |
| `institutional_travel` | INSTITUTIONAL | `OPTIONAL_DISABLED` | 0 | 0.00 | — |
| `land_queue_cams` | LAND_LOGISTICS | `OPTIONAL_DISABLED` | 0 | 0.00 | — |

## Live Forward Backtest Metrics

| Horizon | Resolved | Brier (mat) | LogLoss (mat) | Lead Bonus | False Alarms |
|---|---:|---:|---:|---:|---:|
| `72h` | 21 | `0.3838` | `1.1397` | `0.2976` | 0 |
| `6h` | 27 | `0.137` | `0.415` | `0.3681` | 1 |
| `24h` | 24 | `0.3367` | `1.0077` | `0.2976` | 0 |

## Per-Family Attribution (Resolved 72h)

| Physical Family | Appearances | True Positives | False Alarms | Earliest Lead (h) |
|---|---:|---:|---:|---:|
| `AIR` | 11 | 11 | 0 | 4.0 |
| `EW_NET` | 8 | 8 | 0 | 24.0 |
| `MARITIME` | 1 | 1 | 0 | 20.0 |

## Remaining Blind Spots & Highest-Impact Bottlenecks

- `adsb_states` baseline is `1.0d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- `ais_positions` baseline is `0.28d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- `digitraffic_ais` baseline is `2.48d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- `gpsjam_h3` baseline is `1.0d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- `cyber_outages` baseline is `1.06d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- CDSE Sentinel-1 OAuth (`CDSE_CLIENT_ID` / `CDSE_CLIENT_SECRET`) missing — public STAC metadata works; automated SAR change detection is gated (optional).
- `macro_vintages` baseline is `1.21d` (`WARMUP`, target >= 7-14d); conservative warmup shrinkage is active.
- NASA FIRMS VIIRS (`FIRMS_MAP_KEY`) missing — thermal anomaly feed isolated under `ENERGY_THERMAL` (`AUTH_MISSING`).
- Historical 2026 benchmark dates lack free pre-Dec-2026 archives for ADS-B (3 GB/day), AIS, GPSJam, FAA KICZ, and Polymarket v2 history (`MISSING_HISTORICAL`).
- `qwen3.5:9b-q4_K_M` with `think: true` exceeded the 7-minute budget on the 8-pair mini-ablation (`>90s/call` under reasoning tokens); `think: false` remains default.
