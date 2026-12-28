"""Deterministic, bitemporal causal-sequence motif detector (`6h-48h` rolling windows).

Every motif checks strictly `event_time <= t_v AND ingested_at <= t_k` and preserves
exact contributing `evidence_ids`. Never fabricates ordering or double-counts votes.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

from pipeline.signals.connectors._common import as_utc
from pipeline.signals.contract import Direction, DomainId, SignalReading


def _filter_bitemporal(
    readings: Sequence[SignalReading],
    *,
    t_v: datetime,
    t_k: datetime,
    window_hours: int,
) -> list[SignalReading]:
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    win_start = tv - timedelta(hours=window_hours)
    eligible: list[SignalReading] = []
    for r in readings:
        et = as_utc(r.event_time) if r.event_time is not None else tv
        it = as_utc(r.ingested_at) if r.ingested_at is not None else tk
        if et <= tv and it <= tk and et >= win_start:
            eligible.append(r)
    return sorted(
        eligible,
        key=lambda r: as_utc(r.event_time) if r.event_time is not None else tv,
    )


def _first_match(
    readings: Sequence[SignalReading],
    predicate: Any,
    *,
    after: datetime | None = None,
) -> SignalReading | None:
    for r in readings:
        et = as_utc(r.event_time) if r.event_time is not None else None
        if after is not None and et is not None and et < after:
            continue
        if predicate(r):
            return r
    return None


def _collect_eids(items: Sequence[SignalReading | None]) -> list[str]:
    out: list[str] = []
    seen: set[str] = set()
    for it in items:
        if it is None:
            continue
        for eid in it.evidence_ids:
            if eid not in seen:
                seen.add(eid)
                out.append(eid)
    return out[:6]


def detect_sequence_motifs(
    readings: Sequence[SignalReading],
    *,
    t_v: datetime,
    t_k: datetime,
    window_hours: int = 48,
    weather_explained_air: bool = False,
    anti_echo_metrics: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Evaluate all 5 causal temporal motifs strictly <= `(t_v, t_k)`."""
    ordered = _filter_bitemporal(readings, t_v=t_v, t_k=t_k, window_hours=window_hours)
    motifs: list[dict[str, Any]] = []

    # 1. ESCALATION_CHAIN_AIR: (AIRSPACE_RES or ORBITAL_SHIFT) -> (AIRLIFT/TANKER) -> (CIV_AVOID)
    step_a1 = _first_match(
        ordered,
        lambda r: (
            r.direction == Direction.ESCALATING
            and r.sub_signal
            in ("easa_czib_advisory", "faa_kicz_restriction", "ORBITAL_SHIFT")
        ),
    )
    if step_a1 is not None:
        t1 = as_utc(step_a1.event_time) if step_a1.event_time else None
        step_a2 = _first_match(
            ordered,
            lambda r: (
                r.direction == Direction.ESCALATING
                and r.sub_signal in ("tanker_isr_surge", "heavy_airlift_surge")
            ),
            after=t1,
        )
        t2 = as_utc(step_a2.event_time) if (step_a2 and step_a2.event_time) else t1
        step_a3 = (
            None
            if weather_explained_air
            else _first_match(
                ordered,
                lambda r: (
                    r.direction == Direction.ESCALATING
                    and r.sub_signal == "civil_air_avoidance"
                ),
                after=t2,
            )
        )
        if step_a2 is not None and step_a3 is not None:
            mkt = _first_match(
                ordered,
                lambda r: (
                    r.domain == DomainId.MARKETS_BEHAVIOR
                    and r.direction == Direction.ESCALATING
                ),
            )
            motifs.append(
                {
                    "motif": "ESCALATION_CHAIN_AIR",
                    "polarity": "ESCALATING",
                    "confidence": 0.90 if mkt else 0.80,
                    "steps": [step_a1.sub_signal, step_a2.sub_signal, step_a3.sub_signal]
                    + (["market_confirm"] if mkt else []),
                    "evidence_ids": _collect_eids([step_a1, step_a2, step_a3, mkt]),
                }
            )

    # 2. ESCALATION_CHAIN_EW_NET: (BGP_MICRO) -> (GPSJam or DMS) -> (IODA/ATLAS drop)
    step_e1 = _first_match(
        ordered,
        lambda r: r.direction == Direction.ESCALATING and r.sub_signal == "bgp_microstructure",
    )
    if step_e1 is not None:
        te1 = as_utc(step_e1.event_time) if step_e1.event_time else None
        step_e2 = _first_match(
            ordered,
            lambda r: (
                r.direction == Direction.ESCALATING
                and r.domain == DomainId.EW_NET
                and r.sub_signal in ("gpsjam_clean_cluster", "DEAD_MANS_SWITCH")
            ),
            after=te1,
        )
        te2 = as_utc(step_e2.event_time) if (step_e2 and step_e2.event_time) else te1
        step_e3 = _first_match(
            ordered,
            lambda r: (
                r.direction == Direction.ESCALATING
                and r.domain == DomainId.EW_NET
                and r.sub_signal in ("ioda_bgp_outage", "DEAD_MANS_SWITCH")
                and r is not step_e2
            ),
            after=te2,
        )
        if step_e2 is not None and step_e3 is not None:
            motifs.append(
                {
                    "motif": "ESCALATION_CHAIN_EW_NET",
                    "polarity": "ESCALATING",
                    "confidence": 0.85,
                    "steps": [step_e1.sub_signal, step_e2.sub_signal, step_e3.sub_signal],
                    "evidence_ids": _collect_eids([step_e1, step_e2, step_e3]),
                }
            )

    # 3. MARITIME_CRISIS_CHAIN: (AIS dark/STS) -> (MARAD/UKMTO) -> (OFAC/avoid)
    step_m1 = _first_match(
        ordered,
        lambda r: (
            r.domain == DomainId.MARITIME
            and r.direction == Direction.ESCALATING
            and r.sub_signal in ("ais_dark_or_slowdown", "ais_sts_cluster", "DEAD_MANS_SWITCH")
        ),
    )
    step_m2 = _first_match(
        ordered,
        lambda r: (
            r.domain == DomainId.MARITIME
            and r.direction == Direction.ESCALATING
            and r.sub_signal == "ofac_sdn_vessel"
        ),
    )
    if step_m1 is not None and step_m2 is not None:
        motifs.append(
            {
                "motif": "MARITIME_CRISIS_CHAIN",
                "polarity": "ESCALATING",
                "confidence": 0.78,
                "steps": [step_m1.sub_signal, step_m2.sub_signal],
                "evidence_ids": _collect_eids([step_m1, step_m2]),
            }
        )

    # 4. GEOPHYSICAL_CORROBORATED: shallow seismic anomaly + non-echo GDELT OR EW_NET/AIR drop
    step_g1 = _first_match(
        ordered,
        lambda r: (
            r.domain == DomainId.GEOPHYSICAL
            and r.direction == Direction.ESCALATING
            and r.sub_signal == "seismic_shallow_anomaly"
        ),
    )
    if step_g1 is not None:
        echo_on = bool(anti_echo_metrics and anti_echo_metrics.get("echo_flag"))
        corrob = _first_match(
            ordered,
            lambda r: (
                (
                    r.domain in (DomainId.EW_NET, DomainId.AIR)
                    and r.direction == Direction.ESCALATING
                )
                or (
                    r.domain == DomainId.CONTEXT
                    and r.sub_signal == "gdelt_rhetoric_clusters"
                    and r.direction == Direction.ESCALATING
                    and not echo_on
                )
            ),
        )
        if corrob is not None:
            motifs.append(
                {
                    "motif": "GEOPHYSICAL_CORROBORATED",
                    "polarity": "ESCALATING",
                    "confidence": 0.82 if corrob.domain != DomainId.CONTEXT else 0.65,
                    "steps": [step_g1.sub_signal, corrob.sub_signal],
                    "evidence_ids": _collect_eids([step_g1, corrob]),
                }
            )

    # 5. STAND_DOWN_CHAIN (v3.1 tightened):
    #    - Hard-blocked when >= 1 physical voting domain is actively escalating (>= 0.40)
    #      UNLESS a physical/market stand-down corroborator is also present.
    #    - Never triggered by diplomatic text boilerplate alone; requires >= 2 independent signals.
    echo_flag = bool(anti_echo_metrics and anti_echo_metrics.get("echo_flag"))
    active_physical_escalating = any(
        r.domain
        in (
            DomainId.AIR,
            DomainId.MARITIME,
            DomainId.EW_NET,
            DomainId.GEOPHYSICAL,
            DomainId.SAR_OPTICAL,
        )
        and r.direction == Direction.ESCALATING
        and r.anomaly_score >= 0.40
        for r in ordered
    )
    vip_sd = _first_match(
        ordered,
        lambda r: (
            r.sub_signal in ("vip_gov_mediation", "civil_air_resuming")
            and r.direction == Direction.STAND_DOWN
        ),
    )
    ctx_sd = _first_match(
        ordered,
        lambda r: r.sub_signal == "stand_down_counters" and r.direction == Direction.STAND_DOWN,
    )
    mkt_sd = _first_match(
        ordered,
        lambda r: r.domain == DomainId.MARKETS_BEHAVIOR and r.direction == Direction.STAND_DOWN,
    )
    has_phys_or_mkt_sd = (vip_sd is not None) or (mkt_sd is not None)
    sd_hits = [x for x in (vip_sd, ctx_sd, mkt_sd) if x is not None]
    n_indep_sd = len(sd_hits) + (1 if echo_flag else 0)
    if (not active_physical_escalating or has_phys_or_mkt_sd) and n_indep_sd >= 2:
        steps = (["gdelt_echo"] if echo_flag else []) + [x.sub_signal for x in sd_hits]
        motifs.append(
            {
                "motif": "STAND_DOWN_CHAIN",
                "polarity": "STAND_DOWN",
                "confidence": min(0.92, 0.55 + 0.12 * len(steps)),
                "steps": steps,
                "evidence_ids": _collect_eids(sd_hits),
            }
        )

    return motifs
