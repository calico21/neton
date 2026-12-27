"""EU ENTSOG natural gas physical flow operational data collector."""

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

SOURCE_ID = "entsog"
ENTSOG_URL = (
    "https://transparency.entsog.eu/api/v1/operationalData?limit=50&indicator=Physical%20Flow"
)


def fetch_and_ingest_entsog(
    *, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=25.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", ENTSOG_URL)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=ENTSOG_URL,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(resp.content.decode("utf-8"))
    rows: list[dict[str, Any]] = []
    for rec in (doc.get("operationalData") or [])[:50]:
        v = safe_float(rec.get("value"))
        if v is None:
            continue
        rows.append(
            {
                "country_code": str(rec.get("operatorCountryKey") or "EU")[:4],
                "metric": "gas_physical_flow",
                "fuel_or_zone": str(rec.get("pointLabel") or rec.get("pointKey") or "point"),
                "value": v,
                "unit": str(rec.get("unit") or "kWh/d"),
                "event_time": parse_iso_utc(rec.get("periodFrom"), fetched_at),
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
