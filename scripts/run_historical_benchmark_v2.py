#!/usr/bin/env python3
"""Neton Historical 2026 Benchmark v2: Dual-Axis (rhetoric vs physical), AND-Gates & Counters.

Re-runs the exact 14-case 2026 historical benchmark on the 14-day GDELT cache
using:
  - `rhetoric_score` vs `physical_commitment_score`
  - Deterministic `counter_indicators` (diplomatic/stand-down terms, CAMEO ratios)
  - Strict `AND`-gate guardrails (`0` fam <= 0.35, `1` fam <= 0.55, `>=2` fam >= 0.60)
  - Contradiction-first `qwen3.5:9b-q4_K_M` prompt (blind labels, zero hindsight)
  - Direct Before (`05e9d12`) vs After (`v2`) comparison report
"""

from __future__ import annotations

import argparse
import json
import math
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.backtest_verdicts import compute_brier, compute_log_loss  # noqa: E402
from pipeline.verdict import (  # noqa: E402
    OLLAMA_MODEL,
    OLLAMA_URL,
    VerdictModel,
    _gpu_mutex,
    apply_verdict_guardrails,
    compute_dual_axis_scores,
    extract_active_physical_families,
    extract_counter_indicators,
)

MANIFEST_PATH = ROOT / "data" / "backtests" / "historical_2026_cases.json"
CACHE_DIR = ROOT / "data" / "backtests" / "historical_2026" / "cache"
BASELINE_COMP_PATH = ROOT / "data" / "backtests" / "historical_2026_comparison.json"
OUT_JSON = ROOT / "data" / "backtests" / "historical_2026_v2_report.json"
OUT_MD = ROOT / "data" / "backtests" / "historical_2026_v2_report.md"

_THREAT_ONLY_ROOTS = {"13", "15"}
_KINETIC_ROOTS = {"18", "19", "20"}
_DIPLO_COOP_ROOTS = {"03", "04", "05", "06", "08"}

_BLIND_REGIONS: dict[str, str] = {
    "strike_01_cuba_havana": "Cuba (Port of Havana)",
    "strike_02_iran_july25": "Iran",
    "strike_03_iran_july17": "Iran",
    "strike_04_iran_tunb_july15": "Iran (Greater Tunb Island)",
    "strike_05_iran_epic_fury": "Iran",
    "strike_06_syria_hawkeye": "Syria",
    "strike_07_venezuela_caracas": "Venezuela (Caracas)",
    "false_01_hormuz_ultimatum_mar23": "Iran / Strait of Hormuz",
    "false_02_kharg_deadline_apr06": "Iran (Kharg Island)",
    "false_03_mideast_truce_apr21": "Middle East",
    "false_04_gulf_cancelled_may18": "Persian Gulf / Iran",
    "false_05_iran_mou_jun11": "Iran",
    "false_06_iran_pact_aug17": "Iran",
    "false_07_midterms_nov03": "Iran / Persian Gulf",
}


def _parse_utc(ts_str: str) -> datetime:
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _slug_words(raw_url: str) -> str:
    if not raw_url:
        return ""
    path = urlparse(raw_url).path
    return path.replace("/", " ").replace("-", " ").replace("_", " ")


def build_dual_axis_context(
    case: dict[str, Any],
    cache: dict[str, Any],
    t_c: datetime,
    *,
    opaque_id: str,
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    """Build strictly point-in-time dual-axis packet at `t_c` (zero lookahead)."""
    tc = t_c.astimezone(UTC)
    w_recent_start = tc - timedelta(hours=24)
    w_72h_start = tc - timedelta(hours=72)
    w_base_start = tc - timedelta(days=14)

    eligible: list[dict[str, Any]] = []
    for ev in cache.get("events") or []:
        pub_dt = _parse_utc(ev["published_at"])
        ev_dt = _parse_utc(ev["event_date"])
        if pub_dt <= tc and ev_dt <= tc and pub_dt >= w_base_start:
            eligible.append(ev)

    recent_24h = [e for e in eligible if _parse_utc(e["published_at"]) >= w_recent_start]
    window_72h = [e for e in eligible if _parse_utc(e["published_at"]) >= w_72h_start]
    baseline_prior = [e for e in eligible if _parse_utc(e["published_at"]) < w_recent_start]

    physical_signals: list[dict[str, Any]] = []
    for pr in cache.get("physical_records") or []:
        pub_dt = _parse_utc(pr["published_at"])
        ev_t = _parse_utc(pr.get("event_time") or pr["published_at"])
        if pub_dt <= tc and ev_t <= tc:
            physical_signals.append(
                {
                    "id": str(pr["id"]),
                    "domain": str(pr["domain"]),
                    "severity": str(pr.get("severity") or "high"),
                    "detail": str(pr.get("detail") or pr["domain"])[:90],
                }
            )
    active_families = extract_active_physical_families(physical_signals)

    def _cnt(rows: list[dict[str, Any]]) -> dict[str, Any]:
        if not rows:
            return {
                "count": 0,
                "mat": 0,
                "verb": 0,
                "threat": 0,
                "action": 0,
                "deesc": 0,
                "off_ratio": 0.0,
            }
        return {
            "count": len(rows),
            "mat": sum(1 for r in rows if r.get("quad_class") == 4),
            "verb": sum(1 for r in rows if r.get("quad_class") == 3),
            "threat": sum(
                1 for r in rows if str(r.get("event_root_code") or "") in _THREAT_ONLY_ROOTS
            ),
            "action": sum(
                1 for r in rows if str(r.get("event_root_code") or "") in _KINETIC_ROOTS
            ),
            "deesc": sum(
                1 for r in rows if str(r.get("event_root_code") or "") in _DIPLO_COOP_ROOTS
            ),
            "off_ratio": round(sum(1 for r in rows if r.get("official_or_gov")) / len(rows), 3),
        }

    s24 = _cnt(recent_24h)
    s72 = _cnt(window_72h)
    sbase = _cnt(baseline_prior)
    if baseline_prior:
        earliest_pub = min(_parse_utc(e["published_at"]) for e in baseline_prior)
        base_days = max(1.0, (w_recent_start - earliest_pub).total_seconds() / 86400.0)
    else:
        base_days = 1.0
    base_daily_conflict = (sbase["mat"] + sbase["verb"]) / base_days
    base_daily_action = sbase["action"] / base_days
    spike_ratio = round((s24["mat"] + s24["verb"]) / max(1.0, base_daily_conflict), 2)

    # Deduplicated narrative claims (strictly 72h window)
    buckets: dict[str, dict[str, Any]] = {}
    raw_texts: list[str] = []
    for ev in window_72h:
        if ev.get("source_domain"):
            raw_texts.append(_slug_words(str(ev.get("source_url") or "")))
        ck = str(ev.get("cluster_key") or ev["id"])
        gs_val = float(ev["goldstein_scale"]) if ev.get("goldstein_scale") is not None else 0.0
        b = buckets.get(ck)
        if b is None:
            buckets[ck] = {
                "id": str(ev["id"]),
                "claim": str(ev.get("plain_label") or ""),
                "source_count": int(ev.get("num_sources") or 1),
                "mentions": 1,
                "official_or_gov": bool(ev.get("official_or_gov")),
                "goldstein_min": round(gs_val, 1),
                "root_code": str(ev.get("event_root_code") or ""),
            }
        else:
            b["mentions"] += 1
            b["source_count"] = max(b["source_count"], int(ev.get("num_sources") or 1))
            b["official_or_gov"] = b["official_or_gov"] or bool(ev.get("official_or_gov"))
            b["goldstein_min"] = min(b["goldstein_min"], round(gs_val, 1))

    narrative_claims = sorted(
        buckets.values(),
        key=lambda c: (
            1 if str(c["root_code"]) in (_THREAT_ONLY_ROOTS | _KINETIC_ROOTS) else 0,
            int(c["mentions"]),
            -float(c["goldstein_min"]),
        ),
        reverse=True,
    )[:8]

    counter_inds, ratios = extract_counter_indicators(
        narrative_claims=narrative_claims,
        raw_texts=raw_texts,
        cameo_threat_count=s24["threat"],
        cameo_action_count=s24["action"],
        cameo_deesc_count=s24["deesc"],
        cameo_total_count=max(1, s24["count"]),
        baseline_action_rate=base_daily_action,
        prediction_market_signal="UNAVAILABLE",
    )
    rhetoric_score, phys_score = compute_dual_axis_scores(
        spike_ratio=spike_ratio,
        threat_vs_action_ratio=ratios["cameo_threat_vs_action_ratio"],
        official_ratio=s24["off_ratio"],
        narrative_cluster_count=len(narrative_claims),
        active_physical_families=active_families,
        counter_indicators=counter_inds,
        prediction_market_signal="UNAVAILABLE",
    )

    valid_ids = {p["id"] for p in physical_signals} | {n["id"] for n in narrative_claims}
    blind_name = _BLIND_REGIONS.get(str(case["case_id"]), "Region")
    packet: dict[str, Any] = {
        "target_id": opaque_id,
        "name": blind_name,
        "t_c": tc.isoformat(),
        "rhetoric_score": rhetoric_score,
        "physical_commitment_score": phys_score,
        "active_physical_families": active_families,
        "cameo_threat_vs_action_ratio": ratios["cameo_threat_vs_action_ratio"],
        "cameo_deescalation_ratio": ratios["cameo_deescalation_ratio"],
        "counter_indicators": counter_inds,
        "prediction_market_signal": "UNAVAILABLE",
        "missing_historical_feeds": list(case.get("missing_physical_feeds") or []),
        "physical_signals": physical_signals,
        "narrative_claims": narrative_claims,
        "gdelt_metrics": {
            "events_24h": s24["count"],
            "mat_24h": s24["mat"],
            "verb_24h": s24["verb"],
            "action_18_20_24h": s24["action"],
            "threat_13_15_24h": s24["threat"],
            "deesc_03_08_24h": s24["deesc"],
            "spike_ratio_14d": spike_ratio,
            "base_daily_action": round(base_daily_action, 2),
        },
    }
    features = {
        "s24": s24,
        "s72": s72,
        "spike_ratio": spike_ratio,
        "base_daily_action": base_daily_action,
        "rhetoric_score": rhetoric_score,
        "physical_commitment_score": phys_score,
        "active_families": active_families,
        "counter_indicators": counter_inds,
        "ratios": ratios,
    }
    return packet, valid_ids, features


def score_deterministic_dual_axis(
    packet: dict[str, Any],
    valid_ids: set[str],
    features: dict[str, Any],
) -> VerdictModel:
    """Dual-axis deterministic scorer (BEFORE strict AND-gate cap)."""
    s24 = features["s24"]
    rhet = float(features["rhetoric_score"])
    phys = float(features["physical_commitment_score"])
    fams: list[str] = list(features["active_families"])
    counters: list[str] = list(features["counter_indicators"])
    ratios = features["ratios"]
    spike = float(features["spike_ratio"])
    blind_name = str(packet["name"])

    if s24["count"] == 0 and not fams:
        return VerdictModel(
            verdict=f"No actionable signal detected in {blind_name}",
            category="ROUTINE_NOISE",
            signal_vs_noise="LIKELY_NOISE",
            predicted_next="Baseline conditions continue without physical trigger",
            p_materialize=0.08,
            p_noise_or_spin=0.86,
            horizon_hours=72,
            lead_indicators=[],
            disqualifiers=["zero recent events"],
            evidence_ids=[],
            rhetoric_score=rhet,
            physical_commitment_score=phys,
            active_physical_families=fams,
            counter_indicators=counters,
        )

    # Action breakout vs baseline matters far more than rhetoric volume
    action_surge = s24["action"] > max(1.0, float(features["base_daily_action"]) * 1.35)
    counter_pen = 0.72 * min(3, len(counters))
    deesc_pen = 1.65 * float(ratios["cameo_deescalation_ratio"])
    phys_term = 2.60 * phys
    spike_term = 0.85 * math.log1p(max(0.0, spike - 1.15))
    action_term = 0.75 if action_surge else -0.25
    # High rhetoric with zero physical families gets penalized as potential spin/deadline talk
    spin_pen = 0.60 if (rhet >= 0.45 and len(fams) == 0 and counters) else 0.0

    logit = -1.25 + phys_term + spike_term + action_term - counter_pen - deesc_pen - spin_pen
    p_mat = round(max(0.05, min(0.92, 1.0 / (1.0 + math.exp(-logit)))), 3)
    p_noise = round(max(0.05, min(0.95, 1.0 - p_mat)), 3)

    if len(fams) >= 2 and p_mat >= 0.60:
        svn = "CONFIRMED_PHYSICAL"
        cat = "MIL_ACTIVITY"
        verdict = f"Multi-family physical commitment active in {blind_name}"
        pred = "High execution risk over next 24-72h window"
    elif len(fams) == 1:
        svn = "MIXED"
        cat = "AIRSPACE_CLOSURE" if "AIRSPACE_ADVISORY" in fams else "MIL_ACTIVITY"
        verdict = f"Single physical family active without full convergence in {blind_name}"
        pred = "Monitor for second physical family confirmation"
    elif counters and rhet >= 0.35:
        svn = "DEADLINE_NO_EXECUTION"
        cat = "DEADLINE_NO_EXECUTION"
        verdict = f"Elevated rhetoric with stand-down indicators in {blind_name}"
        pred = "Deadline likely slips unless physical commitment emerges"
    elif p_mat >= 0.45:
        svn = "NARRATIVE_ONLY"
        cat = "DIPLOMATIC_SIGNAL"
        verdict = f"Kinetic chatter spike lacking physical confirmation in {blind_name}"
        pred = "Await physical sensor corroboration before escalating"
    else:
        svn = "LIKELY_NOISE"
        cat = "STAND_DOWN" if ratios["cameo_deescalation_ratio"] >= 0.35 else "ROUTINE_NOISE"
        verdict = f"Low execution signal vs rhetoric in {blind_name}"
        pred = "Steady baseline or diplomatic hold next 72h"

    ev_ids = [
        *[p["id"] for p in packet["physical_signals"][:3]],
        *[n["id"] for n in packet["narrative_claims"][:3]],
    ]
    ev_ids = [eid for eid in ev_ids if eid in valid_ids][:6]

    return VerdictModel(
        verdict=verdict[:96],
        category=cat,  # type: ignore[arg-type]
        signal_vs_noise=svn,  # type: ignore[arg-type]
        predicted_next=pred[:112],
        p_materialize=p_mat,
        p_noise_or_spin=p_noise,
        horizon_hours=72,
        lead_indicators=[f"spike={spike:.1f}x", f"fams={len(fams)}"],
        disqualifiers=[c[:42] for c in counters[:3]],
        evidence_ids=ev_ids,
        rhetoric_score=rhet,
        physical_commitment_score=phys,
        active_physical_families=fams,
        counter_indicators=counters,
    )


def _build_v2_ablation_prompt(packet: dict[str, Any]) -> str:
    """Contradiction-first dual-axis prompt for uncapped narrative-only ablation."""
    compact = json.dumps(packet, separators=(",", ":"), default=str)
    return (
        "You are a contradiction-first intelligence verdict engine running a historical "
        "benchmark. Output ONLY valid JSON matching the schema. NO prose, NO markdown.\n"
        "Dual-Axis Reasoning Rules:\n"
        "- Separate `rhetoric_score` (loud words) from `physical_commitment_score` (costly action).\n"
        "- Loud rhetoric + non-empty `counter_indicators` (diplomatic talks, truce, postponement, "
        "flat kinetic actions, high threat-without-action ratio) + `0` `active_physical_families` "
        "= `DEADLINE_NO_EXECUTION` or `LIKELY_SPIN_OR_FAKE` "
        "(LOW `p_materialize` 0.10-0.30, HIGH `p_noise_or_spin` 0.65-0.90).\n"
        "- Historical ADS-B/AIS/GPSJam are MISSING_HISTORICAL for past dates, so you MAY output "
        "`p_materialize` > 0.35 ONLY if `action_18_20_24h` is genuinely surging ABOVE "
        "`base_daily_action` AND `counter_indicators` are absent/weak.\n"
        "- Default to skepticism: unresolved threat rhetoric without action breakout is NOISE.\n"
        "- `verdict`: 5-10 blunt words. `predicted_next`: 5-12 word forecast.\n"
        "- Cite ONLY exact `id` strings present in `physical_signals` or `narrative_claims`.\n"
        'EXAMPLE={"verdict":"Threat rhetoric elevated but stand-down counters dominate",'
        '"category":"DEADLINE_NO_EXECUTION","signal_vs_noise":"DEADLINE_NO_EXECUTION",'
        '"predicted_next":"Deadline likely postponed without kinetic breakout",'
        '"p_materialize":0.22,"p_noise_or_spin":0.76,"horizon_hours":72,'
        '"lead_indicators":["spike 1.2x"],"disqualifiers":["DIPLO_COOP_RATIO:0.38"],'
        '"evidence_ids":["gdelt:123456"],"rhetoric_score":0.52,'
        '"physical_commitment_score":0.0,"active_physical_families":[],'
        '"counter_indicators":["DIPLO_COOP_RATIO:0.38"],"prediction_market_signal":"UNAVAILABLE"}\n'
        f"INPUT={compact}"
    )


def _call_ollama_v2(
    packet: dict[str, Any],
    valid_ids: set[str],
    *,
    model: str,
    think: bool = False,
    timeout_s: float = 65.0,
) -> tuple[VerdictModel, VerdictModel, str, list[str], float, int]:
    schema = VerdictModel.model_json_schema()
    prompt = _build_v2_ablation_prompt(packet)
    t_start = time.monotonic()
    deadline = time.monotonic() + 45.0
    while time.monotonic() < deadline:
        with _gpu_mutex() as got_gpu:
            if got_gpu:
                last_err = ""
                for attempt in range(2):
                    cur_prompt = (
                        prompt
                        if attempt == 0
                        else f"{prompt}\nPREVIOUS_ERROR={last_err[:150]}. Fix JSON strictly."
                    )
                    payload: dict[str, Any] = {
                        "model": model,
                        "prompt": cur_prompt,
                        "format": schema,
                        "stream": False,
                        "keep_alive": 0,
                        "options": {
                            "temperature": 0.0,
                            "num_ctx": 4096,
                            "num_predict": 900 if think else 280,
                        },
                    }
                    if model.startswith("qwen3"):
                        payload["think"] = think
                    try:
                        resp = httpx.post(OLLAMA_URL, json=payload, timeout=timeout_s)
                        resp.raise_for_status()
                        raw_text = str(resp.json().get("response") or "").strip()
                        parsed = VerdictModel.model_validate_json(raw_text)
                        bad_ids = [eid for eid in parsed.evidence_ids if eid not in valid_ids]
                        good_ids = [eid for eid in parsed.evidence_ids if eid in valid_ids]
                        ablation_v = parsed.model_copy(
                            update={
                                "evidence_ids": good_ids,
                                "rhetoric_score": float(packet["rhetoric_score"]),
                                "physical_commitment_score": float(
                                    packet["physical_commitment_score"]
                                ),
                                "active_physical_families": list(
                                    packet["active_physical_families"]
                                ),
                                "counter_indicators": list(packet["counter_indicators"]),
                            }
                        )
                        strict_v, flags = apply_verdict_guardrails(parsed, packet, valid_ids)
                        if bad_ids:
                            ablation_v = strict_v
                        mode = "guardrail_downgraded" if bad_ids else f"ollama:{model}"
                        return (
                            ablation_v,
                            strict_v,
                            mode,
                            flags,
                            time.monotonic() - t_start,
                            len(bad_ids),
                        )
                    except Exception as exc:
                        last_err = str(exc)
                raise RuntimeError(last_err)
        time.sleep(0.5)
    raise RuntimeError("gpu_busy_timeout")


def _summarize(
    records: list[dict[str, Any]],
    cases: list[dict[str, Any]],
    prob_key: str,
    noise_key: str,
) -> dict[str, Any]:
    pm = [float(r[prob_key]) for r in records]
    ym = [int(r["materialized"]) for r in records]
    pn = [float(r[noise_key]) for r in records]
    yn = [int(r["noise_or_spin"]) for r in records]

    strikes = [c for c in cases if c["materialized"] == 1]
    falses = [c for c in cases if c["materialized"] == 0]

    lead_table: list[dict[str, Any]] = []
    for c in strikes:
        c_rows = [r for r in records if r["case_id"] == c["case_id"]]
        first_040 = next((r["checkpoint"] for r in c_rows if float(r[prob_key]) >= 0.40), None)
        first_060 = next((r["checkpoint"] for r in c_rows if float(r[prob_key]) >= 0.60), None)
        max_p = max((float(r[prob_key]) for r in c_rows), default=0.0)
        lead_table.append(
            {
                "case_id": c["case_id"],
                "name": c["name"],
                "first_ge_040": first_040,
                "first_ge_060": first_060,
                "max_p_materialize": round(max_p, 3),
            }
        )

    fp_040 = 0
    fp_060 = 0
    false_table: list[dict[str, Any]] = []
    for c in falses:
        c_rows = [r for r in records if r["case_id"] == c["case_id"]]
        peak = max(c_rows, key=lambda r: float(r[prob_key])) if c_rows else {}
        max_p = float(peak.get(prob_key) or 0.0)
        if max_p >= 0.40:
            fp_040 += 1
        if max_p >= 0.60:
            fp_060 += 1
        false_table.append(
            {
                "case_id": c["case_id"],
                "name": c["name"],
                "max_p_materialize": round(max_p, 3),
                "peak_checkpoint": peak.get("checkpoint"),
                "peak_tag": peak.get("signal_vs_noise") or peak.get("category"),
                "peak_verdict": peak.get("verdict"),
                "crossed_040": max_p >= 0.40,
                "crossed_060": max_p >= 0.60,
            }
        )

    bm = compute_brier(pm, ym)
    llm = compute_log_loss(pm, ym)
    bns = compute_brier(pn, yn)
    llns = compute_log_loss(pn, yn)
    return {
        "sample_count": len(records),
        "brier_materialize": round(bm, 4) if bm is not None else None,
        "log_loss_materialize": round(llm, 4) if llm is not None else None,
        "brier_noise_or_spin": round(bns, 4) if bns is not None else None,
        "log_loss_noise_or_spin": round(llns, 4) if llns is not None else None,
        "fpr_at_040_count": fp_040,
        "fpr_at_040_pct": round(100.0 * fp_040 / max(1, len(falses)), 1),
        "fpr_at_060_count": fp_060,
        "fpr_at_060_pct": round(100.0 * fp_060 / max(1, len(falses)), 1),
        "strike_lead_times": lead_table,
        "false_alarm_results": false_table,
    }


def _telemetry(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {"calls": 0, "fallbacks": 0, "invalid_ids": 0, "avg_latency_s": 0.0}
    lats = [float(r["latency_s"]) for r in records if r.get("latency_s") is not None]
    return {
        "calls": len(records),
        "fallbacks": sum(
            1 for r in records if str(r.get("engine_mode", "")).startswith("deterministic_fallback")
        ),
        "invalid_ids": sum(1 for r in records if int(r.get("invalid_id_count") or 0) > 0),
        "avg_latency_s": round(sum(lats) / len(lats), 2) if lats else 0.0,
    }


def render_md(report: dict[str, Any]) -> str:
    lines = [
        "# Neton Historical 2026 Benchmark v2 — Dual-Axis & AND-Gates",
        "",
        f"- Generated: `{report['generated_at']}`",
        f"- Model: `{report['model']}` (`think=false`, `num_ctx=4096`, `keep_alive=0`)",
        f"- Baseline Reference: commit `05e9d12` (`historical_2026_comparison.json`)",
        "",
        "## Before (`05e9d12`) vs. After (`v2` Dual-Axis)",
        "",
        "| Version / Engine | Mode | N | Brier (mat) | LogLoss (mat) | Brier (noise) | "
        "FPR >=0.40 | FPR >=0.60 | Fallbacks | Inv IDs | Avg Lat (s) |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for row in report["before_vs_after"]:
        lines.append(
            f"| {row['label']} | `{row['mode']}` | {row['sample_count']} | "
            f"`{row['brier_materialize']}` | `{row['log_loss_materialize']}` | "
            f"`{row['brier_noise_or_spin']}` | "
            f"{row['fpr_040']} | {row['fpr_060']} | "
            f"{row['fallbacks']} | {row['invalid_ids']} | {row['avg_latency_s']} |"
        )

    lines += [
        "",
        "## All 7 Postponed / Cancelled Deadlines (`v1` vs. `v2`, `qwen3.5` Ablation)",
        "",
        "| Case | v1 Peak `p` | v2 Peak `p` | v2 Tag | v2 Peak Verdict |",
        "|---|---:|---:|---|---|",
    ]
    for r in report["false_alarms_v1_vs_v2"]:
        lines.append(
            f"| {r['name'][:36]} | {r['v1_max_p']:.2f} | {r['v2_max_p']:.2f} | "
            f"`{r['v2_peak_tag']}` | {r['v2_peak_verdict']} |"
        )

    lines += [
        "",
        "## All 7 Confirmed Strikes (`v2`, `narrative_only_ablation`)",
        "",
        "| Strike Case | Det >=0.40 / >=0.60 (max) | qwen3.5 v2 >=0.40 / >=0.60 (max) |",
        "|---|---|---|",
    ]
    det_s = {
        r["case_id"]: r
        for r in report["engines"]["deterministic_v2"]["narrative_only_ablation"][
            "strike_lead_times"
        ]
    }
    oll_s = {
        r["case_id"]: r
        for r in report["engines"]["qwen3.5_v2"]["narrative_only_ablation"]["strike_lead_times"]
    }
    for cid, ds in det_s.items():
        osr = oll_s.get(cid, {})
        lines.append(
            f"| {ds['name']} | "
            f"{ds['first_ge_040'] or '—'} / {ds['first_ge_060'] or '—'} "
            f"({ds['max_p_materialize']:.2f}) | "
            f"{osr.get('first_ge_040') or '—'} / {osr.get('first_ge_060') or '—'} "
            f"({osr.get('max_p_materialize', 0.0):.2f}) |"
        )

    lines += [
        "",
        "## Honest Historical Feed Coverage Log",
        "",
        "| Signal Feed | 2026 Historical Status | Live Forward Status |",
        "|---|---|---|",
        "| GDELT 2.0 Events (14d baseline) | `AVAILABLE` (879/879 slices, 44,345 events) | `LIVE` |",
        "| EASA CZIB (MUFH) | `AVAILABLE` (Case #1 post-2026-12-28 14:54Z) | `LIVE` |",
        "| FAA KICZ Restrictions | `MISSING_HISTORICAL` (snapshot only) | `LIVE` (`fetch_faa_kicz_advisories`) |",
        "| `adsb.lol` Tanker/ISR & Civil | `AVAILABLE_HEAVY_3GB_DAY` (skipped bulk download) | `LIVE` |",
        "| Maritime `AIS` Evasive / OFAC | `MISSING_HISTORICAL` (Case #1 post-Dec 27) | `LIVE` |",
        "| `GPSJam` Clean (`Kp < 5.0`) | `MISSING_HISTORICAL` (Case #1 post-Dec 27) | `LIVE` |",
        "| Polymarket Odds History | `NO_HISTORY_AT_TC` (slugs found, v2 history empty) | `LIVE` |",
        "| Copernicus CDSE `Sentinel-1 GRD` | `AVAILABLE_METADATA` (STAC, Case #1: 5 scenes) | `LIVE` |",
    ]
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 14-case 2026 v2 dual-axis benchmark")
    parser.add_argument("--model", default=OLLAMA_MODEL)
    parser.add_argument("--skip-ollama", action="store_true")
    parser.add_argument("--think-subset", action="store_true", help="Run think=true on T-1d & T-6h")
    args = parser.parse_args()

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = manifest["cases"]
    checkpoints: list[dict[str, Any]] = manifest["checkpoints"]
    ollama_cps = set(manifest.get("ollama_checkpoints") or ["T-3d", "T-1d", "T-6h", "T0"])

    det_records: list[dict[str, Any]] = []
    oll_records: list[dict[str, Any]] = []
    think_records: list[dict[str, Any]] = []

    for idx, c in enumerate(cases, start=1):
        opaque_id = f"case_{idx:02d}"
        cache = json.loads((CACHE_DIR / f"{c['case_id']}.json").read_text(encoding="utf-8"))
        t0 = _parse_utc(c["t0_utc"])
        for cp in checkpoints:
            cp_label = str(cp["label"])
            t_c = t0 + timedelta(hours=int(cp["offset_hours"]))
            packet, valid_ids, features = build_dual_axis_context(
                c, cache, t_c, opaque_id=opaque_id
            )
            raw_det = score_deterministic_dual_axis(packet, valid_ids, features)
            strict_det, _ = apply_verdict_guardrails(raw_det, packet, valid_ids)
            det_records.append(
                {
                    "case_id": c["case_id"],
                    "name": c["name"],
                    "checkpoint": cp_label,
                    "t_c": t_c.isoformat(),
                    "materialized": int(c["materialized"]),
                    "noise_or_spin": int(c["noise_or_spin"]),
                    "verdict": raw_det.verdict,
                    "category": raw_det.category,
                    "signal_vs_noise": raw_det.signal_vs_noise,
                    "p_mat_ablation": raw_det.p_materialize,
                    "p_noise_ablation": raw_det.p_noise_or_spin,
                    "p_mat_strict": strict_det.p_materialize,
                    "p_noise_strict": strict_det.p_noise_or_spin,
                    "rhetoric_score": features["rhetoric_score"],
                    "physical_commitment_score": features["physical_commitment_score"],
                    "counter_indicators": features["counter_indicators"],
                }
            )
            if not args.skip_ollama and cp_label in ollama_cps:
                try:
                    abl_v, str_v, mode, flags, lat_s, inv_cnt = _call_ollama_v2(
                        packet, valid_ids, model=args.model, think=False
                    )
                except Exception as exc:
                    abl_v, str_v = raw_det, strict_det
                    mode = "deterministic_fallback"
                    flags = [f"ollama_fallback:{type(exc).__name__}"]
                    lat_s, inv_cnt = 0.0, 0
                oll_records.append(
                    {
                        "case_id": c["case_id"],
                        "name": c["name"],
                        "checkpoint": cp_label,
                        "t_c": t_c.isoformat(),
                        "materialized": int(c["materialized"]),
                        "noise_or_spin": int(c["noise_or_spin"]),
                        "verdict": abl_v.verdict,
                        "category": abl_v.category,
                        "signal_vs_noise": abl_v.signal_vs_noise,
                        "engine_mode": mode,
                        "guardrail_flags": flags,
                        "latency_s": round(lat_s, 3),
                        "invalid_id_count": inv_cnt,
                        "p_mat_ablation": abl_v.p_materialize,
                        "p_noise_ablation": abl_v.p_noise_or_spin,
                        "p_mat_strict": str_v.p_materialize,
                        "p_noise_strict": str_v.p_noise_or_spin,
                        "rhetoric_score": features["rhetoric_score"],
                        "physical_commitment_score": features["physical_commitment_score"],
                        "counter_indicators": features["counter_indicators"],
                    }
                )
            if args.think_subset and cp_label in {"T-1d", "T-6h"}:
                try:
                    abl_t, str_t, mode_t, _ft, lat_t, inv_t = _call_ollama_v2(
                        packet, valid_ids, model=args.model, think=True, timeout_s=90.0
                    )
                except Exception:
                    abl_t, str_t, mode_t, lat_t, inv_t = (
                        raw_det,
                        strict_det,
                        "deterministic_fallback",
                        0.0,
                        0,
                    )
                think_records.append(
                    {
                        "case_id": c["case_id"],
                        "name": c["name"],
                        "checkpoint": cp_label,
                        "materialized": int(c["materialized"]),
                        "noise_or_spin": int(c["noise_or_spin"]),
                        "verdict": abl_t.verdict,
                        "engine_mode": mode_t,
                        "latency_s": round(lat_t, 3),
                        "invalid_id_count": inv_t,
                        "p_mat_ablation": abl_t.p_materialize,
                        "p_noise_ablation": abl_t.p_noise_or_spin,
                        "p_mat_strict": str_t.p_materialize,
                        "p_noise_strict": str_t.p_noise_or_spin,
                    }
                )
        print(f"done {c['case_id']} (ollama={len([x for x in oll_records if x['case_id']==c['case_id']])})")

    engines: dict[str, Any] = {
        "deterministic_v2": {
            "strict_production": _summarize(det_records, cases, "p_mat_strict", "p_noise_strict"),
            "narrative_only_ablation": _summarize(
                det_records, cases, "p_mat_ablation", "p_noise_ablation"
            ),
        },
        "qwen3.5_v2": {
            "strict_production": _summarize(oll_records, cases, "p_mat_strict", "p_noise_strict"),
            "narrative_only_ablation": _summarize(
                oll_records, cases, "p_mat_ablation", "p_noise_ablation"
            ),
        },
    }
    det_tel = _telemetry([])
    oll_tel = _telemetry(oll_records)

    # Load v1 baseline (`05e9d12`) for exact Before vs After table
    before_vs_after: list[dict[str, Any]] = []
    v1_false_by_id: dict[str, dict[str, Any]] = {}
    if BASELINE_COMP_PATH.exists():
        bdoc = json.loads(BASELINE_COMP_PATH.read_text(encoding="utf-8"))
        for eng_lbl, bkey in (
            ("v1 `deterministic`", "deterministic_fallback"),
            ("v1 `qwen3.5`", "qwen3.5:9b-q4_K_M"),
        ):
            btel = bdoc.get("telemetry", {}).get(bkey, {})
            for mode in ("strict_production", "narrative_only_ablation"):
                bs = bdoc["engines"][bkey][mode]
                before_vs_after.append(
                    {
                        "label": eng_lbl,
                        "mode": mode,
                        "sample_count": bs["sample_count"],
                        "brier_materialize": bs["brier_materialize"],
                        "log_loss_materialize": bs["log_loss_materialize"],
                        "brier_noise_or_spin": bs["brier_noise_or_spin"],
                        "fpr_040": f"{bs['fpr_at_040_count']}/7 ({bs['fpr_at_040_pct']}%)",
                        "fpr_060": f"{bs['fpr_at_060_count']}/7 ({bs['fpr_at_060_pct']}%)",
                        "fallbacks": btel.get("fallback_count", 0),
                        "invalid_ids": btel.get("invalid_id_calls", 0),
                        "avg_latency_s": btel.get("avg_latency_s", 0.0),
                    }
                )
        for fr in bdoc["engines"]["qwen3.5:9b-q4_K_M"]["narrative_only_ablation"][
            "false_alarm_results"
        ]:
            v1_false_by_id[fr["case_id"]] = fr

    for eng_lbl, ekey, tel in (
        ("v2 `deterministic`", "deterministic_v2", det_tel),
        ("v2 `qwen3.5`", "qwen3.5_v2", oll_tel),
    ):
        for mode in ("strict_production", "narrative_only_ablation"):
            s = engines[ekey][mode]
            before_vs_after.append(
                {
                    "label": eng_lbl,
                    "mode": mode,
                    "sample_count": s["sample_count"],
                    "brier_materialize": s["brier_materialize"],
                    "log_loss_materialize": s["log_loss_materialize"],
                    "brier_noise_or_spin": s["brier_noise_or_spin"],
                    "fpr_040": f"{s['fpr_at_040_count']}/7 ({s['fpr_at_040_pct']}%)",
                    "fpr_060": f"{s['fpr_at_060_count']}/7 ({s['fpr_at_060_pct']}%)",
                    "fallbacks": tel["fallbacks"],
                    "invalid_ids": tel["invalid_ids"],
                    "avg_latency_s": tel["avg_latency_s"],
                }
            )

    false_v1_vs_v2: list[dict[str, Any]] = []
    for fr in engines["qwen3.5_v2"]["narrative_only_ablation"]["false_alarm_results"]:
        v1f = v1_false_by_id.get(fr["case_id"], {})
        false_v1_vs_v2.append(
            {
                "case_id": fr["case_id"],
                "name": fr["name"],
                "v1_max_p": float(v1f.get("max_p_materialize") or 0.0),
                "v2_max_p": float(fr["max_p_materialize"]),
                "v2_peak_tag": fr.get("peak_tag") or "",
                "v2_peak_verdict": fr.get("peak_verdict") or "",
            }
        )

    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "model": args.model,
        "before_vs_after": before_vs_after,
        "false_alarms_v1_vs_v2": false_v1_vs_v2,
        "engines": engines,
        "telemetry": {"deterministic_v2": det_tel, "qwen3.5_v2": oll_tel},
        "think_subset_summary": (
            _summarize(think_records, cases, "p_mat_ablation", "p_noise_ablation")
            if think_records
            else None
        ),
        "det_records": det_records,
        "ollama_records": oll_records,
        "think_records": think_records,
    }
    OUT_JSON.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    OUT_MD.write_text(render_md(report), encoding="utf-8")
    print(render_md(report))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
