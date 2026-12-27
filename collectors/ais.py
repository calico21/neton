"""AIS Maritime collector: generic open-archive CSV importer + deprecated AISStream.io WS.

IMPORTANT (ADR-0007):
- `wss://stream.aisstream.io/v0/stream` permanently shuts down on **2026-12-31**.
- For live $0 AIS streaming, use `collectors/digitraffic_ais.py` (Finland Digitraffic Marine).
- For physical ship detection independent of AIS, use `sar/sentinel1_cfar.py`.
- The generic CSV importer (`ingest_ais_csv`) remains active for open historical archives.
"""

from __future__ import annotations

import asyncio
import csv
import io
import json
import os
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import websockets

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

AIS_STREAM_SOURCE_ID = "ais_stream"
AIS_ARCHIVE_SOURCE_ID = "ais_archive"
AISSTREAM_WS_URL = "wss://stream.aisstream.io/v0/stream"

DEFAULT_CSV_COLUMNS = {
    "mmsi": "MMSI",
    "event_time": "BaseDateTime",
    "lat": "LAT",
    "lon": "LON",
    "sog_kn": "SOG",
    "cog_deg": "COG",
    "true_heading_deg": "Heading",
    "ship_name": "VesselName",
    "nav_status": "Status",
}


@dataclass(frozen=True, slots=True)
class AisIngestStats:
    """Counters for one AIS JSONL or CSV ingest."""

    source_id: str
    artifact_id: str
    artifact_deduplicated: bool
    position_rows: int = 0
    static_rows: int = 0
    dropped_invalid: int = 0
    dlq_recorded: int = 0
    positions_relpath: str | None = None
    static_relpath: str | None = None


def _is_valid_lat_lon(lat: float | None, lon: float | None) -> bool:
    # Reject AIS sentinel values (lat=91, lon=181) and out-of-range coordinates.
    if lat is None or lon is None:
        return False
    return -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0


def _is_valid_mmsi(raw: Any) -> str | None:
    if raw is None:
        return None
    s = str(raw).strip()
    if s.isdigit() and 7 <= len(s) <= 9:
        return s
    return None


def _opt_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _opt_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(float(val))
    except (TypeError, ValueError):
        return None


def _parse_ais_time(raw: Any, fallback: datetime) -> datetime:
    if isinstance(raw, str) and raw.strip():
        s = raw.strip()
        if s.endswith(" UTC"):
            s = s[:-4].strip()
        s = s.replace("Z", "+00:00")
        for candidate in (s, s.replace(" +", "+").replace(" -", "-")):
            try:
                dt = datetime.fromisoformat(candidate)
                return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
            except ValueError:
                continue
    return fallback.astimezone(UTC)


def ingest_aisstream_jsonl(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> AisIngestStats:
    """Persist raw AISStream JSONL batch to Bronze, filter invalid coords, write Silver Parquet."""
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, b_dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=AIS_STREAM_SOURCE_ID,
        uri=uri,
        content_type="application/x-ndjson",
        fetched_at=fetched_at,
        knowledge_mode="live",
    )

    pos_rows: list[dict[str, Any]] = []
    static_rows: list[dict[str, Any]] = []
    dropped = 0
    dlq = 0

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=AIS_STREAM_SOURCE_ID,
            display_name="AISStream.io Live Coastal AIS",
            domain="transponder",
            license_tier="free_key_gated",
            base_url=AISSTREAM_WS_URL,
            rate_limit_rpm=None,
            requires_api_key=True,
            enabled=True,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref)

        for idx, line in enumerate(
            raw_bytes.decode("utf-8", errors="replace").splitlines(), start=1
        ):
            if not line.strip():
                continue
            try:
                msg = json.loads(line)
            except Exception as exc:
                record_schema_drift_dlq(
                    conn,
                    source_id=AIS_STREAM_SOURCE_ID,
                    artifact_id=ref.artifact_id,
                    error_class="ais_jsonl_decode_error",
                    error_message=str(exc),
                    raw_snippet=line[:512],
                    context={"line_no": idx},
                )
                dlq += 1
                dropped += 1
                continue

            if not isinstance(msg, dict):
                dropped += 1
                continue
            meta = msg.get("MetaData") or {}
            body = msg.get("Message") or {}
            mtype = str(msg.get("MessageType") or "")
            mmsi = _is_valid_mmsi(meta.get("MMSI"))
            ev_time = _parse_ais_time(meta.get("time_utc"), fetched_at)

            if mtype == "PositionReport":
                rep = body.get("PositionReport") if isinstance(body, dict) else None
                if not isinstance(rep, dict) or mmsi is None:
                    dropped += 1
                    continue
                lat = _opt_float(rep.get("Latitude", meta.get("latitude")))
                lon = _opt_float(rep.get("Longitude", meta.get("longitude")))
                if not _is_valid_lat_lon(lat, lon):
                    dropped += 1
                    continue
                assert lat is not None and lon is not None
                cells = compute_h3_cells(lat, lon)
                hdg = _opt_float(rep.get("TrueHeading"))
                if hdg is not None and hdg >= 360.0:
                    hdg = None
                pos_rows.append(
                    {
                        "mmsi": mmsi,
                        "ship_name": str(meta.get("ShipName") or "").strip() or None,
                        "event_time": ev_time,
                        "ingested_at": effective_ingested,
                        "lat": lat,
                        "lon": lon,
                        "sog_kn": _opt_float(rep.get("Sog")),
                        "cog_deg": _opt_float(rep.get("Cog")),
                        "true_heading_deg": hdg,
                        "nav_status": _opt_int(rep.get("NavigationalStatus")),
                        "h3_r3": cells.h3_r3,
                        "h3_r4": cells.h3_r4,
                        "h3_r5": cells.h3_r5,
                        "h3_r6": cells.h3_r6,
                        "h3_r7": cells.h3_r7,
                        "source_id": AIS_STREAM_SOURCE_ID,
                        "artifact_id": ref.artifact_id,
                    }
                )
            elif mtype == "ShipStaticData":
                sd = body.get("ShipStaticData") if isinstance(body, dict) else None
                if not isinstance(sd, dict) or mmsi is None:
                    dropped += 1
                    continue
                dim = sd.get("Dimension") or {}
                imo_raw = sd.get("ImoNumber")
                imo = str(imo_raw) if imo_raw and int(imo_raw) > 0 else None
                static_rows.append(
                    {
                        "mmsi": mmsi,
                        "imo": imo,
                        "callsign": str(sd.get("CallSign") or "").strip() or None,
                        "ship_name": str(sd.get("Name") or meta.get("ShipName") or "").strip()
                        or None,
                        "ship_type": _opt_int(sd.get("Type")),
                        "destination": str(sd.get("Destination") or "").strip() or None,
                        "dim_a_m": _opt_int(dim.get("A")),
                        "dim_b_m": _opt_int(dim.get("B")),
                        "dim_c_m": _opt_int(dim.get("C")),
                        "dim_d_m": _opt_int(dim.get("D")),
                        "event_time": ev_time,
                        "ingested_at": effective_ingested,
                        "source_id": AIS_STREAM_SOURCE_ID,
                        "artifact_id": ref.artifact_id,
                    }
                )

        pos_rel: str | None = None
        stat_rel: str | None = None
        if pos_rows:
            pos_rel = silver.write_and_register(
                conn,
                dataset="ais_positions",
                source_id=AIS_STREAM_SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=pos_rows,
                ingested_at=effective_ingested,
            ).relpath
        if static_rows:
            stat_rel = silver.write_and_register(
                conn,
                dataset="ais_static",
                source_id=AIS_STREAM_SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=static_rows,
                ingested_at=effective_ingested,
            ).relpath

    return AisIngestStats(
        source_id=AIS_STREAM_SOURCE_ID,
        artifact_id=ref.artifact_id,
        artifact_deduplicated=b_dedup,
        position_rows=len(pos_rows),
        static_rows=len(static_rows),
        dropped_invalid=dropped,
        dlq_recorded=dlq,
        positions_relpath=pos_rel,
        static_relpath=stat_rel,
    )


def ingest_ais_csv(
    *,
    csv_path: Path,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    column_map: dict[str, str] | None = None,
    ingested_at: datetime | None = None,
) -> AisIngestStats:
    """Generic open-archive AIS CSV importer (e.g., MarineCadastre/DMA style) -> Bronze + Silver."""
    raw_bytes = csv_path.read_bytes()
    fetched_at = datetime.now(UTC)
    effective_ingested = (ingested_at or fetched_at).astimezone(UTC)
    cmap = {**DEFAULT_CSV_COLUMNS, **(column_map or {})}

    ref, b_dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=AIS_ARCHIVE_SOURCE_ID,
        uri=f"file://{csv_path.resolve()}",
        content_type="text/csv",
        fetched_at=fetched_at,
        knowledge_mode="backfill_synthetic_tk",
    )

    pos_rows: list[dict[str, Any]] = []
    dropped = 0
    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=AIS_ARCHIVE_SOURCE_ID,
            display_name="Open Coastal AIS CSV Archive",
            domain="transponder",
            license_tier="free_public",
            base_url=None,
            rate_limit_rpm=None,
            requires_api_key=False,
            enabled=True,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref)

        reader = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8", errors="replace")))
        for row in reader:
            mmsi = _is_valid_mmsi(row.get(cmap["mmsi"]))
            lat = _opt_float(row.get(cmap["lat"]))
            lon = _opt_float(row.get(cmap["lon"]))
            if mmsi is None or not _is_valid_lat_lon(lat, lon):
                dropped += 1
                continue
            assert lat is not None and lon is not None
            ev_time = _parse_ais_time(row.get(cmap["event_time"]), fetched_at)
            cells = compute_h3_cells(lat, lon)
            hdg = _opt_float(row.get(cmap["true_heading_deg"]))
            if hdg is not None and hdg >= 360.0:
                hdg = None
            pos_rows.append(
                {
                    "mmsi": mmsi,
                    "ship_name": (row.get(cmap["ship_name"]) or "").strip() or None,
                    "event_time": ev_time,
                    "ingested_at": effective_ingested,
                    "lat": lat,
                    "lon": lon,
                    "sog_kn": _opt_float(row.get(cmap["sog_kn"])),
                    "cog_deg": _opt_float(row.get(cmap["cog_deg"])),
                    "true_heading_deg": hdg,
                    "nav_status": _opt_int(row.get(cmap["nav_status"])),
                    "h3_r3": cells.h3_r3,
                    "h3_r4": cells.h3_r4,
                    "h3_r5": cells.h3_r5,
                    "h3_r6": cells.h3_r6,
                    "h3_r7": cells.h3_r7,
                    "source_id": AIS_ARCHIVE_SOURCE_ID,
                    "artifact_id": ref.artifact_id,
                }
            )

        pos_rel: str | None = None
        if pos_rows:
            pos_rel = silver.write_and_register(
                conn,
                dataset="ais_positions",
                source_id=AIS_ARCHIVE_SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=pos_rows,
                ingested_at=effective_ingested,
            ).relpath

    return AisIngestStats(
        source_id=AIS_ARCHIVE_SOURCE_ID,
        artifact_id=ref.artifact_id,
        artifact_deduplicated=b_dedup,
        position_rows=len(pos_rows),
        dropped_invalid=dropped,
        positions_relpath=pos_rel,
    )


async def _collect_aisstream_lines(
    api_key: str,
    aoi: AoiConfig,
    *,
    duration_sec: int,
    max_messages: int,
    max_bytes: int,
) -> list[str]:
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    sub = {
        "APIKey": api_key,
        "BoundingBoxes": [[[min_lat, min_lon], [max_lat, max_lon]]],
        "FilterMessageTypes": ["PositionReport", "ShipStaticData"],
    }
    lines: list[str] = []
    total_bytes = 0
    deadline = time.monotonic() + duration_sec
    async with websockets.connect(AISSTREAM_WS_URL, open_timeout=15) as ws:
        await ws.send(json.dumps(sub))
        while time.monotonic() < deadline and len(lines) < max_messages and total_bytes < max_bytes:
            remaining = max(0.5, deadline - time.monotonic())
            try:
                msg = await asyncio.wait_for(ws.recv(), timeout=remaining)
            except TimeoutError:
                break
            text = msg.decode("utf-8", errors="replace") if isinstance(msg, bytes) else msg
            total_bytes += len(text.encode("utf-8"))
            lines.append(text.strip())
    return lines


def ingest_ais_parquet(
    *,
    parquet_path: Path,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> AisIngestStats:
    """Open-archive AIS Parquet importer (MarineCadastre/DMA style) -> Bronze + Silver."""
    import pyarrow.parquet as pq

    raw_bytes = parquet_path.read_bytes()
    fetched_at = datetime.now(UTC)
    eff_tk = (ingested_at or fetched_at).astimezone(UTC)
    ref, b_dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=AIS_ARCHIVE_SOURCE_ID,
        uri=f"file://{parquet_path.resolve()}",
        content_type="application/vnd.apache.parquet",
        fetched_at=fetched_at,
        knowledge_mode="backfill_synthetic_tk",
    )
    table = pq.read_table(parquet_path)
    pos_rows: list[dict[str, Any]] = []
    dropped = 0
    for rec in table.to_pylist():
        mmsi = _is_valid_mmsi(rec.get("MMSI") or rec.get("mmsi"))
        lat = _opt_float(rec.get("LAT") if "LAT" in rec else rec.get("lat"))
        lon = _opt_float(rec.get("LON") if "LON" in rec else rec.get("lon"))
        if mmsi is None or not _is_valid_lat_lon(lat, lon):
            dropped += 1
            continue
        assert lat is not None and lon is not None
        ev_time = _parse_ais_time(rec.get("BaseDateTime") or rec.get("event_time"), fetched_at)
        cells = compute_h3_cells(lat, lon)
        pos_rows.append(
            {
                "mmsi": mmsi,
                "ship_name": str(rec.get("VesselName") or rec.get("ship_name") or "").strip() or None,
                "event_time": ev_time,
                "ingested_at": eff_tk,
                "lat": lat,
                "lon": lon,
                "sog_kn": _opt_float(rec.get("SOG") if "SOG" in rec else rec.get("sog_kn")),
                "cog_deg": _opt_float(rec.get("COG") if "COG" in rec else rec.get("cog_deg")),
                "true_heading_deg": _opt_float(rec.get("Heading") if "Heading" in rec else rec.get("true_heading_deg")),
                "nav_status": _opt_int(rec.get("Status") if "Status" in rec else rec.get("nav_status")),
                "h3_r3": cells.h3_r3,
                "h3_r4": cells.h3_r4,
                "h3_r5": cells.h3_r5,
                "h3_r6": cells.h3_r6,
                "h3_r7": cells.h3_r7,
                "source_id": AIS_ARCHIVE_SOURCE_ID,
                "artifact_id": ref.artifact_id,
            }
        )
    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=AIS_ARCHIVE_SOURCE_ID,
            display_name="Open Coastal AIS Parquet Archive",
            domain="transponder",
            license_tier="free_public",
            base_url=None,
            rate_limit_rpm=None,
            requires_api_key=False,
            enabled=True,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref)
        pos_rel: str | None = None
        if pos_rows:
            pos_rel = silver.write_and_register(
                conn,
                dataset="ais_positions",
                source_id=AIS_ARCHIVE_SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=pos_rows,
                ingested_at=eff_tk,
            ).relpath
    return AisIngestStats(
        source_id=AIS_ARCHIVE_SOURCE_ID,
        artifact_id=ref.artifact_id,
        artifact_deduplicated=b_dedup,
        position_rows=len(pos_rows),
        dropped_invalid=dropped,
        positions_relpath=pos_rel,
    )


def fetch_and_ingest_aisstream(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    duration_sec: int = 30,
    max_messages: int = 2000,
    max_bytes: int = 8 * 1024 * 1024,
    api_key: str | None = None,
) -> AisIngestStats | None:
    """Connect to AISStream.io WebSocket briefly; deprecated (SUNSET 2026-12-31)."""
    import logging

    logging.getLogger(__name__).warning(
        "SUNSET (2026-12-31): stream.aisstream.io is shutting down; use collectors/maritime/open_waters.py or digitraffic.py."
    )
    key = (api_key if api_key is not None else os.environ.get("AISSTREAM_API_KEY", "")).strip()
    if not key:
        return None
    fetched_at = datetime.now(UTC)
    lines = asyncio.run(
        _collect_aisstream_lines(
            key, aoi, duration_sec=duration_sec, max_messages=max_messages, max_bytes=max_bytes
        )
    )
    raw_bytes = ("\n".join(lines) + ("\n" if lines else "")).encode("utf-8")
    return ingest_aisstream_jsonl(
        raw_bytes=raw_bytes,
        uri=AISSTREAM_WS_URL,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=conn,
    )
