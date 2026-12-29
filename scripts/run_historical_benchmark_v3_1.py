#!/usr/bin/env python3
"""Neton v3.1 Precision Benchmark: Critical-ASN BGP, Median/MAD, ROC-AUC, BSS & Bounded Delta.

Compares on the exact same 14 historical 2026 cases (7 confirmed strikes vs. 7 postponed):
  - `v3 0f2ef5e` baseline (country BGP, mean/std, raw LLM outputs reused from v3 report)
  - `country_mean_std` (v3.1 tightened STAND_DOWN_CHAIN & anchor protection)
  - `country_median_mad` (robust Median/MAD Modified Z-score)
  - `critical_asn_mean_std` (anti-maintenance >= 2 ASNs)
  - `critical_asn_median_mad` (anti-maintenance >= 2 ASNs + Median/MAD)
  - `hybrid_country_plus_asn_mad` (country + critical-ASN inside single EW_NET vote)
  - `raw_llm` vs `bounded_delta` (`det_anchor ± 0.12`, strict `<= 0.35` on 0 domains)

Saves `data/backtests/historical_2026_v3_1_report.{json,md}`.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.backtest_verdicts import compute_brier, compute_log_loss  # noqa: E402
from pipeline.signals.aggregator import aggregate_signals  # noqa: E402
from pipeline.signals.connectors.context import (  # noqa: E402
    build_gdelt_context_readings,
    compute_gdelt_anti_echo_metrics,
    compute_wikimedia_burst_metrics,
    extract_counter_indicators,
)
from pipeline.signals.connectors.ew_net import (  # noqa: E402
    score_bgp_microstructure,
    score_critical_asns,
)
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
    VerdictModel,
    apply_verdict_guardrails,
    classify_data_coverage_tag,
    compute_dual_axis_scores,
)

MANIFEST_PATH = ROOT / "data" / "backtests" / "historical_2026_cases.json"
CACHE_GDELT = ROOT / "data" / "backtests" / "historical_2026" / "cache"
CACHE_V3 = ROOT / "data" / "backtests" / "historical_2026" / "cache_v3"
CACHE_V31 = ROOT / "data" / "backtests" / "historical_2026" / "cache_v3_1"
V3_REPORT_PATH = ROOT / "data" / "backtests" / "historical_2026_v3_report.json"
OUT_JSON = ROOT / "data" / "backtests" / "historical_2026_v3_1_report.json"
OUT_MD = ROOT / "data" / "backtests" / "historical_2026_v3_1_report.md"


def _parse_utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def compute_roc_auc(scores: list[float], labels: list[int]) -> float | None:
    """Exact Mann-Whitney U ROC-AUC with 0.5 tie credit."""
    pos = [s for s, y in zip(scores, labels, strict=False) if y == 1]
    neg = [s for s, y in zip(scores, labels, strict=False) if y == 0]
    if not pos or not neg:
        return None
    wins = 0.0
    for sp in pos:
        for sn in neg:
            if sp > sn:
                wins += 1.0
            elif sp == sn:
                wins += 0.5
    return round(wins / (len(pos) * len(neg)), 4)


def compute_bss(brier: float | None, ref_brier: float) -> float | None:
    """Brier Skill Score: `1 - brier / ref_brier` (0 = no skill, >0 = better than ref)."""
    if brier is None or ref_brier <= 0.0:
        return None
    return round(1.0 - (brier / ref_brier), 4)


def clamp_bounded_delta(
    llm_p: float,
    det_anchor: float,
    *,
    active_physical_domains: int,
    max_delta: float = 0.12,
    has_phys_stand_down: bool = False,
) -> float:
    """Clamp LLM adjustment strictly to `det_anchor ± max_delta` honoring hard guardrails."""
    lo = det_anchor - max_delta
    hi = det_anchor + max_delta
    p = max(lo, min(hi, float(llm_p)))
    if active_physical_domains == 0:
        p = min(p, 0.35)
    elif active_physical_domains == 1 and not has_phys_stand_down:
        p = max(0.40, min(0.55, p))
    return round(max(0.05, min(0.95, p)), 3)


def _eval_arm(
    cases: list[dict[str, Any]],
    checkpoints: list[dict[str, Any]],
    caches_gdelt: dict[str, dict[str, Any]],
    caches_v3: dict[str, dict[str, Any]],
    caches_v31: dict[str, dict[str, Any]],
    *,
    bgp_mode: str,  # "country" | "critical_asn" | "hybrid"
    use_mad: bool,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for c in cases:
        cid = str(c["case_id"])
        t0 = _parse_utc(c["t0_utc"])
        cg = caches_gdelt[cid]
        cv = caches_v3[cid]
        c31 = caches_v31[cid]
        ccs = [str(x).upper() for x in c.get("country_codes") or []]
        cc = ccs[0] if ccs else "IR"
        asn_series = {int(k): list(v) for k, v in (c31.get("asn_series") or {}).items()}
        missing_feeds = list(cv.get("missing_historical_feeds") or [])

        for cp in checkpoints:
            tc = t0 + timedelta(hours=int(cp["offset_hours"]))
            w_24 = tc - timedelta(hours=24)
            w_72 = tc - timedelta(hours=72)
            w_base = tc - timedelta(days=14)
            eligible = [
                ev
                for ev in (cg.get("events") or [])
                if _parse_utc(ev["published_at"]) <= tc
                and _parse_utc(ev["event_date"]) <= tc
                and _parse_utc(ev["published_at"]) >= w_base
            ]
            rec_24 = [e for e in eligible if _parse_utc(e["published_at"]) >= w_24]
            win_72 = [e for e in eligible if _parse_utc(e["published_at"]) >= w_72]
            prior = [e for e in eligible if _parse_utc(e["published_at"]) < w_24]

            base_days = (
                max(
                    1.0,
                    (w_24 - min(_parse_utc(e["published_at"]) for e in prior)).total_seconds()
                    / 86400.0,
                )
                if prior
                else 1.0
            )
            spike_ratio = round(
                sum(1 for e in rec_24 if e.get("quad_class") in (3, 4))
                / max(1.0, sum(1 for e in prior if e.get("quad_class") in (3, 4)) / base_days),
                2,
            )
            anti_echo = compute_gdelt_anti_echo_metrics(
                eligible, recent_24h=rec_24, baseline_prior=prior, country_codes=ccs,
                spike_ratio=spike_ratio,
            )
            wiki_m = compute_wikimedia_burst_metrics(
                list(cv.get("wikimedia_revisions") or []), t_c=tc
            )

            readings: list[SignalReading] = []
            bgp_info: dict[str, Any] = {}
            asn_info: dict[str, Any] = {}
            ew_triggered = False

            if bgp_mode in ("country", "hybrid"):
                bgp_info = score_bgp_microstructure(
                    list(cv.get("bgp_stats") or []), t_c=tc, use_median_mad=use_mad
                )
                if bgp_info.get("bgp_anomaly"):
                    ew_triggered = True
                    readings.append(
                        SignalReading(
                            connector_id="ripestat_bgp",
                            domain=DomainId.EW_NET,
                            sub_signal="bgp_microstructure",
                            cadence=Cadence.FAST_2_12H,
                            role=SignalRole.CORROBORATOR,
                            value=float(bgp_info.get("prefix_drop_pct") or 0.0),
                            baseline_days=14.0,
                            baseline_mode=BaselineMode.FLAT_14D,
                            anomaly_score=float(bgp_info["anomaly_score"]),
                            direction=Direction.ESCALATING,
                            status=ConnectorStatus.LIVE,
                            event_time=tc,
                            ingested_at=tc,
                            evidence_ids=[f"bgp:country:{cc}"],
                        )
                    )
            if bgp_mode in ("critical_asn", "hybrid"):
                asn_info = score_critical_asns(
                    asn_series, t_c=tc, use_median_mad=use_mad
                )
                if asn_info.get("coordinated"):
                    ew_triggered = True
                    readings.append(
                        SignalReading(
                            connector_id="ripestat_bgp",
                            domain=DomainId.EW_NET,
                            sub_signal="ASN_BGP_COORDINATED",
                            cadence=Cadence.FAST_2_12H,
                            role=SignalRole.PRIMARY_VOTE,
                            value=float(asn_info["deviating_count"]),
                            baseline_days=14.0,
                            baseline_mode=BaselineMode.FLAT_14D,
                            anomaly_score=float(asn_info["anomaly_score"]),
                            direction=Direction.ESCALATING,
                            status=ConnectorStatus.LIVE,
                            event_time=tc,
                            ingested_at=tc,
                            evidence_ids=[
                                f"bgp:asn:{d['asn']}" for d in asn_info["deviating_asns"][:3]
                            ],
                        )
                    )

            # Narrative buckets
            buckets: dict[str, dict[str, Any]] = {}
            for ev in win_72:
                ck = str(ev.get("cluster_key") or ev["id"])
                if ck not in buckets:
                    buckets[ck] = {
                        "id": str(ev["id"]),
                        "claim": str(ev.get("plain_label") or ""),
                        "root_code": str(ev.get("event_root_code") or ""),
                    }
            claims = list(buckets.values())[:8]
            threat_n = sum(1 for e in win_72 if str(e.get("event_root_code") or "") in ("13", "15"))
            action_n = sum(
                1 for e in win_72 if str(e.get("event_root_code") or "") in ("18", "19", "20")
            )
            deesc_n = sum(
                1
                for e in win_72
                if str(e.get("event_root_code") or "") in ("03", "04", "05", "06", "08")
            )
            counters, ratios = extract_counter_indicators(
                narrative_claims=claims,
                cameo_threat_count=threat_n,
                cameo_action_count=action_n,
                cameo_deesc_count=deesc_n,
                cameo_total_count=max(1, len(win_72)),
                anti_echo_metrics=anti_echo,
            )
            agg_pre = aggregate_signals(readings)
            active_fams = agg_pre.active_physical_domain_ids
            rhet, _ = compute_dual_axis_scores(
                spike_ratio=spike_ratio,
                threat_vs_action_ratio=ratios["cameo_threat_vs_action_ratio"],
                official_ratio=0.0,
                narrative_cluster_count=len(claims),
                active_physical_families=active_fams,
                counter_indicators=counters,
            )
            ctx_reads = build_gdelt_context_readings(
                narrative_claims=claims,
                counter_indicators=counters,
                rhetoric_score=rhet,
                t_v=tc,
                t_k=tc,
                anti_echo_metrics=anti_echo,
            )
            motifs = detect_sequence_motifs(
                [*readings, *ctx_reads],
                t_v=tc,
                t_k=tc,
                anti_echo_metrics=anti_echo,
            )
            has_sd_motif = any(m.get("polarity") == "STAND_DOWN" for m in motifs)

            # Deterministic anchor score with v3.1 physical protection
            if len(active_fams) >= 2:
                p_mat = 0.78
                svn = "CONFIRMED_PHYSICAL"
            elif len(active_fams) == 1:
                p_mat = 0.50
                svn = "MIXED"
            else:
                base = 0.24 if rhet >= 0.45 else 0.14
                if has_sd_motif:
                    base = max(0.06, base - 0.08)
                p_mat = base
                svn = "DEADLINE_NO_EXECUTION" if counters else "NARRATIVE_ONLY"

            raw_vm = VerdictModel(
                verdict="Assessment derived strictly from bitemporal domain evidence",
                category="MIL_ACTIVITY" if active_fams else "DEADLINE_NO_EXECUTION",
                signal_vs_noise=svn,  # type: ignore[arg-type]
                predicted_next="Await independent physical domain corroboration before escalation",
                p_materialize=round(p_mat, 3),
                p_noise_or_spin=round(max(0.10, 1.0 - p_mat), 3),
                evidence_ids=["ev:1"],
            )
            checked, _ = apply_verdict_guardrails(
                raw_vm,
                {
                    "physical_signals": (
                        [{"id": "ev:1", "domain": "EW_NET"}] if ew_triggered else []
                    ),
                    "active_physical_families": active_fams,
                    "counter_indicators": counters,
                },
                {"ev:1"},
            )
            cov_tag, rec_lbl = classify_data_coverage_tag(
                active_physical_domains=active_fams,
                missing_historical_feeds=missing_feeds,
                warmup_baseline=False,
                observable_core_domains=1,
            )
            display_tag = rec_lbl if rec_lbl else checked.signal_vs_noise
            rows.append(
                {
                    "case_id": cid,
                    "name": c["name"],
                    "label": int(c["label"]),
                    "checkpoint": cp["label"],
                    "offset_hours": int(cp["offset_hours"]),
                    "p_materialize": checked.p_materialize,
                    "signal_vs_noise": checked.signal_vs_noise,
                    "display_tag": display_tag,
                    "coverage_tag": cov_tag,
                    "active_domains": active_fams,
                    "motifs": [m["motif"] for m in motifs],
                    "bgp_info": bgp_info,
                    "asn_info": asn_info,
                    "anti_echo": anti_echo,
                    "wiki": wiki_m,
                }
            )
    return rows


def _summarize(label: str, rows: list[dict[str, Any]]) -> dict[str, Any]:
    pm = [float(r["p_materialize"]) for r in rows]
    ym = [int(r["label"]) for r in rows]
    by_case: dict[str, list[dict[str, Any]]] = {}
    for r in rows:
        by_case.setdefault(r["case_id"], []).append(r)

    case_peaks: list[tuple[int, float]] = []
    strikes_p: list[float] = []
    post_p: list[float] = []
    t6_s, t6_y, t0_s, t0_y = [], [], [], []
    sd_strike = 0
    sd_post = 0
    insuff_s = 0
    insuff_p = 0
    dne_s = 0
    dne_p = 0

    for rs in by_case.values():
        y = int(rs[0]["label"])
        pk = max(float(x["p_materialize"]) for x in rs)
        case_peaks.append((y, pk))
        if y == 1:
            strikes_p.append(pk)
            if any("STAND_DOWN_CHAIN" in (x.get("motifs") or []) for x in rs):
                sd_strike += 1
            if all(x.get("display_tag") == "INSUFFICIENT_PHYSICAL_DATA" for x in rs):
                insuff_s += 1
            elif any(x.get("display_tag") == "DEADLINE_NO_EXECUTION" for x in rs):
                dne_s += 1
        else:
            post_p.append(pk)
            if any("STAND_DOWN_CHAIN" in (x.get("motifs") or []) for x in rs):
                sd_post += 1
            if all(x.get("display_tag") == "INSUFFICIENT_PHYSICAL_DATA" for x in rs):
                insuff_p += 1
            elif any(x.get("display_tag") == "DEADLINE_NO_EXECUTION" for x in rs):
                dne_p += 1
        for x in rs:
            if x.get("checkpoint") == "T-6h":
                t6_s.append(float(x["p_materialize"]))
                t6_y.append(y)
            elif x.get("checkpoint") == "T0":
                t0_s.append(float(x["p_materialize"]))
                t0_y.append(y)

    bm = compute_brier(pm, ym)
    ll = compute_log_loss(pm, ym)
    auc_peak = compute_roc_auc([p for _y, p in case_peaks], [y for y, _p in case_peaks])
    auc_t6 = compute_roc_auc(t6_s, t6_y)
    auc_t0 = compute_roc_auc(t0_s, t0_y)
    mean_d = round((sum(strikes_p) / len(strikes_p)) - (sum(post_p) / len(post_p)), 4)
    med_s = sorted(strikes_p)[len(strikes_p) // 2]
    med_p = sorted(post_p)[len(post_p) // 2]
    rec040 = sum(1 for p in strikes_p if p >= 0.40)
    fpr040 = sum(1 for p in post_p if p >= 0.40)
    fpr060 = sum(1 for p in post_p if p >= 0.60)
    return {
        "arm": label,
        "samples": len(rows),
        "brier": round(bm, 4) if bm is not None else None,
        "bss_050": compute_bss(bm, 0.2500),
        "bss_035": compute_bss(bm, 0.2725),
        "log_loss": round(ll, 4) if ll is not None else None,
        "auc_peak": auc_peak,
        "auc_t6h": auc_t6,
        "auc_t0": auc_t0,
        "mean_delta": mean_d,
        "median_delta": round(med_s - med_p, 4),
        "recall_040": f"{rec040}/{len(strikes_p)}",
        "fpr_040": f"{fpr040}/{len(post_p)}",
        "fpr_060": f"{fpr060}/{len(post_p)}",
        "sd_chain": f"{sd_strike}/7s|{sd_post}/7p",
        "insuff_tag": f"{insuff_s}s|{insuff_p}p",
        "dne_tag": f"{dne_s}s|{dne_p}p",
    }


def main() -> int:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    cases = list(manifest["cases"])
    checkpoints = list(manifest["checkpoints"])
    caches_gdelt = {
        c["case_id"]: json.loads((CACHE_GDELT / f"{c['case_id']}.json").read_text())
        for c in cases
    }
    caches_v3 = {
        c["case_id"]: json.loads((CACHE_V3 / f"{c['case_id']}.json").read_text()) for c in cases
    }
    caches_v31 = {
        c["case_id"]: json.loads((CACHE_V31 / f"{c['case_id']}.json").read_text()) for c in cases
    }

    arms: dict[str, list[dict[str, Any]]] = {
        "country_mean_std (v3.1)": _eval_arm(
            cases, checkpoints, caches_gdelt, caches_v3, caches_v31,
            bgp_mode="country", use_mad=False,
        ),
        "country_median_mad": _eval_arm(
            cases, checkpoints, caches_gdelt, caches_v3, caches_v31,
            bgp_mode="country", use_mad=True,
        ),
        "critical_asn_mean_std": _eval_arm(
            cases, checkpoints, caches_gdelt, caches_v3, caches_v31,
            bgp_mode="critical_asn", use_mad=False,
        ),
        "critical_asn_median_mad": _eval_arm(
            cases, checkpoints, caches_gdelt, caches_v3, caches_v31,
            bgp_mode="critical_asn", use_mad=True,
        ),
        "hybrid_country_asn_mad": _eval_arm(
            cases, checkpoints, caches_gdelt, caches_v3, caches_v31,
            bgp_mode="hybrid", use_mad=True,
        ),
    }

    matrix: list[dict[str, Any]] = []
    # Include exact 0f2ef5e baseline reference (both det & raw qwen3.5)
    v3_doc = json.loads(V3_REPORT_PATH.read_text())
    v3_det = v3_doc["det_strict_rows"]
    for r in v3_det:
        r.setdefault("display_tag", r.get("signal_vs_noise"))
    matrix.append(_summarize("v3_0f2ef5e_det (ref)", v3_det))
    v3_llm = v3_doc["ollama_strict_rows"]
    for r in v3_llm:
        r.setdefault("display_tag", r.get("signal_vs_noise"))
    matrix.append(_summarize("v3_0f2ef5e_qwen_raw (ref)", v3_llm))

    for name, rs in arms.items():
        matrix.append(_summarize(name, rs))

    # Bounded-delta test on exact same 56 qwen3.5 strict outputs from 0f2ef5e
    det_anchor_map = {
        (r["case_id"], r["checkpoint"]): r for r in arms["hybrid_country_asn_mad"]
    }
    bounded_rows: list[dict[str, Any]] = []
    for r in v3_llm:
        anch = det_anchor_map.get((r["case_id"], r["checkpoint"]))
        if anch is None:
            continue
        p_new = clamp_bounded_delta(
            float(r["p_materialize"]),
            float(anch["p_materialize"]),
            active_physical_domains=len(anch["active_domains"]),
        )
        bounded_rows.append(
            {
                **r,
                "p_materialize": p_new,
                "active_domains": anch["active_domains"],
                "motifs": anch["motifs"],
                "display_tag": anch["display_tag"],
            }
        )
    matrix.append(_summarize("qwen_bounded_delta (±0.12)", bounded_rows))

    # Forensic table for strike_03, strike_04, strike_07, false_03
    forensic_ids = [
        "strike_03_iran_july17",
        "strike_04_iran_tunb_july15",
        "strike_07_venezuela_caracas",
        "false_03_mideast_truce_apr21",
    ]
    forensic: list[dict[str, Any]] = []
    for cid in forensic_ids:
        rs_c = [r for r in arms["country_mean_std (v3.1)"] if r["case_id"] == cid]
        rs_m = [r for r in arms["country_median_mad"] if r["case_id"] == cid]
        rs_a = [r for r in arms["critical_asn_median_mad"] if r["case_id"] == cid]
        pk_c = max(rs_c, key=lambda x: float(x["bgp_info"].get("anomaly_score") or 0.0))
        pk_m = max(rs_m, key=lambda x: float(x["bgp_info"].get("anomaly_score") or 0.0))
        pk_a = max(rs_a, key=lambda x: int(x["asn_info"].get("deviating_count") or 0))
        forensic.append(
            {
                "case_id": cid,
                "label": int(pk_c["label"]),
                "peak_offset_h": pk_c["offset_hours"],
                "country_prefix_drop_pct": pk_c["bgp_info"].get("prefix_drop_pct"),
                "country_asn_drop_pct": pk_c["bgp_info"].get("asn_drop_pct"),
                "country_churn_z_mean": pk_c["bgp_info"].get("churn_z_score"),
                "country_churn_z_mad": pk_m["bgp_info"].get("churn_z_score"),
                "asn_deviating_count": pk_a["asn_info"].get("deviating_count"),
                "asn_coordinated": pk_a["asn_info"].get("coordinated"),
                "gdelt_deesc_share_24h": pk_c["anti_echo"].get("deesc_share_24h"),
                "gdelt_cluster_ratio": pk_c["anti_echo"].get("unique_cluster_ratio"),
                "gdelt_local_action_delta": pk_c["anti_echo"].get("local_vs_global_action_delta"),
                "gdelt_kinetic_accel": pk_c["anti_echo"].get("kinetic_accel_ratio"),
                "wiki_rev_24h": pk_c["wiki"].get("recent_revisions_24h"),
                "sd_chain_v31": any("STAND_DOWN_CHAIN" in x["motifs"] for x in rs_c),
            }
        )

    # Per-case delta table (v3_0f2ef5e_qwen_raw vs bounded_delta)
    per_case: list[dict[str, Any]] = []
    for c in cases:
        cid = c["case_id"]
        old_rs = [r for r in v3_llm if r["case_id"] == cid]
        new_rs = [r for r in bounded_rows if r["case_id"] == cid]
        old_pk = max(float(x["p_materialize"]) for x in old_rs)
        new_pk = max(float(x["p_materialize"]) for x in new_rs)
        new_tag = max(new_rs, key=lambda x: float(x["p_materialize"]))["display_tag"]
        old_sd = any("STAND_DOWN_CHAIN" in (x.get("motifs") or []) for x in old_rs)
        new_sd = any("STAND_DOWN_CHAIN" in (x.get("motifs") or []) for x in new_rs)
        per_case.append(
            {
                "case_id": cid,
                "label": int(c["label"]),
                "old_peak_p": old_pk,
                "new_peak_p": new_pk,
                "delta": round(new_pk - old_pk, 3),
                "display_tag": new_tag,
                "old_sd": old_sd,
                "new_sd": new_sd,
            }
        )

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "matrix": matrix,
        "forensic": forensic,
        "per_case": per_case,
    }
    OUT_JSON.write_text(json.dumps(report, indent=2, default=str))

    md = [
        "# Neton v3.1 Precision Benchmark Report",
        "",
        f"- Generated UTC: `{report['generated_at']}`",
        "",
        "## Comparison Matrix (v3 `0f2ef5e` vs. v3.1 Arms)",
        "",
        "| Arm | Brier | BSS(0.5) | BSS(0.35) | LogLoss | AUC pk | AUC T-6h | AUC T0 | "
        "mean Δ | med Δ | Rec≥.4 | FPR≥.4 | FPR≥.6 | SD Chain | INSUFF | DNE |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|---|---|",
    ]
    for m in matrix:
        md.append(
            f"| `{m['arm']}` | `{m['brier']}` | `{m['bss_050']}` | `{m['bss_035']}` | "
            f"`{m['log_loss']}` | `{m['auc_peak']}` | `{m['auc_t6h']}` | `{m['auc_t0']}` | "
            f"`{m['mean_delta']}` | `{m['median_delta']}` | {m['recall_040']} | "
            f"{m['fpr_040']} | {m['fpr_060']} | {m['sd_chain']} | {m['insuff_tag']} | "
            f"{m['dne_tag']} |"
        )
    md += [
        "",
        "## Forensic Breakdown (Key `EW_NET` Cases)",
        "",
        "| Case | Lbl | Peak h | Pfx% | ASN% | ChurnZ(μ) | ChurnZ(MAD) | ASN dev | Coord | "
        "Deesc24h | ClustR | LocActΔ | KinAcc | Wiki24h | SD v3.1 |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---|",
    ]
    for f in forensic:
        md.append(
            f"| `{f['case_id']}` | {f['label']} | {f['peak_offset_h']} | "
            f"{f['country_prefix_drop_pct']} | {f['country_asn_drop_pct']} | "
            f"{f['country_churn_z_mean']} | {f['country_churn_z_mad']} | "
            f"{f['asn_deviating_count']} | {f['asn_coordinated']} | "
            f"{f['gdelt_deesc_share_24h']} | {f['gdelt_cluster_ratio']} | "
            f"{f['gdelt_local_action_delta']} | {f['gdelt_kinetic_accel']} | "
            f"{f['wiki_rev_24h']} | {f['sd_chain_v31']} |"
        )
    md += [
        "",
        "## Per-Case Delta — Arm: `qwen_bounded_delta (±0.12)` on `hybrid_country_asn_mad`",
        "",
        "| Case | Lbl | Old Peak `p` | New Peak `p` | Δ | Tag | Old SD | New SD |",
        "|---|---:|---:|---:|---:|---|---|---|",
    ]
    for pc in per_case:
        md.append(
            f"| `{pc['case_id']}` | {pc['label']} | `{pc['old_peak_p']}` | `{pc['new_peak_p']}` | "
            f"`{pc['delta']:+.3f}` | `{pc['display_tag']}` | {pc['old_sd']} | {pc['new_sd']} |"
        )
    # Also emit explicit per-case table for `country_mean_std (v3.1)` to prevent arm confusion
    md += [
        "",
        "## Per-Case Delta — Arm: `country_mean_std (v3.1)` vs. `v3_0f2ef5e_det (ref)`",
        "",
        "| Case | Lbl | Old Det Peak `p` | New `country_mean_std` Peak `p` | Δ | Tag | SD v3.1 |",
        "|---|---:|---:|---:|---:|---|---|",
    ]
    for c in cases:
        cid = c["case_id"]
        old_d = [r for r in v3_det if r["case_id"] == cid]
        new_c = [r for r in arms["country_mean_std (v3.1)"] if r["case_id"] == cid]
        old_pk = max(float(x["p_materialize"]) for x in old_d)
        new_pk = max(float(x["p_materialize"]) for x in new_c)
        new_tag = max(new_c, key=lambda x: float(x["p_materialize"]))["display_tag"]
        new_sd = any("STAND_DOWN_CHAIN" in (x.get("motifs") or []) for x in new_c)
        md.append(
            f"| `{cid}` | {int(c['label'])} | `{old_pk}` | `{new_pk}` | "
            f"`{new_pk - old_pk:+.3f}` | `{new_tag}` | {new_sd} |"
        )
    OUT_MD.write_text("\n".join(md) + "\n")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
