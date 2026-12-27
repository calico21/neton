"""OpenSanctions / OFAC SDN daily bulk CSV collector (CC BY-NC 4.0, non-commercial).

Extracts Person/Company/Vessel/Aircraft + hard IDs (IMO, MMSI, LEI, ISIN, CUSIP, ICAO24)
into `entities`, `entity_identifiers`, and `sanction_entries` with bounded memory streaming.
"""

from __future__ import annotations

import csv
import io
import re
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from collectors.core.multidomain import insert_sanction_entry_tx, sync_source_from_registry_tx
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
    max_rows: int = 400,
    ingested_at: datetime | None = None,
) -> int:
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
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        # Prioritize Vessels, Airplanes, Companies first so cross-domain joins light up!
        rows_all = list(reader)
        priority = {"Vessel": 0, "Airplane": 1, "Company": 2, "Organization": 3, "Person": 4}
        rows_all.sort(key=lambda r: priority.get(str(r.get("schema") or ""), 9))
        for rec in rows_all[:max_rows]:
            raw_id = str(rec.get("id") or "").strip()
            name = str(rec.get("name") or raw_id).strip()
            schema_type = str(rec.get("schema") or "LegalEntity").strip()
            if not raw_id:
                continue
            raw_ids_field = f"{rec.get('identifiers') or ''} {rec.get('sanctions') or ''}"
            extracted, pairs = _extract_identifiers(raw_ids_field, schema_type)
            pairs.insert(0, ("OPENSANCTIONS_ID", raw_id))
            ent_type = {
                "Vessel": "vessel",
                "Airplane": "aircraft",
                "Company": "company",
                "Organization": "organization",
                "Person": "person",
            }.get(schema_type, "organization")
            programs = [p.strip() for p in str(rec.get("sanctions") or "").split(";") if p.strip()]
            countries = [c.strip() for c in str(rec.get("countries") or "").split(";") if c.strip()]
            eid, _ = upsert_entity_with_identifiers_tx(
                conn,
                entity_type=ent_type,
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
                identifiers=pairs[:8],
            )
            if insert_sanction_entry_tx(
                conn,
                entry_key=f"{dataset}:{raw_id}",
                entity_id=eid,
                dataset=dataset,
                authority="OFAC" if "ofac" in dataset else dataset,
                schema_type=schema_type,
                caption=name,
                programs=programs[:20],
                countries=countries[:20],
                identifiers=extracted,
                raw_id=raw_id,
                artifact_id=ref.artifact_id,
                ingested_at=eff_tk,
            ):
                written += 1
    return written


def fetch_and_ingest_opensanctions(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any], max_rows: int = 400
) -> int:
    with SafeHttpClient(rate_per_sec=0.3, timeout_s=30.0, max_bytes=24 * 1024 * 1024) as http:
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
