"""Open Waters AIS collector — replacement for stream.aisstream.io (sunset 2026-12-31).

Supports:
- Native anonymous WebSocket `wss://ais.openwaters.io/v1/stream` (~2 streams / 20 msg/s)
- Drop-in AISStream-compatible `wss://ais.openwaters.io/v0/stream` (optional token)
- Bounded duration/message capture -> Bronze JSONL -> Silver `ais_positions` / `ais_static`
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg
import websockets

from collectors.core.ingest import ensure_aoi_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import (
    parse_iso_utc,
    safe_float,
    safe_int,
    sync_source_from_registry_tx,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.spatial import compute_h3_cells

SOURCE_ID = "open_waters_ais"
OPEN_WATERS_WS_V1 = "wss://ais.openwaters.io/v1/stream"
OPEN_WATERS_WS_V0 = "wss://ais.openwaters.io/v0/stream"


@dataclass(frozen=True, slots=True)
class OpenWatersStats:
    artifact_id: str
    position_rows: int
    static_rows: int
    dropped: int


def ingest_open_waters_jsonl(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> OpenWatersStats:
    """Parse Open Waters v1 or v0-compat JSONL messages into Silver Parquet."""
    eff_tk = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=SOURCE_ID,
        uri=uri,
        content_type="application/x-ndjson",
        fetched_at=fetched_at,
        knowledge_mode="live",
    )
    pos_rows: list[dict[str, Any]] = []
    stat_rows: list[dict[str, Any]] = []
    dropped = 0

    for line in raw_bytes.decode("utf-8", errors="replace").splitlines():
        if not line.strip():
            continue
        try:
            msg = json.loads(line)
        except json.JSONDecodeError:
            dropped += 1
            continue
        if not isinstance(msg, dict):
            dropped += 1
            continue

        # Handle both v0 AISStream-compatible envelope and flat v1 native envelope.
        if "MetaData" in msg and "Message" in msg:
            meta = msg.get("MetaData") or {}
            body = msg.get("Message") or {}
            mtype = str(msg.get("MessageType") or "")
            mmsi = str(meta.get("MMSI") or "").strip()
            ev_t = parse_iso_utc(meta.get("time_utc"), fetched_at)
            if mtype == "PositionReport" and isinstance(body.get("PositionReport"), dict):
                rep = body["PositionReport"]
                lat = safe_float(rep.get("Latitude", meta.get("latitude")))
                lon = safe_float(rep.get("Longitude", meta.get("longitude")))
                if (
                    lat is None
                    or lon is None
                    or not (-90 <= lat <= 90 and -180 <= lon <= 180)
                    or not mmsi.isdigit()
                ):
                    dropped += 1
                    continue
                c = compute_h3_cells(lat, lon)
                hdg = safe_float(rep.get("TrueHeading"))
                pos_rows.append(
                    {
                        "mmsi": mmsi,
                        "ship_name": str(meta.get("ShipName") or "").strip() or None,
                        "event_time": ev_t,
                        "ingested_at": eff_tk,
                        "lat": lat,
                        "lon": lon,
                        "sog_kn": safe_float(rep.get("Sog")),
                        "cog_deg": safe_float(rep.get("Cog")),
                        "true_heading_deg": hdg if (hdg is not None and 0 <= hdg < 360) else None,
                        "nav_status": safe_int(rep.get("NavigationalStatus")),
                        "h3_r3": c.h3_r3,
                        "h3_r4": c.h3_r4,
                        "h3_r5": c.h3_r5,
                        "h3_r6": c.h3_r6,
                        "h3_r7": c.h3_r7,
                        "source_id": SOURCE_ID,
                        "artifact_id": ref.artifact_id,
                    }
                )
            elif mtype == "ShipStaticData" and isinstance(body.get("ShipStaticData"), dict):
                sd = body["ShipStaticData"]
                if not mmsi.isdigit():
                    dropped += 1
                    continue
                dim = sd.get("Dimension") or {}
                imo_v = safe_int(sd.get("ImoNumber"))
                stat_rows.append(
                    {
                        "mmsi": mmsi,
                        "imo": str(imo_v) if imo_v and imo_v > 0 else None,
                        "callsign": str(sd.get("CallSign") or "").strip() or None,
                        "ship_name": str(sd.get("Name") or meta.get("ShipName") or "").strip()
                        or None,
                        "ship_type": safe_int(sd.get("Type")),
                        "destination": str(sd.get("Destination") or "").strip() or None,
                        "dim_a_m": safe_int(dim.get("A")),
                        "dim_b_m": safe_int(dim.get("B")),
                        "dim_c_m": safe_int(dim.get("C")),
                        "dim_d_m": safe_int(dim.get("D")),
                        "event_time": ev_t,
                        "ingested_at": eff_tk,
                        "source_id": SOURCE_ID,
                        "artifact_id": ref.artifact_id,
                    }
                )
            continue

        # Native v1 flat envelope
        mmsi = str(msg.get("mmsi") or msg.get("MMSI") or "").strip()
        lat = safe_float(msg.get("lat", msg.get("latitude")))
        lon = safe_float(msg.get("lon", msg.get("longitude")))
        if (
            lat is None
            or lon is None
            or not (-90 <= lat <= 90 and -180 <= lon <= 180)
            or not mmsi.isdigit()
        ):
            dropped += 1
            continue
        ev_t = parse_iso_utc(msg.get("timestamp", msg.get("ts")), fetched_at)
        c = compute_h3_cells(lat, lon)
        hdg = safe_float(msg.get("heading", msg.get("true_heading")))
        pos_rows.append(
            {
                "mmsi": mmsi,
                "ship_name": str(msg.get("name") or msg.get("ship_name") or "").strip() or None,
                "event_time": ev_t,
                "ingested_at": eff_tk,
                "lat": lat,
                "lon": lon,
                "sog_kn": safe_float(msg.get("sog")),
                "cog_deg": safe_float(msg.get("cog")),
                "true_heading_deg": hdg if (hdg is not None and 0 <= hdg < 360) else None,
                "nav_status": safe_int(msg.get("nav_status", msg.get("status"))),
                "h3_r3": c.h3_r3,
                "h3_r4": c.h3_r4,
                "h3_r5": c.h3_r5,
                "h3_r6": c.h3_r6,
                "h3_r7": c.h3_r7,
                "source_id": SOURCE_ID,
                "artifact_id": ref.artifact_id,
            }
        )

    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        if pos_rows:
            silver.write_and_register(
                conn,
                dataset="ais_positions",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=pos_rows,
                ingested_at=eff_tk,
            )
        if stat_rows:
            silver.write_and_register(
                conn,
                dataset="ais_static",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=stat_rows,
                ingested_at=eff_tk,
            )
    return OpenWatersStats(
        artifact_id=ref.artifact_id,
        position_rows=len(pos_rows),
        static_rows=len(stat_rows),
        dropped=dropped,
    )


async def _capture_stream(
    aoi: AoiConfig, *, duration_sec: int, max_messages: int, token: str | None
) -> tuple[str, list[str]]:
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    url = OPEN_WATERS_WS_V0 if token else OPEN_WATERS_WS_V1
    if token:
        sub: dict[str, Any] = {
            "APIKey": token,
            "BoundingBoxes": [[[min_lat, min_lon], [max_lat, max_lon]]],
            "FilterMessageTypes": ["PositionReport", "ShipStaticData"],
        }
    else:
        # Native Open Waters v1 protocol (anon limit: area <= 100 sq deg).
        sub = {
            "type": "subscribe",
            "bbox": [[min_lat, min_lon, max_lat, max_lon]],
        }
    lines: list[str] = []
    deadline = time.monotonic() + duration_sec
    async with websockets.connect(url, open_timeout=10) as ws:
        await ws.send(json.dumps(sub))
        while time.monotonic() < deadline and len(lines) < max_messages:
            rem = max(0.5, deadline - time.monotonic())
            try:
                raw = await asyncio.wait_for(ws.recv(), timeout=rem)
            except TimeoutError:
                break
            txt = raw.decode("utf-8", errors="replace") if isinstance(raw, bytes) else raw
            if txt.strip():
                lines.append(txt.strip())
    return url, lines


def fetch_and_ingest_open_waters(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    duration_sec: int = 8,
    max_messages: int = 200,
) -> OpenWatersStats:
    token = os.environ.get("OPEN_WATERS_AIS_TOKEN", "").strip() or None
    fetched_at = datetime.now(UTC)
    url, lines = asyncio.run(
        _capture_stream(aoi, duration_sec=duration_sec, max_messages=max_messages, token=token)
    )
    payload = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    return ingest_open_waters_jsonl(
        raw_bytes=payload,
        uri=url,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=conn,
    )
