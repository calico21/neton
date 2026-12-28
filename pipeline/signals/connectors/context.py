"""CONTEXT domain connectors: GDELT anti-echo/divergence & Wikimedia revisions (0 votes)."""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from pipeline.signals.baseline import clamp_score
from pipeline.signals.connectors._common import (
    SIGNAL_CACHE_DIR,
    USER_AGENT,
    as_utc,
    cache_read,
    cache_write,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
    slug_hash,
)
from pipeline.signals.contract import (
    BaselineMode,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)

WIKI_ENTITIES_PATH = Path("data/configs/theater_wiki_entities.json")

STAND_DOWN_TEXT_RE = re.compile(
    r"\b(postpon\w*|delay\w*|extend\w*|pause\w*|truce|ceasefire|mediat\w*|negotiat\w*|"
    r"mou|talks?|suspend\w*|call(?:ed)?[\s_-]*off|cancel\w*|hold[\s_-]*off|"
    r"rul(?:e|ed)[\s_-]*out|de-?escalat\w*|stand[\s_-]*down|resum\w*[\s_-]*flights?)\b",
    re.IGNORECASE,
)
DIPLO_COOP_ROOTS: frozenset[str] = frozenset({"03", "04", "05", "06", "08"})
THREAT_ONLY_ROOTS: frozenset[str] = frozenset({"13", "15"})
KINETIC_ACTION_ROOTS: frozenset[str] = frozenset({"18", "19", "20"})

_REGIONAL_TLD_MAP: dict[str, tuple[str, ...]] = {
    "IR": (".ir", "irna", "mehrnews", "presstv", "tasnim", "farsnews", "tehrantimes"),
    "CU": (".cu", "granma", "cubadebate", "prensa-latina"),
    "VE": (".ve", "telesurtv", "ultimasnoticias", "eluniversal"),
    "SY": (".sy", "sana.sy", "syriahr"),
    "IL": (".il", "jpost", "haaretz", "timesofisrael", "ynet"),
    "LB": (".lb", "naharnet", "dailystar.com.lb", "lbcgroup"),
    "RU": (".ru", "tass", "ria.ru", "rt.com", "interfax"),
    "AE": (".ae", "thenationalnews", "gulfnews", "wam.ae"),
}


def _shannon_entropy_norm(counts: Counter[str]) -> tuple[float, float]:
    """Return `(entropy_bits, normalized_entropy_0_1)` for a frequency counter."""
    total = sum(counts.values())
    if total <= 0 or len(counts) <= 1:
        return 0.0, 0.0
    h = 0.0
    for c in counts.values():
        if c > 0:
            p = c / total
            h -= p * math.log2(p)
    h_max = math.log2(len(counts))
    return round(h, 3), round(h / h_max if h_max > 0 else 0.0, 3)


def _is_regional_source(domain: str, actor1: str, country_codes: set[str]) -> bool:
    low_dom = domain.lower()
    for cc in country_codes:
        tokens = _REGIONAL_TLD_MAP.get(cc.upper(), (f".{cc.lower()}",))
        if any(tok in low_dom for tok in tokens):
            return True
    return bool(actor1 and any(cc.upper() == actor1[:2].upper() for cc in country_codes))


def compute_gdelt_anti_echo_metrics(
    events: list[dict[str, Any]],
    *,
    recent_24h: list[dict[str, Any]],
    baseline_prior: list[dict[str, Any]],
    country_codes: list[str] | None = None,
    spike_ratio: float = 1.0,
) -> dict[str, Any]:
    """Compute deterministic GDELT anti-echo, entropy, local/global divergence & accel."""
    cc_set = {c.upper() for c in (country_codes or []) if c}
    dom_counts: Counter[str] = Counter()
    cluster_keys: set[str] = set()
    for ev in recent_24h:
        dom = str(ev.get("source_domain") or "").strip().lower() or "unknown"
        dom_counts[dom] += 1
        ck = str(ev.get("cluster_key") or ev.get("id") or "")
        if ck:
            cluster_keys.add(ck)

    h_bits, h_norm = _shannon_entropy_norm(dom_counts)
    unique_cluster_ratio = (
        round(len(cluster_keys) / max(1, len(recent_24h)), 3) if recent_24h else 0.0
    )

    prior_domains = {
        str(ev.get("source_domain") or "").strip().lower()
        for ev in baseline_prior
        if ev.get("source_domain")
    }
    recent_domains = {d for d in dom_counts if d != "unknown"}
    novel_domains = recent_domains - prior_domains
    novel_source_rate = (
        round(len(novel_domains) / max(1, len(recent_domains)), 3) if recent_domains else 0.0
    )

    echo_flag = bool(
        len(recent_24h) >= 4
        and spike_ratio >= 1.5
        and (h_norm < 0.65 or unique_cluster_ratio < 0.45)
    )
    organic_signal_flag = bool(
        len(recent_24h) >= 5
        and spike_ratio >= 1.3
        and h_norm >= 0.72
        and novel_source_rate >= 0.25
    )

    # Local / regional vs global / Anglophone divergence
    local_rows: list[dict[str, Any]] = []
    global_rows: list[dict[str, Any]] = []
    for ev in recent_24h:
        dom = str(ev.get("source_domain") or "")
        a1 = str(ev.get("actor1_code") or "")
        if cc_set and _is_regional_source(dom, a1, cc_set):
            local_rows.append(ev)
        else:
            global_rows.append(ev)

    def _avg_tone(rows: list[dict[str, Any]]) -> float:
        vals = [float(r["avg_tone"]) for r in rows if r.get("avg_tone") is not None]
        return round(sum(vals) / len(vals), 3) if vals else 0.0

    def _action_share(rows: list[dict[str, Any]]) -> float:
        if not rows:
            return 0.0
        n = sum(1 for r in rows if str(r.get("event_root_code") or "") in KINETIC_ACTION_ROOTS)
        return round(n / len(rows), 3)

    local_tone = _avg_tone(local_rows)
    global_tone = _avg_tone(global_rows)
    local_action_share = _action_share(local_rows)
    global_action_share = _action_share(global_rows)

    # Kinetic first-derivative acceleration (18x-19x vs 13x threat vs 03x-06x retreat)
    kin_24 = sum(
        1 for r in recent_24h if str(r.get("event_root_code") or "") in KINETIC_ACTION_ROOTS
    )
    thr_24 = sum(
        1 for r in recent_24h if str(r.get("event_root_code") or "") in THREAT_ONLY_ROOTS
    )
    deesc_24 = sum(
        1 for r in recent_24h if str(r.get("event_root_code") or "") in DIPLO_COOP_ROOTS
    )
    base_days = max(1.0, len({str(e.get("published_at") or "")[:10] for e in baseline_prior}))
    kin_base_rate = (
        sum(
            1
            for r in baseline_prior
            if str(r.get("event_root_code") or "") in KINETIC_ACTION_ROOTS
        )
        / base_days
    )
    kinetic_accel_ratio = round(kin_24 / max(1.0, kin_base_rate), 3)
    threat_vs_kinetic_24 = round(thr_24 / max(1, kin_24), 2)
    deesc_vs_total_24 = round(deesc_24 / max(1, len(recent_24h)), 3) if recent_24h else 0.0

    _ = events
    return {
        "recent_event_count": len(recent_24h),
        "unique_domains": len(recent_domains),
        "domain_entropy_bits": h_bits,
        "domain_entropy_norm": h_norm,
        "unique_cluster_ratio": unique_cluster_ratio,
        "novel_source_rate": novel_source_rate,
        "echo_flag": echo_flag,
        "organic_signal_flag": organic_signal_flag,
        "local_event_count": len(local_rows),
        "global_event_count": len(global_rows),
        "local_vs_global_tone_delta": round(local_tone - global_tone, 3),
        "local_vs_global_action_delta": round(local_action_share - global_action_share, 3),
        "kinetic_accel_ratio": kinetic_accel_ratio,
        "threat_vs_kinetic_24h": threat_vs_kinetic_24,
        "deesc_share_24h": deesc_vs_total_24,
    }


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
    anti_echo_metrics: dict[str, Any] | None = None,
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

    if anti_echo_metrics and bool(anti_echo_metrics.get("echo_flag")):
        indicators.append("GDELT_ECHO_LOW_ENTROPY")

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


def load_wiki_entities(
    *,
    case_id: str | None = None,
    country_codes: list[str] | None = None,
    config_path: Path = WIKI_ENTITIES_PATH,
) -> dict[str, list[str]]:
    """Return curated `{lang: [titles]}` mapping using pre-existing theater entities only."""
    if not config_path.exists():
        return {}
    cfg = json.loads(config_path.read_text(encoding="utf-8"))
    out: dict[str, list[str]] = {}
    if case_id and case_id in (cfg.get("case_overrides") or {}):
        for lang, titles in cfg["case_overrides"][case_id].items():
            out.setdefault(str(lang), []).extend(str(t) for t in titles)
        return out
    for cc in country_codes or []:
        entry = (cfg.get("theaters") or {}).get(cc.upper())
        if isinstance(entry, dict):
            for lang, titles in entry.items():
                lst = out.setdefault(str(lang), [])
                for t in titles:
                    if str(t) not in lst:
                        lst.append(str(t))
    return out


def fetch_wikimedia_revisions(
    lang: str,
    title: str,
    *,
    start_utc: datetime,
    end_utc: datetime,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    max_revs: int = 120,
    timeout_s: float = 8.0,
) -> list[dict[str, Any]]:
    """Fetch historical or live Wikipedia page revisions strictly inside `[start_utc, end_utc]`."""
    s_u = as_utc(start_utc)
    e_u = as_utc(end_utc)
    key = f"wiki:{lang}:{title}:{s_u.date().isoformat()}:{e_u.date().isoformat()}"
    cpath = cache_dir / f"wiki_{slug_hash(key)}.json"
    cached = cache_read(cpath, max_age_s=0.0)
    if cached and isinstance(cached.get("revisions"), list):
        return list(cached["revisions"])
    if not allow_network or cb_is_open("wikimedia"):
        return []

    url = f"https://{lang}.wikipedia.org/w/api.php"
    try:
        resp = httpx.get(
            url,
            params={
                "action": "query",
                "prop": "revisions",
                "titles": title,
                "rvlimit": min(500, max_revs),
                "rvstart": e_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "rvend": s_u.strftime("%Y-%m-%dT%H:%M:%SZ"),
                "rvprop": "timestamp|size|user",
                "format": "json",
                "formatversion": 2,
            },
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        pages = ((resp.json() or {}).get("query") or {}).get("pages") or []
        revs: list[dict[str, Any]] = []
        if pages and isinstance(pages[0], dict):
            for rv in pages[0].get("revisions") or []:
                revs.append(
                    {
                        "lang": lang,
                        "title": title,
                        "timestamp": str(rv.get("timestamp") or ""),
                        "size": int(rv.get("size") or 0),
                        "user": str(rv.get("user") or "anon"),
                    }
                )
        cb_record_ok("wikimedia")
        cache_write(
            cpath,
            {
                "fetched_at": datetime.now(UTC).isoformat(),
                "lang": lang,
                "title": title,
                "revisions": revs,
            },
        )
        return revs
    except Exception:
        cb_record_fail("wikimedia")
        return []


def compute_wikimedia_burst_metrics(
    revisions: list[dict[str, Any]],
    *,
    t_c: datetime,
    recent_hours: int = 24,
    baseline_days: int = 14,
) -> dict[str, Any]:
    """Compute cross-language edit burst & novel-editor velocity strictly <= `t_c`."""
    tc = as_utc(t_c)
    rec_start = tc - timedelta(hours=recent_hours)
    base_start = tc - timedelta(days=baseline_days)

    recent_revs: list[dict[str, Any]] = []
    base_revs: list[dict[str, Any]] = []
    for rv in revisions:
        ts_raw = rv.get("timestamp")
        if not ts_raw:
            continue
        dt_u = as_utc(datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")))
        if dt_u > tc or dt_u < base_start:
            continue
        if dt_u >= rec_start:
            recent_revs.append(rv)
        else:
            base_revs.append(rv)

    base_span_days = max(1.0, (rec_start - base_start).total_seconds() / 86400.0)
    base_daily_rate = len(base_revs) / base_span_days
    rev_spike = round(len(recent_revs) / max(1.0, base_daily_rate), 2)

    recent_langs = sorted({str(r.get("lang") or "en") for r in recent_revs})
    cross_lang_burst = len(recent_langs) >= 2 and rev_spike >= 1.8

    prior_editors = {str(r.get("user") or "") for r in base_revs if r.get("user")}
    recent_editors = {str(r.get("user") or "") for r in recent_revs if r.get("user")}
    novel_editors = recent_editors - prior_editors
    novel_editor_ratio = (
        round(len(novel_editors) / max(1, len(recent_editors)), 3) if recent_editors else 0.0
    )

    editor_counts = Counter(str(r.get("user") or "anon") for r in recent_revs)
    _, editor_entropy = _shannon_entropy_norm(editor_counts)

    # Anomaly score in [0, 1] strictly for CONTEXT_ONLY (0 physical votes)
    burst_score = clamp_score(
        0.55 * min(1.0, max(0.0, (rev_spike - 1.0) / 4.0))
        + 0.25 * (1.0 if cross_lang_burst else 0.0)
        + 0.20 * novel_editor_ratio
    )
    return {
        "recent_revisions_24h": len(recent_revs),
        "baseline_daily_rate": round(base_daily_rate, 3),
        "revision_spike_ratio": rev_spike,
        "active_languages": recent_langs,
        "cross_language_burst": cross_lang_burst,
        "novel_editor_ratio": novel_editor_ratio,
        "editor_entropy_norm": editor_entropy,
        "burst_score": burst_score,
    }


def build_wikimedia_context_reading(
    metrics: dict[str, Any],
    *,
    t_v: datetime,
    t_k: datetime,
    evidence_ids: list[str] | None = None,
) -> SignalReading:
    """Build strict `CONTEXT_ONLY` reading for Wikimedia revisions (0 physical votes)."""
    burst = float(metrics.get("burst_score") or 0.0)
    spike = float(metrics.get("revision_spike_ratio") or 0.0)
    return SignalReading(
        connector_id="wikimedia_revisions",
        domain=DomainId.CONTEXT,
        sub_signal="wikimedia_edit_velocity",
        cadence=Cadence.CONTINUOUS_CONTEXT,
        role=SignalRole.CONTEXT_ONLY,
        value=float(metrics.get("recent_revisions_24h") or 0.0),
        baseline_mean=float(metrics.get("baseline_daily_rate") or 0.0),
        baseline_days=14.0,
        baseline_mode=BaselineMode.FLAT_14D,
        anomaly_score=clamp_score(burst),
        direction=Direction.ESCALATING if spike >= 2.0 else Direction.NEUTRAL,
        status=ConnectorStatus.LIVE,
        event_time=as_utc(t_v),
        ingested_at=as_utc(t_k),
        evidence_ids=list(evidence_ids or [])[:4],
    )


def build_gdelt_context_readings(
    *,
    narrative_claims: list[dict[str, Any]],
    counter_indicators: list[str],
    rhetoric_score: float,
    t_v: datetime,
    t_k: datetime,
    anti_echo_metrics: dict[str, Any] | None = None,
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
    non_echo_counters = [c for c in counter_indicators if c != "GDELT_ECHO_LOW_ENTROPY"]
    if non_echo_counters:
        readings.append(
            SignalReading(
                connector_id="gdelt",
                domain=DomainId.CONTEXT,
                sub_signal="stand_down_counters",
                cadence=Cadence.CONTINUOUS_CONTEXT,
                role=SignalRole.CONTEXT_ONLY,
                value=float(len(non_echo_counters)),
                baseline_days=0.0,
                baseline_mode=BaselineMode.FLAT_14D,
                anomaly_score=clamp_score(min(1.0, 0.25 * len(non_echo_counters))),
                direction=Direction.STAND_DOWN,
                status=ConnectorStatus.LIVE,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=ev_ids[:2],
            )
        )
    _ = anti_echo_metrics
    return readings
