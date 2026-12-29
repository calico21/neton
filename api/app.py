"""Read-only FastAPI backend for Neton dual-time replay & 3D Globe Terminal (Phase 3A).

Strictly read-only (zero mutating endpoints). All queries enforce `ingested_at <= t_k`
and UTC ISO-8601 timestamps. 64-bit H3 BIGINT indices are serialized as hex strings
and decimal strings so JavaScript never loses precision (>2^53).
"""

from __future__ import annotations

import asyncio
import json
import os
import re
import time
from collections.abc import AsyncGenerator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import h3
import httpx
import psycopg
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from psycopg.rows import dict_row

from api.routes_v4 import create_v4_router
from collectors.celestrak import propagate_satellites_at
from collectors.core.archive import ZipSafetyError, safe_extract_single_zip_member
from lake.bronze import BronzeIntegrityError, BronzeNotFoundError, BronzeStore
from lake.silver import SilverStore
from pipeline.news_linker import build_bitemporal_news_graph
from pipeline.spatial import haversine_m

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
DEFAULT_BRONZE_DIR = Path("data/bronze")
DEFAULT_SILVER_DIR = Path("data/silver")
MAX_SNIPPET_BYTES = 16 * 1024
MAX_SNAPSHOT_EVENTS = 5000
MAX_SNAPSHOT_TRACKS = 5000
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _parse_utc_iso(raw: str, param_name: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(cleaned)
    except ValueError as exc:
        raise HTTPException(
            status_code=422, detail=f"Invalid ISO-8601 timestamp for '{param_name}': {raw!r}"
        ) from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise HTTPException(
            status_code=422,
            detail=f"Timestamp '{param_name}' must be timezone-aware UTC (naive rejected)",
        )
    return dt.astimezone(UTC)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat()
    return dt.astimezone(UTC).isoformat()


def _h3_hex(val: int | None) -> str | None:
    if val is None or val <= 0:
        return None
    return str(h3.int_to_str(int(val)))


def _region_label(lat: float | None, lon: float | None) -> str:
    """Human-readable coarse region/sea label alongside H3 hex & coords."""
    if lat is None or lon is None:
        return "Non-geolocated"
    if 58.0 <= lat <= 66.5 and 16.0 <= lon <= 32.0:
        return "Baltic Sea / Gulf of Finland"
    if 50.0 <= lat <= 60.0 and 10.0 <= lon <= 24.0:
        return "Baltic / Nordic"
    if 35.0 <= lat <= 37.0 and -7.0 <= lon <= -4.0:
        return "Strait of Gibraltar"
    if 40.5 <= lat <= 47.0 and 26.5 <= lon <= 42.0:
        return "Black Sea"
    if 30.0 <= lat <= 40.5 and 22.0 <= lon <= 38.0:
        return "Eastern Mediterranean"
    if 12.0 <= lat <= 31.5 and 32.0 <= lon <= 45.0:
        return "Red Sea / Suez"
    if 23.0 <= lat <= 31.0 and 48.0 <= lon <= 60.0:
        return "Persian Gulf / Hormuz"
    if 22.0 <= lat <= 26.0 and -84.0 <= lon <= -79.0:
        return "Florida Strait / NW Cuba"
    if 19.0 <= lat <= 23.5 and -85.0 <= lon <= -73.5:
        return "Cuba / Caribbean"
    if 24.5 <= lat <= 31.5 and -86.0 <= lon <= -78.0:
        return "Florida / SE US"
    if 17.0 <= lat <= 21.5 and -76.0 <= lon <= -68.0:
        return "Windward Passage / Hispaniola"
    if 21.0 <= lat <= 26.5 and 117.0 <= lon <= 123.5:
        return "Taiwan Strait"
    if 46.0 <= lat <= 57.0 and 22.0 <= lon <= 42.0:
        return "Ukraine / Eastern Europe"
    ns = "N" if lat >= 0 else "S"
    ew = "E" if lon >= 0 else "W"
    return f"{abs(lat):.1f}°{ns}, {abs(lon):.1f}°{ew}"


def _serialize_event(r: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(r["id"]),
        "logical_key": r["logical_key"],
        "revision_no": int(r["revision_no"]),
        "source_id": r["source_id"],
        "source_record_id": r["source_record_id"],
        "aoi_id": r["aoi_id"],
        "cluster_key": r["cluster_key"],
        "event_type": r["event_type"],
        "severity": r["severity"],
        "confidence": float(r["confidence"]) if r["confidence"] is not None else None,
        "event_time": _iso(r["event_time"]),
        "source_event_time": r["source_event_time"],
        "time_precision": r["time_precision"],
        "valid_from": _iso(r["valid_range"].lower) if r.get("valid_range") else None,
        "valid_to": _iso(r["valid_range"].upper) if r.get("valid_range") else None,
        "ingested_at": _iso(r["ingested_at"]),
        "knowledge_mode": r["knowledge_mode"],
        "lat": float(r["lat"]) if r["lat"] is not None else None,
        "lon": float(r["lon"]) if r["lon"] is not None else None,
        "geo_precision": r["geo_precision"],
        "geo_radius_m": float(r["geo_radius_m"]) if r["geo_radius_m"] is not None else None,
        "h3_r5": _h3_hex(r["h3_r5"]),
        "h3_r5_int": str(r["h3_r5"]) if r["h3_r5"] is not None else None,
        "summary": r["summary"],
        "payload": r["payload"] or {},
        "artifact_id": str(r["artifact_id"]).strip(),
        "provenance_locator": r["provenance_locator"] or {},
    }


def _extract_snippet(
    raw: bytes,
    content_type: str,
    *,
    feature_index: int | None = None,
    row_index: int | None = None,
) -> tuple[str, bool]:
    """Return bounded UTF-8 preview snippet (max 16 KiB) and truncation flag."""
    if "zip" in content_type.lower():
        try:
            member_name, inner = safe_extract_single_zip_member(
                raw, expected_suffix=".CSV", max_uncompressed_bytes=32 * 1024 * 1024
            )
        except ZipSafetyError as exc:
            return f"[zip preview rejected: {exc}]", False
        lines = inner.decode("utf-8", errors="replace").splitlines()
        if row_index is not None and 1 <= row_index <= len(lines):
            cols = lines[row_index - 1].split("\t")
            preview_obj = {
                "zip_member": member_name,
                "csv_row": row_index,
                "column_count": len(cols),
                "fields_sample": {
                    "global_event_id": cols[0] if len(cols) > 0 else None,
                    "sqldate": cols[1] if len(cols) > 1 else None,
                    "actor1": cols[6] if len(cols) > 6 else None,
                    "actor2": cols[16] if len(cols) > 16 else None,
                    "event_code": cols[26] if len(cols) > 26 else None,
                    "action_geo_type": cols[51] if len(cols) > 51 else None,
                    "action_geo_fullname": cols[52] if len(cols) > 52 else None,
                    "lat": cols[56] if len(cols) > 56 else None,
                    "lon": cols[57] if len(cols) > 57 else None,
                    "dateadded": cols[59] if len(cols) > 59 else None,
                    "source_url": cols[60] if len(cols) > 60 else None,
                },
                "raw_line": lines[row_index - 1],
            }
            text = json.dumps(preview_obj, indent=2, ensure_ascii=False)
        else:
            text = f"zip_member={member_name} total_lines={len(lines)}\n" + "\n".join(lines[:5])
    elif "json" in content_type.lower():
        try:
            doc = json.loads(raw.decode("utf-8", errors="replace"))
            if (
                feature_index is not None
                and isinstance(doc, dict)
                and isinstance(doc.get("features"), list)
                and 0 <= feature_index < len(doc["features"])
            ):
                text = json.dumps(doc["features"][feature_index], indent=2, ensure_ascii=False)
            else:
                text = json.dumps(doc, indent=2, ensure_ascii=False)
        except Exception:
            text = raw.decode("utf-8", errors="replace")
    else:
        text = raw.decode("utf-8", errors="replace")

    encoded = text.encode("utf-8")
    if len(encoded) > MAX_SNIPPET_BYTES:
        return encoded[:MAX_SNIPPET_BYTES].decode("utf-8", errors="ignore"), True
    return text, False


def create_app(
    *,
    dsn: str | None = None,
    bronze_root: Path | None = None,
    silver_root: Path | None = None,
) -> FastAPI:
    """Create parameterized read-only FastAPI application."""
    db_dsn = dsn or os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN)
    bronze = BronzeStore(
        bronze_root or Path(os.environ.get("NETON_BRONZE_DIR", DEFAULT_BRONZE_DIR))
    )
    silver = SilverStore(
        silver_root or Path(os.environ.get("NETON_SILVER_DIR", DEFAULT_SILVER_DIR))
    )

    app = FastAPI(title="Neton Read-Only Telemetry API", version="0.1.0")
    app.add_middleware(
        CORSMiddleware,
        allow_origins=["http://127.0.0.1:5173", "http://localhost:5173"],
        allow_credentials=False,
        allow_methods=["GET", "POST", "OPTIONS"],
        allow_headers=["*"],
    )

    def _connect() -> psycopg.Connection[Any]:
        return psycopg.connect(db_dsn, autocommit=True, connect_timeout=5)

    @app.get("/api/health")
    def health() -> dict[str, Any]:
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT version FROM schema_migrations ORDER BY version DESC LIMIT 1")
            mig = cur.fetchone()
            counts: dict[str, int] = {}
            for tbl in (
                "events",
                "entities",
                "event_links",
                "event_entity_links",
                "event_clusters",
                "silver_partitions",
                "artifacts",
            ):
                cur.execute(f"SELECT count(*) AS c FROM {tbl}")
                counts[tbl] = int((cur.fetchone() or {"c": 0})["c"])

            cur.execute(
                """
                SELECT min(event_time) AS min_ev, max(event_time) AS max_ev,
                       min(ingested_at) AS min_ing, max(ingested_at) AS max_ing
                FROM events
                """
            )
            ev_b = cur.fetchone() or {}
            cur.execute(
                """
                SELECT min(min_event_time) AS min_ev, max(max_event_time) AS max_ev,
                       min(ingested_at) AS min_ing, max(ingested_at) AS max_ing
                FROM silver_partitions
                """
            )
            sv_b = cur.fetchone() or {}
            extra_ing_bounds: list[Any] = []
            for ing_tbl in ("sanction_entries", "fusion_alerts", "feed_items", "corporate_edges"):
                cur.execute(
                    f"SELECT min(ingested_at) AS min_ing, max(ingested_at) AS max_ing FROM {ing_tbl}"
                )
                ib = cur.fetchone() or {}
                extra_ing_bounds.extend([ib.get("min_ing"), ib.get("max_ing")])

            ev_times = [
                x
                for x in (
                    ev_b.get("min_ev"),
                    ev_b.get("max_ev"),
                    sv_b.get("min_ev"),
                    sv_b.get("max_ev"),
                )
                if x is not None
            ]
            ing_times = [
                x
                for x in (
                    ev_b.get("min_ing"),
                    ev_b.get("max_ing"),
                    sv_b.get("min_ing"),
                    sv_b.get("max_ing"),
                    *extra_ing_bounds,
                )
                if x is not None
            ]

            cur.execute("SELECT source_id, count(*) AS c FROM events GROUP BY source_id")
            ev_src_counts = {str(r["source_id"]): int(r["c"]) for r in cur.fetchall()}

            cur.execute(
                "SELECT dataset, COALESCE(sum(row_count), 0) AS c "
                "FROM silver_partitions GROUP BY dataset"
            )
            silver_counts = {str(r["dataset"]): int(r["c"]) for r in cur.fetchall()}

            cur.execute(
                "SELECT dataset, max(max_event_time) AS max_ev, max(ingested_at) AS max_ing "
                "FROM silver_partitions WHERE row_count > 0 GROUP BY dataset"
            )
            latest_by_source: dict[str, str | None] = {}
            for r in cur.fetchall():
                latest_by_source[str(r["dataset"])] = _iso(r["max_ev"]) or _iso(r["max_ing"])
            cur.execute(
                "SELECT source_id, max(event_time) AS max_ev FROM events "
                "WHERE record_kind <> 'retract' GROUP BY source_id"
            )
            for r in cur.fetchall():
                latest_by_source[str(r["source_id"])] = _iso(r["max_ev"])

            bookmarks: list[dict[str, Any]] = []
            # Real discrete data bookmarks so users land immediately on populated slices.
            cur.execute(
                """
                SELECT source_id, event_time, ingested_at, summary, event_type
                FROM events
                WHERE source_id = 'usgs_eq' AND record_kind <> 'retract'
                ORDER BY event_time DESC LIMIT 1
                """
            )
            usgs_bm = cur.fetchone()
            if usgs_bm:
                usgs_sum = usgs_bm["summary"] or "Earthquake"
                bookmarks.append(
                    {
                        "id": "latest_usgs",
                        "label": f"{usgs_bm['event_time'].strftime('%Y-%m-%d')} USGS {usgs_sum}"[
                            :48
                        ],
                        "t_v": _iso(usgs_bm["event_time"]),
                        "t_k": _iso(usgs_bm["ingested_at"]),
                        "aoi_id": "gibraltar_wmed",
                        "event_window_days": 7,
                    }
                )
            cur.execute(
                """
                SELECT event_time, ingested_at, count(*) AS c
                FROM events
                WHERE source_id = 'gdelt_events' AND record_kind <> 'retract'
                GROUP BY event_time, ingested_at
                ORDER BY ingested_at DESC LIMIT 1
                """
            )
            gd_bm = cur.fetchone()
            if gd_bm:
                gd_day = gd_bm["event_time"].strftime("%Y-%m-%d")
                bookmarks.append(
                    {
                        "id": "latest_gdelt",
                        "label": f"{gd_day} GDELT ({gd_bm['c']} rows)",
                        "t_v": _iso(gd_bm["event_time"] + timedelta(hours=12)),
                        "t_k": _iso(gd_bm["ingested_at"]),
                        "aoi_id": "gibraltar_wmed",
                        "event_window_days": 7,
                    }
                )
            cur.execute(
                """
                SELECT max_event_time, ingested_at, row_count
                FROM silver_partitions
                WHERE dataset = 'opensky_states' AND row_count > 0
                ORDER BY max_event_time DESC LIMIT 1
                """
            )
            os_bm = cur.fetchone()
            if os_bm and os_bm.get("max_event_time"):
                os_ts = os_bm["max_event_time"].strftime("%Y-%m-%d %H:%M")
                bookmarks.append(
                    {
                        "id": "latest_opensky",
                        "label": f"{os_ts}Z OpenSky ({os_bm['row_count']} tracks)",
                        "t_v": _iso(os_bm["max_event_time"]),
                        "t_k": _iso(os_bm["ingested_at"]),
                        "aoi_id": "gibraltar_wmed",
                        "event_window_days": 30,
                    }
                )
            cur.execute(
                """
                SELECT max_event_time, ingested_at, row_count, aoi_id
                FROM silver_partitions
                WHERE dataset = 'digitraffic_ais' AND row_count > 0
                ORDER BY max_event_time DESC LIMIT 1
                """
            )
            dt_bm = cur.fetchone()
            if dt_bm and dt_bm.get("max_event_time"):
                dt_ts = dt_bm["max_event_time"].strftime("%Y-%m-%d %H:%M")
                bookmarks.append(
                    {
                        "id": "latest_baltic_ais",
                        "label": f"{dt_ts}Z Baltic AIS ({dt_bm['row_count']} ships)",
                        "t_v": _iso(dt_bm["max_event_time"]),
                        "t_k": _iso(dt_bm["ingested_at"]),
                        "aoi_id": str(dt_bm["aoi_id"]),
                        "event_window_days": 30,
                    }
                )
            cur.execute(
                """
                SELECT event_time, ingested_at, summary
                FROM events
                WHERE source_id = 'ign_eq' AND record_kind <> 'retract'
                ORDER BY event_time DESC LIMIT 1
                """
            )
            ign_bm = cur.fetchone()
            if ign_bm:
                bookmarks.append(
                    {
                        "id": "latest_ign",
                        "label": f"{ign_bm['event_time'].strftime('%Y-%m-%d')} IGN Quake"[:48],
                        "t_v": _iso(ign_bm["event_time"]),
                        "t_k": _iso(ign_bm["ingested_at"]),
                        "aoi_id": "gibraltar_wmed",
                        "event_window_days": 30,
                    }
                )
            cur.execute(
                """
                SELECT max_event_time, ingested_at, row_count
                FROM silver_partitions
                WHERE dataset = 'ais_positions' AND row_count > 0
                ORDER BY max_event_time DESC LIMIT 1
                """
            )
            ais_bm = cur.fetchone()
            if ais_bm and ais_bm.get("max_event_time"):
                ais_ts = ais_bm["max_event_time"].strftime("%Y-%m-%d %H:%M")
                bookmarks.append(
                    {
                        "id": "latest_ais",
                        "label": f"{ais_ts}Z AIS ({ais_bm['row_count']} rows)",
                        "t_v": _iso(ais_bm["max_event_time"]),
                        "t_k": _iso(ais_bm["ingested_at"]),
                        "aoi_id": "gibraltar_wmed",
                        "event_window_days": 30,
                    }
                )

        return {
            "status": "ok",
            "schema_version": mig["version"] if mig else None,
            "counts": counts,
            "source_counts": ev_src_counts,
            "silver_row_counts": silver_counts,
            "latest_by_source": latest_by_source,
            "data_bounds": {
                "min_event_time": _iso(min(ev_times)) if ev_times else None,
                "max_event_time": _iso(max(ev_times)) if ev_times else None,
                "min_ingested_at": _iso(min(ing_times)) if ing_times else None,
                "max_ingested_at": _iso(max(ing_times)) if ing_times else None,
            },
            "timeline_bookmarks": bookmarks,
        }

    @app.get("/api/aois")
    def list_aois() -> dict[str, Any]:
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT aoi_id, name, status, priority,
                       min_lon, min_lat, max_lon, max_lat,
                       h3_cover_res, sar_enabled, enabled_layers
                FROM aois
                ORDER BY priority ASC, aoi_id ASC
                """
            )
            rows = cur.fetchall()
        aois = [
            {
                "aoi_id": r["aoi_id"],
                "name": r["name"],
                "status": r["status"],
                "priority": int(r["priority"]),
                "bbox": [
                    float(r["min_lon"]),
                    float(r["min_lat"]),
                    float(r["max_lon"]),
                    float(r["max_lat"]),
                ],
                "center": {
                    "lat": round((float(r["min_lat"]) + float(r["max_lat"])) / 2.0, 4),
                    "lon": round((float(r["min_lon"]) + float(r["max_lon"])) / 2.0, 4),
                },
                "default_view": {
                    "latitude": round((float(r["min_lat"]) + float(r["max_lat"])) / 2.0, 4),
                    "longitude": round((float(r["min_lon"]) + float(r["max_lon"])) / 2.0, 4),
                    "zoom": 7.0,
                },
                "h3_cover_res": int(r["h3_cover_res"]),
                "sar_enabled": bool(r["sar_enabled"]),
                "enabled_layers": list(r["enabled_layers"] or []),
            }
            for r in rows
        ]
        return {"aois": aois}

    @app.get("/api/snapshot")
    def snapshot(
        t_v: str = Query(..., description="UTC ISO-8601 valid time"),
        t_k: str = Query(..., description="UTC ISO-8601 knowledge cutoff time"),
        aoi_id: str | None = Query(default=None),
        track_window_min: int = Query(default=30, ge=1, le=1440),
        event_window_days: int | None = Query(default=None, ge=1, le=3650),
        all_events_up_to_tv: bool = Query(default=False),
    ) -> dict[str, Any]:
        started = time.perf_counter()
        tv_dt = _parse_utc_iso(t_v, "t_v")
        tk_dt = _parse_utc_iso(t_k, "t_k")

        if all_events_up_to_tv:
            ev_mode = "all_up_to_tv"
        elif event_window_days is not None:
            ev_mode = "trailing_days"
        else:
            ev_mode = "point_valid_range"

        truncated = False
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            # 1. Static infrastructure entities
            if aoi_id:
                cur.execute(
                    """
                    SELECT e.entity_id, e.entity_type, e.canonical_name, e.aoi_id,
                           e.lat, e.lon, e.h3_r5, e.geo_precision, e.source_artifact_id,
                           COALESCE(
                               jsonb_agg(jsonb_build_object(
                                   'scheme', i.id_scheme, 'value', i.id_value
                               ))
                               FILTER (WHERE i.id IS NOT NULL),
                               '[]'::jsonb
                           ) AS identifiers
                    FROM entities e
                    LEFT JOIN entity_identifiers i ON i.entity_id = e.entity_id
                    WHERE e.aoi_id = %s AND e.lat IS NOT NULL AND e.lon IS NOT NULL
                    GROUP BY e.entity_id
                    ORDER BY e.entity_type ASC, e.canonical_name ASC
                    """,
                    (aoi_id,),
                )
            else:
                cur.execute(
                    """
                    SELECT e.entity_id, e.entity_type, e.canonical_name, e.aoi_id,
                           e.lat, e.lon, e.h3_r5, e.geo_precision, e.source_artifact_id,
                           COALESCE(
                               jsonb_agg(jsonb_build_object(
                                   'scheme', i.id_scheme, 'value', i.id_value
                               ))
                               FILTER (WHERE i.id IS NOT NULL),
                               '[]'::jsonb
                           ) AS identifiers
                    FROM entities e
                    LEFT JOIN entity_identifiers i ON i.entity_id = e.entity_id
                    WHERE e.lat IS NOT NULL AND e.lon IS NOT NULL
                    GROUP BY e.entity_id
                    ORDER BY e.entity_type ASC, e.canonical_name ASC
                    """
                )
            entity_rows = cur.fetchall()
            entities = [
                {
                    "entity_id": str(r["entity_id"]),
                    "entity_type": r["entity_type"],
                    "name": r["canonical_name"],
                    "aoi_id": r["aoi_id"],
                    "lat": float(r["lat"]),
                    "lon": float(r["lon"]),
                    "h3_r5": _h3_hex(r["h3_r5"]),
                    "geo_precision": r["geo_precision"],
                    "artifact_id": str(r["source_artifact_id"]).strip()
                    if r["source_artifact_id"]
                    else None,
                    "identifiers": r["identifiers"],
                }
                for r in entity_rows
            ]
            ent_by_id = {e["entity_id"]: e for e in entities}

            # 2. Strictly bitemporal events (ingested_at <= t_k BEFORE retract filter)
            if ev_mode == "point_valid_range":
                cur.execute(
                    "SELECT * FROM neton_events_at(%s, %s, %s) LIMIT %s",
                    (tv_dt, tk_dt, aoi_id, MAX_SNAPSHOT_EVENTS + 1),
                )
            elif ev_mode == "trailing_days":
                assert event_window_days is not None
                cur.execute(
                    "SELECT * FROM neton_events_window(%s, %s, %s, %s) LIMIT %s",
                    (
                        tv_dt - timedelta(days=event_window_days),
                        tv_dt + timedelta(seconds=1),
                        tk_dt,
                        aoi_id,
                        MAX_SNAPSHOT_EVENTS + 1,
                    ),
                )
            else:
                cur.execute(
                    """
                    WITH latest_known AS (
                        SELECT DISTINCT ON (e.logical_key) e.*
                        FROM events e
                        WHERE e.ingested_at <= %s
                        ORDER BY e.logical_key, e.ingested_at DESC, e.revision_no DESC, e.id DESC
                    )
                    SELECT lk.*
                    FROM latest_known lk
                    WHERE lk.record_kind <> 'retract'
                      AND lk.event_time <= %s
                      AND (%s::text IS NULL OR lk.aoi_id = %s::text)
                    ORDER BY lk.event_time ASC, lk.logical_key ASC, lk.id ASC
                    LIMIT %s
                    """,
                    (tk_dt, tv_dt, aoi_id, aoi_id, MAX_SNAPSHOT_EVENTS + 1),
                )
            ev_rows = cur.fetchall()
            if len(ev_rows) > MAX_SNAPSHOT_EVENTS:
                truncated = True
                ev_rows = ev_rows[:MAX_SNAPSHOT_EVENTS]
            events = [_serialize_event(r) for r in ev_rows]
            active_ev_by_id = {e["id"]: e for e in events}
            active_ev_ids = list(active_ev_by_id.keys())

            # 3. Active clusters known at t_k
            cur.execute(
                """
                WITH latest_clusters AS (
                    SELECT DISTINCT ON (ec.logical_key) ec.*
                    FROM event_clusters ec
                    WHERE ec.ingested_at <= %s
                    ORDER BY ec.logical_key, ec.ingested_at DESC, ec.revision_no DESC, ec.id DESC
                )
                SELECT * FROM latest_clusters
                WHERE record_kind <> 'retract'
                  AND (%s::text IS NULL OR aoi_id = %s::text)
                ORDER BY logical_key ASC
                """,
                (tk_dt, aoi_id, aoi_id),
            )
            clusters = [
                {
                    "id": str(r["id"]),
                    "logical_key": r["logical_key"],
                    "revision_no": int(r["revision_no"]),
                    "title": r["cluster_title"],
                    "method_version": r["method_version"],
                    "member_count": int(r["member_count"]),
                    "unique_source_count": int(r["unique_source_count"]),
                    "representative_event_id": str(r["representative_event_id"])
                    if r["representative_event_id"]
                    else None,
                    "domains": list((r["provenance_locator"] or {}).get("domains") or []),
                    "member_keys": list((r["provenance_locator"] or {}).get("member_keys") or []),
                }
                for r in cur.fetchall()
            ]
            # Filter clusters to those overlapping active events in current view.
            active_ev_keys = {e["logical_key"] for e in events}
            clusters = [
                c
                for c in clusters
                if (c["representative_event_id"] in active_ev_by_id)
                or any(k in active_ev_keys for k in c["member_keys"])
            ]

            # 4. Event -> Event links (ADR-0006 exact active revision pinning)
            event_links: list[dict[str, Any]] = []
            if active_ev_ids:
                cur.execute(
                    """
                    WITH latest_links AS (
                        SELECT DISTINCT ON (el.logical_key) el.*
                        FROM event_links el
                        WHERE el.ingested_at <= %s
                        ORDER BY el.logical_key, el.ingested_at DESC,
                                 el.revision_no DESC, el.id DESC
                    )
                    SELECT * FROM latest_links
                    WHERE record_kind <> 'retract'
                      AND src_event_id = ANY(%s::uuid[])
                      AND dst_event_id = ANY(%s::uuid[])
                    ORDER BY logical_key ASC
                    """,
                    (tk_dt, active_ev_ids, active_ev_ids),
                )
                for r in cur.fetchall():
                    src_e = active_ev_by_id[str(r["src_event_id"])]
                    dst_e = active_ev_by_id[str(r["dst_event_id"])]
                    if (
                        src_e["lat"] is None
                        or src_e["lon"] is None
                        or dst_e["lat"] is None
                        or dst_e["lon"] is None
                    ):
                        continue
                    event_links.append(
                        {
                            "id": str(r["id"]),
                            "logical_key": r["logical_key"],
                            "relation_type": r["relation_type"],
                            "score": float(r["score"]),
                            "method_version": r["method_version"],
                            "src_event_id": src_e["id"],
                            "dst_event_id": dst_e["id"],
                            "src_pos": [src_e["lon"], src_e["lat"]],
                            "dst_pos": [dst_e["lon"], dst_e["lat"]],
                            "ingested_at": _iso(r["ingested_at"]),
                            "artifact_id": str(r["artifact_id"]).strip(),
                            "evidence": r["evidence"] or {},
                        }
                    )

            # 5. Event -> Entity links (ADR-0006 exact active revision pinning)
            event_entity_links: list[dict[str, Any]] = []
            if active_ev_ids:
                cur.execute(
                    """
                    WITH latest_links AS (
                        SELECT DISTINCT ON (el.logical_key) el.*
                        FROM event_entity_links el
                        WHERE el.ingested_at <= %s
                        ORDER BY el.logical_key, el.ingested_at DESC,
                                 el.revision_no DESC, el.id DESC
                    )
                    SELECT * FROM latest_links
                    WHERE record_kind <> 'retract'
                      AND event_id = ANY(%s::uuid[])
                    ORDER BY logical_key ASC
                    """,
                    (tk_dt, active_ev_ids),
                )
                for r in cur.fetchall():
                    ev_match = active_ev_by_id.get(str(r["event_id"]))
                    dst_ent = ent_by_id.get(str(r["entity_id"]))
                    if (
                        not ev_match
                        or not dst_ent
                        or ev_match["lat"] is None
                        or ev_match["lon"] is None
                    ):
                        continue
                    event_entity_links.append(
                        {
                            "id": str(r["id"]),
                            "logical_key": r["logical_key"],
                            "relation_type": r["relation_type"],
                            "score": float(r["score"]),
                            "method_version": r["method_version"],
                            "event_id": ev_match["id"],
                            "entity_id": dst_ent["entity_id"],
                            "src_pos": [ev_match["lon"], ev_match["lat"]],
                            "dst_pos": [dst_ent["lon"], dst_ent["lat"]],
                            "entity_name": dst_ent["name"],
                            "entity_type": dst_ent["entity_type"],
                            "ingested_at": _iso(r["ingested_at"]),
                            "artifact_id": str(r["artifact_id"]).strip(),
                            "evidence": r["evidence"] or {},
                        }
                    )

            # 6. Committed Silver transponder tracks (strictly ingested_at <= t_k)
            track_start = tv_dt - timedelta(minutes=track_window_min)
            track_end = tv_dt + timedelta(seconds=1)
            tracks: list[dict[str, Any]] = []
            source_summary: dict[str, int] = {}

            for dataset, id_field, kind in (
                ("opensky_states", "icao24", "aircraft"),
                ("ais_positions", "mmsi", "vessel"),
                ("digitraffic_ais", "mmsi", "vessel"),
            ):
                raw_rows = silver.query_at(
                    conn,
                    dataset=dataset,  # type: ignore[arg-type]
                    t_k=tk_dt,
                    t_v_start=track_start,
                    t_v_end=track_end,
                    aoi_id=aoi_id,
                )
                source_summary[dataset] = len(raw_rows)
                grouped: dict[str, list[dict[str, Any]]] = {}
                for row in raw_rows:
                    key = str(row[id_field])
                    grouped.setdefault(key, []).append(row)
                for tid, pts in grouped.items():
                    pts_sorted = sorted(pts, key=lambda x: x["event_time"])
                    latest = pts_sorted[-1]
                    vel_raw = latest.get("velocity_ms")
                    if vel_raw is None:
                        vel_raw = latest.get("sog_kn")
                    hdg_raw = latest.get("true_track_deg")
                    if hdg_raw is None:
                        hdg_raw = latest.get("cog_deg")
                    tracks.append(
                        {
                            "track_id": tid,
                            "kind": kind,
                            "dataset": dataset,
                            "label": latest.get("callsign") or latest.get("ship_name") or tid,
                            "lat": float(latest["lat"]),
                            "lon": float(latest["lon"]),
                            "event_time": _iso(latest["event_time"]),
                            "ingested_at": _iso(latest["ingested_at"]),
                            "altitude_m": float(latest["baro_altitude_m"])
                            if latest.get("baro_altitude_m") is not None
                            else None,
                            "velocity": float(vel_raw) if vel_raw is not None else 0.0,
                            "heading_deg": float(hdg_raw) if hdg_raw is not None else 0.0,
                            "squawk": latest.get("squawk"),
                            "h3_r5": _h3_hex(latest.get("h3_r5")),
                            "artifact_id": str(latest["artifact_id"]).strip(),
                            "trail": [[float(p["lon"]), float(p["lat"])] for p in pts_sorted],
                        }
                    )

            if len(tracks) > MAX_SNAPSHOT_TRACKS:
                truncated = True
                tracks = tracks[:MAX_SNAPSHOT_TRACKS]

            # 7. Populate deterministic Cluster Cooc / Spatiotemporal Arcs (capped at 25 strongest)
            if len(event_links) < 25:
                news_res = build_bitemporal_news_graph(
                    conn, t_v=tv_dt, t_k=tk_dt, aoi_id=aoi_id, min_confidence=0.5, silver=silver
                )
                n_by_id = {n["id"]: n for n in news_res.nodes}
                existing_link_keys = {el["logical_key"] for el in event_links}
                arc_candidates = [
                    e
                    for e in news_res.edges
                    if e["relation"]
                    in ("SPATIOTEMPORAL_NEAR", "SAME_STORY_CLUSTER", "CORROBORATES")
                    and (n_by_id.get(e["source"]) or {}).get("lat") is not None
                    and (n_by_id.get(e["target"]) or {}).get("lat") is not None
                ]
                arc_candidates.sort(key=lambda x: -float(x.get("confidence") or 0.0))
                for e in arc_candidates:
                    if len(event_links) >= 25:
                        break
                    if e["id"] in existing_link_keys:
                        continue
                    sn = n_by_id[e["source"]]
                    tn = n_by_id[e["target"]]
                    if sn["lat"] == tn["lat"] and sn["lon"] == tn["lon"]:
                        continue
                    existing_link_keys.add(e["id"])
                    event_links.append(
                        {
                            "id": e["id"],
                            "logical_key": e["id"],
                            "relation_type": e["relation"],
                            "score": float(e["confidence"]),
                            "method_version": e["match_method"],
                            "src_event_id": str(sn["id"]),
                            "dst_event_id": str(tn["id"]),
                            "src_pos": [float(sn["lon"]), float(sn["lat"])],
                            "dst_pos": [float(tn["lon"]), float(tn["lat"])],
                            "ingested_at": sn.get("ingested_at") or tk_dt.isoformat(),
                            "artifact_id": str(e.get("artifact_id") or sn.get("artifact_id") or ""),
                            "evidence": e.get("evidence") or {},
                        }
                    )

        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        return {
            "entities": entities,
            "events": events,
            "clusters": clusters,
            "event_links": event_links,
            "event_entity_links": event_entity_links,
            "tracks": tracks,
            "meta": {
                "effective_t_v": tv_dt.isoformat(),
                "effective_t_k": tk_dt.isoformat(),
                "aoi_id": aoi_id,
                "track_window_min": track_window_min,
                "event_window_mode": ev_mode,
                "event_window_days": event_window_days,
                "query_ms": elapsed_ms,
                "truncated": truncated,
                "source_summary": source_summary,
                "counts": {
                    "entities": len(entities),
                    "events": len(events),
                    "clusters": len(clusters),
                    "event_links": len(event_links),
                    "event_entity_links": len(event_entity_links),
                    "tracks": len(tracks),
                },
            },
        }

    @app.get("/api/artifacts/{artifact_id}")
    def get_artifact(
        artifact_id: str,
        t_k: str | None = Query(default=None),
        feature_index: int | None = Query(default=None, ge=0),
        row_index: int | None = Query(default=None, ge=1),
    ) -> dict[str, Any]:
        if not _SHA256_RE.match(artifact_id):
            raise HTTPException(
                status_code=422, detail="artifact_id must be a 64-char lowercase SHA-256 hex digest"
            )
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k is not None else None

        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            if tk_dt is not None:
                cur.execute(
                    "SELECT * FROM artifacts WHERE artifact_id = %s AND ingested_at <= %s",
                    (artifact_id, tk_dt),
                )
            else:
                cur.execute("SELECT * FROM artifacts WHERE artifact_id = %s", (artifact_id,))
            row = cur.fetchone()

        if row is None:
            raise HTTPException(
                status_code=404, detail="Artifact not found (or ingested after t_k)"
            )

        try:
            raw, ref = bronze.read(artifact_id)
        except BronzeNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BronzeIntegrityError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        snippet, snippet_truncated = _extract_snippet(
            raw, ref.content_type, feature_index=feature_index, row_index=row_index
        )
        return {
            "artifact_id": ref.artifact_id,
            "source_id": ref.source_id,
            "uri": ref.uri,
            "content_type": ref.content_type,
            "raw_size_bytes": ref.raw_size_bytes,
            "stored_size_bytes": ref.stored_size_bytes,
            "fetched_at": _iso(ref.fetched_at),
            "ingested_at": _iso(row["ingested_at"]),
            "knowledge_mode": ref.knowledge_mode,
            "snippet": snippet,
            "snippet_truncated": snippet_truncated,
        }

    @app.get("/api/imagery/latest")
    def get_latest_imagery(
        aoi_id: str = Query(default="gibraltar_wmed"),
        t_k: str | None = Query(default=None),
        limit: int = Query(default=5, ge=1, le=20),
    ) -> dict[str, Any]:
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k is not None else None
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            if tk_dt is not None:
                cur.execute(
                    """
                    SELECT * FROM imagery_scenes
                    WHERE aoi_id = %s AND ingested_at <= %s
                    ORDER BY acquisition_time DESC, ingested_at DESC
                    LIMIT %s
                    """,
                    (aoi_id, tk_dt, limit),
                )
            else:
                cur.execute(
                    """
                    SELECT * FROM imagery_scenes
                    WHERE aoi_id = %s
                    ORDER BY acquisition_time DESC, ingested_at DESC
                    LIMIT %s
                    """,
                    (aoi_id, limit),
                )
            rows = cur.fetchall()

        scenes = [
            {
                "scene_id": r["scene_id"],
                "source_id": r["source_id"],
                "aoi_id": r["aoi_id"],
                "collection": r["collection"],
                "platform": r["platform"],
                "acquisition_time": _iso(r["acquisition_time"]),
                "cloud_cover_pct": float(r["cloud_cover_pct"])
                if r["cloud_cover_pct"] is not None
                else None,
                "bbox": [
                    float(r["bbox_min_lon"]),
                    float(r["bbox_min_lat"]),
                    float(r["bbox_max_lon"]),
                    float(r["bbox_max_lat"]),
                ],
                "content_type": r["content_type"],
                "byte_size": int(r["byte_size"]),
                "artifact_id": str(r["artifact_id"]).strip(),
                "metadata_artifact_id": str(r["metadata_artifact_id"]).strip(),
                "ingested_at": _iso(r["ingested_at"]),
            }
            for r in rows
        ]
        return {"aoi_id": aoi_id, "latest": scenes[0] if scenes else None, "scenes": scenes}

    @app.get("/api/imagery/{artifact_id}/image")
    def get_imagery_bytes(
        artifact_id: str,
        t_k: str | None = Query(default=None),
    ) -> Response:
        if not _SHA256_RE.match(artifact_id):
            raise HTTPException(
                status_code=422,
                detail="artifact_id must be a 64-char lowercase SHA-256 hex digest",
            )
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k is not None else None
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            if tk_dt is not None:
                cur.execute(
                    """
                    SELECT content_type FROM artifacts
                    WHERE artifact_id = %s AND ingested_at <= %s
                    """,
                    (artifact_id, tk_dt),
                )
            else:
                cur.execute(
                    "SELECT content_type FROM artifacts WHERE artifact_id = %s",
                    (artifact_id,),
                )
            row = cur.fetchone()
        if row is None:
            raise HTTPException(status_code=404, detail="Image artifact not found (or after t_k)")
        ctype = str(row["content_type"])
        if not ctype.startswith("image/"):
            raise HTTPException(status_code=415, detail="Artifact is not an image")
        try:
            raw, ref = bronze.read(artifact_id)
        except BronzeNotFoundError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except BronzeIntegrityError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc
        return Response(
            content=raw,
            media_type=ref.content_type,
            headers={"Cache-Control": "public, max-age=86400, immutable"},
        )

    @app.get("/api/vectors")
    def get_vectors(
        aoi_id: str | None = Query(default=None),
        t_k: str | None = Query(default=None),
    ) -> dict[str, Any]:
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k is not None else None
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            clauses: list[str] = []
            params: list[Any] = []
            if aoi_id:
                clauses.append("(aoi_id = %s OR aoi_id IS NULL)")
                params.append(aoi_id)
            if tk_dt is not None:
                clauses.append("ingested_at <= %s")
                params.append(tk_dt)
            where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
            cur.execute(
                f"""
                SELECT geom_id, source_id, aoi_id, layer_type, name,
                       geometry_json, properties, artifact_id, ingested_at
                FROM infra_geometries
                {where}
                ORDER BY layer_type ASC, geom_id ASC
                LIMIT 4000
                """,
                params,
            )
            rows = cur.fetchall()
        features = [
            {
                "type": "Feature",
                "id": r["geom_id"],
                "geometry": r["geometry_json"],
                "properties": {
                    "geom_id": r["geom_id"],
                    "source_id": r["source_id"],
                    "layer_type": r["layer_type"],
                    "name": r["name"],
                    "artifact_id": str(r["artifact_id"]).strip(),
                    "ingested_at": _iso(r["ingested_at"]),
                    **(r["properties"] or {}),
                },
            }
            for r in rows
        ]
        by_layer: dict[str, int] = {}
        for f in features:
            lt = str(f["properties"]["layer_type"])
            by_layer[lt] = by_layer.get(lt, 0) + 1
        return {"type": "FeatureCollection", "features": features, "counts_by_layer": by_layer}

    @app.get("/api/orbits")
    def get_orbits(
        t_v: str = Query(...),
        t_k: str = Query(...),
    ) -> dict[str, Any]:
        tv_dt = _parse_utc_iso(t_v, "t_v")
        tk_dt = _parse_utc_iso(t_k, "t_k")
        with _connect() as conn:
            sats = propagate_satellites_at(conn, t_v=tv_dt, t_k=tk_dt)
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT DISTINCT ON (norad_id) norad_id, line1, line2
                    FROM satellite_tles
                    WHERE ingested_at <= %s
                    ORDER BY norad_id, epoch DESC, ingested_at DESC
                    """,
                    (tk_dt,),
                )
                tle_map = {
                    int(r["norad_id"]): (str(r["line1"]), str(r["line2"]))
                    for r in cur.fetchall()
                }
            for s in sats:
                pair = tle_map.get(int(s["norad_id"]))
                if pair:
                    s["tle_line1"], s["tle_line2"] = pair
        return {"t_v": tv_dt.isoformat(), "t_k": tk_dt.isoformat(), "satellites": sats}

    @app.get("/api/weather")
    def get_weather(
        aoi_id: str = Query(default="gibraltar_wmed"),
        t_v: str | None = Query(default=None),
        t_k: str = Query(...),
    ) -> dict[str, Any]:
        tk_dt = _parse_utc_iso(t_k, "t_k")
        tv_dt = _parse_utc_iso(t_v, "t_v") if t_v else tk_dt
        with _connect() as conn:
            raw = silver.query_at(
                conn, dataset="weather_grid", t_k=tk_dt, t_v_end=tv_dt, aoi_id=aoi_id
            )
        latest_by_grid: dict[str, dict[str, Any]] = {}
        for r in raw:
            latest_by_grid[str(r["grid_id"])] = {
                "grid_id": str(r["grid_id"]),
                "lat": float(r["lat"]),
                "lon": float(r["lon"]),
                "event_time": _iso(r["event_time"]),
                "ingested_at": _iso(r["ingested_at"]),
                "wind_speed_10m_ms": r.get("wind_speed_10m_ms"),
                "wind_direction_10m_deg": r.get("wind_direction_10m_deg"),
                "wind_gusts_10m_ms": r.get("wind_gusts_10m_ms"),
                "surface_pressure_hpa": r.get("surface_pressure_hpa"),
                "visibility_m": r.get("visibility_m"),
                "precipitation_mm": r.get("precipitation_mm"),
                "wave_height_m": r.get("wave_height_m"),
                "wave_direction_deg": r.get("wave_direction_deg"),
                "wave_period_s": r.get("wave_period_s"),
                "sea_surface_temp_c": r.get("sea_surface_temp_c"),
                "pm2_5": r.get("pm2_5"),
                "no2": r.get("no2"),
                "so2": r.get("so2"),
                "artifact_id": str(r["artifact_id"]).strip(),
            }
        return {"aoi_id": aoi_id, "points": list(latest_by_grid.values())}

    @app.get("/api/sar")
    def get_sar(
        aoi_id: str = Query(default="gibraltar_wmed"),
        t_v: str | None = Query(default=None),
        t_k: str = Query(...),
    ) -> dict[str, Any]:
        tk_dt = _parse_utc_iso(t_k, "t_k")
        tv_dt = _parse_utc_iso(t_v, "t_v") if t_v else None
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            if tv_dt is not None:
                cur.execute(
                    """
                    SELECT scene_id, platform, product_type, acquired_at,
                           bbox_min_lon, bbox_min_lat, bbox_max_lon, bbox_max_lat,
                           artifact_id, status
                    FROM sar_scenes
                    WHERE aoi_id = %s AND ingested_at <= %s AND acquired_at <= %s
                    ORDER BY acquired_at DESC LIMIT 10
                    """,
                    (aoi_id, tk_dt, tv_dt),
                )
            else:
                cur.execute(
                    """
                    SELECT scene_id, platform, product_type, acquired_at,
                           bbox_min_lon, bbox_min_lat, bbox_max_lon, bbox_max_lat,
                           artifact_id, status
                    FROM sar_scenes
                    WHERE aoi_id = %s AND ingested_at <= %s
                    ORDER BY acquired_at DESC LIMIT 10
                    """,
                    (aoi_id, tk_dt),
                )
            scenes = [
                {
                    "scene_id": r["scene_id"],
                    "platform": r["platform"],
                    "product_type": r["product_type"],
                    "acquired_at": _iso(r["acquired_at"]),
                    "bbox": [
                        float(r["bbox_min_lon"]),
                        float(r["bbox_min_lat"]),
                        float(r["bbox_max_lon"]),
                        float(r["bbox_max_lat"]),
                    ],
                    "artifact_id": str(r["artifact_id"]).strip(),
                    "status": r["status"],
                }
                for r in cur.fetchall()
            ]
            if tv_dt is not None:
                cur.execute(
                    """
                    SELECT d.detection_id, d.scene_id, d.detector_version, d.detection_kind,
                           d.lat, d.lon, d.snr_db, d.score, d.artifact_id, d.ingested_at
                    FROM sar_detections d
                    JOIN sar_scenes s ON s.scene_id = d.scene_id
                    WHERE s.aoi_id = %s AND d.ingested_at <= %s AND s.acquired_at <= %s
                    ORDER BY d.snr_db DESC NULLS LAST LIMIT 200
                    """,
                    (aoi_id, tk_dt, tv_dt),
                )
            else:
                cur.execute(
                    """
                    SELECT d.detection_id, d.scene_id, d.detector_version, d.detection_kind,
                           d.lat, d.lon, d.snr_db, d.score, d.artifact_id, d.ingested_at
                    FROM sar_detections d
                    JOIN sar_scenes s ON s.scene_id = d.scene_id
                    WHERE s.aoi_id = %s AND d.ingested_at <= %s
                    ORDER BY d.snr_db DESC NULLS LAST LIMIT 200
                    """,
                    (aoi_id, tk_dt),
                )
            detections = [
                {
                    "detection_id": str(r["detection_id"]),
                    "scene_id": r["scene_id"],
                    "detector_version": r["detector_version"],
                    "detection_kind": r["detection_kind"],
                    "lat": float(r["lat"]),
                    "lon": float(r["lon"]),
                    "snr_db": float(r["snr_db"]) if r["snr_db"] is not None else None,
                    "score": float(r["score"]),
                    "artifact_id": str(r["artifact_id"]).strip(),
                    "ingested_at": _iso(r["ingested_at"]),
                }
                for r in cur.fetchall()
            ]
        return {"aoi_id": aoi_id, "scenes": scenes, "detections": detections}

    @app.get("/api/intel/feed")
    def get_intel_feed(
        t_k: str | None = Query(default=None),
        limit: int = Query(default=30, ge=1, le=100),
    ) -> dict[str, Any]:
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k is not None else datetime.now(UTC)
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT advisory_id, title, vendor, product, date_added,
                       ransomware_use, severity, artifact_id, ingested_at
                FROM cyber_advisories
                WHERE ingested_at <= %s
                ORDER BY date_added DESC NULLS LAST, ingested_at DESC
                LIMIT %s
                """,
                (tk_dt, limit),
            )
            advisories = [
                {
                    "advisory_id": r["advisory_id"],
                    "title": r["title"],
                    "vendor": r["vendor"],
                    "product": r["product"],
                    "date_added": r["date_added"].isoformat() if r["date_added"] else None,
                    "ransomware_use": r["ransomware_use"],
                    "artifact_id": str(r["artifact_id"]).strip(),
                }
                for r in cur.fetchall()
            ]
            cur.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (logical_key) *
                    FROM events WHERE ingested_at <= %s
                    ORDER BY logical_key, ingested_at DESC, revision_no DESC, id DESC
                )
                SELECT logical_key, source_id, event_type, summary, event_time, geo_precision
                FROM latest WHERE record_kind <> 'retract'
                ORDER BY event_time DESC LIMIT %s
                """,
                (tk_dt, limit),
            )
            recent_events = [
                {
                    "logical_key": r["logical_key"],
                    "source_id": r["source_id"],
                    "event_type": r["event_type"],
                    "summary": r["summary"],
                    "event_time": _iso(r["event_time"]),
                    "geo_precision": r["geo_precision"],
                }
                for r in cur.fetchall()
            ]
        hb_path = Path("data/scheduler_heartbeat.json")
        heartbeat = json.loads(hb_path.read_text(encoding="utf-8")) if hb_path.exists() else None
        return {
            "advisories": advisories,
            "recent_events": recent_events,
            "scheduler": heartbeat,
        }

    @app.get("/api/area-dossier")
    def get_area_dossier(
        lat: float = Query(..., ge=-90.0, le=90.0),
        lon: float = Query(..., ge=-180.0, le=180.0),
        radius_km: float = Query(default=25.0, gt=0.0, le=500.0),
        t_v: str = Query(...),
        t_k: str = Query(...),
    ) -> dict[str, Any]:
        tv_dt = _parse_utc_iso(t_v, "t_v")
        tk_dt = _parse_utc_iso(t_k, "t_k")
        max_m = radius_km * 1000.0
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                "SELECT entity_id, entity_type, canonical_name, lat, lon "
                "FROM entities WHERE lat IS NOT NULL AND lon IS NOT NULL"
            )
            nearby_entities = []
            for r in cur.fetchall():
                dm = haversine_m(lat, lon, float(r["lat"]), float(r["lon"]))
                if dm <= max_m:
                    nearby_entities.append(
                        {
                            "entity_id": str(r["entity_id"]),
                            "entity_type": r["entity_type"],
                            "name": r["canonical_name"],
                            "distance_km": round(dm / 1000.0, 2),
                        }
                    )
            nearby_entities.sort(key=lambda x: x["distance_km"])

            cur.execute(
                """
                WITH latest AS (
                    SELECT DISTINCT ON (logical_key) *
                    FROM events WHERE ingested_at <= %s
                    ORDER BY logical_key, ingested_at DESC, revision_no DESC, id DESC
                )
                SELECT id, logical_key, source_id, event_type, summary,
                       event_time, lat, lon, geo_precision
                FROM latest
                WHERE record_kind <> 'retract' AND lat IS NOT NULL AND lon IS NOT NULL
                """,
                (tk_dt,),
            )
            nearby_events = []
            for r in cur.fetchall():
                dm = haversine_m(lat, lon, float(r["lat"]), float(r["lon"]))
                if dm <= max_m:
                    nearby_events.append(
                        {
                            "event_id": str(r["id"]),
                            "logical_key": r["logical_key"],
                            "source_id": r["source_id"],
                            "event_type": r["event_type"],
                            "summary": r["summary"],
                            "event_time": _iso(r["event_time"]),
                            "geo_precision": r["geo_precision"],
                            "distance_km": round(dm / 1000.0, 2),
                        }
                    )
            nearby_events.sort(key=lambda x: x["distance_km"])

            cur.execute(
                "SELECT detection_id, scene_id, detection_kind, lat, lon, snr_db "
                "FROM sar_detections WHERE ingested_at <= %s",
                (tk_dt,),
            )
            nearby_sar = []
            for r in cur.fetchall():
                dm = haversine_m(lat, lon, float(r["lat"]), float(r["lon"]))
                if dm <= max_m:
                    nearby_sar.append(
                        {
                            "detection_id": str(r["detection_id"]),
                            "scene_id": r["scene_id"],
                            "detection_kind": r["detection_kind"],
                            "snr_db": r["snr_db"],
                            "distance_km": round(dm / 1000.0, 2),
                        }
                    )

            nearby_tracks: list[dict[str, Any]] = []
            for ds, id_k in (("opensky_states", "icao24"), ("digitraffic_ais", "mmsi")):
                for r in silver.query_at(conn, dataset=ds, t_k=tk_dt):  # type: ignore[arg-type]
                    dm = haversine_m(lat, lon, float(r["lat"]), float(r["lon"]))
                    if dm <= max_m:
                        nearby_tracks.append(
                            {
                                "track_id": str(r[id_k]),
                                "dataset": ds,
                                "label": r.get("callsign") or r.get("ship_name") or str(r[id_k]),
                                "distance_km": round(dm / 1000.0, 2),
                                "event_time": _iso(r["event_time"]),
                            }
                        )
            nearby_tracks.sort(key=lambda x: x["distance_km"])

            weather_rows = silver.query_at(conn, dataset="weather_grid", t_k=tk_dt)
            nearest_weather = None
            if weather_rows:
                w = min(
                    weather_rows,
                    key=lambda r: haversine_m(lat, lon, float(r["lat"]), float(r["lon"])),
                )
                nearest_weather = {
                    "wind_speed_10m_ms": w.get("wind_speed_10m_ms"),
                    "wind_direction_10m_deg": w.get("wind_direction_10m_deg"),
                    "wave_height_m": w.get("wave_height_m"),
                    "surface_pressure_hpa": w.get("surface_pressure_hpa"),
                    "sea_surface_temp_c": w.get("sea_surface_temp_c"),
                    "distance_km": round(
                        haversine_m(lat, lon, float(w["lat"]), float(w["lon"])) / 1000.0, 2
                    ),
                }

            sats = propagate_satellites_at(conn, t_v=tv_dt, t_k=tk_dt, track_half_min=5)
            overhead_sats = []
            for s in sats:
                dm = haversine_m(lat, lon, float(s["lat"]), float(s["lon"]))
                if dm <= 2500_000.0:
                    overhead_sats.append(
                        {
                            "name": s["name"],
                            "constellation": s["constellation"],
                            "alt_km": s["alt_km"],
                            "distance_km": round(dm / 1000.0, 1),
                        }
                    )
            overhead_sats.sort(key=lambda x: x["distance_km"])

        return {
            "query": {
                "lat": lat,
                "lon": lon,
                "radius_km": radius_km,
                "t_v": tv_dt.isoformat(),
                "t_k": tk_dt.isoformat(),
            },
            "entities": nearby_entities[:20],
            "events": nearby_events[:20],
            "tracks": nearby_tracks[:20],
            "sar_detections": nearby_sar[:20],
            "weather": nearest_weather,
            "overhead_satellites": overhead_sats[:10],
        }

    @app.get("/api/entities/search")
    def search_entities(
        q: str = Query(min_length=1, max_length=100),
        t_k: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=100),
    ) -> dict[str, Any]:
        """Quick search across companies (LEI/CIK/ticker), ports, vessels, aircraft & sanctions."""
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k else datetime.now(UTC)
        like_q = f"%{q.strip()}%"
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT e.entity_id, e.entity_type, e.canonical_name,
                       e.lat, e.lon, e.attributes,
                       COALESCE(
                           jsonb_agg(DISTINCT jsonb_build_object('scheme', ei.id_scheme, 'value', ei.id_value))
                           FILTER (WHERE ei.id_scheme IS NOT NULL),
                           '[]'::jsonb
                       ) AS identifiers
                FROM entities e
                LEFT JOIN entity_identifiers ei ON ei.entity_id = e.entity_id AND ei.ingested_at <= %s
                WHERE e.created_at <= %s
                  AND (e.canonical_name ILIKE %s OR ei.id_value ILIKE %s)
                GROUP BY e.entity_id
                ORDER BY e.canonical_name
                LIMIT %s
                """,
                (tk_dt, tk_dt, like_q, like_q, limit),
            )
            ents = [
                {
                    "entity_id": str(r["entity_id"]),
                    "entity_type": r["entity_type"],
                    "name": r["canonical_name"],
                    "lat": float(r["lat"]) if r["lat"] is not None else None,
                    "lon": float(r["lon"]) if r["lon"] is not None else None,
                    "sanctioned": bool((r["attributes"] or {}).get("sanctioned")),
                    "identifiers": r["identifiers"],
                }
                for r in cur.fetchall()
            ]
            cur.execute(
                """
                SELECT entry_key, dataset, authority, schema_type, caption, programs, identifiers
                FROM sanction_entries
                WHERE ingested_at <= %s AND caption ILIKE %s
                LIMIT 15
                """,
                (tk_dt, like_q),
            )
            sanctions = [dict(r) for r in cur.fetchall()]
        return {"query": q, "t_k": tk_dt.isoformat(), "entities": ents, "sanctions": sanctions}

    @app.get("/api/entities/{entity_id}")
    def get_entity(
        entity_id: str,
        t_v: str | None = Query(default=None),
        t_k: str | None = Query(default=None),
    ) -> dict[str, Any]:
        try:
            ent_uuid = UUID(entity_id)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail="entity_id must be a valid UUID") from exc

        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k is not None else datetime.now(UTC)

        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute("SELECT * FROM entities WHERE entity_id = %s", (ent_uuid,))
            ent = cur.fetchone()
            if ent is None:
                raise HTTPException(status_code=404, detail="Entity not found")
            cur.execute(
                "SELECT id_scheme, id_value FROM entity_identifiers "
                "WHERE entity_id = %s ORDER BY id_scheme, id_value",
                (ent_uuid,),
            )
            ids = [{"scheme": r["id_scheme"], "value": r["id_value"]} for r in cur.fetchall()]

            linked_events: list[dict[str, Any]] = []
            if t_k is not None:
                cur.execute(
                    """
                    WITH latest_links AS (
                        SELECT DISTINCT ON (el.logical_key) el.*
                        FROM event_entity_links el
                        WHERE el.entity_id = %s AND el.ingested_at <= %s
                        ORDER BY el.logical_key, el.ingested_at DESC,
                                 el.revision_no DESC, el.id DESC
                    ),
                    latest_events AS (
                        SELECT DISTINCT ON (e.logical_key) e.*
                        FROM events e
                        WHERE e.ingested_at <= %s
                        ORDER BY e.logical_key, e.ingested_at DESC, e.revision_no DESC, e.id DESC
                    )
                    SELECT le.id, le.logical_key, le.event_type, le.event_time, le.summary,
                           ll.relation_type, ll.score, ll.evidence
                    FROM latest_links ll
                    JOIN latest_events le ON le.id = ll.event_id
                    WHERE ll.record_kind <> 'retract' AND le.record_kind <> 'retract'
                    ORDER BY le.event_time DESC
                    """,
                    (ent_uuid, tk_dt, tk_dt),
                )
                linked_events = [
                    {
                        "event_id": str(r["id"]),
                        "logical_key": r["logical_key"],
                        "event_type": r["event_type"],
                        "event_time": _iso(r["event_time"]),
                        "summary": r["summary"],
                        "relation_type": r["relation_type"],
                        "score": float(r["score"]),
                        "evidence": r["evidence"],
                    }
                    for r in cur.fetchall()
                ]

            cur.execute(
                """
                SELECT ce.id, ce.logical_key, ce.src_entity_id, ce.dst_entity_id,
                       ce.relation_type, ce.label_value, ce.properties,
                       ce.artifact_id, ce.ingested_at,
                       s.canonical_name AS src_name, s.entity_type AS src_type,
                       d.canonical_name AS dst_name, d.entity_type AS dst_type
                FROM corporate_edges ce
                JOIN entities s ON s.entity_id = ce.src_entity_id
                LEFT JOIN entities d ON d.entity_id = ce.dst_entity_id
                WHERE (ce.src_entity_id = %s OR ce.dst_entity_id = %s)
                  AND ce.ingested_at <= %s
                ORDER BY ce.ingested_at DESC
                LIMIT 50
                """,
                (ent_uuid, ent_uuid, tk_dt),
            )
            corporate_edges = [
                {
                    "id": str(r["id"]),
                    "logical_key": r["logical_key"],
                    "src_entity_id": str(r["src_entity_id"]),
                    "src_name": r["src_name"],
                    "src_type": r["src_type"],
                    "dst_entity_id": str(r["dst_entity_id"]) if r["dst_entity_id"] else None,
                    "dst_name": r["dst_name"],
                    "dst_type": r["dst_type"],
                    "relation_type": r["relation_type"],
                    "label_value": r["label_value"],
                    "properties": r["properties"] or {},
                    "artifact_id": str(r["artifact_id"]).strip(),
                    "ingested_at": _iso(r["ingested_at"]),
                }
                for r in cur.fetchall()
            ]

            cur.execute(
                """
                SELECT entry_key, dataset, authority, schema_type, caption,
                       programs, countries, identifiers, artifact_id, ingested_at
                FROM sanction_entries
                WHERE entity_id = %s AND ingested_at <= %s
                ORDER BY ingested_at DESC
                LIMIT 20
                """,
                (ent_uuid, tk_dt),
            )
            sanctions = [
                {
                    "entry_key": r["entry_key"],
                    "dataset": r["dataset"],
                    "authority": r["authority"],
                    "schema_type": r["schema_type"],
                    "caption": r["caption"],
                    "programs": list(r["programs"] or []),
                    "countries": list(r["countries"] or []),
                    "identifiers": r["identifiers"] or {},
                    "artifact_id": str(r["artifact_id"]).strip(),
                    "ingested_at": _iso(r["ingested_at"]),
                }
                for r in cur.fetchall()
            ]

        return {
            "entity_id": str(ent["entity_id"]),
            "entity_type": ent["entity_type"],
            "name": ent["canonical_name"],
            "aoi_id": ent["aoi_id"],
            "lat": float(ent["lat"]) if ent["lat"] is not None else None,
            "lon": float(ent["lon"]) if ent["lon"] is not None else None,
            "h3_r5": _h3_hex(ent["h3_r5"]),
            "attributes": ent["attributes"] or {},
            "artifact_id": str(ent["source_artifact_id"]).strip()
            if ent["source_artifact_id"]
            else None,
            "identifiers": ids,
            "linked_events": linked_events,
            "corporate_edges": corporate_edges,
            "sanctions": sanctions,
        }

    @app.get("/api/sources")
    def get_sources(
        non_commercial_only: bool | None = Query(default=None),
        domain: str | None = Query(default=None),
        include_legacy: bool = Query(default=False),
    ) -> dict[str, Any]:
        """Return canonical 53-source registry (pass ?include_legacy=true for legacy aliases)."""
        import os as _os

        from collectors.registry import SOURCE_BY_ID

        canonical_ids = list(SOURCE_BY_ID.keys())

        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            where_sql = "" if include_legacy else "WHERE s.source_id = ANY(%s)"
            params_sql: tuple[Any, ...] = () if include_legacy else (canonical_ids,)
            cur.execute(
                f"""
                WITH latest_run AS (
                    SELECT DISTINCT ON (source_id)
                        source_id, status, http_status, rows_in, rows_written,
                        duration_ms, error_msg, finished_at
                    FROM collector_runs
                    ORDER BY source_id, finished_at DESC, id DESC
                )
                SELECT s.source_id, s.display_name, s.domain, s.ring, s.license_tier,
                       s.license_spdx, s.non_commercial_only, s.redistribution_allowed,
                       s.expected_lag_sec, s.auth_env_vars, s.operational_status,
                       s.base_url, s.rate_limit_rpm, s.requires_api_key, s.enabled,
                       s.notes,
                       lr.status AS last_status, lr.http_status AS last_http_status,
                       lr.rows_written AS last_rows_written,
                       lr.duration_ms AS last_duration_ms,
                       lr.error_msg AS last_error_msg, lr.finished_at AS last_finished_at
                FROM sources s
                LEFT JOIN latest_run lr ON lr.source_id = s.source_id
                {where_sql}
                ORDER BY s.domain, s.ring, s.source_id
                """,
                params_sql,
            )
            rows = cur.fetchall()

        items: list[dict[str, Any]] = []
        for r in rows:
            if (
                non_commercial_only is not None
                and bool(r["non_commercial_only"]) != non_commercial_only
            ):
                continue
            if domain and str(r["domain"]) != domain:
                continue
            env_vars = list(r["auth_env_vars"] or [])
            missing_env = [v for v in env_vars if not _os.environ.get(v, "").strip()]
            items.append(
                {
                    "source_id": r["source_id"],
                    "display_name": r["display_name"],
                    "domain": r["domain"],
                    "ring": r["ring"],
                    "license_tier": r["license_tier"],
                    "license_spdx": r["license_spdx"],
                    "non_commercial_only": bool(r["non_commercial_only"]),
                    "redistribution_allowed": bool(r["redistribution_allowed"]),
                    "expected_lag_sec": int(r["expected_lag_sec"] or 0),
                    "auth_env_vars": env_vars,
                    "missing_env_vars": missing_env,
                    "operational_status": r["operational_status"],
                    "base_url": r["base_url"],
                    "rate_limit_rpm": r["rate_limit_rpm"],
                    "enabled": bool(r["enabled"]),
                    "notes": r["notes"],
                    "last_run": {
                        "status": r["last_status"],
                        "http_status": r["last_http_status"],
                        "rows_written": r["last_rows_written"],
                        "duration_ms": r["last_duration_ms"],
                        "error_msg": r["last_error_msg"],
                        "finished_at": _iso(r["last_finished_at"]),
                    }
                    if r["last_status"]
                    else None,
                }
            )
        from pipeline.signals.health import build_sources_domain_payload

        with _connect() as conn_h:
            sig_payload = build_sources_domain_payload(conn_h)
        return {
            "count": len(items),
            "sources": items,
            **sig_payload,
        }

    @app.get("/api/alerts")
    def get_alerts(
        t_v: str | None = Query(default=None),
        t_k: str | None = Query(default=None),
        include_suppressed: bool = Query(default=True),
        rule_version: str | None = Query(default=None),
        dedup: bool = Query(default=True),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        """Strictly bitemporal cross-domain fusion alerts (deduped by (alert_type, h3_r5))."""
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k else datetime.now(UTC)
        tv_dt = _parse_utc_iso(t_v, "t_v") if t_v else None
        clauses = ["ingested_at <= %s"]
        params: list[Any] = [tk_dt]
        if tv_dt is not None:
            clauses.append("lower(valid_range) <= %s")
            params.append(tv_dt)
        if not include_suppressed:
            clauses.append("suppressed_reason IS NULL")
        if rule_version:
            clauses.append("evidence->>'rule_version' = %s")
            params.append(rule_version)
        fetch_lim = min(2000, max(limit * 4, 250)) if dedup else limit
        params.append(fetch_lim)
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""
                SELECT id, alert_key, alert_type, severity, score, title, summary,
                       aoi_id, h3_r5, lat, lon, evidence, suppressed_reason, ingested_at
                FROM fusion_alerts
                WHERE {" AND ".join(clauses)}
                ORDER BY ingested_at DESC, score DESC
                LIMIT %s
                """,
                params,
            )
            rows = cur.fetchall()
        if dedup:
            deduped: list[dict[str, Any]] = []
            seen_cells: set[tuple[str, str]] = set()
            for r in rows:
                h3_key = _h3_hex(r["h3_r5"]) or str(r["alert_key"])
                dkey = (str(r["alert_type"]), h3_key)
                if dkey in seen_cells:
                    continue
                seen_cells.add(dkey)
                deduped.append(r)
            rows = sorted(
                deduped,
                key=lambda x: (float(x["score"]), _iso(x["ingested_at"]) or ""),
                reverse=True,
            )[:limit]
        else:
            rows = sorted(
                rows,
                key=lambda x: (float(x["score"]), _iso(x["ingested_at"]) or ""),
                reverse=True,
            )[:limit]
        alerts = []
        active_v2_count = 0
        legacy_v1_count = 0
        for r in rows:
            ev = r["evidence"] or {}
            rv = (
                "v2"
                if (
                    ev.get("rule_version") == "v2"
                    or ":v2:" in str(r["alert_key"])
                    or r["alert_type"] == "sanctioned_or_dark_vessel"
                )
                else "v1"
            )
            if rv == "v2" and not r["suppressed_reason"]:
                active_v2_count += 1
            elif rv == "v1":
                legacy_v1_count += 1
            lat_f = float(r["lat"]) if r["lat"] is not None else None
            lon_f = float(r["lon"]) if r["lon"] is not None else None
            alerts.append(
                {
                    "id": str(r["id"]),
                    "alert_key": r["alert_key"],
                    "alert_type": r["alert_type"],
                    "severity": r["severity"],
                    "score": float(r["score"]),
                    "title": r["title"],
                    "summary": r["summary"],
                    "aoi_id": r["aoi_id"],
                    "h3_r5": _h3_hex(r["h3_r5"]),
                    "region_label": _region_label(lat_f, lon_f),
                    "lat": lat_f,
                    "lon": lon_f,
                    "evidence": ev,
                    "suppressed_reason": r["suppressed_reason"],
                    "rule_version": rv,
                    "ingested_at": _iso(r["ingested_at"]),
                }
            )
        return {
            "t_k": tk_dt.isoformat(),
            "count": len(alerts),
            "dedup": dedup,
            "active_v2_count": active_v2_count,
            "legacy_v1_count": legacy_v1_count,
            "alerts": alerts,
        }

    @app.get("/api/layers/extra")
    def get_extra_layers(
        t_v: str | None = Query(default=None),
        t_k: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """Strictly bitemporal (T_v, T_k) adsb.lol mil, GPSJam H3 r4, space weather & feed_items."""
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k else datetime.now(UTC)
        tv_dt = _parse_utc_iso(t_v, "t_v") if t_v else tk_dt
        with _connect() as conn:
            adsb_rows = silver.query_at(conn, dataset="adsb_states", t_k=tk_dt, t_v_end=tv_dt)
            gpsjam_rows = silver.query_at(conn, dataset="gpsjam_h3", t_k=tk_dt, t_v_end=tv_dt)
            swpc_rows = silver.query_at(conn, dataset="space_weather", t_k=tk_dt, t_v_end=tv_dt)
            with conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT logical_key, source_id, domain, severity, title, summary, url,
                           tags, source_event_time, metadata, artifact_id, ingested_at
                    FROM feed_items
                    WHERE ingested_at <= %s AND source_event_time <= %s
                    ORDER BY source_event_time DESC, ingested_at DESC
                    LIMIT 400
                    """,
                    (tk_dt, tv_dt),
                )
                raw_feed = cur.fetchall()
                # Deduplicate by logical_key + normalized title and enforce per-source quota
                # so nws_alerts cannot flood out geopolitics/maritime/cyber/macro items.
                feed = []
                seen_keys: set[str] = set()
                seen_titles: set[str] = set()
                per_source: dict[str, int] = {}
                per_source_cap = 12
                for r in raw_feed:
                    lk = str(r["logical_key"])
                    nt = " ".join(str(r["title"] or "").lower().split())[:90]
                    src = str(r["source_id"])
                    if lk in seen_keys or (nt and nt in seen_titles):
                        continue
                    if per_source.get(src, 0) >= per_source_cap:
                        continue
                    seen_keys.add(lk)
                    if nt:
                        seen_titles.add(nt)
                    per_source[src] = per_source.get(src, 0) + 1
                    feed.append(
                        {
                            **{
                                k: v
                                for k, v in r.items()
                                if k not in ("source_event_time", "ingested_at", "artifact_id")
                            },
                            "source_event_time": _iso(r["source_event_time"]),
                            "ingested_at": _iso(r["ingested_at"]),
                            "artifact_id": str(r["artifact_id"]).strip(),
                        }
                    )
                    if len(feed) >= 80:
                        break
        # Deduplicate latest aircraft by icao24 (keep newest event_time)
        latest_ac: dict[str, dict[str, Any]] = {}
        latest_ac_ts: dict[str, str] = {}
        for r in adsb_rows:
            hx = str(r.get("icao24") or "")
            if hx and r.get("lat") is not None and r.get("lon") is not None:
                ev_iso = _iso(r.get("event_time")) or ""
                if hx in latest_ac_ts and ev_iso < latest_ac_ts[hx]:
                    continue
                latest_ac_ts[hx] = ev_iso
                latest_ac[hx] = {
                    "icao24": hx,
                    "callsign": r.get("callsign"),
                    "registration": r.get("registration"),
                    "aircraft_type": r.get("aircraft_type"),
                    "is_military": bool(r.get("is_military")),
                    "lat": float(r["lat"]),
                    "lon": float(r["lon"]),
                    "alt_baro_ft": r.get("alt_baro_ft"),
                    "gs_kn": r.get("gs_kn"),
                    "track_deg": r.get("track_deg"),
                    "squawk": r.get("squawk"),
                    "nac_p": r.get("nac_p"),
                    "source_id": r.get("source_id"),
                    "artifact_id": r.get("artifact_id"),
                    "event_time": _iso(r.get("event_time")),
                    "ingested_at": _iso(r.get("ingested_at")),
                }
        gps_items = [
            {
                "h3_hex": r["h3_hex"],
                "lat": float(r["lat"]),
                "lon": float(r["lon"]),
                "score": float(r["interference_score"]),
                "good": int(r["good_count"]),
                "bad": int(r["bad_count"]),
                "event_time": _iso(r["event_time"]),
            }
            for r in sorted(
                gpsjam_rows, key=lambda x: float(x.get("interference_score") or 0), reverse=True
            )[:800]
        ]
        with _connect() as conn:
            news_res = build_bitemporal_news_graph(
                conn, t_v=tv_dt, t_k=tk_dt, min_confidence=0.45, silver=None
            )
        latest_kp = swpc_rows[-1] if swpc_rows else None
        sorted_ac = sorted(
            latest_ac.values(),
            key=lambda x: str(x.get("event_time") or ""),
            reverse=True,
        )[:2500]
        return {
            "t_k": tk_dt.isoformat(),
            "adsb_aircraft": sorted_ac,
            "gpsjam_cells": gps_items,
            "space_weather": {
                "kp_index": float(latest_kp["kp_index"]),
                "storm_level": latest_kp["storm_level"],
                "event_time": _iso(latest_kp["event_time"]),
            }
            if latest_kp
            else None,
            "feed_items": feed,
            "feed_annotations": news_res.item_annotations,
        }

    @app.get("/api/graph")
    def get_graph(
        t_v: str = Query(..., description="UTC ISO-8601 valid time"),
        t_k: str = Query(..., description="UTC ISO-8601 knowledge cutoff time"),
        aoi_id: str | None = Query(default=None),
        edge_type: str | None = Query(default=None),
        min_confidence: float = Query(default=0.45, ge=0.0, le=1.0),
        limit: int = Query(default=350, ge=10, le=800),
    ) -> dict[str, Any]:
        """Strictly bitemporal cross-domain link analysis graph (T_v, T_k)."""
        tv_dt = _parse_utc_iso(t_v, "t_v")
        tk_dt = _parse_utc_iso(t_k, "t_k")

        nodes_by_id: dict[str, dict[str, Any]] = {}
        edges: list[dict[str, Any]] = []
        edge_seen: set[str] = set()

        def _add_node(node: dict[str, Any]) -> None:
            nid = str(node["id"])
            if nid not in nodes_by_id and len(nodes_by_id) < limit:
                nodes_by_id[nid] = node

        def _add_edge(
            src: str,
            dst: str,
            relation: str,
            *,
            group: str,
            score: float | None = None,
            artifact_id: str | None = None,
            evidence: dict[str, Any] | None = None,
        ) -> None:
            if src not in nodes_by_id or dst not in nodes_by_id or src == dst:
                return
            ekey = f"{src}|{relation}|{dst}"
            if ekey in edge_seen:
                return
            edge_seen.add(ekey)
            edges.append(
                {
                    "id": ekey,
                    "source": src,
                    "target": dst,
                    "relation": relation,
                    "group": group,
                    "score": score,
                    "artifact_id": artifact_id,
                    "evidence": evidence or {},
                }
            )

        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            # 1. Sanctions registry summary (strictly gated by t_k)
            cur.execute(
                """
                SELECT count(*) AS total,
                       count(*) FILTER (WHERE entity_id IS NOT NULL) AS linked
                FROM sanction_entries
                WHERE ingested_at <= %s
                """,
                (tk_dt,),
            )
            s_tot = cur.fetchone() or {"total": 0, "linked": 0}
            cur.execute(
                """
                SELECT schema_type, count(*) AS c
                FROM sanction_entries
                WHERE ingested_at <= %s
                GROUP BY schema_type
                ORDER BY c DESC
                """,
                (tk_dt,),
            )
            by_schema = {str(r["schema_type"]): int(r["c"]) for r in cur.fetchall()}
            cur.execute(
                """
                SELECT COALESCE(authority, 'UNKNOWN') AS auth, count(*) AS c
                FROM sanction_entries
                WHERE ingested_at <= %s
                GROUP BY 1
                ORDER BY c DESC
                """,
                (tk_dt,),
            )
            by_auth = {str(r["auth"]): int(r["c"]) for r in cur.fetchall()}
            sanctions_summary = {
                "total_entries": int(s_tot["total"]),
                "linked_entities": int(s_tot["linked"]),
                "by_schema_type": by_schema,
                "by_authority": by_auth,
            }

            # 2. Fusion alerts (sanctions + EW jamming)
            alert_clauses = ["ingested_at <= %s", "lower(valid_range) <= %s"]
            alert_params: list[Any] = [tk_dt, tv_dt]
            if aoi_id:
                alert_clauses.append("(aoi_id = %s OR aoi_id IS NULL)")
                alert_params.append(aoi_id)
            cur.execute(
                f"""
                SELECT id, alert_key, alert_type, severity, score, title, summary,
                       aoi_id, h3_r5, lat, lon, evidence, suppressed_reason, ingested_at
                FROM fusion_alerts
                WHERE {" AND ".join(alert_clauses)}
                ORDER BY score DESC, ingested_at DESC
                LIMIT 40
                """,
                alert_params,
            )
            alert_rows = cur.fetchall()
            sanction_keys = [
                str((r["evidence"] or {}).get("sanction_key"))
                for r in alert_rows
                if (r["evidence"] or {}).get("sanction_key")
            ]
            sanc_by_key: dict[str, dict[str, Any]] = {}
            if sanction_keys:
                cur.execute(
                    """
                    SELECT entry_key, dataset, authority, schema_type, caption,
                           programs, countries, identifiers, artifact_id, ingested_at
                    FROM sanction_entries
                    WHERE entry_key = ANY(%s) AND ingested_at <= %s
                    """,
                    (sanction_keys, tk_dt),
                )
                for sr in cur.fetchall():
                    sanc_by_key[str(sr["entry_key"])] = dict(sr)

            for r in alert_rows:
                ev = r["evidence"] or {}
                is_sanc = r["alert_type"] == "sanctioned_or_dark_vessel"
                grp = "sanctions" if is_sanc else "ew"
                aid = f"alert:{r['id']}"
                art_id = ev.get("artifact_id") or ev.get("ais_artifact")
                _add_node(
                    {
                        "id": aid,
                        "kind": "alert",
                        "group": grp,
                        "label": r["title"],
                        "sublabel": f"{r['alert_type']} · {round(float(r['score']))}",
                        "severity": r["severity"],
                        "score": float(r["score"]),
                        "lat": float(r["lat"]) if r["lat"] is not None else None,
                        "lon": float(r["lon"]) if r["lon"] is not None else None,
                        "suppressed_reason": r["suppressed_reason"],
                        "artifact_id": str(art_id).strip() if art_id else None,
                        "ingested_at": _iso(r["ingested_at"]),
                        "meta": {
                            "alert_id": str(r["id"]),
                            "alert_key": r["alert_key"],
                            "alert_type": r["alert_type"],
                            "summary": r["summary"],
                            "h3_r5": _h3_hex(r["h3_r5"]),
                            "evidence": ev,
                        },
                    }
                )
                skey = ev.get("sanction_key")
                if skey and str(skey) in sanc_by_key:
                    sr = sanc_by_key[str(skey)]
                    sid = f"sanction:{skey}"
                    _add_node(
                        {
                            "id": sid,
                            "kind": "sanction",
                            "group": "sanctions",
                            "label": sr["caption"],
                            "sublabel": f"{sr['authority'] or sr['dataset']} · {sr['schema_type']}",
                            "severity": "critical",
                            "score": 100.0,
                            "lat": None,
                            "lon": None,
                            "suppressed_reason": None,
                            "artifact_id": str(sr["artifact_id"]).strip(),
                            "ingested_at": _iso(sr["ingested_at"]),
                            "meta": {
                                "entry_key": sr["entry_key"],
                                "dataset": sr["dataset"],
                                "authority": sr["authority"],
                                "schema_type": sr["schema_type"],
                                "programs": list(sr["programs"] or []),
                                "countries": list(sr["countries"] or []),
                                "identifiers": sr["identifiers"] or {},
                            },
                        }
                    )
                    _add_edge(
                        aid,
                        sid,
                        "SANCTION_MATCH",
                        group="sanctions",
                        score=1.0,
                        artifact_id=str(sr["artifact_id"]).strip(),
                        evidence={"sanction_key": skey},
                    )
                mmsi = ev.get("mmsi")
                if mmsi:
                    vid = f"vessel:{mmsi}"
                    _add_node(
                        {
                            "id": vid,
                            "kind": "vessel",
                            "group": "sanctions",
                            "label": f"MMSI {mmsi}",
                            "sublabel": "Live AIS track hit",
                            "severity": "critical" if is_sanc else "info",
                            "score": float(r["score"]),
                            "lat": float(r["lat"]) if r["lat"] is not None else None,
                            "lon": float(r["lon"]) if r["lon"] is not None else None,
                            "suppressed_reason": None,
                            "artifact_id": str(ev["ais_artifact"]).strip()
                            if ev.get("ais_artifact")
                            else None,
                            "ingested_at": _iso(r["ingested_at"]),
                            "meta": {"mmsi": str(mmsi), "ais_artifact": ev.get("ais_artifact")},
                        }
                    )
                    _add_edge(
                        aid,
                        vid,
                        "TRACK_HIT",
                        group="sanctions",
                        score=float(r["score"]) / 100.0,
                        artifact_id=str(ev["ais_artifact"]).strip()
                        if ev.get("ais_artifact")
                        else None,
                        evidence={"mmsi": str(mmsi)},
                    )
                ghex = ev.get("gpsjam_hex")
                if ghex:
                    gid = f"gpsjam:{ghex}"
                    _add_node(
                        {
                            "id": gid,
                            "kind": "gpsjam",
                            "group": "ew",
                            "label": f"H3 {str(ghex)[:10]}",
                            "sublabel": (
                            f"Kp {ev.get('kp_index', '?')} · "
                            f"{round(float(ev.get('score') or 0) * 100)}%"
                        ),
                            "severity": r["severity"],
                            "score": float(r["score"]),
                            "lat": float(r["lat"]) if r["lat"] is not None else None,
                            "lon": float(r["lon"]) if r["lon"] is not None else None,
                            "suppressed_reason": r["suppressed_reason"],
                            "artifact_id": str(art_id).strip() if art_id else None,
                            "ingested_at": _iso(r["ingested_at"]),
                            "meta": {
                                "h3_hex": str(ghex),
                                "score": ev.get("score"),
                                "kp_index": ev.get("kp_index"),
                                "n_obs": ev.get("n_obs"),
                            },
                        }
                    )
                    _add_edge(
                        aid,
                        gid,
                        "EW_INTERFERENCE",
                        group="ew",
                        score=float(ev.get("score") or 0.5),
                        artifact_id=str(art_id).strip() if art_id else None,
                        evidence=ev,
                    )

            # 3. Event links & Event-Entity links (latest <= t_k before retract drop)
            cur.execute(
                """
                WITH latest_events AS (
                    SELECT DISTINCT ON (e.logical_key) e.*
                    FROM events e
                    WHERE e.ingested_at <= %s
                    ORDER BY e.logical_key, e.ingested_at DESC, e.revision_no DESC, e.id DESC
                )
                SELECT id, logical_key, source_id, event_type, summary, event_time,
                       lat, lon, geo_precision, aoi_id, artifact_id, ingested_at
                FROM latest_events
                WHERE record_kind <> 'retract'
                  AND event_time <= %s
                  AND (%s::text IS NULL OR aoi_id = %s::text)
                """,
                (tk_dt, tv_dt, aoi_id, aoi_id),
            )
            active_ev_map = {str(r["id"]): dict(r) for r in cur.fetchall()}
            active_ev_ids = list(active_ev_map.keys())
            if active_ev_ids:
                cur.execute(
                    """
                    WITH latest_links AS (
                        SELECT DISTINCT ON (el.logical_key) el.*
                        FROM event_links el
                        WHERE el.ingested_at <= %s
                        ORDER BY el.logical_key, el.ingested_at DESC,
                                 el.revision_no DESC, el.id DESC
                    )
                    SELECT * FROM latest_links
                    WHERE record_kind <> 'retract'
                      AND src_event_id = ANY(%s::uuid[])
                      AND dst_event_id = ANY(%s::uuid[])
                    ORDER BY logical_key ASC
                    """,
                    (tk_dt, active_ev_ids, active_ev_ids),
                )
                cluster_node_cap = max(60, limit // 4)
                cluster_added = 0
                for r in cur.fetchall():
                    if cluster_added >= cluster_node_cap:
                        break
                    s_ev = active_ev_map[str(r["src_event_id"])]
                    d_ev = active_ev_map[str(r["dst_event_id"])]
                    for ev_row in (s_ev, d_ev):
                        if f"event:{ev_row['id']}" not in nodes_by_id:
                            cluster_added += 1
                        _add_node(
                            {
                                "id": f"event:{ev_row['id']}",
                                "kind": "event",
                                "group": "clusters",
                                "label": (ev_row["summary"] or ev_row["logical_key"])[:48],
                                "sublabel": f"{ev_row['source_id']} · {ev_row['geo_precision']}",
                                "severity": "medium",
                                "score": None,
                                "lat": float(ev_row["lat"]) if ev_row["lat"] is not None else None,
                                "lon": float(ev_row["lon"]) if ev_row["lon"] is not None else None,
                                "suppressed_reason": None,
                                "artifact_id": str(ev_row["artifact_id"]).strip(),
                                "ingested_at": _iso(ev_row["ingested_at"]),
                                "meta": {
                                    "event_id": str(ev_row["id"]),
                                    "logical_key": ev_row["logical_key"],
                                    "source_id": ev_row["source_id"],
                                    "event_type": ev_row["event_type"],
                                    "event_time": _iso(ev_row["event_time"]),
                                    "geo_precision": ev_row["geo_precision"],
                                },
                            }
                        )
                    _add_edge(
                        f"event:{s_ev['id']}",
                        f"event:{d_ev['id']}",
                        r["relation_type"],
                        group="clusters",
                        score=float(r["score"]),
                        artifact_id=str(r["artifact_id"]).strip(),
                        evidence=r["evidence"] or {},
                    )

                cur.execute(
                    """
                    WITH latest_links AS (
                        SELECT DISTINCT ON (el.logical_key) el.*
                        FROM event_entity_links el
                        WHERE el.ingested_at <= %s
                        ORDER BY el.logical_key, el.ingested_at DESC,
                                 el.revision_no DESC, el.id DESC
                    )
                    SELECT ll.*, ent.canonical_name AS entity_name, ent.entity_type,
                           ent.lat AS ent_lat, ent.lon AS ent_lon,
                           ent.source_artifact_id AS ent_artifact_id
                    FROM latest_links ll
                    JOIN entities ent ON ent.entity_id = ll.entity_id
                    WHERE ll.record_kind <> 'retract'
                      AND ll.event_id = ANY(%s::uuid[])
                    ORDER BY ll.logical_key ASC
                    """,
                    (tk_dt, active_ev_ids),
                )
                infra_node_cap = max(50, limit // 5)
                infra_added = 0
                for r in cur.fetchall():
                    if infra_added >= infra_node_cap:
                        break
                    matched_ev = active_ev_map.get(str(r["event_id"]))
                    if not matched_ev:
                        continue
                    if f"event:{matched_ev['id']}" not in nodes_by_id:
                        infra_added += 1
                    if f"entity:{r['entity_id']}" not in nodes_by_id:
                        infra_added += 1
                    _add_node(
                        {
                            "id": f"event:{matched_ev['id']}",
                            "kind": "event",
                            "group": "seismic_infra",
                            "label": (matched_ev["summary"] or matched_ev["logical_key"])[:48],
                            "sublabel": f"{matched_ev['source_id']} · {matched_ev['event_type']}",
                            "severity": "high",
                            "score": None,
                            "lat": float(matched_ev["lat"])
                            if matched_ev["lat"] is not None
                            else None,
                            "lon": float(matched_ev["lon"])
                            if matched_ev["lon"] is not None
                            else None,
                            "suppressed_reason": None,
                            "artifact_id": str(matched_ev["artifact_id"]).strip(),
                            "ingested_at": _iso(matched_ev["ingested_at"]),
                            "meta": {
                                "event_id": str(matched_ev["id"]),
                                "logical_key": matched_ev["logical_key"],
                                "source_id": matched_ev["source_id"],
                                "event_type": matched_ev["event_type"],
                                "event_time": _iso(matched_ev["event_time"]),
                                "geo_precision": matched_ev["geo_precision"],
                            },
                        }
                    )
                    _add_node(
                        {
                            "id": f"entity:{r['entity_id']}",
                            "kind": "entity",
                            "group": "seismic_infra",
                            "label": r["entity_name"],
                            "sublabel": r["entity_type"],
                            "severity": "info",
                            "score": float(r["score"]) * 100.0,
                            "lat": float(r["ent_lat"]) if r["ent_lat"] is not None else None,
                            "lon": float(r["ent_lon"]) if r["ent_lon"] is not None else None,
                            "suppressed_reason": None,
                            "artifact_id": str(r["ent_artifact_id"]).strip()
                            if r["ent_artifact_id"]
                            else None,
                            "ingested_at": _iso(r["ingested_at"]),
                            "meta": {
                                "entity_id": str(r["entity_id"]),
                                "entity_type": r["entity_type"],
                            },
                        }
                    )
                    _add_edge(
                        f"event:{matched_ev['id']}",
                        f"entity:{r['entity_id']}",
                        r["relation_type"],
                        group="seismic_infra",
                        score=float(r["score"]),
                        artifact_id=str(r["artifact_id"]).strip(),
                        evidence=r["evidence"] or {},
                    )

            # 4. Corporate & Supply Chain graph (corporate_edges + SEC filings + GLEIF LEIs)
            cur.execute(
                """
                SELECT ce.id, ce.logical_key, ce.src_entity_id, ce.dst_entity_id,
                       ce.relation_type, ce.label_value, ce.properties,
                       ce.artifact_id, ce.ingested_at,
                       e.canonical_name AS src_name, e.entity_type AS src_type,
                       e.attributes AS src_attrs, e.source_artifact_id AS src_art,
                       COALESCE(
                           jsonb_agg(DISTINCT jsonb_build_object(
                               'scheme', ei.id_scheme, 'value', ei.id_value
                           )) FILTER (WHERE ei.id_scheme IS NOT NULL),
                           '[]'::jsonb
                       ) AS src_ids
                FROM corporate_edges ce
                JOIN entities e ON e.entity_id = ce.src_entity_id
                LEFT JOIN entity_identifiers ei
                  ON ei.entity_id = e.entity_id AND ei.ingested_at <= %s
                WHERE ce.ingested_at <= %s
                GROUP BY ce.id, e.entity_id
                ORDER BY ce.ingested_at DESC
                LIMIT 60
                """,
                (tk_dt, tk_dt),
            )
            corp_rows = cur.fetchall()
            corp_entity_ids: list[str] = []
            corp_tokens: dict[str, str] = {}
            for r in corp_rows:
                cid = f"company:{r['src_entity_id']}"
                corp_entity_ids.append(str(r["src_entity_id"]))
                attrs = r["src_attrs"] or {}
                first_tok = str(r["src_name"]).split()[0].upper()
                if len(first_tok) >= 3:
                    corp_tokens[first_tok] = cid
                _add_node(
                    {
                        "id": cid,
                        "kind": "company",
                        "group": "corporate",
                        "label": r["src_name"],
                        "sublabel": (
                            f"CIK {attrs.get('cik') or (r['properties'] or {}).get('cik') or '?'} · "
                            f"{attrs.get('ticker') or r['label_value'] or ''}"
                        ),
                        "severity": "info",
                        "score": None,
                        "lat": None,
                        "lon": None,
                        "suppressed_reason": None,
                        "artifact_id": str(r["src_art"] or r["artifact_id"]).strip(),
                        "ingested_at": _iso(r["ingested_at"]),
                        "meta": {
                            "entity_id": str(r["src_entity_id"]),
                            "entity_type": r["src_type"],
                            "attributes": attrs,
                            "identifiers": r["src_ids"],
                        },
                    }
                )
                if r["label_value"]:
                    tid = f"ticker:{r['label_value']}"
                    exch = (r["properties"] or {}).get("exchange") or "EQ"
                    _add_node(
                        {
                            "id": tid,
                            "kind": "ticker",
                            "group": "corporate",
                            "label": str(r["label_value"]),
                            "sublabel": f"{exch} · EOD_DELAYED",
                            "severity": "info",
                            "score": None,
                            "lat": None,
                            "lon": None,
                            "suppressed_reason": None,
                            "artifact_id": str(r["artifact_id"]).strip(),
                            "ingested_at": _iso(r["ingested_at"]),
                            "meta": {
                                "ticker": str(r["label_value"]),
                                "exchange": exch,
                                "data_tier": "EOD_DELAYED",
                                "properties": r["properties"] or {},
                            },
                        }
                    )
                    _add_edge(
                        cid,
                        tid,
                        r["relation_type"],
                        group="corporate",
                        score=1.0,
                        artifact_id=str(r["artifact_id"]).strip(),
                        evidence=r["properties"] or {},
                    )

            if corp_entity_ids:
                cur.execute(
                    """
                    SELECT logical_key, title, source_event_time, related_entity_ids,
                           metadata, artifact_id, ingested_at
                    FROM feed_items
                    WHERE source_id = 'sec_edgar'
                      AND ingested_at <= %s
                      AND source_event_time <= %s
                      AND related_entity_ids && %s::uuid[]
                    ORDER BY source_event_time DESC
                    LIMIT 40
                    """,
                    (tk_dt, tv_dt, corp_entity_ids),
                )
                per_corp: dict[str, int] = {}
                for fr in cur.fetchall():
                    rel_ids = [str(u) for u in (fr["related_entity_ids"] or [])]
                    matched = next((u for u in rel_ids if u in corp_entity_ids), None)
                    if not matched or per_corp.get(matched, 0) >= 4:
                        continue
                    per_corp[matched] = per_corp.get(matched, 0) + 1
                    fid = f"filing:{fr['logical_key']}"
                    meta = fr["metadata"] or {}
                    _add_node(
                        {
                            "id": fid,
                            "kind": "filing",
                            "group": "corporate",
                            "label": fr["title"],
                            "sublabel": f"Form {meta.get('form', '?')} · SEC EDGAR",
                            "severity": "info",
                            "score": None,
                            "lat": None,
                            "lon": None,
                            "suppressed_reason": None,
                            "artifact_id": str(fr["artifact_id"]).strip(),
                            "ingested_at": _iso(fr["ingested_at"]),
                            "meta": {
                                "logical_key": fr["logical_key"],
                                "source_id": "sec_edgar",
                                "source_event_time": _iso(fr["source_event_time"]),
                                **meta,
                            },
                        }
                    )
                    _add_edge(
                        f"company:{matched}",
                        fid,
                        "FILED",
                        group="corporate",
                        score=0.9,
                        artifact_id=str(fr["artifact_id"]).strip(),
                        evidence=meta,
                    )

            if corp_tokens:
                cur.execute(
                    """
                    SELECT e.entity_id, e.canonical_name, e.attributes,
                           e.source_artifact_id, e.created_at,
                           COALESCE(
                               jsonb_agg(DISTINCT jsonb_build_object(
                                   'scheme', ei.id_scheme, 'value', ei.id_value
                               )) FILTER (WHERE ei.id_scheme IS NOT NULL),
                               '[]'::jsonb
                           ) AS ids
                    FROM entities e
                    LEFT JOIN entity_identifiers ei
                      ON ei.entity_id = e.entity_id AND ei.ingested_at <= %s
                    WHERE e.attributes->>'source_id' = 'gleif'
                      AND e.created_at <= %s
                    GROUP BY e.entity_id
                    ORDER BY e.canonical_name
                    LIMIT 20
                    """,
                    (tk_dt, tk_dt),
                )
                for lr in cur.fetchall():
                    cname_up = str(lr["canonical_name"]).upper()
                    parent_nid = next(
                        (cid for tok, cid in corp_tokens.items() if tok in cname_up), None
                    )
                    if not parent_nid:
                        continue
                    lid = f"lei:{lr['entity_id']}"
                    attrs = lr["attributes"] or {}
                    _add_node(
                        {
                            "id": lid,
                            "kind": "lei_entity",
                            "group": "corporate",
                            "label": lr["canonical_name"][:46],
                            "sublabel": (
                                f"GLEIF · {attrs.get('jurisdiction', '?')} · "
                                f"{attrs.get('status', '')}"
                            ),
                            "severity": "info",
                            "score": None,
                            "lat": None,
                            "lon": None,
                            "suppressed_reason": None,
                            "artifact_id": str(lr["source_artifact_id"]).strip()
                            if lr["source_artifact_id"]
                            else None,
                            "ingested_at": _iso(lr["created_at"]),
                            "meta": {
                                "entity_id": str(lr["entity_id"]),
                                "attributes": attrs,
                                "identifiers": lr["ids"],
                            },
                        }
                    )
                    _add_edge(
                        parent_nid,
                        lid,
                        "LEI_AFFILIATE",
                        group="corporate",
                        score=0.7,
                        artifact_id=str(lr["source_artifact_id"]).strip()
                        if lr["source_artifact_id"]
                        else None,
                        evidence={"jurisdiction": attrs.get("jurisdiction")},
                    )

            # 5. Deterministic News, Event, Advisory & Entity Link Web (strictly T_v/T_k)
            news_res = build_bitemporal_news_graph(
                conn,
                t_v=tv_dt,
                t_k=tk_dt,
                aoi_id=aoi_id,
                min_confidence=min_confidence,
                silver=silver,
            )
            # Prioritize high-value strategic links BEFORE node `limit` truncation!
            rel_prio = {
                "IMPACTS_CHOKEPOINT": 0,
                "SUPPLY_CHAIN_EXPOSURE": 1,
                "SANCTION_MATCH": 2,
                "SANCTIONED_BY": 2,
                "CORPORATE_EDGE": 3,
                "CORROBORATES": 4,
                "MENTIONS_ENTITY": 5,
                "SAME_STORY_CLUSTER": 6,
                "SPATIOTEMPORAL_NEAR": 7,
            }
            news_node_map = {n["id"]: n for n in news_res.nodes}
            prioritized_edges = sorted(
                news_res.edges,
                key=lambda e: (
                    rel_prio.get(str(e.get("relation") or ""), 99),
                    -float(e.get("confidence", e.get("score") or 0.0)),
                ),
            )
            # First admit endpoints of highest-priority edges within `limit`
            for e in prioritized_edges:
                src_id = e["source"]
                dst_id = e["target"]
                need = int(src_id not in nodes_by_id) + int(
                    dst_id not in nodes_by_id and dst_id != src_id
                )
                if len(nodes_by_id) + need > limit:
                    continue
                if src_id not in nodes_by_id and src_id in news_node_map:
                    nodes_by_id[src_id] = news_node_map[src_id]
                if dst_id not in nodes_by_id and dst_id in news_node_map:
                    nodes_by_id[dst_id] = news_node_map[dst_id]
            for n in news_res.nodes:
                if n["id"] not in nodes_by_id and len(nodes_by_id) < limit:
                    nodes_by_id[n["id"]] = n
            for e in prioritized_edges:
                if (
                    e["source"] in nodes_by_id
                    and e["target"] in nodes_by_id
                    and e["id"] not in edge_seen
                ):
                    edge_seen.add(e["id"])
                    edges.append(e)

        # Optional filtering by edge_type & min_confidence
        out_edges = [
            e
            for e in edges
            if (not edge_type or e["relation"] == edge_type)
            and float(e.get("confidence", e.get("score") or 1.0)) >= min_confidence
        ]
        if edge_type:
            used = {e["source"] for e in out_edges} | {e["target"] for e in out_edges}
            out_nodes = [n for n in nodes_by_id.values() if n["id"] in used]
        else:
            out_nodes = list(nodes_by_id.values())

        by_relation: dict[str, int] = {}
        for e in out_edges:
            rel = str(e["relation"])
            by_relation[rel] = by_relation.get(rel, 0) + 1

        return {
            "t_v": tv_dt.isoformat(),
            "t_k": tk_dt.isoformat(),
            "stats": {
                "node_count": len(out_nodes),
                "edge_count": len(out_edges),
                "sanctions_summary": sanctions_summary,
                "news_stats": news_res.stats,
                "by_relation": dict(sorted(by_relation.items(), key=lambda x: -x[1])),
            },
            "clusters": news_res.clusters[:25],
            "feed_annotations": news_res.item_annotations,
            "nodes": out_nodes,
            "edges": out_edges,
        }

    @app.get("/api/macro")
    def get_macro(
        t_v: str = Query(..., description="UTC ISO-8601 valid time"),
        t_k: str = Query(..., description="UTC ISO-8601 knowledge cutoff time"),
    ) -> dict[str, Any]:
        """Strictly bitemporal (T_v, T_k) Silver space weather, energy, macro EOD, COT & cyber."""
        tv_dt = _parse_utc_iso(t_v, "t_v")
        tk_dt = _parse_utc_iso(t_k, "t_k")

        with _connect() as conn:
            swpc_rows = silver.query_at(conn, dataset="space_weather", t_k=tk_dt, t_v_end=tv_dt)
            eg_rows = silver.query_at(conn, dataset="energy_grid", t_k=tk_dt, t_v_end=tv_dt)
            mkt_rows = silver.query_at(conn, dataset="market_ohlcv", t_k=tk_dt, t_v_end=tv_dt)
            cot_rows = silver.query_at(conn, dataset="cftc_cot", t_k=tk_dt, t_v_end=tv_dt)
            cy_rows = silver.query_at(conn, dataset="cyber_outages", t_k=tk_dt, t_v_end=tv_dt)

        space_weather_series = [
            {
                "event_time": _iso(r["event_time"]),
                "kp_index": float(r["kp_index"]) if r.get("kp_index") is not None else 0.0,
                "a_running": float(r["a_running"]) if r.get("a_running") is not None else None,
                "storm_level": r.get("storm_level") or "G0",
                "artifact_id": str(r["artifact_id"]).strip(),
            }
            for r in sorted(swpc_rows, key=lambda x: str(x.get("event_time") or ""))
        ]

        eg_groups: dict[tuple[str, str, str, str], dict[str, dict[str, Any]]] = {}
        for r in sorted(eg_rows, key=lambda x: str(x.get("event_time") or "")):
            gkey = (
                str(r.get("country_code") or ""),
                str(r.get("source_id") or ""),
                str(r.get("metric") or ""),
                str(r.get("unit") or ""),
            )
            fuel = str(r.get("fuel_or_zone") or "Unknown")
            eg_groups.setdefault(gkey, {})[fuel] = {
                "fuel_or_zone": fuel,
                "value": float(r["value"]) if r.get("value") is not None else 0.0,
                "event_time": _iso(r["event_time"]),
                "artifact_id": str(r["artifact_id"]).strip(),
            }
        energy_grid = []
        agg_labels = {"total", "total generation", "total_generation", "demand", "all"}
        for (cc, src_id, metric, unit), fuel_map in sorted(eg_groups.items()):
            all_items = sorted(fuel_map.values(), key=lambda x: x["value"], reverse=True)
            explicit_total = next(
                (x for x in all_items if x["fuel_or_zone"].strip().lower() in agg_labels),
                None,
            )
            breakdown = [
                x for x in all_items if x["fuel_or_zone"].strip().lower() not in agg_labels
            ]
            # Avoid double-counting REE "Total generation" alongside its component rows!
            total = (
                round(explicit_total["value"], 2)
                if explicit_total is not None
                else round(sum(max(0.0, x["value"]) for x in breakdown), 2)
            )
            latest_time = max((x["event_time"] or "" for x in all_items), default="")
            art_id = (
                explicit_total["artifact_id"]
                if explicit_total is not None
                else (breakdown[0]["artifact_id"] if breakdown else None)
            )
            energy_grid.append(
                {
                    "country_code": cc,
                    "source_id": src_id,
                    "metric": metric,
                    "unit": unit,
                    "total": total,
                    "total_source": "reported_aggregate" if explicit_total else "sum_breakdown",
                    "latest_time": latest_time or None,
                    "artifact_id": art_id,
                    "breakdown": breakdown,
                }
            )

        mkt_by_sym: dict[str, list[dict[str, Any]]] = {}
        for r in sorted(mkt_rows, key=lambda x: str(x.get("trading_date") or "")):
            sym = str(r.get("symbol") or "")
            if sym:
                mkt_by_sym.setdefault(sym, []).append(r)
        market_eod = []
        for sym, srows in sorted(mkt_by_sym.items()):
            latest = srows[-1]
            prev = srows[-2] if len(srows) >= 2 else None
            lclose = float(latest["close"]) if latest.get("close") is not None else 0.0
            pclose = float(prev["close"]) if prev and prev.get("close") is not None else None
            chg_pct = (
                round(((lclose - pclose) / pclose) * 100.0, 2)
                if pclose is not None and pclose != 0
                else None
            )
            market_eod.append(
                {
                    "symbol": sym,
                    "data_tier": "EOD_DELAYED",
                    "latest_close": lclose,
                    "prev_close": pclose,
                    "change_pct": chg_pct,
                    "latest_date": str(latest.get("trading_date") or ""),
                    "volume": float(latest["volume"]) if latest.get("volume") is not None else 0.0,
                    "artifact_id": str(latest["artifact_id"]).strip(),
                    "series": [
                        {
                            "date": str(p.get("trading_date") or ""),
                            "close": float(p["close"]) if p.get("close") is not None else 0.0,
                        }
                        for p in srows
                    ],
                }
            )

        cftc_cot = [
            {
                "market_name": str(r.get("market_name") or ""),
                "cftc_contract_code": str(r.get("cftc_contract_code") or ""),
                "report_date": str(r.get("report_date") or ""),
                "open_interest": float(r["open_interest"])
                if r.get("open_interest") is not None
                else 0.0,
                "noncomm_long": float(r["noncomm_long"])
                if r.get("noncomm_long") is not None
                else 0.0,
                "noncomm_short": float(r["noncomm_short"])
                if r.get("noncomm_short") is not None
                else 0.0,
                "comm_long": float(r["comm_long"]) if r.get("comm_long") is not None else 0.0,
                "comm_short": float(r["comm_short"]) if r.get("comm_short") is not None else 0.0,
                "net_noncomm": float(r["net_noncomm"])
                if r.get("net_noncomm") is not None
                else 0.0,
                "artifact_id": str(r["artifact_id"]).strip(),
            }
            for r in sorted(
                cot_rows,
                key=lambda x: float(x.get("open_interest") or 0.0),
                reverse=True,
            )[:25]
        ]

        # Deduplicate cyber_outages to latest per (country_code, datasource, metric)
        # and compute baseline delta vs. previous snapshot.
        cy_by_key: dict[tuple[str, str, str], list[dict[str, Any]]] = {}
        for r in sorted(cy_rows, key=lambda x: str(x.get("event_time") or "")):
            ck = (
                str(r.get("country_code") or "").upper(),
                str(r.get("datasource") or ""),
                str(r.get("metric") or ""),
            )
            if ck[0]:
                cy_by_key.setdefault(ck, []).append(r)
        cyber_outages = []
        for (cc, ds, metric), c_list in sorted(cy_by_key.items()):
            cur_r = c_list[-1]
            prev_r = c_list[-2] if len(c_list) >= 2 else None
            cur_v = float(cur_r["value"]) if cur_r.get("value") is not None else 0.0
            prev_v = (
                float(prev_r["value"]) if prev_r and prev_r.get("value") is not None else None
            )
            delta = round(cur_v - prev_v, 2) if prev_v is not None else None
            delta_pct = (
                round(((cur_v - prev_v) / prev_v) * 100.0, 2)
                if prev_v is not None and prev_v != 0
                else None
            )
            cyber_outages.append(
                {
                    "country_code": cc,
                    "datasource": ds,
                    "metric": metric,
                    "value": cur_v,
                    "prev_value": prev_v,
                    "delta": delta,
                    "delta_pct": delta_pct,
                    "snapshots": len(c_list),
                    "severity": str(cur_r.get("severity") or "info"),
                    "event_time": _iso(cur_r["event_time"]),
                    "artifact_id": str(cur_r["artifact_id"]).strip(),
                }
            )

        return {
            "t_v": tv_dt.isoformat(),
            "t_k": tk_dt.isoformat(),
            "space_weather_series": space_weather_series,
            "energy_grid": energy_grid,
            "market_eod": market_eod,
            "cftc_cot": cftc_cot,
            "cyber_outages": cyber_outages,
        }

    def _point_in_ring(lon: float, lat: float, ring: list[Any]) -> bool:
        inside = False
        j = len(ring) - 1
        for i in range(len(ring)):
            xi, yi = float(ring[i][0]), float(ring[i][1])
            xj, yj = float(ring[j][0]), float(ring[j][1])
            if ((yi > lat) != (yj > lat)) and (
                lon < (xj - xi) * (lat - yi) / ((yj - yi) or 1e-12) + xi
            ):
                inside = not inside
            j = i
        return inside

    def _point_in_geojson(lon: float, lat: float, geom: dict[str, Any] | None) -> bool:
        if not geom:
            return False
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if gtype == "Polygon" and coords:
            if not _point_in_ring(lon, lat, coords[0]):
                return False
            return not any(_point_in_ring(lon, lat, hole) for hole in coords[1:])
        if gtype == "MultiPolygon":
            for poly in coords:
                if poly and _point_in_ring(lon, lat, poly[0]):
                    if not any(_point_in_ring(lon, lat, hole) for hole in poly[1:]):
                        return True
        return False

    @app.get("/api/theater/cuba")
    def get_cuba_theater(
        t_v: str = Query(..., description="UTC ISO-8601 valid time"),
        t_k: str = Query(..., description="UTC ISO-8601 knowledge cutoff time"),
    ) -> dict[str, Any]:
        """Strictly bitemporal Cuba Full-Island & Caribbean Theater dossier + Site Matrix."""
        import math
        from datetime import timedelta

        from sgp4.api import Satrec, jday

        from collectors.celestrak import _teme_to_geodetic

        tv_dt = _parse_utc_iso(t_v, "t_v")
        tk_dt = _parse_utc_iso(t_k, "t_k")
        bbox = (-88.0, 17.0, -68.0, 31.0)
        def _in_bbox(la: Any, lo: Any) -> bool:
            if la is None or lo is None:
                return False
            fla, flo = float(la), float(lo)
            return bbox[1] <= fla <= bbox[3] and bbox[0] <= flo <= bbox[2]
        tanker_types = {"KC10", "KC135", "K35R", "K35E", "K35T", "KC46", "B762", "A332", "KC30"}
        isr_types = {"E3TF", "E3CF", "RC135", "R135", "P8", "P3", "HC13", "C30J", "MQ9", "RQ4", "E6", "E8"}
        theater_cc = ("CU", "VE", "MX", "DO", "HT", "JM", "BS")

        with _connect() as conn:
            adsb_rows = silver.query_at(conn, dataset="adsb_states", t_k=tk_dt, t_v_end=tv_dt)
            ais_rows = silver.query_at(conn, dataset="ais_positions", t_k=tk_dt, t_v_end=tv_dt)
            gps_rows = silver.query_at(conn, dataset="gpsjam_h3", t_k=tk_dt, t_v_end=tv_dt)
            swpc_rows = silver.query_at(conn, dataset="space_weather", t_k=tk_dt, t_v_end=tv_dt)
            cy_rows = silver.query_at(conn, dataset="cyber_outages", t_k=tk_dt, t_v_end=tv_dt)
            with conn.cursor(row_factory=dict_row) as cur:
                mufh_row = cur.execute(
                    "SELECT geometry_json, artifact_id FROM infra_geometries "
                    "WHERE geom_id='vatspy:fir:MUFH' AND ingested_at <= %s LIMIT 1",
                    (tk_dt,),
                ).fetchone()
                czib_row = cur.execute(
                    "SELECT title, summary, url, source_event_time, metadata, artifact_id "
                    "FROM feed_items WHERE logical_key='easa:czib:2026-10' AND ingested_at <= %s "
                    "LIMIT 1",
                    (tk_dt,),
                ).fetchone()
                metar_rows = cur.execute(
                    """
                    SELECT DISTINCT ON (metadata->>'icao')
                           metadata, source_event_time, artifact_id
                    FROM feed_items
                    WHERE tags @> ARRAY['metar']::text[] AND ingested_at <= %s
                    ORDER BY metadata->>'icao', source_event_time DESC
                    """,
                    (tk_dt,),
                ).fetchall()
                cam_rows = cur.execute(
                    """
                    SELECT entity_id, canonical_name, lat, lon, attributes, source_artifact_id
                    FROM entities
                    WHERE entity_type='camera' AND lat BETWEEN 24.0 AND 26.5
                      AND lon BETWEEN -82.5 AND -79.5
                    LIMIT 20
                    """
                ).fetchall()
                sdr_rows = cur.execute(
                    """
                    SELECT entity_id, canonical_name, lat, lon, attributes, source_artifact_id
                    FROM entities
                    WHERE entity_type='sdr_receiver' AND lat BETWEEN 15.0 AND 32.0
                      AND lon BETWEEN -90.0 AND -65.0
                    LIMIT 25
                    """
                ).fetchall()
                s2_rows = cur.execute(
                    """
                    SELECT scene_id, platform, acquisition_time, cloud_cover_pct,
                           bbox_min_lon, bbox_min_lat, bbox_max_lon, bbox_max_lat,
                           artifact_id, content_type
                    FROM imagery_scenes
                    WHERE aoi_id IN ('cuba_caribbean_theater', 'cuba_florida_strait')
                      AND ingested_at <= %s
                    ORDER BY acquisition_time DESC
                    LIMIT 12
                    """,
                    (tk_dt,),
                ).fetchall()
                gdelt_rows = cur.execute(
                    """
                    SELECT logical_key, summary, event_time, lat, lon, payload, artifact_id
                    FROM events
                    WHERE source_id='gdelt_events' AND aoi_id IN ('cuba_caribbean_theater', 'cuba_florida_strait')
                      AND ingested_at <= %s AND event_time <= %s
                    ORDER BY event_time DESC
                    LIMIT 40
                    """,
                    (tk_dt, tv_dt),
                ).fetchall()
                cuba_sanc = cur.execute(
                    "SELECT count(*) AS total, "
                    "count(*) FILTER (WHERE schema_type='Vessel') AS vessels "
                    "FROM sanction_entries WHERE 'cu' = ANY(countries) "
                    "OR array_to_string(programs,' ') ILIKE '%cuba%' "
                    "OR array_to_string(programs,' ') ILIKE '%gaesa%'"
                ).fetchone()
                tles = cur.execute(
                    """
                    SELECT DISTINCT ON (norad_id)
                           norad_id, name, constellation, line1, line2, epoch
                    FROM satellite_tles WHERE ingested_at <= %s
                    ORDER BY norad_id, epoch DESC, ingested_at DESC
                    """,
                    (tk_dt,),
                ).fetchall()
                alerts_rows = cur.execute(
                    """
                    SELECT id, alert_type, severity, score, title, lat, lon, h3_r5,
                           suppressed_reason, ingested_at
                    FROM fusion_alerts
                    WHERE ingested_at <= %s
                      AND lat BETWEEN 17.0 AND 31.0 AND lon BETWEEN -88.0 AND -68.0
                    ORDER BY score DESC, ingested_at DESC
                    LIMIT 25
                    """,
                    (tk_dt,),
                ).fetchall()
                node_rows = cur.execute(
                    """
                    SELECT entity_id, entity_type, canonical_name, lat, lon, attributes
                    FROM entities
                    WHERE aoi_id='cuba_caribbean_theater'
                      AND entity_type IN ('port', 'airport', 'power_plant', 'facility', 'chokepoint')
                      AND canonical_name NOT LIKE 'node:%%'
                    ORDER BY canonical_name
                    """
                ).fetchall()

        mufh_geom = mufh_row["geometry_json"] if mufh_row else None

        # Deduplicate aircraft & classify inside/outside MUFH + Tanker/ISR/Mil
        ac_map: dict[str, dict[str, Any]] = {}
        for r in adsb_rows:
            hx = str(r.get("icao24") or "")
            if hx and _in_bbox(r.get("lat"), r.get("lon")):
                ac_map[hx] = r
        mil_list, tankers, isr_list = [], [], []
        civil_in_mufh = 0
        civil_out_mufh = 0
        low_nacp = 0
        for r in ac_map.values():
            lat_a, lon_a = float(r["lat"]), float(r["lon"])
            atype = str(r.get("aircraft_type") or "").upper()
            in_m = _point_in_geojson(lon_a, lat_a, mufh_geom) if mufh_geom else False
            is_mil = bool(r.get("is_military"))
            if r.get("nac_p") is not None and int(r["nac_p"]) < 7:
                low_nacp += 1
            item = {
                "icao24": r.get("icao24"),
                "callsign": r.get("callsign"),
                "aircraft_type": r.get("aircraft_type"),
                "registration": r.get("registration"),
                "lat": round(lat_a, 3),
                "lon": round(lon_a, 3),
                "alt_baro_ft": r.get("alt_baro_ft"),
                "in_mufh": in_m,
                "is_tanker": is_mil and atype in tanker_types,
                "is_isr": is_mil and atype in isr_types,
                "artifact_id": str(r.get("artifact_id") or "").strip(),
            }
            if is_mil:
                mil_list.append(item)
                if item["is_tanker"]:
                    tankers.append(item)
                if item["is_isr"]:
                    isr_list.append(item)
            else:
                if in_m:
                    civil_in_mufh += 1
                else:
                    civil_out_mufh += 1

        # Deduplicate AIS vessels inside theater
        ais_map: dict[str, dict[str, Any]] = {}
        for r in ais_rows:
            mm = str(r.get("mmsi") or "")
            if mm and _in_bbox(r.get("lat"), r.get("lon")):
                ais_map[mm] = r

        # Cyber deltas for CU/VE/MX/DO/HT/JM/BS
        cy_hist: dict[str, list[dict[str, Any]]] = {}
        for r in sorted(cy_rows, key=lambda x: str(x.get("event_time") or "")):
            cc = str(r.get("country_code") or "").upper()
            if cc in theater_cc:
                cy_hist.setdefault(cc, []).append(r)
        cyber = []
        for cc in theater_cc:
            lst = cy_hist.get(cc, [])
            cur_v = float(lst[-1]["value"]) if lst and lst[-1].get("value") is not None else None
            prev_v = float(lst[-2]["value"]) if len(lst) >= 2 and lst[-2].get("value") is not None else None
            cyber.append(
                {
                    "country_code": cc,
                    "asns_ris": cur_v,
                    "prev_asns_ris": prev_v,
                    "delta": round(cur_v - prev_v, 1) if (cur_v is not None and prev_v is not None) else None,
                    "snapshots": len(lst),
                    "observed_at": _iso(lst[-1]["event_time"]) if lst else None,
                    "artifact_id": str(lst[-1]["artifact_id"]).strip() if lst else None,
                }
            )

        # GPSJam & Kp
        theater_gps = [r for r in gps_rows if _in_bbox(r.get("lat"), r.get("lon"))]
        latest_kp = float(swpc_rows[-1]["kp_index"]) if swpc_rows and swpc_rows[-1].get("kp_index") is not None else None

        # Next sgp4 overpasses over Havana Port (72h window)
        overpasses = []
        t0 = tk_dt
        for row in tles:
            sat = Satrec.twoline2rv(str(row["line1"]), str(row["line2"]))
            best = None
            min_d = 99999.0
            for sec in range(0, 72 * 3600, 60):
                t_pt = t0 + timedelta(seconds=sec)
                jd, fr = jday(t_pt.year, t_pt.month, t_pt.day, t_pt.hour, t_pt.minute, t_pt.second)
                err, r_km, _ = sat.sgp4(jd, fr)
                if err != 0:
                    continue
                la, lo, alt = _teme_to_geodetic((r_km[0], r_km[1], r_km[2]), jd, fr)
                d = haversine_m(23.1358, -82.3477, la, lo) / 1000.0
                if d < min_d:
                    min_d = d
                    best = (t_pt, alt, d)
            if best:
                overpasses.append(
                    {
                        "name": row["name"],
                        "constellation": row["constellation"],
                        "pass_time": best[0].isoformat(),
                        "distance_km": round(best[2], 1),
                        "alt_km": round(best[1], 0),
                    }
                )
        overpasses.sort(key=lambda x: x["pass_time"])

        # Key METAR lookup
        metars = [
            {**(r["metadata"] or {}), "observed_at": _iso(r["source_event_time"]), "artifact_id": str(r["artifact_id"]).strip()}
            for r in metar_rows
        ]
        metar_by_icao = {str(m.get("icao") or ""): m for m in metars}

        # Site Readiness & Signal Matrix
        site_matrix = []
        station_hint = {
            "Port of Havana": "MUHA",
            "Port of Mariel": "MUHA",
            "Mariel Power Plant (CTE Máximo Gómez)": "MUHA",
            "San Antonio de los Baños Airfield": "MUHA",
            "Santa Cruz Power Plant (CTE Ernesto Guevara)": "MUVR",
            "Port of Matanzas": "MUVR",
            "Camagüey Airport": "MUCM",
            "Playa Covarrubias": "MUCU",
            "Felton Power Plant (CTE Lidio Ramón Pérez)": "MUCU",
            "Port of Santiago de Cuba": "MUCU",
            "Guantánamo Bay Naval Base": "MUGM",
            "MacDill AFB": "KTPA",
            "Cecil Airport": "KJAX",
            "NAS Key West": "KEYW",
            "Port of Haina": "MDSD",
        }
        s2_scenes = [
            {
                "scene_id": s["scene_id"],
                "platform": s["platform"],
                "acquisition_time": _iso(s["acquisition_time"]),
                "cloud_cover_pct": float(s["cloud_cover_pct"]) if s["cloud_cover_pct"] is not None else None,
                "bbox": [float(s["bbox_min_lon"]), float(s["bbox_min_lat"]), float(s["bbox_max_lon"]), float(s["bbox_max_lat"])],
                "artifact_id": str(s["artifact_id"]).strip(),
            }
            for s in s2_rows
        ]
        for n in node_rows:
            nlat, nlon = float(n["lat"]), float(n["lon"])
            near_mil = 0
            for a in mil_list:
                alat = a.get("lat")
                alon = a.get("lon")
                if isinstance(alat, (int, float)) and isinstance(alon, (int, float)):
                    if haversine_m(nlat, nlon, float(alat), float(alon)) <= 120_000:
                        near_mil += 1
            near_ais = sum(
                1 for v in ais_map.values()
                if v.get("lat") is not None and haversine_m(nlat, nlon, float(v["lat"]), float(v["lon"])) <= 90_000
            )
            near_news = sum(
                1 for g in gdelt_rows
                if g.get("lat") is not None and g.get("lon") is not None
                and haversine_m(nlat, nlon, float(g["lat"]), float(g["lon"])) <= 90_000
            )
            matched_s2 = next(
                (sc for sc in s2_scenes if sc["bbox"][0] <= nlon <= sc["bbox"][2] and sc["bbox"][1] <= nlat <= sc["bbox"][3]),
                None,
            )
            icao = station_hint.get(str(n["canonical_name"]), "")
            wx = metar_by_icao.get(icao)
            site_matrix.append(
                {
                    "entity_id": str(n["entity_id"]),
                    "name": n["canonical_name"],
                    "kind": n["entity_type"],
                    "lat": round(nlat, 4),
                    "lon": round(nlon, 4),
                    "near_mil": near_mil,
                    "near_ais": near_ais,
                    "near_news": near_news,
                    "metar_icao": icao or None,
                    "flt_cat": wx.get("flt_cat") if wx else None,
                    "visib": wx.get("visib") if wx else None,
                    "latest_s2_date": matched_s2["acquisition_time"][:10] if matched_s2 else None,
                    "s2_cloud_pct": matched_s2["cloud_cover_pct"] if matched_s2 else None,
                }
            )

        return {
            "t_v": tv_dt.isoformat(),
            "t_k": tk_dt.isoformat(),
            "bbox": list(bbox),
            "czib": {
                "title": czib_row["title"],
                "summary": czib_row["summary"],
                "url": czib_row["url"],
                "metadata": czib_row["metadata"],
                "artifact_id": str(czib_row["artifact_id"]).strip(),
            } if czib_row else None,
            "airspace": {
                "mufh_polygon_loaded": mufh_geom is not None,
                "total_aircraft": len(ac_map),
                "mil_count": len(mil_list),
                "tanker_count": len(tankers),
                "isr_count": len(isr_list),
                "low_nacp_count": low_nacp,
                "civil_inside_mufh": civil_in_mufh,
                "civil_outside_mufh": civil_out_mufh,
                "mil_aircraft": mil_list[:40],
            },
            "maritime": {
                "ais_vessels": len(ais_map),
                "ofac_cuba_entries": int(cuba_sanc["total"]) if cuba_sanc else 0,
                "ofac_cuba_vessels": int(cuba_sanc["vessels"]) if cuba_sanc else 0,
            },
            "cyber": cyber,
            "ew": {
                "gpsjam_cells": len(theater_gps),
                "kp_index": latest_kp,
                "suppressed_by_kp": latest_kp is not None and latest_kp >= 5.0,
            },
            "metars": metars,
            "overpasses": overpasses,
            "imagery_scenes": s2_scenes,
            "s1_latest_note": "S1D_IW_GRDH_1SDV_20261226T111821 (2026-12-26T11:18Z · PREVIEW_UNCALIBRATED)",
            "gdelt_recent": [
                {
                    "logical_key": g["logical_key"],
                    "summary": g["summary"],
                    "event_time": _iso(g["event_time"]),
                    "lat": float(g["lat"]) if g["lat"] is not None else None,
                    "lon": float(g["lon"]) if g["lon"] is not None else None,
                    "artifact_id": str(g["artifact_id"]).strip(),
                }
                for g in gdelt_rows[:20]
            ],
            "alerts": [
                {
                    "id": str(a["id"]),
                    "alert_type": a["alert_type"],
                    "severity": a["severity"],
                    "score": float(a["score"]),
                    "title": a["title"],
                    "lat": float(a["lat"]) if a["lat"] is not None else None,
                    "lon": float(a["lon"]) if a["lon"] is not None else None,
                    "region_label": _region_label(
                        float(a["lat"]) if a["lat"] is not None else None,
                        float(a["lon"]) if a["lon"] is not None else None,
                    ),
                    "suppressed_reason": a["suppressed_reason"],
                }
                for a in alerts_rows
            ],
            "cameras": [
                {
                    "name": c["canonical_name"],
                    "lat": float(c["lat"]),
                    "lon": float(c["lon"]),
                    "url": (c["attributes"] or {}).get("url"),
                }
                for c in cam_rows
            ],
            "sdr_receivers": [
                {
                    "name": s["canonical_name"],
                    "lat": float(s["lat"]),
                    "lon": float(s["lon"]),
                    "url": (s["attributes"] or {}).get("url"),
                }
                for s in sdr_rows
            ],
            "site_matrix": site_matrix,
        }

    @app.get("/api/iw/theaters")
    def get_iw_theaters(
        t_k: str | None = Query(default=None),
    ) -> dict[str, Any]:
        """Strictly bitemporal live L0->L4 status across all 8 global strategic theaters."""
        from pipeline.iw.live_runner import GLOBAL_THEATERS, THEATER_BY_ID
        from pipeline.iw.state_machine import LEVEL_ORDER

        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k else datetime.now(UTC)
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            rows = cur.execute(
                """
                SELECT DISTINCT ON (theater_id)
                    theater_id, t_k, t_v, level, horizon_class, p_calibrated, total_llr,
                    warmup_baseline, active_families, escalation_families, physical_families,
                    family_llrs, baseline_days, top_evidence, engine_version
                FROM iw_state
                WHERE t_k <= %s
                ORDER BY theater_id, t_k DESC
                """,
                (tk_dt,),
            ).fetchall()
            tr_rows = cur.execute(
                """
                SELECT theater_id, from_level, to_level, horizon_class, t_k, p_calibrated
                FROM iw_transitions
                WHERE t_k <= %s
                ORDER BY t_k DESC
                LIMIT 20
                """,
                (tk_dt,),
            ).fetchall()
        by_id = {str(r["theater_id"]): r for r in rows}
        items = []
        for th in GLOBAL_THEATERS:
            r = by_id.get(th.theater_id)
            if r:
                items.append(
                    {
                        "theater_id": th.theater_id,
                        "name": th.name,
                        "countries": list(th.countries),
                        "center": list(th.center),
                        "zoom": th.zoom,
                        "aoi_id": th.aoi_id,
                        "t_k": _iso(r["t_k"]),
                        "level": r["level"],
                        "horizon_class": r["horizon_class"],
                        "p_calibrated": float(r["p_calibrated"]),
                        "total_llr": float(r["total_llr"]),
                        "warmup_baseline": bool(r["warmup_baseline"]),
                        "active_families": list(r["active_families"] or []),
                        "escalation_families": list(r["escalation_families"] or []),
                        "physical_families": list(r["physical_families"] or []),
                        "family_llrs": r["family_llrs"] or {},
                        "baseline_days": r["baseline_days"]
                        or {"air": 0.0, "sea": 0.0, "target": 7.0},
                        "top_evidence": r["top_evidence"] or [],
                        "engine_version": r["engine_version"],
                    }
                )
            else:
                items.append(
                    {
                        "theater_id": th.theater_id,
                        "name": th.name,
                        "countries": list(th.countries),
                        "center": list(th.center),
                        "zoom": th.zoom,
                        "aoi_id": th.aoi_id,
                        "t_k": None,
                        "level": "L0_NORMAL",
                        "horizon_class": "baseline",
                        "p_calibrated": 0.001,
                        "total_llr": 0.0,
                        "warmup_baseline": True,
                        "active_families": [],
                        "escalation_families": [],
                        "physical_families": [],
                        "family_llrs": {},
                        "baseline_days": {"air": 0.0, "sea": 0.0, "target": 7.0},
                        "top_evidence": [],
                        "engine_version": "v2.2",
                    }
                )
        items.sort(
            key=lambda x: (LEVEL_ORDER.get(str(x["level"]), 0), float(x["total_llr"])),
            reverse=True,
        )
        return {
            "t_k": tk_dt.isoformat(),
            "count": len(items),
            "theaters": items,
            "recent_transitions": [
                {
                    "theater_id": tr["theater_id"],
                    "theater_name": THEATER_BY_ID[tr["theater_id"]].name
                    if tr["theater_id"] in THEATER_BY_ID
                    else tr["theater_id"],
                    "from_level": tr["from_level"],
                    "to_level": tr["to_level"],
                    "horizon_class": tr["horizon_class"],
                    "t_k": _iso(tr["t_k"]),
                    "p_calibrated": float(tr["p_calibrated"]),
                }
                for tr in tr_rows
            ],
        }

    @app.get("/api/hotspots")
    def list_hotspots(
        t_k: str | None = Query(default=None),
        kind: str | None = Query(default=None),
        limit: int = Query(default=40, ge=1, le=100),
    ) -> dict[str, Any]:
        """Strictly bitemporal unified global hotspots (8 fixed theaters + dynamic H3 clusters)."""
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k else datetime.now(UTC)
        rank_map = {
            "L0_NORMAL": 0,
            "L1_WATCH": 1,
            "L2_ELEVATED": 2,
            "L3_HIGH": 3,
            "L4_UNCORROBORATED": 4,
            "L4_CONFIRMED": 5,
        }
        with _connect() as conn:
            with conn.cursor() as cur:
                if kind in ("theater", "dynamic"):
                    cur.execute(
                        """
                        SELECT
                            hotspot_id, t_k, t_v, kind, name, country_iso2,
                            h3_r3, h3_r4, lat, lon, bbox, level, score,
                            signal_domains, event_count, gpsjam_cells,
                            mil_aircraft_count, alert_count, warmup_baseline,
                            evidence, artifact_ids
                        FROM hotspots
                        WHERE t_k = (SELECT max(t_k) FROM hotspots WHERE t_k <= %s)
                          AND kind = %s
                        ORDER BY score DESC
                        """,
                        (tk_dt, kind),
                    )
                else:
                    cur.execute(
                        """
                        SELECT
                            hotspot_id, t_k, t_v, kind, name, country_iso2,
                            h3_r3, h3_r4, lat, lon, bbox, level, score,
                            signal_domains, event_count, gpsjam_cells,
                            mil_aircraft_count, alert_count, warmup_baseline,
                            evidence, artifact_ids
                        FROM hotspots
                        WHERE t_k = (SELECT max(t_k) FROM hotspots WHERE t_k <= %s)
                        ORDER BY score DESC
                        """,
                        (tk_dt,),
                    )
                cols = [d.name for d in cur.description or ()]
                rows = [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
        items = [
            {
                "hotspot_id": str(r["hotspot_id"]),
                "t_k": _iso(r["t_k"]),
                "t_v": _iso(r["t_v"]),
                "kind": str(r["kind"]),
                "name": str(r["name"]),
                "country_iso2": r["country_iso2"],
                "lat": float(r["lat"]),
                "lon": float(r["lon"]),
                "bbox": list(r["bbox"] or []),
                "level": str(r["level"]),
                "score": float(r["score"]),
                "signal_domains": list(r["signal_domains"] or []),
                "event_count": int(r["event_count"]),
                "gpsjam_cells": int(r["gpsjam_cells"]),
                "mil_aircraft_count": int(r["mil_aircraft_count"]),
                "alert_count": int(r["alert_count"]),
                "warmup_baseline": bool(r["warmup_baseline"]),
                "evidence": r["evidence"] or {},
                "artifact_ids": list(r["artifact_ids"] or []),
            }
            for r in rows
        ]
        items.sort(
            key=lambda x: (rank_map.get(str(x["level"]), 0), float(x["score"])),
            reverse=True,
        )
        return {
            "t_k": tk_dt.isoformat(),
            "count": len(items[:limit]),
            "theater_count": sum(1 for x in items if x["kind"] == "theater"),
            "dynamic_count": sum(1 for x in items if x["kind"] == "dynamic"),
            "hotspots": items[:limit],
        }

    @app.get("/api/conclusions")
    def list_conclusions(
        t_k: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=60),
    ) -> dict[str, Any]:
        """Strictly bitemporal Situation / Conclusion Cards with quote-verified claims."""
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k else datetime.now(UTC)
        rank_map = {
            "L1_WATCH": 1,
            "L2_ELEVATED": 2,
            "L3_HIGH": 3,
            "L4_UNCORROBORATED": 4,
            "L4_CONFIRMED": 5,
        }
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        conclusion_id, t_k, t_v, hotspot_id, headline,
                        confidence_tier, supporting_signals,
                        contradicting_or_missing_signals, linked_entities,
                        exposed_infrastructure, verified_claims,
                        downstream_impact_hypothesis, artifact_ids, engine_version
                    FROM conclusions
                    WHERE t_k = (SELECT max(t_k) FROM conclusions WHERE t_k <= %s)
                    """,
                    (tk_dt,),
                )
                cols = [d.name for d in cur.description or ()]
                rows = [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
        items = [
            {
                "conclusion_id": str(r["conclusion_id"]),
                "t_k": _iso(r["t_k"]),
                "t_v": _iso(r["t_v"]),
                "hotspot_id": r["hotspot_id"],
                "headline": str(r["headline"]),
                "confidence_tier": str(r["confidence_tier"]),
                "supporting_signals": r["supporting_signals"] or [],
                "contradicting_or_missing_signals": r["contradicting_or_missing_signals"] or [],
                "linked_entities": r["linked_entities"] or [],
                "exposed_infrastructure": r["exposed_infrastructure"] or [],
                "verified_claims": r["verified_claims"] or [],
                "downstream_impact_hypothesis": str(r["downstream_impact_hypothesis"]),
                "artifact_ids": list(r["artifact_ids"] or []),
                "engine_version": str(r["engine_version"]),
            }
            for r in rows
        ]
        items.sort(
            key=lambda x: (
                rank_map.get(str(x["confidence_tier"]), 0),
                len(x["supporting_signals"]),
            ),
            reverse=True,
        )
        return {
            "t_k": tk_dt.isoformat(),
            "count": len(items[:limit]),
            "conclusions": items[:limit],
        }

    @app.get("/api/verdicts")
    def list_verdicts(
        t_v: str | None = Query(default=None),
        t_k: str | None = Query(default=None),
        limit: int = Query(default=25, ge=1, le=60),
    ) -> dict[str, Any]:
        """Strictly bitemporal zero-prose Situation Verdicts."""
        tk_dt = _parse_utc_iso(t_k, "t_k") if t_k else datetime.now(UTC)
        tv_dt = _parse_utc_iso(t_v, "t_v") if t_v else tk_dt
        with _connect() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    """
                    SELECT
                        verdict_id, t_k, t_v, hotspot_id, name, lat, lon,
                        verdict, category, signal_vs_noise, predicted_next,
                        p_materialize, p_noise_or_spin, horizon_hours,
                        lead_indicators, disqualifiers, evidence_ids,
                        rhetoric_score, physical_commitment_score,
                        active_physical_families, counter_indicators,
                        prediction_market_signal, escalation_level,
                        fast_physical_families, slow_physical_families,
                        engine_mode, guardrail_flags, input_hash, context_summary
                    FROM (
                        SELECT DISTINCT ON (verdict_id)
                            verdict_id, t_k, t_v, hotspot_id, name, lat, lon,
                            verdict, category, signal_vs_noise, predicted_next,
                            p_materialize, p_noise_or_spin, horizon_hours,
                            lead_indicators, disqualifiers, evidence_ids,
                            rhetoric_score, physical_commitment_score,
                            active_physical_families, counter_indicators,
                            prediction_market_signal, escalation_level,
                            fast_physical_families, slow_physical_families,
                            engine_mode, guardrail_flags, input_hash, context_summary
                        FROM verdicts
                        WHERE t_k <= %s AND t_v <= %s
                        ORDER BY verdict_id, t_k DESC
                    ) v
                    ORDER BY p_materialize DESC, verdict_id ASC
                    LIMIT %s
                    """,
                    (tk_dt, tv_dt, limit),
                )
                cols = [d.name for d in cur.description or ()]
                rows = [dict(zip(cols, r, strict=False)) for r in cur.fetchall()]
        from pipeline.signals.aggregator import derive_domain_assessments_from_verdict

        items = [
            {
                "verdict_id": str(r["verdict_id"]),
                "t_k": _iso(r["t_k"]),
                "t_v": _iso(r["t_v"]),
                "hotspot_id": r["hotspot_id"],
                "name": str(r["name"]),
                "lat": float(r["lat"]) if r["lat"] is not None else None,
                "lon": float(r["lon"]) if r["lon"] is not None else None,
                "verdict": str(r["verdict"]),
                "category": str(r["category"]),
                "signal_vs_noise": str(r["signal_vs_noise"]),
                "predicted_next": str(r["predicted_next"]),
                "p_materialize": float(r["p_materialize"]),
                "p_noise_or_spin": float(r["p_noise_or_spin"]),
                "horizon_hours": int(r["horizon_hours"]),
                "lead_indicators": list(r["lead_indicators"] or []),
                "disqualifiers": list(r["disqualifiers"] or []),
                "evidence_ids": list(r["evidence_ids"] or []),
                "rhetoric_score": float(r.get("rhetoric_score") or 0.0),
                "physical_commitment_score": float(r.get("physical_commitment_score") or 0.0),
                "active_physical_families": list(r.get("active_physical_families") or []),
                "domain_assessments": derive_domain_assessments_from_verdict(r),
                "sequence_motifs": list(
                    (r.get("context_summary") or {}).get("sequence_motifs") or []
                ),
                "go_nogo_env": dict((r.get("context_summary") or {}).get("go_nogo_env") or {}),
                "anti_echo_metrics": dict(
                    (r.get("context_summary") or {}).get("anti_echo_metrics") or {}
                ),
                "data_coverage_tag": (r.get("context_summary") or {}).get("data_coverage_tag"),
                "counter_indicators": list(r.get("counter_indicators") or []),
                "prediction_market_signal": str(r.get("prediction_market_signal") or "UNAVAILABLE"),
                "escalation_level": str(r.get("escalation_level") or "L1_WATCH"),
                "fast_physical_families": list(r.get("fast_physical_families") or []),
                "slow_physical_families": list(r.get("slow_physical_families") or []),
                "engine_mode": str(r["engine_mode"]),
                "guardrail_flags": list(r["guardrail_flags"] or []),
                "input_hash": str(r["input_hash"]),
                "context_summary": r["context_summary"] or {},
            }
            for r in rows
        ]
        return {
            "t_v": tv_dt.isoformat(),
            "t_k": tk_dt.isoformat(),
            "count": len(items),
            "verdicts": items,
        }

    @app.get("/api/backtest/latest")
    def get_latest_backtest() -> dict[str, Any]:
        """Return latest saved bitemporal Verdict Engine backtest report."""
        bt_path = Path(__file__).resolve().parents[1] / "data" / "backtests" / "latest.json"
        if not bt_path.exists():
            raise HTTPException(status_code=404, detail="No backtest report generated yet.")
        try:
            payload = json.loads(bt_path.read_text(encoding="utf-8"))
        except Exception as exc:
            raise HTTPException(status_code=500, detail=f"Invalid backtest artifact: {exc}") from exc
        if not isinstance(payload, dict):
            raise HTTPException(status_code=500, detail="Backtest artifact must be a JSON object.")
        return payload

    _viewport_cache: dict[tuple[int, int, int], tuple[float, list[dict[str, Any]], str]] = {}

    @app.get("/api/live/viewport")
    def get_live_viewport(
        lat: float = Query(..., ge=-90, le=90),
        lon: float = Query(..., ge=-180, le=180),
        dist_nm: int = Query(default=250, ge=25, le=250),
    ) -> dict[str, Any]:
        """Worldwide on-zoom real-time ADS-B via public adsb.lol /v2/point (8s TTL cache)."""
        key = (round(lat), round(lon), dist_nm)
        now_mono = time.monotonic()
        cached_entry = _viewport_cache.get(key)
        if cached_entry and now_mono - cached_entry[0] < 8.0:
            return {
                "aircraft": cached_entry[1],
                "fetched_at": cached_entry[2],
                "cached": True,
            }

        now_iso = datetime.now(UTC).isoformat()
        url = f"https://api.adsb.lol/v2/point/{lat:.3f}/{lon:.3f}/{dist_nm}"
        try:
            with httpx.Client(timeout=4.0) as client:
                resp = client.get(url)
                resp.raise_for_status()
                doc = resp.json()
        except Exception:
            return {"aircraft": [], "fetched_at": now_iso, "cached": False}

        now_raw = doc.get("now")
        try:
            base_ts = (
                datetime.fromtimestamp(
                    float(now_raw) / 1000.0 if float(now_raw) > 1e12 else float(now_raw),
                    tz=UTC,
                ).isoformat()
                if now_raw
                else now_iso
            )
        except (TypeError, ValueError):
            base_ts = now_iso

        aircraft: list[dict[str, Any]] = []
        for ac in doc.get("ac") or []:
            if not isinstance(ac, dict):
                continue
            hex_id = str(ac.get("hex") or "").strip().lower()
            ac_lat = ac.get("lat")
            ac_lon = ac.get("lon")
            if not hex_id or ac_lat is None or ac_lon is None:
                continue
            try:
                lat_f = float(ac_lat)
                lon_f = float(ac_lon)
            except (TypeError, ValueError):
                continue
            if not (-90.0 <= lat_f <= 90.0 and -180.0 <= lon_f <= 180.0):
                continue
            alt_baro = ac.get("alt_baro")
            try:
                alt_b: float | None = 0.0 if alt_baro == "ground" else (float(alt_baro) if alt_baro is not None else None)
            except (TypeError, ValueError):
                alt_b = None
            gs_raw = ac.get("gs")
            trk_raw = ac.get("track")
            nac_raw = ac.get("nac_p")
            db_flags = ac.get("dbFlags") or 0
            try:
                is_mil = bool(int(db_flags) & 1)
            except (TypeError, ValueError):
                is_mil = False
            aircraft.append(
                {
                    "icao24": hex_id,
                    "callsign": str(ac.get("flight") or "").strip() or None,
                    "registration": str(ac.get("r") or "").strip() or None,
                    "aircraft_type": str(ac.get("t") or "").strip() or None,
                    "is_military": is_mil,
                    "lat": lat_f,
                    "lon": lon_f,
                    "alt_baro_ft": alt_b,
                    "gs_kn": float(gs_raw) if isinstance(gs_raw, (int, float)) else None,
                    "track_deg": float(trk_raw) if isinstance(trk_raw, (int, float)) else None,
                    "squawk": str(ac.get("squawk") or "").strip() or None,
                    "nac_p": int(nac_raw) if isinstance(nac_raw, (int, float)) else None,
                    "source_id": "adsb_lol_live",
                    "artifact_id": "",
                    "event_time": base_ts,
                    "ingested_at": now_iso,
                }
            )
            if len(aircraft) >= 600:
                break

        if len(_viewport_cache) > 64:
            oldest_key = min(_viewport_cache, key=lambda k: _viewport_cache[k][0])
            _viewport_cache.pop(oldest_key, None)
        _viewport_cache[key] = (now_mono, aircraft, now_iso)
        return {"aircraft": aircraft, "fetched_at": now_iso, "cached": False}

    @app.get("/api/shadow/summary")
    def get_shadow_summary() -> dict[str, Any]:
        """Read-only summary of the immutable `shadow_eval` paper-trading ledger."""
        from pipeline.shadow_eval import read_shadow_summary

        return read_shadow_summary()

    @app.get("/api/stream")
    async def stream_updates() -> StreamingResponse:
        """Read-only SSE stream pushing compact deltas when live data updates."""

        def _snapshot_sig() -> dict[str, Any]:
            with _connect() as conn:
                art_n = int((conn.execute("SELECT count(*) FROM artifacts").fetchone() or [0])[0])
                al_n = int(
                    (conn.execute("SELECT count(*) FROM fusion_alerts").fetchone() or [0])[0]
                )
                iw_n = int(
                    (conn.execute("SELECT count(*) FROM iw_transitions").fetchone() or [0])[0]
                )
                run_row = conn.execute(
                    "SELECT max(finished_at) FROM collector_runs"
                ).fetchone()
                last_run = _iso(run_row[0]) if run_row and run_row[0] else None
            return {
                "artifacts": art_n,
                "alerts": al_n,
                "iw_transitions": iw_n,
                "last_collector_run": last_run,
                "ts": datetime.now(UTC).isoformat(),
            }

        async def _gen() -> AsyncGenerator[str, None]:
            prev: dict[str, Any] | None = None
            try:
                while True:
                    cur = _snapshot_sig()
                    if prev is None:
                        yield f"event: hello\ndata: {json.dumps(cur)}\n\n"
                        prev = cur
                    elif (
                        cur["artifacts"] != prev["artifacts"]
                        or cur["alerts"] != prev["alerts"]
                        or cur["iw_transitions"] != prev["iw_transitions"]
                        or cur["last_collector_run"] != prev["last_collector_run"]
                    ):
                        yield f"event: delta\ndata: {json.dumps(cur)}\n\n"
                        prev = cur
                    else:
                        yield ": keepalive\n\n"
                    await asyncio.sleep(2.0)
            except asyncio.CancelledError:
                return

        return StreamingResponse(
            _gen(),
            media_type="text/event-stream",
            headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
        )

    app.include_router(create_v4_router(dsn=db_dsn))

    return app


app = create_app()
