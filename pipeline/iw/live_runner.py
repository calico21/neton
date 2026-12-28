"""Live bitemporal L0->L4 I&W v2.2 theater evaluator across 8 global theaters."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from lake.silver import SilverStore
from pipeline.iw.features import (
    FamilySignal,
    evaluate_crowd_v2,
    evaluate_cyber_outage_drop,
    evaluate_narrative_v2,
)
from pipeline.iw.fusion_bayes import fuse_signals_at
from pipeline.iw.state_machine import StateMachineConfig, run_state_machine


@dataclass(frozen=True, slots=True)
class TheaterDef:
    theater_id: str
    name: str
    countries: tuple[str, ...]
    bbox: tuple[float, float, float, float]  # min_lon, min_lat, max_lon, max_lat
    center: tuple[float, float]  # lat, lon
    zoom: float
    aoi_id: str
    gdelt_keywords: tuple[str, ...]


GLOBAL_THEATERS: tuple[TheaterDef, ...] = (
    TheaterDef(
        "cuba_caribbean",
        "Cuba & Caribbean",
        ("CU", "VE", "DO", "HT", "JM", "BS"),
        (-88.0, 17.0, -68.0, 31.0),
        (23.2, -78.4),
        4.5,
        "cuba_caribbean_theater",
        ("cuba", "havana", "mariel", "matanzas", "guantanamo", "venezuela", "caracas"),
    ),
    TheaterDef(
        "iran_hormuz",
        "Iran & Strait of Hormuz",
        ("IR", "AE", "OM"),
        (48.0, 22.0, 62.0, 38.0),
        (26.3, 56.2),
        5.8,
        "hormuz_gulf",
        ("iran", "tehran", "hormuz", "isfahan", "natanz", "bandar abbas"),
    ),
    TheaterDef(
        "eastern_med_levant",
        "Eastern Med & Levant",
        ("SY", "IL", "LB", "EG"),
        (30.0, 29.0, 42.5, 37.5),
        (33.9, 36.2),
        5.8,
        "black_sea_east_med",
        ("syria", "israel", "lebanon", "hezbollah", "damascus", "beirut"),
    ),
    TheaterDef(
        "taiwan_strait",
        "Taiwan Strait",
        ("TW", "CN", "PH"),
        (115.0, 18.0, 126.0, 28.0),
        (23.9, 120.4),
        5.8,
        "taiwan_strait",
        ("taiwan", "taipei", "pla", "south china sea", "luzon"),
    ),
    TheaterDef(
        "black_sea_ukraine",
        "Black Sea & Ukraine",
        ("UA", "RU", "RO", "TR"),
        (26.0, 40.5, 42.0, 52.5),
        (45.5, 33.5),
        4.8,
        "black_sea_east_med",
        ("ukraine", "kyiv", "crimea", "odessa", "black sea", "kerch"),
    ),
    TheaterDef(
        "baltic_nordic",
        "Baltic & Nordic",
        ("FI", "SE", "EE", "LV", "LT", "PL"),
        (14.0, 53.5, 31.0, 66.0),
        (59.5, 22.5),
        5.2,
        "baltic_ais",
        ("baltic", "finland", "estonia", "kaliningrad", "gazpromneft", "nordic"),
    ),
    TheaterDef(
        "gibraltar_wmed",
        "Gibraltar & Western Med",
        ("ES", "MA", "GI", "PT"),
        (-10.0, 33.0, 2.0, 41.0),
        (36.0, -5.45),
        7.8,
        "gibraltar_wmed",
        ("gibraltar", "algeciras", "tangier", "ceuta", "morocco", "spain"),
    ),
    TheaterDef(
        "red_sea_suez",
        "Red Sea & Suez",
        ("YE", "SA", "EG"),
        (32.0, 11.5, 46.5, 31.8),
        (21.5, 37.5),
        4.5,
        "suez_red_sea",
        ("suez", "red sea", "houthi", "yemen", "bab el-mandeb", "aden"),
    ),
)

THEATER_BY_ID: dict[str, TheaterDef] = {t.theater_id: t for t in GLOBAL_THEATERS}
ALL_MONITORED_COUNTRIES: tuple[str, ...] = tuple(
    sorted({cc for t in GLOBAL_THEATERS for cc in t.countries} | {"MX"})
)


def _baseline_span_days(rows: list[dict[str, Any]], time_key: str = "event_time") -> float:
    ts_list: list[datetime] = []
    for r in rows:
        v = r.get(time_key)
        if isinstance(v, datetime):
            ts_list.append(v.replace(tzinfo=UTC) if v.tzinfo is None else v.astimezone(UTC))
    if len(ts_list) < 2:
        return 0.0
    return round((max(ts_list) - min(ts_list)).total_seconds() / 86_400.0, 2)


def _in_bbox(lat: Any, lon: Any, bbox: tuple[float, float, float, float]) -> bool:
    if lat is None or lon is None:
        return False
    fla, flo = float(lat), float(lon)
    return bbox[1] <= fla <= bbox[3] and bbox[0] <= flo <= bbox[2]


def evaluate_all_theaters_live(
    conn: psycopg.Connection[Any],
    silver: SilverStore,
    *,
    as_of_tk: datetime | None = None,
    persist: bool = True,
) -> list[dict[str, Any]]:
    """Evaluate all 8 global theaters strictly at ingested_at <= as_of_tk."""
    tk = (as_of_tk or datetime.now(UTC)).astimezone(UTC)
    cfg = StateMachineConfig(l4_require_corroboration=True)

    adsb_rows = silver.query_at(conn, dataset="adsb_states", t_k=tk)
    ais_rows = silver.query_at(conn, dataset="ais_positions", t_k=tk)
    dig_rows = silver.query_at(conn, dataset="digitraffic_ais", t_k=tk)
    cy_rows = silver.query_at(conn, dataset="cyber_outages", t_k=tk)
    swpc_rows = silver.query_at(conn, dataset="space_weather", t_k=tk)
    pm_rows = silver.query_at(conn, dataset="macro_vintages", t_k=tk)
    gps_rows = silver.query_at(conn, dataset="gpsjam_h3", t_k=tk)

    latest_kp = (
        float(swpc_rows[-1]["kp_index"])
        if swpc_rows and swpc_rows[-1].get("kp_index") is not None
        else None
    )

    with conn.cursor(row_factory=dict_row) as cur:
        ev_rows = cur.execute(
            """
            SELECT logical_key, summary, event_time, lat, lon, payload, source_id
            FROM events
            WHERE source_id='gdelt_events' AND ingested_at <= %s
              AND event_time >= %s AND event_time <= %s
            ORDER BY event_time ASC
            """,
            (tk, tk - timedelta(days=7), tk),
        ).fetchall()

    results: list[dict[str, Any]] = []
    for th in GLOBAL_THEATERS:
        # Baseline days collected per physical domain in this theater
        th_adsb = [r for r in adsb_rows if _in_bbox(r.get("lat"), r.get("lon"), th.bbox)]
        th_ais = [
            r
            for r in (*ais_rows, *dig_rows)
            if _in_bbox(r.get("lat"), r.get("lon"), th.bbox)
        ]
        air_days = _baseline_span_days(th_adsb)
        sea_days = _baseline_span_days(th_ais)
        warmup = air_days < 7.0 or sea_days < 7.0

        # Narrative buckets (6h) from real events in PG16
        buckets: dict[datetime, dict[str, Any]] = {}
        for er in ev_rows:
            summary_l = str(er.get("summary") or "").lower()
            hit_kw = any(kw in summary_l for kw in th.gdelt_keywords)
            hit_geo = _in_bbox(er.get("lat"), er.get("lon"), th.bbox)
            if not (hit_kw or hit_geo):
                continue
            et = er["event_time"]
            if et.tzinfo is None:
                et = et.replace(tzinfo=UTC)
            bk = et.astimezone(UTC).replace(
                hour=(et.hour // 6) * 6, minute=0, second=0, microsecond=0
            )
            b = buckets.setdefault(
                bk,
                {
                    "ts": bk.isoformat(),
                    "http": 200,
                    "strike_n": 0,
                    "kinetic_weighted": 0.0,
                    "active_ops_hits": 0,
                    "rhetoric_hits": 0,
                    "domains": set(),
                },
            )
            b["strike_n"] += 1
            b["kinetic_weighted"] += 1.0
            dom = str((er.get("payload") or {}).get("source_domain") or "")
            if dom:
                b["domains"].add(dom)
        gdelt_slices = [
            {**{k: v for k, v in b.items() if k != "domains"}, "n_eff": len(b["domains"])}
            for b in sorted(buckets.values(), key=lambda x: x["ts"])
        ]
        narr_sigs = evaluate_narrative_v2(gdelt_slices, as_of_tk=tk, min_warmup_pts=4)

        # Polymarket crowd signals mapped to this theater
        pm_by_series: dict[str, list[dict[str, Any]]] = {}
        for pr in pm_rows:
            sid = str(pr.get("series_id") or "")
            if not sid.startswith("polymarket:"):
                continue
            parts = sid.split(":")
            pm_th = parts[-1] if len(parts) >= 3 else ""
            if pm_th in th.countries or (
                th.theater_id == "cuba_caribbean" and pm_th in ("CU", "VE")
            ):
                et = pr["event_time"]
                if et.tzinfo is None:
                    et = et.replace(tzinfo=UTC)
                pm_by_series.setdefault(sid, []).append(
                    {"iso": et.astimezone(UTC).isoformat(), "p": float(pr["value"])}
                )
        crowd_sigs: list[FamilySignal] = []
        pm_summary: dict[str, Any] | None = None
        for sid, pts in pm_by_series.items():
            crowd_sigs.extend(evaluate_crowd_v2(pts, as_of_tk=tk, market_name=sid))
            if pts:
                s_pts = sorted(pts, key=lambda x: x["iso"])
                pm_summary = {
                    "series_id": sid,
                    "latest_p": round(s_pts[-1]["p"], 4),
                    "delta_p": round(s_pts[-1]["p"] - s_pts[0]["p"], 4),
                }

        # Cyber outage signals for countries in this theater
        cyber_sigs: list[FamilySignal] = []
        for cc in th.countries:
            c_pts = [
                {
                    "ts": r["event_time"].isoformat()
                    if isinstance(r["event_time"], datetime)
                    else str(r["event_time"]),
                    "value": r["value"],
                }
                for r in cy_rows
                if str(r.get("country_code") or "").upper() == cc and r.get("value") is not None
            ]
            cyber_sigs.extend(evaluate_cyber_outage_drop(c_pts, as_of_tk=tk, country_code=cc))

        # GPSJam theater cells (suppressed if Kp >= 5.0)
        th_gps = [r for r in gps_rows if _in_bbox(r.get("lat"), r.get("lon"), th.bbox)]
        max_gps = max((float(r.get("interference_score") or 0.0) for r in th_gps), default=0.0)
        ew_sigs: list[FamilySignal] = []
        if max_gps >= 0.25 and len(th_gps) >= 1:
            if latest_kp is not None and latest_kp >= 5.0:
                ew_sigs.append(
                    FamilySignal(
                        "F_rf_space_phys",
                        "gnss_jamming",
                        tk,
                        0.0,
                        "noise_suppressed",
                        f"GPSJam {max_gps:.2f} suppressed by Kp={latest_kp:.1f}",
                        suppressed_reason=f"kp_{latest_kp:.1f}",
                    )
                )
            else:
                ew_sigs.append(
                    FamilySignal(
                        "F_rf_space_phys",
                        "gnss_jamming",
                        tk,
                        round(min(2.0, 0.8 + max_gps * 1.4), 3),
                        "precursor",
                        f"GPSJam max={max_gps:.2f} ({len(th_gps)} cells)",
                    )
                )

        all_sigs = [*narr_sigs, *crowd_sigs, *cyber_sigs, *ew_sigs]
        snap = fuse_signals_at(all_sigs, t_eval=tk, window_hours=36)
        trs, _ = run_state_machine(th.theater_id, all_sigs, [tk], cfg=cfg)
        level = trs[-1].to_level if trs else "L0_NORMAL"
        horizon = trs[-1].horizon_class if trs else "baseline"
        top_ev = [
            {"family": s.family, "rule": s.rule, "detail": s.detail, "llr": s.llr}
            for s in sorted(all_sigs, key=lambda x: x.llr, reverse=True)[:5]
            if s.llr > 0
        ]
        # Guarantee finite probability
        p_cal = snap.posterior_prob if math.isfinite(snap.posterior_prob) else 0.001

        rec: dict[str, Any] = {
            "theater_id": th.theater_id,
            "name": th.name,
            "countries": list(th.countries),
            "center": list(th.center),
            "zoom": th.zoom,
            "aoi_id": th.aoi_id,
            "t_k": tk.isoformat(),
            "t_v": tk.isoformat(),
            "level": level,
            "horizon_class": horizon,
            "p_calibrated": p_cal,
            "total_llr": snap.total_llr,
            "warmup_baseline": warmup,
            "baseline_days": {"air": air_days, "sea": sea_days, "target": 7.0},
            "active_families": list(snap.active_families),
            "escalation_families": list(snap.escalation_families),
            "physical_families": list(snap.physical_families),
            "family_llrs": dict(snap.family_llrs),
            "top_evidence": top_ev,
            "polymarket": pm_summary,
            "kp_index": latest_kp,
            "aircraft_count": len(th_adsb),
            "vessel_count": len(th_ais),
            "engine_version": "v2.2",
        }
        results.append(rec)

        if persist:
            with conn.transaction():
                conn.execute(
                    """
                    INSERT INTO iw_state (
                        theater_id, t_k, t_v, level, horizon_class, p_calibrated, total_llr,
                        warmup_baseline, active_families, escalation_families, physical_families,
                        family_llrs, baseline_days, top_evidence, engine_version
                    )
                    VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (theater_id, t_k) DO NOTHING
                    """,
                    (
                        th.theater_id,
                        tk,
                        tk,
                        level,
                        horizon,
                        p_cal,
                        snap.total_llr,
                        warmup,
                        list(snap.active_families),
                        list(snap.escalation_families),
                        list(snap.physical_families),
                        Jsonb(snap.family_llrs),
                        Jsonb(rec["baseline_days"]),
                        Jsonb(top_ev),
                        "v2.2",
                    ),
                )
                prev = conn.execute(
                    """
                    SELECT level FROM iw_state
                    WHERE theater_id = %s AND t_k < %s
                    ORDER BY t_k DESC LIMIT 1
                    """,
                    (th.theater_id, tk),
                ).fetchone()
                prev_lvl = str(prev[0]) if prev else "L0_NORMAL"
                if prev_lvl != level:
                    conn.execute(
                        """
                        INSERT INTO iw_transitions (
                            theater_id, t_v, t_k, from_level, to_level, horizon_class,
                            campaign_locked, p_calibrated, total_llr, active_families,
                            physical_families, family_llrs
                        )
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                        ON CONFLICT (theater_id, t_k, from_level, to_level) DO NOTHING
                        """,
                        (
                            th.theater_id,
                            tk,
                            tk,
                            prev_lvl,
                            level,
                            horizon,
                            False,
                            p_cal,
                            snap.total_llr,
                            list(snap.active_families),
                            list(snap.physical_families),
                            Jsonb(snap.family_llrs),
                        ),
                    )
    return results
