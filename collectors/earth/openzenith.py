"""OpenZenith elevation/bathymetry metadata probe (zero bulk DEM downloads)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import insert_feed_item_tx, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "openzenith"
HF_URL = "https://huggingface.co/api/datasets?search=openzenith&limit=5"


def fetch_and_ingest_openzenith(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=15.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", HF_URL)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=HF_URL,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="static_reference",
    )
    items = json.loads(resp.content.decode("utf-8"))
    ds_ids = [str(i.get("id")) for i in (items if isinstance(items, list) else []) if i.get("id")]
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        return int(
            insert_feed_item_tx(
                conn,
                logical_key=f"openzenith:meta:{fetched_at.date().isoformat()}",
                source_id=SOURCE_ID,
                domain="earth",
                severity="info",
                title=f"OpenZenith terrain metadata indexed ({len(ds_ids)} datasets)",
                summary=", ".join(ds_ids[:5]) or "Metadata only; no bulk DEM downloads.",
                url="https://huggingface.co/datasets",
                tags=["openzenith", "dem", "metadata"],
                source_event_time=fetched_at,
                metadata={"datasets": ds_ids},
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            )
        )
