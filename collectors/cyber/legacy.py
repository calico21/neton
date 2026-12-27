"""Zero-key cyber & internet outage collectors (CISA KEV + Georgia Tech IODA)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    ensure_aoi_tx,
    ensure_source_tx,
    insert_event_versioned_tx,
    upsert_artifact_tx,
    write_bronze_first,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore

CISA_SOURCE_ID = "cisa_kev"
CISA_KEV_URL = "https://www.cisa.gov/sites/default/files/feeds/known_exploited_vulnerabilities.json"
IODA_SOURCE_ID = "ioda_outages"
IODA_ALERTS_URL = "https://api.ioda.inetintel.cc.gatech.edu/v2/outages/alerts"

COUNTRY_CENTROIDS: dict[str, tuple[float, float, str]] = {
    "ES": (40.4168, -3.7038, "Spain"),
    "MA": (34.0209, -6.8416, "Morocco"),
    "PT": (38.7223, -9.1393, "Portugal"),
    "GI": (36.1408, -5.3536, "Gibraltar"),
}


@dataclass(frozen=True, slots=True)
class CyberIngestStats:
    cisa_artifact_id: str | None = None
    advisories_inserted: int = 0
    ioda_artifact_id: str | None = None
    outages_inserted: int = 0


def ingest_cisa_kev_bytes(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    max_recent: int = 40,
    ingested_at: datetime | None = None,
) -> tuple[str, int]:
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=CISA_SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="live",
    )
    doc = json.loads(raw_bytes.decode("utf-8"))
    raw_vulns = doc.get("vulnerabilities") if isinstance(doc, dict) else None
    vulns: list[Any] = raw_vulns if isinstance(raw_vulns, list) else []
    recent = sorted(
        (v for v in vulns if isinstance(v, dict) and v.get("cveID")),
        key=lambda v: str(v.get("dateAdded") or ""),
        reverse=True,
    )[:max_recent]

    inserted = 0
    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=CISA_SOURCE_ID,
            display_name="CISA Known Exploited Vulnerabilities (KEV)",
            domain="cyber_infra",
            license_tier="free_public",
            base_url=CISA_KEV_URL,
            rate_limit_rpm=6,
        )
        upsert_artifact_tx(conn, ref, ingested_at=effective_ingested)
        for v in recent:
            cve = str(v["cveID"]).strip()
            da_s = str(v.get("dateAdded") or "").strip()
            dd_s = str(v.get("dueDate") or "").strip()
            da = date.fromisoformat(da_s) if da_s else None
            dd = date.fromisoformat(dd_s) if dd_s else None
            row = conn.execute(
                """
                INSERT INTO cyber_advisories (
                    advisory_id, source_id, title, vendor, product,
                    date_added, due_date, ransomware_use, severity,
                    summary, metadata, artifact_id, ingested_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'high', %s, %s, %s, %s)
                ON CONFLICT (advisory_id) DO NOTHING
                RETURNING advisory_id
                """,
                (
                    cve,
                    CISA_SOURCE_ID,
                    str(v.get("vulnerabilityName") or cve),
                    str(v.get("vendorProject") or "").strip() or None,
                    str(v.get("product") or "").strip() or None,
                    da,
                    dd,
                    str(v.get("knownRansomwareCampaignUse") or "").strip() or None,
                    str(v.get("shortDescription") or "").strip() or None,
                    Jsonb({"requiredAction": v.get("requiredAction")}),
                    ref.artifact_id,
                    effective_ingested,
                ),
            ).fetchone()
            if row is not None:
                inserted += 1
    return ref.artifact_id, inserted


def ingest_ioda_alerts_bytes(
    *,
    raw_bytes: bytes,
    uri: str,
    country_code: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> tuple[str, int]:
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=IODA_SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="live",
    )
    doc = json.loads(raw_bytes.decode("utf-8"))
    alerts = doc.get("data") if isinstance(doc, dict) else []
    lat, lon, cname = COUNTRY_CENTROIDS.get(country_code.upper(), (40.4168, -3.7038, country_code))
    inserted = 0

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=IODA_SOURCE_ID,
            display_name="Georgia Tech IODA Internet Outage Alerts",
            domain="cyber_infra",
            license_tier="free_public",
            base_url=IODA_ALERTS_URL,
            rate_limit_rpm=10,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=effective_ingested)
        for idx, al in enumerate(alerts if isinstance(alerts, list) else []):
            if not isinstance(al, dict) or al.get("time") is None:
                continue
            ts = datetime.fromtimestamp(float(al["time"]), tz=UTC)
            level = str(al.get("level") or "warning")
            ds = str(al.get("datasource") or "ioda")
            lkey = f"ioda:{country_code.upper()}:{ds}:{int(al['time'])}"
            outcome, _ = insert_event_versioned_tx(
                conn,
                logical_key=lkey,
                source_id=IODA_SOURCE_ID,
                source_record_id=lkey,
                aoi_id=aoi.aoi_id,
                event_type="cyber_outage",
                severity=75 if level == "critical" else 50,
                confidence=0.8,
                event_time=ts,
                source_event_time=ts.isoformat(),
                time_precision="minute",
                valid_from=ts,
                valid_to=ts + timedelta(hours=1),
                ingested_at=effective_ingested,
                knowledge_mode="live",
                lat=lat,
                lon=lon,
                geo_precision="country",
                geo_radius_m=250_000.0,
                summary=f"Internet outage alert ({level}) in {cname} [{ds}]",
                payload={
                    "country": country_code.upper(),
                    "datasource": ds,
                    "level": level,
                    "raw": al,
                },
                artifact_id=ref.artifact_id,
                provenance_locator={"json_path": f"$.data[{idx}]"},
            )
            if outcome == "inserted":
                inserted += 1
    return ref.artifact_id, inserted


def fetch_and_ingest_cyber(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    client: SafeHttpClient | None = None,
) -> CyberIngestStats:
    own = client is None
    http = client or SafeHttpClient(
        rate_per_sec=0.5, burst=1.0, timeout_s=25.0, max_bytes=12 * 1024 * 1024
    )
    cisa_art: str | None = None
    adv_ins = 0
    ioda_art: str | None = None
    out_ins = 0
    try:
        fetched_at = datetime.now(UTC)
        r_kev = http.request("GET", CISA_KEV_URL)
        cisa_art, adv_ins = ingest_cisa_kev_bytes(
            raw_bytes=r_kev.content,
            uri=CISA_KEV_URL,
            fetched_at=fetched_at,
            ingested_at=fetched_at,
            bronze=bronze,
            conn=conn,
        )
        t_now = int(fetched_at.timestamp())
        t_prev = t_now - 86400 * 3
        for cc in ("ES", "MA", "PT", "GI"):
            try:
                r_io = http.request(
                    "GET",
                    IODA_ALERTS_URL,
                    params={
                        "entityType": "country",
                        "entityCode": cc,
                        "from": t_prev,
                        "until": t_now,
                    },
                )
                art_i, n_i = ingest_ioda_alerts_bytes(
                    raw_bytes=r_io.content,
                    uri=r_io.url,
                    country_code=cc,
                    fetched_at=fetched_at,
                    ingested_at=fetched_at,
                    aoi=aoi,
                    bronze=bronze,
                    conn=conn,
                )
                ioda_art = art_i
                out_ins += n_i
            except Exception:
                continue
    finally:
        if own:
            http.close()

    return CyberIngestStats(
        cisa_artifact_id=cisa_art,
        advisories_inserted=adv_ins,
        ioda_artifact_id=ioda_art,
        outages_inserted=out_ins,
    )
