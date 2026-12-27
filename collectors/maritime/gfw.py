"""Env-gated Global Fishing Watch (GFW) v3 collector (non-commercial, ~72h AIS lag)."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    ensure_aoi_tx,
    insert_event_versioned_tx,
    upsert_artifact_tx,
    write_bronze_first,
)
from collectors.core.multidomain import parse_iso_utc, safe_float, sync_source_from_registry_tx
from contracts.core import AoiConfig
from lake.bronze import BronzeStore

SOURCE_ID = "gfw"
GFW_EVENTS_URL = "https://gateway.api.globalfishingwatch.org/v3/events"


def ingest_gfw_events_bytes(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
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
    entries = doc.get("entries") if isinstance(doc, dict) else []
    inserted = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        for idx, e in enumerate(entries if isinstance(entries, list) else []):
            pos = e.get("position") or {}
            lat = safe_float(pos.get("lat"))
            lon = safe_float(pos.get("lon"))
            ev_id = str(e.get("id") or f"idx-{idx}")
            ev_type = str(e.get("type") or "encounter")
            ts = parse_iso_utc(e.get("start"), fetched_at)
            outcome, _ = insert_event_versioned_tx(
                conn,
                logical_key=f"gfw:{ev_id}",
                source_id=SOURCE_ID,
                source_record_id=ev_id,
                aoi_id=aoi.aoi_id,
                event_type="ais_anomaly",
                severity=60 if ev_type in ("encounter", "loitering") else 40,
                confidence=0.85,
                event_time=ts,
                source_event_time=str(e.get("start") or ""),
                time_precision="minute",
                valid_from=ts,
                valid_to=parse_iso_utc(e.get("end"), ts + timedelta(hours=1)),
                ingested_at=eff_tk,
                knowledge_mode="live",
                lat=lat,
                lon=lon,
                geo_precision="point" if (lat is not None and lon is not None) else "unknown",
                geo_radius_m=1500.0,
                summary=f"GFW {ev_type} event (lag ~72h)",
                payload={
                    "gfw_type": ev_type,
                    "vessel": e.get("vessel"),
                    "expected_lag_sec": 259200,
                },
                artifact_id=ref.artifact_id,
                provenance_locator={"json_path": f"$.entries[{idx}]"},
            )
            if outcome == "inserted":
                inserted += 1
    return inserted


def fetch_and_ingest_gfw(
    *, aoi: AoiConfig, bronze: BronzeStore, conn: psycopg.Connection[Any]
) -> int | None:
    token = os.environ.get("GFW_API_TOKEN", "").strip()
    if not token:
        return None
    end = datetime.now(UTC) - timedelta(days=3)
    start = end - timedelta(days=7)
    with SafeHttpClient(rate_per_sec=0.3, timeout_s=25.0) as http:
        resp = http.request(
            "GET",
            GFW_EVENTS_URL,
            params={
                "datasets[0]": "public-global-encounters-events:latest",
                "start-date": start.strftime("%Y-%m-%d"),
                "end-date": end.strftime("%Y-%m-%d"),
                "limit": 50,
            },
            headers={"Authorization": f"Bearer {token}"},
        )
    return ingest_gfw_events_bytes(
        raw_bytes=resp.content,
        uri=resp.url,
        fetched_at=datetime.now(UTC),
        aoi=aoi,
        bronze=bronze,
        conn=conn,
    )
