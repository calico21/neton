"""ENVIRONMENTAL_GATE connectors: NOAA SWPC Kp geomagnetic filter (0 physical votes)."""

from __future__ import annotations

from datetime import datetime
from typing import Any

import psycopg

from pipeline.signals.baseline import clamp_score
from pipeline.signals.connectors._common import as_utc
from pipeline.signals.contract import (
    BaselineMode,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)

KP_STORM_THRESHOLD = 5.0


def query_latest_kp(cur: psycopg.Cursor[Any], t_v: datetime, t_k: datetime) -> float | None:
    """Return latest NOAA SWPC Kp index strictly <= (t_v, t_k)."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    cur.execute(
        """
        SELECT metadata->>'kp_index'
        FROM feed_items
        WHERE source_id = 'noaa_swpc'
          AND ingested_at <= %s
          AND (source_event_time IS NULL OR source_event_time <= %s)
        ORDER BY source_event_time DESC NULLS LAST, ingested_at DESC
        LIMIT 1
        """,
        (tk, tv),
    )
    row = cur.fetchone()
    if not row or row[0] is None:
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def build_space_weather_gate_reading(
    kp_index: float | None,
    *,
    t_v: datetime,
    t_k: datetime,
) -> SignalReading:
    """Build strict `ENVIRONMENTAL_GATE` reading (0 votes, never an alert domain)."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    if kp_index is None:
        return SignalReading(
            connector_id="space_weather",
            domain=DomainId.ENVIRONMENTAL_GATE,
            sub_signal="kp_geomagnetic_gate",
            cadence=Cadence.FILTER_GATE,
            role=SignalRole.FILTER_GATE,
            value=None,
            baseline_days=0.0,
            baseline_mode=BaselineMode.FLAT_14D,
            anomaly_score=0.0,
            direction=Direction.NEUTRAL,
            status=ConnectorStatus.WARMUP,
            event_time=tv,
            ingested_at=tk,
            missing_reason="NO_KP_SAMPLE_AT_TK",
        )
    return SignalReading(
        connector_id="space_weather",
        domain=DomainId.ENVIRONMENTAL_GATE,
        sub_signal="kp_geomagnetic_gate",
        cadence=Cadence.FILTER_GATE,
        role=SignalRole.FILTER_GATE,
        value=round(float(kp_index), 2),
        baseline_days=7.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=clamp_score(float(kp_index) / 9.0),
        direction=Direction.STAND_DOWN if kp_index >= KP_STORM_THRESHOLD else Direction.NEUTRAL,
        status=ConnectorStatus.LIVE,
        event_time=tv,
        ingested_at=tk,
    )
