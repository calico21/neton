"""NASA EONET v3 natural events collector."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import insert_event_versioned_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import (
    insert_feed_item_tx,
    parse_iso_utc,
    safe_float,
    sync_source_from_registry_tx,
)
from lake.bronze import BronzeStore

SOURCE_ID = "nasa_eonet"
EONET_URL = "https://eonet.gsfc.nasa.gov/api/v3/events"


def fetch_and_ingest_eonet(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any], limit: int = 35
) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", EONET_URL, params={"status": "open", "limit": limit})
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=resp.url,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(resp.content.decode("utf-8"))
    events = doc.get("events") if isinstance(doc, dict) else []
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        for idx, ev in enumerate(events if isinstance(events, list) else []):
            eid = str(ev.get("id") or idx)
            title = str(ev.get("title") or eid)
            cats = [
                str(c.get("title") or "")
                for c in (ev.get("categories") or [])
                if isinstance(c, dict)
            ]
            geoms = ev.get("geometry") or []
            latest_g = geoms[-1] if geoms and isinstance(geoms[-1], dict) else {}
            coords = latest_g.get("coordinates")
            lat = lon = None
            if (
                isinstance(coords, list)
                and len(coords) >= 2
                and isinstance(coords[0], (int, float))
            ):
                lon, lat = safe_float(coords[0]), safe_float(coords[1])
            ev_t = parse_iso_utc(latest_g.get("date"), fetched_at)
            outcome, _ = insert_event_versioned_tx(
                conn,
                logical_key=f"eonet:{eid}",
                source_id=SOURCE_ID,
                source_record_id=eid,
                aoi_id=None,
                event_type="natural_event",
                severity=55,
                confidence=0.9,
                event_time=ev_t,
                source_event_time=str(latest_g.get("date") or ""),
                time_precision="hour",
                valid_from=ev_t,
                valid_to=ev_t + timedelta(days=3),
                ingested_at=fetched_at,
                knowledge_mode="live",
                lat=lat if (lat is not None and -90 <= lat <= 90) else None,
                lon=lon if (lon is not None and -180 <= lon <= 180) else None,
                geo_precision="point" if (lat is not None and lon is not None) else "unknown",
                geo_radius_m=None,
                summary=f"{title} ({', '.join(cats)})",
                payload={"categories": cats, "link": ev.get("link")},
                artifact_id=ref.artifact_id,
                provenance_locator={"json_path": f"$.events[{idx}]"},
            )
            insert_feed_item_tx(
                conn,
                logical_key=f"eonet:feed:{eid}",
                source_id=SOURCE_ID,
                domain="earth",
                severity="medium",
                title=title,
                summary=", ".join(cats),
                url=str(ev.get("link") or ""),
                tags=["eonet", *cats],
                source_event_time=ev_t,
                metadata={"categories": cats, "lat": lat, "lon": lon},
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            )
            if outcome == "inserted":
                written += 1
    return written
