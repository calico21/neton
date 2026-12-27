"""GLEIF zero-key LEI registry & direct/ultimate parent corporate ownership edges."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from collectors.core.multidomain import insert_corporate_edge_tx, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "gleif"
GLEIF_URL = "https://api.gleif.org/api/v1/lei-records"
SAMPLE_COMPANIES: tuple[str, ...] = ("NVIDIA", "ASML", "TSMC", "EXXON", "LOCKHEED")


def ingest_gleif_json(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> int:
    eff_tk = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(raw_bytes.decode("utf-8"))
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        for item in doc.get("data") or []:
            lei = str(item.get("id") or "").strip().upper()
            attrs = item.get("attributes") or {}
            ent = attrs.get("entity") or {}
            legal_name = str((ent.get("legalName") or {}).get("name") or lei).strip()
            if not lei:
                continue
            eid, _ = upsert_entity_with_identifiers_tx(
                conn,
                entity_type="company",
                canonical_name=legal_name[:200],
                aoi_id=None,
                lat=None,
                lon=None,
                geo_precision="unknown",
                source_artifact_id=ref.artifact_id,
                attributes={
                    "jurisdiction": ent.get("jurisdiction"),
                    "status": ent.get("status"),
                    "source_id": SOURCE_ID,
                },
                identifiers=[("LEI", lei)],
            )
            written += 1
            rels = item.get("relationships") or {}
            for rkey, rtype in (
                ("direct-parent", "DIRECT_PARENT"),
                ("ultimate-parent", "ULTIMATE_PARENT"),
            ):
                link = ((rels.get(rkey) or {}).get("links") or {}).get("related")
                if link:
                    insert_corporate_edge_tx(
                        conn,
                        logical_key=f"gleif:{lei}:{rtype}",
                        src_entity_id=eid,
                        dst_entity_id=None,
                        relation_type=rtype,
                        label_value=link,
                        valid_from=eff_tk,
                        valid_to=None,
                        properties={"lei": lei, "parent_link": link},
                        artifact_id=ref.artifact_id,
                        ingested_at=eff_tk,
                    )
    return written


def fetch_and_ingest_gleif(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int:
    total = 0
    with SafeHttpClient(rate_per_sec=1.0, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        for query in SAMPLE_COMPANIES:
            try:
                resp = http.request(
                    "GET", GLEIF_URL, params={"filter[fulltext]": query, "page[size]": 3}
                )
                total += ingest_gleif_json(
                    raw_bytes=resp.content,
                    uri=resp.url,
                    fetched_at=fetched_at,
                    bronze=bronze,
                    conn=conn,
                )
            except Exception:
                continue
    return total
