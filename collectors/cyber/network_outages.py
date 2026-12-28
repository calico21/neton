"""IODA + RIPEstat public internet outage & routing anomaly collector for key countries."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "ioda_ripestat"
RIPESTAT_URL = "https://stat.ripe.net/data/country-routing-stats/data.json"
MONITORED_COUNTRIES: tuple[str, ...] = (
    "AE", "BS", "CN", "CU", "DO", "EE", "EG", "ES", "FI", "GI",
    "HT", "IL", "IR", "JM", "LB", "LT", "LV", "MA", "MX", "OM",
    "PH", "PL", "PT", "RO", "RU", "SA", "SE", "SY", "TR", "TW",
    "UA", "VE", "YE",
)


def fetch_and_ingest_network_outages(
    *, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int:
    rows: list[dict[str, Any]] = []
    last_art: str | None = None
    fetched_at = datetime.now(UTC)
    with SafeHttpClient(rate_per_sec=1.0, timeout_s=20.0) as http:
        for cc in MONITORED_COUNTRIES:
            try:
                resp = http.request("GET", RIPESTAT_URL, params={"resource": cc})
                ref, _ = write_bronze_first(
                    bronze,
                    resp.content,
                    source_id=SOURCE_ID,
                    uri=resp.url,
                    content_type="application/json",
                    fetched_at=fetched_at,
                )
                last_art = ref.artifact_id
                with conn.transaction():
                    sync_source_from_registry_tx(conn, SOURCE_ID)
                    upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
                doc = json.loads(resp.content.decode("utf-8"))
                stats = (doc.get("data") or {}).get("stats") or []
                latest = stats[-1] if isinstance(stats, list) and stats else {}
                rows.append(
                    {
                        "country_code": cc,
                        "asn": None,
                        "datasource": "ripestat",
                        "metric": "asns_ris",
                        "value": safe_float(latest.get("asns_ris")),
                        "severity": "info",
                        "event_time": fetched_at,
                        "ingested_at": fetched_at,
                        "source_id": SOURCE_ID,
                        "artifact_id": ref.artifact_id,
                    }
                )
            except Exception:
                continue
    if rows and last_art:
        with conn.transaction():
            silver.write_and_register(
                conn,
                dataset="cyber_outages",
                source_id=SOURCE_ID,
                artifact_id=last_art,
                aoi_id="gibraltar_wmed",
                rows=rows,
                ingested_at=fetched_at,
            )
    return len(rows)
