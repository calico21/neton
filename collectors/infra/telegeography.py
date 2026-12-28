"""TeleGeography Submarine Cable Map (cable-geo.json + landing-point-geo.json; CC BY-NC-SA)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from collectors.core.multidomain import (
    insert_infra_geometry_tx,
    safe_float,
    sync_source_from_registry_tx,
)
from lake.bronze import BronzeStore

SOURCE_ID = "telegeography"
CABLES_URL = "https://www.submarinecablemap.com/api/v3/cable/cable-geo.json"
LANDING_URL = "https://www.submarinecablemap.com/api/v3/landing-point/landing-point-geo.json"


def ingest_telegeography_global(
    *,
    cables_bytes: bytes,
    landing_bytes: bytes | None,
    fetched_at: datetime,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    max_cables: int = 800,
    max_landings: int = 1800,
) -> int:
    ref, _ = write_bronze_first(
        bronze,
        cables_bytes,
        source_id=SOURCE_ID,
        uri=CABLES_URL,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="static_reference",
    )
    doc = json.loads(cables_bytes.decode("utf-8"))
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        for feat in (doc.get("features") or [])[:max_cables]:
            geom = feat.get("geometry") or {}
            props = feat.get("properties") or {}
            if geom.get("type") not in ("LineString", "MultiLineString"):
                continue
            cid = str(props.get("id") or props.get("name") or "").strip()
            if not cid:
                continue
            if insert_infra_geometry_tx(
                conn,
                geom_id=f"telegeo:{cid}",
                source_id=SOURCE_ID,
                aoi_id=None,
                layer_type="submarine_cable",
                name=str(props.get("name") or cid),
                geometry_json=geom,
                properties={**props, "license": "CC-BY-NC-SA-4.0"},
                bbox=None,
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            ):
                written += 1
        if landing_bytes:
            lref, _ = write_bronze_first(
                bronze,
                landing_bytes,
                source_id=SOURCE_ID,
                uri=LANDING_URL,
                content_type="application/json",
                fetched_at=fetched_at,
                knowledge_mode="static_reference",
            )
            upsert_artifact_tx(conn, lref, ingested_at=fetched_at)
            ldoc = json.loads(landing_bytes.decode("utf-8"))
            for feat in (ldoc.get("features") or [])[:max_landings]:
                geom = feat.get("geometry") or {}
                props = feat.get("properties") or {}
                coords = geom.get("coordinates")
                if not isinstance(coords, list) or len(coords) < 2:
                    continue
                lon, lat = safe_float(coords[0]), safe_float(coords[1])
                lid = str(props.get("id") or props.get("name") or "").strip()
                if not lid or lat is None or lon is None:
                    continue
                upsert_entity_with_identifiers_tx(
                    conn,
                    entity_type="landing_point",
                    canonical_name=str(props.get("name") or lid),
                    aoi_id=None,
                    lat=lat,
                    lon=lon,
                    geo_precision="point",
                    source_artifact_id=lref.artifact_id,
                    attributes={"source_id": SOURCE_ID, "license": "CC-BY-NC-SA-4.0"},
                    identifiers=[("CUSTOM", f"telegeo-lp:{lid}")],
                )
                written += 1
    return written


def fetch_and_ingest_telegeography(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int:
    with SafeHttpClient(rate_per_sec=0.3, timeout_s=25.0) as http:
        fetched_at = datetime.now(UTC)
        r_c = http.request("GET", CABLES_URL)
        r_l = http.request("GET", LANDING_URL)
    return ingest_telegeography_global(
        cables_bytes=r_c.content,
        landing_bytes=r_l.content,
        fetched_at=fetched_at,
        bronze=bronze,
        conn=conn,
    )
