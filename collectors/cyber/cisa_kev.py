"""Re-export CISA KEV collector and mirror new entries into unified `feed_items`."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.multidomain import (
    insert_feed_item_tx,
    parse_iso_utc,
    sync_source_from_registry_tx,
)
from collectors.cyber import CISA_KEV_URL, ingest_cisa_kev_bytes
from lake.bronze import BronzeStore

SOURCE_ID = "cisa_kev"


def ingest_cisa_kev_unified(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    max_recent: int = 40,
    ingested_at: datetime | None = None,
) -> int:
    eff_tk = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    art_id, inserted_adv = ingest_cisa_kev_bytes(
        raw_bytes=raw_bytes,
        uri=uri,
        fetched_at=fetched_at,
        ingested_at=eff_tk,
        bronze=bronze,
        conn=conn,
        max_recent=max_recent,
    )
    doc = json.loads(raw_bytes.decode("utf-8"))
    vulns = sorted(
        (v for v in (doc.get("vulnerabilities") or []) if isinstance(v, dict) and v.get("cveID")),
        key=lambda v: str(v.get("dateAdded") or ""),
        reverse=True,
    )[:max_recent]
    feed_added = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        for v in vulns:
            cve = str(v["cveID"]).strip()
            ev_t = (
                parse_iso_utc(f"{v.get('dateAdded')}T00:00:00Z", eff_tk)
                if v.get("dateAdded")
                else eff_tk
            )
            if insert_feed_item_tx(
                conn,
                logical_key=f"cisa_kev:{cve}",
                source_id=SOURCE_ID,
                domain="cyber",
                severity="high",
                title=f"{cve}: {v.get('vulnerabilityName') or cve}",
                summary=str(v.get("shortDescription") or ""),
                url=f"https://nvd.nist.gov/vuln/detail/{cve}",
                tags=[
                    "cisa_kev",
                    str(v.get("vendorProject") or ""),
                    str(v.get("knownRansomwareCampaignUse") or ""),
                ],
                source_event_time=ev_t,
                metadata={
                    "cve": cve,
                    "vendor": v.get("vendorProject"),
                    "product": v.get("product"),
                    "dueDate": v.get("dueDate"),
                },
                artifact_id=art_id,
                ingested_at=eff_tk,
            ):
                feed_added += 1
    return inserted_adv + feed_added


def fetch_and_ingest_cisa_kev(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=25.0, max_bytes=12 * 1024 * 1024) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", CISA_KEV_URL)
    return ingest_cisa_kev_unified(
        raw_bytes=resp.content, uri=CISA_KEV_URL, fetched_at=fetched_at, bronze=bronze, conn=conn
    )
