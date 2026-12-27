"""Spain REE apidatos zero-key electricity generation mix collector."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import parse_iso_utc, safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "ree"
REE_GEN_URL = "https://apidatos.ree.es/en/datos/generacion/estructura-generacion"


def fetch_and_ingest_ree(
    *, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int:
    end = datetime.now(UTC) - timedelta(days=1)
    start = end - timedelta(days=5)
    params = {
        "start_date": start.strftime("%Y-%m-%dT00:00"),
        "end_date": end.strftime("%Y-%m-%dT23:59"),
        "time_trunc": "day",
    }
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", REE_GEN_URL, params=params)
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=resp.url,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(resp.content.decode("utf-8"))
    rows: list[dict[str, Any]] = []
    for inc in doc.get("included") or []:
        attrs = inc.get("attributes") or {}
        fuel = str(attrs.get("title") or inc.get("type") or "unknown")
        for val_rec in attrs.get("values") or []:
            v = safe_float(val_rec.get("value"))
            if v is None:
                continue
            rows.append(
                {
                    "country_code": "ES",
                    "metric": "generation_mwh",
                    "fuel_or_zone": fuel,
                    "value": v,
                    "unit": "MWh",
                    "event_time": parse_iso_utc(val_rec.get("datetime"), fetched_at),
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
