# ADR-0007: `stream.aisstream.io` Sunset (2026-12-31) & Multi-Domain Layer Strategy

## Status
Accepted (2026-12-27)

## Context
`stream.aisstream.io` permanently shuts down on **2026-12-31**. Relying on an `AISSTREAM_API_KEY` prompt for live vessel tracking creates dead onboarding and breaks continuous maritime monitoring. Meanwhile, Neton needs rich multi-domain context (regional seismicity, live weather/sea state, vector corridors, orbital satellite tracks, cyber advisories, and physical SAR detections) at **\$0 cost**.

## Decision
1. **Deprecate live `stream.aisstream.io` WebSocket reliance** in docs and UI status hints. Retain the generic open-archive CSV importer in `collectors/ais.py` (`MarineCadastre` / `DMA` style dumps).
2. **Pivot live maritime visibility to zero-key resilient sources:**
   - **Finland Digitraffic Marine (`meri.digitraffic.fi/api/ais/v1/locations`)**: real-time open GeoJSON AIS (~880+ vessels in the Baltic AOI) stored in Silver Parquet (`digitraffic_ais`).
   - **Copernicus Sentinel-1 GRD SAR (`stac.dataspace.copernicus.eu/v1`)**: physical ship detection baseline (`CA-CFAR`) over Gibraltar independent of vessel transponders (`sar_scenes` + `sar_detections`).
   - **Static maritime/strategic vectors (`infra_geometries`)**: submarine cables (`TeleGeography` + `OSM`), pipelines, power lines, anchorages, and military/restricted zones from tiled Overpass queries.
3. **Add zero-key context layers:** `IGN Spain` regional seismicity RSS, `Open-Meteo` Forecast/Marine/Air-Quality grid (`weather_grid`), `CelesTrak` TLE/GP orbital elements (`satellite_tles` propagated via `sgp4`), and `CISA KEV` + `IODA` cyber/outage feeds (`cyber_advisories` + `events`).
