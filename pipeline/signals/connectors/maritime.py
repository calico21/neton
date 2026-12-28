"""MARITIME domain connectors: AIS dark gaps, slowdowns, Digitraffic Baltic, OFAC SDN."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import psycopg

from pipeline.signals.baseline import clamp_score, select_baseline_mode
from pipeline.signals.connectors._common import DEFAULT_SILVER_DIR, as_utc, parquet_glob
from pipeline.signals.contract import (
    BaselineMode,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)


def compute_ais_evasive_flags(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    t_v: datetime,
    t_k: datetime,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> dict[str, Any]:
    """Compute live AIS dark-gap, abnormal slowdown, & OFAC flags strictly <= (t_v, t_k)."""
    if len(bbox) != 4:
        return {
            "status": "NO_BBOX",
            "baseline_days": 0.0,
            "warmup": True,
            "ofac_or_dark_count": 0,
            "dark_gap_vessels": 0,
            "slowdown_vessels": 0,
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
    for ds in ("ais_positions", "digitraffic_ais"):
        glob_p = parquet_glob(silver_dir, ds)
        if not glob_p:
            continue
        try:
            dcon = duckdb.connect()
            try:
                rows = dcon.execute(
                    f"""
                    SELECT mmsi, event_time, sog_kn, nav_status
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
            for mmsi, et, sog, nav in rows:
                if et is None:
                    continue
                dt_u = as_utc(et)
                if dt_u < min_t:
                    min_t = dt_u
                by_mmsi.setdefault(str(mmsi), []).append(
                    (
                        dt_u,
                        float(sog) if sog is not None else None,
                        int(nav) if nav is not None else None,
                    )
                )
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

    warmup = baseline_days < 3.0
    evasive_active = len(ofac_keys) > 0 or dark_gap_vessels >= 3 or slowdown_vessels >= 4
    if dark_gap_vessels >= 3:
        ev_ids.append(f"ais:dark_gaps:{dark_gap_vessels}")
    if slowdown_vessels >= 4:
        ev_ids.append(f"ais:slowdowns:{slowdown_vessels}")

    return {
        "status": "WARMUP" if warmup else "LIVE",
        "historical_archive": "MISSING_HISTORICAL",
        "baseline_days": baseline_days,
        "per_dataset_baseline_days": per_ds_days,
        "warmup": warmup,
        "ofac_or_dark_count": len(ofac_keys),
        "dark_gap_vessels": dark_gap_vessels,
        "slowdown_vessels": slowdown_vessels,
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

    return readings, ais_sig
