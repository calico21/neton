"""Deterministic track-to-event promotion & DuckDB<->PostgreSQL spatial join helper.

Reads ONLY committed Silver partitions via `SilverStore.query_at(..., t_k=as_of_tk)`.
Does NOT flood PostgreSQL `events` with raw pings.
"""

from __future__ import annotations

import itertools
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row

from collectors.core.ingest import insert_event_versioned_tx
from lake.silver import SilverDataset, SilverStore
from pipeline.spatial import grid_disk_ids, haversine_m

EMERGENCY_SQUAWKS = {
    "7500": "ADS-B hijacking squawk 7500",
    "7600": "ADS-B radio-failure squawk 7600",
    "7700": "ADS-B emergency squawk 7700",
}


@dataclass(frozen=True, slots=True)
class PromotionStats:
    """Counts of notable track anomalies promoted to PostgreSQL `events`."""

    squawk_events_inserted: int = 0
    port_presence_events_inserted: int = 0
    ais_gap_events_inserted: int = 0


def promote_opensky_squawk_anomalies(
    conn: psycopg.Connection[Any],
    silver: SilverStore,
    *,
    aoi_id: str,
    as_of_tk: datetime,
) -> int:
    """Promote emergency ADS-B squawks (7500/7600/7700) into idempotent PostgreSQL events."""
    rows = silver.query_at(conn, dataset="opensky_states", t_k=as_of_tk, aoi_id=aoi_id)
    inserted = 0
    for r in rows:
        squawk = str(r.get("squawk") or "").strip()
        if squawk not in EMERGENCY_SQUAWKS:
            continue
        ev_time: datetime = r["event_time"]
        if ev_time.tzinfo is None:
            ev_time = ev_time.replace(tzinfo=UTC)
        icao24 = str(r["icao24"])
        bucket_min = ev_time.strftime("%Y%m%d%H%M")
        logical_key = f"opensky:squawk:{icao24}:{squawk}:{bucket_min}"
        outcome, _ = insert_event_versioned_tx(
            conn,
            logical_key=logical_key,
            source_id=str(r["source_id"]),
            source_record_id=f"{icao24}:{squawk}:{bucket_min}",
            aoi_id=aoi_id,
            event_type="adsb_anomaly",
            severity=90 if squawk == "7700" else 85,
            confidence=0.95,
            event_time=ev_time,
            source_event_time=ev_time.isoformat(),
            time_precision="exact",
            valid_from=ev_time,
            valid_to=ev_time + timedelta(minutes=15),
            ingested_at=r["ingested_at"].replace(tzinfo=UTC)
            if r["ingested_at"].tzinfo is None
            else r["ingested_at"],
            knowledge_mode="live",
            lat=float(r["lat"]),
            lon=float(r["lon"]),
            geo_precision="point",
            geo_radius_m=None,
            summary=f"{EMERGENCY_SQUAWKS[squawk]} ({icao24} / {r.get('callsign') or 'n/a'})",
            payload={
                "icao24": icao24,
                "callsign": r.get("callsign"),
                "squawk": squawk,
                "baro_altitude_m": r.get("baro_altitude_m"),
                "velocity_ms": r.get("velocity_ms"),
            },
            artifact_id=str(r["artifact_id"]),
            provenance_locator={"dataset": "opensky_states", "icao24": icao24, "squawk": squawk},
        )
        if outcome == "inserted":
            inserted += 1
    return inserted


def detect_and_promote_ais_port_and_gaps(
    conn: psycopg.Connection[Any],
    silver: SilverStore,
    *,
    aoi_id: str,
    as_of_tk: datetime,
    gap_threshold_min: int = 45,
) -> tuple[int, int]:
    """Promote stationary port presence and AIS tracking gaps strictly from Silver at as_of_tk."""
    rows = silver.query_at(conn, dataset="ais_positions", t_k=as_of_tk, aoi_id=aoi_id)
    if not rows:
        return 0, 0

    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT entity_id, entity_type, canonical_name, h3_r5, lat, lon
            FROM entities
            WHERE aoi_id = %s AND entity_type IN ('port', 'chokepoint') AND h3_r5 IS NOT NULL
            """,
            (aoi_id,),
        )
        ports = cur.fetchall()

    port_by_cell: dict[int, list[dict[str, Any]]] = {}
    for p in ports:
        for cell in grid_disk_ids(int(p["h3_r5"]), k=1):
            port_by_cell.setdefault(cell, []).append(p)

    port_inserted = 0
    gap_inserted = 0
    by_mmsi: dict[str, list[dict[str, Any]]] = {}

    for r in rows:
        mmsi = str(r["mmsi"])
        by_mmsi.setdefault(mmsi, []).append(r)

        sog = r.get("sog_kn")
        h3_r5 = r.get("h3_r5")
        if (
            sog is not None
            and float(sog) < 1.0
            and h3_r5 is not None
            and int(h3_r5) in port_by_cell
        ):
            ev_time = (
                r["event_time"].replace(tzinfo=UTC)
                if r["event_time"].tzinfo is None
                else r["event_time"].astimezone(UTC)
            )
            ing_time = (
                r["ingested_at"].replace(tzinfo=UTC)
                if r["ingested_at"].tzinfo is None
                else r["ingested_at"].astimezone(UTC)
            )
            nearest = min(
                port_by_cell[int(h3_r5)],
                key=lambda p: haversine_m(
                    float(r["lat"]), float(r["lon"]), float(p["lat"]), float(p["lon"])
                ),
            )
            hour_bucket = ev_time.strftime("%Y%m%d%H")
            logical_key = f"ais:port_stop:{mmsi}:{nearest['entity_id']}:{hour_bucket}"
            outcome, _ = insert_event_versioned_tx(
                conn,
                logical_key=logical_key,
                source_id=str(r["source_id"]),
                source_record_id=logical_key,
                aoi_id=aoi_id,
                event_type="port_congestion",
                severity=25,
                confidence=0.7,
                event_time=ev_time,
                source_event_time=ev_time.isoformat(),
                time_precision="minute",
                valid_from=ev_time,
                valid_to=ev_time + timedelta(hours=1),
                ingested_at=ing_time,
                knowledge_mode="live",
                lat=float(r["lat"]),
                lon=float(r["lon"]),
                geo_precision="point",
                geo_radius_m=None,
                summary=(
                    f"Vessel {mmsi} stationary near {nearest['canonical_name']} "
                    f"(SOG={float(sog):.1f} kn)"
                ),
                payload={
                    "mmsi": mmsi,
                    "ship_name": r.get("ship_name"),
                    "sog_kn": float(sog),
                    "entity_id": str(nearest["entity_id"]),
                    "entity_name": nearest["canonical_name"],
                },
                artifact_id=str(r["artifact_id"]),
                provenance_locator={"dataset": "ais_positions", "mmsi": mmsi},
            )
            if outcome == "inserted":
                port_inserted += 1

    for mmsi, track in by_mmsi.items():
        if len(track) < 2:
            continue
        ordered = sorted(
            track,
            key=lambda x: (
                x["event_time"].replace(tzinfo=UTC)
                if x["event_time"].tzinfo is None
                else x["event_time"].astimezone(UTC)
            ),
        )
        for prev_r, cur_r in itertools.pairwise(ordered):
            t_prev = (
                prev_r["event_time"].replace(tzinfo=UTC)
                if prev_r["event_time"].tzinfo is None
                else prev_r["event_time"].astimezone(UTC)
            )
            t_cur = (
                cur_r["event_time"].replace(tzinfo=UTC)
                if cur_r["event_time"].tzinfo is None
                else cur_r["event_time"].astimezone(UTC)
            )
            gap_min = (t_cur - t_prev).total_seconds() / 60.0
            if gap_min >= gap_threshold_min:
                ing_time = (
                    cur_r["ingested_at"].replace(tzinfo=UTC)
                    if cur_r["ingested_at"].tzinfo is None
                    else cur_r["ingested_at"].astimezone(UTC)
                )
                logical_key = (
                    f"ais:gap:{mmsi}:{t_prev.strftime('%Y%m%d%H%M')}:{t_cur.strftime('%Y%m%d%H%M')}"
                )
                outcome, _ = insert_event_versioned_tx(
                    conn,
                    logical_key=logical_key,
                    source_id=str(cur_r["source_id"]),
                    source_record_id=logical_key,
                    aoi_id=aoi_id,
                    event_type="ais_anomaly",
                    severity=min(100, round(gap_min / 2.0)),
                    confidence=0.65,
                    event_time=t_cur,
                    source_event_time=t_cur.isoformat(),
                    time_precision="minute",
                    valid_from=t_prev,
                    valid_to=t_cur,
                    ingested_at=ing_time,
                    knowledge_mode="live",
                    lat=float(cur_r["lat"]),
                    lon=float(cur_r["lon"]),
                    geo_precision="point",
                    geo_radius_m=None,
                    summary=f"AIS gap {gap_min:.0f} min for MMSI {mmsi}",
                    payload={
                        "mmsi": mmsi,
                        "gap_minutes": round(gap_min, 2),
                        "prev_lat": float(prev_r["lat"]),
                        "prev_lon": float(prev_r["lon"]),
                    },
                    artifact_id=str(cur_r["artifact_id"]),
                    provenance_locator={"dataset": "ais_positions", "mmsi": mmsi},
                )
                if outcome == "inserted":
                    gap_inserted += 1

    return port_inserted, gap_inserted


def match_tracks_to_infra_at(
    conn: psycopg.Connection[Any],
    silver: SilverStore,
    *,
    dataset: SilverDataset,
    aoi_id: str,
    as_of_tk: datetime,
    entity_types: tuple[str, ...] = ("airport", "port", "chokepoint", "refinery", "power_plant"),
) -> list[dict[str, Any]]:
    """Reusable DuckDB<->PG spatial join returning tracks matched to nearest static entity."""
    tracks = silver.query_at(conn, dataset=dataset, t_k=as_of_tk, aoi_id=aoi_id)
    if not tracks:
        return []
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT entity_id, entity_type, canonical_name, lat, lon
            FROM entities
            WHERE aoi_id = %s AND entity_type = ANY(%s) AND lat IS NOT NULL AND lon IS NOT NULL
            """,
            (aoi_id, list(entity_types)),
        )
        entities = cur.fetchall()
    if not entities:
        return []

    matches: list[dict[str, Any]] = []
    for tr in tracks:
        t_lat, t_lon = float(tr["lat"]), float(tr["lon"])
        best_ent = min(
            entities,
            key=lambda e: haversine_m(t_lat, t_lon, float(e["lat"]), float(e["lon"])),
        )
        dist_m = haversine_m(t_lat, t_lon, float(best_ent["lat"]), float(best_ent["lon"]))
        matches.append(
            {
                "track_id": tr.get("icao24") or tr.get("mmsi"),
                "label": tr.get("callsign") or tr.get("ship_name") or "",
                "lat": t_lat,
                "lon": t_lon,
                "event_time": tr["event_time"],
                "nearest_entity": best_ent["canonical_name"],
                "nearest_entity_type": best_ent["entity_type"],
                "distance_km": round(dist_m / 1000.0, 2),
                "artifact_id": tr["artifact_id"],
            }
        )
    return matches
