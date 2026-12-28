"""MARITIME domain connectors: deep AIS semantics, Digitraffic, OFAC SDN, MARAD advisories."""

from __future__ import annotations

import contextlib
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import h3
import httpx
import psycopg

from pipeline.signals.baseline import clamp_score, select_baseline_mode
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

MARAD_ADVISORIES_URL = "https://www.maritime.dot.gov/msci-advisories"

_DEST_ANOMALY_RE = re.compile(
    r"\b(FOR\s*ORDERS|ARMED\s*GUARD|ARMED\s*SEC|DIVERT\w*|TBA|TBN|XXXX+|0000+|UNKNOWN|NA|NONE|HIDE)\b",
    re.IGNORECASE,
)
_AUX_SHIP_TYPES_TUG: frozenset[int] = frozenset({31, 32, 52})
_AUX_SHIP_TYPES_CABLE_DREDGE: frozenset[int] = frozenset({33, 34})
_AUX_SHIP_TYPES_OSV_SPECIAL: frozenset[int] = frozenset({50, 51, 53, 54, 55, 58})


def analyze_ais_semantics(
    records: list[dict[str, Any]],
) -> dict[str, Any]:
    """Extract deep AIS behavioral anomalies from ordered vessel observations.

    Accepts dicts containing `mmsi`, `event_time`, `lat`, `lon`, `sog_kn`, and optional
    `destination`, `draught_m`, `ship_type`.
    """
    by_mmsi: dict[str, list[dict[str, Any]]] = {}
    for rec in records:
        mmsi = str(rec.get("mmsi") or "").strip()
        if not mmsi or rec.get("event_time") is None:
            continue
        by_mmsi.setdefault(mmsi, []).append(rec)

    dest_anomalies = 0
    dest_rewrites = 0
    sprint_escapes = 0
    draught_jumps = 0
    aux_tug_count = 0
    aux_cable_count = 0
    aux_osv_count = 0

    # H3 r7 slow-vessel observations for prolonged STS proximity clustering
    slow_bins: dict[str, list[tuple[str, datetime]]] = {}

    for mmsi, pts in by_mmsi.items():
        pts_sorted = sorted(pts, key=lambda p: as_utc(p["event_time"]))
        dests: list[str] = []
        sogs: list[float] = []
        draughts: list[float] = []
        ship_type_seen: int | None = None

        for pt in pts_sorted:
            dest_raw = str(pt.get("destination") or "").strip()
            if dest_raw:
                dests.append(dest_raw.upper())
            sog = pt.get("sog_kn")
            if sog is not None:
                try:
                    sog_f = float(sog)
                    sogs.append(sog_f)
                    if (
                        sog_f < 2.0
                        and pt.get("lat") is not None
                        and pt.get("lon") is not None
                    ):
                        cell = h3.latlng_to_cell(float(pt["lat"]), float(pt["lon"]), 7)
                        slow_bins.setdefault(cell, []).append((mmsi, as_utc(pt["event_time"])))
                except (TypeError, ValueError):
                    pass
            dr = pt.get("draught_m")
            if dr is not None:
                with contextlib.suppress(TypeError, ValueError):
                    draughts.append(float(dr))
            st = pt.get("ship_type")
            if st is not None and ship_type_seen is None:
                with contextlib.suppress(TypeError, ValueError):
                    ship_type_seen = int(st)

        if any(_DEST_ANOMALY_RE.search(d) for d in dests):
            dest_anomalies += 1
        if len(set(dests)) >= 2:
            dest_rewrites += 1

        # Speed regime transition: slow steaming (<= 4 kn) -> sprint (>= 12 kn)
        if len(sogs) >= 2:
            first_half_min = min(sogs[: max(1, len(sogs) // 2)])
            second_half_max = max(sogs[max(1, len(sogs) // 2) :])
            if first_half_min <= 4.0 and second_half_max >= 12.0:
                sprint_escapes += 1

        if len(draughts) >= 2 and abs(draughts[-1] - draughts[0]) >= 1.2:
            draught_jumps += 1

        if ship_type_seen in _AUX_SHIP_TYPES_TUG:
            aux_tug_count += 1
        elif ship_type_seen in _AUX_SHIP_TYPES_CABLE_DREDGE:
            aux_cable_count += 1
        elif ship_type_seen in _AUX_SHIP_TYPES_OSV_SPECIAL:
            aux_osv_count += 1

    # Prolonged open-water STS proximity: >= 2 distinct vessels in same H3 r7 cell spanning >= 2h
    sts_clusters = 0
    for obs in slow_bins.values():
        distinct_mmsi = {m for m, _t in obs}
        if len(distinct_mmsi) < 2:
            continue
        times = [t for _m, t in obs]
        span_h = (max(times) - min(times)).total_seconds() / 3600.0
        if span_h >= 2.0:
            sts_clusters += 1

    return {
        "dest_anomalies": dest_anomalies,
        "dest_rewrites": dest_rewrites,
        "sprint_escapes": sprint_escapes,
        "draught_jumps": draught_jumps,
        "sts_clusters": sts_clusters,
        "aux_tug_vessels": aux_tug_count,
        "aux_cable_vessels": aux_cable_count,
        "aux_osv_vessels": aux_osv_count,
    }


def fetch_marad_msci_advisories(
    *,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Fetch public US MARAD Maritime Security Communications with Industry advisories."""
    cpath = cache_dir / "marad_msci.json"
    cached = cache_read(cpath, max_age_s=6 * 3600.0)
    if cached:
        return cached
    if not allow_network or cb_is_open("marad_msci"):
        return {
            "status": "SKIPPED_CACHE_ONLY" if not allow_network else "CIRCUIT_OPEN",
            "fetched_at": datetime.now(UTC).isoformat(),
            "advisory_refs": [],
            "regions": [],
        }

    try:
        resp = httpx.get(
            MARAD_ADVISORIES_URL,
            timeout=timeout_s,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        text = resp.text
        refs = sorted(set(re.findall(r"\b20\d{2}-\d{3}\b", text)))[:25]
        low = text.lower()
        regions = [
            r
            for r in ("hormuz", "persian gulf", "red sea", "black sea", "caribbean", "baltic")
            if r in low
        ]
        payload: dict[str, Any] = {
            "status": "OK",
            "fetched_at": datetime.now(UTC).isoformat(),
            "source_url": MARAD_ADVISORIES_URL,
            "advisory_refs": refs,
            "regions": regions,
        }
        cb_record_ok("marad_msci")
        cache_write(cpath, payload)
        return payload
    except Exception as exc:
        cb_record_fail("marad_msci")
        return {
            "status": f"ERROR:{type(exc).__name__}",
            "fetched_at": datetime.now(UTC).isoformat(),
            "advisory_refs": [],
            "regions": [],
        }


def compute_ais_evasive_flags(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    t_v: datetime,
    t_k: datetime,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> dict[str, Any]:
    """Compute live AIS dark-gap, slowdown, deep semantics & OFAC flags <= (t_v, t_k)."""
    if len(bbox) != 4:
        return {
            "status": "NO_BBOX",
            "baseline_days": 0.0,
            "warmup": True,
            "ofac_or_dark_count": 0,
            "dark_gap_vessels": 0,
            "slowdown_vessels": 0,
            "semantics": {},
            "dead_mans_switch": {"triggered": False},
            "evasive_active": False,
            "evidence_ids": [],
        }

    tv = as_utc(t_v)
    tk = as_utc(t_k)
    ev_ids: list[str] = []

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT alert_key
            FROM (
                SELECT DISTINCT ON (alert_key) alert_key, alert_type, lat, lon, suppressed_reason
                FROM fusion_alerts
                WHERE ingested_at <= %s
                  AND alert_type = 'sanctioned_or_dark_vessel'
                ORDER BY alert_key, ingested_at DESC
            ) a
            WHERE a.suppressed_reason IS NULL
              AND a.lat BETWEEN %s AND %s
              AND a.lon BETWEEN %s AND %s
            """,
            (tk, bbox[1], bbox[3], bbox[0], bbox[2]),
        )
        ofac_keys = [str(r[0]) for r in cur.fetchall()]
    for ak in ofac_keys[:3]:
        ev_ids.append(f"alert:{ak}")

    dark_gap_vessels = 0
    slowdown_vessels = 0
    baseline_days = 0.0
    per_ds_days: dict[str, float] = {}
    semantic_records: list[dict[str, Any]] = []
    recent_2h_count = 0
    prior_2h_avg = 0.0

    for ds in ("ais_positions", "digitraffic_ais"):
        glob_p = parquet_glob(silver_dir, ds)
        if not glob_p:
            continue
        try:
            dcon = duckdb.connect()
            try:
                rows = dcon.execute(
                    f"""
                    SELECT mmsi, event_time, sog_kn, nav_status, lat, lon
                    FROM read_parquet('{glob_p}', union_by_name=true)
                    WHERE event_time <= ? AND ingested_at <= ?
                      AND event_time >= ?
                      AND lat BETWEEN ? AND ?
                      AND lon BETWEEN ? AND ?
                    ORDER BY mmsi, event_time ASC
                    LIMIT 15000
                    """,
                    [tv, tk, tv - timedelta(hours=24), bbox[1], bbox[3], bbox[0], bbox[2]],
                ).fetchall()
            finally:
                dcon.close()
            if not rows:
                continue
            by_mmsi: dict[str, list[tuple[datetime, float | None, int | None]]] = {}
            min_t = tv
            rec_cutoff = tv - timedelta(hours=2)
            rec_hits = 0
            prior_buckets: dict[int, int] = {}
            for mmsi, et, sog, nav, lat, lon in rows:
                if et is None:
                    continue
                dt_u = as_utc(et)
                if dt_u < min_t:
                    min_t = dt_u
                if dt_u >= rec_cutoff:
                    rec_hits += 1
                else:
                    b = int((rec_cutoff - dt_u).total_seconds() // 7200)
                    prior_buckets[b] = prior_buckets.get(b, 0) + 1
                by_mmsi.setdefault(str(mmsi), []).append(
                    (
                        dt_u,
                        float(sog) if sog is not None else None,
                        int(nav) if nav is not None else None,
                    )
                )
                semantic_records.append(
                    {
                        "mmsi": str(mmsi),
                        "event_time": dt_u,
                        "sog_kn": float(sog) if sog is not None else None,
                        "lat": float(lat) if lat is not None else None,
                        "lon": float(lon) if lon is not None else None,
                    }
                )
            recent_2h_count += rec_hits
            if prior_buckets:
                prior_2h_avg += sum(prior_buckets.values()) / len(prior_buckets)
            ds_days = round((tv - min_t).total_seconds() / 86400.0, 2)
            per_ds_days[ds] = ds_days
            baseline_days = max(baseline_days, ds_days)
            for _mmsi, pts in by_mmsi.items():
                if len(pts) >= 2:
                    max_gap_h = max(
                        (pts[i][0] - pts[i - 1][0]).total_seconds() / 3600.0
                        for i in range(1, len(pts))
                    )
                    if max_gap_h >= 4.0:
                        dark_gap_vessels += 1
                    sogs = [p[1] for p in pts if p[1] is not None]
                    if len(sogs) >= 2 and max(sogs) >= 6.0 and sogs[-1] < 1.0:
                        slowdown_vessels += 1
        except Exception:
            continue

    semantics = analyze_ais_semantics(semantic_records)
    warmup = baseline_days < 3.0
    dms = evaluate_dead_mans_switch(
        observed_count=float(recent_2h_count),
        baseline_mean=float(prior_2h_avg),
        collector_status="WARMUP" if warmup else "LIVE",
        min_baseline=15.0,
    )

    evasive_active = (
        len(ofac_keys) > 0
        or dark_gap_vessels >= 3
        or slowdown_vessels >= 4
        or int(semantics.get("sts_clusters") or 0) >= 2
        or int(semantics.get("sprint_escapes") or 0) >= 3
        or bool(dms.get("triggered"))
    )
    if dark_gap_vessels >= 3:
        ev_ids.append(f"ais:dark_gaps:{dark_gap_vessels}")
    if slowdown_vessels >= 4:
        ev_ids.append(f"ais:slowdowns:{slowdown_vessels}")
    if int(semantics.get("sts_clusters") or 0) >= 2:
        ev_ids.append(f"ais:sts_clusters:{semantics['sts_clusters']}")
    if dms.get("triggered"):
        ev_ids.append("ais:dead_mans_switch")

    return {
        "status": "WARMUP" if warmup else "LIVE",
        "historical_archive": "MISSING_HISTORICAL",
        "baseline_days": baseline_days,
        "per_dataset_baseline_days": per_ds_days,
        "warmup": warmup,
        "ofac_or_dark_count": len(ofac_keys),
        "dark_gap_vessels": dark_gap_vessels,
        "slowdown_vessels": slowdown_vessels,
        "semantics": semantics,
        "dead_mans_switch": dms,
        "evasive_active": evasive_active,
        "evidence_ids": ev_ids[:4],
    }


def evaluate_maritime_readings(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    t_v: datetime,
    t_k: datetime,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> tuple[list[SignalReading], dict[str, Any]]:
    """Emit unified `SignalReading` observations for the `MARITIME` domain."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    ais_sig = compute_ais_evasive_flags(conn, bbox=bbox, t_v=tv, t_k=tk, silver_dir=silver_dir)
    readings: list[SignalReading] = []

    b_days = float(ais_sig.get("baseline_days") or 0.0)
    b_mode = select_baseline_mode(b_days)
    status = ConnectorStatus.WARMUP if bool(ais_sig.get("warmup")) else ConnectorStatus.LIVE

    ofac_cnt = int(ais_sig.get("ofac_or_dark_count") or 0)
    if ofac_cnt > 0:
        ofac_eids = [e for e in (ais_sig.get("evidence_ids") or []) if e.startswith("alert:")]
        readings.append(
            SignalReading(
                connector_id="ofac_sdn",
                domain=DomainId.MARITIME,
                sub_signal="ofac_sdn_vessel",
                cadence=Cadence.MEDIUM_6_24H,
                role=SignalRole.CORROBORATOR,
                value=float(ofac_cnt),
                baseline_days=0.0,
                baseline_mode=BaselineMode.FLAT_14D,
                anomaly_score=0.78,
                direction=Direction.ESCALATING,
                status=ConnectorStatus.LIVE,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=ofac_eids[:4],
            )
        )

    dark_gaps = int(ais_sig.get("dark_gap_vessels") or 0)
    slowdowns = int(ais_sig.get("slowdown_vessels") or 0)
    if dark_gaps >= 3 or slowdowns >= 4:
        ev_id = f"ais:dark_gaps:{dark_gaps}" if dark_gaps >= 3 else f"ais:slowdowns:{slowdowns}"
        score = clamp_score(max(dark_gaps / 8.0, slowdowns / 10.0, 0.50))
        readings.append(
            SignalReading(
                connector_id="ais_positions",
                domain=DomainId.MARITIME,
                sub_signal="ais_dark_or_slowdown",
                cadence=Cadence.SLOW_DAYS,
                role=SignalRole.PRIMARY_VOTE,
                value=float(dark_gaps if dark_gaps >= 3 else slowdowns),
                baseline_days=b_days,
                baseline_mode=b_mode,
                anomaly_score=score,
                direction=Direction.ESCALATING,
                status=status,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=[ev_id],
            )
        )

    sem = ais_sig.get("semantics") or {}
    if int(sem.get("sts_clusters") or 0) >= 2:
        readings.append(
            SignalReading(
                connector_id="ais_positions",
                domain=DomainId.MARITIME,
                sub_signal="ais_sts_cluster",
                cadence=Cadence.SLOW_DAYS,
                role=SignalRole.CORROBORATOR,
                value=float(sem["sts_clusters"]),
                baseline_days=b_days,
                baseline_mode=b_mode,
                anomaly_score=clamp_score(min(0.85, 0.45 + 0.1 * int(sem["sts_clusters"]))),
                direction=Direction.ESCALATING,
                status=status,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=[f"ais:sts_clusters:{sem['sts_clusters']}"],
            )
        )

    dms = ais_sig.get("dead_mans_switch") or {}
    if dms.get("triggered"):
        readings.append(
            SignalReading(
                connector_id="ais_positions",
                domain=DomainId.MARITIME,
                sub_signal="DEAD_MANS_SWITCH",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.CORROBORATOR,
                value=float(dms.get("drop_ratio") or 0.0),
                baseline_days=b_days,
                baseline_mode=b_mode,
                anomaly_score=clamp_score(float(dms.get("drop_ratio") or 0.7)),
                direction=Direction.ESCALATING,
                status=status,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=["ais:dead_mans_switch"],
            )
        )

    return readings, ais_sig
