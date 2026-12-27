"""Safecast CC0 open radiation measurements collector (explicitly labels sparse/historical coverage)."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import insert_event_versioned_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import parse_iso_utc, safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "safecast"
SAFECAST_URL = "https://api.safecast.org/measurements.json"


def fetch_and_ingest_safecast(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any], per_page: int = 25
) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", SAFECAST_URL, params={"per_page": per_page})
    ref, _ = write_bronze_first(
        bronze,
        resp.content,
        source_id=SOURCE_ID,
        uri=resp.url,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    items = json.loads(resp.content.decode("utf-8"))
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
        for idx, m in enumerate((items if isinstance(items, list) else [])[:per_page]):
            lat = safe_float(m.get("latitude"))
            lon = safe_float(m.get("longitude"))
            mid = str(m.get("id") or idx)
            ev_t = parse_iso_utc(m.get("captured_at"), fetched_at)
            age_days = (fetched_at - ev_t).total_seconds() / 86400.0
            coverage_label = "historical_sparse" if age_days > 30 else "recent"
            val = safe_float(m.get("value"))
            unit = str(m.get("unit") or "cpm")
            outcome, _ = insert_event_versioned_tx(
                conn,
                logical_key=f"safecast:{mid}",
                source_id=SOURCE_ID,
                source_record_id=mid,
                aoi_id=None,
                event_type="radiation_sample",
                severity=15,
                confidence=0.7,
                event_time=ev_t,
                source_event_time=str(m.get("captured_at") or ""),
                time_precision="hour",
                valid_from=ev_t,
                valid_to=ev_t + timedelta(days=1),
                ingested_at=fetched_at,
                knowledge_mode="live",
                lat=lat if (lat is not None and -90 <= lat <= 90) else None,
                lon=lon if (lon is not None and -180 <= lon <= 180) else None,
                geo_precision="point" if (lat is not None and lon is not None) else "unknown",
                geo_radius_m=None,
                summary=f"Safecast {val} {unit} [{coverage_label}]",
                payload={
                    "value": val,
                    "unit": unit,
                    "coverage": coverage_label,
                    "age_days": round(age_days, 1),
                },
                artifact_id=ref.artifact_id,
                provenance_locator={"json_path": f"$[{idx}]"},
            )
            if outcome == "inserted":
                written += 1
    return written
