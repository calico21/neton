"""USGS FDSNWS Earthquake GeoJSON collector (no API key required)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    IngestStats,
    enqueue_outbox_job_tx,
    ensure_aoi_tx,
    ensure_source_tx,
    insert_event_versioned_tx,
    record_schema_drift_dlq,
    upsert_artifact_tx,
    write_bronze_first,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore

USGS_SOURCE_ID = "usgs_eq"
USGS_ENDPOINT = "https://earthquake.usgs.gov/fdsnws/event/1/query"


def _ms_to_utc(epoch_ms: int | float) -> datetime:
    return datetime.fromtimestamp(float(epoch_ms) / 1000.0, tz=UTC)


def _mag_to_severity(mag: float | None) -> int | None:
    if mag is None:
        return None
    return max(0, min(100, round(mag * 10.0)))


def ingest_usgs_payload(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    fetch_headers: dict[str, str] | None = None,
    ingested_at: datetime | None = None,
    knowledge_mode: str = "live",
) -> IngestStats:
    """Persist raw USGS GeoJSON to Bronze, validate strictly, and upsert versioned events."""
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=USGS_SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
        fetch_headers=fetch_headers,
        knowledge_mode=knowledge_mode,
    )

    inserted = 0
    superseded = 0
    unchanged = 0
    outbox_count = 0
    dlq_count = 0

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=USGS_SOURCE_ID,
            display_name="USGS Earthquake Hazards Program (FDSNWS GeoJSON)",
            domain="earth_sensor",
            license_tier="free_public",
            base_url=USGS_ENDPOINT,
            rate_limit_rpm=30,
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
                source_id=USGS_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="usgs_json_decode_error",
                error_message=str(exc),
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
            return IngestStats(
                source_id=USGS_SOURCE_ID,
                artifact_id=ref.artifact_id,
                artifact_deduplicated=dedup,
                dlq_recorded=1,
            )

        features = doc.get("features") if isinstance(doc, dict) else None
        if (
            not isinstance(doc, dict)
            or doc.get("type") != "FeatureCollection"
            or not isinstance(features, list)
        ):
            record_schema_drift_dlq(
                conn,
                source_id=USGS_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="usgs_schema_drift",
                error_message="Expected GeoJSON FeatureCollection with 'features' list",
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
            return IngestStats(
                source_id=USGS_SOURCE_ID,
                artifact_id=ref.artifact_id,
                artifact_deduplicated=dedup,
                dlq_recorded=1,
            )

        for idx, feat in enumerate(features):
            if not isinstance(feat, dict):
                record_schema_drift_dlq(
                    conn,
                    source_id=USGS_SOURCE_ID,
                    artifact_id=ref.artifact_id,
                    error_class="usgs_feature_schema_drift",
                    error_message=f"features[{idx}] is not an object",
                    raw_snippet=json.dumps(feat)[:512],
                )
                dlq_count += 1
                continue

            feat_id = feat.get("id")
            props = feat.get("properties")
            geom = feat.get("geometry")
            coords = geom.get("coordinates") if isinstance(geom, dict) else None

            if (
                not isinstance(feat_id, str)
                or not feat_id.strip()
                or not isinstance(props, dict)
                or not isinstance(coords, list)
                or len(coords) < 2
                or props.get("time") is None
            ):
                record_schema_drift_dlq(
                    conn,
                    source_id=USGS_SOURCE_ID,
                    artifact_id=ref.artifact_id,
                    error_class="usgs_feature_schema_drift",
                    error_message=f"features[{idx}] missing required id/properties.time/coords",
                    raw_snippet=json.dumps(feat)[:512],
                    context={"json_path": f"$.features[{idx}]"},
                )
                dlq_count += 1
                continue

            try:
                lon = float(coords[0])
                lat = float(coords[1])
                depth_km = float(coords[2]) if len(coords) >= 3 and coords[2] is not None else None
                event_time = _ms_to_utc(props["time"])
                updated_ms = props.get("updated")
                updated_iso = _ms_to_utc(updated_ms).isoformat() if updated_ms is not None else None
                mag = float(props["mag"]) if props.get("mag") is not None else None
            except (TypeError, ValueError) as exc:
                record_schema_drift_dlq(
                    conn,
                    source_id=USGS_SOURCE_ID,
                    artifact_id=ref.artifact_id,
                    error_class="usgs_feature_value_error",
                    error_message=str(exc),
                    raw_snippet=json.dumps(feat)[:512],
                    context={"json_path": f"$.features[{idx}]"},
                )
                dlq_count += 1
                continue

            logical_key = f"usgs:{feat_id}"
            place = str(props.get("place") or "").strip() or None
            mag_type = str(props.get("magType") or "").strip() or None
            summary = f"M{mag:.1f} earthquake — {place}" if mag is not None and place else place

            payload: dict[str, Any] = {
                "mag": mag,
                "mag_type": mag_type,
                "depth_km": depth_km,
                "place": place,
                "status": props.get("status"),
                "tsunami": props.get("tsunami"),
                "url": props.get("url"),
                "upstream_updated_utc": updated_iso,
            }
            outcome, ev_id = insert_event_versioned_tx(
                conn,
                logical_key=logical_key,
                source_id=USGS_SOURCE_ID,
                source_record_id=feat_id,
                aoi_id=aoi.aoi_id,
                event_type="earthquake",
                severity=_mag_to_severity(mag),
                confidence=0.95 if props.get("status") == "reviewed" else 0.75,
                event_time=event_time,
                source_event_time=event_time.isoformat(),
                time_precision="exact",
                valid_from=event_time,
                valid_to=None,
                ingested_at=effective_ingested,
                knowledge_mode=knowledge_mode,
                lat=lat,
                lon=lon,
                geo_precision="point",
                geo_radius_m=None,
                summary=summary,
                payload=payload,
                artifact_id=ref.artifact_id,
                provenance_locator={"json_path": f"$.features[{idx}]", "feature_id": feat_id},
            )
            if outcome == "inserted":
                inserted += 1
            elif outcome == "superseded":
                superseded += 1
            else:
                unchanged += 1

            if outcome in ("inserted", "superseded") and ev_id is not None:
                enqueued = enqueue_outbox_job_tx(
                    conn,
                    job_type="event_postprocess",
                    idempotency_key=f"postprocess:{ev_id}",
                    payload={"event_id": str(ev_id), "source_id": USGS_SOURCE_ID},
                )
                if enqueued:
                    outbox_count += 1

    return IngestStats(
        source_id=USGS_SOURCE_ID,
        artifact_id=ref.artifact_id,
        artifact_deduplicated=dedup,
        events_inserted=inserted,
        events_superseded=superseded,
        events_unchanged=unchanged,
        outbox_enqueued=outbox_count,
        dlq_recorded=dlq_count,
    )


def fetch_and_ingest_usgs(
    *,
    aoi: AoiConfig,
    start: datetime,
    end: datetime,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    client: SafeHttpClient | None = None,
) -> IngestStats:
    """Fetch bounded AOI window from USGS FDSNWS and ingest via Bronze -> PG16."""
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    params: dict[str, Any] = {
        "format": "geojson",
        "starttime": start.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S"),
        "endtime": end.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S"),
        "minlatitude": min_lat,
        "maxlatitude": max_lat,
        "minlongitude": min_lon,
        "maxlongitude": max_lon,
        "orderby": "time-asc",
    }
    own_client = client is None
    http = client or SafeHttpClient(rate_per_sec=0.5, burst=1.0)
    try:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", USGS_ENDPOINT, params=params)
    finally:
        if own_client:
            http.close()

    return ingest_usgs_payload(
        raw_bytes=resp.content,
        uri=resp.url,
        fetched_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        conn=conn,
        fetch_headers=resp.headers,
        ingested_at=fetched_at,
    )
