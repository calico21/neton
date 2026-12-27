"""Shared Bronze/PG16 ingest helpers for the 8-domain Neton collectors."""

from __future__ import annotations

import math
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from psycopg.types.range import TimestamptzRange

from collectors.registry import SOURCE_BY_ID


def safe_float(val: Any) -> float | None:
    """Convert numeric values safely; treats None, '', '-', 'N/A', NaN, Inf as None."""
    if val is None:
        return None
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        f = float(val)
        return f if math.isfinite(f) else None
    s = str(val).strip()
    if not s or s in ("-", "--", "N/A", "n/a", "null", "None", "."):
        return None
    try:
        f = float(s.replace(",", ""))
        return f if math.isfinite(f) else None
    except ValueError:
        return None


def safe_int(val: Any) -> int | None:
    f = safe_float(val)
    return round(f) if f is not None else None


def sync_source_from_registry_tx(conn: psycopg.Connection[Any], source_id: str) -> None:
    """Ensure a canonical source from collectors/registry.py exists with full metadata."""
    spec = SOURCE_BY_ID[source_id]
    conn.execute(
        """
        INSERT INTO sources (
            source_id, display_name, domain, ring, license_tier, license_spdx,
            non_commercial_only, redistribution_allowed, expected_lag_sec,
            auth_env_vars, operational_status, base_url, rate_limit_rpm,
            requires_api_key, enabled, notes, metadata
        )
        VALUES (
            %s, %s, %s, %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s, %s
        )
        ON CONFLICT (source_id) DO NOTHING
        """,
        (
            spec.source_id,
            spec.display_name,
            spec.domain,
            spec.ring,
            spec.license_tier,
            spec.license_spdx,
            spec.non_commercial_only,
            spec.redistribution_allowed,
            spec.expected_lag_sec,
            list(spec.auth_env_vars),
            spec.operational_status,
            spec.base_url,
            spec.rate_limit_rpm,
            bool(spec.auth_env_vars),
            spec.enabled,
            spec.notes,
            Jsonb({"module_hint": spec.module_hint, "interval_sec": spec.interval_sec}),
        ),
    )


def insert_feed_item_tx(
    conn: psycopg.Connection[Any],
    *,
    logical_key: str,
    source_id: str,
    domain: str,
    severity: str,
    title: str,
    summary: str | None,
    url: str | None,
    tags: list[str],
    source_event_time: datetime,
    metadata: dict[str, Any],
    artifact_id: str,
    ingested_at: datetime,
    related_entity_ids: list[UUID] | None = None,
) -> bool:
    """Append an immutable global intel feed item idempotently."""
    sev = severity if severity in ("info", "low", "medium", "high", "critical") else "info"
    row = conn.execute(
        """
        INSERT INTO feed_items (
            logical_key, source_id, domain, severity, title, summary, url,
            tags, related_entity_ids, source_event_time, metadata, artifact_id, ingested_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (logical_key) DO NOTHING
        RETURNING id
        """,
        (
            logical_key,
            source_id,
            domain,
            sev,
            title[:300],
            summary[:2000] if summary else None,
            url,
            tags,
            related_entity_ids or [],
            source_event_time.astimezone(UTC),
            Jsonb(metadata),
            artifact_id,
            ingested_at.astimezone(UTC),
        ),
    ).fetchone()
    return row is not None


def insert_infra_geometry_tx(
    conn: psycopg.Connection[Any],
    *,
    geom_id: str,
    source_id: str,
    aoi_id: str | None,
    layer_type: str,
    name: str | None,
    geometry_json: dict[str, Any],
    properties: dict[str, Any],
    bbox: tuple[float, float, float, float] | None,
    artifact_id: str,
    ingested_at: datetime,
    h3_cells: list[int] | None = None,
) -> bool:
    """Append an immutable vector corridor/polygon idempotently."""
    row = conn.execute(
        """
        INSERT INTO infra_geometries (
            geom_id, source_id, aoi_id, layer_type, name,
            geometry_json, properties,
            bbox_min_lon, bbox_min_lat, bbox_max_lon, bbox_max_lat,
            h3_cells, artifact_id, ingested_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (geom_id) DO NOTHING
        RETURNING geom_id
        """,
        (
            geom_id,
            source_id,
            aoi_id,
            layer_type,
            name,
            Jsonb(geometry_json),
            Jsonb(properties),
            bbox[0] if bbox else None,
            bbox[1] if bbox else None,
            bbox[2] if bbox else None,
            bbox[3] if bbox else None,
            h3_cells or [],
            artifact_id,
            ingested_at.astimezone(UTC),
        ),
    ).fetchone()
    return row is not None


def insert_sanction_entry_tx(
    conn: psycopg.Connection[Any],
    *,
    entry_key: str,
    entity_id: UUID | None,
    dataset: str,
    authority: str | None,
    schema_type: str,
    caption: str,
    programs: list[str],
    countries: list[str],
    identifiers: dict[str, Any],
    raw_id: str,
    artifact_id: str,
    ingested_at: datetime,
) -> bool:
    row = conn.execute(
        """
        INSERT INTO sanction_entries (
            entry_key, entity_id, dataset, authority, schema_type, caption,
            programs, countries, identifiers, raw_id, valid_range, artifact_id, ingested_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (entry_key) DO NOTHING
        RETURNING id
        """,
        (
            entry_key,
            entity_id,
            dataset,
            authority,
            schema_type,
            caption[:400],
            programs,
            countries,
            Jsonb(identifiers),
            raw_id,
            TimestamptzRange(ingested_at.astimezone(UTC), None, "[)"),
            artifact_id,
            ingested_at.astimezone(UTC),
        ),
    ).fetchone()
    return row is not None


def insert_corporate_edge_tx(
    conn: psycopg.Connection[Any],
    *,
    logical_key: str,
    src_entity_id: UUID,
    dst_entity_id: UUID | None,
    relation_type: str,
    label_value: str | None,
    valid_from: datetime,
    valid_to: datetime | None,
    properties: dict[str, Any],
    artifact_id: str,
    ingested_at: datetime,
) -> bool:
    row = conn.execute(
        """
        INSERT INTO corporate_edges (
            logical_key, src_entity_id, dst_entity_id, relation_type,
            label_value, valid_range, properties, artifact_id, ingested_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (logical_key, ingested_at) DO NOTHING
        RETURNING id
        """,
        (
            logical_key,
            src_entity_id,
            dst_entity_id,
            relation_type,
            label_value,
            TimestamptzRange(
                valid_from.astimezone(UTC), valid_to.astimezone(UTC) if valid_to else None, "[)"
            ),
            Jsonb(properties),
            artifact_id,
            ingested_at.astimezone(UTC),
        ),
    ).fetchone()
    return row is not None


def record_collector_run_tx(
    conn: psycopg.Connection[Any],
    *,
    source_id: str,
    status: str,
    rows_in: int = 0,
    rows_written: int = 0,
    duration_ms: int = 0,
    http_status: int | None = None,
    error_msg: str | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> None:
    """Append an observability row into `collector_runs`."""
    now = datetime.now(UTC)
    conn.execute(
        """
        INSERT INTO collector_runs (
            source_id, status, http_status, rows_in, rows_written,
            duration_ms, error_msg, started_at, finished_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
        """,
        (
            source_id,
            status,
            http_status,
            max(0, rows_in),
            max(0, rows_written),
            max(0, duration_ms),
            error_msg[:500] if error_msg else None,
            (started_at or now).astimezone(UTC),
            (finished_at or now).astimezone(UTC),
        ),
    )


def parse_iso_utc(raw: Any, fallback: datetime) -> datetime:
    if isinstance(raw, (int, float)):
        ts = float(raw)
        if ts > 1e12:
            ts /= 1000.0
        try:
            return datetime.fromtimestamp(ts, tz=UTC)
        except (ValueError, OverflowError, OSError):
            return fallback.astimezone(UTC)
    if isinstance(raw, str) and raw.strip():
        s = raw.strip().replace("Z", "+00:00")
        try:
            dt = datetime.fromisoformat(s)
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            pass
    return fallback.astimezone(UTC)
