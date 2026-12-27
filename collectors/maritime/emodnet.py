"""EU EMODnet vessel density / bathymetry WMS metadata & tile-layer config collector."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import insert_feed_item_tx, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "emodnet"
EMODNET_WMS_URL = "https://ows.emodnet-humanactivities.eu/wms"


def fetch_and_ingest_emodnet(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int:
    with SafeHttpClient(rate_per_sec=0.3, timeout_s=25.0, max_bytes=4 * 1024 * 1024) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request(
            "GET", EMODNET_WMS_URL, params={"service": "WMS", "request": "GetCapabilities"}
        )
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=resp.url,
        content_type="application/xml",
        fetched_at=fetched_at,
        knowledge_mode="static_reference",
    )
    layers: list[str] = []
    try:
        root = ET.fromstring(resp.content)
        for el in root.iter():
            if el.tag.endswith("Name") and el.text and "density" in el.text.lower():
                layers.append(el.text.strip())
    except ET.ParseError:
        pass
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        inserted = int(
            insert_feed_item_tx(
                conn,
                logical_key=f"emodnet:wms_caps:{fetched_at.date().isoformat()}",
                source_id=SOURCE_ID,
                domain="maritime",
                severity="info",
                title=f"EMODnet WMS capabilities refreshed ({len(layers)} vessel-density layers)",
                summary="WMS metadata only (no bulk raster dumps).",
                url=EMODNET_WMS_URL,
                tags=["emodnet", "wms", "vessel_density"],
                source_event_time=fetched_at,
                metadata={"density_layers": layers[:25], "wms_base": EMODNET_WMS_URL},
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            )
        )
    return inserted
