"""NASA FIRMS Active Fire / Thermal Anomaly CSV collector (env-gated free FIRMS_MAP_KEY)."""

from __future__ import annotations

import csv
import io
import os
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

FIRMS_SOURCE_ID = "nasa_firms"
FIRMS_BASE_URL = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"
REQUIRED_CSV_COLUMNS = frozenset(
    {"latitude", "longitude", "acq_date", "acq_time", "frp", "confidence"}
)


def _confidence_to_float(raw: str) -> float | None:
    val = raw.strip().lower()
    if val in ("h", "high"):
        return 0.9
    if val in ("n", "nominal"):
        return 0.65
    if val in ("l", "low"):
        return 0.35
    try:
        num = float(val)
        return max(0.0, min(1.0, num / 100.0))
    except ValueError:
        return None


def _parse_acq_utc(acq_date: str, acq_time: str) -> datetime:
    t = acq_time.strip().zfill(4)
    return datetime.strptime(f"{acq_date.strip()} {t}", "%Y-%m-%d %H%M").replace(tzinfo=UTC)


def ingest_firms_csv(
    *,
    raw_bytes: bytes,
    uri: str,
    product: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    fetch_headers: dict[str, str] | None = None,
    ingested_at: datetime | None = None,
    knowledge_mode: str = "live",
) -> IngestStats:
    """Persist raw FIRMS CSV to Bronze, validate columns strictly, and upsert thermal events."""
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=FIRMS_SOURCE_ID,
        uri=uri,
        content_type="text/csv",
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
            source_id=FIRMS_SOURCE_ID,
            display_name="NASA FIRMS Active Fire / Thermal Anomalies",
            domain="earth_sensor",
            license_tier="free_key_gated",
            base_url=FIRMS_BASE_URL,
            rate_limit_rpm=20,
            requires_api_key=True,
            enabled=True,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref)

        text = raw_bytes.decode("utf-8", errors="replace")
        reader = csv.DictReader(io.StringIO(text))
        fieldnames = {c.strip() for c in (reader.fieldnames or [])}
        missing = REQUIRED_CSV_COLUMNS - fieldnames
        if missing:
            record_schema_drift_dlq(
                conn,
                source_id=FIRMS_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="firms_csv_schema_drift",
                error_message=f"Missing required CSV columns: {sorted(missing)}",
                raw_snippet=text[:512],
            )
            return IngestStats(
                source_id=FIRMS_SOURCE_ID,
                artifact_id=ref.artifact_id,
                artifact_deduplicated=dedup,
                dlq_recorded=1,
            )

        for row_idx, row in enumerate(reader, start=1):
            try:
                lat = float(row["latitude"])
                lon = float(row["longitude"])
                acq_date = row["acq_date"].strip()
                acq_time = row["acq_time"].strip().zfill(4)
                event_time = _parse_acq_utc(acq_date, acq_time)
                frp = float(row["frp"]) if row.get("frp") else None
                bright_ti4 = float(row["bright_ti4"]) if row.get("bright_ti4") else None
                bright_ti5 = float(row["bright_ti5"]) if row.get("bright_ti5") else None
                conf = _confidence_to_float(row.get("confidence", ""))
            except (KeyError, TypeError, ValueError) as exc:
                record_schema_drift_dlq(
                    conn,
                    source_id=FIRMS_SOURCE_ID,
                    artifact_id=ref.artifact_id,
                    error_class="firms_row_value_error",
                    error_message=str(exc),
                    raw_snippet=str(row)[:512],
                    context={"csv_row": row_idx},
                )
                dlq_count += 1
                continue

            sat = str(row.get("satellite") or "").strip() or None
            inst = str(row.get("instrument") or "").strip() or None
            logical_key = f"firms:{product}:{acq_date}:{acq_time}:{lat:.4f}:{lon:.4f}"
            severity = max(0, min(100, round(frp * 2.0))) if frp is not None else None
            payload: dict[str, Any] = {
                "product": product,
                "satellite": sat,
                "instrument": inst,
                "frp_mw": frp,
                "bright_ti4": bright_ti4,
                "bright_ti5": bright_ti5,
                "confidence_raw": row.get("confidence"),
                "daynight": row.get("daynight"),
            }
            outcome, ev_id = insert_event_versioned_tx(
                conn,
                logical_key=logical_key,
                source_id=FIRMS_SOURCE_ID,
                source_record_id=logical_key,
                aoi_id=aoi.aoi_id,
                event_type="thermal_anomaly",
                severity=severity,
                confidence=conf,
                event_time=event_time,
                source_event_time=f"{acq_date}T{acq_time[:2]}:{acq_time[2:]}:00Z",
                time_precision="minute",
                valid_from=event_time,
                valid_to=None,
                ingested_at=effective_ingested,
                knowledge_mode=knowledge_mode,
                lat=lat,
                lon=lon,
                geo_precision="point",
                geo_radius_m=375.0 if "VIIRS" in product.upper() else 1000.0,
                summary=f"Thermal anomaly FRP={frp:.1f} MW ({product})"
                if frp is not None
                else None,
                payload=payload,
                artifact_id=ref.artifact_id,
                provenance_locator={"csv_row": row_idx, "format": "firms_csv"},
            )
            if outcome == "inserted":
                inserted += 1
            elif outcome == "superseded":
                superseded += 1
            else:
                unchanged += 1

            if (
                outcome in ("inserted", "superseded")
                and ev_id is not None
                and enqueue_outbox_job_tx(
                    conn,
                    job_type="event_postprocess",
                    idempotency_key=f"postprocess:{ev_id}",
                    payload={"event_id": str(ev_id), "source_id": FIRMS_SOURCE_ID},
                )
            ):
                outbox_count += 1

    return IngestStats(
        source_id=FIRMS_SOURCE_ID,
        artifact_id=ref.artifact_id,
        artifact_deduplicated=dedup,
        events_inserted=inserted,
        events_superseded=superseded,
        events_unchanged=unchanged,
        outbox_enqueued=outbox_count,
        dlq_recorded=dlq_count,
    )


def fetch_and_ingest_firms(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    product: str = "VIIRS_SNPP_NRT",
    day_range: int = 2,
    map_key: str | None = None,
    client: SafeHttpClient | None = None,
) -> IngestStats | None:
    """Fetch NASA FIRMS CSV for AOI. Returns None cleanly when FIRMS_MAP_KEY is unset."""
    key = (map_key if map_key is not None else os.environ.get("FIRMS_MAP_KEY", "")).strip()
    if not key:
        return None
    if not (1 <= day_range <= 10):
        raise ValueError(f"FIRMS day_range must be 1..10, got {day_range}")

    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    area = f"{min_lon},{min_lat},{max_lon},{max_lat}"
    url = f"{FIRMS_BASE_URL}/{key}/{product}/{area}/{day_range}"
    redacted_url = f"{FIRMS_BASE_URL}/<REDACTED>/{product}/{area}/{day_range}"

    own_client = client is None
    http = client or SafeHttpClient(rate_per_sec=0.3, burst=1.0)
    try:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", url)
    finally:
        if own_client:
            http.close()

    return ingest_firms_csv(
        raw_bytes=resp.content,
        uri=redacted_url,
        product=product,
        fetched_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        conn=conn,
        fetch_headers=resp.headers,
        ingested_at=fetched_at,
    )
