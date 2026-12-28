"""GDELT 2.0 Events 15-minute export collector (no API key required).

Live-verified format (2026-12-27):
- Index: https://data.gdeltproject.org/gdeltv2/lastupdate.txt (HTTP/2 200 TLS)
- Export URLs inside lastupdate.txt use http:// — upgraded to https:// directly.
- Zip contains 1 TSV member (YYYYMMDDHHMMSS.export.CSV), 61 tab-delimited columns, no header.
- Verified ActionGeo_Type codes:
    0 = unknown
    1 = country   -> geo_precision='country', radius=250_000 m (blocked from r5/r6/r7 joins)
    2 = US state  -> geo_precision='admin1',  radius=75_000 m  (blocked from r5/r6/r7 joins)
    5 = world adm1-> geo_precision='admin1',  radius=75_000 m  (blocked from r5/r6/r7 joins)
    3 = US city   -> geo_precision='admin2',  radius=15_000 m
    4 = world city-> geo_precision='admin2',  radius=15_000 m
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

import httpx
import psycopg

from collectors.core.archive import ZipSafetyError, safe_extract_single_zip_member
from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    enqueue_outbox_job_tx,
    ensure_aoi_tx,
    ensure_source_tx,
    insert_event_versioned_tx,
    record_schema_drift_dlq,
    upsert_artifact_tx,
    write_bronze_first,
)
from contracts.core import AoiConfig, GeoPrecision
from lake.bronze import BronzeStore

GDELT_SOURCE_ID = "gdelt_events"
GDELT_LASTUPDATE_URL = "https://data.gdeltproject.org/gdeltv2/lastupdate.txt"
GDELT_BASE_URL = "https://data.gdeltproject.org/gdeltv2"
GDELT_EXPECTED_COLS = 61
_TS_RE = re.compile(r"(\d{14})\.export\.CSV\.zip$", re.IGNORECASE)
_LOG = logging.getLogger(__name__)

_TRACKING_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "dclid",
        "mc_cid",
        "mc_eid",
        "ref",
        "ref_src",
        "smid",
        "cmpid",
        "ocid",
    }
)


@dataclass(frozen=True, slots=True)
class GdeltSliceStats:
    """Counters for a single GDELT 15-minute export slice."""

    uri: str
    artifact_id: str
    artifact_deduplicated: bool
    total_rows_parsed: int = 0
    rows_in_aoi: int = 0
    rows_outside_aoi: int = 0
    skipped_unknown_geo: int = 0
    malformed_rows: int = 0
    events_inserted: int = 0
    events_superseded: int = 0
    events_unchanged: int = 0
    outbox_enqueued: int = 0
    dlq_recorded: int = 0


def normalize_source_url(raw_url: str) -> tuple[str, str]:
    """Return (normalized_url, normalized_domain) stripping tracking params & fragment."""
    cleaned = raw_url.strip()
    if not cleaned:
        return "", ""
    parsed = urlparse(cleaned)
    host = (parsed.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    filtered_q = [
        (k, v)
        for k, v in parse_qsl(parsed.query, keep_blank_values=False)
        if not k.lower().startswith("utm_") and k.lower() not in _TRACKING_PARAMS
    ]
    filtered_q.sort()
    norm = urlunparse(
        (
            parsed.scheme.lower() or "https",
            host,
            parsed.path.rstrip("/") or "/",
            "",
            urlencode(filtered_q),
            "",
        )
    )
    return norm, host


def map_action_geo_type(raw_type: str) -> tuple[GeoPrecision, float | None]:
    """Map verified GDELT 2.0 ActionGeo_Type code (0..5) to schema geo_precision & radius_m."""
    code = raw_type.strip()
    if code == "1":
        return "country", 250_000.0
    if code in ("2", "5"):
        return "admin1", 75_000.0
    if code in ("3", "4"):
        return "admin2", 15_000.0
    return "unknown", None


def _parse_sqldate(raw: str) -> tuple[datetime, datetime]:
    """Parse YYYYMMDD into canonical UTC half-open [YYYY-MM-DDT00:00Z, next_dayT00:00Z)."""
    d = datetime.strptime(raw.strip(), "%Y%m%d").replace(tzinfo=UTC)
    return d, d + timedelta(days=1)


def _parse_dateadded(raw: str) -> str | None:
    s = raw.strip()
    if len(s) != 14 or not s.isdigit():
        return None
    try:
        return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=UTC).isoformat()
    except ValueError:
        return None


def _opt_float(raw: str) -> float | None:
    s = raw.strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _opt_int(raw: str) -> int | None:
    s = raw.strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        return None


def _in_bbox(lat: float, lon: float, aoi: AoiConfig, margin_deg: float) -> bool:
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    return (min_lat - margin_deg) <= lat <= (max_lat + margin_deg) and (
        min_lon - margin_deg
    ) <= lon <= (max_lon + margin_deg)


def _gdelt_event_type(quad_class: int | None) -> str:
    # QuadClass 3=Verbal Conflict, 4=Material Conflict -> conflict_event
    if quad_class in (3, 4):
        return "conflict_event"
    return "news_incident"


def ingest_gdelt_zip(
    *,
    raw_zip_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    margin_deg: float = 0.0,
    fetch_headers: dict[str, str] | None = None,
    ingested_at: datetime | None = None,
    max_uncompressed_bytes: int = 32 * 1024 * 1024,
    knowledge_mode: str = "live",
    global_kinetic_cap: int = 0,
) -> GdeltSliceStats:
    """Persist raw GDELT 2.0 zip in Bronze, extract safely, filter to AOI, and upsert events."""
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, dedup = write_bronze_first(
        bronze,
        raw_zip_bytes,
        source_id=GDELT_SOURCE_ID,
        uri=uri,
        content_type="application/zip",
        fetched_at=fetched_at,
        fetch_headers=fetch_headers,
        knowledge_mode=knowledge_mode,
    )

    total_rows = 0
    in_aoi = 0
    outside_aoi = 0
    skipped_unknown = 0
    malformed = 0
    inserted = 0
    superseded = 0
    unchanged = 0
    outbox_count = 0
    dlq_count = 0
    global_kept = 0

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=GDELT_SOURCE_ID,
            display_name="GDELT 2.0 Events (15-min export)",
            domain="event_stream",
            license_tier="free_public",
            base_url=GDELT_BASE_URL,
            rate_limit_rpm=30,
            requires_api_key=False,
            enabled=True,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref)

        try:
            member_name, tsv_bytes = safe_extract_single_zip_member(
                raw_zip_bytes,
                expected_suffix=".CSV",
                max_uncompressed_bytes=max_uncompressed_bytes,
                max_members=1,
            )
        except ZipSafetyError as exc:
            record_schema_drift_dlq(
                conn,
                source_id=GDELT_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="gdelt_zip_safety_error",
                error_message=str(exc),
                raw_snippet=f"zip_bytes={len(raw_zip_bytes)} uri={uri}",
            )
            return GdeltSliceStats(
                uri=uri,
                artifact_id=ref.artifact_id,
                artifact_deduplicated=dedup,
                dlq_recorded=1,
            )

        text = tsv_bytes.decode("utf-8", errors="replace")
        for row_idx, line in enumerate(text.splitlines(), start=1):
            if not line.strip():
                continue
            total_rows += 1
            cols = line.split("\t")
            if len(cols) < GDELT_EXPECTED_COLS:
                malformed += 1
                continue

            geid = cols[0].strip()
            raw_sqldate = cols[1].strip()
            if not geid.isdigit() or len(raw_sqldate) != 8:
                malformed += 1
                continue

            geo_precision, geo_radius_m = map_action_geo_type(cols[51])
            if geo_precision == "unknown":
                skipped_unknown += 1
                continue

            lat = _opt_float(cols[56])
            lon = _opt_float(cols[57])
            if (
                lat is None
                or lon is None
                or not (-90.0 <= lat <= 90.0)
                or not (-180.0 <= lon <= 180.0)
            ):
                skipped_unknown += 1
                continue

            in_box = _in_bbox(lat, lon, aoi, margin_deg)
            if not in_box:
                qc_raw = _opt_int(cols[29])
                gs_raw = _opt_float(cols[30])
                nm_raw = _opt_int(cols[31]) or 0
                high_signal = (
                    qc_raw in (3, 4)
                    or (gs_raw is not None and abs(gs_raw) >= 5.0)
                    or nm_raw >= 15
                )
                if global_kinetic_cap > 0 and high_signal and global_kept < global_kinetic_cap:
                    global_kept += 1
                else:
                    outside_aoi += 1
                    continue
            else:
                in_aoi += 1

            try:
                valid_from, valid_to = _parse_sqldate(raw_sqldate)
            except ValueError:
                malformed += 1
                continue

            source_added_at = _parse_dateadded(cols[59])
            raw_url = cols[60].strip()
            norm_url, source_domain = normalize_source_url(raw_url)

            quad_class = _opt_int(cols[29])
            goldstein = _opt_float(cols[30])
            avg_tone = _opt_float(cols[34])
            event_code = cols[26].strip() or None
            event_root_code = cols[28].strip() or None
            actor1_name = cols[6].strip() or None
            actor2_name = cols[16].strip() or None
            geo_fullname = cols[52].strip() or None

            summary_parts = [p for p in (actor1_name, event_code, actor2_name, geo_fullname) if p]
            summary = " | ".join(summary_parts) if summary_parts else f"GDELT event {geid}"

            severity: int | None = None
            if goldstein is not None:
                # Map Goldstein [-10..+10] -> conflict severity [100..0]
                severity = max(0, min(100, round((10.0 - goldstein) * 5.0)))

            payload: dict[str, Any] = {
                "global_event_id": geid,
                "source_url": raw_url,
                "normalized_url": norm_url,
                "source_domain": source_domain,
                "source_added_at": source_added_at,
                "event_code": event_code,
                "event_root_code": event_root_code,
                "quad_class": quad_class,
                "goldstein_scale": goldstein,
                "avg_tone": avg_tone,
                "num_mentions": _opt_int(cols[31]),
                "num_sources": _opt_int(cols[32]),
                "num_articles": _opt_int(cols[33]),
                "actor1_code": cols[5].strip() or None,
                "actor1_name": actor1_name,
                "actor1_country": cols[7].strip() or None,
                "actor2_code": cols[15].strip() or None,
                "actor2_name": actor2_name,
                "actor2_country": cols[17].strip() or None,
                "action_geo_type": _opt_int(cols[51]),
                "action_geo_fullname": geo_fullname,
                "action_geo_country": cols[53].strip() or None,
                "action_geo_adm1": cols[54].strip() or None,
                "global_scope": not in_box,
            }

            outcome, ev_id = insert_event_versioned_tx(
                conn,
                logical_key=f"gdelt:ev:{geid}",
                source_id=GDELT_SOURCE_ID,
                source_record_id=geid,
                aoi_id=aoi.aoi_id,
                event_type=_gdelt_event_type(quad_class),
                severity=severity,
                confidence=0.6 if geo_precision == "admin2" else 0.35,
                event_time=valid_from,
                source_event_time=raw_sqldate,
                time_precision="day",
                valid_from=valid_from,
                valid_to=valid_to,
                ingested_at=effective_ingested,
                knowledge_mode=knowledge_mode,
                lat=lat,
                lon=lon,
                geo_precision=geo_precision,
                geo_radius_m=geo_radius_m,
                summary=summary,
                payload=payload,
                artifact_id=ref.artifact_id,
                provenance_locator={
                    "zip_member": member_name,
                    "csv_row": row_idx,
                    "global_event_id": geid,
                },
            )
            if outcome == "inserted":
                inserted += 1
            elif outcome == "superseded":
                superseded += 1
            else:
                unchanged += 1

            if outcome in ("inserted", "superseded") and ev_id is not None:
                job_type = "event_ingested" if outcome == "inserted" else "event_superseded"
                if enqueue_outbox_job_tx(
                    conn,
                    job_type=job_type,
                    idempotency_key=f"postprocess:{ev_id}",
                    payload={"event_id": str(ev_id), "source_id": GDELT_SOURCE_ID},
                ):
                    outbox_count += 1

    return GdeltSliceStats(
        uri=uri,
        artifact_id=ref.artifact_id,
        artifact_deduplicated=dedup,
        total_rows_parsed=total_rows,
        rows_in_aoi=in_aoi,
        rows_outside_aoi=outside_aoi,
        skipped_unknown_geo=skipped_unknown,
        malformed_rows=malformed,
        events_inserted=inserted,
        events_superseded=superseded,
        events_unchanged=unchanged,
        outbox_enqueued=outbox_count,
        dlq_recorded=dlq_count,
    )


def _floor_15min(dt: datetime) -> datetime:
    utc = dt.astimezone(UTC)
    return utc.replace(minute=(utc.minute // 15) * 15, second=0, microsecond=0)


def _slice_url(ts: datetime) -> str:
    return f"{GDELT_BASE_URL}/{ts.astimezone(UTC).strftime('%Y%m%d%H%M%S')}.export.CSV.zip"


def fetch_latest_slice_timestamp(http: SafeHttpClient) -> datetime:
    """Query GDELT 2.0 lastupdate.txt over HTTPS and return latest export slice UTC datetime."""
    resp = http.request("GET", GDELT_LASTUPDATE_URL)
    text = resp.content.decode("utf-8", errors="replace")
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 3 and parts[2].lower().endswith(".export.csv.zip"):
            match = _TS_RE.search(parts[2])
            if match:
                return datetime.strptime(match.group(1), "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    raise ValueError(f"No .export.CSV.zip entry found in {GDELT_LASTUPDATE_URL}")


def fetch_and_ingest_gdelt(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    slices: int = 1,
    start: datetime | None = None,
    end: datetime | None = None,
    margin_deg: float = 0.0,
    client: SafeHttpClient | None = None,
    global_kinetic_cap: int = 0,
) -> list[GdeltSliceStats]:
    """Fetch bounded GDELT 2.0 15-minute export slices politely over HTTPS."""
    own_client = client is None
    http = client or SafeHttpClient(rate_per_sec=2.0, burst=4.0, timeout_s=25.0, max_retries=2)
    results: list[GdeltSliceStats] = []
    try:
        if start is not None and end is not None:
            cur = _floor_15min(start)
            end_utc = _floor_15min(end)
            targets: list[datetime] = []
            while cur <= end_utc:
                targets.append(cur)
                cur += timedelta(minutes=15)
        else:
            latest = fetch_latest_slice_timestamp(http)
            targets = [latest - timedelta(minutes=15 * i) for i in range(max(1, slices))]
            targets.reverse()

        for ts in targets:
            url = _slice_url(ts)
            try:
                fetched_at = datetime.now(UTC)
                resp = http.request("GET", url)
            except httpx.HTTPStatusError as exc:
                if exc.response.status_code == 404:
                    _LOG.warning("GDELT slice missing (404): %s", url)
                    continue
                raise
            stats = ingest_gdelt_zip(
                raw_zip_bytes=resp.content,
                uri=url,
                fetched_at=fetched_at,
                aoi=aoi,
                bronze=bronze,
                conn=conn,
                margin_deg=margin_deg,
                fetch_headers=resp.headers,
                ingested_at=fetched_at,
                global_kinetic_cap=global_kinetic_cap,
            )
            results.append(stats)
    finally:
        if own_client:
            http.close()
    return results
