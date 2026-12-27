"""Zero-key Sentinel-2 L2A true-color preview collector via Copernicus Data Space STAC v1.

Live-verified endpoints (2026-12-27):
- STAC items: https://stac.dataspace.copernicus.eu/v1/collections/sentinel-2-l2a/items
- Public preview asset: `assets.thumbnail.href` (datahub.creodias.eu, ~4-20 KB JPEG, no key)
Note: `earth-search.aws.amazon.com` did not resolve DNS in this environment, and
Microsoft Planetary Computer storage blobs returned HTTP 409 without SAS signing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    ensure_aoi_tx,
    ensure_source_tx,
    upsert_artifact_tx,
    write_bronze_first,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore

SENTINEL2_SOURCE_ID = "cdse_sentinel2"
CDSE_STAC_ITEMS_URL = "https://stac.dataspace.copernicus.eu/v1/collections/sentinel-2-l2a/items"
MAX_PREVIEW_BYTES = 4 * 1024 * 1024  # 4 MiB safety cap for preview/thumbnail images.


@dataclass(frozen=True, slots=True)
class Sentinel2IngestResult:
    """Summary of one Sentinel-2 L2A preview ingest."""

    scene_id: str
    acquisition_time: str
    cloud_cover_pct: float | None
    platform: str
    bbox: tuple[float, float, float, float]
    content_type: str
    byte_size: int
    artifact_id: str
    metadata_artifact_id: str
    inserted: bool


def _detect_image_content_type(raw: bytes) -> str:
    if raw.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if raw.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if len(raw) >= 12 and raw[:4] == b"RIFF" and raw[8:12] == b"WEBP":
        return "image/webp"
    raise ValueError("Downloaded preview bytes are not a valid JPEG, PNG, or WebP image")


def _bbox_overlap_fraction(
    scene_bbox: tuple[float, float, float, float],
    aoi_bbox: tuple[float, float, float, float],
) -> float:
    ix = max(0.0, min(scene_bbox[2], aoi_bbox[2]) - max(scene_bbox[0], aoi_bbox[0]))
    iy = max(0.0, min(scene_bbox[3], aoi_bbox[3]) - max(scene_bbox[1], aoi_bbox[1]))
    aoi_area = max(1e-9, (aoi_bbox[2] - aoi_bbox[0]) * (aoi_bbox[3] - aoi_bbox[1]))
    return (ix * iy) / aoi_area


def _parse_iso_utc(raw: str) -> datetime:
    cleaned = raw.strip()
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    dt = datetime.fromisoformat(cleaned)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def select_best_scene(
    features: list[dict[str, Any]],
    aoi: AoiConfig,
    *,
    max_cloud_pct: float = 25.0,
) -> dict[str, Any]:
    """Select the freshest cloud-compliant scene with strongest AOI coverage."""
    eligible: list[tuple[str, float, float, dict[str, Any]]] = []
    for feat in features:
        if not isinstance(feat, dict):
            continue
        props = feat.get("properties") or {}
        assets = feat.get("assets") or {}
        bbox = feat.get("bbox")
        dt_str = props.get("datetime")
        thumb = assets.get("thumbnail") or assets.get("preview")
        if (
            not isinstance(dt_str, str)
            or not isinstance(bbox, list)
            or len(bbox) != 4
            or not isinstance(thumb, dict)
            or not isinstance(thumb.get("href"), str)
        ):
            continue
        cloud = props.get("eo:cloud_cover")
        if isinstance(cloud, (int, float)) and float(cloud) > max_cloud_pct:
            continue
        s_bbox = (float(bbox[0]), float(bbox[1]), float(bbox[2]), float(bbox[3]))
        ov = _bbox_overlap_fraction(s_bbox, aoi.bbox)
        if ov <= 0.05:
            continue
        # Group by UTC calendar day so within the latest pass we prefer best AOI coverage.
        day_key = dt_str[:10]
        cloud_val = float(cloud) if isinstance(cloud, (int, float)) else 50.0
        eligible.append((day_key, ov, -cloud_val, feat))

    if not eligible:
        raise RuntimeError(
            f"No Sentinel-2 L2A scene found for {aoi.aoi_id} with cloud <= {max_cloud_pct}%"
        )
    eligible.sort(key=lambda item: (item[0], item[1], item[2]), reverse=True)
    return eligible[0][3]


def ingest_sentinel2_scene(
    *,
    scene_feature: dict[str, Any],
    image_bytes: bytes,
    image_uri: str,
    metadata_uri: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
) -> Sentinel2IngestResult:
    """Persist STAC JSON + verified preview image in Bronze and register in imagery_scenes."""
    content_type = _detect_image_content_type(image_bytes)
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    scene_id = str(scene_feature["id"]).strip()
    props = scene_feature.get("properties") or {}
    acq_dt = _parse_iso_utc(str(props["datetime"]))
    cloud_raw = props.get("eo:cloud_cover")
    cloud_pct = float(cloud_raw) if isinstance(cloud_raw, (int, float)) else None
    platform = str(props.get("platform") or "sentinel-2").strip().lower()
    raw_bbox = scene_feature["bbox"]
    bbox = (float(raw_bbox[0]), float(raw_bbox[1]), float(raw_bbox[2]), float(raw_bbox[3]))

    meta_bytes = json.dumps(scene_feature, sort_keys=True, separators=(",", ":")).encode("utf-8")
    meta_ref, _ = write_bronze_first(
        bronze,
        meta_bytes,
        source_id=SENTINEL2_SOURCE_ID,
        uri=metadata_uri,
        content_type="application/json",
        fetched_at=fetched_at,
        knowledge_mode="live",
    )
    img_ref, _ = write_bronze_first(
        bronze,
        image_bytes,
        source_id=SENTINEL2_SOURCE_ID,
        uri=image_uri,
        content_type=content_type,
        fetched_at=fetched_at,
        knowledge_mode="live",
    )

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=SENTINEL2_SOURCE_ID,
            display_name="Copernicus Sentinel-2 L2A Optical Preview",
            domain="satellite_eo",
            license_tier="free_public",
            base_url=CDSE_STAC_ITEMS_URL,
            rate_limit_rpm=20,
            requires_api_key=False,
            enabled=True,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, meta_ref, ingested_at=effective_ingested)
        upsert_artifact_tx(conn, img_ref, ingested_at=effective_ingested)

        row = conn.execute(
            """
            INSERT INTO imagery_scenes (
                scene_id, source_id, aoi_id, collection, platform,
                acquisition_time, cloud_cover_pct,
                bbox_min_lon, bbox_min_lat, bbox_max_lon, bbox_max_lat,
                content_type, byte_size, artifact_id, metadata_artifact_id, ingested_at
            )
            VALUES (%s, %s, %s, 'sentinel-2-l2a', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (scene_id) DO NOTHING
            RETURNING scene_id
            """,
            (
                scene_id,
                SENTINEL2_SOURCE_ID,
                aoi.aoi_id,
                platform,
                acq_dt,
                cloud_pct,
                bbox[0],
                bbox[1],
                bbox[2],
                bbox[3],
                content_type,
                len(image_bytes),
                img_ref.artifact_id,
                meta_ref.artifact_id,
                effective_ingested,
            ),
        ).fetchone()

    return Sentinel2IngestResult(
        scene_id=scene_id,
        acquisition_time=acq_dt.isoformat(),
        cloud_cover_pct=cloud_pct,
        platform=platform,
        bbox=bbox,
        content_type=content_type,
        byte_size=len(image_bytes),
        artifact_id=img_ref.artifact_id,
        metadata_artifact_id=meta_ref.artifact_id,
        inserted=row is not None,
    )


def fetch_and_ingest_latest_sentinel2(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    max_cloud_pct: float = 25.0,
    limit: int = 20,
    client: SafeHttpClient | None = None,
) -> Sentinel2IngestResult:
    """Query CDSE STAC v1 for the latest low-cloud Sentinel-2 L2A preview over the AOI."""
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    params = {"bbox": f"{min_lon},{min_lat},{max_lon},{max_lat}", "limit": limit}
    own_client = client is None
    http = client or SafeHttpClient(
        rate_per_sec=0.5, burst=1.0, timeout_s=25.0, max_bytes=MAX_PREVIEW_BYTES
    )
    try:
        fetched_at = datetime.now(UTC)
        stac_resp = http.request("GET", CDSE_STAC_ITEMS_URL, params=params)
        doc = json.loads(stac_resp.content.decode("utf-8"))
        features = doc.get("features") if isinstance(doc, dict) else None
        if not isinstance(features, list):
            raise RuntimeError("CDSE STAC response missing 'features' list")
        best = select_best_scene(features, aoi, max_cloud_pct=max_cloud_pct)
        thumb_href = str((best["assets"].get("thumbnail") or best["assets"].get("preview"))["href"])
        img_resp = http.request("GET", thumb_href)
    finally:
        if own_client:
            http.close()

    return ingest_sentinel2_scene(
        scene_feature=best,
        image_bytes=img_resp.content,
        image_uri=thumb_href,
        metadata_uri=stac_resp.url,
        fetched_at=fetched_at,
        aoi=aoi,
        bronze=bronze,
        conn=conn,
        ingested_at=fetched_at,
    )
