"""Finland Digitraffic Marine live open AIS collector (zero-key GeoJSON -> Silver Parquet).

Replaces dead/sunsetting `stream.aisstream.io` WebSocket for live continuous vessel validation
(see docs/adr/0007-aisstream-sunset-and-multidomain-layers.md).
"""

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

DIGITRAFFIC_SOURCE_ID = "digitraffic_ais"
DIGITRAFFIC_LOCATIONS_URL = "https://meri.digitraffic.fi/api/ais/v1/locations"


@dataclass(frozen=True, slots=True)
class DigitrafficStats:
    artifact_id: str
    partition_relpath: str
    total_features: int
    valid_rows: int
    dropped_invalid: int
    deduplicated: bool


def ingest_digitraffic_geojson(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
    max_rows: int = 2000,
) -> DigitrafficStats:
    """Persist Digitraffic AIS GeoJSON to Bronze and write `digitraffic_ais` Silver Parquet."""
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, b_dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=DIGITRAFFIC_SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="live",
    )

    doc = json.loads(raw_bytes.decode("utf-8"))
    raw_feats = doc.get("features") if isinstance(doc, dict) else None
    features: list[Any] = raw_feats if isinstance(raw_feats, list) else []
    rows: list[dict[str, Any]] = []
    dropped = 0
    for feat in features[:max_rows]:
        if not isinstance(feat, dict):
            dropped += 1
            continue
        geom = feat.get("geometry") or {}
        props = feat.get("properties") or {}
        coords = geom.get("coordinates")
        mmsi_raw = props.get("mmsi", feat.get("mmsi"))
        if not isinstance(coords, list) or len(coords) < 2 or mmsi_raw is None:
            dropped += 1
            continue
        try:
            lon = float(coords[0])
            lat = float(coords[1])
            mmsi = str(int(mmsi_raw))
        except (TypeError, ValueError):
            dropped += 1
            continue
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            dropped += 1
            continue

        ts_ms = props.get("timestampExternal")
        ev_time = (
            datetime.fromtimestamp(float(ts_ms) / 1000.0, tz=UTC)
            if isinstance(ts_ms, (int, float))
            else fetched_at.astimezone(UTC)
        )
        hdg = props.get("heading")
        hdg_f = float(hdg) if isinstance(hdg, (int, float)) and 0 <= float(hdg) < 360 else None
        cells = compute_h3_cells(lat, lon)
        rows.append(
            {
                "mmsi": mmsi,
                "ship_name": None,
                "event_time": ev_time,
                "ingested_at": effective_ingested,
                "lat": lat,
                "lon": lon,
                "sog_kn": float(props["sog"]) if props.get("sog") is not None else None,
                "cog_deg": float(props["cog"]) if props.get("cog") is not None else None,
                "true_heading_deg": hdg_f,
                "nav_status": int(props["navStat"]) if props.get("navStat") is not None else None,
                "h3_r3": cells.h3_r3,
                "h3_r4": cells.h3_r4,
                "h3_r5": cells.h3_r5,
                "h3_r6": cells.h3_r6,
                "h3_r7": cells.h3_r7,
                "source_id": DIGITRAFFIC_SOURCE_ID,
                "artifact_id": ref.artifact_id,
            }
        )

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=DIGITRAFFIC_SOURCE_ID,
            display_name="Digitraffic Marine Live AIS (Finland)",
            domain="transponder",
            license_tier="free_public",
            base_url=DIGITRAFFIC_LOCATIONS_URL,
            rate_limit_rpm=10,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=effective_ingested)
        sw = silver.write_and_register(
            conn,
            dataset="digitraffic_ais",
            source_id=DIGITRAFFIC_SOURCE_ID,
            artifact_id=ref.artifact_id,
            aoi_id=aoi.aoi_id,
            rows=rows,
            ingested_at=effective_ingested,
        )

    return DigitrafficStats(
        artifact_id=ref.artifact_id,
        partition_relpath=sw.relpath,
        total_features=len(features),
        valid_rows=len(rows),
        dropped_invalid=dropped,
        deduplicated=b_dedup or sw.deduplicated,
    )


def fetch_and_ingest_digitraffic_ais(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    client: SafeHttpClient | None = None,
) -> DigitrafficStats:
    own = client is None
    http = client or SafeHttpClient(
        rate_per_sec=0.3, burst=1.0, timeout_s=25.0, max_bytes=16 * 1024 * 1024
    )
    try:
        fetched_at = datetime.now(UTC)
        resp = http.request(
            "GET",
            DIGITRAFFIC_LOCATIONS_URL,
            headers={"Digitraffic-User": "NetonGeoResearch/0.1"},
        )
    finally:
        if own:
            http.close()

    return ingest_digitraffic_geojson(
        raw_bytes=resp.content,
        uri=DIGITRAFFIC_LOCATIONS_URL,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=conn,
    )
