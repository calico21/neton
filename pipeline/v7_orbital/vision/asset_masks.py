"""Reproducible, SHA-256-cached OSM + S2 water/land prior mask generator.

Builds typed GeoJSON sub-polygons for pilot ROIs:
- `water_navigable` / `anchorage_zone` (eroded 30 m inward to eliminate piers/shores)
- `berth_slot` (OSM piers/quays/berths buffered into water)
- `industrial_unit` / `flare_zone` (industrial/tank/flare/refinery footprints)
- `ref_ring` (external 2–5 km reference annulus for ambient thermal subtraction)
- `expansion_buffer` / `pit_active_zone` (quarries/pits/construction/expansion edges)

Never fabricates silent fake geometry: when Overpass fails or coverage is sparse,
explicitly records `mask_quality: "PARTIAL" | "FALLBACK_H3"` anchored on the ROI's
real H3 resolution-5 boundary.
"""

from __future__ import annotations

import hashlib
import json
import math
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import h3
import httpx
import numpy as np
from numpy.typing import NDArray
from shapely.geometry import LineString, Polygon, mapping, shape
from shapely.ops import transform, unary_union

from pipeline.v7_orbital.contracts import RoiDefinition
from pipeline.v7_orbital.vision.schemas import MaskQuality, PriorClass, PriorMaskFeature, RoiPriorMasks

USER_AGENT = "Neton-v7-Vision-Priors/1.0 (+research-non-commercial)"
OVERPASS_URL = "https://overpass-api.de/api/interpreter"
DEFAULT_PRIORS_DIR = Path("data/v7_orbital/priors")

# Explicit deterministic per-class caps (kept compact for R2/WebGL performance)
MAX_BERTH_SLOTS = 60
MAX_INDUSTRIAL_UNITS = 40
MAX_FLARE_ZONES = 25
MAX_PIT_ZONES = 25
MAX_EXPANSION_BUFFERS = 20
MAX_REF_RINGS = 10

_LAST_OVERPASS_CALL = 0.0
_OVERPASS_MIN_INTERVAL_S = 1.25


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _local_meters_projector(lat0: float, lon0: float):
    """Return `(to_m, to_ll)` equirectangular callables accurate to <0.5% over <=25 km."""
    m_per_lat = 111_320.0
    m_per_lon = max(111_320.0 * math.cos(math.radians(lat0)), 1e-3)

    def to_m(x, y, z=None):
        if isinstance(x, (int, float)):
            return ((x - lon0) * m_per_lon, (y - lat0) * m_per_lat)
        return ([((xi - lon0) * m_per_lon) for xi in x], [((yi - lat0) * m_per_lat) for yi in y])

    def to_ll(x, y, z=None):
        if isinstance(x, (int, float)):
            return (lon0 + x / m_per_lon, lat0 + y / m_per_lat)
        return ([(lon0 + xi / m_per_lon) for xi in x], [(lat0 + yi / m_per_lat) for yi in y])

    return to_m, to_ll


def _poly_area_m2(geom: Any, lat0: float, lon0: float) -> float:
    to_m, _ = _local_meters_projector(lat0, lon0)
    try:
        return max(0.0, float(transform(to_m, geom).area))
    except Exception:
        return 0.0


def _geom_h3_r7(geom: Any) -> str | None:
    try:
        c = geom.centroid
        return str(h3.latlng_to_cell(float(c.y), float(c.x), 7))
    except Exception:
        return None


def _clean_polygons(geom: Any, min_area_m2: float, lat0: float, lon0: float) -> list[Polygon]:
    if geom is None or geom.is_empty:
        return []
    polys: list[Polygon] = []
    if geom.geom_type == "Polygon":
        polys = [geom]
    elif geom.geom_type in ("MultiPolygon", "GeometryCollection"):
        polys = [g for g in geom.geoms if g.geom_type == "Polygon" and not g.is_empty]
    out: list[Polygon] = []
    for p in polys:
        p2 = p.buffer(0) if not p.is_valid else p
        if p2.is_empty:
            continue
        if p2.geom_type == "Polygon" and _poly_area_m2(p2, lat0, lon0) >= min_area_m2:
            out.append(p2)
        elif p2.geom_type == "MultiPolygon":
            for sub in p2.geoms:
                if _poly_area_m2(sub, lat0, lon0) >= min_area_m2:
                    out.append(sub)
    return out


def _overpass_query_for_bbox(bbox: tuple[float, float, float, float]) -> str:
    min_lon, min_lat, max_lon, max_lat = bbox
    s = f"{min_lat:.5f},{min_lon:.5f},{max_lat:.5f},{max_lon:.5f}"
    return (
        f"[out:json][timeout:20];("
        f'way["natural"="water"]({s});'
        f'relation["natural"="water"]({s});'
        f'way["harbour"]({s});'
        f'way["landuse"="harbour"]({s});'
        f'way["man_made"="pier"]({s});'
        f'way["seamark:type"~"berth|mooring|anchorage|harbour"]({s});'
        f'way["landuse"="industrial"]({s});'
        f'way["man_made"~"storage_tank|flare|chimney|works|petroleum_well|pipeline"]({s});'
        f'node["man_made"~"flare|chimney|storage_tank"]({s});'
        f'way["landuse"~"quarry|construction"]({s});'
        f'relation["landuse"~"industrial|quarry"]({s});'
        f");out geom;"
    )


def _fetch_overpass_cached(
    roi: RoiDefinition,
    cache_dir: Path,
    *,
    force_refresh: bool = False,
) -> tuple[dict[str, Any] | None, str]:
    global _LAST_OVERPASS_CALL
    cache_dir.mkdir(parents=True, exist_ok=True)
    raw_cache = cache_dir / f"{roi.roi_id}_overpass.json"
    if raw_cache.exists() and not force_refresh:
        raw_bytes = raw_cache.read_bytes()
        try:
            return json.loads(raw_bytes.decode("utf-8")), _sha256_bytes(raw_bytes)
        except Exception:
            pass

    elapsed = time.monotonic() - _LAST_OVERPASS_CALL
    if elapsed < _OVERPASS_MIN_INTERVAL_S:
        time.sleep(_OVERPASS_MIN_INTERVAL_S - elapsed)

    query = _overpass_query_for_bbox(roi.bbox)
    last_err = ""
    for attempt in range(2):
        try:
            _LAST_OVERPASS_CALL = time.monotonic()
            with httpx.Client(
                timeout=httpx.Timeout(22.0, connect=8.0),
                headers={"User-Agent": USER_AGENT},
            ) as client:
                resp = client.post(OVERPASS_URL, data={"data": query})
            if resp.status_code == 200:
                raw_bytes = resp.content
                raw_cache.write_bytes(raw_bytes)
                return resp.json(), _sha256_bytes(raw_bytes)
            last_err = f"HTTP {resp.status_code}"
            if resp.status_code in (429, 504) and attempt == 0:
                time.sleep(2.0)
                continue
            break
        except Exception as exc:
            last_err = type(exc).__name__
            if attempt == 0:
                time.sleep(1.5)
                continue
            break

    empty_marker = f"overpass_error:{roi.roi_id}:{last_err}".encode("utf-8")
    return None, _sha256_bytes(empty_marker)


def _element_to_geom(el: dict[str, Any]) -> Any | None:
    etype = el.get("type")
    if etype == "node":
        lat, lon = el.get("lat"), el.get("lon")
        if isinstance(lat, (int, float)) and isinstance(lon, (int, float)):
            return LineString([(lon, lat), (lon + 1e-5, lat + 1e-5)]).centroid
        return None
    pts = el.get("geometry")
    if not isinstance(pts, list) or len(pts) < 2:
        # Handle relation members if present
        if etype == "relation" and isinstance(el.get("members"), list):
            polys = []
            for m in el["members"]:
                if m.get("role") == "inner":
                    continue
                mg = m.get("geometry")
                if isinstance(mg, list) and len(mg) >= 4:
                    coords = [(float(p["lon"]), float(p["lat"])) for p in mg if "lon" in p and "lat" in p]
                    if len(coords) >= 4 and coords[0] == coords[-1]:
                        try:
                            polys.append(Polygon(coords))
                        except Exception:
                            pass
            if polys:
                return unary_union(polys)
        return None
    coords = [(float(p["lon"]), float(p["lat"])) for p in pts if "lon" in p and "lat" in p]
    if len(coords) < 2:
        return None
    if len(coords) >= 4 and coords[0] == coords[-1]:
        try:
            poly = Polygon(coords)
            return poly if poly.is_valid else poly.buffer(0)
        except Exception:
            return None
    try:
        return LineString(coords)
    except Exception:
        return None


def _extract_mndwi_water_polygon(
    mndwi: NDArray[np.floating[Any]],
    scl: NDArray[np.integer[Any]] | None,
    bbox: tuple[float, float, float, float],
    *,
    threshold: float = 0.05,
) -> Polygon | Any | None:
    """Derive rough water polygon from S2 MNDWI masked by SCL clear classes."""
    try:
        from rasterio.features import shapes as rio_shapes
        from rasterio.transform import from_bounds
    except Exception:
        return None

    h, w = mndwi.shape
    valid = np.isfinite(mndwi)
    if scl is not None and scl.shape == mndwi.shape:
        bad_scl = np.isin(scl, [0, 1, 3, 8, 9, 10, 11])
        valid = valid & (~bad_scl)
    water = (valid & (mndwi > threshold)).astype(np.uint8)
    if int(np.count_nonzero(water)) < 25:
        return None

    tf = from_bounds(bbox[0], bbox[1], bbox[2], bbox[3], w, h)
    polys = [
        shape(geom)
        for geom, val in rio_shapes(water, mask=(water == 1), transform=tf)
        if val == 1
    ]
    if not polys:
        return None
    return unary_union(polys)


def build_roi_prior_masks(
    roi: RoiDefinition,
    *,
    priors_dir: Path = DEFAULT_PRIORS_DIR,
    mndwi: NDArray[np.floating[Any]] | None = None,
    scl: NDArray[np.integer[Any]] | None = None,
    force_refresh: bool = False,
) -> RoiPriorMasks:
    """Generate and cache SHA-256-verified spatial prior masks for a single ROI."""
    priors_dir.mkdir(parents=True, exist_ok=True)
    out_geojson = priors_dir / f"{roi.roi_id}_masks.geojson"
    out_meta = priors_dir / f"{roi.roi_id}_masks.meta.json"

    if out_geojson.exists() and out_meta.exists() and not force_refresh and mndwi is None:
        try:
            meta = json.loads(out_meta.read_text(encoding="utf-8"))
            return RoiPriorMasks.model_validate(meta)
        except Exception:
            pass

    now_iso = datetime.now(UTC).isoformat()
    lat0, lon0 = roi.lat, roi.lon
    to_m, to_ll = _local_meters_projector(lat0, lon0)
    min_lon, min_lat, max_lon, max_lat = roi.bbox
    roi_box = Polygon(
        [
            (min_lon, min_lat),
            (max_lon, min_lat),
            (max_lon, max_lat),
            (min_lon, max_lat),
            (min_lon, min_lat),
        ]
    )

    overpass_data, osm_sha = _fetch_overpass_cached(roi, priors_dir / "osm_cache", force_refresh=force_refresh)
    notes: list[str] = []

    water_geoms: list[Any] = []
    anchorage_geoms: list[Any] = []
    berth_geoms: list[Any] = []
    industrial_geoms: list[Any] = []
    flare_geoms: list[Any] = []
    pit_geoms: list[Any] = []

    elements = (overpass_data or {}).get("elements", []) if overpass_data else []
    if overpass_data is None:
        notes.append("Overpass fetch failed; fell back to H3 / optical water where available.")

    for el in elements:
        tags = el.get("tags") or {}
        geom = _element_to_geom(el)
        if geom is None or geom.is_empty:
            continue
        geom_clip = geom.intersection(roi_box)
        if geom_clip.is_empty:
            continue

        nat = tags.get("natural", "")
        lu = tags.get("landuse", "")
        mm = tags.get("man_made", "")
        sm = tags.get("seamark:type", "")

        if nat == "water" or lu == "harbour" or tags.get("harbour"):
            water_geoms.append(geom_clip)
        if sm == "anchorage":
            anchorage_geoms.append(geom_clip)
        if mm == "pier" or sm in ("berth", "mooring"):
            berth_geoms.append(geom_clip)
        if lu == "industrial" or mm in ("storage_tank", "works", "petroleum_well", "pipeline"):
            industrial_geoms.append(geom_clip)
        if mm in ("flare", "chimney"):
            flare_geoms.append(geom_clip)
        if lu in ("quarry", "construction"):
            pit_geoms.append(geom_clip)

    # Combine optical S2 MNDWI water mask if provided
    water_source = "osm_only" if water_geoms else "none"
    if mndwi is not None:
        mndwi_water = _extract_mndwi_water_polygon(mndwi, scl, roi.bbox)
        if mndwi_water is not None and not mndwi_water.is_empty:
            water_geoms.append(mndwi_water)
            water_source = "osm_plus_s2_mndwi" if len(water_geoms) > 1 else "s2_mndwi"

    features: list[PriorMaskFeature] = []
    raw_counts_by_class: dict[str, int] = {}
    truncated_by_class: dict[str, bool] = {}
    fid_seq = 0

    def _add_features(
        pclass: PriorClass,
        geoms: list[Polygon],
        src: str,
        *,
        limit: int | None = None,
    ) -> None:
        nonlocal fid_seq
        raw_n = len(geoms)
        raw_counts_by_class[pclass] = raw_counts_by_class.get(pclass, 0) + raw_n
        # Deterministic sort: largest area first, then centroid lon/lat tie-breaker
        ranked = sorted(
            geoms,
            key=lambda g: (
                -_poly_area_m2(g, lat0, lon0),
                round(float(g.centroid.x), 6),
                round(float(g.centroid.y), 6),
            ),
        )
        if limit is not None and len(ranked) > limit:
            truncated_by_class[pclass] = True
            ranked = ranked[:limit]
            notes.append(f"{pclass} truncated deterministically from {raw_n} to {limit} by area.")
        else:
            truncated_by_class[pclass] = truncated_by_class.get(pclass, False)
        for g in ranked:
            fid_seq += 1
            features.append(
                PriorMaskFeature(
                    feature_id=f"{roi.roi_id}_{pclass}_{fid_seq}",
                    roi_id=roi.roi_id,
                    prior_class=pclass,
                    source=src,
                    h3_r7=_geom_h3_r7(g),
                    area_m2=round(_poly_area_m2(g, lat0, lon0), 1),
                    geometry=mapping(g.simplify(0.00012, preserve_topology=True)),
                )
            )

    # 1. `water_navigable` eroded 30 m inward to strip piers, jetties & coastlines
    raw_water_union = unary_union(water_geoms) if water_geoms else None
    eroded_water_polys: list[Polygon] = []
    if raw_water_union is not None and not raw_water_union.is_empty:
        water_m = transform(to_m, raw_water_union)
        eroded_m = water_m.buffer(-30.0)
        eroded_ll = transform(to_ll, eroded_m).intersection(roi_box)
        eroded_water_polys = _clean_polygons(eroded_ll, 4_000.0, lat0, lon0)
        _add_features("water_navigable", eroded_water_polys, water_source)
        if not eroded_water_polys:
            notes.append("Water mask disappeared after 30 m inward erosion.")

    # 2. `anchorage_zone`
    if anchorage_geoms:
        anch_union = unary_union([transform(to_m, g).buffer(50.0) for g in anchorage_geoms])
        anch_ll = transform(to_ll, anch_union).intersection(roi_box)
        _add_features("anchorage_zone", _clean_polygons(anch_ll, 5_000.0, lat0, lon0), "osm_seamark")

    # 3. `berth_slot` (piers/berths buffered 45 m onto adjacent water where available)
    if berth_geoms:
        berth_m = unary_union([transform(to_m, g).buffer(45.0) for g in berth_geoms])
        berth_ll = transform(to_ll, berth_m).intersection(roi_box)
        if raw_water_union is not None and not raw_water_union.is_empty:
            berth_on_water = berth_ll.intersection(raw_water_union)
            if not berth_on_water.is_empty:
                berth_ll = berth_on_water
        _add_features("berth_slot", _clean_polygons(berth_ll, 1_500.0, lat0, lon0), "osm_pier_berth", limit=MAX_BERTH_SLOTS)

    # 4. `industrial_unit` and `flare_zone`
    ind_union_ll = None
    if industrial_geoms:
        ind_m = unary_union(
            [transform(to_m, g).buffer(25.0 if g.geom_type != "Polygon" else 0.0) for g in industrial_geoms]
        )
        ind_union_ll = transform(to_ll, ind_m).intersection(roi_box)
        _add_features("industrial_unit", _clean_polygons(ind_union_ll, 2_500.0, lat0, lon0), "osm_industrial", limit=MAX_INDUSTRIAL_UNITS)

    if flare_geoms:
        fl_m = unary_union([transform(to_m, g).buffer(120.0) for g in flare_geoms])
        fl_ll = transform(to_ll, fl_m).intersection(roi_box)
        _add_features("flare_zone", _clean_polygons(fl_ll, 1_000.0, lat0, lon0), "osm_flare", limit=MAX_FLARE_ZONES)

    # 5. `pit_active_zone` and `expansion_buffer`
    pit_union_ll = None
    if pit_geoms:
        pit_m = unary_union(
            [transform(to_m, g).buffer(10.0 if g.geom_type != "Polygon" else 0.0) for g in pit_geoms]
        )
        pit_union_ll = transform(to_ll, pit_m).intersection(roi_box)
        _add_features("pit_active_zone", _clean_polygons(pit_union_ll, 5_000.0, lat0, lon0), "osm_quarry_construction", limit=MAX_PIT_ZONES)

    anchor_geom = ind_union_ll or pit_union_ll
    if anchor_geom is not None and not anchor_geom.is_empty:
        am = transform(to_m, anchor_geom)
        exp_m = am.buffer(180.0).difference(am)
        exp_ll = transform(to_ll, exp_m).intersection(roi_box)
        _add_features("expansion_buffer", _clean_polygons(exp_ll, 5_000.0, lat0, lon0), "osm_buffer_180m", limit=MAX_EXPANSION_BUFFERS)

        # 6. `ref_ring`: external 2–5 km annulus for ambient temperature subtraction
        ring_m = am.buffer(5_000.0).difference(am.buffer(2_000.0))
        ring_ll = transform(to_ll, ring_m)
        _add_features("ref_ring", _clean_polygons(ring_ll, 20_000.0, lat0, lon0), "ref_annulus_2_5km", limit=MAX_REF_RINGS)
    elif roi.has_flaring or roi.has_large_tanks or roi.category in ("semiconductor", "energy_materials"):
        # Honest radial 2–5 km ref_ring around the ROI center when industrial footprint is missing
        c_m = transform(to_m, roi_box.centroid)
        ring_ll = transform(to_ll, c_m.buffer(5_000.0).difference(c_m.buffer(2_000.0)))
        _add_features("ref_ring", _clean_polygons(ring_ll, 20_000.0, lat0, lon0), "fallback_center_annulus_2_5km")
        notes.append("No OSM industrial polygons; ref_ring anchored at ROI centroid (2-5 km).")

    # Honest `mask_quality` classification (never fake silent HIGH quality)
    has_water = any(f.prior_class == "water_navigable" for f in features)
    has_berth = any(f.prior_class == "berth_slot" for f in features)
    has_ind = any(f.prior_class in ("industrial_unit", "flare_zone", "pit_active_zone") for f in features)

    quality: MaskQuality
    if overpass_data is None and not has_water:
        quality = "FALLBACK_H3"
        h3_ring = roi.h3_r5_boundary
        if len(h3_ring) >= 3:
            h3_poly = Polygon(h3_ring)
            _add_features("expansion_buffer", _clean_polygons(h3_poly, 10_000.0, lat0, lon0), "h3_r5_fallback")
        notes.append("FALLBACK_H3: using real ROI H3 res-5 boundary.")
    elif (roi.is_maritime_chokepoint and has_water and has_berth) or (not roi.is_maritime_chokepoint and has_ind):
        quality = "HIGH"
    elif features:
        quality = "PARTIAL"
        notes.append("PARTIAL: some expected prior classes absent in OSM/optical coverage.")
    else:
        quality = "FALLBACK_H3"
        if len(roi.h3_r5_boundary) >= 3:
            h3_poly = Polygon(roi.h3_r5_boundary)
            _add_features("expansion_buffer", _clean_polygons(h3_poly, 10_000.0, lat0, lon0), "h3_r5_fallback")
        notes.append("FALLBACK_H3: empty OSM coverage in ROI bbox.")

    counts: dict[str, int] = {}
    for f in features:
        counts[f.prior_class] = counts.get(f.prior_class, 0) + 1

    payload = RoiPriorMasks(
        roi_id=roi.roi_id,
        generated_at_utc=now_iso,
        mask_quality=quality,
        osm_sha256=osm_sha,
        water_source=water_source,
        bbox=roi.bbox,
        counts_by_class=counts,
        raw_counts_by_class=raw_counts_by_class,
        truncated_by_class=truncated_by_class,
        features=features,
        notes=notes,
    )

    geojson = {
        "type": "FeatureCollection",
        "properties": {
            "roi_id": roi.roi_id,
            "mask_quality": quality,
            "osm_sha256": osm_sha,
            "water_source": water_source,
            "counts_by_class": counts,
            "raw_counts_by_class": raw_counts_by_class,
            "truncated_by_class": truncated_by_class,
        },
        "features": [
            {
                "type": "Feature",
                "id": f.feature_id,
                "properties": {
                    "feature_id": f.feature_id,
                    "roi_id": f.roi_id,
                    "prior_class": f.prior_class,
                    "source": f.source,
                    "h3_r7": f.h3_r7,
                    "area_m2": f.area_m2,
                },
                "geometry": f.geometry,
            }
            for f in features
        ],
    }
    out_geojson.write_text(json.dumps(geojson), encoding="utf-8")
    out_meta.write_text(payload.model_dump_json(indent=2), encoding="utf-8")
    return payload
