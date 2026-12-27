"""UN ReliefWeb API v2 collector (v1 deprecated end of Q1 2026; requires approved appname)."""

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

SOURCE_ID = "reliefweb"
RELIEFWEB_V2_URL = "https://api.reliefweb.int/v2/reports"


def fetch_and_ingest_reliefweb(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int | None:
    appname = os.environ.get("RELIEFWEB_APPNAME", "").strip()
    if not appname:
        return None
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", RELIEFWEB_V2_URL, params={"appname": appname, "limit": 20})
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=resp.url,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(resp.content.decode("utf-8"))
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        for item in doc.get("data") or []:
            fid = str(item.get("id") or "")
            fields = item.get("fields") or {}
            title = str(fields.get("title") or f"ReliefWeb #{fid}")
            ev_t = parse_iso_utc((fields.get("date") or {}).get("created"), fetched_at)
            if insert_feed_item_tx(
                conn,
                logical_key=f"reliefweb:v2:{fid}",
                source_id=SOURCE_ID,
                domain="geopolitics",
                severity="medium",
                title=title,
                summary=None,
                url=str(item.get("href") or "https://reliefweb.int"),
                tags=["reliefweb", "humanitarian"],
                source_event_time=ev_t,
                metadata={"api_version": "v2"},
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            ):
                written += 1
    return written
