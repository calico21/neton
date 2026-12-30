"""End-to-end Neton v7 Orbital World Model bundle builder.

Works both in GitHub Actions (zero local PC) and locally. Supports reusing
an already-fetched `starter_chips/` directory to avoid unnecessary re-downloads
during rapid builds/CI smoke tests, OR fetching fresh chips directly via STAC/CDSE.

Never prints credential values. Always swaps `manifest.json` LAST atomically.
"""

from __future__ import annotations

import argparse
import json
import os
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from pipeline.v7_orbital.contracts import (
    ChipManifestPayload,
    EvidenceCitation,
    FeedStatus,
    LayerItem,
    LiveLayerSnapshot,
    LiveLayersPayload,
    RoiDetectionsPayload,
    SensorHealthPayload,
    SensorHealthRecord,
)
from pipeline.v7_orbital.leontief_bridge import build_graph_causal_payload
from pipeline.v7_orbital.overpass_planner import build_passes_payload
from pipeline.v7_orbital.publish_bundle import publish_bundle, verify_bundle_local
from pipeline.v7_orbital.rois_h3 import build_rois_payload
from pipeline.v7_orbital.stac_chipper import fetch_starter_batch
from pipeline.v7_orbital.storage_adapter import LocalSnapshotAdapter, sha256_bytes
from pipeline.v7_orbital.surprise_model import SurprisePassRecord, build_surprise_payload
from pipeline.v7_orbital.tle_propagator import fetch_and_build_tles
from pipeline.v7_orbital.vision.runner import run_vision_pipeline
from scripts.v7_orbital.export_market_shadow import build_market_shadow_payload

USER_AGENT = "Neton-v7-Orbital-Pipeline/1.0 (+research-non-commercial)"


def _load_env_silently(env_path: Path = Path("/home/alexr/Neton/.env")) -> None:
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        val = v.strip().strip('"').strip("'")
        if val:
            os.environ.setdefault(k.strip(), val)


def _fetch_live_layers(now_iso: str) -> LiveLayersPayload:
    layers: dict[str, LiveLayerSnapshot] = {}
    with httpx.Client(
        timeout=httpx.Timeout(10.0, connect=5.0),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    ) as client:
        # 1. IMF PortWatch chokepoints
        try:
            r = client.get(
                "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/"
                "Daily_Chokepoints_Data/FeatureServer/0/query",
                params={
                    "where": "1=1",
                    "outFields": "portid,portname,date,n_total,n_tanker,n_container",
                    "orderByFields": "date DESC",
                    "resultRecordCount": 40,
                    "f": "json",
                },
            )
            body = r.json() if r.status_code == 200 else {}
            pw_err = body.get("error") if isinstance(body.get("error"), dict) else None
            pw_err_code = pw_err.get("code") if pw_err else None
            feats = body.get("features", []) if not pw_err else []
            coords = {
                "hormuz": (26.566, 56.25),
                "suez": (30.33, 32.35),
                "bab": (12.583, 43.333),
                "malacca": (1.22, 103.85),
                "panama": (9.12, -79.92),
                "bosporus": (41.12, 29.06),
                "gibraltar": (35.98, -5.5),
                "taiwan": (22.61, 120.23),
                "cape": (-34.35, 18.47),
                "danish": (55.7, 12.6),
            }
            items: list[LayerItem] = []
            seen: set[str] = set()
            for f in feats:
                a = f.get("attributes") or {}
                pname = str(a.get("portname") or a.get("portid") or "")
                key = next((k for k in coords if k in pname.lower()), None)
                if not key or key in seen:
                    continue
                seen.add(key)
                lat, lon = coords[key]
                n_total = int(a.get("n_total") or 0)
                dt_raw = a.get("date")
                if isinstance(dt_raw, (int, float)):
                    ts_iso = datetime.fromtimestamp(float(dt_raw) / 1000.0, tz=UTC).isoformat()
                elif isinstance(dt_raw, str) and len(dt_raw) >= 10:
                    ts_iso = f"{dt_raw[:10]}T00:00:00+00:00"
                else:
                    ts_iso = now_iso
                items.append(
                    LayerItem(
                        item_id=f"pw_{key}",
                        lat=lat,
                        lon=lon,
                        label=f"{pname}: {n_total} transits/d",
                        severity=min(1.0, n_total / 200.0),
                        timestamp_utc=ts_iso,
                        meta={
                            "n_total": n_total,
                            "n_tanker": int(a.get("n_tanker") or 0),
                            "n_container": int(a.get("n_container") or 0),
                        },
                    )
                )
            pw_status_label: FeedStatus = (
                "OK"
                if items
                else ("RATE_LIMITED" if pw_err_code == 429 else "DEGRADED")
            )
            pw_note = (
                "Live ArcGIS FeatureServer snapshot"
                if items
                else (
                    f"ArcGIS error {pw_err_code}: {pw_err.get('message')}"
                    if pw_err
                    else f"No matching chokepoints (http={r.status_code}, feats={len(feats)})"
                )
            )
            layers["portwatch"] = LiveLayerSnapshot(
                layer_id="portwatch",
                label="IMF PortWatch Chokepoints",
                status=pw_status_label,
                fetched_at_utc=now_iso,
                age_s=0.0,
                cadence_hint="Daily (Tuesday-lagged)",
                item_count=len(items),
                source_url="https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/Daily_Chokepoints_Data",
                note=pw_note,
                items=items,
            )
        except Exception as exc:
            layers["portwatch"] = LiveLayerSnapshot(
                layer_id="portwatch",
                label="IMF PortWatch Chokepoints",
                status="DEGRADED",
                fetched_at_utc=now_iso,
                age_s=0.0,
                cadence_hint="Daily (Tuesday-lagged)",
                item_count=0,
                source_url="https://services9.arcgis.com",
                note=f"Fetch error: {type(exc).__name__}",
            )

        # 2. ADS-B aircraft near Hormuz
        try:
            r = client.get("https://api.adsb.lol/v2/lat/26.566/lon/56.25/dist/250")
            ac = r.json().get("ac", [])[:80] if r.status_code == 200 else []
            items = []
            for a in ac:
                if not (
                    isinstance(a.get("lat"), (int, float))
                    and isinstance(a.get("lon"), (int, float))
                ):
                    continue
                items.append(
                    LayerItem(
                        item_id=f"adsb_{a.get('hex', len(items))}",
                        lat=float(a["lat"]),
                        lon=float(a["lon"]),
                        label=str(a.get("flight") or a.get("hex") or "AC").strip(),
                        severity=0.25,
                        timestamp_utc=now_iso,
                        meta={
                            "alt_baro": float(a["alt_baro"])
                            if isinstance(a.get("alt_baro"), (int, float))
                            else None,
                            "gs_kt": float(a["gs"])
                            if isinstance(a.get("gs"), (int, float))
                            else None,
                        },
                    )
                )
            layers["adsb"] = LiveLayerSnapshot(
                layer_id="adsb",
                label="ADS-B Aircraft (Hormuz Sector)",
                status="OK" if r.status_code == 200 else "DEGRADED",
                fetched_at_utc=now_iso,
                age_s=0.0,
                cadence_hint="Minutes",
                item_count=len(items),
                source_url="https://api.adsb.lol",
                note="Community ADS-B live feed",
                items=items,
            )
        except Exception as exc:
            layers["adsb"] = LiveLayerSnapshot(
                layer_id="adsb",
                label="ADS-B Aircraft (Hormuz Sector)",
                status="DEGRADED",
                fetched_at_utc=now_iso,
                age_s=0.0,
                cadence_hint="Minutes",
                item_count=0,
                source_url="https://api.adsb.lol",
                note=f"Fetch error: {type(exc).__name__}",
            )

        # 3. NGA ASAM Esri Mirror
        try:
            r = client.get(
                "https://services.arcgis.com/LBbVDC0hKPAnLRpO/arcgis/rest/services/"
                "ASAM_events/FeatureServer/0/query",
                params={
                    "where": "1=1",
                    "resultRecordCount": 40,
                    "orderByFields": "dateofocc DESC",
                    "f": "json",
                },
            )
            body = r.json() if r.status_code == 200 else {}
            err_msg = (
                body.get("error", {}).get("message")
                if isinstance(body.get("error"), dict)
                else None
            )
            feats = body.get("features", []) if not err_msg else []
            items = []
            for f in feats:
                g = f.get("geometry") or {}
                a = f.get("attributes") or {}
                if not (
                    isinstance(g.get("y"), (int, float))
                    and isinstance(g.get("x"), (int, float))
                ):
                    continue
                dt_ms = a.get("dateofocc")
                ts_iso = (
                    datetime.fromtimestamp(float(dt_ms) / 1000.0, tz=UTC).isoformat()
                    if isinstance(dt_ms, (int, float))
                    else now_iso
                )
                items.append(
                    LayerItem(
                        item_id=f"asam_{a.get('reference') or a.get('OBJECTID') or len(items)}",
                        lat=float(g["y"]),
                        lon=float(g["x"]),
                        label=str(a.get("subreg") or a.get("hostility") or "Maritime Incident"),
                        severity=0.75,
                        timestamp_utc=ts_iso,
                        meta={
                            "victim": str(a["victim"]) if a.get("victim") else None,
                            "aggressor": str(a["aggressor"]) if a.get("aggressor") else None,
                        },
                    )
                )
            layers["asam"] = LiveLayerSnapshot(
                layer_id="asam",
                label="NGA ASAM Maritime Alerts (Esri Mirror)",
                status="OK" if items else "DEGRADED",
                fetched_at_utc=now_iso,
                age_s=0.0,
                cadence_hint="Hours-days",
                item_count=len(items),
                source_url="https://services.arcgis.com/LBbVDC0hKPAnLRpO",
                note="msi.nga.mil excluded by policy; Esri mirror used",
                items=items,
            )
        except Exception as exc:
            layers["asam"] = LiveLayerSnapshot(
                layer_id="asam",
                label="NGA ASAM Maritime Alerts (Esri Mirror)",
                status="DEGRADED",
                fetched_at_utc=now_iso,
                age_s=0.0,
                cadence_hint="Hours-days",
                item_count=0,
                source_url="https://services.arcgis.com",
                note=f"Fetch error: {type(exc).__name__}",
            )

        # 4. NASA FIRMS VIIRS (server-only env key, NEVER logged!)
        firms_key = os.environ.get("FIRMS_MAP_KEY", "").strip()
        if not firms_key:
            layers["firms"] = LiveLayerSnapshot(
                layer_id="firms",
                label="NASA FIRMS VIIRS Thermal Hotspots",
                status="AUTH_REQUIRED",
                fetched_at_utc=now_iso,
                age_s=0.0,
                cadence_hint="Sub-daily (375m VIIRS)",
                item_count=0,
                source_url="https://firms.modaps.eosdis.nasa.gov",
                note="FIRMS_MAP_KEY not configured",
            )
        else:
            try:
                had_ok_response = False
                used_source: str | None = None
                ok_empty_sources: list[str] = []
                last_error: str | None = None
                lines: list[str] = []
                for src in ("VIIRS_NOAA20_NRT", "VIIRS_NOAA21_NRT"):
                    firms_url = (
                        f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/"
                        f"{firms_key}/{src}/44,12,62,36/2"
                    )
                    try:
                        resp = client.get(firms_url)
                    except Exception as req_exc:
                        last_error = f"{src} error: {type(req_exc).__name__}"
                        continue
                    if resp.status_code != 200:
                        last_error = f"{src} HTTP {resp.status_code}"
                        continue
                    had_ok_response = True
                    candidate_lines = [ln for ln in resp.text.splitlines() if ln.strip()]
                    if len(candidate_lines) >= 2:
                        lines = candidate_lines
                        used_source = src
                        break
                    ok_empty_sources.append(src)
                items = []
                if used_source is not None and len(lines) >= 2:
                    hdr = lines[0].split(",")
                    li = hdr.index("latitude")
                    lo = hdr.index("longitude")
                    fi = hdr.index("frp") if "frp" in hdr else -1
                    ai = hdr.index("acq_date") if "acq_date" in hdr else -1
                    for idx, row in enumerate(lines[1:151]):
                        cols = row.split(",")
                        lat = float(cols[li])
                        lon = float(cols[lo])
                        frp = float(cols[fi]) if fi >= 0 and cols[fi] else 0.0
                        ts = f"{cols[ai]}T00:00:00Z" if ai >= 0 and cols[ai] else now_iso
                        items.append(
                            LayerItem(
                                item_id=f"firms_{idx}",
                                lat=lat,
                                lon=lon,
                                label=f"VIIRS FRP {frp:.1f} MW",
                                severity=min(1.0, frp / 50.0),
                                timestamp_utc=ts,
                                meta={"frp_mw": frp, "source": used_source},
                            )
                        )
                if used_source is not None:
                    note = f"Persian Gulf / Red Sea 2-day {used_source} (key kept server-side)"
                elif ok_empty_sources:
                    used_source = ok_empty_sources[0]
                    note_parts = [f"0 rows on {'/'.join(ok_empty_sources)}"]
                    if last_error:
                        note_parts.append(last_error)
                    note = f"Persian Gulf / Red Sea 2-day ({'; '.join(note_parts)})"
                else:
                    note = f"Persian Gulf / Red Sea 2-day failed ({last_error or 'unknown'})"
                layers["firms"] = LiveLayerSnapshot(
                    layer_id="firms",
                    label="NASA FIRMS VIIRS Thermal Hotspots",
                    status="OK" if had_ok_response else "DEGRADED",
                    fetched_at_utc=now_iso,
                    age_s=0.0,
                    cadence_hint="Sub-daily (375m VIIRS)",
                    item_count=len(items),
                    source_url="https://firms.modaps.eosdis.nasa.gov",
                    note=note,
                    items=items,
                )
            except Exception as exc:
                layers["firms"] = LiveLayerSnapshot(
                    layer_id="firms",
                    label="NASA FIRMS VIIRS Thermal Hotspots",
                    status="DEGRADED",
                    fetched_at_utc=now_iso,
                    age_s=0.0,
                    cadence_hint="Sub-daily (375m VIIRS)",
                    item_count=0,
                    source_url="https://firms.modaps.eosdis.nasa.gov",
                    note=f"Fetch error: {type(exc).__name__}",
                )

        # 5. Digitraffic AIS (real Baltic vessels)
        try:
            r = client.get("https://meri.digitraffic.fi/api/ais/v1/locations")
            feats = r.json().get("features", []) if r.status_code == 200 else []
            items = []
            for f in feats[:100]:
                coords_pt = (f.get("geometry") or {}).get("coordinates") or []
                props = f.get("properties") or {}
                if len(coords_pt) < 2:
                    continue
                lon_v, lat_v = float(coords_pt[0]), float(coords_pt[1])
                mmsi = props.get("mmsi", len(items))
                sog = props.get("sog")
                items.append(
                    LayerItem(
                        item_id=f"ais_{mmsi}",
                        lat=lat_v,
                        lon=lon_v,
                        label=f"MMSI {mmsi} ({sog} kn)",
                        severity=0.2,
                        timestamp_utc=now_iso,
                        meta={
                            "mmsi": int(mmsi) if isinstance(mmsi, int) else None,
                            "sog": float(sog) if isinstance(sog, (int, float)) else None,
                            "cog": float(props["cog"])
                            if isinstance(props.get("cog"), (int, float))
                            else None,
                        },
                    )
                )
            layers["ais"] = LiveLayerSnapshot(
                layer_id="ais",
                label="Digitraffic AIS Vessels (Baltic)",
                status="OK" if items else "DEGRADED",
                fetched_at_utc=now_iso,
                age_s=0.0,
                cadence_hint="Minutes",
                item_count=len(items),
                source_url="https://meri.digitraffic.fi/api/ais/v1/locations",
                note=f"{len(feats)} live vessels upstream (capped to 100 for bundle)",
                items=items,
            )
        except Exception as exc:
            layers["ais"] = LiveLayerSnapshot(
                layer_id="ais",
                label="Digitraffic AIS Vessels (Baltic)",
                status="DEGRADED",
                fetched_at_utc=now_iso,
                age_s=0.0,
                cadence_hint="Minutes",
                item_count=0,
                source_url="https://meri.digitraffic.fi",
                note=f"Fetch error: {type(exc).__name__}",
            )

    return LiveLayersPayload(generated_at_utc=now_iso, layers=layers)


def _load_existing_starter(
    starter_dir: Path,
) -> tuple[ChipManifestPayload, dict[str, RoiDetectionsPayload], dict[str, bytes]]:
    manifest = ChipManifestPayload.model_validate_json(
        (starter_dir / "chip_manifest.json").read_text(encoding="utf-8")
    )
    detections: dict[str, RoiDetectionsPayload] = {}
    for det_file in sorted(starter_dir.glob("detections_*.json")):
        det = RoiDetectionsPayload.model_validate_json(det_file.read_text(encoding="utf-8"))
        detections[det.roi_id] = det
    binary_overlays: dict[str, bytes] = {}
    for webp_file in sorted(starter_dir.rglob("*.webp")):
        rel = webp_file.relative_to(starter_dir).as_posix()
        binary_overlays[rel] = webp_file.read_bytes()
    return manifest, detections, binary_overlays


def _build_surprise_records(
    chip_manifest: ChipManifestPayload,
    detections: dict[str, RoiDetectionsPayload],
    live_layers: LiveLayersPayload,
) -> list[SurprisePassRecord]:
    """Build real bitemporal SurprisePassRecord entries from actual fetched chips."""
    records: list[SurprisePassRecord] = []
    pw_items = live_layers.layers.get("portwatch")
    pw_by_key = {it.item_id: it for it in (pw_items.items if pw_items else [])}

    for roi_id, pairs in sorted(chip_manifest.pairs_by_roi.items()):
        det = detections.get(roi_id)
        if not pairs or det is None:
            continue
        primary = pairs[0]
        latest = primary.latest_chip
        prev = primary.previous_chip
        # Strictly T_k <= observed_published_at_utc: prediction is issued at previous pass publish
        pred_at = min(prev.published_at_utc, latest.published_at_utc)
        if pred_at == latest.published_at_utc:
            dt_prev = datetime.fromisoformat(latest.published_at_utc.replace("Z", "+00:00"))
            pred_at = (dt_prev - timedelta(days=5)).isoformat()

        obs_channels: dict[str, float] = {}
        for feat in det.physical_features:
            if feat.confidence == "OCCLUDED":
                continue
            val = float(feat.z_score) if feat.z_score is not None else float(feat.value)
            obs_channels[feat.observable_channel] = round(val, 4)

        if not obs_channels:
            obs_channels["optical_cloud_fraction"] = round(float(latest.cloud_fraction or 0.0), 4)

        evidence: list[EvidenceCitation] = []
        # Cite the real EO chip itself
        evidence.append(
            EvidenceCitation(
                evidence_id=f"ev_chip_{latest.chip_id}",
                source=latest.stac_collection,
                title=f"{latest.platform} observation {latest.item_id}",
                verbatim_quote=(
                    f"Real clipped chip acquired {latest.acquired_at_utc[:10]} "
                    f"(cloud_fraction={latest.cloud_fraction}, "
                    f"optical_occluded={latest.optical_occluded}, orbit={latest.relative_orbit})."
                ),
                published_at_utc=latest.published_at_utc,
                valid_at_utc=latest.acquired_at_utc,
                artifact_sha256=latest.sha256,
                locator=f"chip:{latest.chip_id}",
                url=latest.source_url,
                cluster_id=f"eo_{roi_id}",
                direction="CORROBORATES" if not latest.optical_occluded else "NEUTRAL",
            )
        )
        # Cite matching PortWatch live context if available for chokepoint
        pw_match = next(
            (v for k, v in pw_by_key.items() if k.replace("pw_", "") in roi_id),
            None,
        )
        if pw_match is not None:
            pw_quote = (
                f"IMF PortWatch reported {pw_match.label} "
                f"as of {pw_match.timestamp_utc[:10]}."
            )
            evidence.append(
                EvidenceCitation(
                    evidence_id=f"ev_pw_{roi_id}",
                    source="imf_portwatch_arcgis",
                    title=f"PortWatch chokepoint transit count — {roi_id}",
                    verbatim_quote=pw_quote,
                    published_at_utc=pw_match.timestamp_utc,
                    valid_at_utc=pw_match.timestamp_utc,
                    artifact_sha256=sha256_bytes(pw_quote.encode("utf-8")),
                    locator=f"layer:portwatch:{pw_match.item_id}",
                    url=pw_items.source_url if pw_items else None,
                    cluster_id=f"pw_{roi_id}",
                    direction="CONTRADICTS" if latest.optical_occluded else "CORROBORATES",
                )
            )
        # Cite SAR fallback evidence when S1 matched pair exists
        if len(pairs) > 1:
            sar_latest = pairs[1].latest_chip
            evidence.append(
                EvidenceCitation(
                    evidence_id=f"ev_sar_{sar_latest.chip_id}",
                    source=sar_latest.stac_collection,
                    title=(
                        f"Matched Sentinel-1 SAR fallback "
                        f"({sar_latest.pass_direction} orb {sar_latest.relative_orbit})"
                    ),
                    verbatim_quote=(
                        f"Matched SAR geometry orbit={sar_latest.relative_orbit} "
                        f"direction={sar_latest.pass_direction} "
                        f"acquired {sar_latest.acquired_at_utc[:10]}."
                    ),
                    published_at_utc=sar_latest.published_at_utc,
                    valid_at_utc=sar_latest.acquired_at_utc,
                    artifact_sha256=sar_latest.sha256,
                    locator=f"chip:{sar_latest.chip_id}",
                    url=sar_latest.source_url,
                    cluster_id=f"sar_{roi_id}",
                    direction="CORROBORATES",
                )
            )

        records.append(
            SurprisePassRecord(
                event_id=f"surp_{roi_id}_{latest.acquired_at_utc[:10]}",
                roi_id=roi_id,
                chip_id=latest.chip_id,
                acquired_at_utc=latest.acquired_at_utc,
                predicted_at_utc=pred_at,
                observed_published_at_utc=latest.published_at_utc,
                observed_channels=obs_channels,
                evidence=evidence,
                source_sha256=latest.sha256,
                locator=f"pairs_by_roi.{roi_id}[0]",
            )
        )
    return records


def _build_sensor_health(
    now_iso: str,
    tles_status: FeedStatus,
    weather_status: FeedStatus,
    chip_manifest: ChipManifestPayload,
    live_layers: LiveLayersPayload,
    surprise_grounding_rej: float,
    probe_path: Path = Path("data/v7_orbital/feed_probe_report.json"),
) -> SensorHealthPayload:
    probe_by_feed: dict[str, dict[str, Any]] = {}
    if probe_path.exists():
        pdata = json.loads(probe_path.read_text(encoding="utf-8"))
        for f in pdata.get("feeds", []):
            probe_by_feed[str(f.get("feed"))] = f

    def _entry(
        feed_id: str,
        category: str,
        status: FeedStatus,
        cadence_note: str,
        detail: str = "",
        cloud_fb: int = 0,
        rej: float | None = None,
    ) -> SensorHealthRecord:
        pr = probe_by_feed.get(feed_id, {})
        return SensorHealthRecord(
            feed_id=feed_id,
            category=category,
            status=status,
            last_t_k_utc=now_iso if status == "OK" else None,
            age_hours=0.0 if status == "OK" else None,
            http_status=pr.get("http_status"),
            latency_ms=pr.get("latency_ms"),
            cloud_fallback_count=cloud_fb,
            grounding_rejection_rate=rej,
            cadence_note=cadence_note,
            detail=detail,
        )

    sensors = [
        _entry(
            "celestrak_resource_gp",
            "orbital_tle",
            tles_status,
            "6-12 h",
            "Active EO S1/S2/S5P/Landsat",
        ),
        _entry(
            "celestrak_weather_gp",
            "orbital_tle",
            tles_status,
            "6-12 h",
            "JPSS VIIRS NOAA-20/21",
        ),
        _entry(
            "earth_search_s2_sample",
            "eo_stac",
            chip_manifest.status,
            "5-day revisit",
            f"{chip_manifest.total_chips} real chips ({chip_manifest.total_bytes / 1e6:.2f} MB)",
            cloud_fb=chip_manifest.optical_occluded_count,
        ),
        _entry(
            "cdse_oauth_token",
            "eo_stac",
            (
                "OK"
                if probe_by_feed.get("cdse_oauth_token", {}).get("status") == "OK"
                else "AUTH_REQUIRED"
            ),
            "6-12 day SAR",
            "Matched relative_orbit & pass_direction",
        ),
        _entry(
            "open_meteo_cloud",
            "weather",
            weather_status,
            "Hourly / 6 h",
            "Overpass cloud planner",
        ),
    ]
    for lid, snap in sorted(live_layers.layers.items()):
        sensors.append(
            _entry(
                lid,
                "live_layer",
                snap.status,
                snap.cadence_hint,
                f"{snap.item_count} items — {snap.note}",
            )
        )
    sensors.append(
        _entry(
            "hypothesis_dossier_engine",
            "reasoning",
            "OK",
            "On new chip",
            "Deterministic template (cloud-safe; optional local GPU batch)",
            rej=surprise_grounding_rej,
        )
    )
    for ex in ("eia_v2", "gie_agsi_plus", "gfw_sar_v3", "msi_nga_mil"):
        sensors.append(
            SensorHealthRecord(
                feed_id=ex,
                category="excluded",
                status="EXCLUDED_POLICY",
                cadence_note="Blocked",
                detail="Excluded by policy (use Esri ASAM mirror instead of msi.nga.mil)",
            )
        )
    return SensorHealthPayload(generated_at_utc=now_iso, sensors=sensors)


def run_once(
    output_dir: Path,
    *,
    use_starter_dir: Path | None = None,
    skip_chips: bool = False,
    skip_vision: bool = False,
    vision_rois: list[str] | None = None,
    enable_gpu_models: bool = False,
) -> dict[str, object]:
    t0 = time.monotonic()
    _load_env_silently()
    now = datetime.now(UTC)
    now_iso = now.isoformat()

    print("[v7-pipeline] 1/7 Building H3 ROI registry...")
    rois_payload = build_rois_payload()

    print("[v7-pipeline] 2/7 Fetching live CelesTrak TLEs & SGP4 tracks...")
    tles_payload = fetch_and_build_tles(
        now_utc=now,
        cache_path=Path("data/v7_orbital/cache/tles_latest.json"),
        bronze_dir=Path("data/v7_orbital/bronze"),
    )

    print("[v7-pipeline] 3/7 Planning next-72h overpasses + Open-Meteo cloud cover...")
    passes_payload = build_passes_payload(
        tles_payload,
        rois_payload.rois,
        now_utc=now,
        horizon_hours=72,
        fetch_weather=True,
    )

    print("[v7-pipeline] 4/7 Loading/fetching real satellite ROI chips...")
    binary_overlays: dict[str, bytes] = {}
    if use_starter_dir and (use_starter_dir / "chip_manifest.json").exists():
        chip_manifest, detections_map, binary_overlays = _load_existing_starter(use_starter_dir)
    elif skip_chips:
        chip_manifest = ChipManifestPayload(
            generated_at_utc=now_iso,
            total_chips=0,
            total_bytes=0,
            optical_occluded_count=0,
            status="NO_RECENT_PASS",
            pairs_by_roi={},
            chips_by_id={},
            warnings=["--skip-chips specified"],
        )
        detections_map = {}
    else:
        chip_dir = Path("data/v7_orbital/starter_chips")
        fetch_starter_batch(chip_dir, rois=rois_payload.rois)
        chip_manifest, detections_map, binary_overlays = _load_existing_starter(chip_dir)

    print("[v7-pipeline] 5/7 Fetching live multi-source context layers...")
    live_layers = _fetch_live_layers(now_iso)

    print("[v7-pipeline] 6/7 Computing orbital surprise, causal graph & market shadow...")
    surprise_records = _build_surprise_records(chip_manifest, detections_map, live_layers)
    surprise_payload = build_surprise_payload(surprise_records, generated_at_utc=now_iso)
    graph_payload = build_graph_causal_payload(rois=rois_payload.rois, tles=tles_payload)
    market_payload = build_market_shadow_payload()
    health_payload = _build_sensor_health(
        now_iso,
        tles_payload.status,
        passes_payload.weather_status,
        chip_manifest,
        live_layers,
        surprise_payload.grounding_rejection_rate,
    )

    print(f"[v7-pipeline] 7/7 Publishing atomic bundle to {output_dir}...")
    artifacts: dict[str, Any] = {
        "rois.json": rois_payload,
        "tles.json": tles_payload,
        "passes.json": passes_payload,
        "chip_manifest.json": chip_manifest,
        "surprise_events.json": surprise_payload,
        "graph_causal.json": graph_payload,
        "live_layers.json": live_layers,
        "sensor_health.json": health_payload,
        "market_shadow.json": market_payload,
    }
    vision_summary_obj = None
    if not skip_vision:
        default_pilots = [
            "roi_suez",
            "roi_rotterdam_approach",
            "roi_ras_tanura",
            "roi_sabine_pass",
            "roi_escondida_mine",
            "roi_cushing_tanks",
            "roi_tsmc_arizona",
        ]
        target_ids = set(vision_rois) if vision_rois else set(default_pilots)
        target_rois = [r for r in rois_payload.rois if r.roi_id in target_ids]
        if target_rois:
            print(f"[v7-pipeline] Running prior-guided vision on {len(target_rois)} ROIs...")
            masks_gj, dets_gj, vision_summary_obj, _ = run_vision_pipeline(
                target_rois,
                live_layers=live_layers,
                tv_utc=now_iso,
                tk_utc=now_iso,
                enable_gpu_models=enable_gpu_models,
            )
            artifacts["asset_masks.geojson"] = json.dumps(masks_gj)
            artifacts["vision_detections.geojson"] = json.dumps(dets_gj)
            artifacts["vision_summary.json"] = vision_summary_obj

    for roi_id, det in detections_map.items():
        artifacts[f"detections/{roi_id}.json"] = det
    for rel_path, blob in binary_overlays.items():
        artifacts[rel_path] = blob

    adapter = LocalSnapshotAdapter(root_dir=output_dir)
    manifest = publish_bundle(
        adapter,
        artifacts,
        generated_at_utc=now_iso,
        freshness_summary={
            "tles": tles_payload.fetched_at_utc,
            "passes": passes_payload.generated_at_utc,
            "chips": chip_manifest.generated_at_utc,
            "live_layers": live_layers.generated_at_utc,
            "market_shadow": market_payload.generated_at_utc,
            **({"vision": vision_summary_obj.generated_at_utc} if vision_summary_obj else {}),
        },
        counts={
            "rois": rois_payload.count_total,
            "satellites": len(tles_payload.satellites),
            "passes": len(passes_payload.passes),
            "chips": chip_manifest.total_chips,
            "optical_occluded": chip_manifest.optical_occluded_count,
            "surprise_events": len(surprise_payload.events),
            "graph_nodes": graph_payload.n_nodes,
            "graph_edges": graph_payload.n_edges,
            "overlays_webp": len(binary_overlays),
            **({"vision_detections": vision_summary_obj.detections_count} if vision_summary_obj else {}),
        },
    )
    check = verify_bundle_local(output_dir)
    elapsed = round(time.monotonic() - t0, 2)
    summary = {
        "bundle_id": manifest.bundle_id,
        "elapsed_s": elapsed,
        "verified": check["ok"],
        "counts": manifest.counts,
        "tles_status": tles_payload.status,
        "weather_status": passes_payload.weather_status,
        "chip_status": chip_manifest.status,
    }
    print(json.dumps(summary, indent=2))
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Build Neton v7 orbital bundle atomically.")
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("web_v7/public/data_snapshot"),
    )
    parser.add_argument("--use-starter-dir", type=Path, default=None)
    parser.add_argument("--skip-chips", action="store_true")
    parser.add_argument("--skip-vision", action="store_true")
    parser.add_argument(
        "--vision-rois",
        type=str,
        default="",
        help="Comma-separated ROI IDs for prior-guided vision (default: 7 pilot ROIs)",
    )
    parser.add_argument("--enable-gpu-models", action="store_true")
    args = parser.parse_args()
    v_rois = [x.strip() for x in args.vision_rois.split(",") if x.strip()] or None
    run_once(
        args.output_dir,
        use_starter_dir=args.use_starter_dir,
        skip_chips=args.skip_chips,
        skip_vision=args.skip_vision,
        vision_rois=v_rois,
        enable_gpu_models=args.enable_gpu_models,
    )


if __name__ == "__main__":
    main()
