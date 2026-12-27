"""GIE AGSI+ Gas Storage & ALSI LNG collector with MANDATORY 4 real upstream bug guards.

Real upstream quirks guarded here:
(a) Bad/missing API key can return HTTP 200 — inspect body `error`/`data` strictly!
(b) UK country code is `GB*`, NOT `GB`.
(c) Numeric fields may arrive as string `"-"` -> normalized to `None`/`NULL`.
(d) Sanity-bound `full_pct` strictly to `[0.0, 105.0]` — drop/DLQ corrupt spikes (e.g., 40613% Germany bug)!
Expected lag: ~2 days (172800s).
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import record_schema_drift_dlq, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import parse_iso_utc, safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "gie_agsi_alsi"
AGSI_URL = "https://agsi.gie.eu/api"
ALSI_URL = "https://alsi.gie.eu/api"


@dataclass(frozen=True, slots=True)
class GieIngestStats:
    artifact_id: str
    rows_written: int
    corrupt_dropped: int
    auth_error: bool


def normalize_gie_country_code(code: str) -> str:
    """Bug (b) guard: GIE uses 'GB*' for United Kingdom."""
    cc = code.strip().upper()
    return "GB*" if cc == "GB" else cc


def ingest_gie_json(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    dataset_label: str = "agsi_full_pct",
    ingested_at: datetime | None = None,
) -> GieIngestStats:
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

    # Bug (a) guard: HTTP 200 with error payload or empty auth message
    if (
        not isinstance(doc, dict)
        or doc.get("error")
        or (isinstance(doc.get("message"), str) and "invalid" in doc["message"].lower())
    ):
        with conn.transaction():
            sync_source_from_registry_tx(conn, SOURCE_ID)
            upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
            record_schema_drift_dlq(
                conn,
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="gie_http200_auth_or_error",
                error_message=str(doc.get("error") or doc.get("message") or "malformed_body")
                if isinstance(doc, dict)
                else "non_object_body",
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
        return GieIngestStats(
            artifact_id=ref.artifact_id, rows_written=0, corrupt_dropped=0, auth_error=True
        )

    raw_data = doc.get("data")
    items: list[Any] = raw_data if isinstance(raw_data, list) else []
    rows: list[dict[str, Any]] = []
    corrupt = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        for idx, rec in enumerate(items):
            if not isinstance(rec, dict):
                continue
            code = normalize_gie_country_code(str(rec.get("code") or rec.get("name") or "EU"))
            # Bug (c) guard: '-' -> None via safe_float
            full_pct = safe_float(rec.get("full"))
            # Bug (d) guard: sanity-bound full_pct to [0.0, 105.0]
            if full_pct is not None and not (0.0 <= full_pct <= 105.0):
                corrupt += 1
                record_schema_drift_dlq(
                    conn,
                    source_id=SOURCE_ID,
                    artifact_id=ref.artifact_id,
                    error_class="gie_corrupt_full_pct",
                    error_message=f"Out-of-bounds full_pct={full_pct} for {code}",
                    raw_snippet=json.dumps(rec)[:512],
                    context={"idx": idx, "country_code": code, "full_pct": full_pct},
                )
                continue
            ev_t = parse_iso_utc(rec.get("gasDayStart"), fetched_at)
            rows.append(
                {
                    "country_code": code,
                    "metric": dataset_label,
                    "fuel_or_zone": str(rec.get("name") or code),
                    "value": full_pct,
                    "unit": "pct",
                    "event_time": ev_t,
                    "ingested_at": eff_tk,
                    "source_id": SOURCE_ID,
                    "artifact_id": ref.artifact_id,
                }
            )
        if rows:
            silver.write_and_register(
                conn,
                dataset="energy_grid",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id="eu_core",
                rows=rows,
                ingested_at=eff_tk,
            )
    return GieIngestStats(
        artifact_id=ref.artifact_id,
        rows_written=len(rows),
        corrupt_dropped=corrupt,
        auth_error=False,
    )


def fetch_and_ingest_gie(
    *, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> GieIngestStats | None:
    key = os.environ.get("GIE_API_KEY", "").strip()
    if not key:
        return None
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", AGSI_URL, headers={"x-key": key})
    return ingest_gie_json(
        raw_bytes=resp.content,
        uri=AGSI_URL,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        bronze=bronze,
        silver=silver,
        conn=conn,
    )
