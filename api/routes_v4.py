"""Additive FastAPI v4 router for Neton v4 — OMNISCIENCE.

Mounts under ``/api/v4`` with strict UTC ISO-8601 bitemporal query parsing,
zero mutations on read endpoints (and default ``persist=False`` on What-If),
SHA-256 verified Bronze artifact snippet reads, and a lightweight WebSocket
telemetry stream.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg
from fastapi import APIRouter, HTTPException, Query, WebSocket, WebSocketDisconnect
from psycopg.rows import dict_row
from pydantic import BaseModel, ConfigDict, Field

from pipeline.bronze import (
    BronzeV4IntegrityError,
    BronzeV4NotFoundError,
    BronzeV4Store,
    sanitize_uri,
)
from pipeline.contracts_v4 import (
    ALL_ESCALATION_STATES,
    CausalChannel,
    EscalationState,
    HypothesisCode,
)
from pipeline.graph.repository import PostgresGraphRepository
from pipeline.graph.what_if_branch import BUILTIN_SCENARIOS, run_what_if_scenario

DEFAULT_BRONZE_V4_ROOT = Path("data/bronze/sha256")
DEFAULT_SHADOW_DIR = Path("data/shadow_eval")
DEFAULT_ABLATION_JSON_PATH = Path("data/backtests/v4_omniscience_ablation.json")
MAX_ARTIFACT_SNIPPET_BYTES = 16_384


def parse_utc_iso(raw: str | None, *, field_name: str, default_now: bool = True) -> datetime:
    """Parse an ISO-8601 timestamp requiring an explicit UTC timezone offset.

    Naive timestamps (missing ``Z`` or ``±HH:MM``) are strictly rejected with HTTP 422.
    """
    if raw is None or not raw.strip():
        if default_now:
            return datetime.now(UTC)
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} is required and must be timezone-aware ISO-8601 UTC",
        )
    text = raw.strip()
    norm = f"{text[:-1]}+00:00" if text.endswith(("Z", "z")) else text
    try:
        dt = datetime.fromisoformat(norm)
    except ValueError as exc:
        raise HTTPException(
            status_code=422,
            detail=f"Invalid ISO-8601 timestamp for {field_name}: {raw!r}",
        ) from exc
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise HTTPException(
            status_code=422,
            detail=f"{field_name} must include timezone offset (UTC required; naive rejected)",
        )
    return dt.astimezone(UTC)


def _json_safe(val: Any) -> Any:
    if isinstance(val, datetime):
        return val.astimezone(UTC).isoformat() if val.tzinfo else val.isoformat()
    if isinstance(val, float):
        return None if (math.isnan(val) or math.isinf(val)) else val
    if isinstance(val, dict):
        return {str(k): _json_safe(v) for k, v in val.items()}
    if isinstance(val, (list, tuple)):
        return [_json_safe(v) for v in val]
    return val


def _hawkes_regime_label(rho: float) -> str:
    if rho < 0.5:
        return "DAMPENED"
    if rho < 0.9:
        return "SELF_EXCITING"
    return "NEAR_CRITICAL"


class WhatIfRequest(BaseModel):
    """Request payload for counterfactual Leontief shock simulation."""

    model_config = ConfigDict(extra="forbid")

    scenario_id: str | None = Field(default=None, max_length=128)
    initial_shocks: dict[str, float] | None = None
    t_v: str | None = None
    t_k: str | None = None
    damping_gamma: float = Field(default=0.65, ge=0.0, le=2.0)
    kappa: float = Field(default=0.5, ge=0.0, le=5.0)
    dt_hours: float = Field(default=0.0, ge=0.0, le=8760.0)
    persist: bool = False


def _query_active_entities(
    conn: psycopg.Connection[Any],
    *,
    t_v: datetime,
    t_k: datetime,
) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            WITH latest AS (
                SELECT DISTINCT ON (entity_id)
                    entity_id, object_type, canonical_name, hard_ids,
                    lat, lon, h3_res3, h3_res4, h3_res5, h3_res6, h3_res7,
                    geo_precision, valid_from, valid_to, ingested_at, retracted_at,
                    provenance_artifact_id, provenance_span_hash, attributes
                FROM v4_entities
                WHERE ingested_at <= %s
                ORDER BY entity_id, ingested_at DESC, version_seq DESC
            )
            SELECT *
            FROM latest
            WHERE (retracted_at IS NULL OR retracted_at > %s)
              AND valid_from <= %s
              AND (valid_to IS NULL OR valid_to > %s)
            ORDER BY entity_id
            """,
            (t_k, t_k, t_v, t_v),
        )
        rows = cur.fetchall()
    return [
        {
            "entity_id": str(r["entity_id"]),
            "object_type": str(r["object_type"]),
            "canonical_name": str(r["canonical_name"]),
            "hard_ids": dict(r["hard_ids"] or {}),
            "lat": float(r["lat"]) if r["lat"] is not None else None,
            "lon": float(r["lon"]) if r["lon"] is not None else None,
            "h3_res3": str(r["h3_res3"]) if r["h3_res3"] is not None else None,
            "h3_res4": str(r["h3_res4"]) if r["h3_res4"] is not None else None,
            "h3_res5": str(r["h3_res5"]) if r["h3_res5"] is not None else None,
            "h3_res6": str(r["h3_res6"]) if r["h3_res6"] is not None else None,
            "h3_res7": str(r["h3_res7"]) if r["h3_res7"] is not None else None,
            "geo_precision": str(r["geo_precision"]),
            "valid_from": _json_safe(r["valid_from"]),
            "valid_to": _json_safe(r["valid_to"]),
            "ingested_at": _json_safe(r["ingested_at"]),
            "provenance_artifact_id": str(r["provenance_artifact_id"]).strip(),
            "attributes": _json_safe(dict(r["attributes"] or {})),
        }
        for r in rows
    ]


def _query_active_assertions(
    conn: psycopg.Connection[Any],
    *,
    t_v: datetime,
    t_k: datetime,
    limit: int = 200,
) -> list[dict[str, Any]]:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            WITH latest AS (
                SELECT DISTINCT ON (assertion_id)
                    assertion_id, subject_entity_id, predicate, object_value,
                    object_entity_id, confidence, valid_from, valid_to,
                    ingested_at, retracted_at, artifact_id, provenance_span_hash,
                    verbatim_quote, h3_res5, backfill_mode
                FROM v4_assertions
                WHERE ingested_at <= %s
                ORDER BY assertion_id, ingested_at DESC, version_seq DESC
            )
            SELECT *
            FROM latest
            WHERE (retracted_at IS NULL OR retracted_at > %s)
              AND valid_from <= %s
              AND (valid_to IS NULL OR valid_to > %s)
            ORDER BY ingested_at DESC, assertion_id ASC
            LIMIT %s
            """,
            (t_k, t_k, t_v, t_v, limit),
        )
        rows = cur.fetchall()
    return [
        {
            "assertion_id": str(r["assertion_id"]),
            "subject_entity_id": str(r["subject_entity_id"]),
            "predicate": str(r["predicate"]),
            "object_value": r["object_value"],
            "object_entity_id": r["object_entity_id"],
            "confidence": float(r["confidence"]),
            "valid_from": _json_safe(r["valid_from"]),
            "valid_to": _json_safe(r["valid_to"]),
            "ingested_at": _json_safe(r["ingested_at"]),
            "artifact_id": str(r["artifact_id"]).strip(),
            "provenance_span_hash": str(r["provenance_span_hash"]),
            "verbatim_quote": str(r["verbatim_quote"] or ""),
            "h3_res5": str(r["h3_res5"]) if r["h3_res5"] is not None else None,
            "backfill_mode": str(r["backfill_mode"]),
        }
        for r in rows
    ]


def _query_latest_posteriors(
    conn: psycopg.Connection[Any],
    *,
    t_v: datetime,
    t_k: datetime,
    aoi_id: str | None = None,
) -> list[dict[str, Any]]:
    try:
        with conn.cursor(row_factory=dict_row) as cur:
            if aoi_id is not None:
                cur.execute(
                    """
                    SELECT posterior_id, aoi_id, t_v, t_k,
                           bocpd_cp_prob, bocpd_run_length_map,
                           hawkes_intensity, hawkes_branching_ratio,
                           hmm_state_probs, dominant_state, p_point,
                           conformal_interval_low, conformal_interval_high,
                           contradiction_entropy_h, voting_domains_active,
                           data_coverage_tag, evidence_ids
                    FROM v4_state_posteriors
                    WHERE aoi_id = %s AND t_k <= %s AND t_v <= %s
                    ORDER BY t_k DESC, t_v DESC
                    LIMIT 1
                    """,
                    (aoi_id, t_k, t_v),
                )
            else:
                cur.execute(
                    """
                    SELECT DISTINCT ON (aoi_id)
                           posterior_id, aoi_id, t_v, t_k,
                           bocpd_cp_prob, bocpd_run_length_map,
                           hawkes_intensity, hawkes_branching_ratio,
                           hmm_state_probs, dominant_state, p_point,
                           conformal_interval_low, conformal_interval_high,
                           contradiction_entropy_h, voting_domains_active,
                           data_coverage_tag, evidence_ids
                    FROM v4_state_posteriors
                    WHERE t_k <= %s AND t_v <= %s
                    ORDER BY aoi_id, t_k DESC, t_v DESC
                    """,
                    (t_k, t_v),
                )
            rows = cur.fetchall()
    except psycopg.Error:
        return []

    out: list[dict[str, Any]] = []
    for r in rows:
        rho = float(r["hawkes_branching_ratio"])
        out.append(
            {
                "posterior_id": str(r["posterior_id"]),
                "aoi_id": str(r["aoi_id"]),
                "t_v": _json_safe(r["t_v"]),
                "t_k": _json_safe(r["t_k"]),
                "bocpd_cp_prob": float(r["bocpd_cp_prob"]),
                "bocpd_run_length_map": int(r["bocpd_run_length_map"]),
                "hawkes_intensity": float(r["hawkes_intensity"]),
                "hawkes_branching_ratio": rho,
                "hawkes_regime": _hawkes_regime_label(rho),
                "hmm_state_probs": _json_safe(dict(r["hmm_state_probs"] or {})),
                "dominant_state": str(r["dominant_state"]),
                "p_point": float(r["p_point"]),
                "conformal_interval_low": float(r["conformal_interval_low"]),
                "conformal_interval_high": float(r["conformal_interval_high"]),
                "contradiction_entropy_H": float(r["contradiction_entropy_h"]),
                "voting_domains_active": int(r["voting_domains_active"]),
                "data_coverage_tag": str(r["data_coverage_tag"]),
                "evidence_ids": [str(x) for x in (r["evidence_ids"] or [])],
            }
        )
    return out


def _query_optional_layers(
    conn: psycopg.Connection[Any],
    *,
    t_v: datetime,
    t_k: datetime,
) -> dict[str, list[dict[str, Any]]]:
    """Read-only projection of optional spatial/SAR/event layers from legacy tables."""
    layers: dict[str, list[dict[str, Any]]] = {
        "sar_dark_vessels": [],
        "thermal_hotspots": [],
        "recent_events": [],
        "kinematic_alerts": [],
        "orbital_overpasses": [],
    }
    win_start = t_v - timedelta(days=7)

    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT detection_id::text AS id, scene_id, detection_kind,
                       lat, lon, h3_r5::text AS h3_r5, snr_db, score,
                       artifact_id::text AS artifact_id, ingested_at
                FROM sar_detections
                WHERE ingested_at <= %s
                  AND lat IS NOT NULL AND lon IS NOT NULL
                ORDER BY ingested_at DESC
                LIMIT 200
                """,
                (t_k,),
            )
            layers["sar_dark_vessels"] = [
                {
                    "id": str(r["id"]),
                    "scene_id": str(r["scene_id"]),
                    "kind": str(r["detection_kind"]),
                    "lat": float(r["lat"]),
                    "lon": float(r["lon"]),
                    "h3_r5": r["h3_r5"],
                    "snr_db": float(r["snr_db"]) if r["snr_db"] is not None else None,
                    "score": float(r["score"]) if r["score"] is not None else None,
                    "artifact_id": str(r["artifact_id"]).strip() if r["artifact_id"] else "",
                    "ingested_at": _json_safe(r["ingested_at"]),
                }
                for r in cur.fetchall()
            ]
    except psycopg.Error:
        pass

    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT id::text AS id, source_id, event_type, aoi_id,
                       event_time, lat, lon, h3_r5::text AS h3_r5,
                       severity, confidence, summary,
                       artifact_id::text AS artifact_id
                FROM events
                WHERE record_kind <> 'retract'
                  AND ingested_at <= %s
                  AND event_time >= %s AND event_time <= %s
                  AND lat IS NOT NULL AND lon IS NOT NULL
                ORDER BY event_time DESC
                LIMIT 250
                """,
                (t_k, win_start, t_v),
            )
            for r in cur.fetchall():
                item = {
                    "id": str(r["id"]),
                    "source_id": str(r["source_id"]),
                    "event_type": str(r["event_type"]),
                    "aoi_id": r["aoi_id"],
                    "event_time": _json_safe(r["event_time"]),
                    "lat": float(r["lat"]),
                    "lon": float(r["lon"]),
                    "h3_r5": r["h3_r5"],
                    "severity": int(r["severity"]) if r["severity"] is not None else None,
                    "confidence": float(r["confidence"]) if r["confidence"] is not None else None,
                    "summary": str(r["summary"] or ""),
                    "artifact_id": str(r["artifact_id"]).strip() if r["artifact_id"] else "",
                }
                layers["recent_events"].append(item)
                etype = item["event_type"].lower()
                if "thermal" in etype or "fire" in etype or "firms" in item["source_id"].lower():
                    layers["thermal_hotspots"].append(item)
    except psycopg.Error:
        pass

    try:
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT id::text AS id, alert_type, severity, score, title,
                       aoi_id, lat, lon, h3_r5::text AS h3_r5,
                       suppressed_reason, ingested_at
                FROM fusion_alerts
                WHERE ingested_at <= %s
                  AND lat IS NOT NULL AND lon IS NOT NULL
                  AND suppressed_reason IS NULL
                ORDER BY ingested_at DESC
                LIMIT 100
                """,
                (t_k,),
            )
            layers["kinematic_alerts"] = [
                {
                    "id": str(r["id"]),
                    "alert_type": str(r["alert_type"]),
                    "severity": str(r["severity"]),
                    "score": float(r["score"]) if r["score"] is not None else 0.0,
                    "title": str(r["title"]),
                    "aoi_id": r["aoi_id"],
                    "lat": float(r["lat"]),
                    "lon": float(r["lon"]),
                    "h3_r5": r["h3_r5"],
                    "ingested_at": _json_safe(r["ingested_at"]),
                }
                for r in cur.fetchall()
            ]
    except psycopg.Error:
        pass

    return layers


def _build_default_posterior(
    aoi_id: str,
    *,
    t_v: datetime,
    t_k: datetime,
    n_assertions: int,
) -> dict[str, Any]:
    probs = {
        s: (1.0 if s == EscalationState.S0_PEACE_BASELINE.value else 0.0)
        for s in ALL_ESCALATION_STATES
    }
    raw_key = f"{aoi_id}|{t_v.isoformat()}|{t_k.isoformat()}".encode()
    pid_hash = hashlib.sha256(raw_key).hexdigest()[:12]
    return {
        "posterior_id": f"post-baseline-{pid_hash}",
        "aoi_id": aoi_id,
        "t_v": t_v.isoformat(),
        "t_k": t_k.isoformat(),
        "bocpd_cp_prob": 0.0,
        "bocpd_run_length_map": 0,
        "hawkes_intensity": 0.0,
        "hawkes_branching_ratio": 0.0,
        "hawkes_regime": "DAMPENED",
        "hmm_state_probs": probs,
        "dominant_state": EscalationState.S0_PEACE_BASELINE.value,
        "p_point": 0.0,
        "conformal_interval_low": 0.0,
        "conformal_interval_high": 0.35,
        "contradiction_entropy_H": 0.0,
        "voting_domains_active": 0,
        "data_coverage_tag": "INSUFFICIENT_PHYSICAL_DATA",
        "evidence_ids": [],
        "active_assertions_count": n_assertions,
    }


def _build_grounded_fallback_dossier(
    aoi_id: str,
    *,
    t_v: datetime,
    t_k: datetime,
    posterior: dict[str, Any],
    assertions: list[dict[str, Any]],
) -> dict[str, Any]:
    """Deterministic grounded ACH dossier anchored strictly to active v4_assertions."""
    verified_quotes = [
        {
            "artifact_id": a["artifact_id"],
            "span_hash": a["provenance_span_hash"],
            "verbatim_quote": a["verbatim_quote"] or f"{a['subject_entity_id']} {a['predicate']}",
            "assertion_id": a["assertion_id"],
            "subject_entity_id": a["subject_entity_id"],
            "predicate": a["predicate"],
            "confidence": a["confidence"],
        }
        for a in assertions[:12]
        if a.get("artifact_id")
    ]
    verified_evidence_ids = sorted({q["artifact_id"] for q in verified_quotes})
    dom_state = str(posterior.get("dominant_state", EscalationState.S0_PEACE_BASELINE.value))
    cp_prob = float(posterior.get("bocpd_cp_prob", 0.0))
    rho = float(posterior.get("hawkes_branching_ratio", 0.0))
    p_pt = float(posterior.get("p_point", 0.0))
    p_hi = float(posterior.get("conformal_interval_high", 0.35))
    cov_tag = str(posterior.get("data_coverage_tag", "INSUFFICIENT_PHYSICAL_DATA"))

    hypotheses = [
        {
            "hypothesis_code": HypothesisCode.H1_KINETIC_ESCALATION.value,
            "summary": (
                f"Active multi-domain physical buildup toward disruption in {aoi_id}. "
                f"Current posterior state={dom_state}, p_point={p_pt:.3f} (upper={p_hi:.3f}), "
                f"BOCPD cp={cp_prob:.3f}, Hawkes rho={rho:.3f}."
            ),
            "supporting_evidence_ids": verified_evidence_ids[:3] if p_pt >= 0.4 else [],
            "contradicting_evidence_ids": verified_evidence_ids[:2] if p_pt < 0.4 else [],
            "falsifying_observables_next_6h_24h": [
                "No elevated SAR dark-vessel excess over consecutive Sentinel-1 passes",
                "Commercial AIS chokepoint throughput remains within +/-1 sigma baseline",
                "No coordinated BGP AS outage or GNSS low-NACp surge in theater",
            ],
        },
        {
            "hypothesis_code": HypothesisCode.H2_COERCIVE_BLUFF.value,
            "summary": (
                "Signaling or narrative escalation without commensurate irreversible "
                "logistics/tanker/ISR staging across independent physical sensors."
            ),
            "supporting_evidence_ids": verified_evidence_ids[:2] if p_pt < 0.5 else [],
            "contradicting_evidence_ids": [],
            "falsifying_observables_next_6h_24h": [
                "Sustained tanker racetrack orbits coupled with strategic airbridge surges",
                "Multi-domain Hawkes branching ratio crossing >= 0.90 (NEAR_CRITICAL)",
            ],
        },
        {
            "hypothesis_code": HypothesisCode.H3_BENIGN_NULL.value,
            "summary": (
                f"Baseline operational rhythm or scheduled exercise ({cov_tag}). "
                f"{len(verified_quotes)} active structural topology assertion(s) indexed."
            ),
            "supporting_evidence_ids": verified_evidence_ids[:4],
            "contradicting_evidence_ids": [],
            "falsifying_observables_next_6h_24h": [
                "Simultaneous BOCPD changepoint >= 0.70 on >= 2 orthogonal physical streams",
                "Confirmed non-weather maritime chokepoint closure exceeding 24h",
            ],
        },
    ]

    did_hash = hashlib.sha256(
        f"fallback|{aoi_id}|{t_v.isoformat()}|{t_k.isoformat()}".encode()
    ).hexdigest()[:16]
    return {
        "dossier_id": f"ach-det-{did_hash}",
        "aoi_id": aoi_id,
        "t_v": t_v.isoformat(),
        "t_k": t_k.isoformat(),
        "posterior_id": posterior["posterior_id"],
        "posterior": posterior,
        "hypotheses": hypotheses,
        "strongest_benign_counterargument": (
            f"At ({t_v.isoformat()}, {t_k.isoformat()}), coverage tag is {cov_tag} with "
            f"voting_domains_active={posterior.get('voting_domains_active', 0)}. "
            "Without corroborated multi-domain physical anomalies, elevated probability "
            "claims must remain capped and default to the benign baseline."
        ),
        "verified_evidence_ids": verified_evidence_ids,
        "verified_quotes": verified_quotes,
        "disconfirming_observables": [
            "Absence of sustained SAR dark-vessel excess on next Sentinel-1 revisit",
            "Hawkes branching ratio remaining dampened (rho < 0.50)",
            "Normal commercial AIS queue lengths and flight routing over AOI",
        ],
        "model_id": "deterministic_ach_grounded_v4",
        "grounding_rejection_rate": 0.0,
        "source_mode": "DETERMINISTIC_FALLBACK",
    }


def _read_json_if_exists(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except (OSError, json.JSONDecodeError):
        return None


def create_v4_router(
    *,
    dsn: str,
    bronze_v4_root: Path = DEFAULT_BRONZE_V4_ROOT,
    shadow_dir: Path = DEFAULT_SHADOW_DIR,
    ablation_json_path: Path = DEFAULT_ABLATION_JSON_PATH,
) -> APIRouter:
    """Create the additive ``/api/v4`` FastAPI router for Neton v4 OMNISCIENCE."""
    router = APIRouter(prefix="/api/v4", tags=["omniscience-v4"])
    bronze_store = BronzeV4Store(root=bronze_v4_root)
    graph_repo = PostgresGraphRepository(dsn=dsn)

    def _connect() -> psycopg.Connection[Any]:
        return psycopg.connect(dsn, autocommit=True, connect_timeout=5)

    def _db_counts() -> dict[str, int]:
        counts: dict[str, int] = {}
        try:
            with _connect() as conn:
                for tbl in (
                    "v4_entities",
                    "v4_assertions",
                    "v4_causal_edges",
                    "v4_state_posteriors",
                    "v4_hypothesis_dossiers",
                    "v4_experiment_registry",
                ):
                    try:
                        row = conn.execute(f"SELECT count(*) FROM {tbl}").fetchone()
                        counts[tbl] = int(row[0]) if row else 0
                    except psycopg.Error:
                        counts[tbl] = 0
        except psycopg.Error:
            pass
        return counts

    @router.get("/world-state")
    def world_state(
        t_v: str | None = Query(default=None),
        t_k: str | None = Query(default=None),
    ) -> dict[str, Any]:
        eff_tv = parse_utc_iso(t_v, field_name="t_v")
        eff_tk = parse_utc_iso(t_k, field_name="t_k")
        with _connect() as conn:
            entities = _query_active_entities(conn, t_v=eff_tv, t_k=eff_tk)
            assertions = _query_active_assertions(conn, t_v=eff_tv, t_k=eff_tk, limit=250)
            posteriors = _query_latest_posteriors(conn, t_v=eff_tv, t_k=eff_tk)
            layers = _query_optional_layers(conn, t_v=eff_tv, t_k=eff_tk)

        return {
            "t_v": eff_tv.isoformat(),
            "t_k": eff_tk.isoformat(),
            "entities": entities,
            "assertions": assertions,
            "posteriors": posteriors,
            "layers": layers,
            "counts": {
                "entities": len(entities),
                "assertions": len(assertions),
                "posteriors": len(posteriors),
                "sar_dark_vessels": len(layers["sar_dark_vessels"]),
                "thermal_hotspots": len(layers["thermal_hotspots"]),
                "kinematic_alerts": len(layers["kinematic_alerts"]),
                "orbital_overpasses": len(layers["orbital_overpasses"]),
                "recent_events": len(layers["recent_events"]),
            },
            "builtin_scenarios": [
                {
                    "scenario_id": str(spec["scenario_id"]),
                    "name": str(spec["name"]),
                    "description": str(spec["description"]),
                    "duration_days": int(spec["duration_days"]),
                    "initial_shocks": dict(spec["initial_shocks"]),
                }
                for spec in BUILTIN_SCENARIOS.values()
            ],
        }

    @router.get("/graph")
    def graph_snapshot(
        t_v: str | None = Query(default=None),
        t_k: str | None = Query(default=None),
        channel: str | None = Query(default=None),
    ) -> dict[str, Any]:
        eff_tv = parse_utc_iso(t_v, field_name="t_v")
        eff_tk = parse_utc_iso(t_k, field_name="t_k")

        selected_channels: tuple[CausalChannel, ...] | None = None
        if channel is not None and channel.strip() and channel.strip().upper() != "ALL":
            raw_ch = channel.strip()
            matched: CausalChannel | None = None
            for c in CausalChannel:
                if c.value == raw_ch or c.value.lower() == raw_ch.lower():
                    matched = c
                    break
            if matched is None:
                raise HTTPException(
                    status_code=422,
                    detail=(
                        f"Unknown causal channel {channel!r}; "
                        f"allowed={[c.value for c in CausalChannel]}"
                    ),
                )
            selected_channels = (matched,)

        proj = graph_repo.project_graph(eff_tv, eff_tk, channels=selected_channels)

        degree: dict[str, int] = dict.fromkeys(proj.nodes, 0)
        for edge in proj.edges:
            if edge.src_entity_id in degree:
                degree[edge.src_entity_id] += 1
            if edge.dst_entity_id in degree:
                degree[edge.dst_entity_id] += 1

        nodes_out = [
            {
                "id": eid,
                "label": ent.canonical_name,
                "object_type": ent.object_type.value,
                "hard_ids": dict(ent.hard_ids),
                "lat": ent.lat,
                "lon": ent.lon,
                "geo_precision": ent.geo_precision,
                "degree": degree.get(eid, 0),
                "provenance_artifact_id": ent.provenance_artifact_id,
                "attributes": _json_safe(ent.attributes),
            }
            for eid, ent in proj.nodes.items()
        ]
        edges_out = [
            {
                "id": e.edge_id,
                "source": e.src_entity_id,
                "target": e.dst_entity_id,
                "channel": e.channel.value,
                "weight": float(e.weight),
                "slack_buffer_B": float(e.slack_buffer_B),
                "substitutability_sigma": float(e.substitutability_sigma),
                "half_life_hours": float(e.half_life_hours),
                "artifact_id": e.artifact_id,
            }
            for e in proj.edges
            if e.src_entity_id in proj.nodes and e.dst_entity_id in proj.nodes
        ]

        channel_counts: dict[str, int] = {}
        for e in proj.edges:
            ch_val = e.channel.value
            channel_counts[ch_val] = channel_counts.get(ch_val, 0) + 1

        # Compute spectral radius summary using CSR aggregate without mutating graph
        total_nnz = sum(int(m.nnz) for m in proj.csr_by_channel.values())
        return {
            "t_v": eff_tv.isoformat(),
            "t_k": eff_tk.isoformat(),
            "channel_filter": selected_channels[0].value if selected_channels else "ALL",
            "nodes": nodes_out,
            "edges": edges_out,
            "spectral_summary": {
                "node_count": len(nodes_out),
                "edge_count": len(edges_out),
                "csr_nnz_total": total_nnz,
                "channels_active": sorted(channel_counts.keys()),
                "edge_counts_by_channel": channel_counts,
            },
            "available_channels": [c.value for c in CausalChannel],
        }

    @router.post("/what-if/simulate")
    def what_if_simulate(payload: WhatIfRequest) -> dict[str, Any]:
        eff_tv = parse_utc_iso(payload.t_v, field_name="t_v")
        eff_tk = parse_utc_iso(payload.t_k, field_name="t_k")

        scenario_arg: str | dict[str, float]
        if payload.scenario_id and payload.scenario_id.strip():
            scenario_arg = payload.scenario_id.strip()
        elif payload.initial_shocks:
            scenario_arg = {str(k): float(v) for k, v in payload.initial_shocks.items()}
        else:
            raise HTTPException(
                status_code=422,
                detail="Provide either scenario_id or non-empty initial_shocks",
            )

        try:
            result = run_what_if_scenario(
                graph_repo,
                scenario_arg,
                t_v=eff_tv,
                t_k=eff_tk,
                persist=payload.persist,
                damping_gamma=payload.damping_gamma,
                kappa=payload.kappa,
                dt_hours=payload.dt_hours,
            )
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc

        return dict(_json_safe(result))

    @router.get("/dossiers/{aoi_id}")
    def get_dossier(
        aoi_id: str,
        t_v: str | None = Query(default=None),
        t_k: str | None = Query(default=None),
    ) -> dict[str, Any]:
        eff_tv = parse_utc_iso(t_v, field_name="t_v")
        eff_tk = parse_utc_iso(t_k, field_name="t_k")
        clean_aoi = aoi_id.strip()
        if not clean_aoi:
            raise HTTPException(status_code=422, detail="aoi_id must be non-empty")

        with _connect() as conn:
            posteriors = _query_latest_posteriors(
                conn, t_v=eff_tv, t_k=eff_tk, aoi_id=clean_aoi
            )
            assertions = _query_active_assertions(conn, t_v=eff_tv, t_k=eff_tk, limit=100)
            persisted_row: dict[str, Any] | None = None
            try:
                with conn.cursor(row_factory=dict_row) as cur:
                    cur.execute(
                        """
                        SELECT dossier_id, aoi_id, t_v, t_k, posterior_id,
                               hypotheses_json, strongest_benign_counterarg,
                               verified_evidence_ids, verified_quotes,
                               disconfirming_observables, model_id,
                               grounding_rejection_rate, created_at
                        FROM v4_hypothesis_dossiers
                        WHERE aoi_id = %s AND t_k <= %s
                        ORDER BY t_k DESC, created_at DESC
                        LIMIT 1
                        """,
                        (clean_aoi, eff_tk),
                    )
                    persisted_row = cur.fetchone()
            except psycopg.Error:
                persisted_row = None

        posterior = (
            posteriors[0]
            if posteriors
            else _build_default_posterior(
                clean_aoi, t_v=eff_tv, t_k=eff_tk, n_assertions=len(assertions)
            )
        )

        if persisted_row is not None:
            return {
                "dossier_id": str(persisted_row["dossier_id"]),
                "aoi_id": str(persisted_row["aoi_id"]),
                "t_v": _json_safe(persisted_row["t_v"]),
                "t_k": _json_safe(persisted_row["t_k"]),
                "posterior_id": persisted_row["posterior_id"],
                "posterior": posterior,
                "hypotheses": _json_safe(list(persisted_row["hypotheses_json"] or [])),
                "strongest_benign_counterargument": str(
                    persisted_row["strongest_benign_counterarg"]
                ),
                "verified_evidence_ids": [
                    str(x) for x in (persisted_row["verified_evidence_ids"] or [])
                ],
                "verified_quotes": _json_safe(list(persisted_row["verified_quotes"] or [])),
                "disconfirming_observables": [
                    str(x) for x in (persisted_row["disconfirming_observables"] or [])
                ],
                "model_id": str(persisted_row["model_id"]),
                "grounding_rejection_rate": float(persisted_row["grounding_rejection_rate"]),
                "source_mode": "PERSISTED_DOSSIER",
            }

        return _build_grounded_fallback_dossier(
            clean_aoi,
            t_v=eff_tv,
            t_k=eff_tk,
            posterior=posterior,
            assertions=assertions,
        )

    @router.get("/quant/ablation")
    def quant_ablation() -> dict[str, Any]:
        ablation = _read_json_if_exists(ablation_json_path)
        experiments: list[dict[str, Any]] = []
        try:
            with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT experiment_id, created_at_utc, git_hash, arm_name,
                           model_family, target_name, n_folds, n_episodes,
                           n_trials_cumulative, roc_auc, pr_auc, brier_score, bss,
                           log_loss, conformal_coverage, net_sharpe, sortino,
                           calmar, max_drawdown, psr, dsr, status, notes
                    FROM v4_experiment_registry
                    ORDER BY n_trials_cumulative ASC, created_at_utc ASC
                    """
                )
                experiments = [dict(_json_safe(r)) for r in cur.fetchall()]
        except psycopg.Error:
            experiments = []

        return {
            "available": ablation is not None,
            "ablation": _json_safe(ablation),
            "experiment_registry": experiments,
        }

    @router.get("/shadow/ledger")
    def shadow_ledger() -> dict[str, Any]:
        report = _read_json_if_exists(shadow_dir / "shadow_report_latest.json")
        reliability_history: list[dict[str, Any]] = []
        try:
            with _connect() as conn, conn.cursor(row_factory=dict_row) as cur:
                cur.execute(
                    """
                    SELECT record_id, source_id, evaluated_at, n_resolved,
                           brier_score, brier_skill, reliability_r_s,
                           window_days, notes
                    FROM v4_source_reliability_history
                    ORDER BY evaluated_at DESC, record_id DESC
                    LIMIT 100
                    """
                )
                reliability_history = [dict(_json_safe(r)) for r in cur.fetchall()]
        except psycopg.Error:
            reliability_history = []

        return {
            "available": report is not None,
            "report": _json_safe(report),
            "source_reliability_history": reliability_history,
        }

    @router.get("/artifacts/{artifact_id}")
    def get_artifact(artifact_id: str) -> dict[str, Any]:
        clean_sha = artifact_id.strip().lower()
        try:
            text, ref = bronze_store.get_text(clean_sha)
        except ValueError as exc:
            raise HTTPException(status_code=422, detail=str(exc)) from exc
        except BronzeV4NotFoundError as exc:
            raise HTTPException(status_code=404, detail=f"Artifact not found: {clean_sha}") from exc
        except BronzeV4IntegrityError as exc:
            raise HTTPException(status_code=500, detail=str(exc)) from exc

        encoded = text.encode("utf-8")
        truncated = len(encoded) > MAX_ARTIFACT_SNIPPET_BYTES
        snippet = (
            encoded[:MAX_ARTIFACT_SNIPPET_BYTES].decode("utf-8", errors="ignore")
            if truncated
            else text
        )
        return {
            "artifact_id": ref.artifact_id,
            "source_id": ref.source_id,
            "uri": sanitize_uri(ref.uri),
            "fetched_at_utc": ref.fetched_at_utc.isoformat(),
            "content_type": ref.content_type,
            "byte_len": ref.byte_len,
            "backfill_mode": ref.backfill_mode.value,
            "sha256_verified": True,
            "snippet": snippet,
            "snippet_truncated": truncated,
        }

    @router.websocket("/stream")
    async def stream_updates(ws: WebSocket) -> None:
        await ws.accept()
        try:
            initial = _db_counts()
            await ws.send_json(
                {
                    "type": "hello",
                    "timestamp_utc": datetime.now(UTC).isoformat(),
                    "counts": initial,
                }
            )
            prev = initial
            while True:
                await asyncio.sleep(3.0)
                curr = _db_counts()
                event_type = "delta" if curr != prev else "heartbeat"
                await ws.send_json(
                    {
                        "type": event_type,
                        "timestamp_utc": datetime.now(UTC).isoformat(),
                        "counts": curr,
                    }
                )
                prev = curr
        except (WebSocketDisconnect, asyncio.CancelledError, RuntimeError):
            return

    return router
