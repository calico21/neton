# ADR-0003: Sentinel-1 SAR Storage Discipline & Honest Physics Envelope

## Status
Accepted (2026-12-27)

## Context
Full `Sentinel-1` IW SLC archives are multi-gigabyte products per scene (~4–8 GB each); bulk-downloading raw orbits quickly exhausts workstation SSD space. Additionally, conflating Sentinel-1 resolution with commercial optical/SAR imagery causes invalid engineering claims.

## Decision
1. **AOI-clipped COG only:** Only scenes intersecting an active AOI in `configs/aois.yaml` (`sar_enabled: true`) may be downloaded/processed. Clips are capped per AOI (`max_sar_tile_mb: 256` default) and stored as Cloud-Optimized GeoTIFF (`COG`) tiles plus structured metadata in `sar_scenes` and `sar_detections`. Raw full-scene zips are deleted after verified clipping unless explicitly pinned for a validation experiment.
2. **Honest physical capabilities (`S-1C/1D`):**
   - Exact same-orbit repeat ~6 days (suitable for `InSAR`/`CCD`); combined ascending+descending ~2–3 days in European latitudes; hours of delivery latency (NOT live video).
   - `IW` physical resolution ~5×20 m (~10 m pixel spacing in `GRD`). Supported targets: vessels (`~25 m+`), port congestion, large aircraft indicators, slicks/spills, and coarse coherence-change (`CCD`).
   - Explicitly NOT supported from free Sentinel-1: tracking individual cars/trucks or sub-10 m structural detail.
3. **Optional commercial sample slot:** Static public open samples (`Umbra`/`Capella`/`ICEYE`) may be registered for offline benchmark validation only (no paid tasking).
