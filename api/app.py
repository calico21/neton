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

from collectors.core.archive import ZipSafetyError, safe_extract_single_zip_member
from lake.bronze import BronzeIntegrityError, BronzeNotFoundError, BronzeStore
from lake.silver import SilverStore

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

    return app


app = create_app()
