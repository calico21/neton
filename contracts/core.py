"""Core Pydantic v2 data contracts for Neton (Phase 0).

All datetimes must be timezone-aware and normalized to UTC.
All H3 cell indices are signed 64-bit integers matching PostgreSQL BIGINT.
Zero financial/trading concepts.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated, Any, Literal
from uuid import UUID

import h3
import yaml
from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

Sha256Hex = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
IdentifierSlug = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9_-]{1,63}$")]

RecordKind = Literal["assert", "supersede", "retract"]
KnowledgeMode = Literal["live", "backfill_synthetic_tk"]
ArtifactKnowledgeMode = Literal["live", "backfill_synthetic_tk", "static_reference"]
CompressionKind = Literal["zstd", "none"]
TimePrecision = Literal["exact", "minute", "hour", "day", "unknown"]
GeoPrecision = Literal["point", "admin2", "admin1", "country", "centroid_fallback", "unknown"]

EventType = Literal[
    "earthquake",
    "thermal_anomaly",
    "wildfire",
    "weather_alert",
    "grid_outage",
    "news_incident",
    "conflict_event",
    "advisory",
    "ais_anomaly",
    "adsb_anomaly",
    "vessel_detection_sar",
    "dark_vessel_candidate",
    "spill_candidate_sar",
    "ccd_change_sar",
    "cyber_kev",
    "internet_outage",
    "port_congestion",
    "sanctions_notice",
]

# Explicit typed relations only — generic RELATED_TO is intentionally forbidden.
RelationType = Literal[
    "spatiotemporal_cooccurrence",
    "corroborates",
    "contradicts",
    "same_incident_cluster",
    "vessel_match_sar",
    "dark_vessel_candidate",
    "infrastructure_exposure",
    "downstream_disruption",
    "narrative_reference",
    "cyber_infra_overlap",
]


def _ensure_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        raise ValueError(
            "Timestamp must be timezone-aware (UTC required); naive datetimes rejected"
        )
    return value.astimezone(UTC)


def _ensure_utc_optional(value: datetime | None) -> datetime | None:
    if value is None:
        return None
    return _ensure_utc(value)


class NetonModel(BaseModel):
    """Strict immutable base model."""

    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=True)


class H3Cells(NetonModel):
    """Multi-resolution Uber H3 BIGINT cell indices (resolutions 3 through 7)."""

    h3_r3: int = Field(gt=0)
    h3_r4: int = Field(gt=0)
    h3_r5: int = Field(gt=0)
    h3_r6: int = Field(gt=0)
    h3_r7: int = Field(gt=0)


def compute_h3_cells(lat: float, lon: float) -> H3Cells:
    """Deterministically compute signed 64-bit H3 indices (r3..r7) from WGS-84 lat/lon."""
    if not (-90.0 <= lat <= 90.0):
        raise ValueError(f"Latitude out of WGS-84 range: {lat}")
    if not (-180.0 <= lon <= 180.0):
        raise ValueError(f"Longitude out of WGS-84 range: {lon}")
    return H3Cells(
        h3_r3=h3.str_to_int(h3.latlng_to_cell(lat, lon, 3)),
        h3_r4=h3.str_to_int(h3.latlng_to_cell(lat, lon, 4)),
        h3_r5=h3.str_to_int(h3.latlng_to_cell(lat, lon, 5)),
        h3_r6=h3.str_to_int(h3.latlng_to_cell(lat, lon, 6)),
        h3_r7=h3.str_to_int(h3.latlng_to_cell(lat, lon, 7)),
    )


class ArtifactRef(NetonModel):
    """Immutable Bronze payload reference keyed by uncompressed SHA-256."""

    artifact_id: Sha256Hex
    source_id: IdentifierSlug
    uri: str = Field(min_length=1)
    storage_relpath: str = Field(min_length=1)
    compression: CompressionKind = "zstd"
    content_type: str = Field(min_length=1)
    raw_size_bytes: int = Field(ge=0)
    stored_size_bytes: int = Field(ge=0)
    stored_sha256: Sha256Hex
    fetch_headers: dict[str, str] = Field(default_factory=dict)
    fetched_at: datetime
    knowledge_mode: ArtifactKnowledgeMode = "live"

    _val_fetched_at = field_validator("fetched_at")(_ensure_utc)


class AoiKeyNode(NetonModel):
    """Named static anchor inside an AOI config."""

    name: str = Field(min_length=1)
    kind: str = Field(min_length=1)
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    unlocode: str | None = None
    icao: str | None = None


class AoiConfig(NetonModel):
    """Declarative Area-of-Interest entry from configs/aois.yaml."""

    aoi_id: IdentifierSlug
    name: str = Field(min_length=1)
    status: Literal["active", "planned", "archived"]
    priority: int = Field(ge=1)
    description: str = ""
    bbox: tuple[float, float, float, float]
    h3_cover_resolution: int = Field(ge=3, le=7)
    max_sar_tile_mb: int = Field(ge=1, le=1024)
    sar_enabled: bool = False
    enabled_layers: tuple[str, ...] = ()
    key_nodes: tuple[AoiKeyNode, ...] = ()

    @model_validator(mode="after")
    def _validate_bbox(self) -> AoiConfig:
        min_lon, min_lat, max_lon, max_lat = self.bbox
        if not (-180.0 <= min_lon < max_lon <= 180.0):
            raise ValueError(f"Invalid bbox longitude bounds: {self.bbox}")
        if not (-90.0 <= min_lat < max_lat <= 90.0):
            raise ValueError(f"Invalid bbox latitude bounds: {self.bbox}")
        return self


def load_aoi_configs(path: Path) -> tuple[AoiConfig, ...]:
    """Load and strictly validate declarative AOIs from YAML."""
    raw = yaml.safe_load(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict) or not isinstance(raw.get("aois"), list):
        raise ValueError(f"Malformed AOI config at {path}: expected top-level 'aois' list")
    return tuple(AoiConfig.model_validate(entry) for entry in raw["aois"])


class WorldEvent(NetonModel):
    """Normalized bitemporal world event with full Bronze provenance."""

    id: UUID | None = None
    logical_key: str = Field(min_length=1)
    revision_no: int = Field(ge=1, default=1)
    record_kind: RecordKind = "assert"
    supersedes_id: UUID | None = None
    source_id: IdentifierSlug
    source_record_id: str = Field(min_length=1)
    aoi_id: IdentifierSlug | None = None
    entity_id: UUID | None = None
    cluster_key: str | None = None
    event_type: EventType
    severity: int | None = Field(default=None, ge=0, le=100)
    confidence: float | None = Field(default=None, ge=0.0, le=1.0)
    event_time: datetime
    source_event_time: str | None = None
    time_precision: TimePrecision = "unknown"
    valid_from: datetime
    valid_to: datetime | None = None
    ingested_at: datetime
    knowledge_mode: KnowledgeMode = "live"
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    geo_precision: GeoPrecision = "unknown"
    geo_radius_m: float | None = Field(default=None, ge=0.0)
    h3: H3Cells | None = None
    summary: str | None = None
    payload: dict[str, Any] = Field(default_factory=dict)
    artifact_id: Sha256Hex
    provenance_locator: dict[str, Any] = Field(min_length=1)

    _val_event_time = field_validator("event_time")(_ensure_utc)
    _val_valid_from = field_validator("valid_from")(_ensure_utc)
    _val_valid_to = field_validator("valid_to")(_ensure_utc_optional)
    _val_ingested_at = field_validator("ingested_at")(_ensure_utc)

    @model_validator(mode="after")
    def _validate_invariants(self) -> WorldEvent:
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            raise ValueError(
                "valid_to must be strictly greater than valid_from ([) half-open range)"
            )
        if (self.lat is None) != (self.lon is None):
            raise ValueError("lat and lon must both be set or both be None")
        if self.lat is None and self.h3 is not None:
            raise ValueError("h3 cells cannot be populated when lat/lon are None")
        if self.record_kind == "assert" and (
            self.revision_no != 1 or self.supersedes_id is not None
        ):
            raise ValueError("assert records require revision_no=1 and supersedes_id=None")
        if self.record_kind in ("supersede", "retract") and (
            self.revision_no < 2 or self.supersedes_id is None
        ):
            raise ValueError("supersede/retract records require revision_no>=2 and supersedes_id")
        return self


class EventCluster(NetonModel):
    """Anti-echo incident cluster deduplicating repeated news/advisory reports."""

    id: UUID | None = None
    logical_key: str = Field(min_length=1)
    revision_no: int = Field(ge=1, default=1)
    record_kind: RecordKind = "assert"
    supersedes_id: UUID | None = None
    aoi_id: IdentifierSlug | None = None
    cluster_title: str = Field(min_length=1)
    method_version: str = Field(min_length=1)
    member_count: int = Field(ge=0, default=1)
    unique_source_count: int = Field(ge=0, default=1)
    representative_lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    representative_lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    h3_r3: int | None = Field(default=None, gt=0)
    h3_r5: int | None = Field(default=None, gt=0)
    valid_from: datetime
    valid_to: datetime | None = None
    artifact_id: Sha256Hex
    provenance_locator: dict[str, Any] = Field(min_length=1)
    ingested_at: datetime

    _val_valid_from = field_validator("valid_from")(_ensure_utc)
    _val_valid_to = field_validator("valid_to")(_ensure_utc_optional)
    _val_ingested_at = field_validator("ingested_at")(_ensure_utc)

    @model_validator(mode="after")
    def _validate_invariants(self) -> EventCluster:
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            raise ValueError("valid_to must be strictly greater than valid_from")
        if self.unique_source_count > self.member_count:
            raise ValueError("unique_source_count cannot exceed member_count")
        if (self.representative_lat is None) != (self.representative_lon is None):
            raise ValueError("representative_lat and representative_lon must both be set or None")
        if self.record_kind == "assert" and (
            self.revision_no != 1 or self.supersedes_id is not None
        ):
            raise ValueError("assert records require revision_no=1 and supersedes_id=None")
        if self.record_kind in ("supersede", "retract") and (
            self.revision_no < 2 or self.supersedes_id is None
        ):
            raise ValueError("supersede/retract records require revision_no>=2 and supersedes_id")
        return self


class EventLink(NetonModel):
    """Typed cross-domain relationship edge between two immutable event revisions."""

    id: UUID | None = None
    logical_key: str = Field(min_length=1)
    revision_no: int = Field(ge=1, default=1)
    record_kind: RecordKind = "assert"
    supersedes_id: UUID | None = None
    src_event_id: UUID
    dst_event_id: UUID
    relation_type: RelationType
    score: float = Field(ge=0.0, le=1.0)
    method_version: str = Field(min_length=1)
    valid_from: datetime
    valid_to: datetime | None = None
    ingested_at: datetime
    artifact_id: Sha256Hex
    evidence: dict[str, Any] = Field(min_length=1)

    _val_valid_from = field_validator("valid_from")(_ensure_utc)
    _val_valid_to = field_validator("valid_to")(_ensure_utc_optional)
    _val_ingested_at = field_validator("ingested_at")(_ensure_utc)

    @model_validator(mode="after")
    def _validate_invariants(self) -> EventLink:
        if self.src_event_id == self.dst_event_id:
            raise ValueError("Self-loop event links are forbidden")
        if self.valid_to is not None and self.valid_to <= self.valid_from:
            raise ValueError("valid_to must be strictly greater than valid_from")
        if self.record_kind == "assert" and (
            self.revision_no != 1 or self.supersedes_id is not None
        ):
            raise ValueError("assert records require revision_no=1 and supersedes_id=None")
        if self.record_kind in ("supersede", "retract") and (
            self.revision_no < 2 or self.supersedes_id is None
        ):
            raise ValueError("supersede/retract records require revision_no>=2 and supersedes_id")
        return self


class ReplayQuery(NetonModel):
    """Dual-time point-in-time query G(T_v, T_k) for UI replay and ML feature extraction."""

    t_v: datetime
    t_k: datetime
    aoi_id: IdentifierSlug | None = None
    event_types: tuple[EventType, ...] | None = None
    include_links: bool = True

    _val_t_v = field_validator("t_v")(_ensure_utc)
    _val_t_k = field_validator("t_k")(_ensure_utc)


class GlobeSnapshot(NetonModel):
    """Deterministic point-in-time snapshot serialized for Deck.gl API and replay checks."""

    t_v: datetime
    t_k: datetime
    aoi_id: IdentifierSlug | None = None
    events: tuple[WorldEvent, ...] = ()
    links: tuple[EventLink, ...] = ()

    _val_t_v = field_validator("t_v")(_ensure_utc)
    _val_t_k = field_validator("t_k")(_ensure_utc)

    def to_canonical_bytes(self) -> bytes:
        """Return stable sorted UTF-8 JSON bytes for byte-identical no-lookahead checks."""
        payload = self.model_dump(mode="json")
        return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode(
            "utf-8"
        )
