"""Tiled dense OSM Overpass vectors/points + TeleGeography Submarine Cables collector."""

from __future__ import annotations

import json
import logging
from datetime import UTC, datetime
from typing import Any

import psycopg
from psycopg.types.json import Jsonb

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    ensure_aoi_tx,
    ensure_source_tx,
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore

OSM_DENSE_SOURCE_ID = "osm_dense"
TELEGEO_SOURCE_ID = "telegeography_cables"
OVERPASS_ENDPOINT = "https://overpass-api.de/api/interpreter"
TELEGEO_CABLES_URL = "https://www.submarinecablemap.com/api/v3/cable/cable-geo.json"
_LOG = logging.getLogger(__name__)


def _tile_bbox(
    bbox: tuple[float, float, float, float], nx: int = 2, ny: int = 2
) -> list[tuple[float, float, float, float]]:
    min_lon, min_lat, max_lon, max_lat = bbox
    dx = (max_lon - min_lon) / nx
    dy = (max_lat - min_lat) / ny
    tiles: list[tuple[float, float, float, float]] = []
    for ix in range(nx):
        for iy in range(ny):
            tiles.append(
                (
                    round(min_lon + ix * dx, 5),
                    round(min_lat + iy * dy, 5),
                    round(min_lon + (ix + 1) * dx, 5),
                    round(min_lat + (iy + 1) * dy, 5),
                )
            )
    return tiles


def build_dense_tile_query(tile: tuple[float, float, float, float]) -> str:
    min_lon, min_lat, max_lon, max_lat = tile
    b = f"{min_lat},{min_lon},{max_lat},{max_lon}"
    return (
        f"[out:json][timeout:25];("
        f'way["power"="line"]({b});'
        f'way["man_made"="pipeline"]({b});'
        f'way["seamark:cable_submarine"]({b});'
        f'way["railway"="rail"]({b});'
        f'way["highway"~"^(motorway|trunk)$"]({b});'
        f'way["landuse"="military"]({b});'
        f'way["seamark:type"="anchorage"]({b});'
        f'node["power"="substation"]({b});'
        f'node["aeroway"="helipad"]({b});'
        f");out geom tags 400;"
    )


def _coords_bbox(coords: list[list[float]]) -> tuple[float, float, float, float] | None:
    if not coords:
        return None
    lons = [p[0] for p in coords]
    lats = [p[1] for p in coords]
    return (min(lons), min(lats), max(lons), max(lats))


def _bboxes_intersect(
    a: tuple[float, float, float, float], b: tuple[float, float, float, float]
) -> bool:
    return not (a[2] < b[0] or a[0] > b[2] or a[3] < b[1] or a[1] > b[3])


def _classify_way_layer(tags: dict[str, Any]) -> str | None:
    if tags.get("power") == "line":
        return "power_line"
    if tags.get("man_made") == "pipeline":
        return "pipeline"
    if tags.get("seamark:cable_submarine"):
        return "submarine_cable"
    if tags.get("railway") == "rail":
        return "rail"
    if tags.get("highway") in ("motorway", "trunk"):
        return "highway"
    if tags.get("landuse") == "military":
        return "military_zone"
    if tags.get("seamark:type") == "anchorage":
        return "anchorage"
    return None


def _insert_geom_tx(
    conn: psycopg.Connection[Any],
    *,
    geom_id: str,
    source_id: str,
    aoi_id: str,
    layer_type: str,
    name: str | None,
    geometry_json: dict[str, Any],
    properties: dict[str, Any],
    bbox: tuple[float, float, float, float] | None,
    artifact_id: str,
    ingested_at: datetime,
) -> bool:
    row = conn.execute(
        """
        INSERT INTO infra_geometries (
            geom_id, source_id, aoi_id, layer_type, name,
            geometry_json, properties,
            bbox_min_lon, bbox_min_lat, bbox_max_lon, bbox_max_lat,
            artifact_id, ingested_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (geom_id) DO NOTHING
        RETURNING geom_id
        """,
        (
            geom_id,
            source_id,
            aoi_id,
            layer_type,
            name,
            Jsonb(geometry_json),
            Jsonb(properties),
            bbox[0] if bbox else None,
            bbox[1] if bbox else None,
            bbox[2] if bbox else None,
            bbox[3] if bbox else None,
            artifact_id,
            ingested_at,
        ),
    ).fetchone()
    return row is not None


def ingest_dense_overpass_bytes(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
) -> tuple[int, int]:
    """Ingest one Overpass `out geom tags` response into entities & infra_geometries."""
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=OSM_DENSE_SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="static_reference",
    )
    geoms_inserted = 0
    entities_upserted = 0
    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=OSM_DENSE_SOURCE_ID,
            display_name="OSM Tiled Dense Infrastructure Vectors",
            domain="static_infra",
            license_tier="free_public",
            base_url=OVERPASS_ENDPOINT,
            rate_limit_rpm=6,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)

        doc = json.loads(raw_bytes.decode("utf-8"))
        raw_elems = doc.get("elements") if isinstance(doc, dict) else None
        elements: list[Any] = raw_elems if isinstance(raw_elems, list) else []
        if isinstance(doc, dict) and doc.get("remark"):
            _LOG.warning("Dense Overpass remark: %s", doc["remark"])
        if len(elements) >= 400:
            _LOG.warning("Dense Overpass tile hit 400 cap (%d elements)", len(elements))

        for elem in elements:
            if not isinstance(elem, dict):
                continue
            etype = str(elem.get("type") or "")
            eid = elem.get("id")
            tags = elem.get("tags") or {}
            if not isinstance(eid, int) or not isinstance(tags, dict):
                continue

            if etype == "node" and elem.get("lat") is not None and elem.get("lon") is not None:
                ent_type = "substation" if tags.get("power") == "substation" else "airport"
                name = str(tags.get("name") or f"node:{eid}")
                upsert_entity_with_identifiers_tx(
                    conn,
                    entity_type=ent_type,
                    canonical_name=name,
                    aoi_id=aoi.aoi_id,
                    lat=float(elem["lat"]),
                    lon=float(elem["lon"]),
                    geo_precision="point",
                    source_artifact_id=ref.artifact_id,
                    attributes={"osm_tags": tags, "source_id": OSM_DENSE_SOURCE_ID},
                    identifiers=[("OSM_ID", f"node:{eid}")],
                )
                entities_upserted += 1
            elif etype == "way" and isinstance(elem.get("geometry"), list):
                layer_type = _classify_way_layer(tags)
                if not layer_type:
                    continue
                coords = [
                    [float(pt["lon"]), float(pt["lat"])]
                    for pt in elem["geometry"]
                    if isinstance(pt, dict) and "lat" in pt and "lon" in pt
                ]
                if len(coords) < 2:
                    continue
                is_poly = (
                    layer_type in ("military_zone", "anchorage")
                    and coords[0] == coords[-1]
                    and len(coords) >= 4
                )
                geom_json = (
                    {"type": "Polygon", "coordinates": [coords]}
                    if is_poly
                    else {"type": "LineString", "coordinates": coords}
                )
                layer_name = str(tags.get("name") or tags.get("ref") or "").strip() or None
                if _insert_geom_tx(
                    conn,
                    geom_id=f"osm:{etype}:{eid}",
                    source_id=OSM_DENSE_SOURCE_ID,
                    aoi_id=aoi.aoi_id,
                    layer_type=layer_type,
                    name=layer_name,
                    geometry_json=geom_json,
                    properties=tags,
                    bbox=_coords_bbox(coords),
                    artifact_id=ref.artifact_id,
                    ingested_at=fetched_at,
                ):
                    geoms_inserted += 1
    return geoms_inserted, entities_upserted


def ingest_telegeography_cables_bytes(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    margin_deg: float = 4.0,
) -> int:
    """Persist TeleGeography submarine cables GeoJSON and store AOI-overlapping cables."""
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=TELEGEO_SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="static_reference",
    )
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    expanded = (
        min_lon - margin_deg,
        min_lat - margin_deg,
        max_lon + margin_deg,
        max_lat + margin_deg,
    )
    inserted = 0

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=TELEGEO_SOURCE_ID,
            display_name="TeleGeography Submarine Cable Map",
            domain="static_infra",
            license_tier="free_public",
            base_url=TELEGEO_CABLES_URL,
            rate_limit_rpm=6,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=fetched_at)

        doc = json.loads(raw_bytes.decode("utf-8"))
        for feat in doc.get("features") or []:
            if not isinstance(feat, dict):
                continue
            geom = feat.get("geometry") or {}
            props = feat.get("properties") or {}
            gtype = geom.get("type")
            coords_raw = geom.get("coordinates")
            if gtype not in ("LineString", "MultiLineString") or not isinstance(coords_raw, list):
                continue
            flat_pts: list[list[float]] = []
            if gtype == "LineString":
                flat_pts = [[float(p[0]), float(p[1])] for p in coords_raw if len(p) >= 2]
            else:
                for seg in coords_raw:
                    if isinstance(seg, list):
                        flat_pts.extend([[float(p[0]), float(p[1])] for p in seg if len(p) >= 2])
            bb = _coords_bbox(flat_pts)
            if bb is None or not _bboxes_intersect(bb, expanded):
                continue
            cid = str(props.get("id") or props.get("name") or "").strip()
            if not cid:
                continue
            if _insert_geom_tx(
                conn,
                geom_id=f"telegeo:{cid}",
                source_id=TELEGEO_SOURCE_ID,
                aoi_id=aoi.aoi_id,
                layer_type="submarine_cable",
                name=str(props.get("name") or cid),
                geometry_json=geom,
                properties=props,
                bbox=bb,
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            ):
                inserted += 1
    return inserted


def fetch_and_ingest_dense_infra(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    nx: int = 2,
    ny: int = 2,
    client: SafeHttpClient | None = None,
) -> dict[str, int]:
    """Fetch tiled Overpass dense vectors + TeleGeography submarine cables."""
    own = client is None
    http = client or SafeHttpClient(rate_per_sec=0.25, burst=1.0, timeout_s=35.0, max_retries=2)
    total_geoms = 0
    total_ents = 0
    cables = 0
    try:
        for tile in _tile_bbox(aoi.bbox, nx=nx, ny=ny):
            query = build_dense_tile_query(tile)
            try:
                fetched_at = datetime.now(UTC)
                resp = http.request("POST", OVERPASS_ENDPOINT, data={"data": query})
                g_ins, e_ups = ingest_dense_overpass_bytes(
                    raw_bytes=resp.content,
                    uri=OVERPASS_ENDPOINT,
                    fetched_at=fetched_at,
                    aoi=aoi,
                    bronze=bronze,
                    conn=conn,
                )
                total_geoms += g_ins
                total_ents += e_ups
            except Exception as exc:
                _LOG.warning("Dense Overpass tile %s failed: %s", tile, exc)

        try:
            fetched_at = datetime.now(UTC)
            c_resp = http.request("GET", TELEGEO_CABLES_URL)
            cables = ingest_telegeography_cables_bytes(
                raw_bytes=c_resp.content,
                uri=TELEGEO_CABLES_URL,
                fetched_at=fetched_at,
                aoi=aoi,
                bronze=bronze,
                conn=conn,
            )
        except Exception as exc:
            _LOG.warning("TeleGeography cable fetch failed: %s", exc)
    finally:
        if own:
            http.close()

    return {
        "osm_geometries_inserted": total_geoms,
        "osm_entities_upserted": total_ents,
        "cables_inserted": cables,
    }
