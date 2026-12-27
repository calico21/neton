"""IMF PortWatch daily chokepoints & ports ArcGIS FeatureServer collector.

Operational Notice: announced temporary update suspension in early 2027 due to AIS vendor transition.
"""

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
from collectors.core.multidomain import (
    insert_feed_item_tx,
    safe_float,
    sync_source_from_registry_tx,
)
from lake.bronze import BronzeStore

SOURCE_ID = "imf_portwatch"
CHOKEPOINTS_QUERY = (
    "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/"
    "Daily_Chokepoints_Data/FeatureServer/0/query"
)
PORTS_QUERY = (
    "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/"
    "PortWatch_ports_database/FeatureServer/0/query"
)


def ingest_portwatch_bytes(
    *,
    raw_bytes: bytes,
    uri: str,
    kind: str,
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
    features = doc.get("features") if isinstance(doc, dict) else []
    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        for idx, feat in enumerate(features if isinstance(features, list) else []):
            attrs = feat.get("attributes") or {}
            geom = feat.get("geometry") or {}
            if kind == "ports":
                pid = str(attrs.get("portid") or attrs.get("OBJECTID") or idx)
                name = str(attrs.get("portname") or pid).strip()
                lat = safe_float(attrs.get("lat", geom.get("y")))
                lon = safe_float(attrs.get("lon", geom.get("x")))
                upsert_entity_with_identifiers_tx(
                    conn,
                    entity_type="port",
                    canonical_name=name,
                    aoi_id=None,
                    lat=lat,
                    lon=lon,
                    geo_precision="point" if (lat is not None and lon is not None) else "unknown",
                    source_artifact_id=ref.artifact_id,
                    attributes={
                        "country": attrs.get("country"),
                        "iso3": attrs.get("ISO3"),
                        "source_id": SOURCE_ID,
                        "notice": "temp_suspension_early_2027",
                    },
                    identifiers=[("PORTWATCH_ID", pid)],
                )
                written += 1
            else:
                cid = str(
                    attrs.get("portid")
                    or attrs.get("chokepoint_id")
                    or attrs.get("OBJECTID")
                    or idx
                )
                pname = str(attrs.get("portname") or cid)
                n_total = safe_float(attrs.get("n_total"))
                cap = safe_float(attrs.get("capacity"))
                dt_ms = attrs.get("date")
                ev_t = (
                    datetime.fromtimestamp(float(dt_ms) / 1000.0, tz=UTC)
                    if isinstance(dt_ms, (int, float))
                    else eff_tk
                )
                if insert_feed_item_tx(
                    conn,
                    logical_key=f"portwatch:chokepoint:{cid}:{ev_t.date().isoformat()}",
                    source_id=SOURCE_ID,
                    domain="maritime",
                    severity="info",
                    title=f"PortWatch {pname}: {int(n_total or 0)} transits",
                    summary=f"Capacity {cap or 0:.0f} (tanker={attrs.get('n_tanker')}, container={attrs.get('n_container')}). Notice: early-2027 vendor transition.",
                    url="https://portwatch.imf.org",
                    tags=["portwatch", "chokepoint", str(attrs.get("portname") or "")],
                    source_event_time=ev_t,
                    metadata=attrs,
                    artifact_id=ref.artifact_id,
                    ingested_at=eff_tk,
                ):
                    written += 1
    return written


def fetch_and_ingest_portwatch(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any], max_ports: int = 80
) -> int:
    total = 0
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=25.0) as http:
        fetched_at = datetime.now(UTC)
        r_cp = http.request(
            "GET",
            CHOKEPOINTS_QUERY,
            params={
                "where": "1=1",
                "outFields": "*",
                "orderByFields": "date DESC",
                "resultRecordCount": 56,
                "f": "json",
            },
        )
        total += ingest_portwatch_bytes(
            raw_bytes=r_cp.content,
            uri=r_cp.url,
            kind="chokepoints",
            fetched_at=fetched_at,
            bronze=bronze,
            conn=conn,
        )
        r_pt = http.request(
            "GET",
            PORTS_QUERY,
            params={
                "where": "1=1",
                "outFields": "portid,portname,country,ISO3,lat,lon",
                "resultRecordCount": max_ports,
                "f": "json",
            },
        )
        total += ingest_portwatch_bytes(
            raw_bytes=r_pt.content,
            uri=r_pt.url,
            kind="ports",
            fetched_at=fetched_at,
            bronze=bronze,
            conn=conn,
        )
    return total
