"""Unified declarative contract for Neton signal connectors and domain aggregation."""

from __future__ import annotations

from datetime import datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field


class DomainId(StrEnum):
    """Canonical intelligence domains and non-voting infrastructural roles."""

    # Physical / behavioral voting domains (extensible)
    AIR = "AIR"
    MARITIME = "MARITIME"
    EW_NET = "EW_NET"
    SAR_OPTICAL = "SAR_OPTICAL"
    MARKETS_BEHAVIOR = "MARKETS_BEHAVIOR"
    GEOPHYSICAL = "GEOPHYSICAL"
    ORBITAL = "ORBITAL"
    ENERGY_THERMAL = "ENERGY_THERMAL"
    LAND_LOGISTICS = "LAND_LOGISTICS"
    INSTITUTIONAL = "INSTITUTIONAL"
    # Non-voting / infrastructural roles (0 physical votes)
    CONTEXT = "CONTEXT"
    ENVIRONMENTAL_GATE = "ENVIRONMENTAL_GATE"


class Cadence(StrEnum):
    """Expected update cadence / latency class of a signal connector."""

    FAST_2_12H = "FAST_2_12H"
    MEDIUM_6_24H = "MEDIUM_6_24H"
    SLOW_DAYS = "SLOW_DAYS"
    CONTINUOUS_CONTEXT = "CONTINUOUS_CONTEXT"
    FILTER_GATE = "FILTER_GATE"


class SignalRole(StrEnum):
    """Voting role enforced by the domain aggregator."""

    PRIMARY_VOTE = "PRIMARY_VOTE"
    CORROBORATOR = "CORROBORATOR"
    CONTEXT_ONLY = "CONTEXT_ONLY"
    FILTER_GATE = "FILTER_GATE"


class Direction(StrEnum):
    """Directional polarity of a signal reading or domain assessment."""

    ESCALATING = "ESCALATING"
    NEUTRAL = "NEUTRAL"
    STAND_DOWN = "STAND_DOWN"


class ConnectorStatus(StrEnum):
    """Operational & calibration status of a connector or domain."""

    LIVE = "LIVE"
    WARMUP = "WARMUP"
    DEGRADED = "DEGRADED"
    AUTH_MISSING = "AUTH_MISSING"
    AUTH_INVALID = "AUTH_INVALID"
    OPTIONAL_DISABLED = "OPTIONAL_DISABLED"
    NOT_CONFIGURED = "NOT_CONFIGURED"


class BaselineMode(StrEnum):
    """Baseline estimation regime used to compute a reading's anomaly score."""

    FLAT_14D = "FLAT_14D"
    HOUR_OF_WEEK = "HOUR_OF_WEEK"
    HOUR_OF_WEEK_BACKFILL = "HOUR_OF_WEEK_BACKFILL"
    WARMUP_SHRINK = "WARMUP_SHRINK"


DomainCategory = Literal["voting", "context", "gate", "planned"]


class DomainSpec(BaseModel):
    """Declarative domain-level voting policy in the single source-of-truth registry."""

    model_config = ConfigDict(frozen=True)

    domain: DomainId
    display_name: str
    badge: str
    category: DomainCategory
    max_votes: int = Field(ge=0, le=1)
    can_trigger_high_alert: bool
    enabled: bool
    description: str
    planned_sources: tuple[str, ...] = ()


class ConnectorSpec(BaseModel):
    """Declarative connector metadata in the single source-of-truth registry."""

    model_config = ConfigDict(frozen=True)

    connector_id: str
    domain: DomainId
    role: SignalRole
    cadence: Cadence
    is_optional: bool
    enabled: bool
    min_baseline_days: float = Field(ge=0.0)
    scheduler_job: str | None = None
    circuit_breaker_threshold: int = Field(default=3, ge=1)
    ui_badge: str
    data_source: str
    label: str
    silver_dataset: str | None = None
    env_vars: tuple[str, ...] = ()
    module_name: str


class SignalReading(BaseModel):
    """Strict unified observation emitted by every Neton signal connector."""

    model_config = ConfigDict(frozen=True)

    connector_id: str
    domain: DomainId
    sub_signal: str
    cadence: Cadence
    role: SignalRole
    value: float | None = None
    baseline_mean: float | None = None
    baseline_std: float | None = None
    baseline_days: float = Field(default=0.0, ge=0.0)
    baseline_mode: BaselineMode = BaselineMode.WARMUP_SHRINK
    anomaly_score: float = Field(default=0.0, ge=0.0, le=1.0)
    direction: Direction = Direction.NEUTRAL
    status: ConnectorStatus
    is_optional: bool = False
    event_time: datetime | None = None
    ingested_at: datetime | None = None
    evidence_ids: list[str] = Field(default_factory=list)
    missing_reason: str | None = None


class DomainAssessment(BaseModel):
    """Anti-double-counting output produced by collapsing readings per domain."""

    model_config = ConfigDict(frozen=True)

    domain: DomainId
    vote_weight: int = Field(ge=0, le=1)
    active_vote: bool
    corroboration_count: int = Field(ge=0)
    domain_score: float = Field(ge=0.0, le=1.0)
    direction: Direction
    dominant_cadence: Cadence
    status: ConnectorStatus
    contributing_connectors: list[str] = Field(default_factory=list)
    evidence_ids: list[str] = Field(default_factory=list)


class AggregationResult(BaseModel):
    """Structured separation of voting domains, context signals, and environmental gates."""

    model_config = ConfigDict(frozen=True)

    voting_domains: list[DomainAssessment] = Field(default_factory=list)
    context_signals: list[SignalReading] = Field(default_factory=list)
    gate_status: dict[str, SignalReading] = Field(default_factory=dict)
    all_assessments: list[DomainAssessment] = Field(default_factory=list)
    active_voting_domain_ids: list[str] = Field(default_factory=list)
    active_physical_domain_ids: list[str] = Field(default_factory=list)
    fast_domain_ids: list[str] = Field(default_factory=list)
    slow_domain_ids: list[str] = Field(default_factory=list)
    stand_down_flags: list[str] = Field(default_factory=list)
    compound_airspace_closure: bool = False
    weather_explained_air: bool = False
    go_nogo_env: dict[str, Any] = Field(default_factory=dict)
    anti_echo_metrics: dict[str, Any] = Field(default_factory=dict)
    sequence_motifs: list[dict[str, Any]] = Field(default_factory=list)
