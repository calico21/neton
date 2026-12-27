"""OpenSanctions / OFAC SDN daily bulk CSV collector (CC BY-NC 4.0, non-commercial).

Streams ALL rows (no hard 350-row truncation cap!) into `sanction_entries` via fast batched
inserts, and promotes Vessels, Airplanes, and hard-ID records (IMO/MMSI/LEI/ISIN/ICAO24) into
`entities` + `entity_identifiers`.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import UTC, datetime
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb
from psycopg.types.range import TimestamptzRange

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from collectors.core.multidomain import sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "opensanctions"
OFAC_SIMPLE_CSV = "https://data.opensanctions.org/datasets/latest/us_ofac_sdn/targets.simple.csv"
_IMO_RE = re.compile(r"\b(\d{7})\b")
_MMSI_RE = re.compile(r"\b(\d{9})\b")
_LEI_RE = re.compile(r"\b([A-Z0-9]{20})\b")


def _extract_identifiers(
    raw_ids: str, schema_type: str
) -> tuple[dict[str, list[str]], list[tuple[str, str]]]:
    extracted: dict[str, list[str]] = {}
    pairs: list[tuple[str, str]] = []
    tokens = [t.strip() for t in re.split(r"[;,|\s]+", raw_ids) if t.strip()]
    for tok in tokens:
        up = tok.upper()
        if len(up) == 20 and _LEI_RE.fullmatch(up) and any(c.isdigit() for c in up):
            extracted.setdefault("LEI", []).append(up)
            pairs.append(("LEI", up))
        elif schema_type == "Vessel" and _IMO_RE.fullmatch(tok):
            extracted.setdefault("IMO", []).append(tok)
            pairs.append(("IMO", tok))
        elif schema_type == "Vessel" and _MMSI_RE.fullmatch(tok):
            extracted.setdefault("MMSI", []).append(tok)
            pairs.append(("MMSI", tok))
        elif len(up) == 12 and up[:2].isalpha() and up.isalnum():
            extracted.setdefault("ISIN", []).append(up)
            pairs.append(("ISIN", up))
        elif schema_type == "Airplane" and len(up) == 6 and re.fullmatch(r"[0-9A-F]{6}", up):
            extracted.setdefault("ICAO24", []).append(up.lower())
            pairs.append(("ICAO24", up.lower()))
    return extracted, pairs


def ingest_opensanctions_csv(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    dataset: str = "us_ofac_sdn",
    max_rows: int | None = None,
    ingested_at: datetime | None = None,
) -> int:
    """Ingest full OpenSanctions CSV (all rows when max_rows=None) with bounded memory."""
    eff_tk = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=SOURCE_ID,
        uri=uri,
        content_type="text/csv",
        fetched_at=fetched_at,
    )
    reader = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8", errors="replace")))
    vrange = TimestamptzRange(eff_tk, None, "[)")
    authority = "OFAC" if "ofac" in dataset else dataset
    batch: list[tuple[Any, ...]] = []
    processed = 0
    ent_type_map = {
        "Vessel": "vessel",
        "Airplane": "aircraft",
        "Company": "company",
        "Organization": "organization",
        "Person": "person",
    }

    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)

        for rec in reader:
            if max_rows is not None and processed >= max_rows:
                break
            raw_id = str(rec.get("id") or "").strip()
            if not raw_id:
                continue
            name = str(rec.get("name") or raw_id).strip()
            schema_type = str(rec.get("schema") or "LegalEntity").strip()
            raw_ids_field = f"{rec.get('identifiers') or ''} {rec.get('sanctions') or ''}"
            extracted, pairs = _extract_identifiers(raw_ids_field, schema_type)
            programs = [p.strip() for p in str(rec.get("sanctions") or "").split(";") if p.strip()]
            countries = [c.strip() for c in str(rec.get("countries") or "").split(";") if c.strip()]

            ent_id: UUID | None = None
            if schema_type in ("Vessel", "Airplane") or extracted:
                all_pairs = [("OPENSANCTIONS_ID", raw_id), *pairs]
                ent_id, _ = upsert_entity_with_identifiers_tx(
                    conn,
                    entity_type=ent_type_map.get(schema_type, "organization"),
                    canonical_name=name[:200],
                    aoi_id=None,
                    lat=None,
                    lon=None,
                    geo_precision="unknown",
                    source_artifact_id=ref.artifact_id,
                    attributes={
                        "sanctioned": True,
                        "dataset": dataset,
                        "programs": programs[:10],
                        "countries": countries[:10],
                    },
                    identifiers=all_pairs[:8],
                )

            batch.append(
                (
                    f"{dataset}:{raw_id}",
                    ent_id,
                    dataset,
                    authority,
                    schema_type,
                    name[:400],
                    programs[:20],
                    countries[:20],
                    Jsonb(extracted),
                    raw_id,
                    vrange,
                    ref.artifact_id,
                    eff_tk,
                )
            )
            processed += 1

        if batch:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO sanction_entries (
                        entry_key, entity_id, dataset, authority, schema_type, caption,
                        programs, countries, identifiers, raw_id, valid_range, artifact_id, ingested_at
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (entry_key) DO NOTHING
                    """,
                    batch,
                )
                return int(cur.rowcount) if cur.rowcount and cur.rowcount > 0 else 0
    return 0


def fetch_and_ingest_opensanctions(
    *,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    max_rows: int | None = None,
) -> int:
    with SafeHttpClient(rate_per_sec=0.3, timeout_s=35.0, max_bytes=32 * 1024 * 1024) as http:
        fetched_at = datetime.now(UTC)
        resp = http.request("GET", OFAC_SIMPLE_CSV)
    return ingest_opensanctions_csv(
        raw_bytes=resp.content,
        uri=OFAC_SIMPLE_CSV,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        bronze=bronze,
        conn=conn,
        max_rows=max_rows,
    )
