"""Env-gated Cloudflare Radar API v4 collector (Bearer CLOUDFLARE_RADAR_TOKEN required)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import (
    insert_feed_item_tx,
    parse_iso_utc,
    sync_source_from_registry_tx,
)
from lake.bronze import BronzeStore

SOURCE_ID = "cloudflare_radar"
OUTAGES_URL = "https://api.cloudflare.com/client/v4/radar/annotations/outages"


def ingest_cloudflare_radar_json(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> int:
    eff_tk = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(raw_bytes.decode("utf-8"))
    annotations = (
        ((doc.get("result") or {}).get("annotations") or []) if isinstance(doc, dict) else []
    )
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        for idx, ann in enumerate(annotations if isinstance(annotations, list) else []):
            aid = str(ann.get("id") or idx)
            ev_t = parse_iso_utc(ann.get("startDate"), fetched_at)
            if insert_feed_item_tx(
                conn,
                logical_key=f"cf_radar:outage:{aid}",
                source_id=SOURCE_ID,
                domain="cyber",
                severity="high",
                title=f"Cloudflare Radar Outage: {ann.get('scope') or aid}",
                summary=str(ann.get("description") or ""),
                url="https://radar.cloudflare.com",
                tags=["cloudflare_radar", "outage", str(ann.get("outageType") or "")],
                source_event_time=ev_t,
                metadata=ann,
                artifact_id=ref.artifact_id,
                ingested_at=eff_tk,
            ):
                written += 1
    return written


def fetch_and_ingest_cloudflare_radar(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any]
) -> int | None:
    token = os.environ.get("CLOUDFLARE_RADAR_TOKEN", "").strip()
    if not token:
        return None
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request(
            "GET",
            OUTAGES_URL,
            params={"limit": 20},
            headers={"Authorization": f"Bearer {token}"},
        )
    return ingest_cloudflare_radar_json(
        raw_bytes=resp.content, uri=resp.url, fetched_at=fetched_at, bronze=bronze, conn=conn
    )
