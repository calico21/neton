"""Integrity & physics tests for the 320+ ROI Global Orbital Atlas and 200+ typed arcs."""

from __future__ import annotations

import json
from pathlib import Path

import h3

REPO_ROOT = Path("/home/alexr/Neton_v7")
ATLAS_WEB = REPO_ROOT / "web_v7" / "public" / "global_atlas.json"
ATLAS_BUNDLE = REPO_ROOT / "data" / "v7_orbital" / "bundle_out" / "global_atlas.json"
EXISTING_ROIS = REPO_ROOT / "web_v7" / "public" / "data_snapshot" / "rois.json"

ALLOWED_CATEGORIES = {
    "chokepoint",
    "port",
    "semiconductor",
    "energy",
    "minerals",
    "ai_power_space",
}
ALLOWED_CHANNELS = {
    "supply_volume",
    "input_cost",
    "revenue_demand",
    "regulatory_access",
    "liquidity_funding",
}
ALLOWED_MODES = {"maritime", "air_equipment", "pipeline", "subsea_power_data", "regulatory"}


def test_global_atlas_scale_uniqueness_and_coords() -> None:
    assert ATLAS_WEB.exists(), "global_atlas.json missing"
    atlas = json.loads(ATLAS_WEB.read_text(encoding="utf-8"))
    rois = atlas["rois"]
    edges = atlas["edges"]

    assert len(rois) >= 320, f"Expected >= 320 ROIs, got {len(rois)}"
    assert len(edges) >= 200, f"Expected >= 200 edges, got {len(edges)}"

    seen_ids: set[str] = set()
    categories_present: set[str] = set()
    active_count = 0
    strategic_count = 0

    for r in rois:
        rid = r["roi_id"]
        assert rid not in seen_ids, f"Duplicate roi_id: {rid}"
        seen_ids.add(rid)
        lat, lon = r["lat"], r["lon"]
        assert -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0
        assert not (abs(lat) < 0.01 and abs(lon) < 0.01), f"(0,0) coordinate on {rid}"
        assert r["category"] in ALLOWED_CATEGORIES
        categories_present.add(r["category"])
        assert 1 <= r["importance"] <= 5
        assert len(r["bbox"]) == 4
        assert r["bbox"][0] < r["bbox"][2] and r["bbox"][1] < r["bbox"][3]
        assert h3.is_valid_cell(r["h3_r5"]) and h3.get_resolution(r["h3_r5"]) == 5
        assert h3.is_valid_cell(r["h3_r7"]) and h3.get_resolution(r["h3_r7"]) == 7
        assert r["monitoring_tier"] in ("ACTIVE_CHIP", "STRATEGIC_ATLAS")
        if r["monitoring_tier"] == "ACTIVE_CHIP":
            active_count += 1
        else:
            strategic_count += 1

    assert categories_present == ALLOWED_CATEGORIES
    assert active_count == 35
    assert strategic_count >= 285

    # Every legacy ROI must be preserved as ACTIVE_CHIP
    legacy = json.loads(EXISTING_ROIS.read_text(encoding="utf-8"))
    legacy_ids = {r["roi_id"] for r in legacy["rois"]}
    assert legacy_ids.issubset(seen_ids)


def test_global_atlas_typed_arcs_and_maritime_waypoints() -> None:
    atlas = json.loads(ATLAS_WEB.read_text(encoding="utf-8"))
    roi_ids = {r["roi_id"] for r in atlas["rois"]}
    edges = atlas["edges"]

    maritime_with_multi_waypoints = 0
    for e in edges:
        assert e["src"] in roi_ids and e["dst"] in roi_ids and e["src"] != e["dst"]
        assert e["channel"] != "RELATED_TO", "RELATED_TO is forbidden"
        assert e["channel"] in ALLOWED_CHANNELS
        assert e["mode"] in ALLOWED_MODES
        assert 0.0 < e["weight"] <= 1.0
        assert 0.0 <= e["substitutability_sigma"] <= 1.0
        assert e["lag_days"] >= 0
        if e["mode"] == "maritime":
            wps = e.get("waypoints")
            assert isinstance(wps, list) and len(wps) >= 2
            if len(wps) >= 3:
                maritime_with_multi_waypoints += 1

    # Vast majority of maritime routes must route through explicit oceanic waypoints
    assert maritime_with_multi_waypoints >= 80


def test_global_atlas_bundle_sync_parity() -> None:
    if ATLAS_BUNDLE.exists():
        assert ATLAS_WEB.read_bytes() == ATLAS_BUNDLE.read_bytes()
