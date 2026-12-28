#!/usr/bin/env python3
"""Neton 14-Case 2026 Historical Benchmark v3 & Stepwise Ablation Matrix.

Reuses the existing 879 GDELT 2.0 slices (`cache/`) + newly fetched real 2026 caches
(`cache_v3/`: USGS seismic, RIPEstat BGP microstructure, Wikimedia multilingual
revisions, IEM ASOS/METAR, Open-Meteo marine, UK FCDO). Zero fake data, zero hindsight.

Runs:
  1. `v2_baseline` (reference from `historical_2026_v2_report.json`)
  2. `+ gdelt_anti_echo_entropy_divergence`
  3. `+ wikimedia_multilingual_revisions`
  4. `+ metar_sigmet_lunar_gate`
  5. `+ usgs_emsc_seismic`
  6. `+ ripestat_bgp_microstructure`
  7. `+ polymarket_microstructure` (honest `MISSING_HISTORICAL` note)
  8. `+ temporal_sequence_motifs`
  9. Full v3 stack: `deterministic_fallback` (`T-5d..T0`) AND `qwen3.5:9b-q4_K_M`
     (`T-3d`, `T-1d`, `T-6h`, `T0`, `think=false`, `num_ctx=4096`, `keep_alive=0`).
"""

from __future__ import annotations

import argparse
import json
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
from pipeline.signals.aggregator import aggregate_signals, readings_from_legacy_signals  # noqa: E402
from pipeline.signals.connectors.context import (  # noqa: E402
    build_gdelt_context_readings,
    build_wikimedia_context_reading,
    compute_gdelt_anti_echo_metrics,
    compute_wikimedia_burst_metrics,
    extract_counter_indicators,
)
from pipeline.signals.connectors.ew_net import score_bgp_microstructure  # noqa: E402
from pipeline.signals.connectors.gates import (  # noqa: E402
    build_weather_gate_reading,
    evaluate_weather_gate,
)
from pipeline.signals.connectors.geophysical import evaluate_geophysical_readings  # noqa: E402
from pipeline.signals.contract import (  # noqa: E402
    BaselineMode,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)
from pipeline.signals.motifs import detect_sequence_motifs  # noqa: E402
from pipeline.verdict import (  # noqa: E402
    OLLAMA_MODEL,
    OLLAMA_URL,
    VerdictModel,
    _gpu_mutex,
    apply_verdict_guardrails,
    compute_dual_axis_scores,
)

MANIFEST_PATH = ROOT / "data" / "backtests" / "historical_2026_cases.json"
CACHE_DIR = ROOT / "data" / "backtests" / "historical_2026" / "cache"
CACHE_V3_DIR = ROOT / "data" / "backtests" / "historical_2026" / "cache_v3"
V2_REPORT_PATH = ROOT / "data" / "backtests" / "historical_2026_v2_report.json"
OUT_JSON = ROOT / "data" / "backtests" / "historical_2026_v3_report.json"
OUT_MD = ROOT / "data" / "backtests" / "historical_2026_v3_report.md"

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

_ABLATION_STAGES: tuple[tuple[str, set[str]], ...] = (
    ("v2_features_det", set()),
    ("+ gdelt_anti_echo", {"anti_echo"}),
    ("+ wikimedia_revs", {"anti_echo", "wiki"}),
    ("+ metar_wx_lunar", {"anti_echo", "wiki", "wx_lunar"}),
    ("+ usgs_seismic", {"anti_echo", "wiki", "wx_lunar", "seismic"}),
    ("+ ripestat_bgp", {"anti_echo", "wiki", "wx_lunar", "seismic", "bgp"}),
    ("+ polymarket_micro", {"anti_echo", "wiki", "wx_lunar", "seismic", "bgp", "pm_note"}),
    ("full_v3_motifs", {"anti_echo", "wiki", "wx_lunar", "seismic", "bgp", "pm_note", "motifs"}),
)


def _parse_utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def build_v3_context(
    case: dict[str, Any],
    cache_gdelt: dict[str, Any],
    cache_v3: dict[str, Any],
    t_c: datetime,
    *,
    opaque_id: str,
    features: set[str],
    narrative_only: bool = False,
) -> tuple[dict[str, Any], set[str]]:
    tc = _parse_utc(t_c.isoformat())
    w_24 = tc - timedelta(hours=24)
    w_72 = tc - timedelta(hours=72)
    w_base = tc - timedelta(days=14)
    bbox = [float(x) for x in case["bbox"]]
    ccs = [str(x).upper() for x in case.get("country_codes") or []]
    primary_cc = ccs[0] if ccs else "IR"

    eligible = [
        ev
        for ev in (cache_gdelt.get("events") or [])
        if _parse_utc(ev["published_at"]) <= tc
        and _parse_utc(ev["event_date"]) <= tc
        and _parse_utc(ev["published_at"]) >= w_base
    ]
    rec_24 = [e for e in eligible if _parse_utc(e["published_at"]) >= w_24]
    win_72 = [e for e in eligible if _parse_utc(e["published_at"]) >= w_72]
    prior = [e for e in eligible if _parse_utc(e["published_at"]) < w_24]

    # Legacy physical records (strictly Case #1 local DB unless narrative_only)
    physical_signals: list[dict[str, Any]] = []
    if not narrative_only:
        for pr in cache_gdelt.get("physical_records") or []:
            if _parse_utc(pr["published_at"]) <= tc and _parse_utc(
                pr.get("event_time") or pr["published_at"]
            ) <= tc:
                physical_signals.append(
                    {
                        "id": str(pr["id"]),
                        "domain": str(pr["domain"]),
                        "severity": str(pr.get("severity") or "high"),
                        "detail": str(pr.get("detail") or pr["domain"])[:90],
                    }
                )
    readings: list[SignalReading] = readings_from_legacy_signals(physical_signals)
    valid_ids: set[str] = {str(p["id"]) for p in physical_signals}

    # Narrative claim buckets (72h)
    buckets: dict[str, dict[str, Any]] = {}
    for ev in win_72:
        ck = str(ev.get("cluster_key") or ev["id"])
        gs = float(ev["goldstein_scale"]) if ev.get("goldstein_scale") is not None else 0.0
        b = buckets.get(ck)
        if b is None:
            buckets[ck] = {
                "id": str(ev["id"]),
                "claim": str(ev.get("plain_label") or ""),
                "source_count": int(ev.get("num_sources") or 1),
                "mentions": 1,
                "official_or_gov": bool(ev.get("official_or_gov")),
                "goldstein_min": round(gs, 1),
                "root_code": str(ev.get("event_root_code") or ""),
            }
        else:
            b["mentions"] += 1
            b["source_count"] = max(b["source_count"], int(ev.get("num_sources") or 1))
            b["official_or_gov"] = b["official_or_gov"] or bool(ev.get("official_or_gov"))
            b["goldstein_min"] = min(b["goldstein_min"], round(gs, 1))
    narrative_claims = sorted(
        buckets.values(),
        key=lambda c: (int(c["mentions"]), -float(c["goldstein_min"])),
        reverse=True,
    )[:8]
    for nc in narrative_claims:
        valid_ids.add(str(nc["id"]))

    base_days = (
        max(
            1.0,
            (w_24 - min(_parse_utc(e["published_at"]) for e in prior)).total_seconds() / 86400.0,
        )
        if prior
        else 1.0
    )
    mat_24 = sum(1 for e in rec_24 if e.get("quad_class") == 4)
    verb_24 = sum(1 for e in rec_24 if e.get("quad_class") == 3)
    mat_verb_base = sum(1 for e in prior if e.get("quad_class") in (3, 4)) / base_days
    spike_ratio = round((mat_24 + verb_24) / max(1.0, mat_verb_base), 2)

    anti_echo: dict[str, Any] = {}
    if "anti_echo" in features:
        anti_echo = compute_gdelt_anti_echo_metrics(
            eligible,
            recent_24h=rec_24,
            baseline_prior=prior,
            country_codes=ccs,
            spike_ratio=spike_ratio,
        )

    wiki_m: dict[str, Any] = {}
    if "wiki" in features:
        wiki_m = compute_wikimedia_burst_metrics(
            list(cache_v3.get("wikimedia_revisions") or []), t_c=tc
        )
        readings.append(build_wikimedia_context_reading(wiki_m, t_v=tc, t_k=tc))

    go_nogo_env: dict[str, Any] = {}
    if "wx_lunar" in features:
        go_nogo_env = evaluate_weather_gate(
            bbox=bbox,
            country_iso2=primary_cc,
            t_v=tc,
            metar_obs=list(cache_v3.get("metar_obs") or []),
            marine_hours=list(cache_v3.get("marine_hours") or []),
        )
        readings.append(build_weather_gate_reading(go_nogo_env, t_v=tc, t_k=tc))

    seis_info: dict[str, Any] = {}
    if "seismic" in features and not narrative_only:
        s_reads, seis_info = evaluate_geophysical_readings(
            list(cache_v3.get("seismic_events") or []), t_v=tc, t_k=tc, window_hours=48
        )
        readings.extend(s_reads)
        for sr in s_reads:
            valid_ids.update(sr.evidence_ids)
            physical_signals.append(
                {
                    "id": sr.evidence_ids[0] if sr.evidence_ids else "usgs:anom",
                    "domain": "GEOPHYSICAL",
                    "severity": "high" if sr.anomaly_score >= 0.7 else "medium",
                    "detail": f"Seismic {sr.sub_signal} M{sr.value}",
                }
            )

    bgp_info: dict[str, Any] = {}
    if "bgp" in features and not narrative_only:
        bgp_info = score_bgp_microstructure(list(cache_v3.get("bgp_stats") or []), t_c=tc)
        if bgp_info.get("bgp_anomaly"):
            eid = f"bgp:micro:{primary_cc}:{bgp_info['prefix_drop_pct']}pct"
            readings.append(
                SignalReading(
                    connector_id="ripestat_bgp",
                    domain=DomainId.EW_NET,
                    sub_signal="bgp_microstructure",
                    cadence=Cadence.FAST_2_12H,
                    role=SignalRole.CORROBORATOR,
                    value=float(bgp_info["prefix_drop_pct"]),
                    baseline_days=14.0,
                    baseline_mode=BaselineMode.FLAT_14D,
                    anomaly_score=float(bgp_info["anomaly_score"]),
                    direction=Direction.ESCALATING,
                    status=ConnectorStatus.LIVE,
                    event_time=tc,
                    ingested_at=tc,
                    evidence_ids=[eid],
                )
            )
            valid_ids.add(eid)
            physical_signals.append(
                {
                    "id": eid,
                    "domain": "EW_NET",
                    "severity": "high" if float(bgp_info["anomaly_score"]) >= 0.65 else "medium",
                    "detail": f"RIPEstat BGP prefix drop {bgp_info['prefix_drop_pct']}%",
                }
            )

    official_ratio = (
        sum(1 for e in rec_24 if e.get("official_or_gov")) / max(1, len(rec_24)) if rec_24 else 0.0
    )
    threat_n = sum(1 for e in win_72 if str(e.get("event_root_code") or "") in ("13", "15"))
    action_n = sum(1 for e in win_72 if str(e.get("event_root_code") or "") in ("18", "19", "20"))
    deesc_n = sum(
        1 for e in win_72 if str(e.get("event_root_code") or "") in ("03", "04", "05", "06", "08")
    )
    counters, ratios = extract_counter_indicators(
        narrative_claims=narrative_claims,
        cameo_threat_count=threat_n,
        cameo_action_count=action_n,
        cameo_deesc_count=deesc_n,
        cameo_total_count=max(1, len(win_72)),
        anti_echo_metrics=anti_echo or None,
    )

    agg_pre = aggregate_signals(readings)
    active_fams = agg_pre.active_physical_domain_ids
    rhet, phys = compute_dual_axis_scores(
        spike_ratio=spike_ratio,
        threat_vs_action_ratio=ratios["cameo_threat_vs_action_ratio"],
        official_ratio=official_ratio,
        narrative_cluster_count=len(narrative_claims),
        active_physical_families=active_fams,
        counter_indicators=counters,
    )
    ctx_reads = build_gdelt_context_readings(
        narrative_claims=narrative_claims,
        counter_indicators=counters,
        rhetoric_score=rhet,
        t_v=tc,
        t_k=tc,
        anti_echo_metrics=anti_echo or None,
    )
    all_reads = [*readings, *ctx_reads]
    agg = aggregate_signals(all_reads)
    motifs: list[dict[str, Any]] = []
    if "motifs" in features:
        motifs = detect_sequence_motifs(
            all_reads,
            t_v=tc,
            t_k=tc,
            weather_explained_air=agg.weather_explained_air,
            anti_echo_metrics=anti_echo or None,
        )

    packet: dict[str, Any] = {
        "target_id": opaque_id,
        "region": _BLIND_REGIONS.get(str(case["case_id"]), "Region"),
        "t_c": tc.isoformat(),
        "rhetoric_score": rhet,
        "physical_commitment_score": phys,
        "active_physical_families": agg.active_physical_domain_ids,
        "domain_assessments": [da.model_dump(mode="json") for da in agg.voting_domains],
        "counter_indicators": counters,
        "anti_echo_metrics": anti_echo,
        "wikimedia_velocity": wiki_m,
        "go_nogo_env": go_nogo_env,
        "sequence_motifs": motifs,
        "bgp_microstructure": bgp_info,
        "seismic_screening": seis_info,
        "missing_historical_feeds": list(cache_v3.get("missing_historical_feeds") or []),
        "physical_signals": physical_signals[:8],
        "narrative_claims": narrative_claims[:6],
    }
    return packet, valid_ids


def _det_score_v3(packet: dict[str, Any], valid_ids: set[str]) -> VerdictModel:
    """Deterministic v3 scorer honoring strict anti-double-counting AND-gates."""
    fams = list(packet["active_physical_families"])
    n_fam = len(fams)
    rhet = float(packet["rhetoric_score"])
    counters = list(packet["counter_indicators"])
    motifs = list(packet["sequence_motifs"])
    ev_ids = [str(p["id"]) for p in packet["physical_signals"][:3]] + [
        str(n["id"]) for n in packet["narrative_claims"][:2]
    ]
    ev_ids = [e for e in ev_ids if e in valid_ids]

    has_sd_motif = any(m.get("polarity") == "STAND_DOWN" for m in motifs)
    if n_fam >= 2:
        p_mat, p_noise, svn, cat = 0.78, 0.16, "CONFIRMED_PHYSICAL", "MIL_ACTIVITY"
    elif n_fam == 1:
        p_mat, p_noise, svn, cat = 0.50, 0.40, "MIXED", "MIL_ACTIVITY"
    else:
        base = 0.24 if rhet >= 0.45 else 0.14
        if has_sd_motif:
            base = max(0.06, base - 0.08)
        p_mat = base
        p_noise = round(max(0.68, 0.90 - base), 3)
        svn = "DEADLINE_NO_EXECUTION" if counters else "NARRATIVE_ONLY"
        cat = "DEADLINE_NO_EXECUTION" if counters else "DIPLOMATIC_SIGNAL"

    raw = VerdictModel(
        verdict=(
            f"Physical corroboration active across {n_fam} domains"
            if n_fam >= 2
            else (
                "Single domain anomaly awaiting second corroborator"
                if n_fam == 1
                else "Narrative activity without independent physical corroboration"
            )
        ),
        category=cat,  # type: ignore[arg-type]
        signal_vs_noise=svn,  # type: ignore[arg-type]
        predicted_next=(
            "Execution risk elevated while physical domains align"
            if n_fam >= 2
            else "No high-confidence strike call without second domain"
        ),
        p_materialize=round(p_mat, 3),
        p_noise_or_spin=round(p_noise, 3),
        evidence_ids=ev_ids,
    )
    checked, _ = apply_verdict_guardrails(raw, packet, valid_ids)
    return checked


def _compact_v3_packet(packet: dict[str, Any]) -> dict[str, Any]:
    ae = packet.get("anti_echo_metrics") or {}
    wm = packet.get("wikimedia_velocity") or {}
    wx = packet.get("go_nogo_env") or {}
    return {
        "target_id": packet["target_id"],
        "region": packet["region"],
        "rhetoric_score": packet["rhetoric_score"],
        "physical_commitment_score": packet["physical_commitment_score"],
        "active_physical_families": packet["active_physical_families"],
        "counter_indicators": packet["counter_indicators"],
        "anti_echo": {
            k: ae.get(k)
            for k in (
                "domain_entropy_norm",
                "unique_cluster_ratio",
                "echo_flag",
                "organic_signal_flag",
                "local_vs_global_action_delta",
                "kinetic_accel_ratio",
            )
        }
        if ae
        else {},
        "wiki_velocity": {
            k: wm.get(k)
            for k in ("revision_spike_ratio", "cross_language_burst", "novel_editor_ratio")
        }
        if wm
        else {},
        "wx_gate": {
            "go_nogo": wx.get("go_nogo"),
            "lunar": (wx.get("lunar") or {}).get("visibility_class"),
        }
        if wx
        else {},
        "motifs": [m["motif"] for m in (packet.get("sequence_motifs") or [])],
        "physical_signals": (packet.get("physical_signals") or [])[:5],
        "narrative_claims": (packet.get("narrative_claims") or [])[:5],
    }


def _call_ollama_v3(
    packet: dict[str, Any],
    valid_ids: set[str],
    *,
    model: str = OLLAMA_MODEL,
    timeout_s: float = 45.0,
) -> tuple[VerdictModel, str, float, int]:
    schema = VerdictModel.model_json_schema()
    compact = _compact_v3_packet(packet)
    prompt = (
        "You are a contradiction-first intelligence verdict engine. "
        "Output ONLY valid JSON matching schema.\n"
        "Rules: 0 active_physical_families => p_materialize<=0.35; 1 family => <=0.55; "
        ">=2 => CONFIRMED_PHYSICAL allowed.\n"
        "Treat GDELT anti-echo, Wikimedia velocity, and lunar/wx as non-voting context/gates. "
        "Cite ONLY exact id strings from physical_signals or narrative_claims.\n"
        'EXAMPLE={"verdict":"Loud rhetoric without physical commitment or execution",'
        '"category":"DEADLINE_NO_EXECUTION","signal_vs_noise":"DEADLINE_NO_EXECUTION",'
        '"predicted_next":"Deadline likely slips unless physical domains converge",'
        '"p_materialize":0.18,"p_noise_or_spin":0.78,"horizon_hours":72,'
        '"lead_indicators":["0 physical domains"],"disqualifiers":["low entropy echo"],'
        '"evidence_ids":["gdelt:1"],"rhetoric_score":0.62,'
        '"physical_commitment_score":0.0,"active_physical_families":[],'
        '"counter_indicators":["DIPLO_COOP_RATIO:0.35"],'
        '"prediction_market_signal":"UNAVAILABLE"}\n'
        f"INPUT={json.dumps(compact, separators=(',', ':'), default=str)}"
    )
    t0 = time.monotonic()
    with _gpu_mutex() as got:
        if not got:
            return _det_score_v3(packet, valid_ids), "fallback:lock_busy", 0.0, 0
        fb_reason = "http_error"
        for attempt in range(2):
            try:
                resp = httpx.post(
                    OLLAMA_URL,
                    json={
                        "model": model,
                        "prompt": prompt if attempt == 0 else prompt + "\nFix JSON strictly.",
                        "format": schema,
                        "stream": False,
                        "keep_alive": 0,
                        "options": {"temperature": 0.0, "num_ctx": 4096, "num_predict": 320},
                        "think": False,
                    },
                    timeout=timeout_s,
                )
                resp.raise_for_status()
                raw_txt = str(resp.json().get("response") or "").strip()
                parsed = VerdictModel.model_validate_json(raw_txt)
                inv = sum(1 for eid in parsed.evidence_ids if eid not in valid_ids)
                checked, _ = apply_verdict_guardrails(parsed, packet, valid_ids)
                return checked, f"ollama:{model}", time.monotonic() - t0, inv
            except httpx.TimeoutException:
                fb_reason = "timeout"
            except httpx.HTTPError:
                fb_reason = "http_error"
            except Exception:
                fb_reason = "schema_error"
    return _det_score_v3(packet, valid_ids), f"fallback:{fb_reason}", time.monotonic() - t0, 0


def _summarize_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    pm = [float(r["p_materialize"]) for r in rows]
    ym = [int(r["label"]) for r in rows]
    by_case: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_case.setdefault(r["case_id"], []).append(r)

    strikes = [rs for rs in by_case.values() if int(rs[0]["label"]) == 1]
    falses = [rs for rs in by_case.values() if int(rs[0]["label"]) == 0]
    rec_040 = sum(1 for rs in strikes if max(float(x["p_materialize"]) for x in rs) >= 0.40)
    rec_060 = sum(1 for rs in strikes if max(float(x["p_materialize"]) for x in rs) >= 0.60)
    fpr_040 = sum(1 for rs in falses if max(float(x["p_materialize"]) for x in rs) >= 0.40)
    fpr_060 = sum(1 for rs in falses if max(float(x["p_materialize"]) for x in rs) >= 0.60)
    fallbacks = sum(1 for r in rows if str(r.get("mode", "")).startswith("fallback:"))
    inv_ids = sum(int(r.get("invalid_ids") or 0) for r in rows)
    lats = [float(r["latency_s"]) for r in rows if float(r.get("latency_s") or 0.0) > 0]
    bm = compute_brier(pm, ym)
    ll = compute_log_loss(pm, ym)
    return {
        "samples": len(rows),
        "brier": round(bm, 4) if bm is not None else None,
        "log_loss": round(ll, 4) if ll is not None else None,
        "recall_040": f"{rec_040}/{len(strikes)} ({100*rec_040/max(1,len(strikes)):.1f}%)",
        "recall_060": f"{rec_060}/{len(strikes)} ({100*rec_060/max(1,len(strikes)):.1f}%)",
        "fpr_040": f"{fpr_040}/{len(falses)} ({100*fpr_040/max(1,len(falses)):.1f}%)",
        "fpr_060": f"{fpr_060}/{len(falses)} ({100*fpr_060/max(1,len(falses)):.1f}%)",
        "fallbacks": fallbacks,
        "invalid_ids": inv_ids,
        "avg_latency_s": round(sum(lats) / len(lats), 2) if lats else 0.0,
    }


def main() -> int:
    parser = argparse.ArgumentParser(description="Run 14-case 2026 v3 benchmark & ablation matrix")
    parser.add_argument("--skip-ollama", action="store_true")
    parser.add_argument("--model", default=OLLAMA_MODEL)
    args = parser.parse_args()

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    cases = list(manifest["cases"])
    checkpoints = list(manifest["checkpoints"])
    ollama_cps = set(manifest["ollama_checkpoints"])

    caches_gdelt = {
        c["case_id"]: json.loads((CACHE_DIR / f"{c['case_id']}.json").read_text(encoding="utf-8"))
        for c in cases
    }
    caches_v3 = {
        c["case_id"]: json.loads(
            (CACHE_V3_DIR / f"{c['case_id']}.json").read_text(encoding="utf-8")
        )
        for c in cases
    }

    ablation_table: list[dict[str, Any]] = []
    # Reference v2 rows
    if V2_REPORT_PATH.exists():
        v2_doc = json.loads(V2_REPORT_PATH.read_text(encoding="utf-8"))
        for entry in v2_doc.get("before_vs_after") or []:
            if "v2" in str(entry.get("label", "")):
                ablation_table.append(
                    {
                        "stage": f"{entry['label']} ({entry['mode']})",
                        "samples": entry["sample_count"],
                        "brier": entry["brier_materialize"],
                        "log_loss": entry["log_loss_materialize"],
                        "recall_040": "—",
                        "recall_060": "—",
                        "fpr_040": entry["fpr_040"],
                        "fpr_060": entry["fpr_060"],
                        "fallbacks": entry["fallbacks"],
                        "invalid_ids": entry["invalid_ids"],
                        "avg_latency_s": entry["avg_latency_s"],
                    }
                )

    full_det_strict: list[dict[str, Any]] = []
    full_det_narr: list[dict[str, Any]] = []
    for stage_name, feats in _ABLATION_STAGES:
        rows_strict: list[dict[str, Any]] = []
        rows_narr: list[dict[str, Any]] = []
        for idx, c in enumerate(cases, start=1):
            t0 = _parse_utc(c["t0_utc"])
            for cp in checkpoints:
                tc = t0 + timedelta(hours=int(cp["offset_hours"]))
                for narr_only, dest in ((False, rows_strict), (True, rows_narr)):
                    pkt, vids = build_v3_context(
                        c,
                        caches_gdelt[c["case_id"]],
                        caches_v3[c["case_id"]],
                        tc,
                        opaque_id=f"c{idx:02d}",
                        features=feats,
                        narrative_only=narr_only,
                    )
                    vm = _det_score_v3(pkt, vids)
                    dest.append(
                        {
                            "case_id": c["case_id"],
                            "name": c["name"],
                            "label": int(c["label"]),
                            "checkpoint": cp["label"],
                            "offset_hours": int(cp["offset_hours"]),
                            "p_materialize": vm.p_materialize,
                            "p_noise_or_spin": vm.p_noise_or_spin,
                            "signal_vs_noise": vm.signal_vs_noise,
                            "active_domains": list(pkt["active_physical_families"]),
                            "motifs": [m["motif"] for m in pkt["sequence_motifs"]],
                            "echo_flag": bool(pkt["anti_echo_metrics"].get("echo_flag")),
                            "mode": "deterministic_fallback",
                            "invalid_ids": 0,
                            "latency_s": 0.0,
                        }
                    )
        ablation_table.append({"stage": f"{stage_name} (strict)", **_summarize_rows(rows_strict)})
        if stage_name == "full_v3_motifs":
            full_det_strict = rows_strict
            full_det_narr = rows_narr
            ablation_table.append(
                {"stage": f"{stage_name} (narr_only)", **_summarize_rows(rows_narr)}
            )

    ollama_strict: list[dict[str, Any]] = []
    ollama_narr: list[dict[str, Any]] = []
    if not args.skip_ollama:
        full_feats = _ABLATION_STAGES[-1][1]
        for idx, c in enumerate(cases, start=1):
            t0 = _parse_utc(c["t0_utc"])
            for cp in checkpoints:
                if cp["label"] not in ollama_cps:
                    continue
                tc = t0 + timedelta(hours=int(cp["offset_hours"]))
                pkt_s, vids_s = build_v3_context(
                    c,
                    caches_gdelt[c["case_id"]],
                    caches_v3[c["case_id"]],
                    tc,
                    opaque_id=f"c{idx:02d}",
                    features=full_feats,
                    narrative_only=False,
                )
                vm_s, mode_s, lat_s, inv_s = _call_ollama_v3(pkt_s, vids_s, model=args.model)
                ollama_strict.append(
                    {
                        "case_id": c["case_id"],
                        "name": c["name"],
                        "label": int(c["label"]),
                        "checkpoint": cp["label"],
                        "offset_hours": int(cp["offset_hours"]),
                        "p_materialize": vm_s.p_materialize,
                        "signal_vs_noise": vm_s.signal_vs_noise,
                        "active_domains": list(pkt_s["active_physical_families"]),
                        "motifs": [m["motif"] for m in pkt_s["sequence_motifs"]],
                        "mode": mode_s,
                        "invalid_ids": inv_s,
                        "latency_s": round(lat_s, 2),
                    }
                )
                # Run narrative_only reuse if already zero physical domains, else dedicated call
                if not pkt_s["active_physical_families"]:
                    ollama_narr.append(dict(ollama_strict[-1]))
                else:
                    pkt_n, vids_n = build_v3_context(
                        c,
                        caches_gdelt[c["case_id"]],
                        caches_v3[c["case_id"]],
                        tc,
                        opaque_id=f"c{idx:02d}",
                        features=full_feats,
                        narrative_only=True,
                    )
                    vm_n, mode_n, lat_n, inv_n = _call_ollama_v3(pkt_n, vids_n, model=args.model)
                    ollama_narr.append(
                        {
                            "case_id": c["case_id"],
                            "name": c["name"],
                            "label": int(c["label"]),
                            "checkpoint": cp["label"],
                            "offset_hours": int(cp["offset_hours"]),
                            "p_materialize": vm_n.p_materialize,
                            "signal_vs_noise": vm_n.signal_vs_noise,
                            "active_domains": [],
                            "motifs": [m["motif"] for m in pkt_n["sequence_motifs"]],
                            "mode": mode_n,
                            "invalid_ids": inv_n,
                            "latency_s": round(lat_n, 2),
                        }
                    )
        ablation_table.append(
            {"stage": f"full_v3 `{args.model}` (strict)", **_summarize_rows(ollama_strict)}
        )
        ablation_table.append(
            {"stage": f"full_v3 `{args.model}` (narr_only)", **_summarize_rows(ollama_narr)}
        )

    # Per-case summary using full v3 strict deterministic (and Ollama if run)
    src_rows = ollama_strict if ollama_strict else full_det_strict
    per_case: list[dict[str, Any]] = []
    for c in cases:
        cid = c["case_id"]
        rs = [r for r in src_rows if r["case_id"] == cid]
        peak = max(rs, key=lambda x: float(x["p_materialize"]))
        leads = [
            -int(x["offset_hours"]) for x in rs if float(x["p_materialize"]) >= 0.40
        ]
        per_case.append(
            {
                "case_id": cid,
                "name": c["name"],
                "label": int(c["label"]),
                "peak_p": peak["p_materialize"],
                "verdict_tag": peak["signal_vs_noise"],
                "earliest_lead_h": max(leads) if leads else None,
                "active_domains": sorted({d for x in rs for d in x["active_domains"]}),
                "motifs": sorted({m for x in rs for m in x["motifs"]}),
            }
        )

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "model": args.model,
        "ablation_matrix": ablation_table,
        "per_case_summary": per_case,
        "det_strict_rows": full_det_strict,
        "det_narr_rows": full_det_narr,
        "ollama_strict_rows": ollama_strict,
        "ollama_narr_rows": ollama_narr,
    }
    OUT_JSON.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")

    md = [
        "# Neton 14-Case 2026 Historical Benchmark v3 (Stepwise Ablation)",
        "",
        f"- Generated UTC: `{report['generated_at']}`",
        f"- Model: `{args.model}` (`think=false`, `num_ctx=4096`, `keep_alive=0`)",
        "",
        "## Stepwise Ablation Matrix",
        "",
        "| Stage | Samples | Brier | LogLoss | Recall >=0.40 | Recall >=0.60 "
        "| FPR >=0.40 | FPR >=0.60 | Fallbacks | Inv IDs | Latency |",
        "|---|---:|---:|---:|---|---|---|---|---:|---:|---:|",
    ]
    for r in ablation_table:
        md.append(
            f"| `{r['stage']}` | {r['samples']} | `{r['brier']}` | `{r['log_loss']}` | "
            f"{r['recall_040']} | {r['recall_060']} | {r['fpr_040']} | {r['fpr_060']} | "
            f"{r['fallbacks']} | {r['invalid_ids']} | {r['avg_latency_s']}s |"
        )
    md += [
        "",
        "## Per-Case Summary (Full v3 Strict)",
        "",
        "| Case | Label | Peak `p` | Tag | Lead (h) | Domains | Motifs |",
        "|---|---:|---:|---|---:|---|---|",
    ]
    for pc in per_case:
        md.append(
            f"| `{pc['case_id']}` | {pc['label']} | `{pc['peak_p']}` | `{pc['verdict_tag']}` | "
            f"{pc['earliest_lead_h'] if pc['earliest_lead_h'] is not None else '—'} | "
            f"{','.join(pc['active_domains']) or '—'} | {','.join(pc['motifs']) or '—'} |"
        )
    OUT_MD.write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
