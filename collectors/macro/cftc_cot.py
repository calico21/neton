"""CFTC weekly Commitments of Traders (COT) public Socrata JSON collector."""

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

SOURCE_ID = "cftc_cot"
CFTC_URL = "https://publicreporting.cftc.gov/resource/6dca-aqww.json"


def fetch_and_ingest_cftc_cot(
    *, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any], limit: int = 80
) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=25.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request(
            "GET",
            CFTC_URL,
            params={"$limit": limit, "$order": "report_date_as_yyyy_mm_dd DESC"},
        )
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=resp.url,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    items = json.loads(resp.content.decode("utf-8"))
    rows: list[dict[str, Any]] = []
    for rec in items if isinstance(items, list) else []:
        rd = str(rec.get("report_date_as_yyyy_mm_dd") or "")[:10]
        nl = safe_float(rec.get("noncomm_positions_long_all"))
        ns = safe_float(rec.get("noncomm_positions_short_all"))
        rows.append(
            {
                "market_name": str(rec.get("market_and_exchange_names") or "unknown")[:160],
                "cftc_contract_code": str(rec.get("cftc_contract_market_code") or ""),
                "report_date": rd,
                "open_interest": safe_float(rec.get("open_interest_all")),
                "noncomm_long": nl,
                "noncomm_short": ns,
                "comm_long": safe_float(rec.get("comm_positions_long_all")),
                "comm_short": safe_float(rec.get("comm_positions_short_all")),
                "net_noncomm": (nl - ns) if (nl is not None and ns is not None) else None,
                "event_time": parse_iso_utc(f"{rd}T00:00:00Z", fetched_at) if rd else fetched_at,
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
                dataset="cftc_cot",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id="eu_core",
                rows=rows,
                ingested_at=fetched_at,
            )
    return len(rows)
