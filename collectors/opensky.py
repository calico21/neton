"""OpenSky Network ADS-B state-vector collector -> Bronze JSON + Silver Parquet.

Live-verified anonymous endpoint (2026-12-27):
- GET https://opensky-network.org/api/states/all?lamin=..&lomin=..&lamax=..&lomax=..
- Returns HTTP 200, X-Rate-Limit-Remaining header (400 credits/day observed anonymously).
- Each element in `states` is a 17-element list:
  [0:icao24, 1:callsign, 2:origin_country, 3:time_position, 4:last_contact,
   5:lon, 6:lat, 7:baro_altitude, 8:on_ground, 9:velocity, 10:true_track,
   11:vertical_rate, 12:sensors, 13:geo_altitude, 14:squawk, 15:spi, 16:position_source]
- Optional OAuth2 token URL (OPENSKY_CLIENT_ID / OPENSKY_CLIENT_SECRET) is UNCONFIRMED
  without live client credentials.
"""

from __future__ import annotations

import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    ensure_aoi_tx,
    ensure_source_tx,
    record_schema_drift_dlq,
    upsert_artifact_tx,
    write_bronze_first,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.spatial import compute_h3_cells

OPENSKY_SOURCE_ID = "opensky_adsb"
OPENSKY_STATES_URL = "https://opensky-network.org/api/states/all"
# UNCONFIRMED live without OAuth2 credentials
OPENSKY_TOKEN_URL = (
    "https://auth.opensky-network.org/auth/realms/opensky-network/protocol/openid-connect/token"
)


@dataclass(frozen=True, slots=True)
class OpenSkySnapshotStats:
    """Counters emitted by one OpenSky snapshot ingest."""

    artifact_id: str
    artifact_deduplicated: bool
    partition_relpath: str | None
    partition_deduplicated: bool
    total_states: int = 0
    valid_rows: int = 0
    malformed_states: int = 0
    dlq_recorded: int = 0
    rate_limit_remaining: str | None = None
    http_status: int | None = None


def _epoch_to_utc(val: Any) -> datetime | None:
    if val is None:
        return None
    try:
        return datetime.fromtimestamp(float(val), tz=UTC)
    except (TypeError, ValueError, OSError):
        return None


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _opt_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s or None


def ingest_opensky_payload(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    fetch_headers: dict[str, str] | None = None,
    ingested_at: datetime | None = None,
    http_status: int | None = None,
) -> OpenSkySnapshotStats:
    """Persist OpenSky JSON to Bronze, validate strictly, and write Silver Parquet partition."""
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, b_dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=OPENSKY_SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
        fetch_headers=fetch_headers,
        knowledge_mode="live",
    )

    rate_rem = (fetch_headers or {}).get("x-rate-limit-remaining")
    rows: list[dict[str, Any]] = []
    malformed = 0
    dlq = 0
    total_states = 0

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=OPENSKY_SOURCE_ID,
            display_name="OpenSky Network ADS-B States",
            domain="transponder",
            license_tier="free_public",
            base_url=OPENSKY_STATES_URL,
            rate_limit_rpm=6,
            requires_api_key=False,
            enabled=True,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref)

        try:
            doc = json.loads(raw_bytes.decode("utf-8"))
        except Exception as exc:
            record_schema_drift_dlq(
                conn,
                source_id=OPENSKY_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="opensky_json_decode_error",
                error_message=str(exc),
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
            return OpenSkySnapshotStats(
                artifact_id=ref.artifact_id,
                artifact_deduplicated=b_dedup,
                partition_relpath=None,
                partition_deduplicated=False,
                dlq_recorded=1,
                rate_limit_remaining=rate_rem,
                http_status=http_status,
            )

        if not isinstance(doc, dict) or "time" not in doc or "states" not in doc:
            record_schema_drift_dlq(
                conn,
                source_id=OPENSKY_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="opensky_schema_drift",
                error_message="Expected JSON object containing 'time' and 'states'",
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
            return OpenSkySnapshotStats(
                artifact_id=ref.artifact_id,
                artifact_deduplicated=b_dedup,
                partition_relpath=None,
                partition_deduplicated=False,
                dlq_recorded=1,
                rate_limit_remaining=rate_rem,
                http_status=http_status,
            )

        snapshot_time = _epoch_to_utc(doc.get("time")) or fetched_at.astimezone(UTC)
        states = doc.get("states")
        if states is None:
            states = []
        if not isinstance(states, list):
            record_schema_drift_dlq(
                conn,
                source_id=OPENSKY_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="opensky_schema_drift",
                error_message="Expected 'states' to be a list or null",
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
            return OpenSkySnapshotStats(
                artifact_id=ref.artifact_id,
                artifact_deduplicated=b_dedup,
                partition_relpath=None,
                partition_deduplicated=False,
                dlq_recorded=1,
                rate_limit_remaining=rate_rem,
                http_status=http_status,
            )

        total_states = len(states)
        for st in states:
            if not isinstance(st, list) or len(st) < 17:
                malformed += 1
                continue
            icao24 = _opt_str(st[0])
            lon = _opt_float(st[5])
            lat = _opt_float(st[6])
            if (
                icao24 is None
                or lat is None
                or lon is None
                or not (-90.0 <= lat <= 90.0)
                or not (-180.0 <= lon <= 180.0)
            ):
                malformed += 1
                continue

            time_pos = _epoch_to_utc(st[3])
            last_contact = _epoch_to_utc(st[4])
            if time_pos is not None:
                ev_time = time_pos
                time_source = "time_position"
            elif last_contact is not None:
                ev_time = last_contact
                time_source = "last_contact"
            else:
                ev_time = snapshot_time
                time_source = "snapshot_time"

            cells = compute_h3_cells(lat, lon)
            rows.append(
                {
                    "icao24": icao24.lower(),
                    "callsign": _opt_str(st[1]),
                    "origin_country": _opt_str(st[2]),
                    "event_time": ev_time,
                    "time_source": time_source,
                    "last_contact": last_contact or ev_time,
                    "snapshot_time": snapshot_time,
                    "ingested_at": effective_ingested,
                    "lat": lat,
                    "lon": lon,
                    "baro_altitude_m": _opt_float(st[7]),
                    "geo_altitude_m": _opt_float(st[13]),
                    "velocity_ms": _opt_float(st[9]),
                    "true_track_deg": _opt_float(st[10]),
                    "vertical_rate_ms": _opt_float(st[11]),
                    "on_ground": bool(st[8]) if st[8] is not None else None,
                    "squawk": _opt_str(st[14]),
                    "spi": bool(st[15]) if st[15] is not None else None,
                    "position_source": int(st[16]) if st[16] is not None else None,
                    "h3_r3": cells.h3_r3,
                    "h3_r4": cells.h3_r4,
                    "h3_r5": cells.h3_r5,
                    "h3_r6": cells.h3_r6,
                    "h3_r7": cells.h3_r7,
                    "source_id": OPENSKY_SOURCE_ID,
                    "artifact_id": ref.artifact_id,
                }
            )

        if malformed > 0 and not rows and total_states > 0:
            record_schema_drift_dlq(
                conn,
                source_id=OPENSKY_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="opensky_all_states_malformed",
                error_message=f"All {malformed} state vectors failed validation",
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
            dlq = 1

        sw = silver.write_and_register(
            conn,
            dataset="opensky_states",
            source_id=OPENSKY_SOURCE_ID,
            artifact_id=ref.artifact_id,
            aoi_id=aoi.aoi_id,
            rows=rows,
            ingested_at=effective_ingested,
            metadata={"snapshot_time": snapshot_time.isoformat(), "malformed_states": malformed},
        )

    return OpenSkySnapshotStats(
        artifact_id=ref.artifact_id,
        artifact_deduplicated=b_dedup,
        partition_relpath=sw.relpath,
        partition_deduplicated=sw.deduplicated,
        total_states=total_states,
        valid_rows=len(rows),
        malformed_states=malformed,
        dlq_recorded=dlq,
        rate_limit_remaining=rate_rem,
        http_status=http_status,
    )


def _fetch_oauth_token(http: SafeHttpClient, client_id: str, client_secret: str) -> str | None:
    resp = http.request(
        "POST",
        OPENSKY_TOKEN_URL,
        data={
            "grant_type": "client_credentials",
            "client_id": client_id,
            "client_secret": client_secret,
        },
    )
    doc = json.loads(resp.content.decode("utf-8"))
    tok = doc.get("access_token") if isinstance(doc, dict) else None
    return str(tok) if tok else None


def fetch_and_ingest_opensky(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    snapshots: int = 1,
    interval_sec: float = 15.0,
    client: SafeHttpClient | None = None,
) -> list[OpenSkySnapshotStats]:
    """Fetch bounded AOI snapshots from OpenSky Network politely."""
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    params: dict[str, Any] = {
        "lamin": min_lat,
        "lomin": min_lon,
        "lamax": max_lat,
        "lomax": max_lon,
    }
    own_client = client is None
    http = client or SafeHttpClient(rate_per_sec=0.2, burst=1.0, timeout_s=20.0, max_retries=2)
    results: list[OpenSkySnapshotStats] = []
    try:
        headers: dict[str, str] = {}
        cid = os.environ.get("OPENSKY_CLIENT_ID", "").strip()
        csec = os.environ.get("OPENSKY_CLIENT_SECRET", "").strip()
        if cid and csec:
            token = _fetch_oauth_token(http, cid, csec)
            if token:
                headers["Authorization"] = f"Bearer {token}"

        for idx in range(max(1, snapshots)):
            if idx > 0 and interval_sec > 0:
                time.sleep(interval_sec)
            fetched_at = datetime.now(UTC)
            resp = http.request("GET", OPENSKY_STATES_URL, params=params, headers=headers or None)
            stats = ingest_opensky_payload(
                raw_bytes=resp.content,
                uri=resp.url,
                fetched_at=fetched_at,
                ingested_at=fetched_at,
                aoi=aoi,
                bronze=bronze,
                silver=silver,
                conn=conn,
                fetch_headers=resp.headers,
                http_status=resp.status_code,
            )
            results.append(stats)
    finally:
        if own_client:
            http.close()
    return results
