# Neton — Architecture & Data-Flow Status Map (Phase 6 Audit)

Measured live against `neton-geo-postgres` (`127.0.0.1:5434/neton_geo`) at commit `055e0e1` (`2026-12-28T15:47Z`).

## 1. Resource Footprint (Live Baseline)
| Component | Process / Container | Memory (RSS) | Disk |
| --- | --- | --- | --- |
| FastAPI (`api/app.py`) | PID `186906` (`make api-status`) | `~135 MB` (`138,692 KB`) | — |
| 4-Tier Scheduler (`pipeline/scheduler.py`) | PID `187703` (`make scheduler-status`) | `~213 MB` (`218,624 KB`) | — |
| PostgreSQL 16 (`neton-geo-postgres`) | Docker (`4 GiB` cap) | `~130 MiB` (`3.8%` CPU) | — |
| Bronze + Silver Lake (`data/`) | Zstd + Parquet | — | `19 MB` |
| Local Ollama (`127.0.0.1:11434`) | `qwen2.5-coder:7b` (`4.68 GB` Q4_K_M) | Loaded on demand (`keep_alive=0`) | RTX 4060 `8 GB` VRAM |

## 2. Canonical Registry Audit (`61` Sources)
- **Active with Bronze artifacts (`45 / 61`):**
  - **High-cadence live (`T0`–`T1`, updated within last 10m):** `gdelt_events` (`109` art), `ioda_ripestat` (`67`), `market_eod` (`44`), `cdse_sentinel2` (`18`), `osm_dense` (`18`), `adsb_lol` (`10`), `gleif` (`10`), `open_waters_ais` (`10`), `polymarket` (`9`), `digitraffic_ais` (`8`), `open_meteo` (`7`), `sec_edgar` (`7`), `opensky_adsb` (`6`), `imf_portwatch` (`4`), `nws_alerts` (`4`), `public_cams` (`4`), `rainviewer` (`4`), `usgs_eq` (`4`), `avio_adsb` (`2`), `celestrak_tle` (`2`), `elexon_bmrs` (`2`), `entsog` (`2`), `gdacs` (`2`), `gpsjam` (`2`), `ign_eq` (`2`), `kiwisdr` (`2`), `noaa_gfs` (`2`), `noaa_swpc` (`2`), `opensanctions` (`2`), `openzenith` (`2`), `ree` (`2`), `safecast` (`2`), `adsb_fi` (`1`).
  - **Lower-cadence / static / daily (`T2`–`T3`, `1–24h`):** `satnogs` (`2`), `cdse_sentinel1` (`2`), `ioda_outages` (`8`), `config_aois` (`4`), `cftc_cot` (`1`), `cisa_kev` (`1`), `deepstate` (`1`), `emodnet` (`1`), `nasa_eonet` (`1`), `osm_infra` (`1`), `telegeography` (`1`), `telegeography_cables` (`1`).
- **Zero artifacts (`16 / 61`):**
  - **Auth-gated (`skipped_auth`):** `abuse_ch`, `acled`, `barentswatch_ais`, `cloudflare_radar`, `entsoe`, `fred_alfred`, `gfw`, `gie_agsi_alsi`, `nasa_firms`, `openaq`, `reliefweb`.
  - **Live-checked empty / zero detections:** `cdse_sar` (`run=ok`, `0` new CFAR detections over window).
  - **Unconfirmed / Blocked / Maintenance / Sunset:** `gem_energy` (only enabled zero-key source with `0` artifacts), `airplanes_live` (`blocked`), `ucdp` (`maintenance`), `ais_stream` (`sunset`).

## 3. Table Row Counts (Pre-Phase 6)
| Table | Rows | Notes |
| --- | --- | --- |
| `artifacts` | `396` | Immutable Zstd SHA-256 blobs |
| `events` | `1,447` | `gdelt_events=1,286`, `gdacs=63`, `safecast=50`, `nasa_eonet=35`, `ign_eq=12`, `usgs_eq=1` |
| `event_clusters` / `event_links` | `1,005` / `705` | Only `same_incident_cluster` populated inside `event_links` |
| `feed_items` | `357` | `nws_alerts=126`, `gdacs=53`, `sec_edgar=49`, `cisa_kev=40`, `nasa_eonet=35`, `imf_portwatch=28`, `polymarket=4` |
| `entities` / `entity_identifiers` | `4,547` / `5,781` | Strategic sites, OSM infra, ports, tickers |
| `sanction_entries` | `20,618` | OFAC SDN full list |
| `corporate_edges` | `12` | SEC/GLEIF edges |
| `infra_geometries` | `4,345` | Cables, pipelines, power lines, zones, VATSPY FIRs |
| `fusion_alerts` | `115` | `ew_jamming_candidate=112`, `sanctioned_or_dark_vessel=2`, `h3_convergence=1` |
| `iw_state` / `iw_transitions` | `16` / `2` | 8 fixed theaters (`L0`–`L4`), all in `WARMUP_BASELINE` |
| `silver_partitions` / `collector_runs` | `56` / `96` | Parquet partitions & scheduler audit log |

## 4. Exact Pipeline Gaps Addressed in Phase 6
1. **Fixed-AOI Blind Spots:** `gdelt_events` dropped every row outside the `gib` bbox (`margin_deg=0.0`), and `iw_state` only evaluated 8 fixed theater bboxes. **Fix:** `global_kinetic_cap=200` on `gdelt_events` + planetary `pipeline/hotspots.py` grouping global `GDELT`, `GDACS`, `EONET`, `USGS`, `GPSJam` (`n_obs >= 10`), and `adsb_lol` `/v2/mil` by `H3 r4`/`r3` and auto-promoting dynamic hotspots outside the 8 theaters.
2. **Missing Civil ADS-B Rotating Baseline:** `adsb_lol` only polled `/v2/mil`, starving `fir_traffic_drop`. **Fix:** rotating polite `/v2/point/{lat}/{lon}/250` slices across the 8 theaters + top dynamic hotspots (`fetch_and_ingest_adsb_lol_point` already exists).
3. **Unlinked Raw Signals (No Conclusion Layer):** Pipeline stopped at `fusion_alerts` / `iw_state` without quote-verified structured claims or bitemporal conclusion objects linking news clusters, alerts, sanctions, corporate edges, infrastructure, and `market_eod`. **Fix:** `db/migrations/0009_hotspots_conclusions.sql`, `pipeline/extraction.py` (Ollama `qwen2.5-coder:7b` w/ GPU mutex & `keep_alive=0` + strict verbatim substring check + deterministic fallback), and `pipeline/conclusions.py` exposed via `GET /api/hotspots` and `GET /api/conclusions`.
