"""NOAA GFS 0.25-deg S3 index metadata collector (zero multi-GB GRIB downloads; Open-Meteo fallback)."""

from __future__ import annotations

import xml.etree.ElementTree as ET
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import insert_feed_item_tx, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "noaa_gfs"
GFS_S3_LIST = (
    "https://noaa-gfs-bdp-pds.s3.amazonaws.com/?list-type=2&prefix=gfs.&delimiter=/&max-keys=10"
)


def fetch_and_ingest_noaa_gfs(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", GFS_S3_LIST)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=GFS_S3_LIST,
        content_type="application/xml",
        fetched_at=fetched_at,
    )
    prefixes: list[str] = []
    try:
        root = ET.fromstring(resp.content)
        for el in root.iter():
            if el.tag.endswith("Prefix") and el.text and el.text.startswith("gfs."):
                prefixes.append(el.text.strip())
    except ET.ParseError:
        pass
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        inserted = int(
            insert_feed_item_tx(
                conn,
                logical_key=f"noaa_gfs:idx:{fetched_at.strftime('%Y-%m-%dT%H')}",
                source_id=SOURCE_ID,
                domain="earth",
                severity="info",
                title=f"NOAA GFS 0.25° S3 index checked ({len(prefixes)} cycle prefixes)",
                summary="Lightweight index metadata only (no GRIB bulk downloads). Active grid uses Open-Meteo.",
                url="https://registry.opendata.aws/noaa-gfs-bdp-pds/",
                tags=["gfs", "weather", "metadata"],
                source_event_time=fetched_at,
                metadata={"prefixes": prefixes[:10], "fallback": "open_meteo"},
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            )
        )
    return inserted
