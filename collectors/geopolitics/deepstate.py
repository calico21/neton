"""DeepState Map public GeoJSON frontline metadata collector (skips cleanly if blocked)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import insert_feed_item_tx, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "deepstate"
DEEPSTATE_URL = "https://deepstatemap.live/api/history/last"


def fetch_and_ingest_deepstate(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int:
    with SafeHttpClient(
        rate_per_sec=0.2, timeout_s=20.0, max_bytes=12 * 1024 * 1024, max_retries=0
    ) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", DEEPSTATE_URL)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=DEEPSTATE_URL,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(resp.content.decode("utf-8"))
    feats = ((doc.get("map") or {}).get("features") or []) if isinstance(doc, dict) else []
    snap_id = str(doc.get("id") or fetched_at.date().isoformat())
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        return int(
            insert_feed_item_tx(
                conn,
                logical_key=f"deepstate:snap:{snap_id}",
                source_id=SOURCE_ID,
                domain="geopolitics",
                severity="info",
                title=f"DeepState Map snapshot #{snap_id} ({len(feats)} GeoJSON features)",
                summary="Stored raw snapshot in Bronze; non-commercial ToS.",
                url="https://deepstatemap.live",
                tags=["deepstate", "frontline"],
                source_event_time=fetched_at,
                metadata={"snapshot_id": snap_id, "feature_count": len(feats)},
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            )
        )
