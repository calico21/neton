"""Global Energy Monitor (GEM) CC BY 4.0 CSV/GeoJSON importer (form-gated upstream, zero scraping)."""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from collectors.core.ingest import (
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from collectors.core.multidomain import safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "gem_energy"


def ingest_gem_csv(
    *,
    csv_path: Path,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> int:
    raw = csv_path.read_bytes()
    eff_tk = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw,
        source_id=SOURCE_ID,
        uri=f"file://{csv_path.resolve()}",
        content_type="text/csv",
        fetched_at=eff_tk,
        knowledge_mode="static_reference",
    )
    reader = csv.DictReader(io.StringIO(raw.decode("utf-8", errors="replace")))
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        for idx, rec in enumerate(reader):
            name = str(
                rec.get("TerminalName")
                or rec.get("Plant name")
                or rec.get("PipelineName")
                or f"gem-{idx}"
            ).strip()
            lat = safe_float(rec.get("Latitude") or rec.get("lat"))
            lon = safe_float(rec.get("Longitude") or rec.get("lon"))
            pid = str(rec.get("GEM unit ID") or rec.get("ProjectID") or f"gem:{idx}")
            upsert_entity_with_identifiers_tx(
                conn,
                entity_type="lng_terminal" if "TerminalName" in rec else "energy_plant",
                canonical_name=name,
                aoi_id=None,
                lat=lat if (lat is not None and -90 <= lat <= 90) else None,
                lon=lon if (lon is not None and -180 <= lon <= 180) else None,
                geo_precision="point" if (lat is not None and lon is not None) else "unknown",
                source_artifact_id=ref.artifact_id,
                attributes={
                    "status": rec.get("Status"),
                    "country": rec.get("Country"),
                    "source_id": SOURCE_ID,
                },
                identifiers=[("CUSTOM", pid)],
            )
            written += 1
    return written
