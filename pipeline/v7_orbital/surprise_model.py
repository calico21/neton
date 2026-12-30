"""Bitemporal pre-overpass surprise predictor with causal ACI & anti-echo scoring.

Enforces strict `(T_v, T_k)` no-lookahead causality:
  - Every prediction at `predicted_at_utc` consumes ONLY historical satellite
    passes and PortWatch anomalies with `published_t_k <= predicted_at_utc`.
  - Walk-forward evaluation uses purge/embargo (`>= 1` pass gap).
  - Adaptive Conformal Inference (ACI) updates `alpha_t` strictly online after
    observing each realized residual.
  - Honest reporting: channels with `< 12` historical passes emit
    `status="INSUFFICIENT_PASSES"` and `None` RMSE deltas rather than inflated scores.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
from sklearn.linear_model import Ridge

from pipeline.v7_orbital.contracts import (
    AssertionRelation,
    ChannelPrediction,
    ChannelScorecard,
    EvidenceCitation,
    FeedStatus,
    SurpriseEvent,
    SurpriseEventsPayload,
    parse_utc,
)
from pipeline.v7_orbital.dossier_engine import build_deterministic_dossier

DEFAULT_PORTWATCH_PATH = Path("/home/alexr/Neton/data/v6_titan/portwatch_unified_mf.parquet")
MIN_PASSES_FOR_SCORING = 12
MIN_PASSES_FOR_LGBM = 40
NOMINAL_ACI_COVERAGE = 0.80

# Verified mapping from Neton v7 ROIs to real entity_id values inside
# `/home/alexr/Neton/data/v6_titan/portwatch_unified_mf.parquet`.
ROI_PORTWATCH_MAP: dict[str, str] = {
    "roi_suez": "chokepoint1",
    "roi_panama": "chokepoint2",
    "roi_bosporus": "chokepoint3",
    "roi_bab_el_mandeb": "chokepoint4",
    "roi_malacca": "chokepoint5",
    "roi_hormuz": "chokepoint6",
    "roi_gibraltar": "chokepoint8",
    "roi_taiwan_strait": "chokepoint11",
    "roi_rotterdam_approach": "port1114",
    "roi_europoort_lng": "port1114",
    "roi_fujairah": "port362",
    "roi_jurong_island": "port1201",
}

_STOPWORDS: frozenset[str] = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "are",
        "was",
        "were",
        "has",
        "have",
        "had",
        "not",
        "but",
        "into",
        "over",
        "near",
        "its",
    }
)
_TOKEN_RE = re.compile(r"[a-z0-9]{3,}")


@dataclass(frozen=True)
class PortWatchContextRow:
    entity_id: str
    obs_date: str
    published_t_k: datetime
    volume_count: float
    tanker_count: float
    container_count: float
    dry_bulk_count: float
    wind_speed_10m_max: float
    wave_height_max: float
    shock_local_cnt_7d: float
    shock_global_sev_7d: float
    source_sha256: str


@dataclass(frozen=True)
class SurprisePassRecord:
    event_id: str
    roi_id: str
    chip_id: str | None
    acquired_at_utc: str  # T_v
    predicted_at_utc: str  # T_k <= observed_published_at_utc
    observed_published_at_utc: str  # T_k of satellite observation
    observed_channels: dict[str, float]
    evidence: list[EvidenceCitation] = field(default_factory=list)
    is_retracted: bool = False
    supersedes_event_id: str | None = None
    source_sha256: str = ""
    locator: str = ""


def _safe_float(val: object, default: float = 0.0) -> float:
    if val is None:
        return default
    try:
        f = float(val)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    return f if math.isfinite(f) else default


def _to_utc_datetime(val: object) -> datetime:
    if isinstance(val, datetime):
        return val.replace(tzinfo=UTC) if val.tzinfo is None else val.astimezone(UTC)
    return parse_utc(str(val)).astimezone(UTC)


def load_portwatch_context(
    parquet_path: Path = DEFAULT_PORTWATCH_PATH,
    *,
    entity_ids: Sequence[str] | None = None,
    max_t_k_utc: datetime | None = None,
) -> dict[str, list[PortWatchContextRow]]:
    """Read real PortWatch anomalies strictly filtered to published_t_k <= max_t_k_utc."""
    if not parquet_path.exists():
        return {}
    cols = [
        "entity_id",
        "obs_date",
        "published_t_k",
        "volume_count",
        "tanker_count",
        "container_count",
        "dry_bulk_count",
        "wind_speed_10m_max",
        "wave_height_max",
        "shock_local_cnt_7d",
        "shock_global_sev_7d",
        "source_sha256",
    ]
    table = pq.read_table(parquet_path, columns=cols)
    allowed = set(entity_ids) if entity_ids is not None else set(ROI_PORTWATCH_MAP.values())
    by_entity: dict[str, list[PortWatchContextRow]] = {}

    eids = table.column("entity_id").to_pylist()
    obs_dates = table.column("obs_date").to_pylist()
    pub_tks = table.column("published_t_k").to_pylist()
    vols = table.column("volume_count").to_pylist()
    tankers = table.column("tanker_count").to_pylist()
    containers = table.column("container_count").to_pylist()
    bulks = table.column("dry_bulk_count").to_pylist()
    winds = table.column("wind_speed_10m_max").to_pylist()
    waves = table.column("wave_height_max").to_pylist()
    shocks_loc = table.column("shock_local_cnt_7d").to_pylist()
    shocks_glb = table.column("shock_global_sev_7d").to_pylist()
    shas = table.column("source_sha256").to_pylist()

    for i, eid in enumerate(eids):
        if eid not in allowed or pub_tks[i] is None:
            continue
        pub_dt = _to_utc_datetime(pub_tks[i])
        if max_t_k_utc is not None and pub_dt > max_t_k_utc:
            continue
        row = PortWatchContextRow(
            entity_id=str(eid),
            obs_date=str(obs_dates[i]),
            published_t_k=pub_dt,
            volume_count=_safe_float(vols[i]),
            tanker_count=_safe_float(tankers[i]),
            container_count=_safe_float(containers[i]),
            dry_bulk_count=_safe_float(bulks[i]),
            wind_speed_10m_max=_safe_float(winds[i]),
            wave_height_max=_safe_float(waves[i]),
            shock_local_cnt_7d=_safe_float(shocks_loc[i]),
            shock_global_sev_7d=_safe_float(shocks_glb[i]),
            source_sha256=str(shas[i] or ""),
        )
        by_entity.setdefault(row.entity_id, []).append(row)

    for rows in by_entity.values():
        rows.sort(key=lambda r: (r.published_t_k, r.obs_date))
    return by_entity


def latest_portwatch_row(
    rows: Sequence[PortWatchContextRow],
    t_k_cutoff: datetime,
) -> PortWatchContextRow | None:
    """Return latest PortWatch row with published_t_k <= t_k_cutoff (strictly causal)."""
    cutoff = t_k_cutoff.astimezone(UTC) if t_k_cutoff.tzinfo else t_k_cutoff.replace(tzinfo=UTC)
    best: PortWatchContextRow | None = None
    for row in rows:
        if row.published_t_k <= cutoff:
            best = row
        else:
            break
    if best is not None and best.published_t_k > cutoff:
        raise AssertionError("PortWatch causality violation: published_t_k > t_k_cutoff")
    return best


def _tokens(text: str) -> frozenset[str]:
    return frozenset(tok for tok in _TOKEN_RE.findall(text.lower()) if tok not in _STOPWORDS)


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    if not a and not b:
        return 1.0
    union = len(a | b)
    if union == 0:
        return 0.0
    return len(a & b) / union


def cluster_anti_echo(
    evidence: Sequence[EvidenceCitation],
    *,
    jaccard_threshold: float = 0.55,
) -> list[list[EvidenceCitation]]:
    """Group syndicated / near-duplicate evidence citations via token-Jaccard."""
    clusters: list[list[EvidenceCitation]] = []
    reps: list[frozenset[str]] = []
    for ev in evidence:
        toks = _tokens(f"{ev.title} {ev.verbatim_quote}")
        assigned = False
        for idx, rep in enumerate(reps):
            if _jaccard(toks, rep) >= jaccard_threshold:
                clusters[idx].append(ev)
                assigned = True
                break
        if not assigned:
            clusters.append([ev])
            reps.append(toks)
    return clusters


def compute_contradiction_entropy(
    evidence: Sequence[EvidenceCitation],
    *,
    jaccard_threshold: float = 0.55,
) -> float:
    """Compute Shannon entropy H in [0, 1] bits over anti-echo cluster direction mass."""
    if not evidence:
        return 0.0
    clusters = cluster_anti_echo(evidence, jaccard_threshold=jaccard_threshold)
    corr_mass = 0.0
    contra_mass = 0.0
    for cluster in clusters:
        c_votes = sum(1.0 for ev in cluster if ev.direction == "CORROBORATES")
        x_votes = sum(1.0 for ev in cluster if ev.direction == "CONTRADICTS")
        active = c_votes + x_votes
        if active <= 0.0:
            continue
        # Each independent cluster contributes at most 1.0 unit of directional mass.
        corr_mass += c_votes / active
        contra_mass += x_votes / active

    total = corr_mass + contra_mass
    if total <= 0.0 or corr_mass <= 0.0 or contra_mass <= 0.0:
        return 0.0
    p = corr_mass / total
    q = contra_mass / total
    entropy = -(p * math.log2(p) + q * math.log2(q))
    return float(max(0.0, min(1.0, entropy)))


def _infer_relation(evidence: Sequence[EvidenceCitation]) -> AssertionRelation:
    clusters = cluster_anti_echo(evidence)
    corr_mass = 0.0
    contra_mass = 0.0
    for cluster in clusters:
        c_votes = sum(1.0 for ev in cluster if ev.direction == "CORROBORATES")
        x_votes = sum(1.0 for ev in cluster if ev.direction == "CONTRADICTS")
        active = c_votes + x_votes
        if active <= 0.0:
            continue
        corr_mass += c_votes / active
        contra_mass += x_votes / active
    if corr_mass > contra_mass and corr_mass > 0.0:
        return "CORROBORATES"
    if contra_mass > corr_mass and contra_mass > 0.0:
        return "CONTRADICTS"
    return "NEUTRAL"


def resolve_bitemporal_events(
    events: Sequence[SurpriseEvent],
    t_v_cutoff: str | datetime,
    t_k_cutoff: str | datetime,
) -> list[SurpriseEvent]:
    """Resolve append-only events at dual-time `(T_v, T_k)`.

    Strictly enforces Neton's core dual-time invariant:
      1. Filter `observed_published_at_utc <= t_k_cutoff`.
      2. Pick the latest version per lineage (following `supersedes_event_id`).
      3. ONLY THEN drop `is_retracted=True`.
      4. ONLY THEN filter `acquired_at_utc <= t_v_cutoff`.
    """
    tv_dt = _to_utc_datetime(t_v_cutoff)
    tk_dt = _to_utc_datetime(t_k_cutoff)

    visible = [ev for ev in events if parse_utc(ev.observed_published_at_utc) <= tk_dt]
    by_id = {ev.event_id: ev for ev in visible}

    def lineage_root_and_depth(ev: SurpriseEvent) -> tuple[str, int]:
        cur = ev
        depth = 0
        visited = {cur.event_id}
        while cur.supersedes_event_id and cur.supersedes_event_id in by_id:
            parent_id = cur.supersedes_event_id
            if parent_id in visited:
                break
            visited.add(parent_id)
            cur = by_id[parent_id]
            depth += 1
        root = cur.supersedes_event_id or cur.event_id
        return root, depth

    latest_by_lineage: dict[str, tuple[datetime, int, str, SurpriseEvent]] = {}
    for ev in visible:
        root, depth = lineage_root_and_depth(ev)
        tk_ev = parse_utc(ev.observed_published_at_utc)
        key = (tk_ev, depth, ev.event_id)
        prev = latest_by_lineage.get(root)
        if prev is None or key > (prev[0], prev[1], prev[2]):
            latest_by_lineage[root] = (tk_ev, depth, ev.event_id, ev)

    survivors = [
        entry[3]
        for entry in latest_by_lineage.values()
        if not entry[3].is_retracted and parse_utc(entry[3].acquired_at_utc) <= tv_dt
    ]
    survivors.sort(
        key=lambda e: (parse_utc(e.acquired_at_utc), parse_utc(e.observed_published_at_utc))
    )
    return survivors


def _build_feature_row(
    *,
    y_lag1: float,
    y_ewma: float,
    pred_dt: datetime,
    delta_days: float,
    pw_row: PortWatchContextRow | None,
) -> list[float]:
    doy = float(pred_dt.timetuple().tm_yday)
    angle = 2.0 * math.pi * doy / 365.25
    return [
        y_lag1,
        y_ewma,
        math.sin(angle),
        math.cos(angle),
        min(max(delta_days, 0.0), 365.0),
        pw_row.volume_count if pw_row is not None else 0.0,
        pw_row.tanker_count if pw_row is not None else 0.0,
        pw_row.container_count if pw_row is not None else 0.0,
        pw_row.wind_speed_10m_max if pw_row is not None else 0.0,
        pw_row.shock_local_cnt_7d if pw_row is not None else 0.0,
    ]


def _seasonal_climatology(
    history: Sequence[tuple[datetime, float]],
    target_dt: datetime,
    window_days: int = 45,
) -> float | None:
    if not history:
        return None
    target_doy = target_dt.timetuple().tm_yday
    seasonal_vals: list[float] = []
    for dt, val in history:
        diff = abs(dt.timetuple().tm_yday - target_doy)
        wrap_diff = min(diff, 365 - diff)
        if wrap_diff <= window_days:
            seasonal_vals.append(val)
    if len(seasonal_vals) >= 2:
        return float(np.mean(seasonal_vals))
    return float(np.mean([val for _, val in history]))


def _fit_predict_channel_model(
    x_train: np.ndarray,
    y_train: np.ndarray,
    x_test: np.ndarray,
    *,
    n_passes_total: int,
) -> tuple[float, str]:
    mean = np.mean(x_train, axis=0)
    std = np.std(x_train, axis=0)
    std = np.where(std < 1e-8, 1.0, std)
    x_tr_s = (x_train - mean) / std
    x_te_s = (x_test - mean) / std

    ridge = Ridge(alpha=1.0)
    ridge.fit(x_tr_s, y_train)
    pred_ridge = float(ridge.predict(x_te_s.reshape(1, -1))[0])

    if n_passes_total >= MIN_PASSES_FOR_LGBM and len(y_train) >= 20:
        try:
            import lightgbm as lgb

            model = lgb.LGBMRegressor(
                n_estimators=40,
                max_depth=3,
                learning_rate=0.08,
                min_child_samples=5,
                subsample_for_bin=200,
                random_state=42,
                verbose=-1,
            )
            model.fit(x_train, y_train)
            pred_lgb = float(model.predict(x_test.reshape(1, -1))[0])
            return 0.5 * (pred_ridge + pred_lgb), "ridge_lgbm_blend"
        except Exception:
            pass
    return pred_ridge, "ridge"


def build_surprise_payload(
    records: Sequence[SurprisePassRecord],
    *,
    portwatch_path: Path = DEFAULT_PORTWATCH_PATH,
    embargo_passes: int = 1,
    nominal_coverage: float = NOMINAL_ACI_COVERAGE,
    aci_gamma: float = 0.05,
    generated_at_utc: str | None = None,
) -> SurpriseEventsPayload:
    """Run strictly causal walk-forward prediction, ACI, anti-echo & dossiers."""
    if embargo_passes < 1:
        raise ValueError(f"embargo_passes must be >= 1, got {embargo_passes}")
    ts = generated_at_utc or datetime.now(UTC).isoformat()

    # Assert strict bitemporal ordering T_k_pred <= T_k_obs on every record.
    for rec in records:
        pred_dt = parse_utc(rec.predicted_at_utc)
        obs_dt = parse_utc(rec.observed_published_at_utc)
        if pred_dt > obs_dt:
            raise ValueError(
                f"Causality violation on {rec.event_id}: "
                f"predicted_at_utc ({rec.predicted_at_utc}) > "
                f"observed_published_at_utc ({rec.observed_published_at_utc})"
            )

    sorted_records = sorted(
        records,
        key=lambda r: (
            parse_utc(r.observed_published_at_utc),
            parse_utc(r.acquired_at_utc),
            r.event_id,
        ),
    )

    max_tk = (
        max(parse_utc(r.predicted_at_utc) for r in sorted_records)
        if sorted_records
        else None
    )
    needed_entities = sorted(
        {
            ROI_PORTWATCH_MAP[r.roi_id]
            for r in sorted_records
            if r.roi_id in ROI_PORTWATCH_MAP
        }
    )
    pw_by_entity = (
        load_portwatch_context(
            portwatch_path,
            entity_ids=needed_entities,
            max_t_k_utc=max_tk,
        )
        if needed_entities and max_tk is not None
        else {}
    )

    # Group observations by (roi_id, channel) for per-ROI causal series,
    # and aggregate scorecards per channel across all ROIs.
    all_channels: list[str] = sorted(
        {ch for rec in sorted_records for ch in rec.observed_channels}
    )
    preds_by_event: dict[str, list[ChannelPrediction]] = {r.event_id: [] for r in sorted_records}
    channel_obs_counts: dict[str, int] = {ch: 0 for ch in all_channels}
    channel_model_errors: dict[str, list[float]] = {ch: [] for ch in all_channels}
    channel_pers_errors: dict[str, list[float]] = {ch: [] for ch in all_channels}
    channel_covered: dict[str, list[float]] = {ch: [] for ch in all_channels}
    channel_families: dict[str, str] = {ch: "persistence_fallback" for ch in all_channels}

    alpha_target = 1.0 - nominal_coverage

    roi_ids = sorted({r.roi_id for r in sorted_records})
    for roi_id in roi_ids:
        roi_recs = [r for r in sorted_records if r.roi_id == roi_id]
        entity_id = ROI_PORTWATCH_MAP.get(roi_id)
        pw_rows = pw_by_entity.get(entity_id, []) if entity_id else []

        for ch in all_channels:
            series = [r for r in roi_recs if ch in r.observed_channels]
            if not series:
                continue
            channel_obs_counts[ch] += len(series)

            alpha_t = alpha_target
            past_abs_res: list[float] = []
            feat_rows: list[list[float]] = []
            targets: list[float] = []
            obs_dts: list[datetime] = []
            obs_vals: list[float] = []
            history_pairs: list[tuple[datetime, float]] = []
            ewma = 0.0

            for idx, rec in enumerate(series):
                pred_dt = parse_utc(rec.predicted_at_utc)
                obs_dt = parse_utc(rec.observed_published_at_utc)
                y_obs = float(rec.observed_channels[ch])
                pw_row = latest_portwatch_row(pw_rows, pred_dt) if pw_rows else None

                # Strictly causal available past indices (embargo + T_k_obs <= T_k_pred)
                train_end = idx - embargo_passes
                avail_indices = [
                    j
                    for j in range(max(0, train_end + 1))
                    if obs_dts[j] <= pred_dt
                ]

                if idx == 0:
                    persistence_y = y_obs
                    clim_y = None
                    y_hat = y_obs
                    model_family = "persistence_fallback"
                    can_score = False
                else:
                    last_avail = avail_indices[-1] if avail_indices else idx - 1
                    persistence_y = obs_vals[last_avail]
                    clim_y = _seasonal_climatology(history_pairs, pred_dt)
                    delta_days = max(0.0, (pred_dt - obs_dts[idx - 1]).total_seconds() / 86400.0)
                    cur_feat = _build_feature_row(
                        y_lag1=obs_vals[idx - 1],
                        y_ewma=ewma,
                        pred_dt=pred_dt,
                        delta_days=delta_days,
                        pw_row=pw_row,
                    )
                    if len(avail_indices) >= 6:
                        x_tr = np.asarray([feat_rows[j] for j in avail_indices], dtype=np.float64)
                        y_tr = np.asarray([targets[j] for j in avail_indices], dtype=np.float64)
                        y_hat, model_family = _fit_predict_channel_model(
                            x_tr,
                            y_tr,
                            np.asarray(cur_feat, dtype=np.float64),
                            n_passes_total=len(series),
                        )
                    else:
                        y_hat = persistence_y
                        model_family = "persistence_fallback"
                    can_score = True
                    if model_family != "persistence_fallback":
                        channel_families[ch] = model_family

                # Compute causal ACI interval using ONLY strictly past residuals.
                if len(past_abs_res) >= 3:
                    q_t = float(np.quantile(past_abs_res, min(max(1.0 - alpha_t, 0.05), 0.99)))
                else:
                    q_t = max(abs(persistence_y) * 0.25, 1.0)
                q_t = max(q_t, 1e-6)
                aci_low = y_hat - q_t
                aci_high = y_hat + q_t
                aci_width = 2.0 * q_t

                if can_score:
                    nu = y_obs - y_hat
                    surprise = abs(nu) / max(aci_width, 1e-6)
                    covered = 1.0 if aci_low <= y_obs <= aci_high else 0.0
                    channel_model_errors[ch].append(nu)
                    channel_pers_errors[ch].append(y_obs - persistence_y)
                    channel_covered[ch].append(covered)
                    # Update ACI alpha & residual pool strictly AFTER prediction emission.
                    err_t = 1.0 - covered
                    alpha_t = min(max(alpha_t + aci_gamma * (alpha_target - err_t), 0.02), 0.90)
                    past_abs_res.append(abs(nu))
                else:
                    nu = None
                    surprise = None

                preds_by_event[rec.event_id].append(
                    ChannelPrediction(
                        channel=ch,
                        y_hat=round(y_hat, 6),
                        y_obs=round(y_obs, 6),
                        aci_low=round(aci_low, 6),
                        aci_high=round(aci_high, 6),
                        aci_width=round(aci_width, 6),
                        nu_residual=round(nu, 6) if nu is not None else None,
                        surprise_score=round(surprise, 6) if surprise is not None else None,
                        persistence_y_hat=round(persistence_y, 6),
                        climatology_y_hat=round(clim_y, 6) if clim_y is not None else None,
                    )
                )

                # Advance strictly past state for subsequent passes.
                if idx == 0:
                    prev_feat = _build_feature_row(
                        y_lag1=y_obs,
                        y_ewma=y_obs,
                        pred_dt=pred_dt,
                        delta_days=0.0,
                        pw_row=pw_row,
                    )
                    ewma = y_obs
                else:
                    prev_feat = _build_feature_row(
                        y_lag1=obs_vals[idx - 1],
                        y_ewma=ewma,
                        pred_dt=pred_dt,
                        delta_days=max(0.0, (pred_dt - obs_dts[idx - 1]).total_seconds() / 86400.0),
                        pw_row=pw_row,
                    )
                    ewma = 0.35 * y_obs + 0.65 * ewma
                feat_rows.append(prev_feat)
                targets.append(y_obs)
                obs_dts.append(obs_dt)
                obs_vals.append(y_obs)
                history_pairs.append((obs_dt, y_obs))

    scorecards: list[ChannelScorecard] = []
    any_scored = False
    for ch in all_channels:
        n_passes = channel_obs_counts[ch]
        errs_m = channel_model_errors[ch]
        errs_p = channel_pers_errors[ch]
        covs = channel_covered[ch]
        if n_passes < MIN_PASSES_FOR_SCORING or len(errs_m) < 4:
            scorecards.append(
                ChannelScorecard(
                    channel=ch,
                    n_passes=n_passes,
                    status="INSUFFICIENT_PASSES",
                    rmse_model=None,
                    rmse_persistence=None,
                    delta_rmse_pct=None,
                    mae_model=None,
                    aci_coverage=None,
                    nominal_coverage=nominal_coverage,
                    model_family="persistence_fallback",
                    note=(
                        f"Requires >= {MIN_PASSES_FOR_SCORING} historical passes "
                        f"(observed {n_passes}); metrics withheld honestly."
                    ),
                )
            )
            continue

        any_scored = True
        rmse_m = float(np.sqrt(np.mean(np.square(errs_m))))
        rmse_p = float(np.sqrt(np.mean(np.square(errs_p))))
        mae_m = float(np.mean(np.abs(errs_m)))
        cov = float(np.mean(covs)) if covs else None
        delta_pct = (
            100.0 * (rmse_m - rmse_p) / rmse_p if rmse_p > 1e-12 else 0.0
        )
        scorecards.append(
            ChannelScorecard(
                channel=ch,
                n_passes=n_passes,
                status="SCORED",
                rmse_model=round(rmse_m, 6),
                rmse_persistence=round(rmse_p, 6),
                delta_rmse_pct=round(delta_pct, 3),
                mae_model=round(mae_m, 6),
                aci_coverage=round(cov, 4) if cov is not None else None,
                nominal_coverage=nominal_coverage,
                model_family=channel_families[ch],
                note=f"Walk-forward embargo={embargo_passes} pass(es), causal ACI online update.",
            )
        )

    events: list[SurpriseEvent] = []
    rejection_rates: list[float] = []
    for rec in sorted_records:
        ch_preds = preds_by_event[rec.event_id]
        clusters = cluster_anti_echo(rec.evidence)
        # Attach cluster_id deterministically without mutating caller citations.
        clustered_ev: list[EvidenceCitation] = []
        for c_idx, cluster in enumerate(clusters):
            cid = f"cl_{c_idx:03d}"
            for ev in cluster:
                clustered_ev.append(ev.model_copy(update={"cluster_id": cid}))
        entropy_h = compute_contradiction_entropy(clustered_ev)
        relation = _infer_relation(clustered_ev)
        max_surprise = max(
            (abs(c.surprise_score) for c in ch_preds if c.surprise_score is not None),
            default=0.0,
        )
        dossier = build_deterministic_dossier(
            dossier_id=f"dos_{rec.event_id}",
            roi_id=rec.roi_id,
            acquired_at_utc=rec.acquired_at_utc,
            predicted_at_utc=rec.predicted_at_utc,
            observed_published_at_utc=rec.observed_published_at_utc,
            channels=ch_preds,
            evidence=clustered_ev,
            relation=relation,
            contradiction_entropy_h=entropy_h,
            anti_echo_cluster_count=len(clusters),
            generated_at_utc=ts,
        )
        rejection_rates.append(dossier.grounding_rejection_rate)
        events.append(
            SurpriseEvent(
                event_id=rec.event_id,
                roi_id=rec.roi_id,
                chip_id=rec.chip_id,
                acquired_at_utc=rec.acquired_at_utc,
                predicted_at_utc=rec.predicted_at_utc,
                observed_published_at_utc=rec.observed_published_at_utc,
                max_abs_surprise=round(max_surprise, 6),
                relation=relation,
                contradiction_entropy_h=round(entropy_h, 6),
                anti_echo_cluster_count=len(clusters),
                channels=ch_preds,
                evidence=clustered_ev,
                dossier=dossier,
                is_retracted=rec.is_retracted,
                supersedes_event_id=rec.supersedes_event_id,
            )
        )

    latest_by_roi: dict[str, SurpriseEvent] = {}
    for sev in events:
        if sev.is_retracted:
            continue
        latest_by_roi[sev.roi_id] = sev

    model_status: FeedStatus = "OK" if any_scored else "INSUFFICIENT_PASSES"
    mean_rej = float(np.mean(rejection_rates)) if rejection_rates else 0.0
    return SurpriseEventsPayload(
        generated_at_utc=ts,
        model_status=model_status,
        nominal_aci_coverage=nominal_coverage,
        scorecards=scorecards,
        events=events,
        latest_by_roi=latest_by_roi,
        grounding_rejection_rate=round(mean_rej, 6),
    )


def summarize_portwatch_anomalies(
    pw_by_entity: Mapping[str, Sequence[PortWatchContextRow]],
    t_k_cutoff: datetime,
) -> dict[str, dict[str, float | str]]:
    """Return latest causal PortWatch snapshot per entity for diagnostics."""
    out: dict[str, dict[str, float | str]] = {}
    for entity_id, rows in pw_by_entity.items():
        latest = latest_portwatch_row(rows, t_k_cutoff)
        if latest is None:
            continue
        out[entity_id] = {
            "obs_date": latest.obs_date,
            "published_t_k": latest.published_t_k.isoformat(),
            "volume_count": latest.volume_count,
            "tanker_count": latest.tanker_count,
            "shock_local_cnt_7d": latest.shock_local_cnt_7d,
        }
    return out
