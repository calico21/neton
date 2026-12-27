"""KiwiSDR public HF receiver directory metadata collector. NEVER records audio!"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from collectors.core.multidomain import safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "kiwisdr"
KIWI_JSON_URL = "https://cdn.aethersdr.com/kiwi.json"
_GPS_RE = re.compile(r"\(?(-?\d+(?:\.\d+)?)[,\s]+(-?\d+(?:\.\d+)?)\)?")


def fetch_and_ingest_kiwisdr(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any], max_nodes: int = 120
) -> int:
    with SafeHttpClient(rate_per_sec=0.3, timeout_s=20.0, max_bytes=4 * 1024 * 1024) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", KIWI_JSON_URL)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=KIWI_JSON_URL,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="static_reference",
    )
    doc = json.loads(resp.content.decode("utf-8"))
    receivers = doc.get("receivers") if isinstance(doc, dict) else []
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        for idx, rx in enumerate((receivers if isinstance(receivers, list) else [])[:max_nodes]):
            if not isinstance(rx, dict):
                continue
            lat = safe_float(rx.get("lat"))
            lon = safe_float(rx.get("lon"))
            if (lat is None or lon is None) and rx.get("gps"):
                m = _GPS_RE.search(str(rx["gps"]))
                if m:
                    lat, lon = safe_float(m.group(1)), safe_float(m.group(2))
            if lat is None or lon is None or not (-90 <= lat <= 90 and -180 <= lon <= 180):
                continue
            url = str(rx.get("url") or "").strip()
            name = str(rx.get("name") or url or f"kiwisdr-{idx}").strip()
            rid = str(rx.get("id") or url or f"kiwi:{idx}")
            upsert_entity_with_identifiers_tx(
                conn,
                entity_type="sdr_receiver",
                canonical_name=name[:180],
                aoi_id=None,
                lat=lat,
                lon=lon,
                geo_precision="point",
                source_artifact_id=ref.artifact_id,
                attributes={
                    "url": url,
                    "bands": rx.get("bands"),
                    "snr": rx.get("snr"),
                    "audio_archived": False,
                },
                identifiers=[("SDR_ID", rid[:120])],
            )
            written += 1
    return written
