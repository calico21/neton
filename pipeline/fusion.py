"""Deterministic, strictly bitemporal cross-domain fusion & anomaly detector.

Usage:
    .venv/bin/python -m pipeline.fusion --once
"""

from __future__ import annotations

import argparse
import itertools
import math
import os
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import h3
import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg.types.range import TimestamptzRange

from lake.silver import SilverStore

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(min(1.0, math.sqrt(a)))


def _insert_alert_tx(
    conn: psycopg.Connection[Any],
    *,
    alert_key: str,
    alert_type: str,
    severity: str,
    score: float,
    title: str,
    summary: str,
    aoi_id: str | None,
    lat: float | None,
    lon: float | None,
    valid_from: datetime,
    valid_to: datetime,
    evidence: dict[str, Any],
    suppressed_reason: str | None,
    ingested_at: datetime,
) -> bool:
    h3_r5 = None
    if lat is not None and lon is not None and -90 <= lat <= 90 and -180 <= lon <= 180:
        h3_r5 = int(h3.str_to_int(h3.latlng_to_cell(lat, lon, 5)))
    vf = valid_from.astimezone(UTC)
    vt = max(vf + timedelta(seconds=60), valid_to.astimezone(UTC))
    row = conn.execute(
        """
        INSERT INTO fusion_alerts (
            alert_key, alert_type, severity, score, title, summary,
            aoi_id, h3_r5, lat, lon, valid_range, evidence, suppressed_reason, ingested_at
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        ON CONFLICT (alert_key) DO NOTHING
        RETURNING id
        """,
        (
            alert_key,
            alert_type,
            severity,
            max(0.0, min(100.0, round(score, 1))),
            title[:260],
            summary[:1200],
            aoi_id,
            h3_r5,
            lat,
            lon,
            TimestamptzRange(vf, vt, "[)"),
            Jsonb(evidence),
            suppressed_reason,
            ingested_at.astimezone(UTC),
        ),
    ).fetchone()
    return row is not None


def _heading_change_deg(h1: float, h2: float) -> float:
    d = abs(h2 - h1) % 360.0
    return 360.0 - d if d > 180.0 else d


def run_fusion(
    conn: psycopg.Connection[Any],
    silver: SilverStore,
    *,
    as_of_tk: datetime | None = None,
    min_gpsjam_obs: int = 10,
    require_adsb_overlap: bool = False,
) -> dict[str, int]:
    """Run all 6 deterministic cross-domain fusion rules strictly at ingested_at <= as_of_tk."""
    tk = (as_of_tk or datetime.now(UTC)).astimezone(UTC)
    counts = {
        "emergency_squawk": 0,
        "tanker_racetrack_orbit": 0,
        "isr_awacs_loiter": 0,
        "ew_jamming_candidate": 0,
        "cable_exposure_alert": 0,
        "sanctioned_or_dark_vessel": 0,
        "energy_stress_signal": 0,
        "h3_convergence": 0,
    }

    adsb_rows = silver.query_at(conn, dataset="adsb_states", t_k=tk)
    opensky_rows = silver.query_at(conn, dataset="opensky_states", t_k=tk)
    gpsjam_rows = silver.query_at(conn, dataset="gpsjam_h3", t_k=tk)
    swpc_rows = silver.query_at(conn, dataset="space_weather", t_k=tk)
    dig_ais = silver.query_at(conn, dataset="digitraffic_ais", t_k=tk)
    ow_ais = silver.query_at(conn, dataset="ais_positions", t_k=tk)
    energy_rows = silver.query_at(conn, dataset="energy_grid", t_k=tk)
    weather_rows = silver.query_at(conn, dataset="weather_grid", t_k=tk)

    # Latest planetary Kp index known at T_k
    max_recent_kp = max(
        (float(r["kp_index"]) for r in swpc_rows[-16:] if r.get("kp_index") is not None),
        default=0.0,
    )

    # ---------------- Rule 1: Aviation Mission Detector ----------------
    by_icao: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for r in adsb_rows:
        if r.get("icao24"):
            by_icao[str(r["icao24"])].append(r)

    with conn.transaction():
        # Emergency squawks (adsb_states + opensky_states)
        for src_name, rows in (("adsb_states", adsb_rows), ("opensky_states", opensky_rows)):
            for r in rows:
                sq = str(r.get("squawk") or "").strip()
                if (
                    sq in ("7500", "7600", "7700")
                    and r.get("lat") is not None
                    and r.get("lon") is not None
                ):
                    ev_t = r["event_time"]
                    if isinstance(ev_t, datetime) and ev_t.tzinfo is None:
                        ev_t = ev_t.replace(tzinfo=UTC)
                    label = {
                        "7500": "Hijack",
                        "7600": "Radio Failure",
                        "7700": "General Emergency",
                    }[sq]
                    if _insert_alert_tx(
                        conn,
                        alert_key=f"squawk:{src_name}:{r.get('icao24')}:{sq}:{ev_t.strftime('%Y%m%d%H')}",
                        alert_type="emergency_squawk",
                        severity="critical" if sq in ("7500", "7700") else "high",
                        score=92.0 if sq == "7700" else 98.0,
                        title=f"Emergency squawk {sq} ({label}) — {r.get('callsign') or r.get('icao24')}",
                        summary=f"Aircraft {r.get('icao24')} ({r.get('aircraft_type') or 'unknown'}) squawked {sq}.",
                        aoi_id=None,
                        lat=float(r["lat"]),
                        lon=float(r["lon"]),
                        valid_from=ev_t,
                        valid_to=ev_t + timedelta(hours=1),
                        evidence={
                            "source": src_name,
                            "icao24": r.get("icao24"),
                            "squawk": sq,
                            "artifact_id": r.get("artifact_id"),
                        },
                        suppressed_reason=None,
                        ingested_at=tk,
                    ):
                        counts["emergency_squawk"] += 1

        # Orbit / racetrack detection when multiple samples exist
        for icao, pts in by_icao.items():
            if len(pts) < 4:
                continue
            pts_sorted = sorted(pts, key=lambda x: x["event_time"])
            total_turn = 0.0
            hdgs = [float(p["track_deg"]) for p in pts_sorted if p.get("track_deg") is not None]
            for a, b in itertools.pairwise(hdgs):
                total_turn += _heading_change_deg(a, b)
            ac_type = str(pts_sorted[-1].get("aircraft_type") or "").upper()
            is_tanker = ac_type in ("KC135", "K35R", "KC10", "KC46", "A332", "A333", "MRTT", "A400")
            if total_turn >= 260.0:
                atype = "tanker_racetrack_orbit" if is_tanker else "isr_awacs_loiter"
                last = pts_sorted[-1]
                ev_t = last["event_time"]
                if isinstance(ev_t, datetime) and ev_t.tzinfo is None:
                    ev_t = ev_t.replace(tzinfo=UTC)
                if _insert_alert_tx(
                    conn,
                    alert_key=f"orbit:{icao}:{ev_t.strftime('%Y%m%d%H')}",
                    alert_type=atype,
                    severity="medium",
                    score=70.0 if is_tanker else 64.0,
                    title=f"{'Tanker racetrack' if is_tanker else 'ISR/AWACS loiter'} — {last.get('callsign') or icao}",
                    summary=f"Cumulative heading turn {total_turn:.0f}° across {len(pts_sorted)} fixes.",
                    aoi_id=None,
                    lat=float(last["lat"]),
                    lon=float(last["lon"]),
                    valid_from=ev_t,
                    valid_to=ev_t + timedelta(hours=2),
                    evidence={
                        "icao24": icao,
                        "turn_deg": round(total_turn, 1),
                        "samples": len(pts_sorted),
                        "artifact_id": last.get("artifact_id"),
                    },
                    suppressed_reason=None,
                    ingested_at=tk,
                ):
                    counts[atype] += 1

        # ---------------- Rule 2: GNSS Jamming vs Space Weather ----------------
        low_nacp_mil = [
            r
            for r in adsb_rows
            if r.get("nac_p") is not None and int(r["nac_p"]) <= 4 and r.get("lat") is not None
        ]
        suppressed = "solar_geomagnetic_storm" if max_recent_kp >= 5.0 else None
        for g in sorted(
            gpsjam_rows, key=lambda x: float(x.get("interference_score") or 0), reverse=True
        ):
            score_raw = float(g.get("interference_score") or 0.0)
            n_obs = int(g.get("good_count") or 0) + int(g.get("bad_count") or 0)
            if score_raw < 0.15 or n_obs < min_gpsjam_obs:
                continue
            glat, glon = float(g["lat"]), float(g["lon"])
            nearby_low_nacp = [
                a
                for a in low_nacp_mil
                if _haversine_km(glat, glon, float(a["lat"]), float(a["lon"])) <= 250.0
            ]
            if require_adsb_overlap and not nearby_low_nacp:
                continue
            corroborated = len(nearby_low_nacp) > 0
            ev_t = g["event_time"]
            if isinstance(ev_t, datetime) and ev_t.tzinfo is None:
                ev_t = ev_t.replace(tzinfo=UTC)
            if suppressed:
                sev = "info"
                title = (
                    f"GPSJam elevated {score_raw * 100:.0f}% (n={n_obs}, H3 {g['h3_hex']}) "
                    "[SUPPRESSED: Kp>=5]"
                )
            elif corroborated:
                sev = "high"
                title = (
                    f"EW jamming candidate {score_raw * 100:.0f}% (n={n_obs}, "
                    f"+{len(nearby_low_nacp)} low-NACp)"
                )
            else:
                sev = "medium" if score_raw >= 0.40 else "info"
                title = f"GPSJam daily elevated {score_raw * 100:.0f}% (n={n_obs}, single-source)"
            if _insert_alert_tx(
                conn,
                alert_key=f"ew:v2:{g['h3_hex']}:{ev_t.strftime('%Y%m%d')}",
                alert_type="ew_jamming_candidate",
                severity=sev,
                score=min(95.0, score_raw * 100.0 + len(nearby_low_nacp) * 8.0),
                title=title,
                summary=(
                    f"GPSJam daily aggregate bad={g['bad_count']}/good={g['good_count']} "
                    f"(n={n_obs} >= {min_gpsjam_obs}), nearby low-NACp aircraft={len(nearby_low_nacp)}, "
                    f"max SWPC Kp={max_recent_kp:.2f}."
                ),
                aoi_id=None,
                lat=glat,
                lon=glon,
                valid_from=ev_t,
                valid_to=ev_t + timedelta(days=1),
                evidence={
                    "rule_version": "v2",
                    "gpsjam_hex": g["h3_hex"],
                    "score": score_raw,
                    "n_obs": n_obs,
                    "corroborated_by_adsb": corroborated,
                    "kp_index": max_recent_kp,
                    "low_nacp_aircraft": len(nearby_low_nacp),
                    "artifact_id": g.get("artifact_id"),
                },
                suppressed_reason=suppressed,
                ingested_at=tk,
            ):
                counts["ew_jamming_candidate"] += 1
            if counts["ew_jamming_candidate"] >= 20:
                break

        # ---------------- Rule 3: Subsea Cable Exposure ----------------
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT geom_id, name, geometry_json, artifact_id
                FROM infra_geometries
                WHERE layer_type = 'submarine_cable' AND ingested_at <= %s
                LIMIT 120
                """,
                (tk,),
            )
            cables = cur.fetchall()
        cable_pts: list[tuple[str, str, float, float, str]] = []
        for cb in cables:
            gj = cb["geometry_json"] or {}
            segs = (
                [gj.get("coordinates")]
                if gj.get("type") == "LineString"
                else (gj.get("coordinates") or [])
            )
            for seg in segs:
                if not isinstance(seg, list):
                    continue
                for pt in seg[:: max(1, len(seg) // 12)]:
                    if isinstance(pt, list) and len(pt) >= 2:
                        cable_pts.append(
                            (
                                str(cb["geom_id"]),
                                str(cb["name"] or cb["geom_id"]),
                                float(pt[1]),
                                float(pt[0]),
                                str(cb["artifact_id"]).strip(),
                            )
                        )

        all_ais = dig_ais + ow_ais
        slow_vessels = [
            v
            for v in all_ais
            if v.get("sog_kn") is not None and float(v["sog_kn"]) < 2.0 and v.get("lat") is not None
        ]
        seen_cable_pairs: set[str] = set()
        for v in slow_vessels[:250]:
            vlat, vlon = float(v["lat"]), float(v["lon"])
            for cid, cname, clat, clon, cart in cable_pts:
                if abs(vlat - clat) > 0.08 or abs(vlon - clon) > 0.08:
                    continue
                dist = _haversine_km(vlat, vlon, clat, clon)
                if dist <= 3.0:
                    pkey = f"cable:{cid}:{v['mmsi']}"
                    if pkey in seen_cable_pairs:
                        continue
                    seen_cable_pairs.add(pkey)
                    ev_t = v["event_time"]
                    if isinstance(ev_t, datetime) and ev_t.tzinfo is None:
                        ev_t = ev_t.replace(tzinfo=UTC)
                    if _insert_alert_tx(
                        conn,
                        alert_key=f"{pkey}:{ev_t.strftime('%Y%m%d%H')}",
                        alert_type="cable_exposure_alert",
                        severity="medium",
                        score=62.0,
                        title=f"Slow vessel MMSI {v['mmsi']} ({float(v['sog_kn']):.1f} kn) near {cname}",
                        summary=f"Distance {dist:.2f} km from subsea cable corridor '{cname}'.",
                        aoi_id=None,
                        lat=vlat,
                        lon=vlon,
                        valid_from=ev_t,
                        valid_to=ev_t + timedelta(hours=2),
                        evidence={
                            "mmsi": v["mmsi"],
                            "sog_kn": v["sog_kn"],
                            "cable_id": cid,
                            "distance_km": round(dist, 2),
                            "ais_artifact": v.get("artifact_id"),
                            "cable_artifact": cart,
                        },
                        suppressed_reason=None,
                        ingested_at=tk,
                    ):
                        counts["cable_exposure_alert"] += 1
                    break

        # ---------------- Rule 4: Sanctions & Dark Fleet Match ----------------
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT entry_key, caption, identifiers, artifact_id
                FROM sanction_entries
                WHERE ingested_at <= %s
                """,
                (tk,),
            )
            sanc_rows = cur.fetchall()
        sanc_by_mmsi: dict[str, dict[str, Any]] = {}
        for s in sanc_rows:
            ids = s["identifiers"] or {}
            for m in ids.get("MMSI") or []:
                sanc_by_mmsi[str(m)] = s
        for v in all_ais:
            hit = sanc_by_mmsi.get(str(v.get("mmsi") or ""))
            if hit:
                ev_t = v["event_time"]
                if isinstance(ev_t, datetime) and ev_t.tzinfo is None:
                    ev_t = ev_t.replace(tzinfo=UTC)
                if _insert_alert_tx(
                    conn,
                    alert_key=f"sanction:{hit['entry_key']}:{v['mmsi']}:{ev_t.strftime('%Y%m%d')}",
                    alert_type="sanctioned_or_dark_vessel",
                    severity="critical",
                    score=95.0,
                    title=f"Sanctioned vessel match: {hit['caption']} (MMSI {v['mmsi']})",
                    summary=f"Matched live AIS track against {hit['entry_key']}.",
                    aoi_id=None,
                    lat=float(v["lat"]),
                    lon=float(v["lon"]),
                    valid_from=ev_t,
                    valid_to=ev_t + timedelta(hours=6),
                    evidence={
                        "mmsi": v["mmsi"],
                        "sanction_key": hit["entry_key"],
                        "ais_artifact": v.get("artifact_id"),
                        "sanction_artifact": str(hit["artifact_id"]).strip(),
                    },
                    suppressed_reason=None,
                    ingested_at=tk,
                ):
                    counts["sanctioned_or_dark_vessel"] += 1

        # ---------------- Rule 5: Energy Stress Signal ----------------
        low_storage = [
            r
            for r in energy_rows
            if r.get("metric") == "agsi_full_pct"
            and r.get("value") is not None
            and 0.0 <= float(r["value"]) < 45.0
        ]
        high_wind = [
            r
            for r in weather_rows
            if r.get("wind_speed_10m_ms") is not None and float(r["wind_speed_10m_ms"]) >= 16.0
        ]
        if low_storage:
            ls = low_storage[0]
            ev_t = ls["event_time"]
            if isinstance(ev_t, datetime) and ev_t.tzinfo is None:
                ev_t = ev_t.replace(tzinfo=UTC)
            if _insert_alert_tx(
                conn,
                alert_key=f"energy:{ls['country_code']}:{ev_t.strftime('%Y%m%d')}",
                alert_type="energy_stress_signal",
                severity="high" if float(ls["value"]) < 30.0 else "medium",
                score=72.0 if high_wind else 58.0,
                title=f"Gas storage stress in {ls['country_code']}: {float(ls['value']):.1f}% full",
                summary=f"Validated GIE AGSI+ storage below 45% threshold (high-wind grid points={len(high_wind)}).",
                aoi_id="eu_core",
                lat=50.5,
                lon=4.5,
                valid_from=ev_t,
                valid_to=ev_t + timedelta(days=2),
                evidence={
                    "country_code": ls["country_code"],
                    "full_pct": ls["value"],
                    "high_wind_points": len(high_wind),
                    "artifact_id": ls.get("artifact_id"),
                },
                suppressed_reason=None,
                ingested_at=tk,
            ):
                counts["energy_stress_signal"] += 1

        # ---------------- Rule 6: Multi-Domain H3 Convergence ----------------
        cell_domains: dict[int, set[str]] = defaultdict(set)
        cell_coords: dict[int, tuple[float, float]] = {}
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (logical_key)
                    source_id, event_type, h3_r4, lat, lon, record_kind
                FROM events
                WHERE ingested_at <= %s AND h3_r4 IS NOT NULL AND lat IS NOT NULL
                ORDER BY logical_key, ingested_at DESC, revision_no DESC
                """,
                (tk,),
            )
            for row in cur.fetchall():
                if row["record_kind"] == "retract":
                    continue
                h4 = int(row["h3_r4"])
                cell_domains[h4].add(f"ev:{row['source_id']}")
                cell_coords[h4] = (float(row["lat"]), float(row["lon"]))
        for r in gpsjam_rows:
            h4 = int(r["h3_r4"])
            cell_domains[h4].add("ew:gpsjam")
            cell_coords.setdefault(h4, (float(r["lat"]), float(r["lon"])))
        for r in adsb_rows:
            if r.get("is_military") and r.get("h3_r4"):
                h4 = int(r["h3_r4"])
                cell_domains[h4].add("milair:adsb_lol")
                cell_coords.setdefault(h4, (float(r["lat"]), float(r["lon"])))
        for r in all_ais:
            if r.get("h3_r4"):
                h4 = int(r["h3_r4"])
                cell_domains[h4].add(f"ais:{r['source_id']}")
                cell_coords.setdefault(h4, (float(r["lat"]), float(r["lon"])))

        for h4, doms in cell_domains.items():
            if len(doms) >= 3:
                clat, clon = cell_coords[h4]
                hx = h3.int_to_str(h4)
                if _insert_alert_tx(
                    conn,
                    alert_key=f"converge:{hx}:{tk.strftime('%Y%m%d')}",
                    alert_type="h3_convergence",
                    severity="high" if len(doms) >= 4 else "medium",
                    score=min(95.0, 50.0 + len(doms) * 10.0),
                    title=f"Multi-domain convergence ({len(doms)} sources) in H3 {hx}",
                    summary=f"Co-located independent signals: {', '.join(sorted(doms))}.",
                    aoi_id=None,
                    lat=clat,
                    lon=clon,
                    valid_from=tk - timedelta(hours=6),
                    valid_to=tk + timedelta(hours=6),
                    evidence={"h3_r4": hx, "domains": sorted(doms)},
                    suppressed_reason=None,
                    ingested_at=tk,
                ):
                    counts["h3_convergence"] += 1

    return counts


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Neton deterministic cross-domain fusion engine")
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))
    parser.add_argument(
        "--silver-dir", type=Path, default=Path(os.environ.get("NETON_SILVER_DIR", "data/silver"))
    )
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--min-gpsjam-obs", type=int, default=10)
    parser.add_argument("--require-adsb-overlap", action="store_true")
    args = parser.parse_args(argv)
    silver = SilverStore(args.silver_dir)
    with psycopg.connect(args.dsn, autocommit=False) as conn:
        res = run_fusion(
            conn,
            silver,
            min_gpsjam_obs=args.min_gpsjam_obs,
            require_adsb_overlap=args.require_adsb_overlap,
        )
    print(f"Fusion complete: {res}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
