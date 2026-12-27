"""Env-gated BarentsWatch Norway coastal AIS collector."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import ensure_aoi_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import (
    parse_iso_utc,
    safe_float,
    safe_int,
    sync_source_from_registry_tx,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.spatial import compute_h3_cells

SOURCE_ID = "barentswatch_ais"
TOKEN_URL = "https://id.barentswatch.no/connect/token"
AIS_URL = "https://live.ais.barentswatch.no/v1/latest/combined"


def ingest_barentswatch_json(
    *,
    raw_bytes: bytes,
    uri: str,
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
    items = json.loads(raw_bytes.decode("utf-8"))
    rows: list[dict[str, Any]] = []
    for rec in items if isinstance(items, list) else []:
        lat = safe_float(rec.get("latitude"))
        lon = safe_float(rec.get("longitude"))
        mmsi = str(rec.get("mmsi") or "").strip()
        if (
            lat is None
            or lon is None
            or not mmsi.isdigit()
            or not (-90 <= lat <= 90 and -180 <= lon <= 180)
        ):
            continue
        c = compute_h3_cells(lat, lon)
        rows.append(
            {
                "mmsi": mmsi,
                "ship_name": str(rec.get("name") or "").strip() or None,
                "event_time": parse_iso_utc(rec.get("msgtime"), fetched_at),
                "ingested_at": eff_tk,
                "lat": lat,
                "lon": lon,
                "sog_kn": safe_float(rec.get("speedOverGround")),
                "cog_deg": safe_float(rec.get("courseOverGround")),
                "true_heading_deg": safe_float(rec.get("trueHeading")),
                "nav_status": safe_int(rec.get("navigationalStatus")),
                "h3_r3": c.h3_r3,
                "h3_r4": c.h3_r4,
                "h3_r5": c.h3_r5,
                "h3_r6": c.h3_r6,
                "h3_r7": c.h3_r7,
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
                dataset="ais_positions",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=rows,
                ingested_at=eff_tk,
            )
    return len(rows)


def fetch_and_ingest_barentswatch(
    *, aoi: AoiConfig, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int | None:
    cid = os.environ.get("BARENTSWATCH_CLIENT_ID", "").strip()
    csec = os.environ.get("BARENTSWATCH_CLIENT_SECRET", "").strip()
    if not cid or not csec:
        return None
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        tok_resp = http.request(
            "POST",
            TOKEN_URL,
            data={
                "grant_type": "client_credentials",
                "scope": "ais",
                "client_id": cid,
                "client_secret": csec,
            },
        )
        token = json.loads(tok_resp.content.decode("utf-8"))["access_token"]
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", AIS_URL, headers={"Authorization": f"Bearer {token}"})
    return ingest_barentswatch_json(
        raw_bytes=resp.content,
        uri=AIS_URL,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=conn,
    )
