"""ENERGY_THERMAL domain connector: env-gated NASA FIRMS VIIRS parser (AUTH_MISSING when unset)."""

from __future__ import annotations

import csv
import io
import os
from datetime import UTC, datetime
from typing import Any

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


def has_firms_key() -> bool:
    """Return True when `FIRMS_MAP_KEY` is configured."""
    return bool(os.environ.get("FIRMS_MAP_KEY", "").strip())


def has_energy_api_keys() -> dict[str, bool]:
    """Check optional energy/gas API environment variables."""
    return {
        "FIRMS_MAP_KEY": has_firms_key(),
        "ENTSOE_TOKEN": bool(
            os.environ.get("ENTSOE_TOKEN", "").strip()
            or os.environ.get("ENTSOE_API_KEY", "").strip()
        ),
        "GIE_API_KEY": bool(os.environ.get("GIE_API_KEY", "").strip()),
        "EIA_API_KEY": bool(os.environ.get("EIA_API_KEY", "").strip()),
    }


def parse_firms_viirs_csv(csv_text: str, *, min_frp: float = 15.0) -> list[dict[str, Any]]:
    """Parse NASA FIRMS VIIRS area CSV rows into normalized thermal hotspot dicts."""
    reader = csv.DictReader(io.StringIO(csv_text or ""))
    out: list[dict[str, Any]] = []
    for row in reader:
        try:
            lat = float(row["latitude"])
            lon = float(row["longitude"])
            frp = float(row["frp"])
        except (KeyError, TypeError, ValueError):
            continue
        if frp < min_frp:
            continue
        out.append(
            {
                "lat": lat,
                "lon": lon,
                "frp": round(frp, 2),
                "confidence": str(row.get("confidence") or "").strip(),
                "acq_date": str(row.get("acq_date") or "").strip(),
                "acq_time": str(row.get("acq_time") or "").strip().zfill(4),
            }
        )
    return out


def build_firms_status_reading(
    *,
    hotspots: list[dict[str, Any]] | None = None,
    t_v: datetime | None = None,
    t_k: datetime | None = None,
) -> SignalReading:
    """Return honest `ENERGY_THERMAL` reading (`AUTH_MISSING` when `FIRMS_MAP_KEY` absent)."""
    now = as_utc(t_v or datetime.now(UTC))
    tk = as_utc(t_k or now)
    if not has_firms_key():
        return SignalReading(
            connector_id="nasa_firms",
            domain=DomainId.ENERGY_THERMAL,
            sub_signal="viirs_thermal_anomaly",
            cadence=Cadence.FAST_2_12H,
            role=SignalRole.PRIMARY_VOTE,
            baseline_days=0.0,
            baseline_mode=BaselineMode.FLAT_14D,
            anomaly_score=0.0,
            direction=Direction.NEUTRAL,
            status=ConnectorStatus.AUTH_MISSING,
            is_optional=True,
            event_time=now,
            ingested_at=tk,
            missing_reason="FIRMS_MAP_KEY not configured",
        )
    hits = hotspots or []
    score = clamp_score(min(0.90, 0.35 + 0.08 * len(hits))) if hits else 0.0
    return SignalReading(
        connector_id="nasa_firms",
        domain=DomainId.ENERGY_THERMAL,
        sub_signal="viirs_thermal_anomaly",
        cadence=Cadence.FAST_2_12H,
        role=SignalRole.PRIMARY_VOTE,
        value=float(len(hits)),
        baseline_days=0.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=score,
        direction=Direction.ESCALATING if len(hits) >= 2 else Direction.NEUTRAL,
        status=ConnectorStatus.LIVE,
        is_optional=True,
        event_time=now,
        ingested_at=tk,
        evidence_ids=[f"firms:{h['acq_date']}:{h['acq_time']}" for h in hits[:4]],
    )
