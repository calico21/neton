#!/usr/bin/env python3
"""Run Neton's 14-case 2026 Historical Benchmark Backtest (strict zero lookahead).

Evaluates checkpoints: T-5d, T-4d, T-3d, T-2d, T-1d, T-12h, T-6h, T0
- Strictly filters every record by: published_at <= t_c AND event_date <= t_c
- Runs BOTH:
  - deterministic_fallback (all 14 cases x 8 checkpoints = 112 samples)
  - ollama (VerdictModel JSON schema, /tmp/neton_gpu.lock, keep_alive=0)
    on key checkpoints T-3d, T-1d, T-6h, T0 (14 x 4 = 56 samples)
- Reports BOTH scoring modes:
  - strict_production (caps p_materialize <= 0.35 when physical_signals is empty)
  - narrative_only_ablation (no 0.35 cap when historical ADS-B/AIS is MISSING_HISTORICAL)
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
)

MANIFEST_PATH = ROOT / "data" / "backtests" / "historical_2026_cases.json"
CACHE_DIR = ROOT / "data" / "backtests" / "historical_2026" / "cache"
REPORT_JSON = ROOT / "data" / "backtests" / "historical_2026_report.json"
REPORT_MD = ROOT / "data" / "backtests" / "historical_2026_report.md"
COMPARISON_JSON = ROOT / "data" / "backtests" / "historical_2026_comparison.json"
COMPARISON_MD = ROOT / "data" / "backtests" / "historical_2026_comparison.md"

_THREAT_ROOTS = {"13", "15", "17", "18", "19", "20"}
_DIPLO_ROOTS = {"03", "04", "05", "06", "08"}


def _parse_utc(ts_str: str) -> datetime:
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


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


def _blind_label(case: dict[str, Any]) -> str:
    return _BLIND_REGIONS.get(str(case["case_id"]), "Region")


def build_context_at_cutoff(
    case: dict[str, Any],
    cache: dict[str, Any],
    t_c: datetime,
    *,
    opaque_id: str,
) -> tuple[dict[str, Any], set[str], dict[str, Any]]:
    """Build strictly point-in-time context at `t_c` (zero lookahead)."""
    tc = t_c.astimezone(UTC)
    w_recent_start = tc - timedelta(hours=24)
    w_72h_start = tc - timedelta(hours=72)
    # 14-day lookback window so T-5d has a real ~9-day baseline instead of a 2-day floor
    w_base_start = tc - timedelta(days=14)

    # Strictly filter published_at <= t_c AND event_date <= t_c
    eligible_events: list[dict[str, Any]] = []
    for ev in cache.get("events") or []:
        pub_dt = _parse_utc(ev["published_at"])
        ev_dt = _parse_utc(ev["event_date"])
        if pub_dt <= tc and ev_dt <= tc and pub_dt >= w_base_start:
            eligible_events.append(ev)

    recent_24h = [e for e in eligible_events if _parse_utc(e["published_at"]) >= w_recent_start]
    window_72h = [e for e in eligible_events if _parse_utc(e["published_at"]) >= w_72h_start]
    baseline_prior = [e for e in eligible_events if _parse_utc(e["published_at"]) < w_recent_start]

    # Physical signals strictly published_at <= t_c (populated only for Case #1 when live)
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

    def _stats(rows: list[dict[str, Any]]) -> dict[str, Any]:
        if not rows:
            return {
                "count": 0,
                "mat_conflict": 0,
                "verb_conflict": 0,
                "threat_or_force": 0,
                "diplo": 0,
                "unique_domains": 0,
                "goldstein_min": 0.0,
                "goldstein_mean": 0.0,
                "official_ratio": 0.0,
                "mentions": 0,
            }
        mat = sum(1 for r in rows if r.get("quad_class") == 4)
        verb = sum(1 for r in rows if r.get("quad_class") == 3)
        threat = sum(1 for r in rows if str(r.get("event_root_code") or "") in _THREAT_ROOTS)
        diplo = sum(1 for r in rows if str(r.get("event_root_code") or "") in _DIPLO_ROOTS)
        doms = {str(r.get("source_domain") or "") for r in rows if r.get("source_domain")}
        gs = [float(r["goldstein_scale"]) for r in rows if r.get("goldstein_scale") is not None]
        off = sum(1 for r in rows if r.get("official_or_gov"))
        mentions = sum(int(r.get("num_mentions") or 1) for r in rows)
        return {
            "count": len(rows),
            "mat_conflict": mat,
            "verb_conflict": verb,
            "threat_or_force": threat,
            "diplo": diplo,
            "unique_domains": len(doms),
            "goldstein_min": round(min(gs), 2) if gs else 0.0,
            "goldstein_mean": round(sum(gs) / len(gs), 2) if gs else 0.0,
            "official_ratio": round(off / len(rows), 3),
            "mentions": mentions,
        }

    s24 = _stats(recent_24h)
    s72 = _stats(window_72h)
    sbase = _stats(baseline_prior)
    # Actual span of available baseline prior to recent 24h (min 1.0 day safety floor)
    if baseline_prior:
        earliest_pub = min(_parse_utc(e["published_at"]) for e in baseline_prior)
        base_days = max(1.0, (w_recent_start - earliest_pub).total_seconds() / 86400.0)
    else:
        base_days = 1.0
    base_daily_conflict = (sbase["mat_conflict"] + sbase["verb_conflict"]) / base_days
    recent_conflict = s24["mat_conflict"] + s24["verb_conflict"]
    spike_ratio = round(recent_conflict / max(1.0, base_daily_conflict), 2)

    # Aggregate narrative clusters strictly from window_72h
    buckets: dict[str, dict[str, Any]] = {}
    for ev in window_72h:
        ck = str(ev.get("cluster_key") or ev["id"])
        b = buckets.get(ck)
        gs_val = float(ev["goldstein_scale"]) if ev.get("goldstein_scale") is not None else 0.0
        if b is None:
            buckets[ck] = {
                "id": str(ev["id"]),
                "claim": str(ev.get("plain_label") or ""),
                "source_count": int(ev.get("num_sources") or 1),
                "mentions": 1,
                "official_or_gov": bool(ev.get("official_or_gov")),
                "goldstein_min": round(gs_val, 1),
                "quad_class": ev.get("quad_class"),
                "root_code": str(ev.get("event_root_code") or ""),
            }
        else:
            b["mentions"] += 1
            b["source_count"] = max(b["source_count"], int(ev.get("num_sources") or 1))
            b["official_or_gov"] = b["official_or_gov"] or bool(ev.get("official_or_gov"))
            b["goldstein_min"] = min(b["goldstein_min"], round(gs_val, 1))

    # Rank narrative clusters prioritizing material/verbal conflict & mentions
    narrative_claims = sorted(
        buckets.values(),
        key=lambda c: (
            1 if str(c["root_code"]) in _THREAT_ROOTS else 0,
            int(c["mentions"]),
            -float(c["goldstein_min"]),
        ),
        reverse=True,
    )[:8]

    valid_ids = {p["id"] for p in physical_signals} | {n["id"] for n in narrative_claims}
    contradictions: list[str] = []
    if not physical_signals:
        contradictions.append("NO_PHYSICAL_CORROBORATION")
    if case.get("missing_physical_feeds"):
        contradictions.append("MISSING_HISTORICAL:" + ",".join(case["missing_physical_feeds"][:3]))
    if s24["diplo"] > s24["mat_conflict"] and s24["diplo"] >= 2:
        contradictions.append("DIPLOMATIC_DEESCALATION_SIGNAL")
    if s24["official_ratio"] >= 0.70 and s24["count"] >= 3:
        contradictions.append("HIGH_OFFICIAL_RHETORIC_RATIO")

    features = {
        "s24": s24,
        "s72": s72,
        "spike_ratio": spike_ratio,
        "base_daily_conflict": round(base_daily_conflict, 2),
        "physical_count": len(physical_signals),
        "narrative_count": len(narrative_claims),
    }
    blind_name = _blind_label(case)
    packet = {
        "target_id": opaque_id,
        "name": blind_name,
        "t_c": tc.isoformat(),
        "physical_signals": physical_signals,
        "narrative_claims": narrative_claims,
        "contradictions_or_missing": contradictions,
        "gdelt_metrics": {
            "events_24h": s24["count"],
            "material_conflict_24h": s24["mat_conflict"],
            "verbal_conflict_24h": s24["verb_conflict"],
            "threat_or_force_24h": s24["threat_or_force"],
            "diplomatic_24h": s24["diplo"],
            "unique_domains_24h": s24["unique_domains"],
            "spike_ratio_vs_baseline": spike_ratio,
            "goldstein_mean_24h": s24["goldstein_mean"],
            "official_ratio_24h": s24["official_ratio"],
        },
    }
    return packet, valid_ids, features


def score_deterministic_ablation(
    case: dict[str, Any],
    packet: dict[str, Any],
    valid_ids: set[str],
    features: dict[str, Any],
) -> VerdictModel:
    """Transparent deterministic rule scorer BEFORE the strict 0.35 physical cap."""
    s24 = features["s24"]
    spike = float(features["spike_ratio"])
    phys_n = int(features["physical_count"])
    total_24 = int(s24["count"])

    blind_name = _blind_label(case)
    if total_24 == 0 and phys_n == 0:
        return VerdictModel(
            verdict=f"No GDELT conflict signal observed in {blind_name}",
            category="ROUTINE_NOISE",
            signal_vs_noise="LIKELY_NOISE",
            predicted_next="No escalation indicated by available historical GDELT data",
            p_materialize=0.10,
            p_noise_or_spin=0.82,
            horizon_hours=72,
            lead_indicators=[],
            disqualifiers=["zero recent events"],
            evidence_ids=[],
        )

    # Baseline-relative heuristic (avoids raw-volume saturation during chronic crises/talks)
    mat_ratio = s24["mat_conflict"] / max(1, total_24)
    verb_ratio = s24["verb_conflict"] / max(1, total_24)
    diplo_ratio = s24["diplo"] / max(1, total_24)
    # Spike above baseline is stronger evidence than steady high volume chatter
    spike_excess = max(0.0, spike - 1.15)
    spike_score = min(2.4, 0.95 * math.log1p(spike_excess))
    mat_edge = 1.10 * (mat_ratio - verb_ratio)
    threat_density = min(1.0, 1.40 * (s24["threat_or_force"] / max(1, total_24)))
    diplo_pen = min(1.6, 2.0 * diplo_ratio)
    official_pen = 0.45 if (s24["official_ratio"] >= 0.60 and mat_ratio < 0.25) else 0.0
    phys_boost = 1.9 if phys_n > 0 else 0.0

    # High baseline volume with low spike indicates steady rumour/deadline chatter
    chatter_pen = 0.55 if (total_24 >= 180 and spike < 1.35) else 0.0

    logit = (
        -0.95
        + spike_score
        + mat_edge
        + threat_density
        + phys_boost
        - diplo_pen
        - official_pen
        - chatter_pen
    )
    p_mat = max(0.05, min(0.92, 1.0 / (1.0 + math.exp(-logit))))
    p_noise = round(max(0.05, min(0.95, 1.0 - p_mat)), 3)
    p_mat = round(p_mat, 3)

    if phys_n > 0:
        svn = "CONFIRMED_PHYSICAL"
        cat = (
            "AIRSPACE_CLOSURE"
            if "czib" in json.dumps(packet["physical_signals"]).lower()
            else "MIL_ACTIVITY"
        )
        verdict = f"Physical anomaly plus GDELT spike in {blind_name}"
        pred = "Heightened operational restriction or strike risk next 72h"
    elif p_mat >= 0.60:
        svn = "NARRATIVE_ONLY"
        cat = "MIL_ACTIVITY"
        verdict = f"Sharp conflict surge above baseline in {blind_name}"
        pred = "Elevated kinetic risk over next 24-72h window"
    elif p_mat >= 0.40:
        svn = "NARRATIVE_ONLY"
        cat = "DIPLOMATIC_SIGNAL"
        verdict = f"Moderate conflict rise above baseline in {blind_name}"
        pred = "Watch for physical confirmation before raising to high alert"
    else:
        svn = "LIKELY_NOISE"
        cat = "LIKELY_SPIN_OR_FAKE" if s24["verb_conflict"] >= 2 else "ROUTINE_NOISE"
        verdict = f"Steady rhetoric without baseline breakout in {blind_name}"
        pred = "No breakout above baseline expected next 72h"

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
        lead_indicators=[
            f"mat={s24['mat_conflict']} verb={s24['verb_conflict']}",
            f"spike={spike:.1f}x",
        ],
        disqualifiers=(
            ["missing historical phys"]
            if phys_n == 0
            else []
        ),
        evidence_ids=ev_ids,
    )


def _build_ablation_prompt(packet: dict[str, Any]) -> str:
    """Dedicated uncapped ablation prompt: NO 0.35 empty-physical cap instruction."""
    compact = json.dumps(packet, separators=(",", ":"), default=str)
    return (
        "You are a blunt intelligence verdict engine performing a historical GDELT-only "
        "forecasting benchmark. Output ONLY valid JSON matching the schema.\n"
        "NO essays, NO markdown, NO preamble.\n"
        "Rules:\n"
        "- Historical ADS-B/AIS/GPSJam feeds are NOT archived for past dates "
        "(MISSING_HISTORICAL). Evaluate honestly from the GDELT metrics & narrative claims "
        "alone whether a real kinetic strike occurs/is occurring vs postponed deadline, "
        "ultimatum chatter, diplomatic talks, or chronic baseline noise.\n"
        "- Use the FULL probability range [0.05..0.95] for `p_materialize` and "
        "`p_noise_or_spin`. Raise `p_materialize` above 0.60 when baseline-relative spike "
        "and material conflict clearly break out; keep it low (<0.35) when rhetoric, "
        "diplomatic signals, or steady unspiked chatter dominate.\n"
        "- `verdict`: specific 5-10 word blunt sentence. `predicted_next`: 5-12 word forecast.\n"
        "- Cite ONLY exact `id` strings present in `physical_signals` or `narrative_claims`. "
        "Never invent or alter IDs.\n"
        'EXAMPLE={"verdict":"Baseline-relative conflict surge signals elevated strike risk",'
        '"category":"MIL_ACTIVITY","signal_vs_noise":"NARRATIVE_ONLY",'
        '"predicted_next":"Watch for kinetic strikes over next 24-72h window",'
        '"p_materialize":0.68,"p_noise_or_spin":0.28,"horizon_hours":72,'
        '"lead_indicators":["spike 2.8x baseline"],"disqualifiers":["missing physical feeds"],'
        '"evidence_ids":["gdelt:123456"]}\n'
        f"INPUT={compact}"
    )


def _call_ollama_dual(
    packet: dict[str, Any],
    valid_ids: set[str],
    *,
    model: str,
    timeout_s: float = 60.0,
) -> tuple[VerdictModel, VerdictModel, str, list[str], float, int]:
    """Call Ollama once with uncapped ablation prompt; return both ablation & strict capped.

    Returns (ablation_uncapped, strict_capped, mode, flags, latency_s, invalid_id_count).
    """
    schema = VerdictModel.model_json_schema()
    prompt = _build_ablation_prompt(packet)
    is_thinking = model.startswith("qwen3")

    t_start = time.monotonic()
    # Wait politely for /tmp/neton_gpu.lock (scheduler may hold it briefly)
    got_lock = False
    deadline = time.monotonic() + 45.0
    while time.monotonic() < deadline:
        with _gpu_mutex() as got_gpu:
            if got_gpu:
                got_lock = True
                last_err = ""
                for attempt in range(2):
                    cur_prompt = (
                        prompt
                        if attempt == 0
                        else f"{prompt}\nPREVIOUS_ERROR={last_err[:160]}. Fix JSON schema strictly."
                    )
                    payload: dict[str, Any] = {
                        "model": model,
                        "prompt": cur_prompt,
                        "format": schema,
                        "stream": False,
                        "keep_alive": 0,
                        "options": {"temperature": 0.0, "num_ctx": 4096, "num_predict": 260},
                    }
                    if is_thinking:
                        payload["think"] = False
                    try:
                        resp = httpx.post(OLLAMA_URL, json=payload, timeout=timeout_s)
                        resp.raise_for_status()
                        raw_text = str(resp.json().get("response") or "").strip()
                        parsed = VerdictModel.model_validate_json(raw_text)
                        bad_ids = [eid for eid in parsed.evidence_ids if eid not in valid_ids]
                        good_ids = [eid for eid in parsed.evidence_ids if eid in valid_ids]
                        ablation_v = parsed.model_copy(update={"evidence_ids": good_ids})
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
    if not got_lock:
        raise RuntimeError("gpu_busy_timeout")
    raise RuntimeError("unreachable")


def _apply_strict_cap(v: VerdictModel, packet: dict[str, Any], valid_ids: set[str]) -> VerdictModel:
    checked, _ = apply_verdict_guardrails(v, packet, valid_ids)
    return checked


def _summarize_engine(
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
                "t0_utc": c["t0_utc"],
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
        max_p = max((float(r[prob_key]) for r in c_rows), default=0.0)
        hit_040 = max_p >= 0.40
        hit_060 = max_p >= 0.60
        if hit_040:
            fp_040 += 1
        if hit_060:
            fp_060 += 1
        false_table.append(
            {
                "case_id": c["case_id"],
                "name": c["name"],
                "t0_utc": c["t0_utc"],
                "max_p_materialize": round(max_p, 3),
                "crossed_040": hit_040,
                "crossed_060": hit_060,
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


def _top_discrepancies(records: list[dict[str, Any]], prob_key: str, limit: int = 10) -> list[dict[str, Any]]:
    scored: list[dict[str, Any]] = []
    for r in records:
        p = float(r[prob_key])
        y = int(r["materialized"])
        if y == 1 and p < 0.45:
            err_type = "MISSED_EARLY"
        elif y == 0 and p >= 0.40:
            err_type = "FALLEN_FOR_SPIN"
        else:
            continue
        scored.append(
            {
                "case_id": r["case_id"],
                "name": r["name"],
                "checkpoint": r["checkpoint"],
                "t_c": r["t_c"],
                "materialized": y,
                "p_materialize": round(p, 3),
                "sq_err": round((p - y) ** 2, 4),
                "error_type": err_type,
                "verdict": r["verdict"],
            }
        )
    scored.sort(key=lambda x: (-float(x["sq_err"]), x["case_id"]))
    return scored[:limit]


def render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Neton Historical 2026 Benchmark Backtest",
        "",
        f"- Generated: `{report['generated_at']}`",
        f"- Cases: `14` (`7` confirmed strikes, `7` postponed/cancelled deadlines)",
        f"- Checkpoints: `T-5d, T-4d, T-3d, T-2d, T-1d, T-12h, T-6h, T0`",
        f"- Ollama checkpoints: `{', '.join(report['ollama_checkpoints'])}` (`{report['ollama_model']}`)",
        "",
        "## Calibration Summary",
        "",
        "| Engine | Mode | Samples | Brier (mat) | LogLoss (mat) | Brier (noise) | FPR >= 0.40 | FPR >= 0.60 |",
        "|---|---|---:|---:|---:|---:|---:|---:|",
    ]
    for eng_name, modes in report["summaries"].items():
        for mode_name, s in modes.items():
            lines.append(
                f"| `{eng_name}` | `{mode_name}` | {s['sample_count']} | "
                f"`{s['brier_materialize']}` | `{s['log_loss_materialize']}` | "
                f"`{s['brier_noise_or_spin']}` | "
                f"{s['fpr_at_040_count']}/7 ({s['fpr_at_040_pct']}%) | "
                f"{s['fpr_at_060_count']}/7 ({s['fpr_at_060_pct']}%) |"
            )

    lines += [
        "",
        "## Per-Case Strike Lead Times (`narrative_only_ablation`)",
        "",
        "| Strike Case | Det >=0.40 | Det >=0.60 | Det Max p | Ollama >=0.40 | Ollama >=0.60 | Ollama Max p |",
        "|---|---|---|---:|---|---|---:|",
    ]
    det_leads = {r["case_id"]: r for r in report["summaries"]["deterministic_fallback"]["narrative_only_ablation"]["strike_lead_times"]}
    oll_leads = (
        {r["case_id"]: r for r in report["summaries"]["ollama"]["narrative_only_ablation"]["strike_lead_times"]}
        if "ollama" in report["summaries"]
        else {}
    )
    for cid, dl in det_leads.items():
        ol = oll_leads.get(cid, {})
        lines.append(
            f"| {dl['name']} | {dl['first_ge_040'] or '—'} | {dl['first_ge_060'] or '—'} | "
            f"{dl['max_p_materialize']:.2f} | {ol.get('first_ge_040') or '—'} | "
            f"{ol.get('first_ge_060') or '—'} | {ol.get('max_p_materialize', 0.0):.2f} |"
        )

    lines += [
        "",
        "## Top 10 Discrepancies (`deterministic_fallback`, `narrative_only_ablation`)",
        "",
        "| Case | Checkpoint | `p_mat` | Actual | Error Type | Verdict |",
        "|---|---|---:|---:|---|---|",
    ]
    for d in report["top_discrepancies_det_ablation"]:
        lines.append(
            f"| {d['name'][:28]} | {d['checkpoint']} | {d['p_materialize']:.2f} | "
            f"{d['materialized']} | `{d['error_type']}` | {d['verdict']} |"
        )

    lines += [
        "",
        "## Unavailable Historical Physical Feeds",
        "",
        "| Case | Data Source | Missing Physical Feeds | GDELT Events Cached |",
        "|---|---|---|---:|",
    ]
    for fs in report["feed_availability"]:
        lines.append(
            f"| {fs['name'][:30]} | `{fs['data_source']}` | "
            f"{', '.join(fs['missing_physical_feeds']) or 'None'} | {fs['events_cached']} |"
        )
    return "\n".join(lines) + "\n"


def _engine_telemetry(records: list[dict[str, Any]]) -> dict[str, Any]:
    if not records:
        return {
            "calls": 0,
            "fallback_count": 0,
            "fallback_pct": 0.0,
            "invalid_id_calls": 0,
            "invalid_id_pct": 0.0,
            "avg_latency_s": 0.0,
        }
    n = len(records)
    fb = sum(1 for r in records if str(r.get("engine_mode", "")).startswith("deterministic_fallback"))
    inv = sum(1 for r in records if int(r.get("invalid_id_count") or 0) > 0)
    lats = [float(r.get("latency_s") or 0.0) for r in records if r.get("latency_s") is not None]
    return {
        "calls": n,
        "fallback_count": fb,
        "fallback_pct": round(100.0 * fb / n, 1),
        "invalid_id_calls": inv,
        "invalid_id_pct": round(100.0 * inv / n, 1),
        "avg_latency_s": round(sum(lats) / len(lats), 2) if lats else 0.0,
    }


def render_comparison_markdown(comp: dict[str, Any]) -> str:
    lines = [
        "# Neton Historical 2026 Head-to-Head Model Comparison (14-Day Baseline)",
        "",
        f"- Generated: `{comp['generated_at']}`",
        f"- Lookback baseline: `14 days` (`T-5d` has ~9d prior baseline vs. prior 2d floor)",
        f"- Cases: `14` (`7` confirmed strikes, `7` postponed/cancelled deadlines)",
        f"- Checkpoints: `deterministic_fallback` = 8 (`T-5d..T0`); LLMs = 4 (`{', '.join(comp['ollama_checkpoints'])}`)",
        "- Prompts: `strict_production` enforces `p_materialize <= 0.35` when physical empty; "
        "`narrative_only_ablation` uses dedicated uncapped prompt (zero hindsight labels).",
        "",
        "## Calibration & FPR Head-to-Head",
        "",
        "| Engine | Mode | N | Brier (mat) | LogLoss (mat) | Brier (noise) | LogLoss (noise) | FPR >=0.40 | FPR >=0.60 |",
        "|---|---|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for eng_name, modes in comp["engines"].items():
        for mode_name in ("strict_production", "narrative_only_ablation"):
            s = modes[mode_name]
            lines.append(
                f"| `{eng_name}` | `{mode_name}` | {s['sample_count']} | "
                f"`{s['brier_materialize']}` | `{s['log_loss_materialize']}` | "
                f"`{s['brier_noise_or_spin']}` | `{s['log_loss_noise_or_spin']}` | "
                f"{s['fpr_at_040_count']}/7 ({s['fpr_at_040_pct']}%) | "
                f"{s['fpr_at_060_count']}/7 ({s['fpr_at_060_pct']}%) |"
            )

    lines += [
        "",
        "## Reliability & Latency",
        "",
        "| Engine | Calls | Fallbacks | Invalid Evidence IDs | Avg Latency (s) |",
        "|---|---:|---:|---:|---:|",
    ]
    for eng_name, t in comp["telemetry"].items():
        lines.append(
            f"| `{eng_name}` | {t['calls']} | "
            f"{t['fallback_count']} ({t['fallback_pct']}%) | "
            f"{t['invalid_id_calls']} ({t['invalid_id_pct']}%) | "
            f"{t['avg_latency_s']:.2f} |"
        )

    lines += [
        "",
        "## Per-Case Strike Lead Times (`narrative_only_ablation`)",
        "",
    ]
    eng_names = list(comp["engines"].keys())
    hdr = "| Strike Case | " + " | ".join(f"{e} >=0.40 / >=0.60 (max)" for e in eng_names) + " |"
    sep = "|---|" + "|".join(["---"] * len(eng_names)) + "|"
    lines += [hdr, sep]
    by_eng = {
        e: {r["case_id"]: r for r in comp["engines"][e]["narrative_only_ablation"]["strike_lead_times"]}
        for e in eng_names
    }
    first_eng = by_eng[eng_names[0]]
    for cid, meta in first_eng.items():
        cells = []
        for e in eng_names:
            row = by_eng[e][cid]
            cells.append(
                f"{row['first_ge_040'] or '—'} / {row['first_ge_060'] or '—'} "
                f"({row['max_p_materialize']:.2f})"
            )
        lines.append(f"| {meta['name']} | " + " | ".join(cells) + " |")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 14-case 2026 historical benchmark")
    parser.add_argument("--skip-ollama", action="store_true")
    parser.add_argument(
        "--model",
        "--ollama-model",
        dest="ollama_model",
        default=OLLAMA_MODEL,
        help="Single Ollama model to evaluate (used when --compare-models is omitted)",
    )
    parser.add_argument(
        "--compare-models",
        default=None,
        help="Comma-separated list of Ollama models for head-to-head comparison",
    )
    parser.add_argument("--timeout-s", type=float, default=60.0)
    args = parser.parse_args()

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    cases: list[dict[str, Any]] = manifest["cases"]
    checkpoints: list[dict[str, Any]] = manifest["checkpoints"]
    ollama_cps = set(manifest.get("ollama_checkpoints") or ["T-3d", "T-1d", "T-6h", "T0"])

    models_to_run: list[str]
    if args.skip_ollama:
        models_to_run = []
    elif args.compare_models:
        models_to_run = [m.strip() for m in args.compare_models.split(",") if m.strip()]
    else:
        models_to_run = [args.ollama_model]

    det_records: list[dict[str, Any]] = []
    cached_packets: dict[tuple[str, str], tuple[dict[str, Any], set[str], dict[str, Any], VerdictModel, VerdictModel]] = {}
    feed_availability: list[dict[str, Any]] = []

    for idx, c in enumerate(cases, start=1):
        opaque_id = f"case_{idx:02d}"
        cache_path = CACHE_DIR / f"{c['case_id']}.json"
        if not cache_path.exists():
            print(
                f"MISSING CACHE for {c['case_id']}: run fetch_historical_backtest_data.py first",
                file=sys.stderr,
            )
            return 1
        cache = json.loads(cache_path.read_text(encoding="utf-8"))
        feed_availability.append(
            {
                "case_id": c["case_id"],
                "name": c["name"],
                "data_source": c["data_source"],
                "missing_physical_feeds": c.get("missing_physical_feeds") or [],
                "events_cached": cache.get("events_count", 0),
                "physical_cached": cache.get("physical_count", 0),
                "slices_ok": cache.get("slices_ok", 0),
                "slices_requested": cache.get("slices_requested", 0),
            }
        )
        t0 = _parse_utc(c["t0_utc"])
        for cp in checkpoints:
            cp_label = str(cp["label"])
            t_c = t0 + timedelta(hours=int(cp["offset_hours"]))
            packet, valid_ids, features = build_context_at_cutoff(
                c, cache, t_c, opaque_id=opaque_id
            )
            raw_det = score_deterministic_ablation(c, packet, valid_ids, features)
            strict_det = _apply_strict_cap(raw_det, packet, valid_ids)
            cached_packets[(c["case_id"], cp_label)] = (
                packet,
                valid_ids,
                features,
                raw_det,
                strict_det,
            )
            det_records.append(
                {
                    "case_id": c["case_id"],
                    "name": c["name"],
                    "checkpoint": cp_label,
                    "t_c": t_c.isoformat(),
                    "materialized": int(c["materialized"]),
                    "noise_or_spin": int(c["noise_or_spin"]),
                    "verdict": raw_det.verdict,
                    "strict_verdict": strict_det.verdict,
                    "category": raw_det.category,
                    "p_mat_ablation": raw_det.p_materialize,
                    "p_noise_ablation": raw_det.p_noise_or_spin,
                    "p_mat_strict": strict_det.p_materialize,
                    "p_noise_strict": strict_det.p_noise_or_spin,
                    "events_24h": features["s24"]["count"],
                    "mat_conflict_24h": features["s24"]["mat_conflict"],
                    "verb_conflict_24h": features["s24"]["verb_conflict"],
                    "spike_ratio": features["spike_ratio"],
                    "physical_count": features["physical_count"],
                }
            )

    model_records: dict[str, list[dict[str, Any]]] = {}
    for model_name in models_to_run:
        print(f"\n--- Evaluating model: {model_name} ({len(cases)} cases x {len(ollama_cps)} cps) ---")
        recs: list[dict[str, Any]] = []
        for c in cases:
            t0 = _parse_utc(c["t0_utc"])
            for cp in checkpoints:
                cp_label = str(cp["label"])
                if cp_label not in ollama_cps:
                    continue
                t_c = t0 + timedelta(hours=int(cp["offset_hours"]))
                packet, valid_ids, features, raw_det, strict_det = cached_packets[
                    (c["case_id"], cp_label)
                ]
                if features["physical_count"] == 0 and features["s24"]["count"] == 0:
                    oll_ablation = raw_det
                    oll_strict = strict_det
                    oll_mode = "deterministic_empty_slice"
                    oll_flags: list[str] = []
                    lat_s = 0.0
                    inv_cnt = 0
                else:
                    try:
                        (
                            oll_ablation,
                            oll_strict,
                            oll_mode,
                            oll_flags,
                            lat_s,
                            inv_cnt,
                        ) = _call_ollama_dual(
                            packet,
                            valid_ids,
                            model=model_name,
                            timeout_s=args.timeout_s,
                        )
                    except Exception as exc:
                        oll_ablation = raw_det
                        oll_strict = strict_det
                        oll_mode = "deterministic_fallback"
                        oll_flags = [f"ollama_fallback:{type(exc).__name__}"]
                        lat_s = 0.0
                        inv_cnt = 0
                recs.append(
                    {
                        "case_id": c["case_id"],
                        "name": c["name"],
                        "checkpoint": cp_label,
                        "t_c": t_c.isoformat(),
                        "materialized": int(c["materialized"]),
                        "noise_or_spin": int(c["noise_or_spin"]),
                        "verdict": oll_ablation.verdict,
                        "engine_mode": oll_mode,
                        "guardrail_flags": oll_flags,
                        "latency_s": round(lat_s, 3),
                        "invalid_id_count": inv_cnt,
                        "p_mat_strict": oll_strict.p_materialize,
                        "p_noise_strict": oll_strict.p_noise_or_spin,
                        "p_mat_ablation": oll_ablation.p_materialize,
                        "p_noise_ablation": oll_ablation.p_noise_or_spin,
                        "events_24h": features["s24"]["count"],
                        "physical_count": features["physical_count"],
                    }
                )
            print(f"  done {c['case_id']} ({model_name})")
        model_records[model_name] = recs

    engines_summary: dict[str, Any] = {
        "deterministic_fallback": {
            "strict_production": _summarize_engine(det_records, cases, "p_mat_strict", "p_noise_strict"),
            "narrative_only_ablation": _summarize_engine(det_records, cases, "p_mat_ablation", "p_noise_ablation"),
        }
    }
    telemetry: dict[str, Any] = {"deterministic_fallback": _engine_telemetry([])}
    for model_name, recs in model_records.items():
        engines_summary[model_name] = {
            "strict_production": _summarize_engine(recs, cases, "p_mat_strict", "p_noise_strict"),
            "narrative_only_ablation": _summarize_engine(recs, cases, "p_mat_ablation", "p_noise_ablation"),
        }
        telemetry[model_name] = _engine_telemetry(recs)

    if len(models_to_run) >= 2:
        comp = {
            "generated_at": datetime.now(UTC).isoformat(),
            "benchmark_id": manifest["benchmark_id"],
            "lookback_days": 14,
            "ollama_checkpoints": sorted(ollama_cps),
            "engines": engines_summary,
            "telemetry": telemetry,
            "top_discrepancies": {
                "deterministic_fallback": _top_discrepancies(det_records, "p_mat_ablation", 10),
                **{m: _top_discrepancies(model_records[m], "p_mat_ablation", 10) for m in models_to_run},
            },
            "feed_availability": feed_availability,
            "records_by_engine": {
                "deterministic_fallback": det_records,
                **model_records,
            },
        }
        COMPARISON_JSON.write_text(json.dumps(comp, indent=2, default=str), encoding="utf-8")
        COMPARISON_MD.write_text(render_comparison_markdown(comp), encoding="utf-8")
        print(f"\nSaved {COMPARISON_JSON} & {COMPARISON_MD}")
        print(render_comparison_markdown(comp))

    primary_model = models_to_run[-1] if models_to_run else args.ollama_model
    primary_ollama_recs = model_records.get(primary_model, [])
    summaries = {"deterministic_fallback": engines_summary["deterministic_fallback"]}
    if primary_ollama_recs:
        summaries["ollama"] = engines_summary[primary_model]
    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "benchmark_id": manifest["benchmark_id"],
        "lookback_days": 14,
        "ollama_model": primary_model,
        "ollama_checkpoints": sorted(ollama_cps),
        "summaries": summaries,
        "top_discrepancies_det_ablation": _top_discrepancies(det_records, "p_mat_ablation", 10),
        "top_discrepancies_ollama": (
            _top_discrepancies(primary_ollama_recs, "p_mat_ablation", 10)
            if primary_ollama_recs
            else []
        ),
        "feed_availability": feed_availability,
        "det_records": det_records,
        "ollama_records": primary_ollama_recs,
    }
    REPORT_JSON.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    REPORT_MD.write_text(render_markdown(report), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
