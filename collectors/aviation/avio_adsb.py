"""AvioADSB datalink collector (/v1/acars & /v1/adsc, CC BY-NC 4.0, strict 1 req/10s cap)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import ensure_aoi_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import parse_iso_utc, safe_float, sync_source_from_registry_tx
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "avio_adsb"
BASE_URL = "https://avioadsb.org/v1"


def ingest_avio_datalink_json(
    *,
    raw_bytes: bytes,
    uri: str,
    msg_type: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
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
    msgs = doc.get("messages") if isinstance(doc, dict) else []
    rows: list[dict[str, Any]] = []
    for m in msgs if isinstance(msgs, list) else []:
        if not isinstance(m, dict):
            continue
        rows.append(
            {
                "msg_type": str(m.get("type") or msg_type),
                "icao24": str(m.get("icao") or m.get("hex") or "").strip().lower() or None,
                "callsign": str(m.get("flight") or m.get("callsign") or "").strip() or None,
                "registration": str(m.get("tail") or m.get("reg") or "").strip() or None,
                "label": str(m.get("label") or "").strip() or None,
                "text": str(m.get("text") or m.get("msg_text") or "")[:400] or None,
                "event_time": parse_iso_utc(m.get("timestamp"), fetched_at),
                "ingested_at": eff_tk,
                "lat": safe_float(m.get("lat")),
                "lon": safe_float(m.get("lon")),
                "source_id": SOURCE_ID,
                "artifact_id": ref.artifact_id,
            }
        )
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        if rows:
            silver.write_and_register(
                conn,
                dataset="adsb_datalink",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=rows,
                ingested_at=eff_tk,
            )
    return len(rows)


def fetch_and_ingest_avio_adsb(
    *, aoi: AoiConfig, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int:
    headers: dict[str, str] = {}
    key = os.environ.get("AVIOADSB_KEY", "").strip()
    if key:
        headers["X-API-Key"] = key
    # Respect anonymous 1 req / 10s rate limit strictly — fetch /acars per run.
    with SafeHttpClient(rate_per_sec=0.1, burst=1.0, timeout_s=20.0, max_retries=0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", f"{BASE_URL}/acars", headers=headers)
    return ingest_avio_datalink_json(
        raw_bytes=resp.content,
        uri=f"{BASE_URL}/acars",
        msg_type="acars",
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=conn,
    )
