"""adsb.fi v3 open ADS-B collector (never uses deprecated v2 /lat/lon/dist)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.aviation.adsb_lol import _parse_aircraft_rows
from collectors.core.http import SafeHttpClient
from collectors.core.ingest import ensure_aoi_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import sync_source_from_registry_tx
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "adsb_fi"
BASE_URL = "https://opendata.adsb.fi/api"


def fetch_and_ingest_adsb_fi(
    *, aoi: AoiConfig, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int:
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    lat = round((min_lat + max_lat) / 2.0, 3)
    lon = round((min_lon + max_lon) / 2.0, 3)
    url = f"{BASE_URL}/v3/lat/{lat}/lon/{lon}/dist/250"
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0, max_retries=1) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", url)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=url,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(resp.content.decode("utf-8"))
    rows = _parse_aircraft_rows(
        doc,
        is_mil_feed=False,
        source_id=SOURCE_ID,
        artifact_id=ref.artifact_id,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
    )
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        if rows:
            silver.write_and_register(
                conn,
                dataset="adsb_states",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=rows,
                ingested_at=fetched_at,
            )
    return len(rows)
