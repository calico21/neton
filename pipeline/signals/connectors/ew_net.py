"""EW_NET domain connectors: Kp-gated GPSJam H3 GNSS interference & IODA/BGP outages."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import psycopg

from pipeline.signals.baseline import clamp_score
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

    return readings, ew_infra
