"""UK Elexon BMRS Insights zero-key electricity generation mix collector."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import parse_iso_utc, safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "elexon_bmrs"
ELEXON_URL = "https://data.elexon.co.uk/bmrs/api/v1/generation/outturn/summary?includeNegativeGeneration=true"


def fetch_and_ingest_elexon(
    *, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", ELEXON_URL)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=ELEXON_URL,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    arr = json.loads(resp.content.decode("utf-8"))
    rows: list[dict[str, Any]] = []
    for slot in (arr if isinstance(arr, list) else [])[-12:]:
        ev_t = parse_iso_utc(slot.get("startTime"), fetched_at)
        for d in slot.get("data") or []:
            v = safe_float(d.get("generation"))
            if v is None:
                continue
            rows.append(
                {
                    "country_code": "GB",
                    "metric": "generation_mw",
                    "fuel_or_zone": str(d.get("fuelType") or "unknown"),
                    "value": v,
                    "unit": "MW",
                    "event_time": ev_t,
                    "ingested_at": fetched_at,
                    "source_id": SOURCE_ID,
                    "artifact_id": ref.artifact_id,
                }
            )
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        if rows:
            silver.write_and_register(
                conn,
                dataset="energy_grid",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id="eu_core",
                rows=rows,
                ingested_at=fetched_at,
            )
    return len(rows)
