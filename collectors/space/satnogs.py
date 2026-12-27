"""SatNOGS DB satellites & transmitters metadata collector (polite pagination cap)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from collectors.core.multidomain import sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "satnogs"
SATNOGS_URL = "https://db.satnogs.org/api/satellites/"
TRACKED_NORAD: tuple[int, ...] = (25544, 40697, 42063, 42969, 62261, 60989)


def fetch_and_ingest_satnogs(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int:
    count = 0
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        for norad in TRACKED_NORAD:
            try:
                fetched_at = datetime.now(UTC)
                resp = http.request(
                    "GET", SATNOGS_URL, params={"format": "json", "norad_cat_id": norad}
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
                with conn.transaction():
                    sync_source_from_registry_tx(conn, SOURCE_ID)
                    upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
                    for item in items if isinstance(items, list) else []:
                        name = str(item.get("name") or f"NORAD-{norad}").strip()
                        upsert_entity_with_identifiers_tx(
                            conn,
                            entity_type="satellite",
                            canonical_name=name,
                            aoi_id=None,
                            lat=None,
                            lon=None,
                            geo_precision="unknown",
                            source_artifact_id=ref.artifact_id,
                            attributes={
                                "status": item.get("status"),
                                "countries": item.get("countries"),
                                "source_id": SOURCE_ID,
                            },
                            identifiers=[
                                ("NORAD", str(norad)),
                                ("SATNOGS_ID", str(item.get("sat_id") or norad)),
                            ],
                        )
                        count += 1
            except Exception:
                continue
    return count
