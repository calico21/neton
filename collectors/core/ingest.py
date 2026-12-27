"""Split-brain-safe Bronze -> PostgreSQL transaction ingest helpers."""

from __future__ import annotations

import hashlib
import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from psycopg.types.range import TimestamptzRange

from contracts.core import AoiConfig, ArtifactRef, GeoPrecision, H3Cells
from lake.bronze import BronzeStore
from pipeline.spatial import compute_h3_cells


@dataclass(frozen=True, slots=True)
class IngestStats:
    """Counts emitted by a single collector run."""

    source_id: str
    artifact_id: str
    artifact_deduplicated: bool
    events_inserted: int = 0
    events_superseded: int = 0
    events_unchanged: int = 0
    entities_upserted: int = 0
    identifiers_upserted: int = 0
    outbox_enqueued: int = 0
    dlq_recorded: int = 0


def payload_sha256(obj: dict[str, Any]) -> str:
    """Deterministic SHA-256 fingerprint of normalized event fields for change detection."""
    canonical = json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def ensure_source_tx(
    conn: psycopg.Connection[Any],
    *,
    source_id: str,
    display_name: str,
    domain: str,
    license_tier: str = "free_public",
    base_url: str | None = None,
    rate_limit_rpm: int | None = 60,
    requires_api_key: bool = False,
    enabled: bool = True,
) -> None:
    """Idempotently register a data source."""
    conn.execute(
        """
        INSERT INTO sources (
            source_id, display_name, domain, license_tier, base_url,
            rate_limit_rpm, requires_api_key, enabled
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (source_id) DO UPDATE SET
            display_name = EXCLUDED.display_name,
            base_url = COALESCE(EXCLUDED.base_url, sources.base_url),
            enabled = EXCLUDED.enabled,
            updated_at = clock_timestamp()
        """,
        (
            source_id,
            display_name,
            domain,
            license_tier,
            base_url,
            rate_limit_rpm,
            requires_api_key,
            enabled,
        ),
    )


def ensure_aoi_tx(conn: psycopg.Connection[Any], aoi: AoiConfig) -> None:
    """Idempotently register an AOI from declarative configs/aois.yaml."""
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    conn.execute(
        """
        INSERT INTO aois (
            aoi_id, name, status, priority,
            min_lon, min_lat, max_lon, max_lat,
            h3_cover_res, max_sar_tile_mb, sar_enabled, enabled_layers
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (aoi_id) DO UPDATE SET
            name = EXCLUDED.name,
            status = EXCLUDED.status,
            priority = EXCLUDED.priority,
            min_lon = EXCLUDED.min_lon,
            min_lat = EXCLUDED.min_lat,
            max_lon = EXCLUDED.max_lon,
            max_lat = EXCLUDED.max_lat,
            h3_cover_res = EXCLUDED.h3_cover_res,
            max_sar_tile_mb = EXCLUDED.max_sar_tile_mb,
            sar_enabled = EXCLUDED.sar_enabled,
            enabled_layers = EXCLUDED.enabled_layers,
            updated_at = clock_timestamp()
        """,
        (
            aoi.aoi_id,
            aoi.name,
            aoi.status,
            aoi.priority,
            min_lon,
            min_lat,
            max_lon,
            max_lat,
            aoi.h3_cover_resolution,
            aoi.max_sar_tile_mb,
            aoi.sar_enabled,
            list(aoi.enabled_layers),
        ),
    )


def write_bronze_first(
    bronze: BronzeStore,
    raw_bytes: bytes,
    *,
    source_id: str,
    uri: str,
    content_type: str,
    fetched_at: datetime,
    fetch_headers: dict[str, str] | None = None,
    knowledge_mode: str = "live",
) -> tuple[ArtifactRef, bool]:
    """Persist verified raw payload into Bronze before opening/committing DB rows."""
    res = bronze.write(
        raw_bytes,
        source_id=source_id,
        uri=uri,
        content_type=content_type,
        fetched_at=fetched_at,
        fetch_headers=fetch_headers,
        knowledge_mode=knowledge_mode,  # type: ignore[arg-type]
    )
    return res.artifact, res.deduplicated


def upsert_artifact_tx(
    conn: psycopg.Connection[Any],
    ref: ArtifactRef,
    *,
    ingested_at: datetime | None = None,
) -> None:
    """Insert artifact metadata into PG16 idempotently (never updates immutable row)."""
    if ingested_at is not None:
        conn.execute(
            """
            INSERT INTO artifacts (
                artifact_id, source_id, uri, storage_relpath, compression, content_type,
                raw_size_bytes, stored_size_bytes, stored_sha256, fetch_headers,
                fetched_at, ingested_at, knowledge_mode
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (artifact_id) DO NOTHING
            """,
            (
                ref.artifact_id,
                ref.source_id,
                ref.uri,
                ref.storage_relpath,
                ref.compression,
                ref.content_type,
                ref.raw_size_bytes,
                ref.stored_size_bytes,
                ref.stored_sha256,
                Jsonb(ref.fetch_headers),
                ref.fetched_at,
                ingested_at.astimezone(UTC),
                ref.knowledge_mode,
            ),
        )
        return
    conn.execute(
        """
        INSERT INTO artifacts (
            artifact_id, source_id, uri, storage_relpath, compression, content_type,
            raw_size_bytes, stored_size_bytes, stored_sha256, fetch_headers,
            fetched_at, knowledge_mode
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (artifact_id) DO NOTHING
        """,
        (
            ref.artifact_id,
            ref.source_id,
            ref.uri,
            ref.storage_relpath,
            ref.compression,
            ref.content_type,
            ref.raw_size_bytes,
            ref.stored_size_bytes,
            ref.stored_sha256,
            Jsonb(ref.fetch_headers),
            ref.fetched_at,
            ref.knowledge_mode,
        ),
    )


def insert_event_versioned_tx(
    conn: psycopg.Connection[Any],
    *,
    logical_key: str,
    source_id: str,
    source_record_id: str,
    aoi_id: str | None,
    event_type: str,
    severity: int | None,
    confidence: float | None,
    event_time: datetime,
    source_event_time: str | None,
    time_precision: str,
    valid_from: datetime,
    valid_to: datetime | None,
    ingested_at: datetime,
    knowledge_mode: str,
    lat: float | None,
    lon: float | None,
    geo_precision: GeoPrecision,
    geo_radius_m: float | None,
    summary: str | None,
    payload: dict[str, Any],
    artifact_id: str,
    provenance_locator: dict[str, Any],
) -> tuple[str, UUID | None]:
    """Append an event only when new or materially changed; preserve original ingested_at.

    Returns (outcome, event_id) where outcome in {'inserted', 'superseded', 'unchanged'}.
    """
    ingested_utc = ingested_at.astimezone(UTC)
    fingerprint = payload_sha256(
        {
            "event_type": event_type,
            "severity": severity,
            "confidence": round(confidence, 4) if confidence is not None else None,
            "event_time": event_time.astimezone(UTC).isoformat(),
            "source_event_time": source_event_time,
            "valid_from": valid_from.astimezone(UTC).isoformat(),
            "valid_to": valid_to.astimezone(UTC).isoformat() if valid_to else None,
            "lat": round(lat, 6) if lat is not None else None,
            "lon": round(lon, 6) if lon is not None else None,
            "geo_precision": geo_precision,
            "summary": summary,
            "payload": payload,
        }
    )
    enriched_payload = {**payload, "_neton_content_sha256": fingerprint}

    prev = conn.execute(
        """
        SELECT id, revision_no, record_kind, ingested_at, payload->>'_neton_content_sha256'
        FROM events
        WHERE logical_key = %s
        ORDER BY revision_no DESC
        LIMIT 1
        """,
        (logical_key,),
    ).fetchone()

    if prev is not None:
        prev_id, prev_rev, prev_kind, prev_ingested_at, prev_fp = prev
        if prev_kind != "retract" and prev_fp == fingerprint:
            return "unchanged", prev_id
        if prev_kind == "retract":
            # Do not silently resurrect retracted tombstone.
            return "unchanged", prev_id
        revision_no = int(prev_rev) + 1
        record_kind = "supersede"
        supersedes_id = prev_id
        effective_ingested_at = max(ingested_utc, prev_ingested_at)
    else:
        revision_no = 1
        record_kind = "assert"
        supersedes_id = None
        effective_ingested_at = ingested_utc

    h3_cells: H3Cells | None = (
        compute_h3_cells(lat, lon) if lat is not None and lon is not None else None
    )

    row = conn.execute(
        """
        INSERT INTO events (
            logical_key, revision_no, record_kind, supersedes_id,
            source_id, source_record_id, aoi_id, event_type,
            severity, confidence, event_time, source_event_time, time_precision,
            valid_range, ingested_at, knowledge_mode,
            lat, lon, geo_precision, geo_radius_m,
            h3_r3, h3_r4, h3_r5, h3_r6, h3_r7,
            summary, payload, artifact_id, provenance_locator
        )
        VALUES (
            %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s, %s, %s,
            %s, %s, %s, %s
        )
        RETURNING id
        """,
        (
            logical_key,
            revision_no,
            record_kind,
            supersedes_id,
            source_id,
            source_record_id,
            aoi_id,
            event_type,
            severity,
            confidence,
            event_time.astimezone(UTC),
            source_event_time,
            time_precision,
            TimestamptzRange(
                valid_from.astimezone(UTC),
                valid_to.astimezone(UTC) if valid_to else None,
                "[)",
            ),
            effective_ingested_at,
            knowledge_mode,
            lat,
            lon,
            geo_precision,
            geo_radius_m,
            h3_cells.h3_r3 if h3_cells else None,
            h3_cells.h3_r4 if h3_cells else None,
            h3_cells.h3_r5 if h3_cells else None,
            h3_cells.h3_r6 if h3_cells else None,
            h3_cells.h3_r7 if h3_cells else None,
            summary,
            Jsonb(enriched_payload),
            artifact_id,
            Jsonb(provenance_locator),
        ),
    ).fetchone()
    assert row is not None
    event_id: UUID = row[0]
    return ("inserted" if record_kind == "assert" else "superseded"), event_id


def upsert_entity_with_identifiers_tx(
    conn: psycopg.Connection[Any],
    *,
    entity_type: str,
    canonical_name: str,
    aoi_id: str | None,
    lat: float | None,
    lon: float | None,
    geo_precision: GeoPrecision,
    source_artifact_id: str,
    attributes: dict[str, Any],
    identifiers: list[tuple[str, str]],
) -> tuple[UUID, int]:
    """Idempotently upsert an entity by hard identifiers; returns (entity_id, ids_added)."""
    existing_entity_id: UUID | None = None
    for scheme, value in identifiers:
        found = conn.execute(
            """
            SELECT entity_id FROM entity_identifiers
            WHERE id_scheme = %s AND id_value = %s
            ORDER BY ingested_at DESC
            LIMIT 1
            """,
            (scheme, value),
        ).fetchone()
        if found is not None:
            existing_entity_id = found[0]
            break

    h3_cells: H3Cells | None = (
        compute_h3_cells(lat, lon) if lat is not None and lon is not None else None
    )

    if existing_entity_id is None:
        row = conn.execute(
            """
            INSERT INTO entities (
                entity_type, canonical_name, aoi_id, lat, lon,
                h3_r3, h3_r5, h3_r7, geo_precision, source_artifact_id, attributes
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            RETURNING entity_id
            """,
            (
                entity_type,
                canonical_name,
                aoi_id,
                lat,
                lon,
                h3_cells.h3_r3 if h3_cells else None,
                h3_cells.h3_r5 if h3_cells else None,
                h3_cells.h3_r7 if h3_cells else None,
                geo_precision,
                source_artifact_id,
                Jsonb(attributes),
            ),
        ).fetchone()
        assert row is not None
        entity_id: UUID = row[0]
    else:
        entity_id = existing_entity_id
        conn.execute(
            """
            UPDATE entities
            SET canonical_name = %s,
                aoi_id = COALESCE(%s, aoi_id),
                lat = COALESCE(%s, lat),
                lon = COALESCE(%s, lon),
                h3_r3 = COALESCE(%s, h3_r3),
                h3_r5 = COALESCE(%s, h3_r5),
                h3_r7 = COALESCE(%s, h3_r7),
                geo_precision = %s,
                attributes = attributes || %s,
                updated_at = clock_timestamp()
            WHERE entity_id = %s
            """,
            (
                canonical_name,
                aoi_id,
                lat,
                lon,
                h3_cells.h3_r3 if h3_cells else None,
                h3_cells.h3_r5 if h3_cells else None,
                h3_cells.h3_r7 if h3_cells else None,
                geo_precision,
                Jsonb(attributes),
                entity_id,
            ),
        )

    ids_added = 0
    for scheme, value in identifiers:
        exists_pair = conn.execute(
            """
            SELECT 1 FROM entity_identifiers
            WHERE id_scheme = %s AND id_value = %s
            LIMIT 1
            """,
            (scheme, value),
        ).fetchone()
        if exists_pair is None:
            conn.execute(
                """
                INSERT INTO entity_identifiers (
                    entity_id, id_scheme, id_value, source_artifact_id
                )
                VALUES (%s, %s, %s, %s)
                """,
                (entity_id, scheme, value, source_artifact_id),
            )
            ids_added += 1

    return entity_id, ids_added


def enqueue_outbox_job_tx(
    conn: psycopg.Connection[Any],
    *,
    job_type: str,
    idempotency_key: str,
    payload: dict[str, Any],
    priority: int = 100,
) -> bool:
    """Enqueue an idempotent downstream job; returns True if newly inserted."""
    row = conn.execute(
        """
        INSERT INTO outbox_jobs (job_type, idempotency_key, payload, priority)
        VALUES (%s, %s, %s, %s)
        ON CONFLICT (idempotency_key) DO NOTHING
        RETURNING id
        """,
        (job_type, idempotency_key, Jsonb(payload), priority),
    ).fetchone()
    return row is not None


def record_schema_drift_dlq(
    conn: psycopg.Connection[Any],
    *,
    source_id: str,
    artifact_id: str,
    error_class: str,
    error_message: str,
    raw_snippet: str,
    context: dict[str, Any] | None = None,
) -> None:
    """Write a structured schema-drift rejection to dlq_events (raw artifact already saved)."""
    conn.execute(
        """
        INSERT INTO dlq_events (
            source_id, artifact_id, error_class, error_message,
            retryable, raw_snippet, context
        )
        VALUES (%s, %s, %s, %s, false, %s, %s)
        """,
        (
            source_id,
            artifact_id,
            error_class,
            error_message,
            raw_snippet[:1024],
            Jsonb(context or {}),
        ),
    )
