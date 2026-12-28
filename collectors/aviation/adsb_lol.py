"""adsb.lol Military (/v2/mil) + AOI Point/Radius ADS-B collector (ODbL 1.0)."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import ensure_aoi_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import safe_float, safe_int, sync_source_from_registry_tx
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.spatial import compute_h3_cells

SOURCE_ID = "adsb_lol"
BASE_URL = "https://api.adsb.lol"


@dataclass(frozen=True, slots=True)
class AdsbLolStats:
    artifact_id: str
    rows_written: int
    military_count: int


def _parse_aircraft_rows(
    doc: dict[str, Any],
    *,
    is_mil_feed: bool,
    source_id: str,
    artifact_id: str,
    fetched_at: datetime,
    ingested_at: datetime,
) -> list[dict[str, Any]]:
    now_raw = safe_float(doc.get("now"))
    base_ts = (
        datetime.fromtimestamp(now_raw / 1000.0 if now_raw > 1e12 else now_raw, tz=UTC)
        if now_raw
        else fetched_at.astimezone(UTC)
    )
    rows: list[dict[str, Any]] = []
    for ac in doc.get("ac") or []:
        if not isinstance(ac, dict):
            continue
        hex_id = str(ac.get("hex") or "").strip().lower()
        lat = safe_float(ac.get("lat"))
        lon = safe_float(ac.get("lon"))
        if (
            not hex_id
            or lat is None
            or lon is None
            or not (-90 <= lat <= 90 and -180 <= lon <= 180)
        ):
            continue
        db_flags = safe_int(ac.get("dbFlags")) or 0
        is_mil = is_mil_feed or bool(db_flags & 1)
        c = compute_h3_cells(lat, lon)
        alt_baro = ac.get("alt_baro")
        alt_b = 0.0 if alt_baro == "ground" else safe_float(alt_baro)
        rows.append(
            {
                "icao24": hex_id,
                "callsign": str(ac.get("flight") or "").strip() or None,
                "registration": str(ac.get("r") or "").strip() or None,
                "aircraft_type": str(ac.get("t") or "").strip() or None,
                "category": str(ac.get("category") or "").strip() or None,
                "is_military": is_mil,
                "event_time": base_ts,
                "ingested_at": ingested_at.astimezone(UTC),
                "lat": lat,
                "lon": lon,
                "alt_baro_ft": alt_b,
                "alt_geom_ft": safe_float(ac.get("alt_geom")),
                "gs_kn": safe_float(ac.get("gs")),
                "track_deg": safe_float(ac.get("track")),
                "squawk": str(ac.get("squawk") or "").strip() or None,
                "nic": safe_int(ac.get("nic")),
                "nac_p": safe_int(ac.get("nac_p")),
                "h3_r3": c.h3_r3,
                "h3_r4": c.h3_r4,
                "h3_r5": c.h3_r5,
                "h3_r6": c.h3_r6,
                "h3_r7": c.h3_r7,
                "source_id": source_id,
                "artifact_id": artifact_id,
            }
        )
    return rows


def ingest_adsb_lol_json(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    is_mil_feed: bool = True,
    ingested_at: datetime | None = None,
) -> AdsbLolStats:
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
    rows = _parse_aircraft_rows(
        doc,
        is_mil_feed=is_mil_feed,
        source_id=SOURCE_ID,
        artifact_id=ref.artifact_id,
        fetched_at=fetched_at,
        ingested_at=eff_tk,
    )
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        if rows:
            silver.write_and_register(
                conn,
                dataset="adsb_states",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=rows,
                ingested_at=eff_tk,
            )
    return AdsbLolStats(
        artifact_id=ref.artifact_id,
        rows_written=len(rows),
        military_count=sum(1 for r in rows if r["is_military"]),
    )


def fetch_and_ingest_adsb_lol(
    *, aoi: AoiConfig, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> AdsbLolStats:
    headers: dict[str, str] = {}
    key = os.environ.get("ADSB_LOL_KEY", "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", f"{BASE_URL}/v2/mil", headers=headers)
    return ingest_adsb_lol_json(
        raw_bytes=resp.content,
        uri=f"{BASE_URL}/v2/mil",
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=conn,
        is_mil_feed=True,
    )


def fetch_and_ingest_adsb_lol_point(
    *,
    lat: float,
    lon: float,
    dist_nm: int = 250,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
) -> AdsbLolStats:
    """Fetch regional civil + military ADS-B traffic within dist_nm (max 250 NM)."""
    radius = max(1, min(250, int(dist_nm)))
    uri = f"{BASE_URL}/v2/point/{lat:.4f}/{lon:.4f}/{radius}"
    headers: dict[str, str] = {}
    key = os.environ.get("ADSB_LOL_KEY", "").strip()
    if key:
        headers["Authorization"] = f"Bearer {key}"
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", uri, headers=headers)
    return ingest_adsb_lol_json(
        raw_bytes=resp.content,
        uri=uri,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        silver=silver,
        conn=conn,
        is_mil_feed=False,
    )
