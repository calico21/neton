# Neton v7 — Orbital World Model & Live Vercel Globe Architecture

**Branch:** `v7-orbital-globe` (isolated worktree `/home/alexr/Neton_v7`, forked from `b0f670f`)  
**Product Alignment:** Neton is a **bitemporal `(T_v, T_k)` orbital & multi-source intelligence network**, NOT a trading bot. Trading (`v6.1` / `v6.2`) is demoted to a single read-only secondary tab (`Market Shadow`).

---

## 1. System Topology (Cloud-First, Zero-Laptop Vercel Architecture)

```text
+---------------------------+     6h / manual     +-------------------------------+
| GitHub Actions (uv/py3.12)| ------------------> | Cloudflare R2 (S3-compatible) |
|  neton-v7-orbital.yml     |   atomic swap       |  manifest.json (SHA-256)      |
|  - CelesTrak TLEs         |   manifest.json     |  tles.json, passes.json       |
|  - STAC/CDSE ROI chips    |   last              |  rois.json, chip_manifest.json|
|  - Physical detectors     |                     |  chips/<roi>/*.webp, *.json   |
|  - Pre-overpass surprise  |                     |  surprise_events.json         |
|  - Leontief graph         |                     |  graph_causal.json            |
|  - Market Shadow snapshot |                     |  live_layers.json             |
+---------------------------+                     |  sensor_health.json           |
            ^                                     |  market_shadow.json           |
            | optional WSL2 RTX 4060              +-------------------------------+
+---------------------------+                                 |
| run_local_gpu_batch.py    |                                 | CDN HTTPS (CORS)
| /tmp/neton_gpu.lock       |                                 v
| qwen3.5:9b-q4_K_M         |                     +-------------------------------+
| keep_alive=0, think=false |                     | Vercel (`web_v7/` Next.js 15) |
| verbatim quote grounding  |                     |  - /api/live/* Edge proxies   |
+---------------------------+                     |    (SSRF allowlist + cache)   |
                                                  |  - CesiumJS + satellite.js    |
                                                  |    (60 fps browser SGP4)      |
                                                  |  - Sigma.js Causal Graph      |
                                                  |    + client-side What-If      |
                                                  +-------------------------------+
```

Local dev/CI without R2 credentials uses `LocalSnapshotAdapter` writing atomically to `web_v7/public/data_snapshot/`.

---

## 2. Locked Bitemporal & Physical Honesty Invariants

1. **Dual-Time `(T_v, T_k)`:** Every chip, physical feature, prediction, and citation persists `acquired_at_utc` (`T_v`) separately from `published_at_utc` / `ingested_at_utc` (`T_k`). Pre-overpass predictions at pass `t_k` strictly consume only records with `T_k <= t_k`.
2. **Geometry Matching:** SAR pairs require identical `relative_orbit` and `pass_direction` (`ASC` never mixed with `DESC`). Optical/thermal diffs enforce seasonal alignment (±30 DOY where baseline history permits) and same-sensor pairing.
3. **Cloud Honesty:** When `cloud_fraction > 0.40`, chips set `optical_occluded = true` with explicit `fallback_reason` and NEVER silently interpolate occluded pixels. Fallback routes to `Sentinel-1 SAR`, `Sentinel-5P TROPOMI`, `VIIRS/FIRMS`, and `Open-Meteo`.
4. **Physical Scale Honesty (Zero Toy Detectors):**
   - `Sentinel-1` (10 m C-band SAR): metallic vessel CFAR + AIS cross-match (`dark_ship`), coherent structural/port `Δσ⁰`.
   - `Sentinel-2` (10–20 m MSI/SWIR): NDWI water extent, SWIR heat anomaly (`B11/B12`), macro earthworks/fab construction footprints (`> 400 m²`), floating-roof tank shadow fill proxy ONLY on `has_large_tanks = true` ROIs (~40–90 m tanks).
   - `Landsat 8/9` (30 m OLI/TIRS): thermal radiance baseline anomalies & long seasonal baseline.
   - `Sentinel-5P` (multi-km TROPOMI): `NO2`/`SO2`/`CO`/`CH4` utilization plumes.
   - `VIIRS`/`FIRMS` (375 m): sub-daily gas flaring drops/spikes and thermal fire clusters.
   - No car/truck/parking-lot counting detectors on 10–30 m pixels.
5. **Strict ROI Clipping:** Never download full 0.5–1 GB Sentinel tiles. Only clipped chips (`<= 25 km` bbox, compact WebP/PNG overlays + GeoJSON + SHA-256 provenance).

---

## 3. Shared JSON Contracts (`pipeline/v7_orbital/contracts.py` ↔ `web_v7/lib/types.ts`)

| Artifact | Purpose | Cadence |
| --- | --- | --- |
| `manifest.json` | Atomic index with SHA-256 digests, byte sizes, counts, freshness | Every run (swapped last) |
| `rois.json` | 35 curated ROIs with H3 (`r3`, `r5`, `r7`), bboxes, Leontief node links | Static / versioned |
| `tles.json` | Active EO TLEs (`line1`/`line2`) for 60fps browser `satellite.js` + track previews | 6 h (or live proxy) |
| `passes.json` | Next-72h ROI overpass schedule + Open-Meteo cloud % & modality advice | 6 h |
| `chip_manifest.json` | Matched historical & latest chip pairs, `T_v`/`T_k`, `cloud_fraction`, overlay paths | 6 h (daily new passes) |
| `detections/<roi_id>.json` | Physical features, z-scores, GeoJSON overlays, SHA-256 locators | On new chip |
| `surprise_events.json` | Pre-overpass forecasts, ACI bands, `ν` residuals, `CORROBORATES`/`CONTRADICTS`, `H_contradict`, `HypothesisDossier`, honest scorecards | On new chip |
| `graph_causal.json` | `leontief_v6_frozen.json` (184 nodes, 585 edges) extended w/ 35 ROIs & satellites, `ρ(γ W_eff) <= 0.90` | Versioned / 6 h |
| `live_layers.json` | Snapshot fallback for PortWatch, AIS, ADS-B, FIRMS, GDELT, IODA, NGA ASAM | 6 h (live proxy faster) |
| `sensor_health.json` | Per-feed status, age, HTTP code, cloud fallbacks, `grounding_rejection_rate`, `ΔRMSE` | Every run |
| `market_shadow.json` | Read-only passive context comparing `v6.1` / `v6.2` & Engine D ACI | Daily / passive |

---

## 4. Orbital Surprise & Causal Propagation Math

For ROI $s$ at satellite pass $t_{k+1}$:

1. **Pre-overpass forecast** using only $T_k \le t_k$ covariates: $\hat{y}_{s, t_{k+1} \mid t_k}$ with causal Adaptive Conformal Inference (ACI) interval width $w^{\text{ACI}}_{s, t_{k+1}}$ at nominal 0.80 coverage.
2. **Orbital Surprise residual**:
   $$\nu_{s, t_{k+1}} = y^{\text{sat}}_{s, t_{k+1}} - \hat{y}_{s, t_{k+1} \mid t_k}, \qquad \text{Surprise}_{s, t_{k+1}} = \frac{\|\nu_{s, t_{k+1}}\|_W}{\max(w^{\text{ACI}}_{s, t_{k+1}}, \epsilon)}$$
3. **Contradiction Entropy**: $H_{\text{contradict}} = -\sum_c p_c \log_2 p_c$ over normalized supporting vs. contradicting evidence clusters (deduplicated via anti-echo MinHash/token-Jaccard clustering).
4. **Damped Leontief What-If** (browser-side copy-on-write, zero server mutation):
   $$\Delta x = (I - \gamma W_{\text{eff}})^{-1} s_0, \qquad \rho(\gamma W_{\text{eff}}) \le 0.90$$

---

## 5. Security & Secret Hygiene

- Zero secrets in `NEXT_PUBLIC_*`, client JS bundles, git commits, or stdout logs.
- Only `NEXT_PUBLIC_DATA_BASE_URL` is public on Vercel.
- All `/api/live/*` routes enforce a strict host/path SSRF allowlist and never accept arbitrary URLs.
- Excluded blocked origins: `EIA v2`, `GIE AGSI+`, `GFW SAR v3`, `msi.nga.mil` (Esri mirror used for NGA ASAM).
