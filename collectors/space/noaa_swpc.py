"""NOAA SWPC Space Weather collector (planetary Kp index & geomagnetic alerts).

Critical false-positive filter for GPSJam: when Kp >= 5, fusion suppresses `ew_jamming_candidate`.
"""

from __future__ import annotations

import json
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
from collectors.core.multidomain import (
    insert_feed_item_tx,
    parse_iso_utc,
    safe_float,
    sync_source_from_registry_tx,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "noaa_swpc"
KP_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"


def kp_storm_level(kp: float) -> str:
    if kp >= 9:
        return "G5"
    if kp >= 8:
        return "G4"
    if kp >= 7:
        return "G3"
    if kp >= 6:
        return "G2"
    if kp >= 5:
        return "G1"
    return "G0"


def ingest_swpc_kp_json(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> tuple[int, float]:
    eff_tk = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    arr = json.loads(raw_bytes.decode("utf-8"))
    rows: list[dict[str, Any]] = []
    max_kp = 0.0
    storm_events = 0

    for item in arr if isinstance(arr, list) else []:
        if isinstance(item, list):
            if len(item) < 3 or item[0] == "time_tag":
                continue
            t_raw, kp_raw, a_raw = item[0], item[1], item[2]
        elif isinstance(item, dict):
            t_raw, kp_raw, a_raw = item.get("time_tag"), item.get("Kp"), item.get("a_running")
        else:
            continue
        kp = safe_float(kp_raw)
        if kp is None:
            continue
        ev_t = parse_iso_utc(t_raw, fetched_at)
        lvl = kp_storm_level(kp)
        max_kp = max(max_kp, kp)
        rows.append(
            {
                "event_time": ev_t,
                "ingested_at": eff_tk,
                "kp_index": kp,
                "a_running": safe_float(a_raw),
                "solar_flux_f107": None,
                "storm_level": lvl,
                "source_id": SOURCE_ID,
                "artifact_id": ref.artifact_id,
            }
        )

    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        if rows:
            silver.write_and_register(
                conn,
                dataset="space_weather",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=rows,
                ingested_at=eff_tk,
            )
            latest = rows[-1]
            insert_feed_item_tx(
                conn,
                logical_key=f"swpc:kp:{latest['event_time'].isoformat()}",
                source_id=SOURCE_ID,
                domain="space",
                severity="high" if latest["kp_index"] >= 5 else "info",
                title=f"NOAA SWPC Kp={latest['kp_index']:.2f} ({latest['storm_level']})",
                summary="Planetary geomagnetic K-index; Kp>=5 suppresses GPSJam EW false positives.",
                url="https://www.swpc.noaa.gov",
                tags=["space_weather", "kp", latest["storm_level"]],
                source_event_time=latest["event_time"],
                metadata={"kp_index": latest["kp_index"], "storm_level": latest["storm_level"]},
                artifact_id=ref.artifact_id,
                ingested_at=eff_tk,
            )
            for r in rows[-8:]:
                if r["kp_index"] >= 5.0:
                    outcome, _ = insert_event_versioned_tx(
                        conn,
                        logical_key=f"swpc:storm:{r['event_time'].isoformat()}",
                        source_id=SOURCE_ID,
                        source_record_id=r["event_time"].isoformat(),
                        aoi_id=None,
                        event_type="geomagnetic_storm",
                        severity=min(100, int(r["kp_index"] * 12)),
                        confidence=0.95,
                        event_time=r["event_time"],
                        source_event_time=r["event_time"].isoformat(),
                        time_precision="hour",
                        valid_from=r["event_time"],
                        valid_to=r["event_time"] + timedelta(hours=3),
                        ingested_at=eff_tk,
                        knowledge_mode="live",
                        lat=None,
                        lon=None,
                        geo_precision="unknown",
                        geo_radius_m=None,
                        summary=f"Geomagnetic storm {r['storm_level']} (Kp={r['kp_index']:.2f})",
                        payload={"kp_index": r["kp_index"], "storm_level": r["storm_level"]},
                        artifact_id=ref.artifact_id,
                        provenance_locator={"kp_url": KP_URL},
                    )
                    if outcome == "inserted":
                        storm_events += 1
    return len(rows) + storm_events, max_kp


def fetch_and_ingest_noaa_swpc(
    *, aoi: AoiConfig, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> tuple[int, float]:
    with SafeHttpClient(rate_per_sec=1.0, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", KP_URL)
    return ingest_swpc_kp_json(
        raw_bytes=resp.content,
        uri=KP_URL,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=conn,
    )
