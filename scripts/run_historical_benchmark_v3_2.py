#!/usr/bin/env python3
"""Neton v3.2 Offline Calibration Closure Benchmark.

Fixes and audits artifacts from v3.1 (`45ea473`) across the exact same 14 historical
2026 cases (7 confirmed strikes vs. 7 postponed deadlines):
  1. Explicit arm-labeled audit of the v3.1 Section 3 Per-Case Delta discrepancy
     (`qwen_bounded_delta(hybrid_mad)` vs. `country_mean_std`).
  2. Full 14-case standalone Mann-Whitney ROC-AUC (0.5 tie credit), mean_delta,
     median_delta, and fragility flags for:
       Pfx%, ASN%, critical_asn_raw_score, Deesc24h, ClustR, LocActΔ, KinAcc, Wiki24h.
  3. Ablation testing proportional physical anchoring (replacing rigid floor=0.40)
     alongside minimum absolute Pfx% materiality gates (0.0%, 0.25%, 0.30%), keeping
     p_materialize <= 0.35 strictly enforced when voting_domains_active == 0.
  4. STAND_DOWN_CHAIN frequency re-evaluation across all 14 cases.

Saves `data/backtests/historical_2026_v3_2_report.{json,md}`.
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
from pipeline.signals.baseline import (  # noqa: E402
    clamp_score,
    compute_mean_std,
    compute_z_score,
    robust_modified_z,
)
from pipeline.signals.connectors.context import (  # noqa: E402
    build_gdelt_context_readings,
    compute_gdelt_anti_echo_metrics,
    compute_wikimedia_burst_metrics,
    extract_counter_indicators,
)
from pipeline.signals.connectors.ew_net import score_bgp_microstructure, score_critical_asns  # noqa: E402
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
    compute_proportional_physical_floor,
)

MANIFEST_PATH = ROOT / "data" / "backtests" / "historical_2026_cases.json"
CACHE_GDELT = ROOT / "data" / "backtests" / "historical_2026" / "cache"
CACHE_V3 = ROOT / "data" / "backtests" / "historical_2026" / "cache_v3"
CACHE_V31 = ROOT / "data" / "backtests" / "historical_2026" / "cache_v3_1"
V3_REPORT_PATH = ROOT / "data" / "backtests" / "historical_2026_v3_report.json"
OUT_JSON = ROOT / "data" / "backtests" / "historical_2026_v3_2_report.json"
OUT_MD = ROOT / "data" / "backtests" / "historical_2026_v3_2_report.md"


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
    if brier is None or ref_brier <= 0.0:
        return None
    return round(1.0 - (brier / ref_brier), 4)


def _median(vals: list[float]) -> float:
    if not vals:
        return 0.0
    s = sorted(vals)
    mid = len(s) // 2
    return s[mid] if len(s) % 2 == 1 else 0.5 * (s[mid - 1] + s[mid])


def compute_feature_stats(values: list[float], labels: list[int]) -> dict[str, Any]:
    """Compute ROC-AUC (0.5 tie credit), mean_delta, median_delta, and fragility flag on n=14."""
    pos = [float(v) for v, y in zip(values, labels, strict=False) if y == 1]
    neg = [float(v) for v, y in zip(values, labels, strict=False) if y == 0]
    auc = compute_roc_auc([float(v) for v in values], labels)
    pos_mean = sum(pos) / len(pos) if pos else 0.0
    neg_mean = sum(neg) / len(neg) if neg else 0.0
    pos_med = _median(pos)
    neg_med = _median(neg)
    uniq_vals = len({round(float(v), 4) for v in values})
    nz_count = sum(1 for v in values if abs(float(v)) > 1e-9)
    flags: list[str] = []
    if auc is not None and 0.42 <= auc <= 0.58:
        flags.append("NEAR_CHANCE")
    if auc is not None and auc < 0.42:
        flags.append("INVERTED_DIRECTION")
    if nz_count <= 4:
        flags.append("SPARSE_NONZERO")
    if uniq_vals <= 3:
        flags.append("LOW_VARIANCE")
    if not flags:
        flags.append("FRAGILE_N14" if (auc is not None and auc < 0.72) else "SIGNAL_CANDIDATE_N14")
    return {
        "roc_auc": auc,
        "pos_mean": round(pos_mean, 4),
        "neg_mean": round(neg_mean, 4),
        "mean_delta": round(pos_mean - neg_mean, 4),
        "pos_median": round(pos_med, 4),
        "neg_median": round(neg_med, 4),
        "median_delta": round(pos_med - neg_med, 4),
        "nonzero_cases": nz_count,
        "flag": ",".join(flags),
    }


def compute_critical_asn_continuous_score(
    asn_series_map: dict[int, list[dict[str, Any]]],
    *,
    t_c: datetime,
    recent_hours: int = 24,
    baseline_days: int = 14,
    use_median_mad: bool = True,
) -> float:
    """Raw un-thresholded continuous max drop score across tracked critical ASNs."""
    tc = t_c.astimezone(UTC)
    rec_start = tc - timedelta(hours=recent_hours)
    base_start = tc - timedelta(days=baseline_days)
    best = 0.0
    for _asn, series in sorted(asn_series_map.items()):
        rec_vals: list[float] = []
        base_vals: list[float] = []
        for row in series:
            ts_raw = row.get("ts")
            if not ts_raw:
                continue
            try:
                dt_u = _parse_utc(str(ts_raw))
            except ValueError:
                continue
            if dt_u > tc or dt_u < base_start:
                continue
            val = float(row.get("active_prefixes") or 0.0)
            if dt_u >= rec_start:
                rec_vals.append(val)
            else:
                base_vals.append(val)
        if not rec_vals or len(base_vals) < 3:
            continue
        r_min = min(rec_vals)
        if use_median_mad:
            mod_z, med, _mad = robust_modified_z(r_min, base_vals, min_scale=1.0)
            drop_pct = max(0.0, (med - r_min) / max(1.0, med)) * 100.0
            sc = clamp_score(max(abs(min(0.0, mod_z)) / 6.0, drop_pct / 12.0))
        else:
            mean, std = compute_mean_std(base_vals, min_std=1.0)
            z = compute_z_score(r_min, mean, std, min_std=1.0)
            drop_pct = max(0.0, (mean - r_min) / max(1.0, mean)) * 100.0
            sc = clamp_score(max(abs(min(0.0, z)) / 6.0, drop_pct / 12.0))
        if sc > best:
            best = sc
    return round(best, 4)


def clamp_bounded_delta_v32(
    llm_p: float,
    det_anchor: float,
    *,
    active_physical_domains: int,
    domain_score: float = 0.0,
    max_delta: float = 0.12,
    has_phys_stand_down: bool = False,
    proportional_anchor: bool = False,
) -> float:
    """Bounded delta clamp supporting either rigid v3.1 floor=0.40 or proportional anchor."""
    lo = det_anchor - max_delta
    hi = det_anchor + max_delta
    p = max(lo, min(hi, float(llm_p)))
    if active_physical_domains == 0:
        p = min(p, 0.35)
    elif active_physical_domains == 1 and not has_phys_stand_down:
        floor = (
            compute_proportional_physical_floor(domain_score)
            if proportional_anchor
            else 0.40
        )
        p = max(floor, min(0.55, p))
    return round(max(0.05, min(0.95, p)), 3)


def _eval_arm(
    cases: list[dict[str, Any]],
    checkpoints: list[dict[str, Any]],
    caches_gdelt: dict[str, dict[str, Any]],
    caches_v3: dict[str, dict[str, Any]],
    caches_v31: dict[str, dict[str, Any]],
    *,
    bgp_mode: str,
    use_mad: bool,
    proportional_anchor: bool,
    min_prefix_drop_pct: float = 0.0,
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
                eligible,
                recent_24h=rec_24,
                baseline_prior=prior,
                country_codes=ccs,
                spike_ratio=spike_ratio,
            )
            wiki_m = compute_wikimedia_burst_metrics(
                list(cv.get("wikimedia_revisions") or []), t_c=tc
            )

            readings: list[SignalReading] = []
            bgp_info: dict[str, Any] = {}
            asn_info: dict[str, Any] = {}
            ew_triggered = False
            dom_score = 0.0

            if bgp_mode in ("country", "hybrid"):
                bgp_info = score_bgp_microstructure(
                    list(cv.get("bgp_stats") or []),
                    t_c=tc,
                    use_median_mad=use_mad,
                    min_prefix_drop_pct=min_prefix_drop_pct,
                )
                if bgp_info.get("bgp_anomaly"):
                    ew_triggered = True
                    dom_score = max(dom_score, float(bgp_info["anomaly_score"]))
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
                asn_info = score_critical_asns(asn_series, t_c=tc, use_median_mad=use_mad)
                if asn_info.get("coordinated"):
                    ew_triggered = True
                    dom_score = max(dom_score, float(asn_info["anomaly_score"]))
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
            asn_raw_cont = compute_critical_asn_continuous_score(
                asn_series, t_c=tc, use_median_mad=use_mad
            )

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
                [*readings, *ctx_reads], t_v=tc, t_k=tc, anti_echo_metrics=anti_echo
            )

            # Proportional single-domain deterministic anchor vs legacy flat 0.50
            if len(active_fams) >= 2:
                p_mat = 0.78
                svn = "CONFIRMED_PHYSICAL"
            elif len(active_fams) == 1:
                p_mat = round(0.32 + 0.22 * dom_score, 3) if proportional_anchor else 0.50
                svn = "MIXED"
            else:
                has_sd_motif = any(m.get("polarity") == "STAND_DOWN" for m in motifs)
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
                        [{"id": "ev:1", "domain": "EW_NET", "score": dom_score * 100.0}]
                        if ew_triggered
                        else []
                    ),
                    "active_physical_families": active_fams,
                    "counter_indicators": counters,
                    "max_active_domain_score": dom_score,
                },
                {"ev:1"},
                proportional_anchor=proportional_anchor,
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
                    "domain_score": round(dom_score, 4),
                    "asn_raw_cont": asn_raw_cont,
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
    pinned_040 = 0
    for rs in by_case.values():
        y = int(rs[0]["label"])
        pk = max(float(x["p_materialize"]) for x in rs)
        case_peaks.append((y, pk))
        if abs(pk - 0.40) < 1e-6:
            pinned_040 += 1
        if y == 1:
            strikes_p.append(pk)
            if any("STAND_DOWN_CHAIN" in (x.get("motifs") or []) for x in rs):
                sd_strike += 1
        else:
            post_p.append(pk)
            if any("STAND_DOWN_CHAIN" in (x.get("motifs") or []) for x in rs):
                sd_post += 1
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
    med_s = _median(strikes_p)
    med_p = _median(post_p)
    rec040 = sum(1 for p in strikes_p if p >= 0.40)
    fpr040 = sum(1 for p in post_p if p >= 0.40)
    return {
        "arm": label,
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
        "pinned_at_040": f"{pinned_040}/{len(by_case)}",
        "sd_chain": f"{sd_strike}/7s|{sd_post}/7p",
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

    v3_doc = json.loads(V3_REPORT_PATH.read_text())
    v3_det = v3_doc["det_strict_rows"]
    v3_llm = v3_doc["ollama_strict_rows"]

    arm_configs = [
        ("country_mean_std (v3.1 floor=0.40)", "country", False, False, 0.0),
        ("country_mean_std (prop_anchor)", "country", False, True, 0.0),
        ("country_mean_std (v3.1 + pfx>=0.25%)", "country", False, False, 0.25),
        ("country_mean_std (prop + pfx>=0.25%)", "country", False, True, 0.25),
        ("country_mean_std (prop + pfx>=0.30%)", "country", False, True, 0.30),
        ("country_median_mad (prop_anchor)", "country", True, True, 0.0),
        ("country_median_mad (prop + pfx>=0.25%)", "country", True, True, 0.25),
        ("hybrid_mad (v3.1 floor=0.40)", "hybrid", True, False, 0.0),
    ]
    arms: dict[str, list[dict[str, Any]]] = {}
    for label, mode, mad, prop, min_pfx in arm_configs:
        arms[label] = _eval_arm(
            cases,
            checkpoints,
            caches_gdelt,
            caches_v3,
            caches_v31,
            bgp_mode=mode,
            use_mad=mad,
            proportional_anchor=prop,
            min_prefix_drop_pct=min_pfx,
        )

    matrix: list[dict[str, Any]] = [
        _summarize("v3_0f2ef5e_det (ref)", v3_det),
        _summarize("v3_0f2ef5e_qwen_raw (ref)", v3_llm),
    ]
    for label, rs in arms.items():
        matrix.append(_summarize(label, rs))

    # Bounded-delta ablations on exact same 56 qwen3.5 strict outputs
    bounded_specs = [
        ("qwen_bd(hybrid_mad, floor=0.40) [v3.1_S3]", "hybrid_mad (v3.1 floor=0.40)", False),
        ("qwen_bd(country_mu, prop_anchor)", "country_mean_std (prop_anchor)", True),
        ("qwen_bd(country_mu, prop+pfx>=0.25%)", "country_mean_std (prop + pfx>=0.25%)", True),
        ("qwen_bd(country_mu, prop+pfx>=0.30%)", "country_mean_std (prop + pfx>=0.30%)", True),
    ]
    bounded_arms: dict[str, list[dict[str, Any]]] = {}
    for b_label, base_arm, prop in bounded_specs:
        anch_map = {(r["case_id"], r["checkpoint"]): r for r in arms[base_arm]}
        b_rows: list[dict[str, Any]] = []
        for r in v3_llm:
            anch = anch_map.get((r["case_id"], r["checkpoint"]))
            if anch is None:
                continue
            p_new = clamp_bounded_delta_v32(
                float(r["p_materialize"]),
                float(anch["p_materialize"]),
                active_physical_domains=len(anch["active_domains"]),
                domain_score=float(anch["domain_score"]),
                proportional_anchor=prop,
            )
            b_rows.append(
                {
                    **r,
                    "p_materialize": p_new,
                    "active_domains": anch["active_domains"],
                    "motifs": anch["motifs"],
                    "display_tag": anch["display_tag"],
                }
            )
        bounded_arms[b_label] = b_rows
        matrix.append(_summarize(b_label, b_rows))

    # Full 14-case peak-window feature dump (from un-gated country_mean_std arm)
    base_rows = arms["country_mean_std (v3.1 floor=0.40)"]
    feature_cases: list[dict[str, Any]] = []
    for c in cases:
        cid = c["case_id"]
        rs = [r for r in base_rows if r["case_id"] == cid]
        pk_bgp = max(rs, key=lambda x: float(x["bgp_info"].get("prefix_drop_pct") or 0.0))
        pk_asn = max(rs, key=lambda x: float(x["asn_raw_cont"] or 0.0))
        pk_deesc = max(rs, key=lambda x: float(x["anti_echo"].get("deesc_share_24h") or 0.0))
        pk_clust = max(
            rs, key=lambda x: float(x["anti_echo"].get("unique_cluster_ratio") or 0.0)
        )
        pk_loc = max(
            rs, key=lambda x: float(x["anti_echo"].get("local_vs_global_action_delta") or 0.0)
        )
        pk_kin = max(rs, key=lambda x: float(x["anti_echo"].get("kinetic_accel_ratio") or 0.0))
        pk_wiki = max(rs, key=lambda x: float(x["wiki"].get("recent_revisions_24h") or 0.0))
        feature_cases.append(
            {
                "case_id": cid,
                "label": int(c["label"]),
                "Pfx%": float(pk_bgp["bgp_info"].get("prefix_drop_pct") or 0.0),
                "ASN%": float(
                    max(
                        rs,
                        key=lambda x: float(x["bgp_info"].get("asn_drop_pct") or 0.0),
                    )["bgp_info"].get("asn_drop_pct")
                    or 0.0
                ),
                "critical_asn": float(pk_asn["asn_raw_cont"] or 0.0),
                "Deesc24h": float(pk_deesc["anti_echo"].get("deesc_share_24h") or 0.0),
                "ClustR": float(pk_clust["anti_echo"].get("unique_cluster_ratio") or 0.0),
                "LocActΔ": float(pk_loc["anti_echo"].get("local_vs_global_action_delta") or 0.0),
                "KinAcc": float(pk_kin["anti_echo"].get("kinetic_accel_ratio") or 0.0),
                "Wiki24h": float(pk_wiki["wiki"].get("recent_revisions_24h") or 0.0),
            }
        )

    feat_names = [
        "Pfx%",
        "ASN%",
        "critical_asn",
        "Deesc24h",
        "ClustR",
        "LocActΔ",
        "KinAcc",
        "Wiki24h",
    ]
    labels = [fc["label"] for fc in feature_cases]
    feature_auc_summary: list[dict[str, Any]] = []
    for fn in feat_names:
        stats = compute_feature_stats([float(fc[fn]) for fc in feature_cases], labels)
        feature_auc_summary.append({"feature": fn, **stats})

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "v3_1_section3_audit": (
            "v3.1 historical_2026_v3_1_report.md Section 3 printed "
            "`qwen_bounded_delta (±0.12)` anchored on `hybrid_country_asn_mad` "
            "(4/7 strikes, 6/7 postponed >= 0.40), NOT `country_mean_std (v3.1)` "
            "(6/7 strikes, 5/7 postponed >= 0.40)."
        ),
        "matrix": matrix,
        "feature_auc_summary": feature_auc_summary,
        "feature_cases": feature_cases,
    }
    OUT_JSON.write_text(json.dumps(report, indent=2, default=str))

    md = [
        "# Neton v3.2 Offline Calibration Closure Report",
        "",
        f"- Generated UTC: `{report['generated_at']}`",
        f"- **v3.1 Section 3 Audit:** {report['v3_1_section3_audit']}",
        "",
        "## 1. Standalone 14-Case Feature ROC-AUC Audit (Peak-Window Values)",
        "",
        "| Feature | ROC-AUC | Pos Mean | Neg Mean | mean_Δ | Pos Med | Neg Med "
        "| median_Δ | Nonzero | Flag |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---|",
    ]
    for fs in feature_auc_summary:
        md.append(
            f"| `{fs['feature']}` | `{fs['roc_auc']}` | `{fs['pos_mean']}` | `{fs['neg_mean']}` | "
            f"`{fs['mean_delta']:+.4f}` | `{fs['pos_median']}` | `{fs['neg_median']}` | "
            f"`{fs['median_delta']:+.4f}` | {fs['nonzero_cases']}/14 | `{fs['flag']}` |"
        )

    md += [
        "",
        "## 2. Full 14-Case Peak-Window Feature Matrix",
        "",
        "| Case | Lbl | Pfx% | ASN% | crit_asn | Deesc24h | ClustR | LocActΔ | KinAcc | Wiki24h |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|",
    ]
    for fc in feature_cases:
        md.append(
            f"| `{fc['case_id']}` | {fc['label']} | {fc['Pfx%']:.2f} | {fc['ASN%']:.2f} | "
            f"{fc['critical_asn']:.3f} | {fc['Deesc24h']:.3f} | {fc['ClustR']:.3f} | "
            f"{fc['LocActΔ']:.3f} | {fc['KinAcc']:.3f} | {fc['Wiki24h']:.0f} |"
        )

    md += [
        "",
        "## 3. Proportional Anchor & `Pfx%` Materiality Gate Ablation Matrix",
        "",
        "| Arm | Brier | BSS(0.5) | BSS(0.35) | LogLoss | AUC pk | AUC T-6h | AUC T0 "
        "| mean Δ | med Δ | Rec≥.4 | FPR≥.4 | Pin@.40 | SD Chain |",
        "|---|---:|---:|---:|---:|---:|---:|---:|---:|---:|---|---|---|---|",
    ]
    for m in matrix:
        md.append(
            f"| `{m['arm']}` | `{m['brier']}` | `{m['bss_050']}` | `{m['bss_035']}` | "
            f"`{m['log_loss']}` | `{m['auc_peak']}` | `{m['auc_t6h']}` | `{m['auc_t0']}` | "
            f"`{m['mean_delta']}` | `{m['median_delta']}` | {m['recall_040']} | "
            f"{m['fpr_040']} | {m['pinned_at_040']} | {m['sd_chain']} |"
        )

    md += [
        "",
        "## 4. Per-Case — `country_mean_std (prop+pfx>=0.25%)` vs "
        "`qwen_bd(country_mu, prop+pfx>=0.25%)`",
        "",
        "| Case | Lbl | Det Peak `p` | Qwen BD Peak `p` | SD (Det) | Active Domains |",
        "|---|---:|---:|---:|---|---|",
    ]
    det_sel = arms["country_mean_std (prop + pfx>=0.25%)"]
    qwen_sel = bounded_arms["qwen_bd(country_mu, prop+pfx>=0.25%)"]
    for c in cases:
        cid = c["case_id"]
        dr = [r for r in det_sel if r["case_id"] == cid]
        qr = [r for r in qwen_sel if r["case_id"] == cid]
        d_pk = max(float(x["p_materialize"]) for x in dr)
        q_pk = max(float(x["p_materialize"]) for x in qr)
        sd_d = any("STAND_DOWN_CHAIN" in (x.get("motifs") or []) for x in dr)
        doms = sorted({d for x in dr for d in x["active_domains"]})
        dom_str = ",".join(doms) or "NONE"
        md.append(
            f"| `{cid}` | {int(c['label'])} | `{d_pk}` | `{q_pk}` | {sd_d} | `{dom_str}` |"
        )

    OUT_MD.write_text("\n".join(md) + "\n")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
