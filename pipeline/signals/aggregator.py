"""Anti-double-counting domain aggregator separating votes, context, and gates."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence
from typing import Any

from pipeline.signals.contract import (
    AggregationResult,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainAssessment,
    DomainId,
    SignalReading,
    SignalRole,
)
from pipeline.signals.registry import (
    DOMAIN_BY_ID,
    DOMAIN_REGISTRY,
    map_label_to_domain,
)

_CADENCE_ORDER: dict[Cadence, int] = {
    Cadence.FAST_2_12H: 0,
    Cadence.MEDIUM_6_24H: 1,
    Cadence.SLOW_DAYS: 2,
    Cadence.CONTINUOUS_CONTEXT: 3,
    Cadence.FILTER_GATE: 4,
}

_STATUS_PRIORITY: dict[ConnectorStatus, int] = {
    ConnectorStatus.LIVE: 0,
    ConnectorStatus.WARMUP: 1,
    ConnectorStatus.DEGRADED: 2,
    ConnectorStatus.AUTH_MISSING: 3,
    ConnectorStatus.OPTIONAL_DISABLED: 4,
    ConnectorStatus.NOT_CONFIGURED: 5,
}


def _dominant_cadence(readings: Sequence[SignalReading], fallback: Cadence) -> Cadence:
    if not readings:
        return fallback
    return min((r.cadence for r in readings), key=lambda c: _CADENCE_ORDER.get(c, 9))


def _best_status(readings: Sequence[SignalReading], fallback: ConnectorStatus) -> ConnectorStatus:
    if not readings:
        return fallback
    return min((r.status for r in readings), key=lambda s: _STATUS_PRIORITY.get(s, 9))


def aggregate_signals(readings: Sequence[SignalReading]) -> AggregationResult:
    """Collapse `SignalReading` items into domain-level `DomainAssessment` votes.

    Hard invariants:
    - Each voting domain can emit at most `DOMAIN_BY_ID[domain].max_votes` (`1`) vote.
    - Sub-signals inside the same domain (e.g. `EASA CZIB` + `FAA KICZ` +
      `CIVIL_AIR_AVOIDANCE`) increment `corroboration_count`, never extra votes.
    - `CONTEXT_ONLY` (`CONTEXT`) and `FILTER_GATE` (`ENVIRONMENTAL_GATE`) readings
      never enter `voting_domains` and always carry `0` votes.
    - Disabled / planned domains (`enabled=False`) emit zero votes and zero readings.
    """
    context_signals: list[SignalReading] = []
    gate_status: dict[str, SignalReading] = {}
    grouped: dict[DomainId, list[SignalReading]] = defaultdict(list)

    for reading in readings:
        spec = DOMAIN_BY_ID.get(reading.domain)
        if spec is None or not spec.enabled:
            continue
        if reading.role == SignalRole.CONTEXT_ONLY or spec.category == "context":
            context_signals.append(reading)
            continue
        if reading.role == SignalRole.FILTER_GATE or spec.category == "gate":
            gate_status[reading.connector_id] = reading
            continue
        grouped[reading.domain].append(reading)

    wx_gate = gate_status.get("metar_sigmet_wx")
    weather_explained_air = bool(
        wx_gate is not None and wx_gate.direction == Direction.STAND_DOWN
    )

    voting_domains: list[DomainAssessment] = []
    stand_down_flags: list[str] = []
    compound_airspace_closure = False

    for spec in DOMAIN_REGISTRY:
        if spec.category != "voting" or not spec.enabled:
            continue
        d_readings = list(grouped.get(spec.domain, []))
        if not d_readings:
            continue

        # Scrub WEATHER_EXPLAINED civil avoidance / DMS inside AIR before voting
        if spec.domain == DomainId.AIR and weather_explained_air:
            d_readings = [
                r
                for r in d_readings
                if r.sub_signal not in ("civil_air_avoidance", "DEAD_MANS_SWITCH")
            ]
            if not d_readings:
                continue

        escalating = [
            r for r in d_readings if r.direction == Direction.ESCALATING and r.anomaly_score > 0.0
        ]
        standing_down = [
            r for r in d_readings if r.direction == Direction.STAND_DOWN and r.anomaly_score > 0.0
        ]

        if escalating:
            active_set = escalating
            direction = Direction.ESCALATING
            vote_weight = min(spec.max_votes, 1)
            active_vote = vote_weight > 0
            # Unique (connector_id, sub_signal) pairs prevent duplicate retries inflating count
            uniq_sub = {(r.connector_id, r.sub_signal) for r in escalating}
            corroboration_count = len(uniq_sub)
            domain_score = round(max(r.anomaly_score for r in escalating), 4)
        elif standing_down:
            active_set = standing_down
            direction = Direction.STAND_DOWN
            vote_weight = 0
            active_vote = False
            uniq_sub = {(r.connector_id, r.sub_signal) for r in standing_down}
            corroboration_count = len(uniq_sub)
            domain_score = round(max(r.anomaly_score for r in standing_down), 4)
            stand_down_flags.append(f"{spec.domain.value}:STAND_DOWN")
        else:
            active_set = d_readings
            direction = Direction.NEUTRAL
            vote_weight = 0
            active_vote = False
            corroboration_count = 0
            domain_score = 0.0

        contributors = sorted({r.connector_id for r in active_set})
        ev_ids: list[str] = []
        seen_ev: set[str] = set()
        for r in active_set:
            for eid in r.evidence_ids:
                if eid not in seen_ev:
                    seen_ev.add(eid)
                    ev_ids.append(eid)

        if spec.domain == DomainId.AIR:
            sub_names = {r.sub_signal for r in escalating}
            has_civ = "civil_air_avoidance" in sub_names
            has_adv = bool(sub_names & {"easa_czib_advisory", "faa_kicz_restriction"})
            compound_airspace_closure = has_civ and has_adv

        voting_domains.append(
            DomainAssessment(
                domain=spec.domain,
                vote_weight=vote_weight,
                active_vote=active_vote,
                corroboration_count=corroboration_count,
                domain_score=domain_score,
                direction=direction,
                dominant_cadence=_dominant_cadence(active_set, Cadence.MEDIUM_6_24H),
                status=_best_status(active_set, ConnectorStatus.WARMUP),
                contributing_connectors=contributors,
                evidence_ids=ev_ids[:8],
            )
        )

    active_voting_ids = sorted(da.domain.value for da in voting_domains if da.active_vote)
    active_physical_ids = sorted(
        da.domain.value
        for da in voting_domains
        if da.active_vote and DOMAIN_BY_ID[da.domain].can_trigger_high_alert
    )
    fast_ids = sorted(
        da.domain.value
        for da in voting_domains
        if da.active_vote
        and DOMAIN_BY_ID[da.domain].can_trigger_high_alert
        and da.dominant_cadence == Cadence.FAST_2_12H
    )
    slow_ids = sorted(
        da.domain.value
        for da in voting_domains
        if da.active_vote
        and DOMAIN_BY_ID[da.domain].can_trigger_high_alert
        and da.dominant_cadence in (Cadence.MEDIUM_6_24H, Cadence.SLOW_DAYS)
    )

    return AggregationResult(
        voting_domains=voting_domains,
        context_signals=context_signals,
        gate_status=gate_status,
        all_assessments=voting_domains,
        active_voting_domain_ids=active_voting_ids,
        active_physical_domain_ids=active_physical_ids,
        fast_domain_ids=fast_ids,
        slow_domain_ids=slow_ids,
        stand_down_flags=sorted(set(stand_down_flags)),
        compound_airspace_closure=compound_airspace_closure,
        weather_explained_air=weather_explained_air,
    )


def readings_from_legacy_signals(
    physical_signals: Sequence[dict[str, Any]],
) -> list[SignalReading]:
    """Convert raw alert/event dicts (`{id, domain, score}`) into canonical `SignalReading`s."""
    out: list[SignalReading] = []
    for item in physical_signals:
        raw_domain = str(item.get("domain") or "").strip()
        did = map_label_to_domain(raw_domain)
        if did is None:
            continue
        spec = DOMAIN_BY_ID[did]
        if not spec.enabled or spec.category != "voting":
            continue
        raw_score = float(item.get("score") or 65.0)
        norm_score = max(0.1, min(1.0, raw_score / 100.0 if raw_score > 1.0 else raw_score))
        cadence = (
            Cadence.SLOW_DAYS
            if did in (DomainId.MARITIME, DomainId.SAR_OPTICAL)
            else Cadence.FAST_2_12H
        )
        ev_id = str(item.get("id") or "").strip()
        out.append(
            SignalReading(
                connector_id=raw_domain.lower().replace("/", "_").replace("-", "_"),
                domain=did,
                sub_signal=raw_domain,
                cadence=cadence,
                role=(
                    SignalRole.PRIMARY_VOTE
                    if spec.can_trigger_high_alert
                    else SignalRole.CORROBORATOR
                ),
                value=raw_score,
                baseline_days=0.0,
                anomaly_score=round(norm_score, 4),
                direction=Direction.ESCALATING,
                status=ConnectorStatus.LIVE,
                evidence_ids=[ev_id] if ev_id else [],
            )
        )
    return out


def derive_domain_assessments_from_verdict(row: dict[str, Any]) -> list[dict[str, Any]]:
    """Return `domain_assessments` for a verdict row (persisted or derived backwards-compatibly)."""
    ctx_sum = row.get("context_summary")
    if isinstance(ctx_sum, dict) and isinstance(ctx_sum.get("domain_assessments"), list):
        return list(ctx_sum["domain_assessments"])

    grouped: dict[DomainId, list[str]] = defaultdict(list)
    for raw_fam in row.get("active_physical_families") or []:
        did = map_label_to_domain(str(raw_fam))
        if did is not None and DOMAIN_BY_ID[did].category == "voting":
            grouped[did].append(str(raw_fam))

    assessments: list[dict[str, Any]] = []
    for spec in DOMAIN_REGISTRY:
        if spec.category != "voting" or not spec.enabled:
            continue
        fams = sorted(set(grouped.get(spec.domain, [])))
        if spec.domain == DomainId.MARKETS_BEHAVIOR:
            ms = str(row.get("prediction_market_signal") or "UNAVAILABLE")
            if ms in ("CONFIRMING", "DECOUPLING_SPIN"):
                direction = (
                    Direction.ESCALATING.value if ms == "CONFIRMING" else Direction.STAND_DOWN.value
                )
                assessments.append(
                    DomainAssessment(
                        domain=spec.domain,
                        vote_weight=1 if ms == "CONFIRMING" else 0,
                        active_vote=(ms == "CONFIRMING"),
                        corroboration_count=1,
                        domain_score=0.55 if ms == "CONFIRMING" else 0.50,
                        direction=Direction(direction),
                        dominant_cadence=Cadence.MEDIUM_6_24H,
                        status=ConnectorStatus.WARMUP,
                        contributing_connectors=["macro_vintages"],
                        evidence_ids=[],
                    ).model_dump(mode="json")
                )
            continue
        if not fams:
            continue
        cadence = (
            Cadence.SLOW_DAYS
            if spec.domain in (DomainId.MARITIME, DomainId.SAR_OPTICAL)
            else Cadence.FAST_2_12H
        )
        assessments.append(
            DomainAssessment(
                domain=spec.domain,
                vote_weight=min(spec.max_votes, 1),
                active_vote=True,
                corroboration_count=len(fams),
                domain_score=0.72 if len(fams) >= 2 else 0.55,
                direction=Direction.ESCALATING,
                dominant_cadence=cadence,
                status=ConnectorStatus.WARMUP,
                contributing_connectors=fams,
                evidence_ids=[],
            ).model_dump(mode="json")
        )
    return assessments
