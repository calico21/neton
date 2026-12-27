"""IGN Spain regional seismology RSS collector (captures M1.0-M3.5 Iberian/Alboran events)."""

from __future__ import annotations

import hashlib
import re
import xml.etree.ElementTree as ET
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

IGN_SOURCE_ID = "ign_eq"
IGN_RSS_URL = "https://www.ign.es/ign/RssTools/sismologia.xml"
_MAG_RE = re.compile(r"magnitud\s+([0-9]+(?:\.[0-9]+)?)", re.IGNORECASE)
_DT_RE = re.compile(r"(\d{2})/(\d{2})/(\d{4})\s+(\d{2}):(\d{2}):(\d{2})")
_PLACE_RE = re.compile(r"en\s+(.+?)\s+en\s+la\s+fecha", re.IGNORECASE)


def ingest_ign_rss(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> IngestStats:
    """Persist IGN RSS XML in Bronze and ingest Iberia/Alboran earthquakes into `events`."""
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=IGN_SOURCE_ID,
        uri=uri,
        content_type="application/xml",
        fetched_at=fetched_at,
        knowledge_mode="live",
    )

    inserted = 0
    superseded = 0
    unchanged = 0
    outbox_count = 0

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=IGN_SOURCE_ID,
            display_name="IGN Spain Seismology RSS",
            domain="earth_sensor",
            license_tier="free_public",
            base_url=IGN_RSS_URL,
            rate_limit_rpm=10,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=effective_ingested)

        try:
            root = ET.fromstring(raw_bytes)
        except ET.ParseError as exc:
            record_schema_drift_dlq(
                conn,
                source_id=IGN_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="ign_xml_parse_error",
                error_message=str(exc),
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
            return IngestStats(
                source_id=IGN_SOURCE_ID,
                artifact_id=ref.artifact_id,
                artifact_deduplicated=dedup,
                dlq_recorded=1,
            )

        for idx, item in enumerate(root.findall("./channel/item"), start=1):
            fields = {el.tag.split("}")[-1]: (el.text or "").strip() for el in item}
            title = fields.get("title", "")
            desc = fields.get("description", "")
            lat_s = fields.get("lat", "")
            lon_s = fields.get("long", "")
            if not lat_s or not lon_s:
                continue
            try:
                lat = float(lat_s)
                lon = float(lon_s)
            except ValueError:
                continue

            m_dt = _DT_RE.search(title) or _DT_RE.search(desc)
            if not m_dt:
                continue
            day, mon, yr, hh, mm, ss = (int(g) for g in m_dt.groups())
            ev_time = datetime(yr, mon, day, hh, mm, ss, tzinfo=UTC)

            m_mag = _MAG_RE.search(desc)
            mag = float(m_mag.group(1)) if m_mag else None
            m_place = _PLACE_RE.search(desc)
            place = m_place.group(1).strip() if m_place else title

            raw_id = f"{yr}{mon:02d}{day:02d}{hh:02d}{mm:02d}{ss:02d}_{lat:.3f}_{lon:.3f}"
            short_hash = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]
            logical_key = f"ign:{short_hash}"
            summary = f"M{mag:.1f} earthquake — {place}" if mag is not None else place

            outcome, ev_id = insert_event_versioned_tx(
                conn,
                logical_key=logical_key,
                source_id=IGN_SOURCE_ID,
                source_record_id=short_hash,
                aoi_id=aoi.aoi_id,
                event_type="earthquake",
                severity=max(0, min(100, round(mag * 10.0))) if mag is not None else None,
                confidence=0.85,
                event_time=ev_time,
                source_event_time=ev_time.isoformat(),
                time_precision="exact",
                valid_from=ev_time,
                valid_to=None,
                ingested_at=effective_ingested,
                knowledge_mode="live",
                lat=lat,
                lon=lon,
                geo_precision="point",
                geo_radius_m=None,
                summary=summary,
                payload={"mag": mag, "place": place, "description": desc, "link": fields.get("link")},
                artifact_id=ref.artifact_id,
                provenance_locator={"rss_item_index": idx, "format": "ign_rss"},
            )
            if outcome == "inserted":
                inserted += 1
            elif outcome == "superseded":
                superseded += 1
            else:
                unchanged += 1

            if outcome in ("inserted", "superseded") and ev_id is not None and enqueue_outbox_job_tx(
                conn,
                job_type="event_ingested" if outcome == "inserted" else "event_superseded",
                idempotency_key=f"postprocess:{ev_id}",
                payload={"event_id": str(ev_id), "source_id": IGN_SOURCE_ID},
            ):
                outbox_count += 1

    return IngestStats(
        source_id=IGN_SOURCE_ID,
        artifact_id=ref.artifact_id,
        artifact_deduplicated=dedup,
        events_inserted=inserted,
        events_superseded=superseded,
        events_unchanged=unchanged,
        outbox_enqueued=outbox_count,
    )


def fetch_and_ingest_ign(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    client: SafeHttpClient | None = None,
) -> IngestStats:
    own = client is None
    http = client or SafeHttpClient(rate_per_sec=0.3, burst=1.0, timeout_s=20.0)
    try:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", IGN_RSS_URL)
    finally:
        if own:
            http.close()
    return ingest_ign_rss(
        raw_bytes=resp.content,
        uri=IGN_RSS_URL,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        conn=conn,
    )
