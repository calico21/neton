"""GDACS Global Disaster Alert and Coordination System RSS collector."""

from __future__ import annotations

import hashlib
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import insert_event_versioned_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import (
    insert_feed_item_tx,
    safe_float,
    sync_source_from_registry_tx,
)
from lake.bronze import BronzeStore

SOURCE_ID = "gdacs"
GDACS_RSS_URL = "https://www.gdacs.org/xml/rss.xml"


def fetch_and_ingest_gdacs(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any], max_items: int = 40
) -> int:
    with SafeHttpClient(rate_per_sec=0.3, timeout_s=25.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", GDACS_RSS_URL)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=GDACS_RSS_URL,
        content_type="application/xml",
        fetched_at=fetched_at,
    )
    root = ET.fromstring(resp.content)
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        for idx, item in enumerate(root.findall("./channel/item")[:max_items]):
            fields = {el.tag.split("}")[-1]: (el.text or "").strip() for el in item}
            title = fields.get("title") or "GDACS Alert"
            alert_lvl = fields.get("alertlevel", "Green").lower()
            sev_map = {"red": ("critical", 90), "orange": ("high", 70), "green": ("info", 35)}
            sev_label, sev_int = sev_map.get(alert_lvl, ("medium", 50))
            lat = safe_float(fields.get("lat"))
            lon = safe_float(fields.get("long"))
            if (lat is None or lon is None) and fields.get("point"):
                parts = fields["point"].split()
                if len(parts) == 2:
                    lat, lon = safe_float(parts[0]), safe_float(parts[1])
            pub = fields.get("pubDate", "")
            try:
                ev_t = parsedate_to_datetime(pub).astimezone(UTC) if pub else fetched_at
            except Exception:
                ev_t = fetched_at
            gid = fields.get("guid") or hashlib.sha256(f"{title}:{pub}".encode()).hexdigest()[:12]
            short = hashlib.sha256(gid.encode()).hexdigest()[:12]
            outcome, _ = insert_event_versioned_tx(
                conn,
                logical_key=f"gdacs:{short}",
                source_id=SOURCE_ID,
                source_record_id=short,
                aoi_id=None,
                event_type="disaster_alert",
                severity=sev_int,
                confidence=0.9,
                event_time=ev_t,
                source_event_time=pub,
                time_precision="hour",
                valid_from=ev_t,
                valid_to=ev_t + timedelta(days=2),
                ingested_at=fetched_at,
                knowledge_mode="live",
                lat=lat if (lat is not None and -90 <= lat <= 90) else None,
                lon=lon if (lon is not None and -180 <= lon <= 180) else None,
                geo_precision="point" if (lat is not None and lon is not None) else "unknown",
                geo_radius_m=None,
                summary=title,
                payload={
                    "alert_level": alert_lvl,
                    "eventtype": fields.get("eventtype"),
                    "link": fields.get("link"),
                },
                artifact_id=ref.artifact_id,
                provenance_locator={"rss_index": idx},
            )
            insert_feed_item_tx(
                conn,
                logical_key=f"gdacs:feed:{short}",
                source_id=SOURCE_ID,
                domain="earth",
                severity=sev_label,
                title=title,
                summary=fields.get("description"),
                url=fields.get("link"),
                tags=["gdacs", alert_lvl, fields.get("eventtype", "hazard")],
                source_event_time=ev_t,
                metadata={"alert_level": alert_lvl, "lat": lat, "lon": lon},
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            )
            if outcome == "inserted":
                written += 1
    return written
