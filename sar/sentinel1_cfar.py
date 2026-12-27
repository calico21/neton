"""Sentinel-1 GRD quicklook CA-CFAR detector (zero-key STAC preview + numpy/scipy).

Honest physics note (ADR-0003):
- Zero-key CDSE STAC v1 exposes ~100 KB PNG quicklook thumbnails suitable for coarse
  CA-CFAR prototype verification (`detector_version='ca_cfar_quicklook_v1'`).
- Full radiometrically calibrated VV/VH 10 m GeoTIFF COG ship detection requires free
  `CDSE_USERNAME` / `CDSE_PASSWORD` credentials in `.env` (not silently faked).
"""

from __future__ import annotations

import json
import struct
import zlib
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import numpy as np
import psycopg
from psycopg.types.range import Int4Range
from scipy.ndimage import label, uniform_filter

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    ensure_aoi_tx,
    ensure_source_tx,
    upsert_artifact_tx,
    write_bronze_first,
)
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from pipeline.spatial import compute_h3_cells

S1_SOURCE_ID = "cdse_sentinel1"
CDSE_S1_STAC_URL = "https://stac.dataspace.copernicus.eu/v1/collections/sentinel-1-grd/items"
DETECTOR_VERSION = "ca_cfar_quicklook_v1"


@dataclass(frozen=True, slots=True)
class CfarTarget:
    row: int
    col: int
    row_min: int
    row_max: int
    col_min: int
    col_max: int
    area_px: int
    snr_db: float
    score: float


@dataclass(frozen=True, slots=True)
class SarIngestStats:
    scene_id: str
    artifact_id: str
    detections_inserted: int
    mode: str


def detect_targets_ca_cfar(
    gray: np.ndarray[Any, Any],
    *,
    guard_px: int = 2,
    train_px: int = 8,
    alpha: float = 4.2,
    min_area_px: int = 1,
    max_area_px: int = 60,
) -> list[CfarTarget]:
    """2D Cell-Averaging CFAR detector using pure numpy/scipy box filters."""
    arr = np.asarray(gray, dtype=np.float64)
    if arr.ndim != 2 or arr.shape[0] < 16 or arr.shape[1] < 16:
        return []

    outer_k = 2 * (guard_px + train_px) + 1
    inner_k = 2 * guard_px + 1
    outer_n = float(outer_k * outer_k)
    inner_n = float(inner_k * inner_k)
    bg_n = max(1.0, outer_n - inner_n)

    outer_mean = uniform_filter(arr, size=outer_k, mode="nearest")
    inner_mean = uniform_filter(arr, size=inner_k, mode="nearest")
    bg_mean = (outer_mean * outer_n - inner_mean * inner_n) / bg_n

    outer_sq = uniform_filter(arr * arr, size=outer_k, mode="nearest")
    inner_sq = uniform_filter(arr * arr, size=inner_k, mode="nearest")
    bg_sq = (outer_sq * outer_n - inner_sq * inner_n) / bg_n
    bg_std = np.sqrt(np.maximum(1.0, bg_sq - bg_mean * bg_mean))

    # Avoid edge artifacts and uniform dark land/padding borders.
    threshold = bg_mean + alpha * bg_std
    hits = (arr > threshold) & (arr > 30.0) & (bg_mean < 180.0)
    margin = guard_px + train_px
    hits[:margin, :] = False
    hits[-margin:, :] = False
    hits[:, :margin] = False
    hits[:, -margin:] = False

    labeled, num_feats = label(hits)
    targets: list[CfarTarget] = []
    for lbl in range(1, num_feats + 1):
        ys, xs = np.where(labeled == lbl)
        area = int(len(ys))
        if area < min_area_px or area > max_area_px:
            continue
        r_c = int(round(float(np.mean(ys))))
        c_c = int(round(float(np.mean(xs))))
        peak = float(np.max(arr[ys, xs]))
        local_bg = max(1.0, float(bg_mean[r_c, c_c]))
        snr_db = float(10.0 * np.log10(peak / local_bg))
        score = max(0.1, min(1.0, snr_db / 20.0))
        targets.append(
            CfarTarget(
                row=r_c,
                col=c_c,
                row_min=int(np.min(ys)),
                row_max=int(np.max(ys)) + 1,
                col_min=int(np.min(xs)),
                col_max=int(np.max(xs)) + 1,
                area_px=area,
                snr_db=round(snr_db, 2),
                score=round(score, 3),
            )
        )
    targets.sort(key=lambda t: t.snr_db, reverse=True)
    return targets[:100]


def _decode_png_grayscale(png_bytes: bytes) -> np.ndarray[Any, Any] | None:
    """Minimal dependency-free PNG decoder (8-bit RGB/RGBA/Grayscale) for quicklook CFAR."""
    if not png_bytes.startswith(b"\x89PNG\r\n\x1a\n"):
        return None
    pos = 8
    width = 0
    height = 0
    color_type = 0
    idat = bytearray()
    while pos + 8 <= len(png_bytes):
        length = struct.unpack(">I", png_bytes[pos : pos + 4])[0]
        ctype = png_bytes[pos + 4 : pos + 8]
        cdata = png_bytes[pos + 8 : pos + 8 + length]
        pos += 12 + length
        if ctype == b"IHDR":
            width, height, bit_depth, color_type, _, _, interlace = struct.unpack(">IIBBBBB", cdata)
            if bit_depth != 8 or interlace != 0:
                return None
        elif ctype == b"IDAT":
            idat.extend(cdata)
        elif ctype == b"IEND":
            break
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color_type)
    if not channels or width <= 0 or height <= 0:
        return None
    raw = zlib.decompress(bytes(idat))
    stride = width * channels
    out = np.zeros((height, stride), dtype=np.uint8)
    idx = 0
    for y in range(height):
        flt = raw[idx]
        idx += 1
        row = np.frombuffer(raw, dtype=np.uint8, count=stride, offset=idx).copy()
        idx += stride
        if flt == 1:
            for x in range(channels, stride):
                row[x] = (int(row[x]) + int(row[x - channels])) & 0xFF
        elif flt == 2 and y > 0:
            row = ((row.astype(np.int16) + out[y - 1].astype(np.int16)) & 0xFF).astype(np.uint8)
        elif flt == 3:
            up = out[y - 1] if y > 0 else np.zeros(stride, dtype=np.uint8)
            for x in range(stride):
                left = int(row[x - channels]) if x >= channels else 0
                row[x] = (int(row[x]) + ((left + int(up[x])) >> 1)) & 0xFF
        elif flt == 4:
            up = out[y - 1] if y > 0 else np.zeros(stride, dtype=np.uint8)
            for x in range(stride):
                a = int(row[x - channels]) if x >= channels else 0
                b = int(up[x])
                c = int(up[x - channels]) if x >= channels else 0
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                pr = a if (pa <= pb and pa <= pc) else (b if pb <= pc else c)
                row[x] = (int(row[x]) + pr) & 0xFF
        out[y] = row
    if channels == 1:
        return out.astype(np.float64)
    img = out.reshape((height, width, channels)).astype(np.float64)
    return np.asarray(0.299 * img[:, :, 0] + 0.587 * img[:, :, 1] + 0.114 * img[:, :, 2])


def fetch_and_detect_sentinel1_quicklook(
    *,
    aoi: AoiConfig,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    client: SafeHttpClient | None = None,
) -> SarIngestStats:
    min_lon, min_lat, max_lon, max_lat = aoi.bbox
    own = client is None
    http = client or SafeHttpClient(
        rate_per_sec=0.5, burst=1.0, timeout_s=25.0, max_bytes=4 * 1024 * 1024
    )
    try:
        fetched_at = datetime.now(UTC)
        stac_resp = http.request(
            "GET",
            CDSE_S1_STAC_URL,
            params={"bbox": f"{min_lon},{min_lat},{max_lon},{max_lat}", "limit": 2},
        )
        doc = json.loads(stac_resp.content.decode("utf-8"))
        feats = doc.get("features") or []
        if not feats:
            raise RuntimeError("No Sentinel-1 GRD scene found for AOI")
        feat = feats[0]
        scene_id = str(feat["id"])
        props = feat.get("properties") or {}
        acq_s = str(props.get("datetime") or "").replace("Z", "+00:00")
        acq_dt = datetime.fromisoformat(acq_s).astimezone(UTC)
        bbox = [float(x) for x in feat["bbox"]]
        thumb_href = str(feat["assets"]["thumbnail"]["href"])
        img_resp = http.request("GET", thumb_href)
    finally:
        if own:
            http.close()

    meta_bytes = json.dumps(feat, sort_keys=True, separators=(",", ":")).encode("utf-8")
    meta_ref, _ = write_bronze_first(
        bronze,
        meta_bytes,
        source_id=S1_SOURCE_ID,
        uri=stac_resp.url,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    img_ref, _ = write_bronze_first(
        bronze,
        img_resp.content,
        source_id=S1_SOURCE_ID,
        uri=thumb_href,
        content_type="image/png",
        fetched_at=fetched_at,
    )

    gray = _decode_png_grayscale(img_resp.content)
    targets = detect_targets_ca_cfar(gray, alpha=4.8, min_area_px=1, max_area_px=25) if gray is not None else []
    plat_raw = str(props.get("platform") or "S1D").upper().replace("-", "")
    plat = plat_raw if plat_raw in ("S1A", "S1B", "S1C", "S1D") else "S1D"
    inserted = 0

    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=S1_SOURCE_ID,
            display_name="Copernicus Sentinel-1 GRD SAR (Quicklook CA-CFAR)",
            domain="satellite_sar",
            license_tier="free_public",
            base_url=CDSE_S1_STAC_URL,
            rate_limit_rpm=10,
        )
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, meta_ref, ingested_at=fetched_at)
        upsert_artifact_tx(conn, img_ref, ingested_at=fetched_at)
        conn.execute(
            """
            INSERT INTO sar_scenes (
                scene_id, source_id, aoi_id, platform, product_type, acquisition_mode,
                orbit_direction, polarization, acquired_at, available_at, ingested_at,
                bbox_min_lon, bbox_min_lat, bbox_max_lon, bbox_max_lat,
                pixel_spacing_m, artifact_id, status
            )
            VALUES (%s, %s, %s, %s, 'GRD', 'IW', 'UNKNOWN', ARRAY['VV','VH'],
                    %s, %s, %s, %s, %s, %s, %s, 100.0, %s, 'processed')
            ON CONFLICT (scene_id) DO NOTHING
            """,
            (
                scene_id,
                S1_SOURCE_ID,
                aoi.aoi_id,
                plat,
                acq_dt,
                acq_dt,
                fetched_at,
                bbox[0],
                bbox[1],
                bbox[2],
                bbox[3],
                img_ref.artifact_id,
            ),
        )
        already = conn.execute(
            "SELECT count(*) FROM sar_detections WHERE scene_id = %s", (scene_id,)
        ).fetchone()
        if gray is not None and already is not None and int(already[0]) == 0:
            h, w = gray.shape
            for tgt in targets[:40]:
                lat = bbox[3] - (tgt.row / max(1, h - 1)) * (bbox[3] - bbox[1])
                lon = bbox[0] + (tgt.col / max(1, w - 1)) * (bbox[2] - bbox[0])
                cells = compute_h3_cells(lat, lon)
                conn.execute(
                    """
                    INSERT INTO sar_detections (
                        scene_id, detector_version, detection_kind,
                        lat, lon, h3_r5, h3_r7, snr_db, score,
                        pixel_bbox, artifact_id, ingested_at
                    )
                    VALUES (%s, %s, 'ship_cfar', %s, %s, %s, %s, %s, %s, %s::int4range[], %s, %s)
                    """,
                    (
                        scene_id,
                        DETECTOR_VERSION,
                        lat,
                        lon,
                        cells.h3_r5,
                        cells.h3_r7,
                        tgt.snr_db,
                        tgt.score,
                        [Int4Range(tgt.col_min, tgt.col_max), Int4Range(tgt.row_min, tgt.row_max)],
                        img_ref.artifact_id,
                        fetched_at,
                    ),
                )
                inserted += 1

    return SarIngestStats(
        scene_id=scene_id,
        artifact_id=img_ref.artifact_id,
        detections_inserted=inserted,
        mode="quicklook_ca_cfar_zero_key",
    )
