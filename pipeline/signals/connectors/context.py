"""CONTEXT domain connector: GDELT / CAMEO rhetoric & stand-down counter-indicators (0 votes)."""

from __future__ import annotations

import re
from datetime import datetime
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

STAND_DOWN_TEXT_RE = re.compile(
    r"\b(postpon\w*|delay\w*|extend\w*|pause\w*|truce|ceasefire|mediat\w*|negotiat\w*|"
    r"mou|talks?|suspend\w*|call(?:ed)?[\s_-]*off|cancel\w*|hold[\s_-]*off|"
    r"rul(?:e|ed)[\s_-]*out|de-?escalat\w*|stand[\s_-]*down|resum\w*[\s_-]*flights?)\b",
    re.IGNORECASE,
)
DIPLO_COOP_ROOTS: frozenset[str] = frozenset({"03", "04", "05", "06", "08"})
THREAT_ONLY_ROOTS: frozenset[str] = frozenset({"13", "15"})
KINETIC_ACTION_ROOTS: frozenset[str] = frozenset({"18", "19", "20"})


def extract_counter_indicators(
    *,
    narrative_claims: list[dict[str, Any]] | None = None,
    raw_texts: list[str] | None = None,
    cameo_threat_count: int = 0,
    cameo_action_count: int = 0,
    cameo_deesc_count: int = 0,
    cameo_total_count: int = 0,
    baseline_action_rate: float | None = None,
    prediction_market_signal: str = "UNAVAILABLE",
    physical_stand_down_flags: list[str] | None = None,
) -> tuple[list[str], dict[str, float]]:
    """Deterministic de-escalation / smoke counter-indicator extractor (zero hindsight)."""
    indicators: list[str] = []
    claims = narrative_claims or []
    texts = list(raw_texts or [])
    for c in claims:
        texts.append(str(c.get("claim") or ""))

    matched_terms: set[str] = set()
    for t in texts:
        for m in STAND_DOWN_TEXT_RE.finditer(t):
            matched_terms.add(m.group(0).lower().replace("_", " ").replace("-", " "))
    if matched_terms:
        sample = ",".join(sorted(matched_terms)[:3])
        indicators.append(f"DIPLO_STAND_DOWN_TERMS:{sample}")

    denom = max(1, cameo_total_count or len(claims))
    threat_n = cameo_threat_count or sum(
        1 for c in claims if str(c.get("root_code") or "") in THREAT_ONLY_ROOTS
    )
    action_n = cameo_action_count or sum(
        1 for c in claims if str(c.get("root_code") or "") in KINETIC_ACTION_ROOTS
    )
    deesc_n = cameo_deesc_count or sum(
        1 for c in claims if str(c.get("root_code") or "") in DIPLO_COOP_ROOTS
    )
    threat_vs_action = round(threat_n / max(1, action_n), 2)
    deesc_ratio = round(deesc_n / denom, 3)

    if deesc_ratio >= 0.30 and deesc_n >= 2:
        indicators.append(f"DIPLO_COOP_RATIO:{deesc_ratio:.2f}")
    if threat_n >= 3 and threat_vs_action >= 2.0:
        indicators.append(f"THREAT_WITHOUT_ACTION:{threat_vs_action:.1f}x")
    if (
        baseline_action_rate is not None
        and action_n <= baseline_action_rate * 0.85
        and threat_n >= 2
    ):
        indicators.append("KINETIC_ACTIONS_FLAT_OR_FALLING")

    if prediction_market_signal == "DECOUPLING_SPIN":
        indicators.append("MARKET_ODDS_DECOUPLING_SPIN")
    for fl in physical_stand_down_flags or []:
        if str(fl).strip():
            indicators.append(str(fl).strip()[:48])

    ratios = {
        "cameo_threat_vs_action_ratio": threat_vs_action,
        "cameo_deescalation_ratio": deesc_ratio,
        "threat_count": float(threat_n),
        "action_count": float(action_n),
        "deesc_count": float(deesc_n),
    }
    return sorted(set(indicators))[:6], ratios


def build_gdelt_context_readings(
    *,
    narrative_claims: list[dict[str, Any]],
    counter_indicators: list[str],
    rhetoric_score: float,
    t_v: datetime,
    t_k: datetime,
) -> list[SignalReading]:
    """Emit strict `CONTEXT_ONLY` readings (0 physical votes) for GDELT narrative & counters."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    ev_ids = [str(c["id"]) for c in narrative_claims[:4] if c.get("id")]
    readings: list[SignalReading] = [
        SignalReading(
            connector_id="gdelt",
            domain=DomainId.CONTEXT,
            sub_signal="gdelt_rhetoric_clusters",
            cadence=Cadence.CONTINUOUS_CONTEXT,
            role=SignalRole.CONTEXT_ONLY,
            value=float(len(narrative_claims)),
            baseline_days=0.0,
            baseline_mode=BaselineMode.FLAT_14D,
            anomaly_score=clamp_score(rhetoric_score),
            direction=Direction.ESCALATING if rhetoric_score >= 0.45 else Direction.NEUTRAL,
            status=ConnectorStatus.LIVE if narrative_claims else ConnectorStatus.WARMUP,
            event_time=tv,
            ingested_at=tk,
            evidence_ids=ev_ids,
        )
    ]
    if counter_indicators:
        readings.append(
            SignalReading(
                connector_id="gdelt",
                domain=DomainId.CONTEXT,
                sub_signal="stand_down_counters",
                cadence=Cadence.CONTINUOUS_CONTEXT,
                role=SignalRole.CONTEXT_ONLY,
                value=float(len(counter_indicators)),
                baseline_days=0.0,
                baseline_mode=BaselineMode.FLAT_14D,
                anomaly_score=clamp_score(min(1.0, 0.25 * len(counter_indicators))),
                direction=Direction.STAND_DOWN,
                status=ConnectorStatus.LIVE,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=ev_ids[:2],
            )
        )
    return readings
