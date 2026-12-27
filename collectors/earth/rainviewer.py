"""RainViewer radar tile timestamp collector for live precipitation overlay."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import insert_feed_item_tx, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "rainviewer"
RAINVIEWER_URL = "https://api.rainviewer.com/public/weather-maps.json"


def fetch_and_ingest_rainviewer(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any]
) -> dict[str, Any]:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=15.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", RAINVIEWER_URL)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=RAINVIEWER_URL,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(resp.content.decode("utf-8"))
    past = ((doc.get("radar") or {}).get("past") or []) if isinstance(doc, dict) else []
    latest = past[-1] if past else {}
    host = doc.get("host") or "https://tilecache.rainviewer.com"
    tile_path = latest.get("path")
    tile_ts = int(latest.get("time") or fetched_at.timestamp())
    tile_url: str | None = (
        f"{host}{tile_path}/256/{{z}}/{{x}}/{{y}}/2/1_1.png" if tile_path else None
    )
    meta: dict[str, Any] = {
        "host": host,
        "latest_path": tile_path,
        "latest_time": tile_ts,
        "tile_url_template": tile_url,
        "frames_count": len(past),
    }
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        insert_feed_item_tx(
            conn,
            logical_key=f"rainviewer:frame:{tile_ts}",
            source_id=SOURCE_ID,
            domain="earth",
            severity="info",
            title=f"RainViewer radar frame updated ({len(past)} past frames)",
            summary=tile_url,
            url=RAINVIEWER_URL,
            tags=["rainviewer", "radar", "weather"],
            source_event_time=datetime.fromtimestamp(tile_ts, tz=UTC),
            metadata=meta,
            artifact_id=ref.artifact_id,
            ingested_at=fetched_at,
        )
    return meta
