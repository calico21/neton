# Neton v7 — 5-Minute Cloud Deployment Guide (GitHub Actions + Cloudflare R2 + Vercel)

Neton v7 runs **24/7 in the cloud** with **zero dependency on your local PC (`127.0.0.1`)**:
- **Vercel (`web_v7/`)** serves the 3D CesiumJS globe, client-side 60fps SGP4 orbital propagation, Sigma.js causal graph + What-If simulator, and lightweight Edge/Node `/api/live/*` proxies.
- **GitHub Actions (`.github/workflows/neton-v7-orbital.yml`)** runs every 6 hours to fetch TLEs, update live layers, clip new satellite ROI chips, recompute physical detectors + pre-overpass surprise + `manifest.json`, and upload atomically to **Cloudflare R2**.
- **Cloudflare R2** (10 GB free tier, zero egress fees) hosts the versioned JSON bundle and compressed WebP/PNG overlays.

---

## Step 1 — Rotate Previously Exposed Keys (Security First)

Before deploying to any cloud service, rotate the 4 keys in your local `.env` if they were ever shared or committed anywhere:
1. `CDSE_CLIENT_ID` / `CDSE_CLIENT_SECRET` (Copernicus Data Space Ecosystem dashboard)
2. `FIRMS_MAP_KEY` (NASA FIRMS API key page)
3. `NASA_API_KEY` (api.nasa.gov)

> **Never paste secrets into `NEXT_PUBLIC_*` variables or commit `.env` files.**

---

## Step 2 — Create Free Cloudflare R2 Bucket + CORS Rule

1. In Cloudflare Dashboard → **R2 Object Storage** → Create bucket: `neton-v7-orbital` (location: Auto).
2. Enable **Public Access** (either R2 `r2.dev` subdomain or custom subdomain like `data.your-domain.com`). Note the public URL — this becomes `NEXT_PUBLIC_DATA_BASE_URL`.
3. Under **Settings → CORS Policy**, add (replace with your real Vercel domain):
   ```json
   [
     {
       "AllowedOrigins": ["https://*.vercel.app", "http://localhost:3000"],
       "AllowedMethods": ["GET", "HEAD"],
       "AllowedHeaders": ["*"],
       "ExposeHeaders": ["ETag", "Content-Length"],
       "MaxAgeSeconds": 3600
     }
   ]
   ```
4. Under **R2 → Manage R2 API Tokens**, create an **Object Read & Write** token scoped strictly to `neton-v7-orbital`. Save the S3 endpoint URL, Access Key ID, and Secret Access Key.

---

## Step 3 — Configure GitHub Actions Secrets

In your GitHub repo → **Settings → Secrets and variables → Actions**, add:

| Secret Name | Required? | Purpose |
| --- | --- | --- |
| `R2_ENDPOINT` | Yes (for R2 upload) | `https://<account_id>.r2.cloudflarestorage.com` |
| `R2_BUCKET` | Yes (for R2 upload) | `neton-v7-orbital` |
| `R2_ACCESS_KEY_ID` | Yes (for R2 upload) | R2 API token access key |
| `R2_SECRET_ACCESS_KEY` | Yes (for R2 upload) | R2 API token secret key |
| `CDSE_CLIENT_ID` | Optional | Sentinel-1 SAR / Sentinel-5P TROPOMI via CDSE |
| `CDSE_CLIENT_SECRET` | Optional | Sentinel-1 SAR / Sentinel-5P TROPOMI via CDSE |
| `FIRMS_MAP_KEY` | Optional | Live VIIRS/FIRMS thermal hotspot feed |

> **Free-tier quota note:** Public GitHub repositories receive unlimited free Actions minutes. Private repositories include **2,000 free minutes/month** — running `neton-v7-orbital.yml` every 6 hours (~4×/day × ~2 min = ~240 min/month) fits comfortably inside the free tier.

---

## Step 4 — Import `web_v7/` Into Vercel

1. Vercel Dashboard → **Add New Project** → select your repository (branch `v7-orbital-globe` or merged branch).
2. Set **Root Directory** to `web_v7`.
3. Framework Preset: **Next.js** (auto-detected).
4. Add Environment Variables:

| Variable | Scope | Value |
| --- | --- | --- |
| `NEXT_PUBLIC_DATA_BASE_URL` | **Public** (ONLY public var!) | `https://pub-xxxx.r2.dev` (or your R2 custom domain) |
| `FIRMS_MAP_KEY` | Server-only (Optional) | Your rotated NASA FIRMS key |
| `CDSE_CLIENT_ID` | Server-only (Optional) | Optional server-side CDSE check |
| `CDSE_CLIENT_SECRET` | Server-only (Optional) | Optional server-side CDSE check |

5. Deploy! `next build` automatically copies Cesium static workers/assets into `public/cesium/`.

---

## Step 5 — Smoke-Test Live URLs

Once deployed, verify:
- `/` — 3D CesiumJS globe loads with live 60fps satellites, orbits, H3 ROIs, and zero console errors.
- `/api/live/manifest` — returns `200 OK` with bundle SHA-256 summary and backend metadata.
- `/api/live/tles` — returns `200 OK` with active EO satellite TLEs (`s-maxage=21600`).
- `/api/live/clouds` — returns `200 OK` with Open-Meteo cloud cover for the 35 ROIs.
- `/api/live/layers` — returns `200 OK` with per-layer `{status, fetched_at_utc, age_s, items}`.
- SSRF check: `/api/live/manifest?url=http://169.254.169.254` must ignore/reject arbitrary URLs (`400` or allowlisted host only).

---

## Optional Local GPU Enrichment (WSL2 RTX 4060)

When your workstation is powered on, run:
```bash
.venv/bin/python -m scripts.v7_orbital.run_local_gpu_batch --use-ollama --upload-r2
```
This acquires `/tmp/neton_gpu.lock`, runs `qwen3.5:9b-q4_K_M` (`keep_alive=0`, `think=false`, `num_ctx=4096`, zero tool-calling) with strict verbatim quote grounding, upgrades dossiers from `DETERMINISTIC_TEMPLATE` → `LLM_VERIFIED`, and pushes updated `surprise_events.json` + `manifest.json` to R2.

---

## Update Cadence Honesty Matrix

| Layer | Refresh Cadence | Source |
| --- | --- | --- |
| 3D satellite positions, orbits, nadir tracks | **Every frame (60 fps)** | Browser `satellite.js` from cached CelesTrak TLEs |
| TLE orbital elements | **Every 6–12 h** | CelesTrak GP (`resource`, `weather`) |
| Cloud forecasts / overpass modality advice | **Hourly / 6 h** | Open-Meteo Forecast API |
| Live AIS / ADS-B / GDELT / FIRMS | **Minutes–hours** | `/api/live/layers` (cached w/ R2 fallback) |
| PortWatch chokepoints | **Daily (Tuesday-lagged)** | IMF PortWatch ArcGIS FeatureServer |
| Satellite imagery chips (`S2`/`Landsat`/`S1`/`S5P`) | **Days (orbital revisit)** | Earth Search STAC / CDSE ROI clippers |
| Market Shadow tab (`v6.1`/`v6.2`) | **Daily / passive read-only** | Frozen historical + prospective summary JSON |
