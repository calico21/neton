"""Strict Pydantic v2 contracts for Neton v4 — OMNISCIENCE.

All timestamps MUST be timezone-aware UTC. All cross-domain causal edges forbid
generic ``RELATED_TO``. Bitemporal visibility follows exact half-open intervals:
``valid_from <= t_v < valid_to AND ingested_at <= t_k < retracted_at``.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_HALF_OPEN_INF_MAX = datetime.max.replace(tzinfo=UTC)


def require_utc(dt: datetime | None, *, field_name: str = "timestamp") -> datetime | None:
    """Validate that a datetime is timezone-aware and normalize it to UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError(f"{field_name} must be timezone-aware UTC (naive datetime rejected)")
    return dt.astimezone(UTC)


def is_active_bitemporal(
    valid_from: datetime,
    valid_to: datetime | None,
    ingested_at: datetime,
    retracted_at: datetime | None,
    *,
    t_v: datetime,
    t_k: datetime,
) -> bool:
    """Return True iff record is active at bitemporal slice ``(t_v, t_k)``.

    Enforces ``valid_from <= t_v < valid_to AND ingested_at <= t_k < retracted_at``.
    ``None`` upper bounds represent ``+infinity`` (still valid / never retracted).
    """
    vf = require_utc(valid_from, field_name="valid_from")
    vt = require_utc(valid_to, field_name="valid_to")
    ia = require_utc(ingested_at, field_name="ingested_at")
    ra = require_utc(retracted_at, field_name="retracted_at")
    tv = require_utc(t_v, field_name="t_v")
    tk = require_utc(t_k, field_name="t_k")
    assert vf is not None and ia is not None and tv is not None and tk is not None
    upper_v = vt if vt is not None else _HALF_OPEN_INF_MAX
    upper_k = ra if ra is not None else _HALF_OPEN_INF_MAX
    return (vf <= tv < upper_v) and (ia <= tk < upper_k)


class ObjectType(StrEnum):
    VESSEL = "Vessel"
    AIRCRAFT = "Aircraft"
    FACILITY = "Facility"
    CHOKEPOINT = "Chokepoint"
    ASN = "ASN"
    SATELLITE = "Satellite"
    ORGANIZATION = "Organization"
    MARKET_INSTRUMENT = "MarketInstrument"
    EVENT = "Event"
    HYPOTHESIS = "Hypothesis"


class HardIdScheme(StrEnum):
    LEI = "LEI"
    FIGI = "FIGI"
    ISIN = "ISIN"
    CIK = "CIK"
    IMO = "IMO"
    MMSI = "MMSI"
    ICAO24 = "ICAO24"
    ASN = "ASN"
    UN_LOCODE = "UN_LOCODE"
    QID = "QID"


class CausalChannel(StrEnum):
    SUPPLY_VOLUME = "supply_volume"
    INPUT_COST = "input_cost"
    REVENUE_DEMAND = "revenue_demand"
    REGULATORY_ACCESS = "regulatory_access"
    LIQUIDITY_FUNDING = "liquidity_funding"
    PHYSICAL_PROXIMITY = "physical_proximity"
    EPISTEMIC = "epistemic"
    CONTRADICTS = "CONTRADICTS"


class EscalationState(StrEnum):
    S0_PEACE_BASELINE = "S0_PEACE_BASELINE"
    S1_LOGISTICS_STAGING = "S1_LOGISTICS_STAGING"
    S2_SHAPING_EW_ISR = "S2_SHAPING_EW_ISR"
    S3_IMMINENT_EXECUTION = "S3_IMMINENT_EXECUTION"
    S4_BLUFF_DEESCALATION = "S4_BLUFF_DEESCALATION"


ALL_ESCALATION_STATES: tuple[str, ...] = tuple(s.value for s in EscalationState)


class BackfillMode(StrEnum):
    LIVE = "LIVE"
    RETROSPECTIVE_WARMUP = "RETROSPECTIVE_WARMUP"


class FeatureCoverage(StrEnum):
    OBSERVED = "OBSERVED"
    MISSING_HISTORICAL = "MISSING_HISTORICAL"
    DEGRADED = "DEGRADED"


class KinematicAnomalyType(StrEnum):
    TANKER_RACETRACK = "TANKER_RACETRACK"
    ISR_LOITER_ORBIT = "ISR_LOITER_ORBIT"
    STRATEGIC_AIRBRIDGE_SURGE = "STRATEGIC_AIRBRIDGE_SURGE"
    KINEMATIC_GPS_SPOOFING = "KINEMATIC_GPS_SPOOFING"
    AIS_DARK_GAP = "AIS_DARK_GAP"
    STS_RENDEZVOUS = "STS_RENDEZVOUS"
    CHOKEPOINT_QUEUE_ANOMALY = "CHOKEPOINT_QUEUE_ANOMALY"
    ORBITAL_MANEUVER_DELTA_V = "ORBITAL_MANEUVER_DELTA_V"


class HypothesisCode(StrEnum):
    H1_KINETIC_ESCALATION = "H1_KINETIC_ESCALATION"
    H2_COERCIVE_BLUFF = "H2_COERCIVE_BLUFF"
    H3_BENIGN_NULL = "H3_BENIGN_NULL"


class ExperimentStatus(StrEnum):
    PROMOTED_DEFAULT = "PROMOTED_DEFAULT"
    BENCHMARK_ARM = "BENCHMARK_ARM"
    REJECTED_BY_ABLATION = "REJECTED_BY_ABLATION"
    INSUFFICIENT_SAMPLE = "INSUFFICIENT_SAMPLE"


class BronzeArtifactRef(BaseModel):
    """Immutable content-addressed Bronze artifact reference."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    artifact_id: str = Field(min_length=64, max_length=64)
    source_id: str = Field(min_length=1, max_length=128)
    uri: str = Field(min_length=1)
    fetched_at_utc: datetime
    content_type: str = Field(default="application/octet-stream", min_length=1)
    zstd_path: str = Field(min_length=1)
    byte_len: int = Field(ge=0)
    headers_json: dict[str, str] = Field(default_factory=dict)
    backfill_mode: BackfillMode = BackfillMode.LIVE

    @field_validator("artifact_id")
    @classmethod
    def _val_sha256(cls, v: str) -> str:
        low = v.strip().lower()
        if not _SHA256_RE.match(low):
            raise ValueError(f"artifact_id must be 64-char lowercase hex SHA-256, got {v!r}")
        return low

    @field_validator("fetched_at_utc")
    @classmethod
    def _val_fetched_utc(cls, v: datetime) -> datetime:
        out = require_utc(v, field_name="fetched_at_utc")
        assert out is not None
        return out


class CanonicalEntity(BaseModel):
    """Canonical bitemporal intelligence entity with hard identifiers and H3 indices."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    entity_id: str = Field(min_length=1, max_length=128)
    object_type: ObjectType
    canonical_name: str = Field(min_length=1, max_length=256)
    hard_ids: dict[str, str] = Field(default_factory=dict)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    h3_res3: int | None = None
    h3_res4: int | None = None
    h3_res5: int | None = None
    h3_res6: int | None = None
    h3_res7: int | None = None
    geo_precision: str = Field(default="unknown", max_length=64)
    valid_from: datetime
    valid_to: datetime | None = None
    ingested_at: datetime
    retracted_at: datetime | None = None
    provenance_artifact_id: str = Field(min_length=64, max_length=64)
    provenance_span_hash: str = Field(default="", max_length=64)
    attributes: dict[str, Any] = Field(default_factory=dict)

    @field_validator("hard_ids")
    @classmethod
    def _val_hard_ids(cls, v: dict[str, str]) -> dict[str, str]:
        valid_schemes = {s.value for s in HardIdScheme}
        out: dict[str, str] = {}
        for k, val in v.items():
            ku = str(k).strip().upper()
            if ku not in valid_schemes:
                raise ValueError(
                    f"Unknown hard_id scheme {k!r}; allowed={sorted(valid_schemes)}"
                )
            sv = str(val).strip()
            if not sv:
                raise ValueError(f"Empty value for hard_id scheme {ku}")
            out[ku] = sv
        return out

    @field_validator("provenance_artifact_id")
    @classmethod
    def _val_art(cls, v: str) -> str:
        low = v.strip().lower()
        if not _SHA256_RE.match(low):
            raise ValueError("provenance_artifact_id must be 64-char hex SHA-256")
        return low

    @field_validator("valid_from", "valid_to", "ingested_at", "retracted_at")
    @classmethod
    def _val_times(cls, v: datetime | None) -> datetime | None:
        return require_utc(v, field_name="entity_timestamp")

    @model_validator(mode="after")
    def _val_intervals(self) -> CanonicalEntity:
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            raise ValueError("valid_to must be strictly greater than valid_from")
        if self.retracted_at is not None and self.retracted_at < self.ingested_at:
            raise ValueError("retracted_at must be >= ingested_at")
        return self


class TemporalAssertion(BaseModel):
    """Bitemporal fact/assertion anchored to an immutable Bronze artifact span."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    assertion_id: str = Field(min_length=1, max_length=128)
    subject_entity_id: str = Field(min_length=1, max_length=128)
    predicate: str = Field(min_length=1, max_length=128)
    object_value: str | None = None
    object_entity_id: str | None = Field(default=None, max_length=128)
    confidence: float = Field(ge=0.0, le=1.0)
    valid_from: datetime
    valid_to: datetime | None = None
    ingested_at: datetime
    retracted_at: datetime | None = None
    artifact_id: str = Field(min_length=64, max_length=64)
    provenance_span_hash: str = Field(min_length=8, max_length=64)
    verbatim_quote: str = Field(default="", max_length=2000)
    h3_res3: int | None = None
    h3_res4: int | None = None
    h3_res5: int | None = None
    h3_res6: int | None = None
    h3_res7: int | None = None
    backfill_mode: BackfillMode = BackfillMode.LIVE

    @field_validator("artifact_id")
    @classmethod
    def _val_art(cls, v: str) -> str:
        low = v.strip().lower()
        if not _SHA256_RE.match(low):
            raise ValueError("artifact_id must be 64-char hex SHA-256")
        return low

    @field_validator("valid_from", "valid_to", "ingested_at", "retracted_at")
    @classmethod
    def _val_times(cls, v: datetime | None) -> datetime | None:
        return require_utc(v, field_name="assertion_timestamp")

    @model_validator(mode="after")
    def _val_intervals(self) -> TemporalAssertion:
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            raise ValueError("valid_to must be strictly greater than valid_from")
        if self.retracted_at is not None and self.retracted_at < self.ingested_at:
            raise ValueError("retracted_at must be >= ingested_at")
        if self.object_value is None and self.object_entity_id is None:
            raise ValueError("Either object_value or object_entity_id must be provided")
        return self


class TypedCausalEdge(BaseModel):
    """Typed directed causal edge for multi-channel damped Leontief propagation.

    Strictly forbids generic ``RELATED_TO``.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    edge_id: str = Field(min_length=1, max_length=128)
    src_entity_id: str = Field(min_length=1, max_length=128)
    dst_entity_id: str = Field(min_length=1, max_length=128)
    channel: CausalChannel
    weight: float
    slack_buffer_B: float = Field(default=0.0, ge=0.0)
    substitutability_sigma: float = Field(default=0.5, ge=0.0, le=1.0)
    half_life_hours: float = Field(default=168.0, gt=0.0)
    branch_id: str | None = Field(default=None, max_length=128)
    valid_from: datetime
    valid_to: datetime | None = None
    ingested_at: datetime
    retracted_at: datetime | None = None
    artifact_id: str = Field(min_length=64, max_length=64)
    provenance_span_hash: str = Field(default="", max_length=64)

    @field_validator("channel", mode="before")
    @classmethod
    def _reject_related_to(cls, v: Any) -> Any:
        if isinstance(v, str) and v.strip().upper() == "RELATED_TO":
            raise ValueError("Generic edge channel 'RELATED_TO' is strictly forbidden")
        return v

    @field_validator("artifact_id")
    @classmethod
    def _val_art(cls, v: str) -> str:
        low = v.strip().lower()
        if not _SHA256_RE.match(low):
            raise ValueError("artifact_id must be 64-char hex SHA-256")
        return low

    @field_validator("valid_from", "valid_to", "ingested_at", "retracted_at")
    @classmethod
    def _val_times(cls, v: datetime | None) -> datetime | None:
        return require_utc(v, field_name="edge_timestamp")

    @model_validator(mode="after")
    def _val_intervals(self) -> TypedCausalEdge:
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            raise ValueError("valid_to must be strictly greater than valid_from")
        if self.retracted_at is not None and self.retracted_at < self.ingested_at:
            raise ValueError("retracted_at must be >= ingested_at")
        return self


class KinematicAnomaly(BaseModel):
    """Track-level aerospace, maritime, or orbital kinematic anomaly."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    anomaly_id: str = Field(min_length=1, max_length=128)
    anomaly_type: KinematicAnomalyType
    aoi_id: str = Field(min_length=1, max_length=128)
    track_id: str = Field(min_length=1, max_length=128)
    severity: float = Field(ge=0.0, le=1.0)
    event_time: datetime
    ingested_at: datetime
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    h3_res5: int | None = None
    metrics: dict[str, Any] = Field(default_factory=dict)
    artifact_id: str = Field(default="", max_length=64)
    backfill_mode: BackfillMode = BackfillMode.LIVE

    @field_validator("event_time", "ingested_at")
    @classmethod
    def _val_times(cls, v: datetime) -> datetime:
        out = require_utc(v, field_name="kinematic_timestamp")
        assert out is not None
        return out


class DarkVesselDetection(BaseModel):
    """SAR CA-CFAR bright-target detection subtracted against dead-reckoned AIS."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    detection_id: str = Field(min_length=1, max_length=128)
    scene_id: str = Field(min_length=1, max_length=256)
    aoi_id: str = Field(min_length=1, max_length=128)
    orbit_state: Literal["ascending", "descending"]
    relative_orbit: int = Field(ge=0)
    sensing_time: datetime
    ingested_at: datetime
    total_cfar_targets: int = Field(ge=0)
    matched_ais_targets: int = Field(ge=0)
    dark_vessel_excess: int = Field(ge=0)
    h3_res5_cells: list[str] = Field(default_factory=list)
    rcs_anomaly_db: float | None = None
    artifact_id: str = Field(default="", max_length=64)
    backfill_mode: BackfillMode = BackfillMode.LIVE

    @field_validator("sensing_time", "ingested_at")
    @classmethod
    def _val_times(cls, v: datetime) -> datetime:
        out = require_utc(v, field_name="sar_timestamp")
        assert out is not None
        return out


class OrbitalOverpass(BaseModel):
    """SGP4-propagated reconnaissance/EO/SAR overpass window over a tracked AOI."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    overpass_id: str = Field(min_length=1, max_length=128)
    norad_id: int = Field(ge=1)
    sat_name: str = Field(min_length=1, max_length=128)
    constellation: str = Field(min_length=1, max_length=64)
    aoi_id: str = Field(min_length=1, max_length=128)
    aos_utc: datetime
    tca_utc: datetime
    los_utc: datetime
    off_nadir_deg: float = Field(ge=0.0, le=90.0)
    maneuver_detected: bool = False
    delta_a_km: float | None = None
    delta_i_deg: float | None = None
    delta_e: float | None = None
    ingested_at: datetime

    @field_validator("aos_utc", "tca_utc", "los_utc", "ingested_at")
    @classmethod
    def _val_times(cls, v: datetime) -> datetime:
        out = require_utc(v, field_name="orbital_timestamp")
        assert out is not None
        return out


class StateSpacePosterior(BaseModel):
    """Continuous-time stochastic world-model posterior at ``(t_v, t_k)``."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    posterior_id: str = Field(min_length=1, max_length=128)
    aoi_id: str = Field(min_length=1, max_length=128)
    t_v: datetime
    t_k: datetime
    bocpd_cp_prob: float = Field(ge=0.0, le=1.0)
    bocpd_run_length_map: int = Field(ge=0)
    hawkes_intensity: float = Field(ge=0.0)
    hawkes_branching_ratio: float = Field(ge=0.0)
    hmm_state_probs: dict[str, float]
    dominant_state: EscalationState
    p_point: float = Field(ge=0.0, le=1.0)
    conformal_interval_low: float = Field(ge=0.0, le=1.0)
    conformal_interval_high: float = Field(ge=0.0, le=1.0)
    contradiction_entropy_H: float = Field(ge=0.0)
    voting_domains_active: int = Field(ge=0)
    data_coverage_tag: str = Field(min_length=1, max_length=64)
    evidence_ids: list[str] = Field(default_factory=list)

    @field_validator("t_v", "t_k")
    @classmethod
    def _val_times(cls, v: datetime) -> datetime:
        out = require_utc(v, field_name="posterior_timestamp")
        assert out is not None
        return out

    @model_validator(mode="after")
    def _val_probs(self) -> StateSpacePosterior:
        missing = [s for s in ALL_ESCALATION_STATES if s not in self.hmm_state_probs]
        if missing:
            raise ValueError(f"hmm_state_probs missing required states: {missing}")
        total = sum(self.hmm_state_probs[s] for s in ALL_ESCALATION_STATES)
        if abs(total - 1.0) > 1e-4:
            raise ValueError(f"hmm_state_probs must sum to 1.0 ± 1e-4, got {total:.6f}")
        if self.conformal_interval_high < self.conformal_interval_low:
            raise ValueError("conformal_interval_high must be >= conformal_interval_low")
        return self


class ACHHypothesis(BaseModel):
    """Single structured hypothesis row inside an ACH dossier."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    hypothesis_code: HypothesisCode
    summary: str = Field(min_length=1, max_length=1200)
    supporting_evidence_ids: list[str] = Field(default_factory=list)
    contradicting_evidence_ids: list[str] = Field(default_factory=list)
    falsifying_observables_next_6h_24h: list[str] = Field(default_factory=list)


class HypothesisDossier(BaseModel):
    """Quote-verified Analysis of Competing Hypotheses (ACH) dossier."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    dossier_id: str = Field(min_length=1, max_length=128)
    aoi_id: str = Field(min_length=1, max_length=128)
    t_v: datetime
    t_k: datetime
    posterior_id: str = Field(min_length=1, max_length=128)
    hypotheses: list[ACHHypothesis]
    strongest_benign_counterargument: str = Field(min_length=1, max_length=1200)
    verified_evidence_ids: list[str] = Field(default_factory=list)
    verified_quotes: list[dict[str, Any]] = Field(default_factory=list)
    disconfirming_observables: list[str] = Field(default_factory=list)
    model_id: str = Field(min_length=1, max_length=128)
    grounding_rejection_rate: float = Field(default=0.0, ge=0.0, le=1.0)

    @field_validator("t_v", "t_k")
    @classmethod
    def _val_times(cls, v: datetime) -> datetime:
        out = require_utc(v, field_name="dossier_timestamp")
        assert out is not None
        return out

    @model_validator(mode="after")
    def _val_all_hypotheses(self) -> HypothesisDossier:
        codes = {h.hypothesis_code for h in self.hypotheses}
        required = {
            HypothesisCode.H1_KINETIC_ESCALATION,
            HypothesisCode.H2_COERCIVE_BLUFF,
            HypothesisCode.H3_BENIGN_NULL,
        }
        if not required.issubset(codes):
            missing = sorted(c.value for c in required - codes)
            raise ValueError(f"HypothesisDossier must include H1/H2/H3; missing {missing}")
        return self


class ExperimentRecord(BaseModel):
    """Immutable quantitative experiment trial record for PSR/DSR accounting."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    experiment_id: str = Field(min_length=1, max_length=128)
    created_at_utc: datetime
    git_hash: str = Field(min_length=1, max_length=64)
    arm_name: str = Field(min_length=1, max_length=64)
    model_family: str = Field(min_length=1, max_length=64)
    target_name: str = Field(min_length=1, max_length=128)
    feature_list: list[str] = Field(default_factory=list)
    hyperparams_json: dict[str, Any] = Field(default_factory=dict)
    n_folds: int = Field(ge=0)
    n_episodes: int = Field(ge=0)
    n_trials_cumulative: int = Field(ge=1)
    roc_auc: float | None = None
    pr_auc: float | None = None
    brier_score: float | None = None
    bss: float | None = None
    log_loss: float | None = None
    conformal_coverage: float | None = None
    net_sharpe: float | None = None
    sortino: float | None = None
    calmar: float | None = None
    max_drawdown: float | None = None
    psr: float | None = None
    dsr: float | None = None
    status: ExperimentStatus
    notes: str = ""

    @field_validator("created_at_utc")
    @classmethod
    def _val_created(cls, v: datetime) -> datetime:
        out = require_utc(v, field_name="created_at_utc")
        assert out is not None
        return out
