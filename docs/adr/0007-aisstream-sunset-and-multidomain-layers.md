# ADR-0007: `stream.aisstream.io` Sunset (2026-12-31) & Multi-Domain Layer Strategy

## Status
Accepted (2026-12-27)

## Context
`stream.aisstream.io` permanently shuts down on **2026-12-31**. Relying on an `AISSTREAM_API_KEY` prompt for live vessel tracking creates dead onboarding and breaks continuous maritime monitoring. Meanwhile, Neton needs rich multi-domain context (regional seismicity, live weather/sea state, vector corridors, orbital satellite tracks, cyber advisories, and physical SAR detections) at **\$0 cost**.

## Decision
1. **Deprecate live `stream.aisstream.io` WebSocket reliance** in docs and UI status hints. Retain the generic open-archive CSV/Parquet importers in `collectors/ais.py` (`MarineCadastre` / `DMA` style dumps).
2. **Pivot live maritime visibility to zero-key resilient sources:**
   - **Open Waters AIS (`open_waters_ais`)**: WebSocket `/v0/stream` & `/v1/stream` replacement for `stream.aisstream.io`.
   - **Finland Digitraffic Marine (`meri.digitraffic.fi/api/ais/v1/locations`)**: real-time open GeoJSON AIS (~880+ vessels in the Baltic AOI) stored in Silver Parquet (`digitraffic_ais`).
   - **Copernicus Sentinel-1 GRD SAR (`stac.dataspace.copernicus.eu/v1`)**: physical ship detection baseline (`CA-CFAR`) over Gibraltar independent of vessel transponders (`sar_scenes` + `sar_detections`).
   - **Static maritime/strategic vectors (`infra_geometries`)**: submarine cables (`TeleGeography` + `OSM`), pipelines, power lines, anchorages, and military/restricted zones from tiled Overpass queries.
3. **Full 8-Domain, 53-Source Registry (`collectors/registry.py` + `0007_multidomain_network.sql`):**
   - Domain A (Maritime & Chokepoints), B (Aviation & EW/GNSS), C (Space, Orbits, SAR & Space Weather), D (Physical Earth, Weather, Fires, Hazards & Terrain), E (Critical Infrastructure, Energy, Cables, Cameras & RF), F (Geopolitics, Conflict, Sanctions & Crisis), G (Cyber, Internet Outages & BGP), and H (Corporate, Supply Chain & Macro — `EOD_DELAYED` read-only intelligence context).
   - Note: `0006_multidomain_vectors_and_orbits.sql` was already applied on `main` (`76714e4`), so the expanded registry/fusion schema is added in **`0007_multidomain_network.sql`** (preserving SHA-256 immutability of `0001`–`0006`).
   - Every source tracks `ring`, `domain`, `license_spdx`, `non_commercial_only`, `redistribution_allowed`, `expected_lag_sec`, `auth_env_vars`, `operational_status`, and `notes`.
