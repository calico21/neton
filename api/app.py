"""Read-only FastAPI backend for Neton dual-time replay & 3D Globe Terminal (Phase 3A).

Strictly read-only (zero mutating endpoints). All queries enforce `ingested_at <= t_k`
and UTC ISO-8601 timestamps. 64-bit H3 BIGINT indices are serialized as hex strings
and decimal strings so JavaScript never loses precision (>2^53).
"""

from __future__ import annotations

import json
import os
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import h3
import psycopg
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response
from psycopg.rows import dict_row

from collectors.celestrak import propagate_satellites_at
from collectors.core.archive import ZipSafetyError, safe_extract_single_zip_member
from lake.bronze import BronzeIntegrityError, BronzeNotFoundError, BronzeStore
from lake.silver import SilverStore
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
        allow_methods=["GET", "OPTIONS"],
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
                tk_dt = _parse_utc_iso(t_k, "t_k")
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

        return {
            "entity_id": str(ent["entity_id"]),
            "entity_type": ent["entity_type"],
            "name": ent["canonical_name"],
            "aoi_id": ent["aoi_id"],
            "lat": float(ent["lat"]) if ent["lat"] is not None else None,
            "lon": float(ent["lon"]) if ent["lon"] is not None else None,
            "h3_r5": _h3_hex(ent["h3_r5"]),
            "artifact_id": str(ent["source_artifact_id"]).strip()
            if ent["source_artifact_id"]
            else None,
            "identifiers": ids,
            "linked_events": linked_events,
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
        return {"count": len(items), "sources": items}

    @app.get("/api/alerts")
    def get_alerts(
        t_v: str | None = Query(default=None),
        t_k: str | None = Query(default=None),
        include_suppressed: bool = Query(default=True),
        rule_version: str | None = Query(default=None),
        limit: int = Query(default=100, ge=1, le=500),
    ) -> dict[str, Any]:
        """Strictly bitemporal cross-domain fusion alerts (with T_v/T_k & suppressed_reason)."""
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
        params.append(limit)
        with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                f"""
                SELECT id, alert_key, alert_type, severity, score, title, summary,
                       aoi_id, h3_r5, lat, lon, evidence, suppressed_reason, ingested_at
                FROM fusion_alerts
                WHERE {" AND ".join(clauses)}
                ORDER BY score DESC, ingested_at DESC
                LIMIT %s
                """,
                params,
            )
            rows = cur.fetchall()
        alerts = [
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
                "lat": float(r["lat"]) if r["lat"] is not None else None,
                "lon": float(r["lon"]) if r["lon"] is not None else None,
                "evidence": r["evidence"],
                "suppressed_reason": r["suppressed_reason"],
                "ingested_at": _iso(r["ingested_at"]),
            }
            for r in rows
        ]
        return {"t_k": tk_dt.isoformat(), "count": len(alerts), "alerts": alerts}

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
                    LIMIT 80
                    """,
                    (tk_dt, tv_dt),
                )
                feed = [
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
                    for r in cur.fetchall()
                ]
        # Deduplicate latest aircraft by icao24
        latest_ac: dict[str, dict[str, Any]] = {}
        for r in adsb_rows:
            hx = str(r.get("icao24") or "")
            if hx and r.get("lat") is not None and r.get("lon") is not None:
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
            )[:400]
        ]
        latest_kp = swpc_rows[-1] if swpc_rows else None
        return {
            "t_k": tk_dt.isoformat(),
            "adsb_aircraft": list(latest_ac.values())[:600],
            "gpsjam_cells": gps_items,
            "space_weather": {
                "kp_index": float(latest_kp["kp_index"]),
                "storm_level": latest_kp["storm_level"],
                "event_time": _iso(latest_kp["event_time"]),
            }
            if latest_kp
            else None,
            "feed_items": feed,
        }

    return app


app = create_app()
