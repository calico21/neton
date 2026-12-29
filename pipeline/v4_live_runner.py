"""Live activation runner for Neton v4.1 — wires v4 inference, rolling ADS-B,
red-team ACH dossiers, and closed-loop source reliability into the scheduler.

Strict invariants:
- Zero fake/mock telemetry: reads strictly from live Postgres (`events`, `hotspots`,
  `verdicts`, `fusion_alerts`), Silver Parquets, and live `adsb.lol`.
- Never mutates legacy tables (`events`, `fusion_alerts`, `verdicts`, `artifacts`).
- Writes strictly to additive v4 tables: `v4_state_posteriors`,
  `v4_hypothesis_dossiers`, `v4_source_reliability_history`.
- Red-team LLM calls run strictly under `/tmp/neton_gpu.lock` with `keep_alive: 0`
  and ONLY when `L2+` alerts or `should_invoke_redteam(posterior)` trigger.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import BaseModel

from contracts.core import AoiConfig
from pipeline.contracts_v4 import (
    ALL_ESCALATION_STATES,
    EscalationState,
    HypothesisDossier,
    StateSpacePosterior,
)
from pipeline.inference.bocpd import GammaPoissonBOCPD, NormalInverseGammaBOCPD
from pipeline.inference.conformal_calibrator import (
    ConformalPrediction,
    SplitConformalCalibrator,
    build_state_space_posterior,
)
from pipeline.inference.epistemic_fusion import (
    cluster_and_fuse_log_odds,
    compute_contradiction_entropy,
)
from pipeline.inference.hawkes_cascade import MultivariateHawkes
from pipeline.inference.regime_hmm import default_prior_hmm
from pipeline.kinematics.adsb_tracks import (
    detect_isr_loiter_orbit,
    detect_kinematic_gps_spoofing,
    detect_strategic_airbridge_surge,
    detect_tanker_racetrack,
    fetch_live_adsb_mil_states,
    load_adsb_tracks_from_silver,
)
from pipeline.llm.gpu_client import (
    DEFAULT_MODEL,
    GPU_LOCK_PATH,
    OllamaCallResult,
    OllamaV4Client,
)
from pipeline.llm.redteam_ach import generate_ach_dossier, should_invoke_redteam
from pipeline.shadow_eval import update_source_reliability_history

_LOG = logging.getLogger("neton.v4_live")

DEFAULT_ROLLING_ADSB_DIR = Path("data/silver/adsb_rolling")
DEFAULT_SHADOW_DIR = Path("data/shadow_eval")
_L2_PLUS_PREFIXES = ("L2", "L3", "L4")


def _safe_utc(dt: datetime | None) -> datetime:
    if dt is None:
        return datetime.now(UTC)
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def persist_state_posterior(
    conn: psycopg.Connection[Any],
    posterior: StateSpacePosterior,
) -> bool:
    """Append a validated ``StateSpacePosterior`` into ``v4_state_posteriors``."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO v4_state_posteriors (
                posterior_id, aoi_id, t_v, t_k,
                bocpd_cp_prob, bocpd_run_length_map,
                hawkes_intensity, hawkes_branching_ratio,
                hmm_state_probs, dominant_state, p_point,
                conformal_interval_low, conformal_interval_high,
                contradiction_entropy_h, voting_domains_active,
                data_coverage_tag, evidence_ids
            ) VALUES (
                %s, %s, %s, %s,
                %s, %s,
                %s, %s,
                %s::jsonb, %s, %s,
                %s, %s,
                %s, %s,
                %s, %s::jsonb
            )
            ON CONFLICT (posterior_id) DO NOTHING
            """,
            (
                posterior.posterior_id,
                posterior.aoi_id,
                posterior.t_v,
                posterior.t_k,
                posterior.bocpd_cp_prob,
                posterior.bocpd_run_length_map,
                posterior.hawkes_intensity,
                posterior.hawkes_branching_ratio,
                json.dumps(posterior.hmm_state_probs, sort_keys=True),
                posterior.dominant_state.value,
                posterior.p_point,
                posterior.conformal_interval_low,
                posterior.conformal_interval_high,
                posterior.contradiction_entropy_H,
                posterior.voting_domains_active,
                posterior.data_coverage_tag,
                json.dumps(posterior.evidence_ids),
            ),
        )
        return int(cur.rowcount or 0) > 0


def persist_hypothesis_dossier(
    conn: psycopg.Connection[Any],
    dossier: HypothesisDossier,
) -> bool:
    """Persist a validated ``HypothesisDossier`` into ``v4_hypothesis_dossiers``."""
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO v4_hypothesis_dossiers (
                dossier_id, aoi_id, t_v, t_k, posterior_id,
                hypotheses_json, strongest_benign_counterarg,
                verified_evidence_ids, verified_quotes,
                disconfirming_observables, model_id, grounding_rejection_rate
            ) VALUES (
                %s, %s, %s, %s, %s,
                %s::jsonb, %s,
                %s::jsonb, %s::jsonb,
                %s::jsonb, %s, %s
            )
            ON CONFLICT (dossier_id) DO NOTHING
            """,
            (
                dossier.dossier_id,
                dossier.aoi_id,
                dossier.t_v,
                dossier.t_k,
                dossier.posterior_id,
                json.dumps(
                    [h.model_dump(mode="json") for h in dossier.hypotheses],
                    sort_keys=True,
                ),
                dossier.strongest_benign_counterargument,
                json.dumps(dossier.verified_evidence_ids),
                json.dumps(dossier.verified_quotes, default=str),
                json.dumps(dossier.disconfirming_observables),
                dossier.model_id,
                dossier.grounding_rejection_rate,
            ),
        )
        return int(cur.rowcount or 0) > 0


def _build_aoi_event_streams(
    conn: psycopg.Connection[Any],
    *,
    aoi_id: str,
    bbox: tuple[float, float, float, float] | None,
    t_k: datetime,
    lookback_hours: int = 72,
) -> tuple[list[float], list[float], list[tuple[float, int]], list[str], list[dict[str, Any]]]:
    """Query strictly causal ``ingested_at <= t_k`` events for one AOI/verdict target."""
    t_start = t_k - timedelta(hours=lookback_hours)
    rows: list[tuple[Any, ...]] = []
    with conn.cursor() as cur:
        if bbox is not None:
            min_lon, min_lat, max_lon, max_lat = bbox
            cur.execute(
                """
                SELECT event_time, source_id, event_type, severity,
                       COALESCE(summary, ''), artifact_id
                FROM events
                WHERE ingested_at <= %s
                  AND event_time >= %s
                  AND event_time <= %s
                  AND lat IS NOT NULL AND lon IS NOT NULL
                  AND lon >= %s AND lon <= %s
                  AND lat >= %s AND lat <= %s
                ORDER BY event_time ASC
                LIMIT 600
                """,
                (t_k, t_start, t_k, min_lon, max_lon, min_lat, max_lat),
            )
            rows = list(cur.fetchall())
        else:
            cur.execute(
                """
                SELECT event_time, source_id, event_type, severity,
                       COALESCE(summary, ''), artifact_id
                FROM events
                WHERE ingested_at <= %s
                  AND event_time >= %s
                  AND event_time <= %s
                  AND aoi_id = %s
                ORDER BY event_time ASC
                LIMIT 600
                """,
                (t_k, t_start, t_k, aoi_id),
            )
            rows = list(cur.fetchall())

    n_bins = max(12, lookback_hours)
    counts = [0.0] * n_bins
    sev_sum = [0.0] * n_bins
    hawkes_events: list[tuple[float, int]] = []
    evidence_ids: list[str] = []
    seen_ev: set[str] = set()
    artifacts: list[dict[str, Any]] = []

    for ev_t, src_id, ev_type, sev, summary, art_id in rows:
        ev_u = _safe_utc(ev_t)
        age_h = (t_k - ev_u).total_seconds() / 3600.0
        idx = int(n_bins - 1 - age_h)
        if 0 <= idx < n_bins:
            counts[idx] += 1.0
            sev_val = float(sev) if sev is not None else 0.3
            sev_sum[idx] += sev_val
        t_rel_h = (ev_u - t_start).total_seconds() / 3600.0
        is_narrative = str(src_id or "") == "gdelt_events"
        ch = 1 if is_narrative else 0
        hawkes_events.append((max(0.0, t_rel_h), ch))

        aid_s = str(art_id or "").strip()
        if aid_s and aid_s not in seen_ev and len(evidence_ids) < 12:
            seen_ev.add(aid_s)
            evidence_ids.append(aid_s)
        if len(artifacts) < 40 and summary:
            artifacts.append(
                {
                    "id": aid_s or f"{src_id}:{idx}",
                    "text": str(summary)[:240],
                    "source_id": str(src_id or "unknown"),
                    "event_time": ev_u,
                    "polarity": -1 if str(ev_type or "").lower() in ("deescalation",) else 1,
                    "log_odds_magnitude": 0.25 if is_narrative else 0.45,
                }
            )

    sev_mean = [
        (sev_sum[i] / counts[i]) if counts[i] > 0.0 else 0.0 for i in range(n_bins)
    ]
    return counts, sev_mean, hawkes_events, evidence_ids, artifacts


def _load_latest_verdict_targets(
    conn: psycopg.Connection[Any],
    *,
    t_k: datetime,
) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (verdict_id)
                verdict_id, escalation_level, p_materialize, rhetoric_score,
                physical_commitment_score, active_physical_families,
                counter_indicators, context_summary
            FROM verdicts
            WHERE t_k <= %s
            ORDER BY verdict_id, t_k DESC
            LIMIT 40
            """,
            (t_k,),
        )
        for vid, esc, pmat, rhet, phys, fams, counters, ctx_sum in cur.fetchall():
            cs = ctx_sum if isinstance(ctx_sum, dict) else {}
            out[str(vid)] = {
                "verdict_id": str(vid),
                "escalation_level": str(esc or "L1_WATCH"),
                "p_materialize": float(pmat or 0.0),
                "rhetoric_score": float(rhet or 0.0),
                "physical_commitment_score": float(phys or 0.0),
                "voting_domains_active": len(list(fams or [])),
                "counter_count": len(list(counters or [])),
                "data_coverage_tag": str(
                    cs.get("data_coverage_tag") or "INSUFFICIENT_PHYSICAL_DATA"
                ),
            }
    return out


def run_v4_inference_cycle(
    conn: psycopg.Connection[Any],
    *,
    aois: list[AoiConfig] | None = None,
    as_of_tk: datetime | None = None,
    lookback_hours: int = 72,
    persist: bool = True,
) -> dict[str, Any]:
    """Run BOCPD + Hawkes + forward-only HMM + epistemic fusion + conformal across AOIs."""
    t_k = _safe_utc(as_of_tk)
    t_v = t_k
    verdicts_by_id = _load_latest_verdict_targets(conn, t_k=t_k)

    # Combine configured AOIs + top active verdict targets (deduped)
    targets: list[tuple[str, tuple[float, float, float, float] | None, dict[str, Any] | None]] = []
    seen_targets: set[str] = set()
    for aoi in aois or []:
        if aoi.aoi_id not in seen_targets:
            seen_targets.add(aoi.aoi_id)
            b = aoi.bbox
            bbox4 = (float(b[0]), float(b[1]), float(b[2]), float(b[3]))
            targets.append((aoi.aoi_id, bbox4, None))
    for vid, v_info in verdicts_by_id.items():
        if vid not in seen_targets and v_info["escalation_level"].startswith(_L2_PLUS_PREFIXES):
            seen_targets.add(vid)
            targets.append((vid, None, v_info))

    # Stable causal prior Hawkes (physical + narrative 2-channel mutual excitation)
    hawkes = MultivariateHawkes(
        mu=np.asarray([0.12, 0.25], dtype=np.float64),
        alpha=np.asarray([[0.32, 0.10], [0.22, 0.28]], dtype=np.float64),
        beta=np.asarray([[0.45, 0.35], [0.40, 0.50]], dtype=np.float64),
        channel_names=("physical", "narrative"),
    )
    base_branching = float(hawkes.branching_ratio())
    hmm = default_prior_hmm(feature_names=("bocpd_cp", "hawkes_norm", "phys_score", "rhet_score"))

    # Fit conformal calibrator on real 2020-2025 historical scores when available;
    # otherwise construct an honest wide-interval cold-start ConformalPrediction.
    conformal: SplitConformalCalibrator | None = None
    panel_p = Path("data/corpus_2020_2026/panel_v4.parquet")
    if panel_p.exists():
        try:
            cal_rows = [
                r
                for r in pq.read_table(panel_p).to_pylist()
                if int(r.get("t0_year") or 0) <= 2025
                and r.get("gdelt_conflict_share") is not None
            ]
            if len(cal_rows) >= 20:
                cal_scores = np.asarray(
                    [float(r["gdelt_conflict_share"]) for r in cal_rows], dtype=np.float64
                )
                cal_labels = np.asarray([int(r["label"]) for r in cal_rows], dtype=np.int64)
                c = SplitConformalCalibrator(alpha=0.10, method="beta")
                c.fit(cal_scores, cal_labels)
                conformal = c
        except Exception:
            conformal = None
    posteriors: list[StateSpacePosterior] = []
    inserted = 0

    for aoi_id, bbox, vinfo in targets:
        counts, sev_mean, hk_events, ev_ids, artifacts = _build_aoi_event_streams(
            conn, aoi_id=aoi_id, bbox=bbox, t_k=t_k, lookback_hours=lookback_hours
        )
        # Check matching verdict context if AOI name aligns
        matched_v: dict[str, Any] | None = vinfo
        if matched_v is None:
            for vid, info in verdicts_by_id.items():
                if aoi_id.split("_")[0] in vid.lower():
                    matched_v = info
                    break

        voting_domains = int(matched_v["voting_domains_active"]) if matched_v else (
            1 if sum(counts[-6:]) >= 3.0 else 0
        )
        phys_score = float(matched_v["physical_commitment_score"]) if matched_v else (
            min(1.0, float(np.mean(sev_mean[-6:])))
        )
        rhet_score = float(matched_v["rhetoric_score"]) if matched_v else 0.0
        esc_level = str(matched_v["escalation_level"]) if matched_v else "L1_WATCH"

        # 1. Exact log-space BOCPD on counts (Gamma-Poisson) & severity (Normal-Inverse-Gamma)
        gp_bocpd = GammaPoissonBOCPD(hazard_lambda=36.0, alpha0=1.0, beta0=1.0, short_k=3)
        nig_bocpd = NormalInverseGammaBOCPD(
            hazard_lambda=36.0, mu0=0.0, kappa0=1.0, alpha0=1.0, beta0=0.25, short_k=3
        )
        gp_res = gp_bocpd.run(counts)
        nig_res = nig_bocpd.run(sev_mean)
        cp_prob = float(max(gp_res.cp_prob_short[-1], nig_res.cp_prob_short[-1]))
        run_len_map = int(gp_res.run_length_map[-1])

        # 2. Causal Hawkes intensity & effective branching ratio
        hk_res = hawkes.evaluate(
            hk_events if hk_events else [(float(lookback_hours), 0)]
        )
        hk_intensity = max(0.0, float(hk_res.final_intensity_total))
        hk_norm = min(1.0, hk_intensity / 5.0)
        # 3. Strictly causal Forward-Only 5-state EscalationHMM
        obs_seq = [
            {
                "bocpd_cp": float(max(gp_res.cp_prob_short[i], nig_res.cp_prob_short[i])),
                "hawkes_norm": min(1.0, counts[i] / 10.0),
                "phys_score": phys_score if i >= len(counts) - 6 else sev_mean[i],
                "rhet_score": rhet_score if matched_v is not None else None,
            }
            for i in range(len(counts))
        ]
        hmm_res = hmm.forward(obs_seq)
        probs_vec = hmm_res.final_state_probs
        hmm_probs = {
            st: float(probs_vec[idx]) for idx, st in enumerate(ALL_ESCALATION_STATES)
        }
        s_hmm = sum(hmm_probs.values())
        if s_hmm > 0.0:
            hmm_probs = {k: round(v / s_hmm, 6) for k, v in hmm_probs.items()}
            drift = 1.0 - sum(hmm_probs.values())
            first_k = ALL_ESCALATION_STATES[0]
            hmm_probs[first_k] = round(max(0.0, hmm_probs[first_k] + drift), 6)

        dom_state = hmm_res.dominant_state
        hk_branch = min(1.5, base_branching + 0.15 * min(1.0, sum(counts[-6:]) / 25.0))
        _ = hk_branch

        # 4. Anti-echo epistemic fusion & contradiction entropy
        fused = cluster_and_fuse_log_odds(
            artifacts,
            prior_prob=0.15,
            voting_domains_active=voting_domains,
        )
        p_sup = float(fused.get("p_fused") or 0.15)
        p_con = 0.25 if (matched_v and matched_v.get("counter_count", 0) > 0) else 0.05
        h_contra = float(
            max(
                float(fused.get("contradiction_entropy_H") or 0.0),
                compute_contradiction_entropy(p_sup, p_con),
            )
        )

        # 5. Calibrated conformal interval (respects strict_production zero-domain cap)
        raw_score = (
            float(matched_v["p_materialize"])
            if matched_v is not None
            else (0.45 * cp_prob + 0.35 * hk_norm + 0.20 * phys_score)
        )
        raw_score = max(0.0, min(1.0, raw_score))
        if conformal is not None:
            conf_pred = conformal.predict(
                raw_score,
                contradiction_entropy_h=h_contra,
                voting_domains_active=voting_domains,
                strict_production=True,
            )
        else:
            p_cap = min(0.35, raw_score) if voting_domains == 0 else raw_score
            widen = 0.25 + 0.15 * h_contra
            conf_pred = ConformalPrediction(
                p_point=p_cap,
                p_low=max(0.0, p_cap - widen),
                p_high=min(1.0, p_cap + widen),
                coverage_guarantee=0.90,
                data_coverage_tag=(
                    "INSUFFICIENT_PHYSICAL_DATA" if voting_domains == 0 else "OBSERVED_LIVE"
                ),
                entropy_widening=0.15 * h_contra,
            )
        # Ensure clean L2+ tag visibility when verdict confirmed >= 2 physical domains
        cov_tag = (
            "OBSERVED_LIVE"
            if voting_domains >= 1
            else str(conf_pred.data_coverage_tag or "INSUFFICIENT_PHYSICAL_DATA")
        )
        if voting_domains == 0:
            cov_tag = "INSUFFICIENT_PHYSICAL_DATA"
            p_point = min(0.35, float(conf_pred.p_point))
        else:
            p_point = float(conf_pred.p_point)

        p_low = max(0.0, min(p_point, float(conf_pred.p_low)))
        p_high = max(p_point, min(1.0, float(conf_pred.p_high)))

        pid_hash = hashlib.sha256(
            f"{aoi_id}|{t_v.isoformat()}|{t_k.isoformat()}|{esc_level}".encode()
        ).hexdigest()[:16]
        posterior = build_state_space_posterior(
            posterior_id=f"post-{pid_hash}",
            aoi_id=aoi_id,
            t_v=t_v,
            t_k=t_k,
            bocpd_result=gp_res,
            hawkes_result=hk_res,
            hmm_result=hmm_res,
            conformal_pred=conf_pred,
            contradiction_entropy_h=h_contra,
            voting_domains_active=voting_domains,
            evidence_ids=ev_ids,
        )
        # Apply strict exact normalized cp_prob & bounded fields via model_copy
        posterior = posterior.model_copy(
            update={
                "bocpd_cp_prob": max(0.0, min(1.0, cp_prob)),
                "bocpd_run_length_map": max(0, run_len_map),
                "hawkes_intensity": hk_intensity,
                "hawkes_branching_ratio": max(0.0, float(hk_res.branching_ratio)),
                "hmm_state_probs": hmm_probs,
                "dominant_state": dom_state,
                "p_point": p_point,
                "conformal_interval_low": p_low,
                "conformal_interval_high": p_high,
                "data_coverage_tag": cov_tag,
            }
        )
        posteriors.append(posterior)
        if persist:
            with conn.transaction():
                if persist_state_posterior(conn, posterior):
                    inserted += 1

    return {
        "targets_evaluated": len(targets),
        "posteriors_inserted": inserted,
        "posteriors": posteriors,
    }


class _DisabledOllamaClient(OllamaV4Client):
    """No-op client ensuring ``use_ollama=False`` never touches HTTP or the GPU lock."""

    def generate_json(
        self,
        prompt: str,
        response_model: type[BaseModel],
        *,
        num_ctx: int = 4096,
        num_predict: int = 380,
        temperature: float = 0.0,
    ) -> OllamaCallResult:
        _ = (prompt, response_model, num_ctx, num_predict, temperature)
        return OllamaCallResult(
            ok=False,
            parsed=None,
            raw_text="",
            model_id=self.model,
            fallback_reason="ollama_disabled",
            latency_ms=0.0,
        )


def run_v4_redteam_ach_cycle(
    conn: psycopg.Connection[Any],
    *,
    max_aois: int = 2,
    use_ollama: bool = True,
    as_of_tk: datetime | None = None,
    timeout_s: float = 35.0,
    strict_l2_only: bool = True,
) -> dict[str, Any]:
    """Generate & persist ACH dossiers strictly on ``L2+`` escalated AOIs."""
    t_k = _safe_utc(as_of_tk)
    # Identify AOIs with L2+ verdict escalation or stochastic trigger
    l2_verdicts: dict[str, str] = {}
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (verdict_id) verdict_id, escalation_level
            FROM verdicts
            WHERE t_k <= %s
            ORDER BY verdict_id, t_k DESC
            """,
            (t_k,),
        )
        for vid, esc in cur.fetchall():
            if str(esc or "").startswith(_L2_PLUS_PREFIXES):
                l2_verdicts[str(vid)] = str(esc)

        cur.execute(
            """
            SELECT DISTINCT ON (aoi_id)
                posterior_id, aoi_id, t_v, t_k,
                bocpd_cp_prob, bocpd_run_length_map,
                hawkes_intensity, hawkes_branching_ratio,
                hmm_state_probs, dominant_state, p_point,
                conformal_interval_low, conformal_interval_high,
                contradiction_entropy_h, voting_domains_active,
                data_coverage_tag, evidence_ids
            FROM v4_state_posteriors
            WHERE t_k <= %s
            ORDER BY aoi_id, t_k DESC, t_v DESC
            """,
            (t_k,),
        )
        p_rows = cur.fetchall()

    # Non-blocking flock on /tmp/neton_gpu.lock (keep_alive: 0 enforced in OllamaV4Client).
    # Never pass None when use_ollama=False (generate_ach_dossier defaults None -> live client).
    client: OllamaV4Client = (
        OllamaV4Client(model=DEFAULT_MODEL, timeout_s=timeout_s, lock_timeout_s=0.0)
        if use_ollama
        else _DisabledOllamaClient(model=DEFAULT_MODEL, timeout_s=timeout_s, lock_timeout_s=0.0)
    )
    dossiers_inserted = 0
    evaluated = 0
    skipped_quiet = 0
    fallback_count = 0
    gpu_lock_busy = 0
    rejection_rates: list[float] = []

    # Prioritize L2+ verdicts first, then highest p_point
    candidates: list[tuple[int, float, StateSpacePosterior]] = []
    for r in p_rows:
        probs_raw = r[8] if isinstance(r[8], dict) else {}
        post = StateSpacePosterior(
            posterior_id=str(r[0]),
            aoi_id=str(r[1]),
            t_v=_safe_utc(r[2]),
            t_k=_safe_utc(r[3]),
            bocpd_cp_prob=float(r[4]),
            bocpd_run_length_map=int(r[5]),
            hawkes_intensity=float(r[6]),
            hawkes_branching_ratio=float(r[7]),
            hmm_state_probs={str(k): float(v) for k, v in probs_raw.items()},
            dominant_state=EscalationState(str(r[9])),
            p_point=float(r[10]),
            conformal_interval_low=float(r[11]),
            conformal_interval_high=float(r[12]),
            contradiction_entropy_H=float(r[13]),
            voting_domains_active=int(r[14]),
            data_coverage_tag=str(r[15]),
            evidence_ids=[str(e) for e in (r[16] or [])],
        )
        is_l2 = post.aoi_id in l2_verdicts
        allowed = is_l2 if strict_l2_only else (is_l2 or should_invoke_redteam(post))
        if not allowed:
            skipped_quiet += 1
            continue
        candidates.append((1 if is_l2 else 0, post.p_point, post))

    candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
    for is_l2_flag, _, post in candidates[:max_aois]:
        evaluated += 1
        dossier = generate_ach_dossier(
            post,
            [],
            [f"aoi={post.aoi_id}", f"l2_alert={bool(is_l2_flag)}"],
            client=client,
            force=bool(is_l2_flag),
        )
        rejection_rates.append(float(dossier.grounding_rejection_rate))
        if dossier.model_id == "deterministic_ach_fallback":
            fallback_count += 1
            if any("GPU_LOCK_BUSY" in h.summary for h in dossier.hypotheses):
                gpu_lock_busy += 1
        with conn.transaction():
            if persist_hypothesis_dossier(conn, dossier):
                dossiers_inserted += 1

    mean_rej = round(sum(rejection_rates) / len(rejection_rates), 4) if rejection_rates else 0.0
    max_rej = round(max(rejection_rates), 4) if rejection_rates else 0.0
    _LOG.info(
        "v4_redteam_ach evaluated=%d inserted=%d skipped_quiet=%d "
        "grounding_rejection_rate=%.4f max_grounding_rejection_rate=%.4f "
        "fallback=%d gpu_lock_busy=%d timeout_s=%.1f keep_alive=0 lock=%s strict_l2_only=%s",
        evaluated,
        dossiers_inserted,
        skipped_quiet,
        mean_rej,
        max_rej,
        fallback_count,
        gpu_lock_busy,
        timeout_s,
        GPU_LOCK_PATH,
        strict_l2_only,
    )
    return {
        "evaluated": evaluated,
        "dossiers_inserted": dossiers_inserted,
        "skipped_quiet": skipped_quiet,
        "fallback_count": fallback_count,
        "gpu_lock_busy": gpu_lock_busy,
        "grounding_rejection_rate": mean_rej,
        "max_grounding_rejection_rate": max_rej,
        "strict_l2_only": strict_l2_only,
    }


def _parse_rolling_file_ts(path: Path) -> datetime | None:
    stem_ts = path.stem.replace("adsb_roll_", "")
    try:
        return datetime.strptime(stem_ts, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC)
    except ValueError:
        return None


def _summarize_rolling_buffer_files(
    rolling_dir: Path,
) -> tuple[list[tuple[datetime, Path, int]], float, float]:
    """Return ``(oldest_first_entries, buffer_disk_mb, minutes_covered)``."""
    entries: list[tuple[datetime, Path, int]] = []
    parsed_ts: list[datetime] = []
    total_bytes = 0
    for f in rolling_dir.glob("adsb_roll_*.parquet"):
        try:
            size = int(f.stat().st_size)
            fallback_ts = datetime.fromtimestamp(f.stat().st_mtime, tz=UTC)
        except OSError:
            continue
        dt_f = _parse_rolling_file_ts(f)
        if dt_f is not None:
            parsed_ts.append(dt_f)
        entries.append((dt_f or fallback_ts, f, size))
        total_bytes += size
    entries.sort(key=lambda item: (item[0], item[1].name))
    buffer_mb = round(total_bytes / (1024.0 * 1024.0), 4)
    minutes_covered = (
        round((max(parsed_ts) - min(parsed_ts)).total_seconds() / 60.0, 2)
        if len(parsed_ts) >= 2
        else 0.0
    )
    return entries, buffer_mb, minutes_covered


def run_rolling_adsb_tick(
    *,
    rolling_dir: Path = DEFAULT_ROLLING_ADSB_DIR,
    retention_hours: float = 4.0,
    max_buffer_mb: float = 250.0,
    max_files: int = 200,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Append an ``adsb.lol/v2/mil`` snapshot, prune by age & disk cap, run kinematics."""
    rolling_dir.mkdir(parents=True, exist_ok=True)
    now = datetime.now(UTC)
    status, live_rows = fetch_live_adsb_mil_states(timeout_s=timeout_s)
    if status != "OK" or not live_rows:
        entries, buffer_mb, minutes_covered = _summarize_rolling_buffer_files(rolling_dir)
        return {
            "status": status,
            "rows_written": 0,
            "n_files": len(entries),
            "pruned_files": 0,
            "buffer_disk_mb": buffer_mb,
            "minutes_covered": minutes_covered,
            "tracks_total": 0,
            "multipoint_tracks": 0,
            "n_tracks_ge_20min": 0,
            "racetracks": 0,
            "isr_loiters": 0,
            "airbridge_surges": 0,
            "spoofing_rings": 0,
            "anomalies": 0,
            "anomaly_types": [],
        }

    norm_rows = []
    for r in live_rows:
        et = r.get("event_time")
        ia = r.get("ingested_at")
        norm_rows.append(
            {
                "icao24": str(r.get("icao24") or ""),
                "callsign": str(r.get("callsign") or ""),
                "aircraft_type": str(r.get("aircraft_type") or ""),
                "registration": str(r.get("registration") or ""),
                "is_military": bool(r.get("is_military", True)),
                "lat": float(r["lat"]),
                "lon": float(r["lon"]),
                "alt_baro_ft": (
                    float(r["alt_baro_ft"]) if r.get("alt_baro_ft") is not None else None
                ),
                "gs_kn": float(r["gs_kn"]) if r.get("gs_kn") is not None else None,
                "track_deg": float(r["track_deg"]) if r.get("track_deg") is not None else None,
                "event_time": et.isoformat() if isinstance(et, datetime) else str(et),
                "ingested_at": ia.isoformat() if isinstance(ia, datetime) else now.isoformat(),
            }
        )

    out_file = rolling_dir / f"adsb_roll_{now.strftime('%Y%m%dT%H%M%SZ')}.parquet"
    pq.write_table(pa.Table.from_pylist(norm_rows), out_file)

    # 1. Age-based pruning (retention_hours).
    cutoff = now - timedelta(hours=retention_hours)
    pruned = 0
    for f in rolling_dir.glob("adsb_roll_*.parquet"):
        dt_f = _parse_rolling_file_ts(f)
        if dt_f is not None and dt_f < cutoff:
            f.unlink(missing_ok=True)
            pruned += 1

    # 2. Disk-cap oldest-first pruning (max_buffer_mb), keeping newest snapshot.
    entries, _, _ = _summarize_rolling_buffer_files(rolling_dir)
    max_bytes = max(0.0, float(max_buffer_mb)) * 1024.0 * 1024.0
    total_bytes = sum(size for _, _, size in entries)
    while total_bytes > max_bytes and len(entries) > 1:
        _, oldest_path, oldest_size = entries.pop(0)
        oldest_path.unlink(missing_ok=True)
        total_bytes -= oldest_size
        pruned += 1

    final_entries, buffer_mb, minutes_covered = _summarize_rolling_buffer_files(rolling_dir)

    tracks = load_adsb_tracks_from_silver(rolling_dir, max_files=max_files)
    mp = sum(1 for pts in tracks.values() if len(pts) >= 2)
    n_ge_20min = sum(
        1
        for pts in tracks.values()
        if len(pts) >= 2
        and (pts[-1]["event_time"] - pts[0]["event_time"]).total_seconds() / 60.0 >= 20.0
    )
    racetracks = detect_tanker_racetrack(tracks)
    isr_loiters = detect_isr_loiter_orbit(tracks)
    airbridge_surges = detect_strategic_airbridge_surge(tracks)
    spoofing_rings = detect_kinematic_gps_spoofing(tracks)
    anoms = racetracks + isr_loiters + airbridge_surges + spoofing_rings
    return {
        "status": "OK",
        "rows_written": len(norm_rows),
        "n_files": len(final_entries),
        "pruned_files": pruned,
        "buffer_disk_mb": buffer_mb,
        "minutes_covered": minutes_covered,
        "tracks_total": len(tracks),
        "multipoint_tracks": mp,
        "n_tracks_ge_20min": n_ge_20min,
        "racetracks": len(racetracks),
        "isr_loiters": len(isr_loiters),
        "airbridge_surges": len(airbridge_surges),
        "spoofing_rings": len(spoofing_rings),
        "anomalies": len(anoms),
        "anomaly_types": sorted({a.anomaly_type.value for a in anoms}),
    }


def scan_shadow_trade_resolutions(
    shadow_dir: Path = DEFAULT_SHADOW_DIR,
    *,
    exit_horizon_hours: float = 120.0,
    as_of_utc: datetime | None = None,
) -> dict[str, Any]:
    """Read-only scanner inspecting ``shadow_trades.parquet`` resolution readiness.

    Never mutates ``shadow_trades.parquet`` or ``shadow_trades_v3_2_legacy.parquet``,
    and never alters 72h ``BUILDUP_LONG`` episode deduplication state.
    """
    trades_path = shadow_dir / "shadow_trades.parquet"
    now_utc = _safe_utc(as_of_utc)
    if not trades_path.exists():
        return {
            "status": "MISSING",
            "shadow_trades_path": str(trades_path),
            "exit_horizon_hours": float(exit_horizon_hours),
            "as_of_utc": now_utc.isoformat(),
            "n_total": 0,
            "n_pending": 0,
            "n_mature_past_horizon": 0,
            "n_resolved": 0,
            "oldest_pending_t_k": None,
            "hours_elapsed_max": 0.0,
            "status_counts": {},
        }

    rows = pq.read_table(trades_path).to_pylist()
    n_pending = 0
    n_mature = 0
    n_resolved = 0
    oldest_pending_dt: datetime | None = None
    hours_elapsed_max = 0.0
    status_counts: dict[str, int] = {}

    for row in rows:
        raw_status = str(row.get("status") or "UNKNOWN")
        status_counts[raw_status] = status_counts.get(raw_status, 0) + 1
        is_resolved = raw_status == "RESOLVED" or row.get("outcome_label") is not None
        if is_resolved:
            n_resolved += 1
            continue
        n_pending += 1
        raw_tk = row.get("t_k")
        tk_dt: datetime | None = None
        if isinstance(raw_tk, datetime):
            tk_dt = _safe_utc(raw_tk)
        elif raw_tk:
            try:
                tk_dt = _safe_utc(datetime.fromisoformat(str(raw_tk).replace("Z", "+00:00")))
            except ValueError:
                tk_dt = None
        if tk_dt is not None:
            if oldest_pending_dt is None or tk_dt < oldest_pending_dt:
                oldest_pending_dt = tk_dt
            elapsed_h = max(0.0, (now_utc - tk_dt).total_seconds() / 3600.0)
            if elapsed_h > hours_elapsed_max:
                hours_elapsed_max = elapsed_h
            if elapsed_h >= float(exit_horizon_hours):
                n_mature += 1

    return {
        "status": "OK",
        "shadow_trades_path": str(trades_path),
        "exit_horizon_hours": float(exit_horizon_hours),
        "as_of_utc": now_utc.isoformat(),
        "n_total": len(rows),
        "n_pending": n_pending,
        "n_mature_past_horizon": n_mature,
        "n_resolved": n_resolved,
        "oldest_pending_t_k": oldest_pending_dt.isoformat() if oldest_pending_dt else None,
        "hours_elapsed_max": round(hours_elapsed_max, 2),
        "status_counts": status_counts,
    }


def run_v4_source_reliability_cycle(
    conn: psycopg.Connection[Any],
    *,
    shadow_dir: Path = DEFAULT_SHADOW_DIR,
    dsn: str | None = None,
    as_of_tk: datetime | None = None,
) -> dict[str, int]:
    """Update ``v4_source_reliability_history`` from resolved shadow checks & live runs."""
    t_k = _safe_utc(as_of_tk)
    resolved: list[dict[str, Any]] = []
    trades_path = shadow_dir / "shadow_trades.parquet"
    if trades_path.exists():
        for t in pq.read_table(trades_path).to_pylist():
            if (
                str(t.get("status") or "") == "RESOLVED"
                and t.get("outcome_label") is not None
                and t.get("p_materialize") is not None
            ):
                resolved.append(
                    {
                        "source_id": str(t.get("book") or "shadow_eval"),
                        "outcome_label": t.get("outcome_label"),
                        "p_pred": t.get("p_materialize"),
                        "ref_prob": t.get("polymarket_implied_p") or 0.5,
                        "t_k": t.get("t_k") or t_k.isoformat(),
                    }
                )
    if resolved:
        updates = update_source_reliability_history(resolved, dsn=dsn, window_days=90)
        return {"rows_inserted": len(updates), "n_resolved": len(resolved)}

    # No resolved trade outcomes yet -> log honest cold-start reliability baseline per active book
    inserted = 0
    with conn.transaction(), conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT source_id,
                   COUNT(*) FILTER (WHERE status = 'ok') AS ok_cnt,
                   COUNT(*) AS tot_cnt
            FROM collector_runs
            WHERE started_at >= %s
            GROUP BY source_id
            HAVING COUNT(*) >= 1
            ORDER BY tot_cnt DESC
            LIMIT 12
            """,
            (t_k - timedelta(days=30),),
        )
        run_rows = list(cur.fetchall())
        for src_id, ok_cnt, tot_cnt in run_rows:
            ok_rate = float(ok_cnt) / max(1.0, float(tot_cnt))
            cur.execute(
                """
                INSERT INTO v4_source_reliability_history (
                    source_id, evaluated_at, n_resolved, brier_score,
                    brier_skill, reliability_r_s, window_days, notes
                ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                """,
                (
                    str(src_id),
                    t_k,
                    0,
                    None,
                    None,
                    round(min(0.50, 0.50 * ok_rate), 4),
                    30,
                    f"COLD_START_OPERATIONAL_UPTIME ({ok_cnt}/{tot_cnt} ok; 0 resolved outcomes)",
                ),
            )
            inserted += 1
    return {"rows_inserted": inserted, "n_resolved": 0}
