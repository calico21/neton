"""Strict bitemporal point-in-time forecasting backtest for the Verdict Engine.

Guarantees zero lookahead leakage:
- Every cutoff `t_c` reconstructs its verdict context using ONLY rows with
  `event_time <= t_c` AND `ingested_at <= t_c`.
- Outcome resolution looks strictly forward into `(t_c, t_c + horizon_hours]`
  using records ingested after `t_c` (or valid physical events after `t_c`).
- Scores probability calibration (Brier Score, Log Loss), early lead-time bonus,
  and spin/noise rejection.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

from pipeline.verdict import (
    OLLAMA_MODEL,
    _haversine_km,
    build_verdict_context,
    call_ollama_verdict,
    deterministic_verdict_fallback,
)

DEFAULT_OUTPUT_JSON = Path("data/backtests/latest.json")
DEFAULT_OUTPUT_MD = Path("data/backtests/latest.md")
_EPS = 1e-6


def filter_live_records(records: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Strictly exclude `RETROSPECTIVE_WARMUP` records from live forward `t_k` scoring."""
    return [
        r
        for r in records
        if str(r.get("backfill_mode") or "LIVE").upper() != "RETROSPECTIVE_WARMUP"
    ]


def _clip_prob(p: float) -> float:
    return max(_EPS, min(1.0 - _EPS, float(p)))


def compute_brier(probs: list[float], outcomes: list[int]) -> float | None:
    if not probs or len(probs) != len(outcomes):
        return None
    return (
        sum((float(p) - float(y)) ** 2 for p, y in zip(probs, outcomes, strict=True))
        / len(probs)
    )


def compute_log_loss(probs: list[float], outcomes: list[int]) -> float | None:
    if not probs or len(probs) != len(outcomes):
        return None
    total = 0.0
    for p, y in zip(probs, outcomes, strict=True):
        pc = _clip_prob(p)
        total += -(float(y) * math.log(pc) + (1.0 - float(y)) * math.log(1.0 - pc))
    return total / len(probs)


def build_daily_cutoffs(anchor_utc: datetime, days_back: int = 5) -> list[tuple[str, datetime]]:
    """Build standard daily cutoffs: T-5d, T-4d, T-3d, T-2d, T-1d, T0."""
    anchor = anchor_utc.astimezone(UTC)
    return [
        (f"T-{d}d" if d > 0 else "T0", anchor - timedelta(days=d))
        for d in range(days_back, -1, -1)
    ]


def build_eval_cutoffs(
    conn: psycopg.Connection[Any],
    *,
    anchor_utc: datetime | None = None,
    days_back: int = 5,
    include_intraday: bool = True,
) -> tuple[list[tuple[str, datetime]], dict[str, str | None]]:
    """Build daily T-5d..T0 cutoffs plus honest intraday checkpoints when history < 3 days."""
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT
                (SELECT min(ingested_at) FROM fusion_alerts),
                (SELECT max(ingested_at) FROM fusion_alerts),
                (SELECT min(ingested_at) FROM events),
                (SELECT max(ingested_at) FROM events)
            """
        )
        row = cur.fetchone() or (None, None, None, None)
    min_al, max_al, min_ev, max_ev = row
    bounds = {
        "min_alert_ingested": min_al.isoformat() if min_al else None,
        "max_alert_ingested": max_al.isoformat() if max_al else None,
        "min_event_ingested": min_ev.isoformat() if min_ev else None,
        "max_event_ingested": max_ev.isoformat() if max_ev else None,
    }
    candidates = [dt for dt in (max_al, max_ev) if dt is not None]
    anchor = (anchor_utc or (max(candidates) if candidates else datetime.now(UTC))).astimezone(UTC)

    daily = build_daily_cutoffs(anchor, days_back=days_back)
    cutoffs: list[tuple[str, datetime]] = list(daily)

    if include_intraday and min_al is not None:
        span_hours = (anchor - min_al.astimezone(UTC)).total_seconds() / 3600.0
        # When live ingestion started within the last 72h, add real intraday checkpoints
        # so bitemporal transitions between T-1d and T0 are honestly measured.
        if span_hours < 72.0:
            intraday_offsets = [h for h in (20, 4, 3, 2, 1) if h < span_hours]
            extra: list[tuple[str, datetime]] = []
            for h in intraday_offsets:
                extra.append((f"T-{h}h", anchor - timedelta(hours=h)))
            # Insert chronologically before T0
            cutoffs = daily[:-1] + extra + [daily[-1]]

    return cutoffs, bounds


def select_evaluation_targets(
    conn: psycopg.Connection[Any],
    *,
    anchor_utc: datetime,
    max_targets: int = 8,
) -> list[dict[str, Any]]:
    """Select real, geo-anchored evaluation targets for backtesting.

    Note: The target roster defines *where* we score the model (including
    regions where an event has not yet happened at `t_c`), never *what* facts
    the model sees. The input packet at `t_c` still strictly filters
    `event_time <= t_c AND ingested_at <= t_c`.
    """
    anchor = anchor_utc.astimezone(UTC)
    targets: list[dict[str, Any]] = []
    seen: set[str] = set()

    with conn.cursor() as cur:
        # Top active/recent hotspots at anchor
        cur.execute(
            """
            SELECT hotspot_id, name, lat, lon, bbox, score
            FROM hotspots
            WHERE t_k = (SELECT max(t_k) FROM hotspots WHERE t_k <= %s)
              AND level IN (
                  'L2_ELEVATED', 'L3_HIGH', 'L4_UNCORROBORATED', 'L4_CONFIRMED', 'L1_WATCH'
              )
            ORDER BY score DESC
            LIMIT 6
            """,
            (anchor,),
        )
        for hid, name, lat, lon, bbox, score in cur.fetchall():
            if lat is None or lon is None:
                continue
            tid = str(hid)
            targets.append(
                {
                    "verdict_id": tid,
                    "hotspot_id": tid,
                    "name": str(name),
                    "lat": float(lat),
                    "lon": float(lon),
                    "bbox": list(bbox or []),
                    "radius_km": 380.0,
                    "score": float(score or 0.0),
                    "warmup_baseline": False,
                }
            )
            seen.add(tid)

        # Include real EASA CZIB advisory region (e.g. MUFH Havana)
        cur.execute(
            """
            SELECT DISTINCT ON (logical_key) logical_key, title, metadata
            FROM feed_items
            WHERE ingested_at <= %s AND logical_key LIKE 'easa:czib%%'
            ORDER BY logical_key, ingested_at DESC
            LIMIT 2
            """,
            (anchor,),
        )
        for lk, _title, meta_raw in cur.fetchall():
            meta = meta_raw if isinstance(meta_raw, dict) else {}
            fir = str(meta.get("fir") or "").upper()
            if fir == "MUFH" and f"feed:{lk}" not in seen:
                targets.append(
                    {
                        "verdict_id": f"feed:{lk}",
                        "hotspot_id": None,
                        "name": "Havana FIR (MUFH)",
                        "lat": 23.13,
                        "lon": -82.38,
                        "bbox": [-85.5, 19.5, -73.8, 24.5],
                        "radius_km": 420.0,
                        "score": 88.0,
                        "keywords": ["mufh", "czib", "cuba", "havana"],
                        "warmup_baseline": False,
                    }
                )
                seen.add(f"feed:{lk}")

        # Include one real critical OFAC vessel region
        cur.execute(
            """
            SELECT DISTINCT ON (alert_key) alert_key, title, lat, lon, score
            FROM fusion_alerts
            WHERE ingested_at <= %s
              AND suppressed_reason IS NULL
              AND alert_type = 'sanctioned_or_dark_vessel'
            ORDER BY alert_key, ingested_at DESC
            LIMIT 2
            """,
            (anchor,),
        )
        for al_key, title, lat, lon, score in cur.fetchall():
            if lat is None or lon is None:
                continue
            tid = f"alert:{al_key}"
            if tid not in seen:
                t_str = str(title)
                short_name = t_str.split(":", 1)[1].strip() if ":" in t_str else t_str
                targets.append(
                    {
                        "verdict_id": tid,
                        "hotspot_id": None,
                        "name": short_name[:48],
                        "lat": float(lat),
                        "lon": float(lon),
                        "bbox": [],
                        "radius_km": 240.0,
                        "score": float(score or 95.0),
                        "warmup_baseline": False,
                    }
                )
                seen.add(tid)

    # Deduplicate spatially very close targets (keep highest score)
    targets.sort(key=lambda x: float(x.get("score") or 0.0), reverse=True)
    deduped: list[dict[str, Any]] = []
    for t in targets:
        if any(
            _haversine_km(t["lat"], t["lon"], e["lat"], e["lon"]) < 180.0
            for e in deduped
        ):
            continue
        deduped.append(t)
        if len(deduped) >= max_targets:
            break
    return deduped


def _matches_target(
    lat: float | None, lon: float | None, target: dict[str, Any]
) -> bool:
    if lat is None or lon is None:
        return False
    bbox = target.get("bbox") or []
    if len(bbox) == 4 and bbox[1] <= lat <= bbox[3] and bbox[0] <= lon <= bbox[2]:
        return True
    return _haversine_km(float(target["lat"]), float(target["lon"]), lat, lon) <= float(
        target.get("radius_km") or 380.0
    )


def resolve_ground_truth(
    conn: psycopg.Connection[Any],
    *,
    target: dict[str, Any],
    t_c: datetime,
    horizon_hours: int = 72,
    ctx_at_tc: dict[str, Any],
) -> dict[str, Any]:
    """Label verified outcome over `(t_c, t_c + horizon_hours]` using later `t_k > t_c` records."""
    tc = t_c.astimezone(UTC)
    horizon_end = tc + timedelta(hours=horizon_hours)
    keywords = [str(k).lower() for k in (target.get("keywords") or []) if str(k).strip()]
    if not keywords:
        keywords = [
            tok.lower()
            for tok in str(target.get("name") or "").replace("(", " ").replace(")", " ").split()
            if len(tok) >= 4 and tok.lower() not in {"united", "states", "port", "strait", "active"}
        ][:4]

    phys_domains: set[str] = set()
    high_alerts = 0
    ofac_hits = 0
    czib_hits = 0
    ioda_hits = 0
    future_narrative_count = 0
    future_official_count = 0

    with conn.cursor() as cur:
        # 1. Later fusion_alerts with ingested_at in (t_c, horizon_end]
        cur.execute(
            """
            SELECT alert_type, severity, lat, lon
            FROM fusion_alerts
            WHERE ingested_at > %s
              AND ingested_at <= %s
              AND suppressed_reason IS NULL
            """,
            (tc, horizon_end),
        )
        for al_type, sev, alat, alon in cur.fetchall():
            if not _matches_target(
                float(alat) if alat is not None else None,
                float(alon) if alon is not None else None,
                target,
            ):
                continue
            if al_type == "sanctioned_or_dark_vessel":
                ofac_hits += 1
                phys_domains.add("AIS/OFAC")
            elif al_type in ("isr_awacs_loiter", "tanker_racetrack_orbit"):
                phys_domains.add("ADS-B/MIL")
            elif al_type == "ew_jamming_candidate":
                phys_domains.add("GPSJam/EW")
            elif al_type == "h3_convergence":
                phys_domains.add("CONVERGENCE")
            if str(sev) in ("high", "critical"):
                high_alerts += 1

        # 2. Later CZIB / IODA / BGP feed_items
        cur.execute(
            """
            SELECT logical_key, source_id, title, metadata
            FROM feed_items
            WHERE ingested_at > %s
              AND ingested_at <= %s
              AND (logical_key LIKE 'easa:czib%%' OR source_id IN ('ioda', 'bgp'))
            """,
            (tc, horizon_end),
        )
        for lk, src_id, title, meta_raw in cur.fetchall():
            hay = f"{lk} {title} {json.dumps(meta_raw or {})}".lower()
            matched = any(kw in hay for kw in keywords)
            if not matched and str(lk).startswith("easa:czib:") and "mufh" in hay:
                matched = _haversine_km(target["lat"], target["lon"], 23.13, -82.38) <= max(
                    float(target.get("radius_km") or 380.0), 700.0
                )
            if not matched:
                continue
            if str(lk).startswith("easa:czib:"):
                czib_hits += 1
                phys_domains.add("CZIB/NOTAM")
            elif src_id in ("ioda", "bgp"):
                ioda_hits += 1
                phys_domains.add("IODA/BGP")

        # 3. Later narrative/physical events ingested > t_c
        cur.execute(
            """
            SELECT source_id, lat, lon, payload
            FROM events
            WHERE ingested_at > %s
              AND ingested_at <= %s
              AND record_kind <> 'retract'
            LIMIT 2500
            """,
            (tc, horizon_end),
        )
        for src_id, elat, elon, payload_raw in cur.fetchall():
            if not _matches_target(
                float(elat) if elat is not None else None,
                float(elon) if elon is not None else None,
                target,
            ):
                continue
            if src_id == "gdelt_events":
                future_narrative_count += 1
                pl = payload_raw if isinstance(payload_raw, dict) else {}
                a_str = f"{pl.get('actor1_code', '')} {pl.get('actor2_code', '')}".upper()
                if any(tok in a_str for tok in ("GOV", "MIL", "MOD", "PRES", "MIN")):
                    future_official_count += 1
            elif src_id in ("firms", "sentinel2", "ioda", "bgp"):
                phys_domains.add(str(src_id).upper())

    # Check if narrative existed at t_c OR surged after t_c
    narr_at_tc = len(ctx_at_tc.get("narrative_claims") or [])
    total_narr = narr_at_tc + future_narrative_count

    materialized = int(
        czib_hits > 0
        or ofac_hits > 0
        or ioda_hits > 0
        or len(phys_domains) >= 2
        or high_alerts >= 3
    )
    noise_or_spin = int(
        materialized == 0
        and (
            (total_narr >= 2 and len(phys_domains) == 0)
            or (future_official_count >= 1 and len(phys_domains) == 0)
            or (narr_at_tc >= 1 and len(phys_domains) == 0 and future_narrative_count >= 1)
        )
    )

    reason_parts: list[str] = []
    if czib_hits:
        reason_parts.append(f"CZIB+{czib_hits}")
    if ofac_hits:
        reason_parts.append(f"OFAC+{ofac_hits}")
    if ioda_hits:
        reason_parts.append(f"IODA+{ioda_hits}")
    if len(phys_domains) >= 2:
        reason_parts.append(f"multi_domain({','.join(sorted(phys_domains))})")
    if high_alerts >= 3:
        reason_parts.append(f"high_alerts+{high_alerts}")
    if not reason_parts:
        if noise_or_spin:
            reason_parts.append(f"narrative_fizzle({total_narr} claims, 0 phys)")
        else:
            reason_parts.append("no_escalation")

    return {
        "materialized": materialized,
        "noise_or_spin": noise_or_spin,
        "future_physical_domains": sorted(phys_domains),
        "future_narrative_count": future_narrative_count,
        "outcome_reason": "; ".join(reason_parts),
    }


def classify_error(
    *,
    p_materialize: float,
    p_noise_or_spin: float,
    category: str,
    materialized: int,
    noise_or_spin: int,
    lead_hours: float,
) -> str:
    if noise_or_spin == 1 and p_materialize >= 0.55:
        return "FALLEN_FOR_SPIN"
    if materialized == 0 and p_materialize >= 0.60:
        return "FALSE_ALARM"
    if materialized == 1 and lead_hours > 0 and p_materialize < 0.45:
        return "MISSED_EARLY"
    if materialized == 1 and lead_hours > 0 and p_materialize >= 0.60:
        return "NARROW_HIT_EARLY"
    if noise_or_spin == 1 and (category == "LIKELY_SPIN_OR_FAKE" or p_noise_or_spin >= 0.65):
        return "CORRECT_SPIN_REJECT"
    if materialized == 1 and p_materialize >= 0.55:
        return "CORRECT_REACTIVE"
    if materialized == 0 and noise_or_spin == 0 and p_materialize < 0.45:
        return "CORRECT_QUIET"
    return "CALIBRATED"


def classify_outcome_status(
    *,
    anchor_utc: datetime,
    t_c: datetime,
    horizon_hours: int,
    materialized: int,
    is_pre_ingest: bool,
) -> str:
    """Return 'PENDING_HORIZON', 'PRE_INGESTION', or 'RESOLVED' without right-censor bias."""
    horizon_elapsed = (anchor_utc - t_c).total_seconds() >= horizon_hours * 3600.0
    if not horizon_elapsed and materialized == 0:
        return "PENDING_HORIZON"
    if is_pre_ingest:
        return "PRE_INGESTION"
    return "RESOLVED"


def run_bitemporal_backtest(
    conn: psycopg.Connection[Any],
    *,
    anchor_utc: datetime | None = None,
    days_back: int = 5,
    horizon_hours: int = 72,
    max_targets: int = 8,
    use_ollama: bool = False,
    include_intraday: bool = True,
    model: str = OLLAMA_MODEL,
) -> dict[str, Any]:
    """Execute strict point-in-time backtest across historical cutoffs."""
    cutoffs, bounds = build_eval_cutoffs(
        conn,
        anchor_utc=anchor_utc,
        days_back=days_back,
        include_intraday=include_intraday,
    )
    anchor = cutoffs[-1][1]
    targets = select_evaluation_targets(conn, anchor_utc=anchor, max_targets=max_targets)

    records: list[dict[str, Any]] = []
    for label, t_c in cutoffs:
        lead_hours = round(max(0.0, (anchor - t_c).total_seconds() / 3600.0), 1)
        for target in targets:
            ctx, valid_ids, input_hash = build_verdict_context(
                conn, target=target, t_v=t_c, t_k=t_c, lookback_hours=horizon_hours
            )
            if use_ollama and (ctx["physical_signals"] or ctx["narrative_claims"]):
                v_model, mode, flags = call_ollama_verdict(ctx, valid_ids, model=model)
            else:
                v_model, flags = deterministic_verdict_fallback(ctx, valid_ids)
                mode = "deterministic_fallback"

            truth = resolve_ground_truth(
                conn,
                target=target,
                t_c=t_c,
                horizon_hours=horizon_hours,
                ctx_at_tc=ctx,
            )
            min_al_iso = bounds.get("min_alert_ingested")
            min_al_dt = datetime.fromisoformat(min_al_iso) if min_al_iso else None
            is_pre_ingest = (
                min_al_dt is not None
                and t_c < min_al_dt
                and len(ctx["physical_signals"]) == 0
                and len(ctx["narrative_claims"]) == 0
            )
            outcome_status = classify_outcome_status(
                anchor_utc=anchor,
                t_c=t_c,
                horizon_hours=horizon_hours,
                materialized=int(truth["materialized"]),
                is_pre_ingest=is_pre_ingest,
            )
            if outcome_status == "PENDING_HORIZON":
                err_type = "PENDING_HORIZON"
            elif outcome_status == "PRE_INGESTION":
                err_type = (
                    "COLD_START_MISS" if truth["materialized"] == 1 else "PRE_INGESTION_QUIET"
                )
            else:
                err_type = classify_error(
                    p_materialize=v_model.p_materialize,
                    p_noise_or_spin=v_model.p_noise_or_spin,
                    category=v_model.category,
                    materialized=truth["materialized"],
                    noise_or_spin=truth["noise_or_spin"],
                    lead_hours=lead_hours,
                )
            records.append(
                {
                    "day": label,
                    "t_c": t_c.isoformat(),
                    "lead_hours": lead_hours,
                    "outcome_status": outcome_status,
                    "target_id": target["verdict_id"],
                    "target_name": target["name"],
                    "verdict": v_model.verdict,
                    "category": v_model.category,
                    "signal_vs_noise": v_model.signal_vs_noise,
                    "predicted_next": v_model.predicted_next,
                    "p_materialize": round(v_model.p_materialize, 3),
                    "p_noise_or_spin": round(v_model.p_noise_or_spin, 3),
                    "active_physical_families": list(v_model.active_physical_families),
                    "escalation_level": str(v_model.escalation_level),
                    "engine_mode": mode,
                    "guardrail_flags": flags,
                    "input_hash": input_hash,
                    "ctx_physical_count": len(ctx["physical_signals"]),
                    "ctx_narrative_count": len(ctx["narrative_claims"]),
                    "materialized": truth["materialized"],
                    "noise_or_spin": truth["noise_or_spin"],
                    "outcome_reason": (
                        "horizon_not_elapsed"
                        if outcome_status == "PENDING_HORIZON"
                        else truth["outcome_reason"]
                    ),
                    "error_type": err_type,
                }
            )

    resolved_records = [r for r in records if r["outcome_status"] == "RESOLVED"]
    scored_pool = resolved_records

    def _compute_metrics(pool: list[dict[str, Any]]) -> dict[str, Any]:
        pm = [float(r["p_materialize"]) for r in pool]
        ym = [int(r["materialized"]) for r in pool]
        pn = [float(r["p_noise_or_spin"]) for r in pool]
        yn = [int(r["noise_or_spin"]) for r in pool]

        lead_scores: list[float] = []
        for r in pool:
            if r["materialized"] == 1:
                if r["p_materialize"] >= 0.60:
                    lead_scores.append(min(3.0, 1.0 + float(r["lead_hours"]) / 24.0))
                else:
                    lead_scores.append(0.0)
        ltb = round(sum(lead_scores) / len(lead_scores), 4) if lead_scores else 0.0

        spin_rewards: list[float] = []
        fa = 0
        for r in pool:
            if r["materialized"] == 0 and r["p_materialize"] >= 0.60:
                fa += 1
            if r["noise_or_spin"] == 1:
                if r["category"] == "LIKELY_SPIN_OR_FAKE" or r["p_noise_or_spin"] >= 0.65:
                    spin_rewards.append(1.0)
                else:
                    spin_rewards.append(float(r["p_noise_or_spin"]) - float(r["p_materialize"]))
        base_spin = sum(spin_rewards) / len(spin_rewards) if spin_rewards else 0.0
        srs = round(base_spin - 0.15 * fa, 4)

        bm = compute_brier(pm, ym)
        llm = compute_log_loss(pm, ym)
        bns = compute_brier(pn, yn)
        llns = compute_log_loss(pn, yn)
        return {
            "brier_materialize": round(bm, 4) if bm is not None else None,
            "log_loss_materialize": round(llm, 4) if llm is not None else None,
            "brier_noise_or_spin": round(bns, 4) if bns is not None else None,
            "log_loss_noise_or_spin": round(llns, 4) if llns is not None else None,
            "lead_time_bonus": ltb,
            "spin_rejection_score": srs,
            "materialized_rate": round(sum(ym) / len(ym), 4) if ym else 0.0,
            "noise_or_spin_rate": round(sum(yn) / len(yn), 4) if yn else 0.0,
            "false_alarms": fa,
        }

    # Rank discrepancies prioritizing resolved interesting errors first
    def _disc_sort(r: dict[str, Any]) -> tuple[int, float, float]:
        if r["outcome_status"] == "RESOLVED" and r["error_type"] in (
            "MISSED_EARLY",
            "FALSE_ALARM",
            "FALLEN_FOR_SPIN",
            "NARROW_HIT_EARLY",
        ):
            bucket = 0
        elif r["outcome_status"] == "RESOLVED":
            bucket = 1
        elif r["outcome_status"] == "PRE_INGESTION" and r["materialized"] == 1:
            bucket = 2
        else:
            bucket = 3
        sq_err = (float(r["p_materialize"]) - float(r["materialized"])) ** 2
        return (bucket, -sq_err, -float(r["lead_hours"]))

    discrepancies = sorted(records, key=_disc_sort)[:15]
    err_counts: dict[str, int] = {}
    for r in records:
        et = str(r["error_type"])
        err_counts[et] = err_counts.get(et, 0) + 1

    # Short-horizon metrics (6h & 24h) tracked independently from 72h censoring
    short_horizon_metrics: dict[str, dict[str, Any]] = {}
    for sh in (6, 24):
        sh_pool: list[dict[str, Any]] = []
        for r in records:
            t_c_dt = datetime.fromisoformat(str(r["t_c"]))
            target_stub = next((t for t in targets if t["verdict_id"] == r["target_id"]), None)
            if target_stub is None:
                continue
            truth_sh = resolve_ground_truth(
                conn,
                target=target_stub,
                t_c=t_c_dt,
                horizon_hours=sh,
                ctx_at_tc={
                    "narrative_claims": [{} for _ in range(int(r["ctx_narrative_count"]))]
                },
            )
            min_al_iso = bounds.get("min_alert_ingested")
            min_al_dt = datetime.fromisoformat(min_al_iso) if min_al_iso else None
            is_pre = (
                min_al_dt is not None
                and t_c_dt < min_al_dt
                and int(r["ctx_physical_count"]) == 0
                and int(r["ctx_narrative_count"]) == 0
            )
            st_sh = classify_outcome_status(
                anchor_utc=anchor,
                t_c=t_c_dt,
                horizon_hours=sh,
                materialized=int(truth_sh["materialized"]),
                is_pre_ingest=is_pre,
            )
            if st_sh == "RESOLVED":
                sh_pool.append(
                    {
                        **r,
                        "materialized": int(truth_sh["materialized"]),
                        "noise_or_spin": int(truth_sh["noise_or_spin"]),
                    }
                )
        sh_m = _compute_metrics(sh_pool)
        sh_m["resolved_count"] = len(sh_pool)
        short_horizon_metrics[f"{sh}h"] = sh_m

    # Per-family attribution across resolved 72h records
    fam_attr: dict[str, dict[str, Any]] = {}
    for r in resolved_records:
        for fam in r.get("active_physical_families") or []:
            entry = fam_attr.setdefault(
                str(fam),
                {
                    "appearances": 0,
                    "true_positives": 0,
                    "false_alarms": 0,
                    "earliest_true_lead_hours": None,
                },
            )
            entry["appearances"] += 1
            if int(r["materialized"]) == 1:
                entry["true_positives"] += 1
                lh = float(r["lead_hours"])
                cur_best = entry["earliest_true_lead_hours"]
                if cur_best is None or lh > float(cur_best):
                    entry["earliest_true_lead_hours"] = lh
            elif float(r["p_materialize"]) >= 0.60:
                entry["false_alarms"] += 1

    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "anchor_utc": anchor.isoformat(),
        "horizon_hours": horizon_hours,
        "engine_mode": f"ollama:{model}" if use_ollama else "deterministic_fallback",
        "data_bounds": bounds,
        "cutoffs": [{"label": lbl, "t_c": tc.isoformat()} for lbl, tc in cutoffs],
        "target_count": len(targets),
        "sample_count": len(records),
        "resolved_sample_count": len(resolved_records),
        "metrics": _compute_metrics(scored_pool),
        "short_horizon_metrics": short_horizon_metrics,
        "per_family_attribution": fam_attr,
        "raw_all_metrics": _compute_metrics(records),
        "error_breakdown": err_counts,
        "top_discrepancies": discrepancies,
        "all_predictions": records,
    }
    return report


def render_markdown_report(report: dict[str, Any]) -> str:
    m = report["metrics"]
    lines = [
        "# Neton Bitemporal Verdict Backtest Report",
        "",
        f"- Generated: `{report['generated_at']}`",
        f"- Anchor: `{report['anchor_utc']}` | Horizon: `{report['horizon_hours']}h` "
        f"| Samples: `{report['sample_count']}` ({report['target_count']} targets)",
        f"- Engine: `{report['engine_mode']}`",
        "",
        "## Metrics",
        "",
        "| Metric | Value |",
        "|---|---|",
        f"| Brier (`p_materialize`) | `{m['brier_materialize']}` |",
        f"| Log Loss (`p_materialize`) | `{m['log_loss_materialize']}` |",
        f"| Brier (`p_noise_or_spin`) | `{m['brier_noise_or_spin']}` |",
        f"| Log Loss (`p_noise_or_spin`) | `{m['log_loss_noise_or_spin']}` |",
        f"| Lead-Time Bonus | `{m['lead_time_bonus']}` |",
        f"| Spin/BS Rejection Score | `{m['spin_rejection_score']}` |",
        f"| False Alarms (`p>=0.60, y=0`) | `{m['false_alarms']}` |",
        "",
        "## Top Discrepancies",
        "",
        "| Day | Target | Predicted Verdict | p_mat | Actual Outcome | Error Type |",
        "|---|---|---|---:|---|---|",
    ]
    for r in report["top_discrepancies"]:
        lines.append(
            f"| {r['day']} | {r['target_name'][:26]} | {r['verdict']} | "
            f"{r['p_materialize']:.2f} | {r['outcome_reason']} | `{r['error_type']}` |"
        )
    return "\n".join(lines) + "\n"


def save_backtest_artifacts(
    report: dict[str, Any],
    *,
    json_path: Path = DEFAULT_OUTPUT_JSON,
    md_path: Path = DEFAULT_OUTPUT_MD,
) -> tuple[Path, Path]:
    json_path.parent.mkdir(parents=True, exist_ok=True)
    md_path.parent.mkdir(parents=True, exist_ok=True)
    json_path.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    md_path.write_text(render_markdown_report(report), encoding="utf-8")
    return json_path, md_path
