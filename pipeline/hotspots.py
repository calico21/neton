"""Global dynamic hotspot discovery across the entire planet (Phase 6).

Unifies the 8 fixed strategic theaters with dynamically promoted H3 r3 anomaly clusters
from global GDELT 2.0 kinetic events, GDACS/EONET/USGS hazards, GPSJam (n_obs >= 10),
adsb.lol /v2/mil tracks, and active fusion_alerts — ensuring nothing outside fixed AOIs
is missed.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any

import h3
import psycopg

from lake.silver import SilverStore
from pipeline.iw.live_runner import GLOBAL_THEATERS, TheaterDef

LEVEL_RANK = {
    "L0_NORMAL": 0,
    "L1_WATCH": 1,
    "L2_ELEVATED": 2,
    "L3_HIGH": 3,
    "L4_UNCORROBORATED": 4,
    "L4_CONFIRMED": 5,
}


_SEV_MAP = {"low": 25.0, "medium": 50.0, "moderate": 50.0, "high": 75.0, "critical": 95.0}


def _safe_sev(val: Any) -> float:
    if val is None:
        return 0.0
    if isinstance(val, (int, float)):
        return float(val)
    s = str(val).strip().lower()
    if s in _SEV_MAP:
        return _SEV_MAP[s]
    try:
        return float(s)
    except ValueError:
        return 0.0


def _in_any_theater(lat: float, lon: float, theaters: tuple[TheaterDef, ...]) -> bool:
    for th in theaters:
        min_lon, min_lat, max_lon, max_lat = th.bbox
        if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon:
            return True
    return False


def _score_to_level(score: float, domains: set[str], alert_count: int) -> str:
    n_dom = len(domains)
    if n_dom >= 3 and score >= 5.0:
        return "L3_HIGH"
    if (n_dom >= 2 and score >= 2.8) or alert_count >= 2:
        return "L2_ELEVATED"
    if score >= 1.2 or n_dom >= 1:
        return "L1_WATCH"
    return "L0_NORMAL"


def _cell_r3_info(lat: float, lon: float) -> tuple[int, int, str]:
    c4 = h3.latlng_to_cell(lat, lon, 4)
    c3 = h3.cell_to_parent(c4, 3)
    return int(h3.str_to_int(c4)), int(h3.str_to_int(c3)), c3


def _cell_bbox(c3_hex: str) -> list[float]:
    boundary = h3.cell_to_boundary(c3_hex)
    lats = [float(p[0]) for p in boundary]
    lons = [float(p[1]) for p in boundary]
    return [round(min(lons), 4), round(min(lats), 4), round(max(lons), 4), round(max(lats), 4)]


def discover_dynamic_hotspots(
    *,
    events: list[dict[str, Any]],
    gpsjam_rows: list[dict[str, Any]],
    mil_rows: list[dict[str, Any]],
    alerts: list[dict[str, Any]],
    theaters: tuple[TheaterDef, ...] = GLOBAL_THEATERS,
    max_dynamic: int = 30,
) -> list[dict[str, Any]]:
    """Pure, deterministic planetary anomaly clustering outside the 8 fixed theaters."""
    clusters: dict[str, dict[str, Any]] = {}

    def _bucket(lat: float, lon: float) -> dict[str, Any]:
        c4_int, c3_int, c3_hex = _cell_r3_info(lat, lon)
        b = clusters.get(c3_hex)
        if b is None:
            clat, clon = h3.cell_to_latlng(c3_hex)
            b = {
                "h3_hex": c3_hex,
                "h3_r3": c3_int,
                "h3_r4": c4_int,
                "lat": round(float(clat), 4),
                "lon": round(float(clon), 4),
                "bbox": _cell_bbox(c3_hex),
                "domains": set(),
                "countries": Counter(),
                "labels": Counter(),
                "event_count": 0,
                "gpsjam_cells": 0,
                "gpsjam_max": 0.0,
                "mil_aircraft_count": 0,
                "alert_count": 0,
                "score": 0.0,
                "artifact_ids": set(),
                "samples": [],
            }
            clusters[c3_hex] = b
        return b

    # 1. Global events (GDELT kinetic, GDACS, EONET, USGS/IGN)
    for ev in events:
        lat = ev.get("lat")
        lon = ev.get("lon")
        if lat is None or lon is None:
            continue
        flat, flon = float(lat), float(lon)
        if _in_any_theater(flat, flon, theaters):
            continue
        src = str(ev.get("source_id") or "")
        etype = str(ev.get("event_type") or "")
        sev = _safe_sev(ev.get("severity"))
        payload = ev.get("payload") or {}
        if src == "gdelt_events":
            qc = payload.get("quad_class")
            gs = abs(float(payload.get("goldstein_scale") or 0.0))
            if qc not in (3, 4) and gs < 5.0 and sev < 55:
                continue
            dom = "narrative"
            wt = 0.65 if qc == 4 else 0.35
            cc = str(payload.get("action_geo_country") or "").strip().upper()
            lbl = str(payload.get("action_geo_fullname") or "").strip()
        elif src in ("gdacs", "nasa_eonet", "usgs_eq", "ign_eq"):
            dom = "hazards"
            wt = 0.9 if sev >= 60 else 0.45
            cc = str(payload.get("country") or "").strip().upper()
            lbl = str(ev.get("summary") or "")[:64]
        else:
            continue
        b = _bucket(flat, flon)
        b["domains"].add(dom)
        b["event_count"] += 1
        b["score"] += wt
        if cc and len(cc) <= 3:
            b["countries"][cc] += 1
        if lbl:
            b["labels"][lbl] += 1
        aid = ev.get("artifact_id")
        if aid:
            b["artifact_ids"].add(str(aid).strip())
        if len(b["samples"]) < 4:
            b["samples"].append(
                {
                    "source_id": src,
                    "event_type": etype,
                    "summary": str(ev.get("summary") or "")[:140],
                    "severity": sev,
                }
            )

    # 2. Global GPSJam elevated H3 r4 cells (strictly n_obs >= 10)
    for gr in gpsjam_rows:
        good = int(gr.get("good_count") or 0)
        bad = int(gr.get("bad_count") or 0)
        if good + bad < 10:
            continue
        sc = float(gr.get("interference_score") or 0.0)
        if sc < 0.12:
            continue
        lat = gr.get("lat")
        lon = gr.get("lon")
        if lat is None or lon is None:
            continue
        flat, flon = float(lat), float(lon)
        if _in_any_theater(flat, flon, theaters):
            continue
        b = _bucket(flat, flon)
        b["domains"].add("ew_gnss")
        b["gpsjam_cells"] += 1
        b["gpsjam_max"] = max(b["gpsjam_max"], sc)
        b["score"] += min(1.5, sc * 2.0)
        aid = gr.get("artifact_id")
        if aid:
            b["artifact_ids"].add(str(aid).strip())

    # 3. Global adsb_lol /v2/mil aircraft clusters (require >= 2 aircraft to avoid solo ferry)
    mil_tmp: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for mr in mil_rows:
        lat = mr.get("lat")
        lon = mr.get("lon")
        if lat is None or lon is None:
            continue
        flat, flon = float(lat), float(lon)
        if _in_any_theater(flat, flon, theaters):
            continue
        _, _, c3_hex = _cell_r3_info(flat, flon)
        mil_tmp[c3_hex].append(mr)
    for _c3_hex, acs in mil_tmp.items():
        if len(acs) < 2:
            continue
        b = _bucket(float(acs[0]["lat"]), float(acs[0]["lon"]))
        b["domains"].add("mil_air")
        b["mil_aircraft_count"] = len(acs)
        b["score"] += min(2.0, len(acs) * 0.35)
        for ac in acs[:3]:
            aid = ac.get("artifact_id")
            if aid:
                b["artifact_ids"].add(str(aid).strip())

    # 4. Active fusion_alerts outside theaters
    for al in alerts:
        lat = al.get("lat")
        lon = al.get("lon")
        if lat is None or lon is None:
            continue
        flat, flon = float(lat), float(lon)
        if _in_any_theater(flat, flon, theaters):
            continue
        b = _bucket(flat, flon)
        b["domains"].add("alerts")
        b["alert_count"] += 1
        b["score"] += 1.4 if _safe_sev(al.get("severity")) >= 75 else 0.8

    promoted: list[dict[str, Any]] = []
    for c3_hex, b in clusters.items():
        score = round(float(b["score"]), 3)
        domains = set(b["domains"])
        level = _score_to_level(score, domains, int(b["alert_count"]))
        # Only promote meaningful dynamic hotspots (L1+ with score >= 1.2)
        if level == "L0_NORMAL" or score < 1.2:
            continue
        top_cc: str | None = b["countries"].most_common(1)[0][0] if b["countries"] else None
        raw_lbl = b["labels"].most_common(1)[0][0] if b["labels"] else ""
        if raw_lbl:
            name = raw_lbl
        elif top_cc:
            name = f"{top_cc} Anomaly Cluster ({c3_hex[:6]})"
        else:
            name = f"H3 {c3_hex[:7]} ({b['lat']:.1f}, {b['lon']:.1f})"
        promoted.append(
            {
                "hotspot_id": f"dyn:{c3_hex}",
                "kind": "dynamic",
                "name": name[:96],
                "country_iso2": top_cc,
                "h3_r3": b["h3_r3"],
                "h3_r4": b["h3_r4"],
                "lat": b["lat"],
                "lon": b["lon"],
                "bbox": b["bbox"],
                "level": level,
                "score": score,
                "signal_domains": sorted(domains),
                "event_count": b["event_count"],
                "gpsjam_cells": b["gpsjam_cells"],
                "mil_aircraft_count": b["mil_aircraft_count"],
                "alert_count": b["alert_count"],
                "warmup_baseline": True,
                "evidence": {
                    "gpsjam_max": round(b["gpsjam_max"], 3),
                    "samples": b["samples"],
                },
                "artifact_ids": sorted(b["artifact_ids"])[:20],
            }
        )

    promoted.sort(
        key=lambda x: (LEVEL_RANK.get(str(x["level"]), 0), float(x["score"])),
        reverse=True,
    )
    return promoted[:max_dynamic]


def compute_and_persist_hotspots(
    conn: psycopg.Connection[Any],
    silver: SilverStore,
    *,
    as_of_tk: datetime | None = None,
    persist: bool = True,
) -> list[dict[str, Any]]:
    """Query global bitemporal inputs, unify fixed theaters + dynamic hotspots, and persist."""
    tk = (as_of_tk or datetime.now(UTC)).astimezone(UTC)
    ev_cutoff = tk - timedelta(hours=72)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT source_id, event_type, severity, lat, lon, summary, payload, artifact_id
            FROM events
            WHERE ingested_at <= %s AND event_time >= %s AND event_time <= %s
              AND lat IS NOT NULL AND lon IS NOT NULL
            ORDER BY event_time DESC
            LIMIT 2500
            """,
            (tk, ev_cutoff, tk),
        )
        ev_cols = [d.name for d in cur.description or ()]
        ev_rows = [dict(zip(ev_cols, r, strict=False)) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT DISTINCT ON (alert_key) alert_type, severity, lat, lon, title, aoi_id
            FROM fusion_alerts
            WHERE ingested_at <= %s AND suppressed_reason IS NULL
            ORDER BY alert_key, ingested_at DESC
            """,
            (tk,),
        )
        al_cols = [d.name for d in cur.description or ()]
        al_rows = [dict(zip(al_cols, r, strict=False)) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT DISTINCT ON (theater_id)
                theater_id, level, p_calibrated, total_llr, warmup_baseline,
                active_families, top_evidence, baseline_days
            FROM iw_state
            WHERE t_k <= %s
            ORDER BY theater_id, t_k DESC
            """,
            (tk,),
        )
        iw_cols = [d.name for d in cur.description or ()]
        iw_map = {str(r[0]): dict(zip(iw_cols, r, strict=False)) for r in cur.fetchall()}

    gps_rows = silver.query_at(conn, dataset="gpsjam_h3", t_k=tk)
    mil_rows = [
        r
        for r in silver.query_at(conn, dataset="adsb_states", t_k=tk)
        if r.get("is_military") and str(r.get("source_id") or "") == "adsb_lol"
    ]

    dynamic = discover_dynamic_hotspots(
        events=ev_rows,
        gpsjam_rows=gps_rows,
        mil_rows=mil_rows,
        alerts=al_rows,
    )

    fixed: list[dict[str, Any]] = []
    for th in GLOBAL_THEATERS:
        iw = iw_map.get(th.theater_id)
        min_lon, min_lat, max_lon, max_lat = th.bbox
        ev_n = sum(
            1
            for e in ev_rows
            if min_lat <= float(e["lat"]) <= max_lat and min_lon <= float(e["lon"]) <= max_lon
        )
        gps_n = sum(
            1
            for g in gps_rows
            if g.get("lat") is not None
            and g.get("lon") is not None
            and (int(g.get("good_count") or 0) + int(g.get("bad_count") or 0)) >= 10
            and min_lat <= float(g["lat"]) <= max_lat
            and min_lon <= float(g["lon"]) <= max_lon
        )
        mil_n = sum(
            1
            for m in mil_rows
            if m.get("lat") is not None
            and m.get("lon") is not None
            and min_lat <= float(m["lat"]) <= max_lat
            and min_lon <= float(m["lon"]) <= max_lon
        )
        al_n = sum(
            1
            for a in al_rows
            if a.get("lat") is not None
            and a.get("lon") is not None
            and min_lat <= float(a["lat"]) <= max_lat
            and min_lon <= float(a["lon"]) <= max_lon
        )
        level = str(iw["level"]) if iw else "L0_NORMAL"
        llr = float(iw["total_llr"]) if iw else 0.0
        fams = list(iw["active_families"] or []) if iw else []
        c4_int, c3_int, _ = _cell_r3_info(th.center[0], th.center[1])
        score = round(
            max(0.0, llr)
            + min(2.0, ev_n * 0.05)
            + min(1.5, gps_n * 0.02)
            + min(1.5, mil_n * 0.1)
            + min(2.0, al_n * 0.5),
            3,
        )
        fixed.append(
            {
                "hotspot_id": f"theater:{th.theater_id}",
                "kind": "theater",
                "name": th.name,
                "country_iso2": th.countries[0] if th.countries else None,
                "h3_r3": c3_int,
                "h3_r4": c4_int,
                "lat": float(th.center[0]),
                "lon": float(th.center[1]),
                "bbox": list(th.bbox),
                "level": level,
                "score": score,
                "signal_domains": fams,
                "event_count": ev_n,
                "gpsjam_cells": gps_n,
                "mil_aircraft_count": mil_n,
                "alert_count": al_n,
                "warmup_baseline": bool(iw["warmup_baseline"]) if iw else True,
                "evidence": {
                    "theater_id": th.theater_id,
                    "p_calibrated": float(iw["p_calibrated"]) if iw else 0.001,
                    "total_llr": llr,
                    "top_evidence": (iw["top_evidence"] or []) if iw else [],
                    "baseline_days": (iw["baseline_days"] or {}) if iw else {},
                },
                "artifact_ids": [],
            }
        )

    unified = fixed + dynamic
    unified.sort(
        key=lambda x: (LEVEL_RANK.get(str(x["level"]), 0), float(x["score"])),
        reverse=True,
    )

    if persist and unified:
        with conn.transaction(), conn.cursor() as cur:
            for h in unified:
                cur.execute(
                    """
                    INSERT INTO hotspots (
                        hotspot_id, t_k, t_v, kind, name, country_iso2, h3_r3, h3_r4,
                        lat, lon, bbox, level, score, signal_domains, event_count,
                        gpsjam_cells, mil_aircraft_count, alert_count, warmup_baseline,
                        evidence, artifact_ids
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s::jsonb, %s
                    )
                    ON CONFLICT (hotspot_id, t_k) DO NOTHING
                    """,
                    (
                        h["hotspot_id"],
                        tk,
                        tk,
                        h["kind"],
                        h["name"],
                        h["country_iso2"],
                        h["h3_r3"],
                        h["h3_r4"],
                        h["lat"],
                        h["lon"],
                        h["bbox"],
                        h["level"],
                        h["score"],
                        h["signal_domains"],
                        h["event_count"],
                        h["gpsjam_cells"],
                        h["mil_aircraft_count"],
                        h["alert_count"],
                        h["warmup_baseline"],
                        json.dumps(h["evidence"]),
                        h["artifact_ids"],
                    ),
                )
    return unified
