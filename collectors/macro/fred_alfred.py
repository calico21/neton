"""Env-gated FRED / ALFRED macro vintage collector (preserves realtime_start/end!)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import parse_iso_utc, safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "fred_alfred"
FRED_OBS_URL = "https://api.stlouisfed.org/fred/series/observations"
CORE_SERIES: tuple[str, ...] = ("DCOILBRENTEU", "DCOILWTICO", "DHHNGSP", "DGS10", "VIXCLS")


def ingest_fred_observations_json(
    *,
    raw_bytes: bytes,
    uri: str,
    series_id: str,
    fetched_at: datetime,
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
    doc = json.loads(raw_bytes.decode("utf-8"))
    rows: list[dict[str, Any]] = []
    for obs in doc.get("observations") or []:
        dt_s = str(obs.get("date") or "")
        rows.append(
            {
                "series_id": series_id,
                "observation_date": dt_s,
                "realtime_start": str(obs.get("realtime_start") or ""),
                "realtime_end": str(obs.get("realtime_end") or ""),
                "value": safe_float(obs.get("value")),
                "event_time": parse_iso_utc(f"{dt_s}T00:00:00Z", eff_tk),
                "ingested_at": eff_tk,
                "source_id": SOURCE_ID,
                "artifact_id": ref.artifact_id,
            }
        )
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        if rows:
            silver.write_and_register(
                conn,
                dataset="macro_vintages",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id="eu_core",
                rows=rows,
                ingested_at=eff_tk,
            )
    return len(rows)


def fetch_and_ingest_fred(
    *, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int | None:
    key = os.environ.get("FRED_API_KEY", "").strip()
    if not key:
        return None
    total = 0
    with SafeHttpClient(rate_per_sec=1.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        for sid in CORE_SERIES:
            resp = http.request(
                "GET",
                FRED_OBS_URL,
                params={
                    "series_id": sid,
                    "api_key": key,
                    "file_type": "json",
                    "sort_order": "desc",
                    "limit": 60,
                },
            )
            total += ingest_fred_observations_json(
                raw_bytes=resp.content,
                uri=FRED_OBS_URL,
                series_id=sid,
                fetched_at=fetched_at,
                bronze=bronze,
                silver=silver,
                conn=conn,
            )
    return total
