"""Static infrastructure seed via OpenStreetMap Overpass API + configs/aois.yaml."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    IngestStats,
    ensure_aoi_tx,
    ensure_source_tx,
    record_schema_drift_dlq,
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore

OSM_SOURCE_ID = "osm_infra"
CONFIG_AOIS_SOURCE_ID = "config_aois"
OVERPASS_ENDPOINT = "https://overpass-api.de/api/interpreter"
_LOG = logging.getLogger(__name__)


def build_overpass_query(aoi: AoiConfig) -> str:
    """Build polite bounded Overpass QL query for ports, airports, power, and refineries."""
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    bbox = f"{min_lat},{min_lon},{max_lat},{max_lon}"
    return (
        f"[out:json][timeout:25];("
        f'nwr["aeroway"="aerodrome"]({bbox});'
        f'nwr["harbour"="yes"]({bbox});'
        f'nwr["industrial"="port"]({bbox});'
        f'nwr["landuse"="port"]({bbox});'
        f'nwr["power"="plant"]({bbox});'
        f'nwr["industrial"="refinery"]({bbox});'
        f'nwr["industrial"="oil"]({bbox});'
        f");out center tags 500;"
    )


def _classify_entity_type(tags: dict[str, Any]) -> str:
    if tags.get("aeroway") == "aerodrome":
        return "airport"
    if tags.get("power") == "plant":
        return "power_plant"
    if tags.get("power") == "substation":
        return "substation"
    if tags.get("industrial") in ("refinery", "oil"):
        return "refinery"
    if (
        tags.get("harbour") == "yes"
        or tags.get("industrial") == "port"
        or tags.get("landuse") == "port"
    ):
        return "port"
    return "facility"


def _extract_identifiers(
    elem_type: str, elem_id: int, tags: dict[str, Any]
) -> list[tuple[str, str]]:
    ids: list[tuple[str, str]] = [("OSM_ID", f"{elem_type}:{elem_id}")]
    unlocode = tags.get("unlocode") or tags.get("seamark:harbour:unlocode")
    if isinstance(unlocode, str) and unlocode.strip():
        ids.append(("UNLOCODE", unlocode.strip().upper()))
    icao = tags.get("icao")
    if isinstance(icao, str) and icao.strip():
        ids.append(("ICAO", icao.strip().upper()))
    iata = tags.get("iata")
    if isinstance(iata, str) and iata.strip():
        ids.append(("IATA", iata.strip().upper()))
    qid = tags.get("wikidata")
    if isinstance(qid, str) and qid.strip():
        ids.append(("QID", qid.strip().upper()))
    return ids


def ingest_overpass_payload(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    fetch_headers: dict[str, str] | None = None,
) -> IngestStats:
    """Persist Overpass JSON to Bronze and idempotently upsert canonical entities."""
    ref, dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=OSM_SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
        fetch_headers=fetch_headers,
        knowledge_mode="static_reference",
    )

    entities_count = 0
    ids_count = 0
    dlq_count = 0

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=OSM_SOURCE_ID,
            display_name="OpenStreetMap Overpass Static Infrastructure",
            domain="static_infra",
            license_tier="free_public",
            base_url=OVERPASS_ENDPOINT,
            rate_limit_rpm=6,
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
                source_id=OSM_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="overpass_json_decode_error",
                error_message=str(exc),
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
            return IngestStats(
                source_id=OSM_SOURCE_ID,
                artifact_id=ref.artifact_id,
                artifact_deduplicated=dedup,
                dlq_recorded=1,
            )

        elements = doc.get("elements") if isinstance(doc, dict) else None
        if isinstance(doc, dict) and doc.get("remark"):
            _LOG.warning("Overpass returned remark for AOI %s: %s", aoi.aoi_id, doc["remark"])
        if isinstance(elements, list) and len(elements) >= 500:
            _LOG.warning(
                "Overpass returned %d elements for AOI %s (hit 500 cap; results may be truncated)",
                len(elements),
                aoi.aoi_id,
            )
        if not isinstance(elements, list):
            record_schema_drift_dlq(
                conn,
                source_id=OSM_SOURCE_ID,
                artifact_id=ref.artifact_id,
                error_class="overpass_schema_drift",
                error_message="Expected JSON object with 'elements' list",
                raw_snippet=raw_bytes[:512].decode("utf-8", errors="replace"),
            )
            return IngestStats(
                source_id=OSM_SOURCE_ID,
                artifact_id=ref.artifact_id,
                artifact_deduplicated=dedup,
                dlq_recorded=1,
            )

        for elem in elements:
            if not isinstance(elem, dict):
                dlq_count += 1
                continue
            elem_type = str(elem.get("type", "")).strip()
            elem_id = elem.get("id")
            tags = elem.get("tags") or {}
            if not elem_type or not isinstance(elem_id, int) or not isinstance(tags, dict):
                dlq_count += 1
                continue

            lat = elem.get("lat")
            lon = elem.get("lon")
            center = elem.get("center")
            if (lat is None or lon is None) and isinstance(center, dict):
                lat = center.get("lat")
                lon = center.get("lon")
            if lat is None or lon is None:
                continue

            try:
                lat_f = float(lat)
                lon_f = float(lon)
            except (TypeError, ValueError):
                dlq_count += 1
                continue

            name = str(tags.get("name") or tags.get("name:en") or f"{elem_type}:{elem_id}").strip()
            entity_type = _classify_entity_type(tags)
            identifiers = _extract_identifiers(elem_type, elem_id, tags)

            _, added_ids = upsert_entity_with_identifiers_tx(
                conn,
                entity_type=entity_type,
                canonical_name=name,
                aoi_id=aoi.aoi_id,
                lat=lat_f,
                lon=lon_f,
                geo_precision="point",
                source_artifact_id=ref.artifact_id,
                attributes={"osm_tags": tags, "source_id": OSM_SOURCE_ID},
                identifiers=identifiers,
            )
            entities_count += 1
            ids_count += added_ids

    return IngestStats(
        source_id=OSM_SOURCE_ID,
        artifact_id=ref.artifact_id,
        artifact_deduplicated=dedup,
        entities_upserted=entities_count,
        identifiers_upserted=ids_count,
        dlq_recorded=dlq_count,
    )


def seed_aoi_key_nodes(
    *,
    aois_yaml_path: Path,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
) -> IngestStats:
    """Hash configs/aois.yaml into Bronze and upsert explicit anchor nodes into entities."""
    raw_bytes = aois_yaml_path.read_bytes()
    fetched_at = datetime.now(UTC)
    ref, dedup = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=CONFIG_AOIS_SOURCE_ID,
        uri=f"file://{aois_yaml_path.resolve()}",
        content_type="application/yaml",
        fetched_at=fetched_at,
        knowledge_mode="static_reference",
    )

    entities_count = 0
    ids_count = 0
    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=CONFIG_AOIS_SOURCE_ID,
            display_name="Declarative AOI Key Nodes (configs/aois.yaml)",
            domain="static_infra",
            license_tier="internal",
            base_url=None,
            rate_limit_rpm=None,
            requires_api_key=False,
            enabled=True,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref)

        for node in aoi.key_nodes:
            identifiers: list[tuple[str, str]] = [
                ("CUSTOM", f"aoi:{aoi.aoi_id}:{node.kind}:{node.name.lower().replace(' ', '_')}")
            ]
            if node.unlocode:
                identifiers.append(("UNLOCODE", node.unlocode.upper()))
            if node.icao:
                identifiers.append(("ICAO", node.icao.upper()))
            _, added = upsert_entity_with_identifiers_tx(
                conn,
                entity_type=node.kind,
                canonical_name=node.name,
                aoi_id=aoi.aoi_id,
                lat=node.lat,
                lon=node.lon,
                geo_precision="point",
                source_artifact_id=ref.artifact_id,
                attributes={"source_id": CONFIG_AOIS_SOURCE_ID},
                identifiers=identifiers,
            )
            entities_count += 1
            ids_count += added

    return IngestStats(
        source_id=CONFIG_AOIS_SOURCE_ID,
        artifact_id=ref.artifact_id,
        artifact_deduplicated=dedup,
        entities_upserted=entities_count,
        identifiers_upserted=ids_count,
    )


def fetch_and_ingest_overpass(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    client: SafeHttpClient | None = None,
) -> IngestStats:
    """Query Overpass API politely for static infrastructure inside the AOI bbox."""
    query = build_overpass_query(aoi)
    own_client = client is None
    http = client or SafeHttpClient(rate_per_sec=0.2, burst=1.0, timeout_s=40.0, max_retries=2)
    try:
        fetched_at = datetime.now(UTC)
        resp = http.request("POST", OVERPASS_ENDPOINT, data={"data": query})
    finally:
        if own_client:
            http.close()

    return ingest_overpass_payload(
        raw_bytes=resp.content,
        uri=OVERPASS_ENDPOINT,
        fetched_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        conn=conn,
        fetch_headers=resp.headers,
    )
