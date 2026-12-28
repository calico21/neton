"""Direct Situation Verdict Engine (zero prose, structured JSON, bitemporal).

Enforces:
1. Strict bitemporal context assembly: every record satisfies
   `event_time <= t_v` AND `ingested_at <= t_k` (zero lookahead).
2. Plain-label CAMEO translation: raw pipe-delimited GDELT strings are never
   passed to Ollama.
3. GPU mutex (`/tmp/neton_gpu.lock`) and `keep_alive: 0` on all Ollama calls.
4. Native JSON Schema structured outputs (`format: VerdictModel.model_json_schema()`)
   with `temperature: 0`, Pydantic validation + 1 retry, and deterministic
   rule-based fallback on timeout / lock contention / schema failure.
5. Deterministic guardrails:
   - Invalid `evidence_ids` not present in input packet -> drop invalid IDs and
     downgrade to `LIKELY_NOISE` (`p_materialize <= 0.25`).
   - Empty `physical_signals` (`NARRATIVE_ONLY`) -> auto-cap `p_materialize <= 0.35`.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import math
import re
from collections.abc import Iterator
from contextlib import contextmanager, suppress
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import httpx
import psycopg
from pydantic import BaseModel, Field, ValidationError, field_validator

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
OLLAMA_MODEL = "qwen3.5:9b-q4_K_M"
GPU_LOCK_PATH = Path("/tmp/neton_gpu.lock")

Category = Literal[
    "MIL_ACTIVITY",
    "MARITIME_SANCTION",
    "AIRSPACE_CLOSURE",
    "EW_INTERFERENCE",
    "INFRA_OUTAGE",
    "DIPLOMATIC_SIGNAL",
    "DEADLINE_NO_EXECUTION",
    "STAND_DOWN",
    "ROUTINE_NOISE",
    "LIKELY_SPIN_OR_FAKE",
]

SignalVsNoise = Literal[
    "CONFIRMED_PHYSICAL",
    "MIXED",
    "NARRATIVE_ONLY",
    "DEADLINE_NO_EXECUTION",
    "LIKELY_NOISE",
]

PredictionMarketSignal = Literal[
    "CONFIRMING",
    "DECOUPLING_SPIN",
    "NEUTRAL",
    "UNAVAILABLE",
]

_STAND_DOWN_TEXT_RE = re.compile(
    r"\b(postpon\w*|delay\w*|extend\w*|pause\w*|truce|ceasefire|mediat\w*|negotiat\w*|"
    r"mou|talks?|suspend\w*|call(?:ed)?[\s_-]*off|cancel\w*|hold[\s_-]*off|"
    r"rul(?:e|ed)[\s_-]*out|de-?escalat\w*|stand[\s_-]*down|resum\w*[\s_-]*flights?)\b",
    re.IGNORECASE,
)
_DIPLO_COOP_ROOTS = {"03", "04", "05", "06", "08"}
_THREAT_ONLY_ROOTS = {"13", "15"}
_KINETIC_ACTION_ROOTS = {"18", "19", "20"}

DOMAIN_TO_PHYSICAL_FAMILY: dict[str, str] = {
    "ADS-B/MIL": "AIR_TANKER_ISR",
    "AIR_TANKER_ISR": "AIR_TANKER_ISR",
    "CIVIL_AIR_AVOIDANCE": "CIVIL_AIR_AVOIDANCE",
    "CZIB/NOTAM": "AIRSPACE_ADVISORY",
    "AIRSPACE_ADVISORY": "AIRSPACE_ADVISORY",
    "AIS/OFAC": "MARITIME_EVASIVE",
    "MARITIME_EVASIVE": "MARITIME_EVASIVE",
    "GPSJam/EW": "EW_GNSS_CLEAN",
    "EW_GNSS_CLEAN": "EW_GNSS_CLEAN",
    "IODA/BGP": "INFRA_OUTAGE",
    "INFRA_OUTAGE": "INFRA_OUTAGE",
    "Sentinel-2": "SAR_OPTICAL",
    "FIRMS": "SAR_OPTICAL",
    "SAR_OPTICAL": "SAR_OPTICAL",
}


def map_domain_to_physical_family(domain: str) -> str | None:
    """Map raw sensor domain label to one of the 7 canonical independent physical families."""
    key = str(domain or "").strip()
    if key in DOMAIN_TO_PHYSICAL_FAMILY:
        return DOMAIN_TO_PHYSICAL_FAMILY[key]
    low = key.lower()
    if any(t in low for t in ("tanker", "isr", "awacs", "ads-b", "adsb")):
        return "AIR_TANKER_ISR"
    if "avoid" in low or "rerout" in low:
        return "CIVIL_AIR_AVOIDANCE"
    if "czib" in low or "notam" in low or "kicz" in low:
        return "AIRSPACE_ADVISORY"
    if any(t in low for t in ("ais", "ofac", "sanction", "dark_vessel")):
        return "MARITIME_EVASIVE"
    if "gps" in low or "ew" in low or "gnss" in low:
        return "EW_GNSS_CLEAN"
    if any(t in low for t in ("ioda", "bgp", "outage")):
        return "INFRA_OUTAGE"
    if any(t in low for t in ("sentinel", "sar", "firms")):
        return "SAR_OPTICAL"
    return None


def extract_active_physical_families(physical_signals: list[dict[str, Any]]) -> list[str]:
    """Return sorted unique canonical physical families present in `physical_signals`."""
    fams: set[str] = set()
    for p in physical_signals:
        fam = map_domain_to_physical_family(str(p.get("domain") or ""))
        if fam:
            fams.add(fam)
    return sorted(fams)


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

    # 1. Keyword scan for postponement, pause, truce, mediation, MOU, talks, stand-down
    matched_terms: set[str] = set()
    for t in texts:
        for m in _STAND_DOWN_TEXT_RE.finditer(t):
            matched_terms.add(m.group(0).lower().replace("_", " ").replace("-", " "))
    if matched_terms:
        sample = ",".join(sorted(matched_terms)[:3])
        indicators.append(f"DIPLO_STAND_DOWN_TERMS:{sample}")

    # 2. CAMEO ratios: threat-only (13x,15x) vs kinetic (18x-20x) vs cooperation (03x-06x,08x)
    denom = max(1, cameo_total_count or len(claims))
    threat_n = cameo_threat_count or sum(
        1 for c in claims if str(c.get("root_code") or "") in _THREAT_ONLY_ROOTS
    )
    action_n = cameo_action_count or sum(
        1 for c in claims if str(c.get("root_code") or "") in _KINETIC_ACTION_ROOTS
    )
    deesc_n = cameo_deesc_count or sum(
        1 for c in claims if str(c.get("root_code") or "") in _DIPLO_COOP_ROOTS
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

    # 3. Prediction market decoupling & physical stand-down flags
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


def compute_dual_axis_scores(
    *,
    spike_ratio: float = 1.0,
    threat_vs_action_ratio: float = 0.0,
    official_ratio: float = 0.0,
    narrative_cluster_count: int = 0,
    active_physical_families: list[str],
    counter_indicators: list[str],
    prediction_market_signal: str = "UNAVAILABLE",
) -> tuple[float, float]:
    """Compute normalized (rhetoric_score, physical_commitment_score) in [0.0, 1.0]."""
    # Axis 1: Rhetoric (where to look — never triggers high alert alone)
    spike_norm = min(1.0, max(0.0, (spike_ratio - 1.0) / 3.0))
    threat_norm = min(1.0, threat_vs_action_ratio / 4.0)
    clust_norm = min(1.0, narrative_cluster_count / 6.0)
    rhetoric = max(
        0.0,
        min(
            1.0,
            0.40 * spike_norm + 0.25 * threat_norm + 0.20 * official_ratio + 0.15 * clust_norm,
        ),
    )

    # Axis 2: Physical commitment (whether execution is actually underway)
    n_fam = len(set(active_physical_families))
    if n_fam == 0:
        phys = 0.0
    elif n_fam == 1:
        phys = 0.48
    elif n_fam == 2:
        phys = 0.78
    else:
        phys = min(0.96, 0.78 + 0.08 * (n_fam - 2))

    # Prediction market confirmation / decoupling adjustment
    if prediction_market_signal == "CONFIRMING" and n_fam >= 1:
        phys = min(1.0, phys + 0.08)
    elif prediction_market_signal == "DECOUPLING_SPIN":
        phys = max(0.0, phys - 0.12)

    # Stand-down deduction if physical commitment isn't strongly corroborated
    if counter_indicators and n_fam < 2:
        phys = max(0.0, phys - min(0.20, 0.06 * len(counter_indicators)))

    return round(rhetoric, 3), round(phys, 3)


FAST_PHYSICAL_FAMILIES: frozenset[str] = frozenset(
    {
        "AIR_TANKER_ISR",
        "CIVIL_AIR_AVOIDANCE",
        "AIRSPACE_ADVISORY",
        "EW_GNSS_CLEAN",
        "INFRA_OUTAGE",
    }
)
SLOW_PHYSICAL_FAMILIES: frozenset[str] = frozenset({"SAR_OPTICAL", "MARITIME_EVASIVE"})

EscalationLevel = Literal[
    "L1_WATCH",
    "L2_ELEVATED",
    "L3_HIGH",
    "L4_CONFIRMED",
    "DEADLINE_NO_EXECUTION",
    "STAND_DOWN",
]


def apply_warmup_shrinkage(
    spike_ratio: float,
    baseline_days: float,
    maturity_days: float = 7.0,
) -> float:
    """Conservatively shrink `spike_ratio` toward 1.0 when baseline depth < `maturity_days`."""
    if maturity_days <= 0.0:
        return round(spike_ratio, 3)
    weight = max(0.0, min(1.0, float(baseline_days) / float(maturity_days)))
    return round(1.0 + (float(spike_ratio) - 1.0) * weight, 3)


def split_family_horizons(active_families: list[str]) -> tuple[list[str], list[str]]:
    """Split active independent physical families into (fast_2_12h, slow_cadence)."""
    uniq = sorted(set(active_families))
    fast = [f for f in uniq if f in FAST_PHYSICAL_FAMILIES]
    slow = [f for f in uniq if f in SLOW_PHYSICAL_FAMILIES]
    return fast, slow


def compute_escalation_level(
    *,
    active_physical_families: list[str],
    rhetoric_score: float,
    counter_indicators: list[str],
    prediction_market_signal: str = "UNAVAILABLE",
    compound_closure_confirmed: bool = False,
) -> EscalationLevel:
    """Deterministic AND-gate escalation ladder separating noise, buildup, and execution."""
    n_fam = len(set(active_physical_families))
    if n_fam >= 3 or (compound_closure_confirmed and n_fam >= 2):
        return "L4_CONFIRMED"
    if n_fam >= 2 or compound_closure_confirmed:
        return "L3_HIGH"
    if n_fam == 1:
        return "L2_ELEVATED"
    if prediction_market_signal == "CONFIRMING" and rhetoric_score >= 0.50:
        return "L2_ELEVATED"
    if counter_indicators:
        return "DEADLINE_NO_EXECUTION" if rhetoric_score >= 0.35 else "STAND_DOWN"
    return "L1_WATCH"

CAMEO_ROOT_LABELS: dict[str, str] = {
    "01": "public statement",
    "02": "appeal",
    "03": "intent to cooperate",
    "04": "diplomatic consult",
    "05": "diplomatic engagement",
    "06": "material cooperation",
    "07": "aid provision",
    "08": "concession or yield",
    "09": "investigation",
    "10": "demand",
    "11": "criticism or disapproval",
    "12": "rejection",
    "13": "threat or warning",
    "14": "protest",
    "15": "force posture",
    "16": "reduced relations",
    "17": "coercive action",
    "18": "assault",
    "19": "armed clash",
    "20": "mass violence",
}

CAMEO_CODE_LABELS: dict[str, str] = {
    "042": "official visit",
    "043": "host visit",
    "046": "negotiation",
    "051": "praise or endorsement",
    "057": "signed agreement",
    "104": "demand policy change",
    "112": "accusation",
    "120": "rejection",
    "130": "threat",
    "138": "military threat",
    "150": "military posture",
    "154": "mobilization",
    "163": "sanctions or embargo",
    "172": "sanctions imposed",
    "173": "arrest or detention",
    "175": "violent suppression",
    "182": "physical assault",
    "190": "conventional armed clash",
    "193": "small arms clash",
    "194": "artillery clash",
    "195": "airstrike",
}

_OFFICIAL_ACTOR_RE = re.compile(
    r"\b(GOV|MINIST|PRES|PM|MIL|ARMY|NAVY|AIRF|MOD|STATE|PENTAGON|KREMLIN|MINISTRY)\b",
    re.IGNORECASE,
)


_PLACEHOLDER_VERDICTS = {
    "signal",
    "noise",
    "unknown",
    "no_activity",
    "none",
    "n/a",
    "narrative_only",
    "likely_noise",
    "confirmed_physical",
    "mixed",
}


class VerdictModel(BaseModel):
    verdict: str = Field(..., min_length=16, max_length=120)
    category: Category
    signal_vs_noise: SignalVsNoise
    predicted_next: str = Field(..., min_length=16, max_length=140)
    p_materialize: float = Field(..., ge=0.0, le=1.0)
    p_noise_or_spin: float = Field(..., ge=0.0, le=1.0)
    horizon_hours: int = Field(default=72, ge=6, le=168)
    lead_indicators: list[str] = Field(default_factory=list, max_length=3)
    disqualifiers: list[str] = Field(default_factory=list, max_length=3)
    evidence_ids: list[str] = Field(default_factory=list, max_length=12)
    rhetoric_score: float = Field(default=0.0, ge=0.0, le=1.0)
    physical_commitment_score: float = Field(default=0.0, ge=0.0, le=1.0)
    active_physical_families: list[str] = Field(default_factory=list, max_length=7)
    counter_indicators: list[str] = Field(default_factory=list, max_length=6)
    prediction_market_signal: PredictionMarketSignal = "UNAVAILABLE"
    escalation_level: EscalationLevel = "L1_WATCH"
    fast_physical_families: list[str] = Field(default_factory=list, max_length=5)
    slow_physical_families: list[str] = Field(default_factory=list, max_length=4)

    @field_validator("verdict", "predicted_next")
    @classmethod
    def _reject_degenerate_tokens(cls, v: str) -> str:
        s = re.sub(r"\s+", " ", v).strip()
        if s.lower() in _PLACEHOLDER_VERDICTS or len(s.split()) < 4:
            raise ValueError("Must be a blunt 5-12 word factual statement, not a placeholder tag")
        return s


@contextmanager
def _gpu_mutex() -> Iterator[bool]:
    GPU_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with GPU_LOCK_PATH.open("w", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            yield False
            return
        try:
            yield True
        finally:
            with suppress(OSError):
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _trim_words(text: str, max_words: int, max_chars: int = 120) -> str:
    cleaned = re.sub(r"\s+", " ", text.replace("|", " ")).strip(" :.;,-")
    words = cleaned.split()
    if len(words) > max_words:
        cleaned = " ".join(words[:max_words])
    if len(cleaned) > max_chars:
        cut = cleaned[:max_chars]
        if " " in cut:
            cut = cut.rsplit(" ", 1)[0]
        cleaned = cut
    # Never leave a dangling unclosed parenthesis after trimming
    if cleaned.count("(") > cleaned.count(")"):
        cleaned = cleaned.rsplit("(", 1)[0]
    return cleaned.strip(" :.;,-")


def _clean_verdict_name(raw_name: str, max_words: int = 3, max_chars: int = 28) -> str:
    """Strip trailing metadata parentheticals like `(MMSI ...)` and trim cleanly."""
    cleaned = re.sub(r"\s*\((?:MMSI|IMO|ID|FLAG|CALLSIGN)[^)]*\)\s*$", "", raw_name, flags=re.I)
    cleaned = re.sub(r"\s+", " ", cleaned).strip(" :.;,-")
    # If fitting on word boundary would chop an unclosed parenthetical, drop trailing (...) first
    trimmed = _trim_words(cleaned, max_words, max_chars)
    if "(" in trimmed and ")" not in trimmed:
        trimmed = trimmed.split("(", 1)[0].strip(" :.;,-")
    return trimmed or "Target"


def translate_cameo_label(event_code: str | None, event_root_code: str | None) -> str:
    code = str(event_code or "").strip()
    root = str(event_root_code or code[:2]).strip()
    if code in CAMEO_CODE_LABELS:
        return CAMEO_CODE_LABELS[code]
    if root in CAMEO_ROOT_LABELS:
        return CAMEO_ROOT_LABELS[root]
    return "unclassified event"


def _is_official_actor(payload: dict[str, Any]) -> bool:
    for key in ("actor1_code", "actor2_code", "actor1_name", "actor2_name"):
        val = str(payload.get(key) or "")
        if _OFFICIAL_ACTOR_RE.search(val):
            return True
    return False


def format_gdelt_narrative(payload: dict[str, Any], summary: str | None) -> tuple[str, bool, str]:
    """Convert raw pipe-delimited GDELT row into (plain_label, is_official, cluster_key)."""
    action = translate_cameo_label(payload.get("event_code"), payload.get("event_root_code"))
    a1 = str(payload.get("actor1_name") or "").strip().title()
    a2 = str(payload.get("actor2_name") or "").strip().title()
    loc = str(payload.get("action_geo_fullname") or "").split(",")[0].strip()
    if not a1 and summary and "|" in summary:
        parts = [p.strip() for p in summary.split("|")]
        if parts:
            a1 = parts[0].title()
    actors = f"{a1} -> {a2}" if a1 and a2 else (a1 or a2 or loc or "Actor")
    label = f"{actors}: {action}" + (f" ({loc})" if loc else "")
    is_official = _is_official_actor(payload)
    root = str(payload.get("event_root_code") or str(payload.get("event_code") or "")[:2])
    cluster_key = f"{root}:{loc.lower()}:{action}"
    return label[:100], is_official, cluster_key


def _bbox_match(
    lat: float | None,
    lon: float | None,
    *,
    bbox: list[float] | None,
    center_lat: float | None,
    center_lon: float | None,
    radius_km: float = 350.0,
) -> bool:
    if lat is None or lon is None:
        return False
    if bbox and len(bbox) == 4 and bbox[1] <= lat <= bbox[3] and bbox[0] <= lon <= bbox[2]:
        return True
    if center_lat is not None and center_lon is not None:
        return _haversine_km(center_lat, center_lon, lat, lon) <= radius_km
    return False


def _latest_kp(cur: psycopg.Cursor[Any], t_v: datetime, t_k: datetime) -> float | None:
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
        (t_k, t_v),
    )
    row = cur.fetchone()
    if not row or row[0] is None:
        return None
    try:
        return float(row[0])
    except (TypeError, ValueError):
        return None


def _stable_input_hash(packet: dict[str, Any]) -> str:
    raw = json.dumps(packet, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


def build_verdict_context(
    conn: psycopg.Connection[Any],
    *,
    target: dict[str, Any],
    t_v: datetime,
    t_k: datetime,
    lookback_hours: int = 72,
    use_live_connectors: bool = True,
    allow_connector_network: bool = False,
) -> tuple[dict[str, Any], set[str], str]:
    """Assemble strictly bitemporal JSON context for a target at `(t_v, t_k)`.

    Zero lookahead guarantee: every SQL query filters `ingested_at <= t_k` and
    `event_time <= t_v` (or `source_event_time <= t_v` for feed_items).
    """
    tv = t_v.astimezone(UTC)
    tk = t_k.astimezone(UTC)
    window_start = tv - timedelta(hours=lookback_hours)

    target_id = str(target["verdict_id"])
    name = str(target.get("name") or target_id)
    lat = float(target["lat"]) if target.get("lat") is not None else None
    lon = float(target["lon"]) if target.get("lon") is not None else None
    raw_bbox = target.get("bbox")
    bbox = [float(x) for x in raw_bbox] if isinstance(raw_bbox, list) and len(raw_bbox) == 4 else []
    radius_km = float(target.get("radius_km") or 380.0)
    target_keywords = [str(k).lower() for k in (target.get("keywords") or []) if str(k).strip()]
    if not target_keywords:
        tokens = [
            tok.lower()
            for tok in re.split(r"[^a-zA-Z0-9]+", name)
            if len(tok) >= 4 and tok.lower() not in {"united", "states", "port", "strait", "active"}
        ]
        target_keywords = tokens[:4]

    physical_signals: list[dict[str, Any]] = []
    narrative_buckets: dict[str, dict[str, Any]] = {}
    contradictions: list[str] = []
    valid_ids: set[str] = set()

    with conn.cursor() as cur:
        kp_val = _latest_kp(cur, tv, tk)
        high_kp = kp_val is not None and kp_val >= 5.0
        if high_kp and kp_val is not None:
            contradictions.append(f"HIGH_KP_SOLAR_STORM (Kp={kp_val:.2f})")

        # 1. Active fusion_alerts strictly as of (t_v, t_k)
        cur.execute(
            """
            SELECT alert_key, alert_type, severity, score, title, lat, lon, evidence
            FROM (
                SELECT DISTINCT ON (alert_key)
                    alert_key, alert_type, severity, score, title, lat, lon,
                    evidence, suppressed_reason, valid_range, ingested_at
                FROM fusion_alerts
                WHERE ingested_at <= %s
                ORDER BY alert_key, ingested_at DESC
            ) a
            WHERE a.suppressed_reason IS NULL
              AND (a.valid_range IS NULL OR lower(a.valid_range) <= %s)
              AND (a.ingested_at >= %s OR a.alert_type = 'sanctioned_or_dark_vessel')
            ORDER BY a.score DESC, a.alert_key ASC
            LIMIT 400
            """,
            (tk, tv, window_start),
        )
        ew_alerts = 0
        mil_alerts = 0
        ais_ofac_alerts = 0
        for row in cur.fetchall():
            al_key, al_type, sev, score, title, alat, alon, ev_json = row
            if not _bbox_match(
                float(alat) if alat is not None else None,
                float(alon) if alon is not None else None,
                bbox=bbox,
                center_lat=lat,
                center_lon=lon,
                radius_km=radius_km,
            ):
                continue
            ev_id = f"alert:{al_key}"
            if al_type == "ew_jamming_candidate":
                if high_kp:
                    # Do NOT treat geomagnetic storm noise as verified EW physical anomaly
                    continue
                ew_alerts += 1
                domain = "GPSJam/EW"
            elif al_type == "sanctioned_or_dark_vessel":
                ais_ofac_alerts += 1
                domain = "AIS/OFAC"
            elif al_type in ("isr_awacs_loiter", "tanker_racetrack_orbit"):
                mil_alerts += 1
                domain = "ADS-B/MIL"
            elif al_type == "h3_convergence":
                domain = "CONVERGENCE"
            else:
                domain = str(al_type).upper()

            if len(physical_signals) < 12:
                ev_map = ev_json if isinstance(ev_json, dict) else {}
                short = _trim_words(str(title or al_type), 12, 90)
                if ev_map.get("mmsi"):
                    short = f"{short} (MMSI {ev_map['mmsi']})"
                physical_signals.append(
                    {
                        "id": ev_id,
                        "domain": domain,
                        "severity": str(sev),
                        "score": round(float(score or 0.0), 1),
                        "detail": short,
                    }
                )
                valid_ids.add(ev_id)

        # 2. Events strictly bitemporal (latest revision <= t_k, drop retract, event_time in window)
        cur.execute(
            """
            SELECT id, logical_key, source_id, event_type, severity, lat, lon, summary, payload
            FROM (
                SELECT DISTINCT ON (logical_key)
                    id, logical_key, record_kind, source_id, event_type, severity,
                    event_time, lat, lon, summary, payload
                FROM events
                WHERE ingested_at <= %s
                  AND event_time <= %s
                  AND event_time >= %s
                ORDER BY logical_key, ingested_at DESC, revision_no DESC
            ) e
            WHERE e.record_kind <> 'retract'
            ORDER BY e.event_time DESC, e.logical_key ASC
            LIMIT 1200
            """,
            (tk, tv, window_start),
        )
        for row in cur.fetchall():
            _eid, lk, src_id, ev_type, sev, elat, elon, summary, payload_raw = row
            if not _bbox_match(
                float(elat) if elat is not None else None,
                float(elon) if elon is not None else None,
                bbox=bbox,
                center_lat=lat,
                center_lon=lon,
                radius_km=radius_km,
            ):
                continue
            payload = payload_raw if isinstance(payload_raw, dict) else {}
            ev_id = f"ev:{str(lk)[:20]}"

            if src_id in ("gdelt_events",):
                label, is_official, ckey = format_gdelt_narrative(payload, summary)
                src_count = int(payload.get("num_sources") or 1)
                goldstein = float(payload.get("goldstein_scale") or 0.0)
                root_code = str(payload.get("event_root_code") or "")
                bucket = narrative_buckets.get(ckey)
                if bucket is None:
                    narrative_buckets[ckey] = {
                        "id": ev_id,
                        "claim": label,
                        "source_count": src_count,
                        "mentions": 1,
                        "official_or_gov": is_official,
                        "goldstein_min": round(goldstein, 1),
                        "root_code": root_code,
                    }
                    valid_ids.add(ev_id)
                else:
                    bucket["mentions"] += 1
                    bucket["source_count"] = max(bucket["source_count"], src_count)
                    bucket["official_or_gov"] = bucket["official_or_gov"] or is_official
                    bucket["goldstein_min"] = min(bucket["goldstein_min"], round(goldstein, 1))
            elif (
                src_id in ("firms", "gdacs", "sentinel2", "ioda", "bgp", "usgs", "nasa_eonet")
                and len(physical_signals) < 16
            ):
                domain_map = {
                    "firms": "FIRMS",
                    "sentinel2": "Sentinel-2",
                    "ioda": "IODA/BGP",
                    "bgp": "IODA/BGP",
                    "gdacs": "GDACS",
                    "usgs": "SEISMIC",
                    "nasa_eonet": "HAZARD",
                }
                physical_signals.append(
                    {
                        "id": ev_id,
                        "domain": domain_map.get(str(src_id), str(src_id).upper()),
                        "severity": str(sev or 50),
                        "score": float(sev or 50),
                        "detail": _trim_words(str(summary or ev_type), 12, 90),
                    }
                )
                valid_ids.add(ev_id)

        # 3. Feed items (EASA CZIB/NOTAM, CISA KEV, IODA, SEC) strictly as of (t_v, t_k)
        cur.execute(
            """
            SELECT DISTINCT ON (logical_key)
                logical_key, source_id, domain, severity, title, metadata
            FROM feed_items
            WHERE ingested_at <= %s
              AND (source_event_time IS NULL OR source_event_time <= %s)
              AND (
                  logical_key LIKE 'easa:czib%%'
                  OR source_id IN ('ioda', 'bgp', 'cisa_kev', 'nws_alerts')
                  OR domain IN ('aviation', 'maritime', 'infra', 'outage')
              )
            ORDER BY logical_key, ingested_at DESC
            LIMIT 120
            """,
            (tk, tv),
        )
        for row in cur.fetchall():
            lk, src_id, domain, sev, title, meta_raw = row
            meta = meta_raw if isinstance(meta_raw, dict) else {}
            haystack = f"{lk} {title} {json.dumps(meta)}".lower()
            matched = any(kw in haystack for kw in target_keywords)
            if (
                not matched
                and str(lk).startswith("easa:czib:")
                and lat is not None
                and lon is not None
                and "mufh" in haystack
            ):
                # Match Havana / Cuba / MUFH specifically by coordinates when target is nearby
                matched = _haversine_km(lat, lon, 23.13, -82.38) <= max(radius_km, 700.0)
            if not matched:
                continue
            ev_id = f"feed:{str(lk)[:24]}"
            if str(lk).startswith("easa:czib:") or src_id in ("ioda", "bgp", "nws_alerts"):
                dom_lbl = "CZIB/NOTAM" if "czib" in str(lk).lower() else str(src_id).upper()
                if len(physical_signals) < 18:
                    physical_signals.append(
                        {
                            "id": ev_id,
                            "domain": dom_lbl,
                            "severity": str(sev or "high"),
                            "score": 85.0 if str(sev) in ("high", "critical") else 60.0,
                            "detail": _trim_words(str(title or lk), 12, 95),
                        }
                    )
                    valid_ids.add(ev_id)

        # 4. Warmup status from target hotspot (if available at <= t_k)
        if target.get("warmup_baseline"):
            contradictions.append("WARMUP_BASELINE")

    # Sort narrative clusters by mentions & negative goldstein (conflict signal first)
    narrative_claims = sorted(
        narrative_buckets.values(),
        key=lambda c: (int(c["mentions"]), -float(c["goldstein_min"])),
        reverse=True,
    )[:8]
    # Keep valid_ids aligned with included narrative claims only
    included_narrative_ids = {str(c["id"]) for c in narrative_claims}
    included_physical_ids = {str(p["id"]) for p in physical_signals}
    valid_ids = included_narrative_ids | included_physical_ids

    if not physical_signals:
        contradictions.append("NO_PHYSICAL_CORROBORATION")
    if ais_ofac_alerts == 0 and any(
        "maritime" in name.lower() or "port" in name.lower() or "strait" in name.lower()
        for _ in [0]
    ):
        contradictions.append("ZERO_AIS_OFAC_CORROBORATION")
    if narrative_claims and all(int(c["source_count"]) <= 1 for c in narrative_claims):
        contradictions.append("SINGLE_SOURCE_NARRATIVE")
    if narrative_claims and all(bool(c["official_or_gov"]) for c in narrative_claims):
        contradictions.append("OFFICIAL_RHETORIC_ONLY")

    # 5. Live Silver physical connectors (strictly <= (t_v, t_k), zero lookahead)
    compound_closure_confirmed = False
    market_signal: PredictionMarketSignal = "UNAVAILABLE"
    connector_baseline_days = 0.0
    if use_live_connectors and bbox:
        from pipeline.signal_connectors import (
            compute_air_tanker_isr_and_avoidance,
            compute_airspace_closure_compound,
            compute_ais_evasive_flags,
            compute_ew_and_infra_signals,
            fetch_prediction_market_signal,
        )

        country_iso2 = str(target.get("country_iso2") or "").strip().upper() or None
        air_sig = compute_air_tanker_isr_and_avoidance(conn, bbox=bbox, t_v=tv, t_k=tk)
        connector_baseline_days = max(
            connector_baseline_days, float(air_sig.get("baseline_days") or 0.0)
        )
        if air_sig.get("civil_avoidance_flagged"):
            ev_id = f"adsb:civil_drop:{int(air_sig.get('civil_drop_pct') or 0)}pct"
            if ev_id not in valid_ids and len(physical_signals) < 20:
                physical_signals.append(
                    {
                        "id": ev_id,
                        "domain": "CIVIL_AIR_AVOIDANCE",
                        "severity": "high",
                        "score": 82.0,
                        "detail": (
                            f"Civil air drop {air_sig['civil_drop_pct']}% vs baseline"
                        ),
                    }
                )
                valid_ids.add(ev_id)
        if air_sig.get("tanker_isr_active") and not any(
            p.get("domain") == "ADS-B/MIL" for p in physical_signals
        ):
            ev_id = f"adsb:tanker_isr:{int(air_sig.get('tanker_isr_recent_6h') or 0)}"
            if ev_id not in valid_ids and len(physical_signals) < 20:
                physical_signals.append(
                    {
                        "id": ev_id,
                        "domain": "AIR_TANKER_ISR",
                        "severity": "medium",
                        "score": 68.0,
                        "detail": (
                            f"Tanker/ISR surge z={air_sig.get('mil_z_score')} "
                            f"(6h={air_sig.get('tanker_isr_recent_6h')})"
                        ),
                    }
                )
                valid_ids.add(ev_id)

        firs = ["MUFH"] if any(k in target_keywords for k in ("mufh", "cuba", "havana")) else []
        closure_sig = compute_airspace_closure_compound(
            conn,
            fir_codes=firs,
            civil_avoidance_flagged=bool(air_sig.get("civil_avoidance_flagged")),
            t_v=tv,
            t_k=tk,
            allow_network=allow_connector_network,
        )
        compound_closure_confirmed = bool(closure_sig.get("compound_closure_confirmed"))
        if closure_sig.get("kicz_firs") and not any(
            p.get("domain") in ("CZIB/NOTAM", "AIRSPACE_ADVISORY") for p in physical_signals
        ):
            ev_id = f"faa:kicz:{','.join(closure_sig['kicz_firs'][:2])}"
            if len(physical_signals) < 20:
                physical_signals.append(
                    {
                        "id": ev_id,
                        "domain": "AIRSPACE_ADVISORY",
                        "severity": "high",
                        "score": 80.0,
                        "detail": f"FAA KICZ active for {','.join(closure_sig['kicz_firs'][:3])}",
                    }
                )
                valid_ids.add(ev_id)

        ais_sig = compute_ais_evasive_flags(conn, bbox=bbox, t_v=tv, t_k=tk)
        connector_baseline_days = max(
            connector_baseline_days, float(ais_sig.get("baseline_days") or 0.0)
        )
        if ais_sig.get("evasive_active") and not any(
            p.get("domain") in ("AIS/OFAC", "MARITIME_EVASIVE") for p in physical_signals
        ):
            ev_id = (
                f"ais:dark_gaps:{ais_sig['dark_gap_vessels']}"
                if ais_sig.get("dark_gap_vessels", 0) >= 3
                else f"ais:slowdowns:{ais_sig['slowdown_vessels']}"
            )
            if len(physical_signals) < 20:
                physical_signals.append(
                    {
                        "id": ev_id,
                        "domain": "MARITIME_EVASIVE",
                        "severity": "medium",
                        "score": 66.0,
                        "detail": (
                            f"AIS dark_gaps={ais_sig['dark_gap_vessels']} "
                            f"slowdowns={ais_sig['slowdown_vessels']}"
                        ),
                    }
                )
                valid_ids.add(ev_id)

        ew_infra = compute_ew_and_infra_signals(
            conn,
            bbox=bbox,
            country_iso2=country_iso2,
            t_v=tv,
            t_k=tk,
            kp_index=kp_val,
        )
        if ew_infra.get("ew_clean_active") and not any(
            p.get("domain") in ("GPSJam/EW", "EW_GNSS_CLEAN") for p in physical_signals
        ):
            ev_id = f"gpsjam:clean_cells:{ew_infra['clean_ew_cells']}"
            if len(physical_signals) < 20:
                physical_signals.append(
                    {
                        "id": ev_id,
                        "domain": "EW_GNSS_CLEAN",
                        "severity": "medium",
                        "score": 65.0,
                        "detail": f"GPSJam clean cells={ew_infra['clean_ew_cells']} (Kp<5.0)",
                    }
                )
                valid_ids.add(ev_id)
        if ew_infra.get("infra_outage_active") and not any(
            p.get("domain") in ("IODA/BGP", "INFRA_OUTAGE") for p in physical_signals
        ):
            ev_id = f"ioda:outage:{country_iso2}:{ew_infra['infra_outage_hits']}"
            if len(physical_signals) < 20:
                physical_signals.append(
                    {
                        "id": ev_id,
                        "domain": "INFRA_OUTAGE",
                        "severity": "high",
                        "score": 78.0,
                        "detail": f"IODA/BGP high outages={ew_infra['infra_outage_hits']}",
                    }
                )
                valid_ids.add(ev_id)

        mkt_query = "strike Cuba" if country_iso2 == "CU" else (
            "strikes Iran" if country_iso2 == "IR" else name
        )
        mkt_res = fetch_prediction_market_signal(
            mkt_query,
            theater_iso2=country_iso2,
            t_c=tk,
            rhetoric_elevated=len(narrative_buckets) >= 3,
            allow_network=allow_connector_network,
        )
        raw_ms = str(mkt_res.get("signal") or "UNAVAILABLE")
        if raw_ms in ("CONFIRMING", "DECOUPLING_SPIN", "NEUTRAL", "UNAVAILABLE"):
            market_signal = raw_ms  # type: ignore[assignment]

    active_families = extract_active_physical_families(physical_signals)
    fast_fams, slow_fams = split_family_horizons(active_families)
    official_cnt = sum(1 for c in narrative_claims if bool(c.get("official_or_gov")))
    official_ratio = official_cnt / max(1, len(narrative_claims)) if narrative_claims else 0.0
    counter_inds, cameo_ratios = extract_counter_indicators(
        narrative_claims=narrative_claims,
        prediction_market_signal=market_signal,
    )
    raw_spike = 1.0 + 0.15 * len(narrative_claims)
    eff_spike = (
        apply_warmup_shrinkage(raw_spike, connector_baseline_days)
        if target.get("warmup_baseline") or connector_baseline_days < 3.0
        else raw_spike
    )
    rhetoric_score, phys_score = compute_dual_axis_scores(
        spike_ratio=eff_spike,
        threat_vs_action_ratio=cameo_ratios["cameo_threat_vs_action_ratio"],
        official_ratio=official_ratio,
        narrative_cluster_count=len(narrative_claims),
        active_physical_families=active_families,
        counter_indicators=counter_inds,
        prediction_market_signal=market_signal,
    )
    esc_level = compute_escalation_level(
        active_physical_families=active_families,
        rhetoric_score=rhetoric_score,
        counter_indicators=counter_inds,
        prediction_market_signal=market_signal,
        compound_closure_confirmed=compound_closure_confirmed,
    )

    packet: dict[str, Any] = {
        "target_id": target_id,
        "name": name,
        "t_v": tv.isoformat(),
        "t_k": tk.isoformat(),
        "kp_index": round(kp_val, 2) if kp_val is not None else None,
        "rhetoric_score": rhetoric_score,
        "physical_commitment_score": phys_score,
        "active_physical_families": active_families,
        "fast_physical_families": fast_fams,
        "slow_physical_families": slow_fams,
        "escalation_level": esc_level,
        "compound_closure_confirmed": compound_closure_confirmed,
        "baseline_days": connector_baseline_days,
        "counter_indicators": counter_inds,
        "cameo_threat_vs_action_ratio": cameo_ratios["cameo_threat_vs_action_ratio"],
        "cameo_deescalation_ratio": cameo_ratios["cameo_deescalation_ratio"],
        "prediction_market_signal": market_signal,
        "physical_signals": physical_signals,
        "narrative_claims": narrative_claims,
        "contradictions_or_missing": sorted(set(contradictions)),
        "counts": {
            "physical": len(physical_signals),
            "physical_families": len(active_families),
            "narrative_clusters": len(narrative_claims),
            "ew_alerts": ew_alerts,
            "mil_alerts": mil_alerts,
            "ais_ofac_alerts": ais_ofac_alerts,
        },
    }
    return packet, valid_ids, _stable_input_hash(packet)


def apply_verdict_guardrails(
    verdict: VerdictModel,
    context: dict[str, Any],
    valid_evidence_ids: set[str],
) -> tuple[VerdictModel, list[str]]:
    """Enforce deterministic anti-hallucination, AND-gate, and counter-indicator guardrails."""
    flags: list[str] = []
    data = verdict.model_dump()

    # Trim lists & terse wording
    data["verdict"] = _trim_words(data["verdict"], 11, 100)
    data["predicted_next"] = _trim_words(data["predicted_next"], 13, 120)
    data["lead_indicators"] = [
        _trim_words(x, 6, 48) for x in data["lead_indicators"][:3] if x.strip()
    ]
    data["disqualifiers"] = [_trim_words(x, 6, 48) for x in data["disqualifiers"][:3] if x.strip()]

    # Always synchronize deterministic dual-axis telemetry from verified context
    physical_signals = list(context.get("physical_signals") or [])
    ctx_fams = context.get("active_physical_families")
    active_fams = (
        sorted(set(str(x) for x in ctx_fams if x))
        if isinstance(ctx_fams, list)
        else extract_active_physical_families(physical_signals)
    )
    counter_inds = list(context.get("counter_indicators") or [])
    data["active_physical_families"] = active_fams[:7]
    data["counter_indicators"] = [str(x)[:64] for x in counter_inds[:6]]
    if context.get("rhetoric_score") is not None:
        data["rhetoric_score"] = float(context["rhetoric_score"])
    if context.get("physical_commitment_score") is not None:
        data["physical_commitment_score"] = float(context["physical_commitment_score"])
    mkt_sig = str(context.get("prediction_market_signal") or "UNAVAILABLE")
    if mkt_sig in ("CONFIRMING", "DECOUPLING_SPIN", "NEUTRAL", "UNAVAILABLE"):
        data["prediction_market_signal"] = mkt_sig
    fast_fams, slow_fams = split_family_horizons(active_fams)
    data["fast_physical_families"] = fast_fams
    data["slow_physical_families"] = slow_fams
    compound_closure = bool(context.get("compound_closure_confirmed"))
    esc_level = compute_escalation_level(
        active_physical_families=active_fams,
        rhetoric_score=float(data["rhetoric_score"]),
        counter_indicators=list(data["counter_indicators"]),
        prediction_market_signal=str(data["prediction_market_signal"]),
        compound_closure_confirmed=compound_closure,
    )
    data["escalation_level"] = esc_level

    # Guardrail 1: evidence_ids must exist verbatim in input packet
    cited = [str(eid).strip() for eid in data["evidence_ids"] if str(eid).strip()]
    bad_ids = [eid for eid in cited if eid not in valid_evidence_ids]
    good_ids = [eid for eid in cited if eid in valid_evidence_ids]
    if bad_ids:
        flags.append(f"invalid_evidence_id_downgrade:{len(bad_ids)}")
        data["evidence_ids"] = good_ids
        data["signal_vs_noise"] = "LIKELY_NOISE"
        data["p_materialize"] = min(float(data["p_materialize"]), 0.25)
        data["p_noise_or_spin"] = max(float(data["p_noise_or_spin"]), 0.70)
    else:
        data["evidence_ids"] = good_ids

    # Guardrail 2: Strict AND-gate on independent physical families
    n_fam = len(active_fams)
    market_confirming_high_rhet = (
        data["prediction_market_signal"] == "CONFIRMING"
        and float(data["rhetoric_score"]) >= 0.50
    )
    if n_fam == 0:
        cap = 0.50 if market_confirming_high_rhet else 0.35
        if float(data["p_materialize"]) > cap:
            data["p_materialize"] = cap
        if data["signal_vs_noise"] in ("CONFIRMED_PHYSICAL", "MIXED"):
            data["signal_vs_noise"] = (
                "DEADLINE_NO_EXECUTION" if counter_inds else "NARRATIVE_ONLY"
            )
        if counter_inds:
            data["p_materialize"] = max(
                0.05, round(float(data["p_materialize"]) - 0.08 * min(2, len(counter_inds)), 3)
            )
            data["p_noise_or_spin"] = max(float(data["p_noise_or_spin"]), 0.72)
            if data["category"] in ("DIPLOMATIC_SIGNAL", "MIL_ACTIVITY", "ROUTINE_NOISE"):
                data["category"] = "DEADLINE_NO_EXECUTION"
            flags.append("counter_indicator_deduction")
        if "SINGLE_SOURCE_NARRATIVE" in (context.get("contradictions_or_missing") or []):
            data["p_noise_or_spin"] = max(float(data["p_noise_or_spin"]), 0.65)
        flags.append(
            "and_gate_0_families_mkt_confirm_cap_050"
            if market_confirming_high_rhet
            else "and_gate_0_families_cap_035"
        )
    elif n_fam == 1 and not compound_closure:
        # Single physical family caps at 0.55 unless corroborated by a second independent family
        if float(data["p_materialize"]) > 0.55:
            data["p_materialize"] = 0.55
            flags.append("and_gate_1_family_cap_055")
        if data["signal_vs_noise"] == "CONFIRMED_PHYSICAL":
            data["signal_vs_noise"] = "MIXED"
        if counter_inds:
            data["p_materialize"] = max(
                0.05, round(float(data["p_materialize"]) - 0.06 * min(2, len(counter_inds)), 3)
            )
            data["p_noise_or_spin"] = max(float(data["p_noise_or_spin"]), 0.45)
            flags.append("counter_indicator_deduction")
    # n_fam >= 2 or compound_closure: allowed >= 0.60 (CONFIRMED_PHYSICAL)

    return VerdictModel.model_validate(data), flags


def deterministic_verdict_fallback(
    context: dict[str, Any],
    valid_evidence_ids: set[str],
) -> tuple[VerdictModel, list[str]]:
    """Honest, terse rule-based verdict derived strictly from verified context."""
    phys: list[dict[str, Any]] = context.get("physical_signals") or []
    narr: list[dict[str, Any]] = context.get("narrative_claims") or []
    contras: list[str] = list(context.get("contradictions_or_missing") or [])
    counts = context.get("counts") or {}
    name = _clean_verdict_name(str(context.get("name") or "Target"), 3, 28)

    domains = {str(p.get("domain") or "") for p in phys}
    ev_ids = [str(p["id"]) for p in phys[:4]] + [str(n["id"]) for n in narr[:2]]
    ev_ids = [eid for eid in ev_ids if eid in valid_evidence_ids][:6]

    has_czib = "CZIB/NOTAM" in domains
    has_ofac = "AIS/OFAC" in domains or int(counts.get("ais_ofac_alerts") or 0) > 0
    has_mil = "ADS-B/MIL" in domains or int(counts.get("mil_alerts") or 0) > 0
    has_ew = "GPSJam/EW" in domains or int(counts.get("ew_alerts") or 0) > 0
    has_ioda = "IODA/BGP" in domains
    has_conv = "CONVERGENCE" in domains
    hostile_narr = [n for n in narr if float(n.get("goldstein_min") or 0.0) <= -3.0]
    official_only = "OFFICIAL_RHETORIC_ONLY" in contras
    single_src = "SINGLE_SOURCE_NARRATIVE" in contras

    lead: list[str] = []
    disq: list[str] = []
    if "WARMUP_BASELINE" in contras:
        disq.append("warmup baseline")
    if any("HIGH_KP" in c for c in contras):
        disq.append("high geomagnetic Kp")
    if single_src:
        disq.append("single-source claims")
    if official_only:
        disq.append("official rhetoric only")
    if not phys:
        disq.append("no physical signal")

    if has_ofac:
        cat: Category = "MARITIME_SANCTION"
        svn: SignalVsNoise = "CONFIRMED_PHYSICAL"
        verdict = f"Sanctioned vessel active near {name}"
        pred = "Port denial or dark-AIS transit check next 72h"
        p_mat, p_noise = 0.78, 0.14
        lead = ["OFAC SDN match", "AIS position fix"]
    elif has_czib:
        cat = "AIRSPACE_CLOSURE"
        svn = "CONFIRMED_PHYSICAL"
        verdict = f"Active airspace restriction over {name}"
        pred = "Diversions persist; watch adjacent NOTAM updates"
        p_mat, p_noise = 0.80, 0.12
        lead = ["EASA CZIB active"] + (["MIL air nearby"] if has_mil else [])
    elif has_ioda:
        cat = "INFRA_OUTAGE"
        svn = "CONFIRMED_PHYSICAL"
        verdict = f"Active infra outage signal in {name}"
        pred = "Routing degradation persists until restoration"
        p_mat, p_noise = 0.72, 0.18
        lead = ["IODA/BGP anomaly"]
    elif has_mil and has_ew:
        cat = "EW_INTERFERENCE"
        svn = "CONFIRMED_PHYSICAL"
        verdict = f"MIL air ops with GNSS jamming near {name}"
        pred = "Continued ISR/tanker sorties and navigation alerts"
        p_mat, p_noise = 0.70, 0.22
        lead = ["ADS-B MIL loiter", "GPSJam low Kp"]
    elif has_mil and hostile_narr:
        cat = "MIL_ACTIVITY"
        svn = "MIXED"
        verdict = f"MIL sorties paired with tense claims in {name}"
        pred = "Follow-on sorties or escalation headlines next 48h"
        p_mat, p_noise = 0.58, 0.34
        lead = ["ADS-B MIL track", "hostile CAMEO tone"]
    elif has_mil:
        cat = "MIL_ACTIVITY"
        svn = "MIXED" if not has_conv else "CONFIRMED_PHYSICAL"
        verdict = f"Elevated military air activity near {name}"
        pred = "Routine tanker/ISR rotation unless narrative spikes"
        p_mat, p_noise = 0.46 if not has_conv else 0.62, 0.42
        lead = ["ADS-B MIL track"] + (["H3 convergence"] if has_conv else [])
        if "routine training risk" not in disq:
            disq.append("routine training risk")
    elif has_ew:
        cat = "EW_INTERFERENCE"
        svn = "CONFIRMED_PHYSICAL" if int(counts.get("ew_alerts") or 0) >= 3 else "MIXED"
        verdict = f"Low-Kp GNSS interference cluster over {name}"
        pred = "Localized jamming continues without airspace closure"
        p_mat, p_noise = 0.52, 0.35
        lead = ["GPSJam low Kp"]
    elif len(phys) >= 1 and narr:
        cat = "DIPLOMATIC_SIGNAL" if not hostile_narr else "MIL_ACTIVITY"
        svn = "MIXED"
        verdict = f"Minor physical plus headline activity in {name}"
        pred = "Likely stable unless second sensor confirms"
        p_mat, p_noise = 0.38, 0.48
        lead = [next(iter(domains))[:18], f"{len(narr)} claim clusters"]
    elif narr:
        if official_only or single_src or hostile_narr:
            cat = "LIKELY_SPIN_OR_FAKE" if (official_only and single_src) else "DIPLOMATIC_SIGNAL"
            svn = "LIKELY_NOISE" if (official_only and single_src) else "NARRATIVE_ONLY"
            verdict = f"Unverified narrative only in {name}"
            pred = "Headline wave likely fades without physical follow-up"
            p_mat = 0.18 if svn == "LIKELY_NOISE" else 0.28
            p_noise = 0.78 if svn == "LIKELY_NOISE" else 0.62
        else:
            cat = "ROUTINE_NOISE"
            svn = "NARRATIVE_ONLY"
            verdict = f"Routine uncorroborated news in {name}"
            pred = "No physical escalation expected next 72h"
            p_mat, p_noise = 0.16, 0.74
        lead = [f"{len(narr)} claim clusters"]
    else:
        cat = "ROUTINE_NOISE"
        svn = "LIKELY_NOISE"
        verdict = f"No actionable anomaly detected in {name}"
        pred = "Baseline conditions continue next 72h"
        p_mat, p_noise = 0.08, 0.85
        lead = []
        disq = ["zero active signals"]

    raw = VerdictModel(
        verdict=_trim_words(verdict, 10, 96),
        category=cat,
        signal_vs_noise=svn,
        predicted_next=_trim_words(pred, 12, 112),
        p_materialize=round(p_mat, 3),
        p_noise_or_spin=round(p_noise, 3),
        horizon_hours=72,
        lead_indicators=lead[:3],
        disqualifiers=disq[:3],
        evidence_ids=ev_ids,
    )
    return apply_verdict_guardrails(raw, context, valid_evidence_ids)


def _build_ollama_prompt(context: dict[str, Any]) -> str:
    compact = json.dumps(context, separators=(",", ":"), default=str)
    return (
        "You are a contradiction-first intelligence verdict engine. "
        "Output ONLY valid JSON matching the schema. NO essays, NO markdown, NO preamble.\n"
        "Core Dual-Axis Rules:\n"
        "- Separate `rhetoric_score` (words) from `physical_commitment_score` (costly action).\n"
        "- Loud rhetoric + `counter_indicators` + `0` `active_physical_families` = "
        "`LIKELY_SPIN_OR_FAKE` or `DEADLINE_NO_EXECUTION` "
        "(low `p_materialize <= 0.35`, high `p_noise_or_spin >= 0.70`).\n"
        "- 1 physical family alone = `MIXED` (`p_materialize <= 0.55`).\n"
        "- High alert (`p_materialize >= 0.60`, `CONFIRMED_PHYSICAL`) requires "
        "`>= 2` independent `active_physical_families`.\n"
        "- Reward spotting contradictions between words and costly physical actions "
        "(diplomatic talks/postponements, flat kinetic ratios, market decoupling).\n"
        "- `verdict`: specific 5-10 word blunt sentence. `predicted_next`: 5-12 word forecast.\n"
        "- Cite ONLY exact `id` strings present in `physical_signals` or `narrative_claims`.\n"
        'EXAMPLE={"verdict":"Loud rhetoric without physical commitment or execution",'
        '"category":"DEADLINE_NO_EXECUTION","signal_vs_noise":"DEADLINE_NO_EXECUTION",'
        '"predicted_next":"Deadline likely slips unless physical families converge",'
        '"p_materialize":0.18,"p_noise_or_spin":0.78,"horizon_hours":72,'
        '"lead_indicators":["0 physical families"],"disqualifiers":["diplomatic talks"],'
        '"evidence_ids":["ev:gdelt-1"],"rhetoric_score":0.62,'
        '"physical_commitment_score":0.0,"active_physical_families":[],'
        '"counter_indicators":["DIPLO_COOP_RATIO:0.35"],"prediction_market_signal":"UNAVAILABLE"}\n'
        f"INPUT={compact}"
    )


def call_ollama_verdict(
    context: dict[str, Any],
    valid_evidence_ids: set[str],
    *,
    model: str = OLLAMA_MODEL,
    timeout_s: float = 40.0,
) -> tuple[VerdictModel, str, list[str]]:
    """Run local Ollama structured JSON verdict with GPU mutex, keep_alive=0, 1 retry."""
    schema = VerdictModel.model_json_schema()
    prompt = _build_ollama_prompt(context)

    with _gpu_mutex() as got_gpu:
        if not got_gpu:
            fb, flags = deterministic_verdict_fallback(context, valid_evidence_ids)
            return fb, "deterministic_fallback:gpu_busy", flags

        last_err = ""
        for attempt in range(2):
            cur_prompt = (
                prompt
                if attempt == 0
                else f"{prompt}\nPREVIOUS_ERROR={last_err[:180]}. Fix JSON schema strictly."
            )
            try:
                payload: dict[str, Any] = {
                    "model": model,
                    "prompt": cur_prompt,
                    "format": schema,
                    "stream": False,
                    "keep_alive": 0,
                    "options": {"temperature": 0.0, "num_ctx": 4096, "num_predict": 260},
                }
                if model.startswith("qwen3"):
                    payload["think"] = False
                resp = httpx.post(OLLAMA_URL, json=payload, timeout=timeout_s)
                resp.raise_for_status()
                raw_text = str(resp.json().get("response") or "").strip()
                parsed = VerdictModel.model_validate_json(raw_text)
                checked, flags = apply_verdict_guardrails(parsed, context, valid_evidence_ids)
                mode = (
                    "guardrail_downgraded"
                    if any("invalid_evidence_id" in f for f in flags)
                    else f"ollama:{model}"
                )
                return checked, mode, flags
            except (httpx.HTTPError, json.JSONDecodeError, ValidationError, ValueError) as exc:
                last_err = str(exc)

    fb, flags = deterministic_verdict_fallback(context, valid_evidence_ids)
    flags.append("ollama_fallback")
    return fb, "deterministic_fallback", flags


def discover_verdict_targets(
    conn: psycopg.Connection[Any],
    *,
    t_v: datetime,
    t_k: datetime,
    max_targets: int = 15,
) -> list[dict[str, Any]]:
    """Select active hotspots (L2+ or L1 with physical anomaly) plus critical alerts/CZIB."""
    tv = t_v.astimezone(UTC)
    tk = t_k.astimezone(UTC)
    targets: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    with conn.cursor() as cur:
        # 1. Hotspots strictly at max(t_k) <= tk
        cur.execute(
            """
            SELECT hotspot_id, name, lat, lon, bbox, level, score,
                   gpsjam_cells, mil_aircraft_count, alert_count, warmup_baseline
            FROM hotspots
            WHERE t_k = (SELECT max(t_k) FROM hotspots WHERE t_k <= %s)
              AND (
                  level IN ('L2_ELEVATED', 'L3_HIGH', 'L4_UNCORROBORATED', 'L4_CONFIRMED')
                  OR (level = 'L1_WATCH' AND (
                      gpsjam_cells > 0 OR mil_aircraft_count > 0 OR alert_count > 0
                  ))
              )
            ORDER BY score DESC
            LIMIT %s
            """,
            (tk, max_targets),
        )
        for row in cur.fetchall():
            hid, name, hlat, hlon, bbox, _level, score, _gj, _mil, _al, warmup = row
            tid = str(hid)
            targets.append(
                {
                    "verdict_id": tid,
                    "hotspot_id": tid,
                    "name": str(name),
                    "lat": float(hlat) if hlat is not None else None,
                    "lon": float(hlon) if hlon is not None else None,
                    "bbox": list(bbox or []),
                    "radius_km": 380.0,
                    "score": float(score or 0.0),
                    "warmup_baseline": bool(warmup),
                }
            )
            seen_ids.add(tid)

        # 2. Critical OFAC alerts not already covered by a hotspot bbox
        cur.execute(
            """
            SELECT DISTINCT ON (alert_key) alert_key, title, lat, lon, score
            FROM fusion_alerts
            WHERE ingested_at <= %s
              AND suppressed_reason IS NULL
              AND alert_type = 'sanctioned_or_dark_vessel'
            ORDER BY alert_key, ingested_at DESC
            LIMIT 5
            """,
            (tk,),
        )
        for al_key, title, alat, alon, score in cur.fetchall():
            if alat is None or alon is None:
                continue
            if any(
                _bbox_match(
                    float(alat),
                    float(alon),
                    bbox=t.get("bbox"),
                    center_lat=t.get("lat"),
                    center_lon=t.get("lon"),
                    radius_km=200.0,
                )
                for t in targets
            ):
                continue
            tid = f"alert:{al_key}"
            if tid not in seen_ids:
                t_str = str(title)
                short_name = t_str.split(":", 1)[1].strip() if ":" in t_str else t_str
                targets.append(
                    {
                        "verdict_id": tid,
                        "hotspot_id": None,
                        "name": _trim_words(short_name, 5, 48),
                        "lat": float(alat),
                        "lon": float(alon),
                        "bbox": [],
                        "radius_km": 220.0,
                        "score": float(score or 95.0),
                        "warmup_baseline": False,
                    }
                )
                seen_ids.add(tid)

        # 3. Active EASA CZIB advisories strictly ingested <= tk & event_time <= tv
        cur.execute(
            """
            SELECT DISTINCT ON (logical_key) logical_key, title, metadata
            FROM feed_items
            WHERE ingested_at <= %s
              AND (source_event_time IS NULL OR source_event_time <= %s)
              AND logical_key LIKE 'easa:czib%%'
            ORDER BY logical_key, ingested_at DESC
            LIMIT 3
            """,
            (tk, tv),
        )
        for lk, title, meta_raw in cur.fetchall():
            meta = meta_raw if isinstance(meta_raw, dict) else {}
            fir = str(meta.get("fir") or "").upper()
            clat, clon = (23.13, -82.38) if fir == "MUFH" else (None, None)
            tid = f"feed:{lk}"
            if tid not in seen_ids and clat is not None and clon is not None:
                targets.append(
                    {
                        "verdict_id": tid,
                        "hotspot_id": None,
                        "name": f"Havana FIR ({fir})" if fir == "MUFH" else str(title)[:48],
                        "lat": clat,
                        "lon": clon,
                        "bbox": [-85.5, 19.5, -73.8, 24.5] if fir == "MUFH" else [],
                        "radius_km": 420.0,
                        "score": 88.0,
                        "keywords": ["mufh", "czib", "cuba", "havana"],
                        "warmup_baseline": False,
                    }
                )
                seen_ids.add(tid)

    targets.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
    return targets[:max_targets]


def generate_and_persist_verdicts(
    conn: psycopg.Connection[Any],
    *,
    t_v: datetime | None = None,
    t_k: datetime | None = None,
    use_ollama: bool = True,
    persist: bool = True,
    max_targets: int = 12,
    model: str = OLLAMA_MODEL,
) -> list[dict[str, Any]]:
    """Build (and optionally persist) structured verdicts for active targets at `(t_v, t_k)`."""
    tk = (t_k or datetime.now(UTC)).astimezone(UTC)
    tv = (t_v or tk).astimezone(UTC)
    targets = discover_verdict_targets(conn, t_v=tv, t_k=tk, max_targets=max_targets)

    ollama_ok = False
    if use_ollama:
        try:
            resp = httpx.get("http://127.0.0.1:11434/api/tags", timeout=1.5)
            ollama_ok = resp.status_code == 200
        except Exception:
            ollama_ok = False

    results: list[dict[str, Any]] = []
    for target in targets:
        ctx, valid_ids, input_hash = build_verdict_context(conn, target=target, t_v=tv, t_k=tk)
        if ollama_ok:
            v_model, mode, flags = call_ollama_verdict(ctx, valid_ids, model=model)
        else:
            v_model, flags = deterministic_verdict_fallback(ctx, valid_ids)
            mode = "deterministic_fallback"

        rec = {
            "verdict_id": str(target["verdict_id"]),
            "hotspot_id": target.get("hotspot_id"),
            "t_k": tk,
            "t_v": tv,
            "name": str(target["name"]),
            "lat": target.get("lat"),
            "lon": target.get("lon"),
            **v_model.model_dump(),
            "engine_mode": mode,
            "guardrail_flags": flags,
            "input_hash": input_hash,
            "context_summary": {
                "counts": ctx["counts"],
                "kp_index": ctx["kp_index"],
                "contradictions_or_missing": ctx["contradictions_or_missing"],
            },
        }
        results.append(rec)

    if persist and results:
        with conn.transaction(), conn.cursor() as cur:
            for r in results:
                cur.execute(
                    """
                    INSERT INTO verdicts (
                        verdict_id, t_k, t_v, hotspot_id, name, lat, lon,
                        verdict, category, signal_vs_noise, predicted_next,
                        p_materialize, p_noise_or_spin, horizon_hours,
                        lead_indicators, disqualifiers, evidence_ids,
                        rhetoric_score, physical_commitment_score,
                        active_physical_families, counter_indicators,
                        prediction_market_signal, escalation_level,
                        fast_physical_families, slow_physical_families,
                        engine_mode, guardrail_flags, input_hash, context_summary
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s,
                        %s, %s, %s,
                        %s::jsonb, %s::jsonb, %s::jsonb,
                        %s, %s, %s::jsonb, %s::jsonb, %s, %s,
                        %s::jsonb, %s::jsonb,
                        %s, %s::jsonb, %s, %s::jsonb
                    )
                    ON CONFLICT (verdict_id, t_k) DO NOTHING
                    """,
                    (
                        r["verdict_id"],
                        r["t_k"],
                        r["t_v"],
                        r["hotspot_id"],
                        r["name"],
                        r["lat"],
                        r["lon"],
                        r["verdict"],
                        r["category"],
                        r["signal_vs_noise"],
                        r["predicted_next"],
                        r["p_materialize"],
                        r["p_noise_or_spin"],
                        r["horizon_hours"],
                        json.dumps(r["lead_indicators"]),
                        json.dumps(r["disqualifiers"]),
                        json.dumps(r["evidence_ids"]),
                        float(r.get("rhetoric_score") or 0.0),
                        float(r.get("physical_commitment_score") or 0.0),
                        json.dumps(r.get("active_physical_families") or []),
                        json.dumps(r.get("counter_indicators") or []),
                        str(r.get("prediction_market_signal") or "UNAVAILABLE"),
                        str(r.get("escalation_level") or "L1_WATCH"),
                        json.dumps(r.get("fast_physical_families") or []),
                        json.dumps(r.get("slow_physical_families") or []),
                        r["engine_mode"],
                        json.dumps(r["guardrail_flags"]),
                        r["input_hash"],
                        json.dumps(r["context_summary"]),
                    ),
                )
    return results
