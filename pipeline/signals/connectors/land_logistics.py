"""LAND_LOGISTICS domain connector: schema & baseline evaluator for tabular webcam/queue counts.

Stores tabular counts only (`timestamp`, `aoi`, `count`, `queue_metric`) — zero video persisted.
Left `OPTIONAL_DISABLED` until verified ToS-compliant open DOT/port camera endpoints are enabled.
"""

from __future__ import annotations

from datetime import UTC, datetime

from pydantic import BaseModel, ConfigDict, Field

from pipeline.signals.baseline import clamp_score, compute_mean_std, compute_z_score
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


class TabularQueueObservation(BaseModel):
    """Privacy-safe tabular row emitted by future CPU/ONNX public-webcam counters."""

    model_config = ConfigDict(frozen=True)

    timestamp: datetime
    aoi: str
    vehicle_or_vessel_count: int = Field(ge=0)
    queue_metric: float = Field(ge=0.0)
    baseline_hour_dow: float = Field(default=0.0, ge=0.0)


def evaluate_queue_observations(
    obs: list[TabularQueueObservation],
    *,
    t_v: datetime,
    t_k: datetime,
) -> SignalReading:
    """Compute queue anomaly z-score from tabular observations (empty -> `OPTIONAL_DISABLED`)."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    eligible = [o for o in obs if as_utc(o.timestamp) <= tv]
    if len(eligible) < 2:
        return SignalReading(
            connector_id="land_queue_cams",
            domain=DomainId.LAND_LOGISTICS,
            sub_signal="tabular_queue_anomaly",
            cadence=Cadence.MEDIUM_6_24H,
            role=SignalRole.CORROBORATOR,
            baseline_days=0.0,
            baseline_mode=BaselineMode.FLAT_14D,
            anomaly_score=0.0,
            direction=Direction.NEUTRAL,
            status=ConnectorStatus.OPTIONAL_DISABLED,
            is_optional=True,
            event_time=tv,
            ingested_at=tk,
            missing_reason="NO_VERIFIED_PUBLIC_CAM_FEED_ENABLED",
        )
    latest = max(eligible, key=lambda o: as_utc(o.timestamp))
    hist = [float(o.queue_metric) for o in eligible[:-1]]
    mean, std = compute_mean_std(hist, min_std=1.0)
    z = compute_z_score(latest.queue_metric, mean, std, min_std=1.0)
    active = z >= 2.5
    return SignalReading(
        connector_id="land_queue_cams",
        domain=DomainId.LAND_LOGISTICS,
        sub_signal="tabular_queue_anomaly",
        cadence=Cadence.MEDIUM_6_24H,
        role=SignalRole.CORROBORATOR,
        value=latest.queue_metric,
        baseline_mean=mean,
        baseline_std=std,
        baseline_days=0.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=clamp_score(z / 5.0) if active else 0.0,
        direction=Direction.ESCALATING if active else Direction.NEUTRAL,
        status=ConnectorStatus.LIVE,
        is_optional=True,
        event_time=as_utc(latest.timestamp),
        ingested_at=tk,
    )


def build_land_disabled_reading() -> SignalReading:
    """Honest disabled status reading for `LAND_LOGISTICS`."""
    now = datetime.now(UTC)
    return SignalReading(
        connector_id="land_queue_cams",
        domain=DomainId.LAND_LOGISTICS,
        sub_signal="tabular_queue_anomaly",
        cadence=Cadence.MEDIUM_6_24H,
        role=SignalRole.CORROBORATOR,
        baseline_days=0.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=0.0,
        direction=Direction.NEUTRAL,
        status=ConnectorStatus.OPTIONAL_DISABLED,
        is_optional=True,
        event_time=now,
        ingested_at=now,
        missing_reason="OPTIONAL_DISABLED_PENDING_TOS_VERIFIED_CAM_LIST",
    )
