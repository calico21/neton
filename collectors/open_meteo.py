"""Open-Meteo zero-key Forecast, Marine & Air-Quality grid collector -> Bronze + Silver Parquet."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    ensure_aoi_tx,
    ensure_source_tx,
    upsert_artifact_tx,
    write_bronze_first,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.spatial import compute_h3_cells

OPEN_METEO_SOURCE_ID = "open_meteo"
FORECAST_URL = "https://api.open-meteo.com/v1/forecast"
MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"
AIR_QUALITY_URL = "https://air-quality-api.open-meteo.com/v1/air-quality"


@dataclass(frozen=True, slots=True)
class WeatherIngestStats:
    artifact_id: str
    partition_relpath: str
    grid_points: int
    deduplicated: bool


def _build_grid(bbox: tuple[float, float, float, float], nx: int = 5, ny: int = 4) -> list[tuple[float, float]]:
    min_lon, min_lat, max_lon, max_lat = bbox
    pts: list[tuple[float, float]] = []
    for iy in range(ny):
        lat = min_lat + (max_lat - min_lat) * ((iy + 0.5) / ny)
        for ix in range(nx):
            lon = min_lon + (max_lon - min_lon) * ((ix + 0.5) / nx)
            pts.append((round(lat, 4), round(lon, 4)))
    return pts


def _as_list(doc: Any) -> list[dict[str, Any]]:
    if isinstance(doc, list):
        return [d for d in doc if isinstance(d, dict)]
    if isinstance(doc, dict):
        return [doc]
    return []


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def ingest_open_meteo_bundle(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> WeatherIngestStats:
    """Persist bundled Forecast/Marine/AQ JSON to Bronze and write `weather_grid` Silver Parquet."""
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, b_dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=OPEN_METEO_SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="live",
    )

    bundle = json.loads(raw_bytes.decode("utf-8"))
    fc_list = _as_list(bundle.get("forecast"))
    mar_list = _as_list(bundle.get("marine"))
    aq_list = _as_list(bundle.get("air_quality"))

    rows: list[dict[str, Any]] = []
    for idx, fc in enumerate(fc_list):
        lat = _opt_float(fc.get("latitude"))
        lon = _opt_float(fc.get("longitude"))
        if lat is None or lon is None:
            continue
        cur_fc = fc.get("current") or {}
        cur_mar = (mar_list[idx].get("current") or {}) if idx < len(mar_list) else {}
        cur_aq = (aq_list[idx].get("current") or {}) if idx < len(aq_list) else {}
        raw_t = str(cur_fc.get("time") or "").strip()
        try:
            ev_time = (
                datetime.fromisoformat(raw_t.replace("Z", "+00:00")).replace(tzinfo=UTC)
                if raw_t
                else fetched_at.astimezone(UTC)
            )
        except ValueError:
            ev_time = fetched_at.astimezone(UTC)
        cells = compute_h3_cells(lat, lon)
        rows.append(
            {
                "grid_id": f"{aoi.aoi_id}:{idx}",
                "event_time": ev_time,
                "ingested_at": effective_ingested,
                "lat": lat,
                "lon": lon,
                "wind_speed_10m_ms": _opt_float(cur_fc.get("wind_speed_10m")),
                "wind_direction_10m_deg": _opt_float(cur_fc.get("wind_direction_10m")),
                "wind_gusts_10m_ms": _opt_float(cur_fc.get("wind_gusts_10m")),
                "surface_pressure_hpa": _opt_float(cur_fc.get("surface_pressure")),
                "visibility_m": _opt_float(cur_fc.get("visibility")),
                "precipitation_mm": _opt_float(cur_fc.get("precipitation")),
                "wave_height_m": _opt_float(cur_mar.get("wave_height")),
                "wave_direction_deg": _opt_float(cur_mar.get("wave_direction")),
                "wave_period_s": _opt_float(cur_mar.get("wave_period")),
                "sea_surface_temp_c": _opt_float(cur_mar.get("sea_surface_temperature")),
                "pm2_5": _opt_float(cur_aq.get("pm2_5")),
                "no2": _opt_float(cur_aq.get("nitrogen_dioxide")),
                "so2": _opt_float(cur_aq.get("sulphur_dioxide")),
                "h3_r3": cells.h3_r3,
                "h3_r4": cells.h3_r4,
                "h3_r5": cells.h3_r5,
                "h3_r6": cells.h3_r6,
                "h3_r7": cells.h3_r7,
                "source_id": OPEN_METEO_SOURCE_ID,
                "artifact_id": ref.artifact_id,
            }
        )

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=OPEN_METEO_SOURCE_ID,
            display_name="Open-Meteo Forecast, Marine & Air Quality",
            domain="weather_grid",
            license_tier="free_public",
            base_url=FORECAST_URL,
            rate_limit_rpm=20,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=effective_ingested)
        sw = silver.write_and_register(
            conn,
            dataset="weather_grid",
            source_id=OPEN_METEO_SOURCE_ID,
            artifact_id=ref.artifact_id,
            aoi_id=aoi.aoi_id,
            rows=rows,
            ingested_at=effective_ingested,
        )

    return WeatherIngestStats(
        artifact_id=ref.artifact_id,
        partition_relpath=sw.relpath,
        grid_points=len(rows),
        deduplicated=b_dedup or sw.deduplicated,
    )


def fetch_and_ingest_open_meteo(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    client: SafeHttpClient | None = None,
) -> WeatherIngestStats:
    pts = _build_grid(aoi.bbox, nx=5, ny=4)
    lats = ",".join(f"{p[0]:.4f}" for p in pts)
    lons = ",".join(f"{p[1]:.4f}" for p in pts)
    own = client is None
    http = client or SafeHttpClient(rate_per_sec=1.0, burst=2.0, timeout_s=20.0)
    try:
        fetched_at = datetime.now(UTC)
        r_fc = http.request(
            "GET",
            FORECAST_URL,
            params={
                "latitude": lats,
                "longitude": lons,
                "wind_speed_unit": "ms",
                "current": "wind_speed_10m,wind_direction_10m,wind_gusts_10m,surface_pressure,precipitation,visibility",
            },
        )
        r_mar = http.request(
            "GET",
            MARINE_URL,
            params={
                "latitude": lats,
                "longitude": lons,
                "current": "wave_height,wave_direction,wave_period,sea_surface_temperature",
            },
        )
        r_aq = http.request(
            "GET",
            AIR_QUALITY_URL,
            params={
                "latitude": lats,
                "longitude": lons,
                "current": "pm2_5,nitrogen_dioxide,sulphur_dioxide",
            },
        )
    finally:
        if own:
            http.close()

    bundle_bytes = json.dumps(
        {
            "forecast": json.loads(r_fc.content.decode("utf-8")),
            "marine": json.loads(r_mar.content.decode("utf-8")),
            "air_quality": json.loads(r_aq.content.decode("utf-8")),
        },
        separators=(",", ":"),
    ).encode("utf-8")

    return ingest_open_meteo_bundle(
        raw_bytes=bundle_bytes,
        uri=FORECAST_URL,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=conn,
    )
