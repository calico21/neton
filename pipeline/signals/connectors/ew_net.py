"""EW_NET domain connectors: GPSJam H3 (Kp-gated), IODA/BGP, RIPEstat microstructure & Atlas."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import httpx
import psycopg

from pipeline.signals.baseline import (
    clamp_score,
    compute_mean_std,
    compute_z_score,
    robust_modified_z,
)
from pipeline.signals.connectors._common import (
    DEFAULT_SILVER_DIR,
    SIGNAL_CACHE_DIR,
    USER_AGENT,
    as_utc,
    cache_read,
    cache_write,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
    evaluate_dead_mans_switch,
    parquet_glob,
    slug_hash,
)
from pipeline.signals.contract import (
    BaselineMode,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)

RIPESTAT_COUNTRY_STATS_URL = "https://stat.ripe.net/data/country-routing-stats/data.json"
RIPESTAT_ROUTING_HISTORY_URL = "https://stat.ripe.net/data/routing-history/data.json"
RIPE_ATLAS_PROBES_URL = "https://atlas.ripe.net/api/v2/probes/"
CRITICAL_ASNS_PATH = Path("data/configs/theater_critical_asns.json")


def load_critical_asns(
    country_iso2: str, *, config_path: Path = CRITICAL_ASNS_PATH
) -> list[dict[str, Any]]:
    """Return verified pre-existing critical infrastructure ASNs for a country code."""
    if not config_path.exists():
        return []
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    return list((cfg.get("theaters") or {}).get(country_iso2.upper()) or [])


def _extract_asn_hourly_series(
    routing_history_data: dict[str, Any],
) -> list[dict[str, Any]]:
    """Convert RIPEstat `routing-history` `by_origin` timelines into active-prefix series."""
    by_origin = routing_history_data.get("by_origin") or []
    events: list[tuple[datetime, int]] = []
    for entry in by_origin:
        if not isinstance(entry, dict):
            continue
        for pref in entry.get("prefixes") or []:
            if not isinstance(pref, dict):
                continue
            for tl in pref.get("timelines") or []:
                st_raw = tl.get("starttime")
                en_raw = tl.get("endtime")
                if not st_raw or not en_raw:
                    continue
                try:
                    st = as_utc(datetime.fromisoformat(str(st_raw).replace("Z", "+00:00")))
                    en = as_utc(datetime.fromisoformat(str(en_raw).replace("Z", "+00:00")))
                except ValueError:
                    continue
                events.append((st, 1))
                events.append((en, -1))
    if not events:
        return []
    events.sort(key=lambda x: x[0])
    # Bucket into 4-hour checkpoints across the span
    t_min, t_max = events[0][0], events[-1][0]
    series: list[dict[str, Any]] = []
    cur_count = 0
    idx = 0
    t_cur = t_min
    step = timedelta(hours=4)
    while t_cur <= t_max and len(series) < 200:
        while idx < len(events) and events[idx][0] <= t_cur:
            cur_count += events[idx][1]
            idx += 1
        series.append({"ts": t_cur.isoformat(), "active_prefixes": max(0, cur_count)})
        t_cur += step
    return series


def fetch_ripestat_asn_history(
    asn: int,
    *,
    start_utc: datetime,
    end_utc: datetime,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 25.0,
) -> list[dict[str, Any]]:
    """Fetch historical RIPEstat `routing-history` prefix count series for one ASN."""
    s_u = as_utc(start_utc)
    e_u = as_utc(end_utc)
    key = f"rhist:AS{asn}:{s_u.date()}:{e_u.date()}"
    cpath = cache_dir / f"rhist_{slug_hash(key)}.json"
    cached = cache_read(cpath, max_age_s=0.0)
    if cached and isinstance(cached.get("series"), list):
        return list(cached["series"])
    if not allow_network or cb_is_open("ripestat_rhist"):
        return []

    try:
        resp = httpx.get(
            RIPESTAT_ROUTING_HISTORY_URL,
            params={
                "resource": f"AS{asn}",
                "starttime": s_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endtime": e_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        data = (resp.json() or {}).get("data") or {}
        series = _extract_asn_hourly_series(data)
        cb_record_ok("ripestat_rhist")
        cache_write(
            cpath,
            {"fetched_at": datetime.now(UTC).isoformat(), "asn": asn, "series": series},
        )
        return series
    except Exception:
        cb_record_fail("ripestat_rhist")
        return []


def score_critical_asns(
    asn_series_map: dict[int, list[dict[str, Any]]],
    *,
    t_c: datetime,
    recent_hours: int = 24,
    baseline_days: int = 14,
    use_median_mad: bool = True,
    has_external_corrob: bool = False,
) -> dict[str, Any]:
    """Score critical-ASN prefix drops with anti-maintenance coordination gate.

    Anti-maintenance rule:
    - Single ISP churn can be routine peering maintenance.
    - `ASN_BGP_COORDINATED` fires ONLY when `>= 2` independent critical ASNs deviate
      concurrently in the rolling window OR `1` critical ASN deviates alongside
      `RIPE Atlas` probe drop / `IODA` outage (`has_external_corrob=True`).
    """
    tc = as_utc(t_c)
    rec_start = tc - timedelta(hours=recent_hours)
    base_start = tc - timedelta(days=baseline_days)

    deviating: list[dict[str, Any]] = []
    inspected = 0
    for asn, series in sorted(asn_series_map.items()):
        rec_vals: list[float] = []
        base_vals: list[float] = []
        for row in series:
            ts_raw = row.get("ts")
            if not ts_raw:
                continue
            try:
                dt_u = as_utc(datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")))
            except ValueError:
                continue
            if dt_u > tc or dt_u < base_start:
                continue
            val = float(row.get("active_prefixes") or 0.0)
            if dt_u >= rec_start:
                rec_vals.append(val)
            else:
                base_vals.append(val)
        if not rec_vals or len(base_vals) < 3:
            continue
        inspected += 1
        r_min = min(rec_vals)
        if use_median_mad:
            mod_z, med, _mad = robust_modified_z(r_min, base_vals, min_scale=1.0)
            drop_pct = round(max(0.0, (med - r_min) / max(1.0, med)) * 100.0, 2)
            # Flag significant drop (negative modified z-score)
            is_dev = (drop_pct >= 2.0 and mod_z <= -2.5) or drop_pct >= 5.0
            score = clamp_score(max(abs(min(0.0, mod_z)) / 6.0, drop_pct / 12.0))
        else:
            mean, std = compute_mean_std(base_vals, min_std=1.0)
            z = compute_z_score(r_min, mean, std, min_std=1.0)
            drop_pct = round(max(0.0, (mean - r_min) / max(1.0, mean)) * 100.0, 2)
            mod_z = z
            is_dev = (drop_pct >= 2.0 and z <= -2.5) or drop_pct >= 5.0
            score = clamp_score(max(abs(min(0.0, z)) / 6.0, drop_pct / 12.0))
        if is_dev:
            deviating.append(
                {"asn": asn, "drop_pct": drop_pct, "z": mod_z, "score": score}
            )

    coordinated = len(deviating) >= 2 or (len(deviating) == 1 and has_external_corrob)
    top_score = max((float(d["score"]) for d in deviating), default=0.0)
    return {
        "status": "OK" if inspected > 0 else "INSUFFICIENT_HISTORY",
        "asns_inspected": inspected,
        "deviating_count": len(deviating),
        "deviating_asns": deviating,
        "coordinated": coordinated,
        "sub_signal": "ASN_BGP_COORDINATED" if coordinated else "ASN_SINGLE_MAINTENANCE",
        "anomaly_score": clamp_score(top_score) if coordinated else 0.0,
        "use_median_mad": use_median_mad,
    }


def score_bgp_microstructure(
    stats: list[dict[str, Any]],
    *,
    t_c: datetime,
    recent_hours: int = 24,
    baseline_days: int = 14,
    use_median_mad: bool = False,
    min_prefix_drop_pct: float = 0.25,
) -> dict[str, Any]:
    """Detect prefix withdrawals, ASN drops & routing churn strictly <= `t_c`."""
    tc = as_utc(t_c)
    rec_start = tc - timedelta(hours=recent_hours)
    base_start = tc - timedelta(days=baseline_days)

    recent_pts: list[tuple[datetime, float, float]] = []
    base_pts: list[tuple[datetime, float, float]] = []
    for row in stats:
        ts_raw = row.get("stats_date")
        if not ts_raw:
            continue
        try:
            dt_u = as_utc(datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")))
        except ValueError:
            continue
        if dt_u > tc or dt_u < base_start:
            continue
        v4 = row.get("v4_prefixes_ris")
        asns = row.get("asns_ris")
        if v4 is None or float(v4) <= 0:
            continue
        pt = (dt_u, float(v4), float(asns or 0.0))
        if dt_u >= rec_start:
            recent_pts.append(pt)
        else:
            base_pts.append(pt)

    if len(recent_pts) < 1 or len(base_pts) < 3:
        return {
            "status": "INSUFFICIENT_HISTORY",
            "bgp_anomaly": False,
            "anomaly_score": 0.0,
            "prefix_drop_pct": 0.0,
            "asn_drop_pct": 0.0,
            "churn_z_score": 0.0,
        }

    b_v4_vals = [p[1] for p in base_pts]
    b_asn_vals = [p[2] for p in base_pts if p[2] > 0]
    b_v4_mean, b_v4_std = compute_mean_std(b_v4_vals, min_std=10.0)
    b_asn_mean = sum(b_asn_vals) / len(b_asn_vals) if b_asn_vals else 0.0

    r_v4_min = min(p[1] for p in recent_pts)
    r_asn_min = min((p[2] for p in recent_pts if p[2] > 0), default=0.0)

    prefix_drop_pct = round(max(0.0, (b_v4_mean - r_v4_min) / max(1.0, b_v4_mean)) * 100.0, 2)
    asn_drop_pct = (
        round(max(0.0, (b_asn_mean - r_asn_min) / max(1.0, b_asn_mean)) * 100.0, 2)
        if b_asn_mean > 0 and r_asn_min > 0
        else 0.0
    )

    # First-difference churn (prefix volatility)
    base_diffs = [abs(b_v4_vals[i] - b_v4_vals[i - 1]) for i in range(1, len(b_v4_vals))]
    rec_diffs = [abs(recent_pts[i][1] - recent_pts[i - 1][1]) for i in range(1, len(recent_pts))]
    if base_diffs and rec_diffs:
        if use_median_mad:
            churn_z, _med, _mad = robust_modified_z(max(rec_diffs), base_diffs, min_scale=5.0)
        else:
            ch_mean, ch_std = compute_mean_std(base_diffs, min_std=5.0)
            churn_z = compute_z_score(max(rec_diffs), ch_mean, ch_std, min_std=5.0)
    else:
        churn_z = 0.0

    if use_median_mad:
        v4_drop_z, b_v4_ref, _mad_v4 = robust_modified_z(
            r_v4_min, b_v4_vals, min_scale=10.0
        )
        v4_drop_z = -v4_drop_z  # positive when dropped below median
        prefix_drop_pct = round(max(0.0, (b_v4_ref - r_v4_min) / max(1.0, b_v4_ref)) * 100.0, 2)
    else:
        v4_drop_z = compute_z_score(b_v4_mean - r_v4_min, 0.0, b_v4_std, min_std=10.0)
    churn_material = churn_z >= 3.0 and (
        min_prefix_drop_pct <= 0.0
        or prefix_drop_pct >= min_prefix_drop_pct
        or asn_drop_pct >= 1.5
    )
    bgp_anomaly = prefix_drop_pct >= 2.5 or asn_drop_pct >= 3.0 or churn_material
    churn_score = (
        max(0.0, churn_z) / 5.0
        if churn_material or (churn_z >= 2.5 and min_prefix_drop_pct <= 0.0)
        else 0.0
    )
    raw_score = max(
        prefix_drop_pct / 12.0,
        asn_drop_pct / 10.0,
        churn_score,
        max(0.0, v4_drop_z) / 6.0 if v4_drop_z >= 2.5 else 0.0,
    )
    return {
        "status": "OK",
        "bgp_anomaly": bgp_anomaly,
        "anomaly_score": clamp_score(raw_score) if bgp_anomaly else 0.0,
        "prefix_drop_pct": prefix_drop_pct,
        "asn_drop_pct": asn_drop_pct,
        "churn_z_score": round(churn_z, 2),
        "baseline_v4_mean": round(b_v4_mean, 1),
        "recent_v4_min": round(r_v4_min, 1),
        "use_median_mad": use_median_mad,
        "min_prefix_drop_pct": min_prefix_drop_pct,
    }


def fetch_ripestat_country_stats(
    country_iso2: str,
    *,
    start_utc: datetime,
    end_utc: datetime,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 10.0,
) -> list[dict[str, Any]]:
    """Fetch historical/live RIPEstat hourly country routing statistics."""
    cc = country_iso2.upper()
    s_u = as_utc(start_utc)
    e_u = as_utc(end_utc)
    key = f"ripestat:{cc}:{s_u.date()}:{e_u.date()}"
    cpath = cache_dir / f"ripestat_{slug_hash(key)}.json"
    cached = cache_read(cpath, max_age_s=0.0)
    if cached and isinstance(cached.get("stats"), list):
        return list(cached["stats"])
    if not allow_network or cb_is_open("ripestat_bgp"):
        return []

    try:
        resp = httpx.get(
            RIPESTAT_COUNTRY_STATS_URL,
            params={
                "resource": cc,
                "starttime": s_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "endtime": e_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
            },
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        stats = ((resp.json() or {}).get("data") or {}).get("stats") or []
        clean = [
            {
                "stats_date": s.get("stats_date"),
                "v4_prefixes_ris": s.get("v4_prefixes_ris"),
                "v6_prefixes_ris": s.get("v6_prefixes_ris"),
                "asns_ris": s.get("asns_ris"),
            }
            for s in stats
            if isinstance(s, dict)
        ]
        cb_record_ok("ripestat_bgp")
        cache_write(cpath, {"fetched_at": datetime.now(UTC).isoformat(), "stats": clean})
        return clean
    except Exception:
        cb_record_fail("ripestat_bgp")
        return []


def fetch_ripe_atlas_probe_count(
    country_iso2: str,
    *,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Fetch connected RIPE Atlas probe count for a country (public read-only API)."""
    cc = country_iso2.upper()
    cpath = cache_dir / f"ripe_atlas_{cc}.json"
    cached = cache_read(cpath, max_age_s=3600.0)
    if cached:
        return cached
    if not allow_network or cb_is_open("ripe_atlas"):
        return {"status": "CACHE_ONLY", "connected_probes": None}

    try:
        resp = httpx.get(
            RIPE_ATLAS_PROBES_URL,
            params={"country_code": cc, "status": 1, "page_size": 1},
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        cnt = int((resp.json() or {}).get("count") or 0)
        payload = {
            "status": "OK",
            "fetched_at": datetime.now(UTC).isoformat(),
            "country_code": cc,
            "connected_probes": cnt,
        }
        cb_record_ok("ripe_atlas")
        cache_write(cpath, payload)
        return payload
    except Exception as exc:
        cb_record_fail("ripe_atlas")
        return {"status": f"ERROR:{type(exc).__name__}", "connected_probes": None}


def compute_ew_and_infra_signals(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    country_iso2: str | None,
    t_v: datetime,
    t_k: datetime,
    kp_index: float | None,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> dict[str, Any]:
    """Strictly gated EW_GNSS_CLEAN (Kp < 5.0 & n_obs >= 10) + regional INFRA_OUTAGE."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    high_kp = kp_index is not None and kp_index >= 5.0

    clean_ew_cells = 0
    ew_max_score = 0.0
    ev_ids: list[str] = []

    if len(bbox) == 4 and not high_kp:
        glob_gj = parquet_glob(silver_dir, "gpsjam_h3")
        if glob_gj:
            try:
                dcon = duckdb.connect()
                try:
                    rows = dcon.execute(
                        f"""
                        SELECT h3_hex, good_count, bad_count, interference_score
                        FROM read_parquet('{glob_gj}', union_by_name=true)
                        WHERE event_time <= ? AND ingested_at <= ?
                          AND event_time >= ?
                          AND lat BETWEEN ? AND ?
                          AND lon BETWEEN ? AND ?
                          AND (COALESCE(good_count, 0) + COALESCE(bad_count, 0)) >= 10
                          AND interference_score >= 0.15
                        """,
                        [tv, tk, tv - timedelta(hours=72), bbox[1], bbox[3], bbox[0], bbox[2]],
                    ).fetchall()
                finally:
                    dcon.close()
                clean_ew_cells = len(rows)
                if rows:
                    ew_max_score = round(max(float(r[3] or 0.0) for r in rows), 3)
                    ev_ids.append(f"gpsjam:clean_cells:{clean_ew_cells}")
            except Exception:
                pass

    infra_outage_hits = 0
    if country_iso2:
        glob_cy = parquet_glob(silver_dir, "cyber_outages")
        if glob_cy:
            try:
                dcon = duckdb.connect()
                try:
                    rows = dcon.execute(
                        f"""
                        SELECT datasource, severity, value
                        FROM read_parquet('{glob_cy}', union_by_name=true)
                        WHERE event_time <= ? AND ingested_at <= ?
                          AND event_time >= ?
                          AND UPPER(country_code) = ?
                          AND LOWER(COALESCE(severity, '')) IN ('high', 'critical')
                        LIMIT 20
                        """,
                        [tv, tk, tv - timedelta(hours=24), country_iso2.upper()],
                    ).fetchall()
                finally:
                    dcon.close()
                infra_outage_hits = len(rows)
                if infra_outage_hits > 0:
                    ev_ids.append(f"ioda:outage:{country_iso2.upper()}:{infra_outage_hits}")
            except Exception:
                pass

    _ = conn
    return {
        "kp_suppressed": high_kp,
        "clean_ew_cells": clean_ew_cells,
        "ew_max_score": ew_max_score,
        "ew_clean_active": (not high_kp) and clean_ew_cells >= 2,
        "infra_outage_hits": infra_outage_hits,
        "infra_outage_active": infra_outage_hits > 0,
        "evidence_ids": ev_ids[:4],
    }


def evaluate_ew_net_readings(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    country_iso2: str | None,
    t_v: datetime,
    t_k: datetime,
    kp_index: float | None,
    silver_dir: Path = DEFAULT_SILVER_DIR,
    bgp_stats: list[dict[str, Any]] | None = None,
    atlas_observed: float | None = None,
    atlas_baseline: float | None = None,
    collector_status: str = "LIVE",
) -> tuple[list[SignalReading], dict[str, Any]]:
    """Emit unified `SignalReading` observations for the `EW_NET` domain."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    ew_infra = compute_ew_and_infra_signals(
        conn,
        bbox=bbox,
        country_iso2=country_iso2,
        t_v=tv,
        t_k=tk,
        kp_index=kp_index,
        silver_dir=silver_dir,
    )
    readings: list[SignalReading] = []

    if ew_infra.get("ew_clean_active"):
        cells = int(ew_infra.get("clean_ew_cells") or 0)
        max_sc = float(ew_infra.get("ew_max_score") or 0.0)
        readings.append(
            SignalReading(
                connector_id="gpsjam_h3",
                domain=DomainId.EW_NET,
                sub_signal="gpsjam_clean_cluster",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.PRIMARY_VOTE,
                value=float(cells),
                baseline_days=1.0,
                baseline_mode=BaselineMode.WARMUP_SHRINK,
                anomaly_score=clamp_score(max(max_sc, 0.50)),
                direction=Direction.ESCALATING,
                status=ConnectorStatus.WARMUP,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=[f"gpsjam:clean_cells:{cells}"],
            )
        )

    if ew_infra.get("infra_outage_active"):
        hits = int(ew_infra.get("infra_outage_hits") or 0)
        iso = (country_iso2 or "XX").upper()
        readings.append(
            SignalReading(
                connector_id="cyber_outages",
                domain=DomainId.EW_NET,
                sub_signal="ioda_bgp_outage",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.PRIMARY_VOTE,
                value=float(hits),
                baseline_days=1.0,
                baseline_mode=BaselineMode.WARMUP_SHRINK,
                anomaly_score=clamp_score(min(0.95, 0.65 + 0.05 * hits)),
                direction=Direction.ESCALATING,
                status=ConnectorStatus.WARMUP,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=[f"ioda:outage:{iso}:{hits}"],
            )
        )

    if bgp_stats:
        bgp = score_bgp_microstructure(bgp_stats, t_c=tv)
        ew_infra["bgp_microstructure"] = bgp
        if bgp.get("bgp_anomaly"):
            iso = (country_iso2 or "XX").upper()
            readings.append(
                SignalReading(
                    connector_id="ripestat_bgp",
                    domain=DomainId.EW_NET,
                    sub_signal="bgp_microstructure",
                    cadence=Cadence.FAST_2_12H,
                    role=SignalRole.CORROBORATOR,
                    value=float(bgp.get("prefix_drop_pct") or 0.0),
                    baseline_days=14.0,
                    baseline_mode=BaselineMode.FLAT_14D,
                    anomaly_score=float(bgp["anomaly_score"]),
                    direction=Direction.ESCALATING,
                    status=ConnectorStatus.LIVE,
                    event_time=tv,
                    ingested_at=tk,
                    evidence_ids=[f"bgp:micro:{iso}:{bgp['prefix_drop_pct']}pct"],
                )
            )

    if atlas_observed is not None and atlas_baseline is not None:
        dms = evaluate_dead_mans_switch(
            observed_count=atlas_observed,
            baseline_mean=atlas_baseline,
            collector_status=collector_status,
            min_baseline=5.0,
        )
        ew_infra["atlas_dms"] = dms
        if dms.get("triggered"):
            readings.append(
                SignalReading(
                    connector_id="ripe_atlas",
                    domain=DomainId.EW_NET,
                    sub_signal="DEAD_MANS_SWITCH",
                    cadence=Cadence.FAST_2_12H,
                    role=SignalRole.CORROBORATOR,
                    value=float(dms["drop_ratio"]),
                    baseline_days=14.0,
                    baseline_mode=BaselineMode.FLAT_14D,
                    anomaly_score=clamp_score(float(dms["drop_ratio"])),
                    direction=Direction.ESCALATING,
                    status=ConnectorStatus.LIVE,
                    event_time=tv,
                    ingested_at=tk,
                    evidence_ids=[f"atlas:dms:{(country_iso2 or 'XX').upper()}"],
                )
            )

    return readings, ew_infra
