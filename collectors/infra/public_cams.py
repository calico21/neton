"""Public cameras metadata collector (TfL JamCams + Fintraffic). NEVER archives video streams!"""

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
from collectors.core.multidomain import safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore

SOURCE_ID = "public_cams"
TFL_JAMCAMS_URL = "https://api.tfl.gov.uk/Place/Type/JamCam"
FINTRAFFIC_CAMS_URL = "https://tie.digitraffic.fi/api/weathercam/v1/stations"


def fetch_and_ingest_public_cams(
    *, bronze: BronzeStore, conn: psycopg.Connection[Any], max_per_source: int = 40
) -> int:
    written = 0
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        # 1) London TfL JamCams (metadata + imageUrl only)
        try:
            r_tfl = http.request("GET", TFL_JAMCAMS_URL)
            ref, _ = write_bronze_first(
                bronze,
                r_tfl.content,
                source_id=SOURCE_ID,
                uri=TFL_JAMCAMS_URL,
                content_type="application/json",
                fetched_at=fetched_at,
                knowledge_mode="static_reference",
            )
            items = json.loads(r_tfl.content.decode("utf-8"))
            with conn.transaction():
                sync_source_from_registry_tx(conn, SOURCE_ID)
                upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
                for cam in (items if isinstance(items, list) else [])[:max_per_source]:
                    lat, lon = safe_float(cam.get("lat")), safe_float(cam.get("lon"))
                    cid = str(cam.get("id") or "").strip()
                    if not cid or lat is None or lon is None:
                        continue
                    props = {
                        p.get("key"): p.get("value")
                        for p in (cam.get("additionalProperties") or [])
                        if isinstance(p, dict)
                    }
                    upsert_entity_with_identifiers_tx(
                        conn,
                        entity_type="camera",
                        canonical_name=str(cam.get("commonName") or cid),
                        aoi_id="eu_core",
                        lat=lat,
                        lon=lon,
                        geo_precision="point",
                        source_artifact_id=ref.artifact_id,
                        attributes={
                            "provider": "tfl_jamcam",
                            "snapshot_url": props.get("imageUrl"),
                            "video_archived": False,
                        },
                        identifiers=[("CAMERA_ID", f"tfl:{cid}")],
                    )
                    written += 1
        except Exception:
            pass

        # 2) Finland Fintraffic road cams (metadata only)
        try:
            r_ft = http.request(
                "GET", FINTRAFFIC_CAMS_URL, headers={"Digitraffic-User": "NetonGeoResearch/0.2"}
            )
            ref_ft, _ = write_bronze_first(
                bronze,
                r_ft.content,
                source_id=SOURCE_ID,
                uri=FINTRAFFIC_CAMS_URL,
                content_type="application/json",
                fetched_at=fetched_at,
                knowledge_mode="static_reference",
            )
            doc = json.loads(r_ft.content.decode("utf-8"))
            with conn.transaction():
                sync_source_from_registry_tx(conn, SOURCE_ID)
                upsert_artifact_tx(conn, ref_ft, ingested_at=fetched_at)
                for feat in (doc.get("features") or [])[:max_per_source]:
                    geom = feat.get("geometry") or {}
                    coords = geom.get("coordinates") or []
                    props = feat.get("properties") or {}
                    cid = str(feat.get("id") or props.get("id") or "").strip()
                    if not cid or len(coords) < 2:
                        continue
                    lon, lat = safe_float(coords[0]), safe_float(coords[1])
                    if lat is None or lon is None:
                        continue
                    upsert_entity_with_identifiers_tx(
                        conn,
                        entity_type="camera",
                        canonical_name=str(props.get("name") or cid),
                        aoi_id="baltic_ais",
                        lat=lat,
                        lon=lon,
                        geo_precision="point",
                        source_artifact_id=ref_ft.artifact_id,
                        attributes={
                            "provider": "fintraffic",
                            "snapshot_url": f"https://weathercam.digitraffic.fi/{cid}.jpg",
                            "video_archived": False,
                        },
                        identifiers=[("CAMERA_ID", f"ft:{cid}")],
                    )
                    written += 1
        except Exception:
            pass
    return written
