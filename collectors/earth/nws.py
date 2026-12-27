"""US National Weather Service (NWS) active severe/extreme polygon alerts."""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import (
    insert_feed_item_tx,
    insert_infra_geometry_tx,
    parse_iso_utc,
    sync_source_from_registry_tx,
)
from lake.bronze import BronzeStore

SOURCE_ID = "nws_alerts"
NWS_URL = "https://api.weather.gov/alerts/active?status=actual&severity=Extreme,Severe"


def fetch_and_ingest_nws(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any], max_alerts: int = 30
) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=25.0, max_bytes=8 * 1024 * 1024) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", NWS_URL, headers={"Accept": "application/geo+json"})
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=NWS_URL,
        content_type="application/geo+json",
        fetched_at=fetched_at,
    )
    doc = json.loads(resp.content.decode("utf-8"))
    feats = doc.get("features") if isinstance(doc, dict) else []
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        for idx, feat in enumerate((feats if isinstance(feats, list) else [])[:max_alerts]):
            props = feat.get("properties") or {}
            geom = feat.get("geometry")
            aid = str(props.get("id") or f"nws-{idx}")
            short = hashlib.sha256(aid.encode()).hexdigest()[:12]
            sev_raw = str(props.get("severity") or "Severe").lower()
            sev = "critical" if sev_raw == "extreme" else "high"
            ev_t = parse_iso_utc(props.get("sent"), fetched_at)
            headline = str(props.get("headline") or props.get("event") or "NWS Alert")
            if insert_feed_item_tx(
                conn,
                logical_key=f"nws:{short}",
                source_id=SOURCE_ID,
                domain="earth",
                severity=sev,
                title=headline,
                summary=str(props.get("areaDesc") or ""),
                url=str(props.get("uri") or "https://www.weather.gov"),
                tags=["nws", sev_raw, str(props.get("event") or "")],
                source_event_time=ev_t,
                metadata={
                    "event": props.get("event"),
                    "expires": (ev_t + timedelta(hours=6)).isoformat(),
                },
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            ):
                written += 1
            if isinstance(geom, dict) and geom.get("type") in ("Polygon", "MultiPolygon"):
                insert_infra_geometry_tx(
                    conn,
                    geom_id=f"nws:{short}",
                    source_id=SOURCE_ID,
                    aoi_id=None,
                    layer_type="weather_alert_zone",
                    name=headline[:120],
                    geometry_json=geom,
                    properties={"severity": sev_raw, "event": props.get("event")},
                    bbox=None,
                    artifact_id=ref.artifact_id,
                    ingested_at=fetched_at,
                )
    return written
