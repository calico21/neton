"""Pillar 4 — Causal Pre-T0 Regime Detector & Frozen Leontief v5 Shock Validation.

Strict operating invariants (Neton v5 ULTRA OMNISCIENCE):
- ZERO edits to frozen ``v4.4-freeze-2027`` files, ``leontief_v5.py``, or sibling pillars.
- ZERO reading, fitting, or scoring of ``2026`` rows (``date >= '2026-01-01'``) during
  ``DEV_TRAIN_CV`` (2019-2024) or ``LOCKED_VAL_2025`` (2025) runs. Explicit assertion
  guards verify every loaded table before computation.
- Exact bitemporal publication lags (``T_k``):
    * IMF PortWatch chokepoint transits gated strictly by ``first_tradable_date <= date``.
    * Part B market reactions measured strictly post-``published_t_k_utc`` (events at or
      after ``21:00 UTC`` shift to the next trading session).
    * Trailing 60-day SPY betas computed strictly from ``[idx - 60, idx)``.
    * Forward return targets right-censored to ``NaN`` whenever the forward window
      crosses the active split boundary.
- ZERO Leontief weight tuning: ``data/v5_ultra/leontief_v5_frozen.json`` is loaded
  verbatim and verified against ``spectral_radius_effective <= 0.90``.
- Every DEV/VAL tier trial (``B0``, ``T1``, ``T2``, ``T3``; 8 trials total <= 12 cap) is
  appended immutably to ``v5_experiment_registry`` (Parquet + PostgreSQL).
"""

from __future__ import annotations

import argparse
import bisect
import json
import logging
import math
import subprocess
from collections import defaultdict
from collections.abc import Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import numpy as np
import pyarrow.parquet as pq
from numpy.typing import NDArray
from scipy.special import gammaln, logsumexp
from scipy.stats import rankdata, spearmanr

from pipeline.v5_ultra.contracts import (
    DEV_END_DATE,
    DEV_START_DATE,
    HOLDOUT_END_DATE,
    HOLDOUT_START_DATE,
    VAL_END_DATE,
    VAL_START_DATE,
    SplitName,
    V5TrialRecord,
    append_v5_trial,
    compute_hypothesis_hash,
    next_v5_trial_number,
)
from pipeline.v5_ultra.leontief_v5 import (
    ETF_SYMBOLS,
    MAX_SPECTRAL_RADIUS,
    propagate_shock,
)

logger = logging.getLogger(__name__)

FloatArray = NDArray[np.float64]

PILLAR_ID: Final[str] = "P4_REGIME_LEONTIEF"
DEFAULT_PG_DSN: Final[str] = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
DEFAULT_HAZARD_PANEL: Final[Path] = Path("data/corpus_2020_2026/hazard_panel_v4_2.parquet")
DEFAULT_SUMMARY_OUT: Final[Path] = Path("data/v5_ultra/p4_dev_val_results.json")

TIER_NAMES: Final[tuple[str, ...]] = ("B0", "T1", "T2", "T3")
THEATER_NAMES: Final[tuple[str, ...]] = (
    "baltic",
    "eastern_europe_black_sea",
    "latam_caribbean",
    "middle_east_hormuz",
    "red_sea_suez",
    "taiwan_strait_east_asia",
)

# Fixed, un-tuned model parameters (zero label fitting).
BOCPD_HAZARD: Final[float] = 1.0 / 60.0
BOCPD_MAX_RL: Final[int] = 100
HAWKES_MU: Final[float] = 0.05
HAWKES_ALPHA: Final[float] = 0.55
HAWKES_BETA: Final[float] = 0.30
HMM_P01: Final[float] = 0.03
HMM_P10: Final[float] = 0.18
HMM_MU0: Final[float] = -0.10
HMM_MU1: Final[float] = 1.35
HMM_SD0: Final[float] = 0.95
HMM_SD1: Final[float] = 1.15
PW_STRESS_WINDOW_DAYS: Final[int] = 90
PW_STRESS_MIN_OBS: Final[int] = 30
ALERT_COOLDOWN_DAYS: Final[int] = 7
EXPANDED_EVENT_COOLDOWN_DAYS: Final[int] = 14
LEAD_WINDOW_DAYS: Final[int] = 7
BETA_WINDOW_DAYS: Final[int] = 60
BETA_MIN_OBS: Final[int] = 20
BOOTSTRAP_DRAWS: Final[int] = 2000
BOOTSTRAP_SEED: Final[int] = 20260401

# 9/10 Gate thresholds (frozen).
GATE_PART_A_RECALL_MIN: Final[float] = 0.55
GATE_PART_A_DELTA_PP_MIN: Final[float] = 20.0
GATE_PART_A_P_MAX: Final[float] = 0.05
GATE_PART_B_RANK_IC_MIN: Final[float] = 0.25
GATE_PART_B_P_MAX: Final[float] = 0.01
GATE_PART_B_HIT_RATE_MIN: Final[float] = 0.65
GATE_PART_B_MIN_SHOCKS: Final[int] = 40

THEATER_CENTERS: Final[dict[str, tuple[float, float]]] = {
    "middle_east_hormuz": (26.5, 55.5),
    "red_sea_suez": (20.0, 39.0),
    "eastern_europe_black_sea": (44.0, 33.0),
    "taiwan_strait_east_asia": (24.0, 121.0),
    "latam_caribbean": (12.0, -75.0),
    "baltic": (57.0, 20.0),
}

PW_CHOKEPOINT_TO_THEATER: Final[dict[str, str]] = {
    "Strait of Hormuz": "middle_east_hormuz",
    "Suez Canal": "red_sea_suez",
    "Bab el-Mandeb Strait": "red_sea_suez",
    "Kerch Strait": "eastern_europe_black_sea",
    "Bosporus Strait": "eastern_europe_black_sea",
    "Taiwan Strait": "taiwan_strait_east_asia",
    "Luzon Strait": "taiwan_strait_east_asia",
    "Bohai Strait": "taiwan_strait_east_asia",
    "Panama Canal": "latam_caribbean",
    "Windward Passage": "latam_caribbean",
    "Yucatan Channel": "latam_caribbean",
    "Oresund Strait": "baltic",
    "Dover Strait": "baltic",
}

PW_CHOKEPOINT_TO_LEONTIEF: Final[dict[str, str]] = {
    "Suez Canal": "CHOKE_SUEZ",
    "Bab el-Mandeb Strait": "CHOKE_BAB_EL_MANDEB",
    "Strait of Hormuz": "CHOKE_HORMUZ",
    "Kerch Strait": "CHOKE_BOSPORUS",
    "Bosporus Strait": "CHOKE_BOSPORUS",
    "Taiwan Strait": "CHOKE_TAIWAN_STRAIT",
    "Luzon Strait": "CHOKE_TAIWAN_STRAIT",
    "Bohai Strait": "PORT_KAOHSIUNG",
    "Panama Canal": "CHOKE_PANAMA",
    "Dover Strait": "PORT_ROTTERDAM",
    "Oresund Strait": "CHOKE_DANISH_STRAITS",
    "Makassar Strait": "CHOKE_MALACCA",
    "Mindoro Strait": "CHOKE_MALACCA",
    "Malacca Strait": "CHOKE_MALACCA",
}

LEONTIEF_CHOKEPOINT_COORDS: Final[dict[str, tuple[float, float]]] = {
    "CHOKE_HORMUZ": (26.56, 56.25),
    "CHOKE_BAB_EL_MANDEB": (12.58, 43.33),
    "CHOKE_SUEZ": (30.59, 32.44),
    "CHOKE_MALACCA": (1.43, 102.89),
    "CHOKE_BOSPORUS": (41.12, 29.08),
    "CHOKE_PANAMA": (9.08, -79.68),
    "CHOKE_TAIWAN_STRAIT": (24.50, 119.50),
    "CHOKE_GIBRALTAR": (35.97, -5.50),
    "CHOKE_DANISH_STRAITS": (55.70, 11.10),
}

SEC_8K_TO_LEONTIEF: Final[dict[str, str]] = {
    "energy:CVX": "CORP_CVX",
    "energy:XOM": "CORP_XOM",
    "semis:MU": "CORP_MU",
    "semis:NVDA": "CORP_NVDA",
}

# Exact, frozen tier configurations hashed into hypothesis_hash.
TIER_CONFIGS: Final[dict[str, dict[str, Any]]] = {
    "B0": {
        "tier": "B0",
        "description": "Univariate GDELT volume burst z30 rival baseline",
        "features": ["gdelt_event_burst_z30"],
    },
    "T1": {
        "tier": "T1",
        "description": "Multi-channel online causal BOCPD + Hawkes (neg_goldstein, mcr, bgp)",
        "features": ["neg_goldstein_z30", "material_conflict_ratio_z60", "bgp_pfx_drop_z30"],
        "bocpd_hazard": BOCPD_HAZARD,
        "bocpd_max_rl": BOCPD_MAX_RL,
        "hawkes_params": [HAWKES_MU, HAWKES_ALPHA, HAWKES_BETA],
        "weights": {"bocpd_z": 0.50, "hawkes_z": 0.50},
    },
    "T2": {
        "tier": "T2",
        "description": "T1 + forward-only 2-state sticky EscalationHMM + wiki_burst_z30",
        "features": [
            "neg_goldstein_z30",
            "material_conflict_ratio_z60",
            "bgp_pfx_drop_z30",
            "wiki_burst_z30",
        ],
        "hmm_params": [HMM_P01, HMM_P10, HMM_MU0, HMM_MU1, HMM_SD0, HMM_SD1],
        "weights": {"t1": 0.45, "hmm_z": 0.30, "wiki_z": 0.25},
    },
    "T3": {
        "tier": "T3",
        "description": (
            "T2 + lag-safe IMF PortWatch chokepoint stress z90 (first_tradable_date <= date)"
        ),
        "features": [
            "neg_goldstein_z30",
            "material_conflict_ratio_z60",
            "bgp_pfx_drop_z30",
            "wiki_burst_z30",
            "portwatch_stress_90d",
        ],
        "portwatch_window": PW_STRESS_WINDOW_DAYS,
        "portwatch_min_obs": PW_STRESS_MIN_OBS,
        "weights": {"t2": 0.25, "portwatch_stress_90d": 0.75},
    },
}


def _git_short_commit() -> str:
    try:
        out = subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], text=True).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def _split_bounds(split: SplitName) -> tuple[date, date]:
    if split == "DEV_TRAIN_CV":
        return DEV_START_DATE, DEV_END_DATE
    if split == "LOCKED_VAL_2025":
        return VAL_START_DATE, VAL_END_DATE
    if split == "SEALED_HOLDOUT_2026":
        return HOLDOUT_START_DATE, HOLDOUT_END_DATE
    return HOLDOUT_START_DATE, HOLDOUT_END_DATE


def _assert_no_2026_dates(dates: Sequence[str], *, label: str) -> None:
    """Hard firewall: guarantee zero 2026 rows enter DEV/VAL computation."""
    for d in dates:
        if d[:10] >= HOLDOUT_START_DATE.isoformat():
            raise AssertionError(
                f"2026 holdout leakage detected in {label}: encountered date {d[:10]}"
            )


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r_km = 6371.0
    p1 = math.radians(lat1)
    p2 = math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return float(2.0 * r_km * math.asin(min(1.0, math.sqrt(max(0.0, a)))))


def _safe_float(val: Any) -> float:
    if val is None:
        return float("nan")
    try:
        fv = float(val)
        return fv if math.isfinite(fv) else float("nan")
    except (TypeError, ValueError):
        return float("nan")


def _causal_rolling_zscore(
    vals: FloatArray,
    *,
    window: int = 60,
    min_obs: int = 15,
) -> FloatArray:
    """Strictly causal trailing z-score using only indices ``[max(0, i-window), i)``."""
    n = int(vals.size)
    out = np.full(n, np.nan, dtype=np.float64)
    for i in range(n):
        xi = float(vals[i])
        if not math.isfinite(xi):
            continue
        hist = vals[max(0, i - window) : i]
        hist_f = hist[np.isfinite(hist)]
        if hist_f.size >= min_obs:
            sd = float(np.std(hist_f))
            if sd > 1e-8:
                out[i] = (xi - float(np.mean(hist_f))) / sd
    return out


def causal_online_bocpd(
    x: FloatArray,
    *,
    hazard: float = BOCPD_HAZARD,
    mu0: float = 0.0,
    kappa0: float = 1.0,
    alpha0: float = 1.0,
    beta0: float = 1.0,
    max_rl: int = BOCPD_MAX_RL,
) -> FloatArray:
    """Online Bayesian Changepoint Detection (Adams & MacKay 2007), Student-t predictive.

    Returns ``P(run_length <= 5 | x_{1:t})`` strictly causally at every step ``t``.
    """
    n = int(x.size)
    cp_prob = np.zeros(n, dtype=np.float64)
    mu = np.array([mu0], dtype=np.float64)
    kappa = np.array([kappa0], dtype=np.float64)
    alpha = np.array([alpha0], dtype=np.float64)
    beta = np.array([beta0], dtype=np.float64)
    log_r = np.array([0.0], dtype=np.float64)
    log_h = math.log(hazard)
    log_1mh = math.log(1.0 - hazard)

    for t in range(n):
        xt = float(x[t])
        if not math.isfinite(xt):
            cp_prob[t] = cp_prob[t - 1] if t > 0 else hazard
            continue
        df = 2.0 * alpha
        scale_sq = np.maximum(1e-12, beta * (kappa + 1.0) / (alpha * kappa))
        z_sq = ((xt - mu) ** 2) / (df * scale_sq)
        log_pred = (
            gammaln(0.5 * (df + 1.0))
            - gammaln(0.5 * df)
            - 0.5 * np.log(df * math.pi * scale_sq)
            - 0.5 * (df + 1.0) * np.log1p(z_sq)
        )
        log_growth = log_r + log_pred + log_1mh
        log_cp = float(logsumexp(log_r + log_pred + log_h))
        log_new = np.concatenate((np.array([log_cp]), log_growth))
        log_r = log_new - float(logsumexp(log_new))
        cp_prob[t] = float(np.sum(np.exp(log_r[: min(6, int(log_r.size))])))

        new_mu = (kappa * mu + xt) / (kappa + 1.0)
        new_kappa = kappa + 1.0
        new_alpha = alpha + 0.5
        new_beta = beta + 0.5 * kappa * ((xt - mu) ** 2) / (kappa + 1.0)
        mu = np.concatenate((np.array([mu0]), new_mu))
        kappa = np.concatenate((np.array([kappa0]), new_kappa))
        alpha = np.concatenate((np.array([alpha0]), new_alpha))
        beta = np.concatenate((np.array([beta0]), new_beta))

        if int(log_r.size) > max_rl:
            mu = mu[:max_rl]
            kappa = kappa[:max_rl]
            alpha = alpha[:max_rl]
            beta = beta[:max_rl]
            log_r = log_r[:max_rl]
            log_r = log_r - float(logsumexp(log_r))
    return cp_prob


def causal_hawkes_intensity(
    impulses: FloatArray,
    *,
    mu: float = HAWKES_MU,
    alpha: float = HAWKES_ALPHA,
    beta: float = HAWKES_BETA,
) -> FloatArray:
    """Strictly causal exponential Hawkes self-excitation intensity recursion."""
    n = int(impulses.size)
    lam = np.full(n, mu, dtype=np.float64)
    state = 0.0
    decay = math.exp(-beta)
    for t in range(n):
        v = float(impulses[t])
        imp = max(0.0, v) if math.isfinite(v) else 0.0
        state = state * decay + alpha * imp
        lam[t] = mu + state
    return lam


def causal_escalation_hmm_prob(
    x: FloatArray,
    *,
    p01: float = HMM_P01,
    p10: float = HMM_P10,
    mu0: float = HMM_MU0,
    mu1: float = HMM_MU1,
    sd0: float = HMM_SD0,
    sd1: float = HMM_SD1,
) -> FloatArray:
    """Forward-only 2-state sticky HMM filter returning ``P(ESCALATED | x_{1:t})``."""
    n = int(x.size)
    p1 = np.zeros(n, dtype=np.float64)
    b0, b1 = 0.90, 0.10
    for t in range(n):
        pr0 = b0 * (1.0 - p01) + b1 * p10
        pr1 = b0 * p01 + b1 * (1.0 - p10)
        xt = float(x[t])
        if math.isfinite(xt):
            l0 = -0.5 * ((xt - mu0) / sd0) ** 2 - math.log(sd0)
            l1 = -0.5 * ((xt - mu1) / sd1) ** 2 - math.log(sd1)
            mx = max(l0, l1)
            e0 = pr0 * math.exp(l0 - mx)
            e1 = pr1 * math.exp(l1 - mx)
            denom = e0 + e1
            if denom > 0.0:
                b0, b1 = e0 / denom, e1 / denom
            else:
                b0, b1 = pr0, pr1
        else:
            b0, b1 = pr0, pr1
        p1[t] = b1
    return p1


def _load_frozen_leontief(data_dir: Path) -> dict[str, Any]:
    path = data_dir / "leontief_v5_frozen.json"
    with path.open("r", encoding="utf-8") as fh:
        payload: dict[str, Any] = json.load(fh)
    rho_eff = float(payload["spectral_stats"]["spectral_radius_effective"])
    if rho_eff > MAX_SPECTRAL_RADIUS + 1e-9:
        raise ValueError(f"Frozen Leontief rho_eff={rho_eff} exceeds {MAX_SPECTRAL_RADIUS}")
    return payload


def _load_hazard_panel(
    *,
    allow_2026: bool,
    panel_path: Path = DEFAULT_HAZARD_PANEL,
) -> dict[str, list[dict[str, Any]]]:
    cutoff = "9999-12-31" if allow_2026 else HOLDOUT_START_DATE.isoformat()
    raw_rows = pq.read_table(panel_path).to_pylist()
    by_theater: dict[str, list[dict[str, Any]]] = defaultdict(list)
    seen_dates: list[str] = []
    for r in raw_rows:
        dstr = str(r["date"])[:10]
        if dstr >= cutoff:
            continue
        by_theater[str(r["theater"])].append(r)
        seen_dates.append(dstr)
    if not allow_2026:
        _assert_no_2026_dates(seen_dates, label="hazard_panel_v4_2")
    for th in by_theater:
        by_theater[th].sort(key=lambda row: str(row["date"])[:10])
    return dict(by_theater)


def _load_physical_shocks(
    data_dir: Path,
    *,
    allow_2026: bool,
) -> list[dict[str, Any]]:
    cutoff = "9999-12-31" if allow_2026 else HOLDOUT_START_DATE.isoformat()
    raw_rows = pq.read_table(data_dir / "physical_shocks_2019_2026.parquet").to_pylist()
    out: list[dict[str, Any]] = []
    seen_dates: list[str] = []
    for r in raw_rows:
        pub = str(r.get("published_t_k_utc") or "")[:10]
        ev_d = str(r.get("event_time_utc") or "")[:10]
        if pub >= cutoff or ev_d >= cutoff:
            continue
        out.append(r)
        seen_dates.append(pub)
        seen_dates.append(ev_d)
    if not allow_2026:
        _assert_no_2026_dates(seen_dates, label="physical_shocks_2019_2026")
    return out


def _compute_portwatch_stress_by_theater(
    data_dir: Path,
    by_theater: dict[str, list[dict[str, Any]]],
    *,
    allow_2026: bool,
    perturb_pw: bool = False,
) -> dict[str, dict[str, float]]:
    """Compute strictly lag-safe PortWatch chokepoint stress z-score per theater.

    Uses ``first_tradable_date <= date`` strictly (with optional ``+7d`` extra lag and
    seeded Gaussian noise when ``perturb_pw=True`` for Gate 4 robustness auditing).
    """
    cutoff = "9999-12-31" if allow_2026 else HOLDOUT_START_DATE.isoformat()
    raw_rows = pq.read_table(data_dir / "portwatch_chokepoints_2019_2026.parquet").to_pylist()
    by_cp: dict[str, list[tuple[str, str, float, float]]] = defaultdict(list)
    seen_dates: list[str] = []
    for r in raw_rows:
        pname = str(r.get("portname") or "")
        if pname not in PW_CHOKEPOINT_TO_THEATER:
            continue
        od = str(r.get("obs_date") or "")[:10]
        ftd = str(r.get("first_tradable_date") or "")[:10]
        if od >= cutoff:
            continue
        if not allow_2026:
            seen_dates.append(od)
        by_cp[pname].append(
            (ftd, od, _safe_float(r.get("n_total")), _safe_float(r.get("capacity")))
        )
    if not allow_2026:
        _assert_no_2026_dates(seen_dates, label="portwatch_chokepoints_2019_2026")

    rng = np.random.default_rng(BOOTSTRAP_SEED + 404)
    stress: dict[str, dict[str, float]] = defaultdict(dict)
    for cp in sorted(by_cp):
        items = sorted(by_cp[cp], key=lambda item: item[1])
        th = PW_CHOKEPOINT_TO_THEATER[cp]
        nt_hist: list[float] = []
        cap_hist: list[float] = []
        avail: list[tuple[str, float]] = []
        for ftd, _od, nt, cap in items:
            zs: list[float] = []
            if math.isfinite(nt) and len(nt_hist) >= PW_STRESS_MIN_OBS:
                w = np.asarray(nt_hist[-PW_STRESS_WINDOW_DAYS:], dtype=np.float64)
                sd = float(w.std())
                if sd > 1e-6:
                    zs.append(max(0.0, -(nt - float(w.mean())) / sd))
            if math.isfinite(cap) and len(cap_hist) >= PW_STRESS_MIN_OBS:
                w = np.asarray(cap_hist[-PW_STRESS_WINDOW_DAYS:], dtype=np.float64)
                sd = float(w.std())
                if sd > 1e-6:
                    zs.append(max(0.0, -(cap - float(w.mean())) / sd))
            if zs:
                val = float(max(zs))
                eff_ftd = ftd
                if perturb_pw:
                    val = max(0.0, val + float(rng.normal(0.0, 0.5)))
                    eff_ftd = (date.fromisoformat(ftd) + timedelta(days=7)).isoformat()
                avail.append((eff_ftd, val))
            if math.isfinite(nt):
                nt_hist.append(nt)
            if math.isfinite(cap):
                cap_hist.append(cap)

        avail.sort(key=lambda item: item[0])
        idx = 0
        cur = float("nan")
        for row in by_theater.get(th, []):
            dstr = str(row["date"])[:10]
            while idx < len(avail) and avail[idx][0] <= dstr:
                cur = avail[idx][1]
                idx += 1
            if math.isfinite(cur):
                prev = stress[th].get(dstr, 0.0)
                stress[th][dstr] = max(prev, cur)
    return dict(stress)


def _compute_part_a_scores(
    by_theater: dict[str, list[dict[str, Any]]],
    pw_stress: dict[str, dict[str, float]],
    tier: str,
) -> dict[tuple[str, str], float]:
    """Build strictly causal ``(theater, date) -> score`` map for the requested tier."""
    if tier not in TIER_NAMES:
        raise ValueError(f"Unknown Pillar 4 tier: {tier!r} (expected one of {TIER_NAMES})")
    scores: dict[tuple[str, str], float] = {}
    for th in THEATER_NAMES:
        rows = by_theater.get(th, [])
        if not rows:
            continue
        dates = [str(r["date"])[:10] for r in rows]
        g_z = np.asarray([_safe_float(r.get("gdelt_event_burst_z30")) for r in rows])
        if tier == "B0":
            for d, v in zip(dates, g_z, strict=True):
                scores[(th, d)] = float(v)
            continue

        ng_z = np.asarray([_safe_float(r.get("neg_goldstein_z30")) for r in rows])
        mcr = np.asarray([_safe_float(r.get("material_conflict_ratio")) for r in rows])
        mcr_z = _causal_rolling_zscore(mcr, window=60, min_obs=15)
        bgp_z = np.asarray([_safe_float(r.get("bgp_pfx_drop_z30")) for r in rows])

        stack = np.vstack(
            [np.clip(ng_z, -3.0, 5.0), np.clip(mcr_z, -3.0, 5.0), np.clip(bgp_z, -3.0, 5.0)]
        )
        fin = np.isfinite(stack)
        cnt = np.sum(fin, axis=0)
        obs = np.where(
            cnt > 0,
            np.sum(np.where(fin, stack, 0.0), axis=0) / np.maximum(cnt, 1),
            np.nan,
        ).astype(np.float64)

        imp_stack = np.vstack(
            [
                np.maximum(0.0, np.nan_to_num(ng_z, nan=0.0) - 0.5),
                np.maximum(0.0, np.nan_to_num(mcr_z, nan=0.0) - 0.5),
                np.maximum(0.0, np.nan_to_num(bgp_z, nan=0.0) - 0.5),
            ]
        )
        bocpd_p = causal_online_bocpd(obs)
        hawkes_l = causal_hawkes_intensity(np.max(imp_stack, axis=0))
        bz = np.nan_to_num(_causal_rolling_zscore(bocpd_p, window=90, min_obs=20), nan=0.0)
        hz_s = np.nan_to_num(_causal_rolling_zscore(hawkes_l, window=90, min_obs=20), nan=0.0)
        t1_score = 0.50 * bz + 0.50 * hz_s
        if tier == "T1":
            for d, v in zip(dates, t1_score, strict=True):
                scores[(th, d)] = float(v)
            continue

        hmm_p = causal_escalation_hmm_prob(obs)
        hmm_z = np.nan_to_num(_causal_rolling_zscore(hmm_p, window=90, min_obs=20), nan=0.0)
        wiki_raw = np.asarray([_safe_float(r.get("wiki_burst_z30")) for r in rows])
        wiki_z = np.clip(np.nan_to_num(wiki_raw, nan=0.0), -2.0, 6.0)
        t2_score = 0.45 * t1_score + 0.30 * hmm_z + 0.25 * wiki_z
        if tier == "T2":
            for d, v in zip(dates, t2_score, strict=True):
                scores[(th, d)] = float(v)
            continue

        pw_vec = np.asarray([pw_stress.get(th, {}).get(d, 0.0) for d in dates], dtype=np.float64)
        # Do NOT double-z-score pw_vec (it is already a causal 90d trailing drop z-score).
        t3_score = 0.25 * t2_score + 0.75 * pw_vec
        for d, v in zip(dates, t3_score, strict=True):
            scores[(th, d)] = float(v)
    return scores


def _map_shock_to_theater(row: dict[str, Any]) -> str | None:
    th = str(row.get("theater_or_node") or "")
    if th in THEATER_CENTERS:
        return th
    low = (th + " " + str(row.get("description") or "")).lower()
    keyword_map: tuple[tuple[tuple[str, ...], str], ...] = (
        (("hormuz", "persian gulf", "iran", "oman"), "middle_east_hormuz"),
        (("suez", "bab el-mandeb", "red sea", "yemen", "houthi", "egypt"), "red_sea_suez"),
        (
            ("kerch", "bosporus", "black sea", "ukraine", "russia", "odesa", "crimea"),
            "eastern_europe_black_sea",
        ),
        (
            ("taiwan", "luzon", "bohai", "bis", "semiconductor", "china", "japan", "korea"),
            "taiwan_strait_east_asia",
        ),
        (
            ("panama", "caribbean", "windward", "yucatan", "mona passage", "venezuela", "colombia"),
            "latam_caribbean",
        ),
        (("baltic", "oresund", "danish", "nord stream", "dover"), "baltic"),
    )
    for keys, tname in keyword_map:
        if any(k in low for k in keys):
            return tname
    lat = _safe_float(row.get("lat"))
    lon = _safe_float(row.get("lon"))
    if math.isfinite(lat) and math.isfinite(lon):
        best_th, best_dist = min(
            ((tname, _haversine_km(lat, lon, c[0], c[1])) for tname, c in THEATER_CENTERS.items()),
            key=lambda item: item[1],
        )
        if best_dist <= 2000.0:
            return best_th
    return None


def _dedup_theater_episodes(
    pairs: set[tuple[str, date]],
    *,
    cooldown_days: int = EXPANDED_EVENT_COOLDOWN_DAYS,
) -> list[tuple[str, date]]:
    by_th: dict[str, list[date]] = defaultdict(list)
    for th, d0 in pairs:
        by_th[th].append(d0)
    out: list[tuple[str, date]] = []
    for th in sorted(by_th):
        last: date | None = None
        for d0 in sorted(by_th[th]):
            if last is None or (d0 - last).days >= cooldown_days:
                out.append((th, d0))
                last = d0
    return out


def _calibrate_dev_threshold(
    score_map: dict[tuple[str, str], float],
    by_theater: dict[str, list[dict[str, Any]]],
    dev_onsets: Sequence[tuple[str, date]],
    *,
    fa_budget_per_tm: float,
) -> float:
    start_s = "2020-01-01"
    end_s = DEV_END_DATE.isoformat()
    n_months = len(THEATER_NAMES) * ((DEV_END_DATE - date(2020, 1, 1)).days + 1) / 30.4375
    onset_win = {
        (th, (d0 - timedelta(days=k)).isoformat())
        for th, d0 in dev_onsets
        for k in range(1, LEAD_WINDOW_DAYS + 1)
    }
    bg_vals: list[float] = []
    for th in THEATER_NAMES:
        for r in by_theater.get(th, []):
            ds = str(r["date"])[:10]
            if not (start_s <= ds <= end_s) or (th, ds) in onset_win:
                continue
            v = score_map.get((th, ds), float("nan"))
            if math.isfinite(v):
                bg_vals.append(v)
    if not bg_vals:
        return 1.0
    cands = np.quantile(np.asarray(bg_vals, dtype=np.float64), np.linspace(0.50, 0.999, 250))
    chosen = float(cands[-1])
    for c_raw in cands:
        c = float(c_raw)
        fas = 0
        for th in THEATER_NAMES:
            last_fa: date | None = None
            for r in by_theater.get(th, []):
                ds = str(r["date"])[:10]
                if not (start_s <= ds <= end_s) or (th, ds) in onset_win:
                    continue
                v = score_map.get((th, ds), float("nan"))
                if not math.isfinite(v) or v < c:
                    continue
                d_obj = date.fromisoformat(ds)
                if last_fa is None or (d_obj - last_fa).days >= ALERT_COOLDOWN_DAYS:
                    fas += 1
                    last_fa = d_obj
        if fas / n_months <= fa_budget_per_tm:
            chosen = c
            break
    return chosen


def _score_part_a_events(
    score_map: dict[tuple[str, str], float],
    by_theater: dict[str, list[dict[str, Any]]],
    events: Sequence[tuple[str, date]],
    *,
    start_d: date,
    end_d: date,
    threshold: float,
) -> dict[str, Any]:
    start_s = start_d.isoformat()
    end_s = end_d.isoformat()
    months_per_theater = ((end_d - start_d).days + 1) / 30.4375
    onset_win = {
        (th, (d0 - timedelta(days=k)).isoformat())
        for th, d0 in events
        for k in range(1, LEAD_WINDOW_DAYS + 1)
    }

    per_theater_fa: dict[str, float] = {}
    for th in THEATER_NAMES:
        fas = 0
        last_fa: date | None = None
        for r in by_theater.get(th, []):
            ds = str(r["date"])[:10]
            if not (start_s <= ds <= end_s) or (th, ds) in onset_win:
                continue
            v = score_map.get((th, ds), float("nan"))
            if not math.isfinite(v) or v < threshold:
                continue
            d_obj = date.fromisoformat(ds)
            if last_fa is None or (d_obj - last_fa).days >= ALERT_COOLDOWN_DAYS:
                fas += 1
                last_fa = d_obj
        per_theater_fa[th] = round(fas / max(months_per_theater, 1e-6), 4)

    hit_flags: list[int] = []
    event_months: list[str] = []
    leads: list[int] = []
    for th, d0 in events:
        hit_lead: int | None = None
        for k in range(LEAD_WINDOW_DAYS, 0, -1):
            v = score_map.get((th, (d0 - timedelta(days=k)).isoformat()), float("nan"))
            if math.isfinite(v) and v >= threshold:
                hit_lead = k
                break
        hit_flags.append(1 if hit_lead is not None else 0)
        event_months.append(d0.isoformat()[:7])
        if hit_lead is not None:
            leads.append(hit_lead)

    n_events = len(events)
    n_hits = int(sum(hit_flags))
    recall = (n_hits / n_events) if n_events > 0 else float("nan")
    fa_per_tm = float(sum(per_theater_fa.values()) / len(THEATER_NAMES))
    med_lead = float(np.median(leads)) if leads else float("nan")
    return {
        "n_events": n_events,
        "n_hits": n_hits,
        "recall_at_1fa_tm": round(recall, 6) if math.isfinite(recall) else None,
        "fa_per_tm": round(fa_per_tm, 4),
        "median_lead_days": round(med_lead, 2) if math.isfinite(med_lead) else None,
        "threshold": round(threshold, 6),
        "per_theater_fa_per_tm": per_theater_fa,
        "_hit_flags": hit_flags,
        "_event_months": event_months,
    }


def _month_block_bootstrap_delta_p(
    hits_tier: Sequence[int],
    hits_base: Sequence[int],
    months: Sequence[str],
    *,
    n_boot: int = BOOTSTRAP_DRAWS,
    seed: int = BOOTSTRAP_SEED,
) -> float | None:
    """One-sided calendar-month block-bootstrap p-value for ``recall(tier) > recall(base)``."""
    n = len(hits_tier)
    if n == 0 or n != len(hits_base) or n != len(months):
        return None
    by_month: dict[str, list[int]] = defaultdict(list)
    for i, m in enumerate(months):
        by_month[m].append(i)
    month_keys = sorted(by_month)
    if len(month_keys) < 2:
        return None
    diffs = np.asarray(hits_tier, dtype=np.float64) - np.asarray(hits_base, dtype=np.float64)
    month_sums = np.asarray([float(diffs[by_month[m]].sum()) for m in month_keys], dtype=np.float64)
    month_cnts = np.asarray([float(len(by_month[m])) for m in month_keys], dtype=np.float64)
    rng = np.random.default_rng(seed)
    n_m = len(month_keys)
    le_zero = 0
    for _ in range(n_boot):
        idx = rng.integers(0, n_m, size=n_m)
        denom = float(month_cnts[idx].sum())
        delta = float(month_sums[idx].sum()) / denom if denom > 0.0 else 0.0
        if delta <= 0.0:
            le_zero += 1
    return float((le_zero + 1) / (n_boot + 1))


def _evaluate_part_a(
    split: SplitName,
    tier: str,
    *,
    by_theater: dict[str, list[dict[str, Any]]],
    shocks: list[dict[str, Any]],
    pw_stress: dict[str, dict[str, float]],
    fa_budget_per_tm: float,
) -> dict[str, Any]:
    start_d, end_d = _split_bounds(split)
    eff_start_d = max(start_d, date(2020, 1, 1))

    primary_all = [
        (str(r["theater_or_node"]), date.fromisoformat(str(r["event_time_utc"])[:10]))
        for r in shocks
        if r.get("source") == "primary_onset_exact_utc"
        and str(r.get("theater_or_node")) in THEATER_CENTERS
    ]
    dev_primary = [(th, d) for th, d in primary_all if date(2020, 1, 1) <= d <= DEV_END_DATE]
    split_primary = [(th, d) for th, d in primary_all if eff_start_d <= d <= end_d]

    expanded_sources = {
        "asam_maritime_attack",
        "portwatch_disruption_db",
        "portwatch_structural_drop",
        "federal_register_bis_ofac",
    }
    exp_pairs: set[tuple[str, date]] = set()
    for r in shocks:
        if r.get("source") not in expanded_sources:
            continue
        th = _map_shock_to_theater(r)
        if th is None:
            continue
        d0 = date.fromisoformat(str(r["event_time_utc"])[:10])
        if date(2020, 1, 8) <= d0 <= end_d:
            exp_pairs.add((th, d0))
    exp_episodes = _dedup_theater_episodes(exp_pairs, cooldown_days=EXPANDED_EVENT_COOLDOWN_DAYS)
    split_expanded = [(th, d) for th, d in exp_episodes if eff_start_d <= d <= end_d]

    tier_scores = _compute_part_a_scores(by_theater, pw_stress, tier)
    b0_scores = tier_scores if tier == "B0" else _compute_part_a_scores(by_theater, pw_stress, "B0")

    thr_tier = _calibrate_dev_threshold(
        tier_scores, by_theater, dev_primary, fa_budget_per_tm=fa_budget_per_tm
    )
    thr_b0 = (
        thr_tier
        if tier == "B0"
        else _calibrate_dev_threshold(
            b0_scores, by_theater, dev_primary, fa_budget_per_tm=fa_budget_per_tm
        )
    )

    def _run_bench(events: list[tuple[str, date]]) -> dict[str, Any]:
        res_t = _score_part_a_events(
            tier_scores, by_theater, events, start_d=eff_start_d, end_d=end_d, threshold=thr_tier
        )
        res_b = _score_part_a_events(
            b0_scores, by_theater, events, start_d=eff_start_d, end_d=end_d, threshold=thr_b0
        )
        rec_t = res_t["recall_at_1fa_tm"]
        rec_b = res_b["recall_at_1fa_tm"]
        delta_pp = (
            round((float(rec_t) - float(rec_b)) * 100.0, 2)
            if rec_t is not None and rec_b is not None
            else None
        )
        p_val = (
            0.5
            if tier == "B0"
            else _month_block_bootstrap_delta_p(
                res_t["_hit_flags"], res_b["_hit_flags"], res_t["_event_months"]
            )
        )
        res_t.pop("_hit_flags", None)
        res_t.pop("_event_months", None)
        res_t["baseline_b0_recall"] = rec_b
        res_t["delta_recall_pp_vs_gdelt"] = delta_pp
        res_t["delta_recall_bootstrap_p"] = round(p_val, 6) if p_val is not None else None
        return res_t

    primary_res = _run_bench(split_primary)
    expanded_res = _run_bench(split_expanded)

    p_rec = primary_res["recall_at_1fa_tm"]
    p_dpp = primary_res["delta_recall_pp_vs_gdelt"]
    p_pval = primary_res["delta_recall_bootstrap_p"]
    passed_a = bool(
        p_rec is not None
        and p_dpp is not None
        and p_pval is not None
        and p_rec >= GATE_PART_A_RECALL_MIN
        and p_dpp >= GATE_PART_A_DELTA_PP_MIN
        and p_pval < GATE_PART_A_P_MAX
    )
    return {
        "primary_onset_exact_utc": primary_res,
        "expanded_physical_disruptions": expanded_res,
        "dev_calibrated_threshold": round(thr_tier, 6),
        "fa_budget_per_tm": fa_budget_per_tm,
        "passed_part_a_gate": passed_a,
    }


def _map_shock_to_leontief_node(row: dict[str, Any]) -> str | None:
    """Deterministic zero-tuning mapping from verified physical shock to Leontief v5 node."""
    src = str(row.get("source") or "")
    th = str(row.get("theater_or_node") or "")
    desc = str(row.get("description") or "").lower()

    if src == "primary_onset_exact_utc":
        if "suez" in desc or "ever given" in desc:
            return "CHOKE_SUEZ"
        if any(k in desc for k in ("houthi", "galaxy leader", "red sea", "bab el-mandeb")):
            return "CHOKE_BAB_EL_MANDEB"
        if any(k in desc for k in ("bis", "export control", "semiconductor")):
            return "REG_US_BIS"
        if any(k in desc for k in ("nord stream", "balticconnector")) or th == "baltic":
            return "CHOKE_DANISH_STRAITS"
        if any(k in desc for k in ("grain", "kerch", "odesa", "black sea")) or (
            th == "eastern_europe_black_sea"
        ):
            return "CHOKE_BOSPORUS"
        if "taiwan" in desc or th == "taiwan_strait_east_asia":
            return "CHOKE_TAIWAN_STRAIT"
        if "panama" in desc or th == "latam_caribbean":
            return "CHOKE_PANAMA"
        if th == "middle_east_hormuz":
            return "CHOKE_HORMUZ"
        if th == "red_sea_suez":
            return "CHOKE_BAB_EL_MANDEB"
        return None

    if src == "portwatch_structural_drop":
        return PW_CHOKEPOINT_TO_LEONTIEF.get(th)

    if src == "portwatch_disruption_db":
        for kw, node in (
            ("suez", "CHOKE_SUEZ"),
            ("panama", "CHOKE_PANAMA"),
            ("hormuz", "CHOKE_HORMUZ"),
            ("taiwan", "CHOKE_TAIWAN_STRAIT"),
            ("malacca", "CHOKE_MALACCA"),
            ("singapore", "PORT_SINGAPORE"),
            ("bab el-mandeb", "CHOKE_BAB_EL_MANDEB"),
            ("red sea", "CHOKE_BAB_EL_MANDEB"),
            ("bosporus", "CHOKE_BOSPORUS"),
            ("black sea", "CHOKE_BOSPORUS"),
            ("rotterdam", "PORT_ROTTERDAM"),
            ("kaohsiung", "PORT_KAOHSIUNG"),
            ("gibraltar", "CHOKE_GIBRALTAR"),
        ):
            if kw in desc or kw in th.lower():
                return node
        return None

    if src == "federal_register_bis_ofac":
        if th == "global_semis_bis":
            return "REG_US_BIS"
        if th == "global_energy_ofac":
            return "REG_SANCTIONS_ENERGY"
        return None

    if src == "sec_8k_supply_shock":
        return SEC_8K_TO_LEONTIEF.get(th)

    if src == "asam_maritime_attack":
        if str(row.get("severity") or "") not in ("CRITICAL", "HIGH"):
            return None
        lat = _safe_float(row.get("lat"))
        lon = _safe_float(row.get("lon"))
        if not (math.isfinite(lat) and math.isfinite(lon)):
            return None
        best_node, best_dist = min(
            (
                (node, _haversine_km(lat, lon, c[0], c[1]))
                for node, c in LEONTIEF_CHOKEPOINT_COORDS.items()
            ),
            key=lambda item: item[1],
        )
        return best_node if best_dist <= 150.0 else None

    return None


def _load_market_arrays(
    data_dir: Path,
    *,
    allow_2026: bool,
    censor_through: date,
) -> tuple[list[str], dict[str, FloatArray], dict[str, FloatArray], dict[str, FloatArray]]:
    cutoff = "9999-12-31" if allow_2026 else HOLDOUT_START_DATE.isoformat()
    raw_rows = pq.read_table(data_dir / "market_micro_2019_2026.parquet").to_pylist()
    filtered: list[dict[str, Any]] = []
    seen_dates: list[str] = []
    for r in raw_rows:
        dstr = str(r["date"])[:10]
        if dstr >= cutoff:
            continue
        filtered.append(r)
        if not allow_2026:
            seen_dates.append(dstr)
    if not allow_2026:
        _assert_no_2026_dates(seen_dates, label="market_micro_2019_2026")

    dates_all = sorted({str(r["date"])[:10] for r in filtered})
    d2i = {d: i for i, d in enumerate(dates_all)}
    n = len(dates_all)
    sym_r1 = {s: np.full(n, np.nan, dtype=np.float64) for s in ETF_SYMBOLS}
    sym_f1 = {s: np.full(n, np.nan, dtype=np.float64) for s in ETF_SYMBOLS}
    sym_f5 = {s: np.full(n, np.nan, dtype=np.float64) for s in ETF_SYMBOLS}
    for r in filtered:
        s = str(r.get("symbol") or "")
        if s not in sym_r1:
            continue
        i = d2i[str(r["date"])[:10]]
        sym_r1[s][i] = _safe_float(r.get("ret_1d"))
        sym_f1[s][i] = _safe_float(r.get("fwd_ret_1d"))
        sym_f5[s][i] = _safe_float(r.get("fwd_ret_5d"))

    # Strict right-censoring at active split boundary (including incomplete 1s/gains!).
    max_allowed_f1 = censor_through - timedelta(days=1)
    max_allowed_f5 = censor_through - timedelta(days=7)
    for i, dstr in enumerate(dates_all):
        d_obj = date.fromisoformat(dstr)
        if d_obj > max_allowed_f1:
            for s in ETF_SYMBOLS:
                sym_f1[s][i] = float("nan")
        if d_obj > max_allowed_f5:
            for s in ETF_SYMBOLS:
                sym_f5[s][i] = float("nan")
    return dates_all, sym_r1, sym_f1, sym_f5


def _trailing_spy_beta(
    spy_r1: FloatArray,
    etf_r1: FloatArray,
    idx: int,
    *,
    window: int = BETA_WINDOW_DAYS,
    min_obs: int = BETA_MIN_OBS,
) -> float:
    lo = max(0, idx - window)
    x = spy_r1[lo:idx]
    y = etf_r1[lo:idx]
    m = np.isfinite(x) & np.isfinite(y)
    if int(m.sum()) < min_obs:
        return float("nan")
    vx = float(np.var(x[m]))
    if vx < 1e-12:
        return float("nan")
    return float(np.cov(y[m], x[m], ddof=0)[0, 1] / vx)


def _event_clustered_spearman_p(
    events: Sequence[list[tuple[float, float]]],
    *,
    n_boot: int = BOOTSTRAP_DRAWS,
    seed: int = BOOTSTRAP_SEED + 7,
) -> float | None:
    """One-sided event-clustered bootstrap p-value for pooled cross-sectional Rank IC > 0."""
    n_ev = len(events)
    if n_ev < 5:
        return None
    rng = np.random.default_rng(seed)
    # Pre-concatenate into flat arrays with event offsets for fast resampling.
    ev_lens = np.asarray([len(ev) for ev in events], dtype=np.int64)
    ev_x = [np.asarray([p[0] for p in ev], dtype=np.float64) for ev in events]
    ev_y = [np.asarray([p[1] for p in ev], dtype=np.float64) for ev in events]
    # Fast exact Spearman via rankdata + Pearson correlation (avoids scipy overhead per draw).
    # Note: for zero-variance degenerate draws we count <= 0.
    le_zero = 0
    same_len = bool(np.all(ev_lens == ev_lens[0]))
    if same_len:
        mat_x = np.vstack(ev_x)
        mat_y = np.vstack(ev_y)
        for _ in range(n_boot):
            draw = rng.integers(0, n_ev, size=n_ev)
            xs = mat_x[draw].ravel()
            ys = mat_y[draw].ravel()
            rx = rankdata(xs, method="average")
            ry = rankdata(ys, method="average")
            rx -= rx.mean()
            ry -= ry.mean()
            denom = float(math.sqrt(float(np.dot(rx, rx)) * float(np.dot(ry, ry))))
            if denom < 1e-12 or float(np.dot(rx, ry)) <= 0.0:
                le_zero += 1
    else:
        for _ in range(n_boot):
            draw = rng.integers(0, n_ev, size=n_ev)
            xs = np.concatenate([ev_x[i] for i in draw])
            ys = np.concatenate([ev_y[i] for i in draw])
            rx = rankdata(xs, method="average")
            ry = rankdata(ys, method="average")
            rx -= rx.mean()
            ry -= ry.mean()
            denom = float(math.sqrt(float(np.dot(rx, rx)) * float(np.dot(ry, ry))))
            if denom < 1e-12 or float(np.dot(rx, ry)) <= 0.0:
                le_zero += 1
    return float((le_zero + 1) / (n_boot + 1))


def _summarize_shock_cohort(
    records: Sequence[dict[str, Any]],
    *,
    drop_top_shocks: int = 0,
) -> dict[str, Any]:
    active = list(records)
    if drop_top_shocks > 0 and len(active) > drop_top_shocks:
        active.sort(key=lambda r: abs(float(r["q5_q1_spread_bps"])), reverse=True)
        active = active[drop_top_shocks:]
    if not active:
        return {
            "n_shocks": 0,
            "n_pairs": 0,
            "rank_ic": None,
            "rank_ic_nonzero_dx": None,
            "mean_event_rank_ic": None,
            "event_clustered_p": None,
            "top_vs_bottom_quintile_hit_rate": None,
            "q5_minus_q1_mean_bps": None,
            "q5_minus_q1_median_bps": None,
        }
    pair_lists: list[list[tuple[float, float]]] = [r["pairs"] for r in active]
    xs = np.asarray([p[0] for pl in pair_lists for p in pl], dtype=np.float64)
    ys = np.asarray([p[1] for pl in pair_lists for p in pl], dtype=np.float64)
    nz_mask = np.abs(xs) > 1e-6
    rho_all = float(spearmanr(xs, ys)[0]) if xs.size >= 10 and np.std(xs) > 1e-12 else float("nan")
    rho_nz = (
        float(spearmanr(xs[nz_mask], ys[nz_mask])[0])
        if int(nz_mask.sum()) >= 10 and np.std(xs[nz_mask]) > 1e-12
        else float("nan")
    )
    ev_ics = [float(r["event_ic"]) for r in active if math.isfinite(float(r["event_ic"]))]
    spreads = [float(r["q5_q1_spread_bps"]) for r in active]
    hits = sum(1 for sp in spreads if sp > 0.0)
    p_cl = _event_clustered_spearman_p(pair_lists)
    return {
        "n_shocks": len(active),
        "n_pairs": int(xs.size),
        "rank_ic": round(rho_all, 6) if math.isfinite(rho_all) else None,
        "rank_ic_nonzero_dx": round(rho_nz, 6) if math.isfinite(rho_nz) else None,
        "mean_event_rank_ic": round(float(np.mean(ev_ics)), 6) if ev_ics else None,
        "event_clustered_p": round(p_cl, 6) if p_cl is not None else None,
        "top_vs_bottom_quintile_hit_rate": round(hits / len(active), 6),
        "q5_hits": hits,
        "q5_minus_q1_mean_bps": round(float(np.mean(spreads)), 2),
        "q5_minus_q1_median_bps": round(float(np.median(spreads)), 2),
    }


def _evaluate_part_b(
    split: SplitName,
    *,
    data_dir: Path,
    shocks: list[dict[str, Any]],
    allow_2026: bool,
    drop_top_shocks: int,
) -> dict[str, Any]:
    leo = _load_frozen_leontief(data_dir)
    start_d, end_d = _split_bounds(split)
    censor_through = HOLDOUT_END_DATE if allow_2026 else end_d
    dates_all, sym_r1, sym_f1, sym_f5 = _load_market_arrays(
        data_dir, allow_2026=allow_2026, censor_through=censor_through
    )

    prop_cache: dict[str, dict[str, float]] = {}

    def _get_etf_dx(node: str) -> dict[str, float]:
        if node not in prop_cache:
            res = propagate_shock(node, magnitude=1.0)
            prop_cache[node] = {str(k): float(v) for k, v in res["etf_delta_x"].items()}
        return prop_cache[node]

    def _next_trading_idx(pub_iso: str) -> int | None:
        dstr = pub_iso[:10]
        tstr = pub_iso[11:16] if len(pub_iso) >= 16 else "00:00"
        idx = bisect.bisect_left(dates_all, dstr)
        if idx < len(dates_all) and dates_all[idx] == dstr and tstr >= "21:00":
            idx += 1
        return idx if idx < len(dates_all) else None

    horizons_out: dict[str, Any] = {}
    for horizon in (1, 5):
        fwd_map = sym_f1 if horizon == 1 else sym_f5
        spy_fwd = fwd_map["SPY"]
        ev_records: list[dict[str, Any]] = []
        for r in shocks:
            pub_iso = str(r.get("published_t_k_utc") or "")
            pub_date = date.fromisoformat(pub_iso[:10])
            if not (start_d <= pub_date <= end_d):
                continue
            node = _map_shock_to_leontief_node(r)
            if node is None:
                continue
            idx = _next_trading_idx(pub_iso)
            if idx is None:
                continue
            sf = float(spy_fwd[idx])
            if not math.isfinite(sf):
                continue
            dx_map = _get_etf_dx(node)
            pairs: list[tuple[float, float]] = []
            for s in ETF_SYMBOLS:
                if s == "SPY":
                    continue
                dx = float(dx_map.get(s, 0.0))
                fr = float(fwd_map[s][idx])
                beta = _trailing_spy_beta(sym_r1["SPY"], sym_r1[s], idx)
                if math.isfinite(dx) and math.isfinite(fr) and math.isfinite(beta):
                    pairs.append((dx, fr - beta * sf))
            if len(pairs) < 10:
                continue
            pairs_sorted = sorted(pairs, key=lambda t: t[0])
            k = max(2, len(pairs_sorted) // 5)
            bot = float(np.mean([t[1] for t in pairs_sorted[:k]]))
            top = float(np.mean([t[1] for t in pairs_sorted[-k:]]))
            px = np.asarray([t[0] for t in pairs], dtype=np.float64)
            py = np.asarray([t[1] for t in pairs], dtype=np.float64)
            ev_ic = float(spearmanr(px, py)[0]) if np.std(px) > 1e-12 else float("nan")
            ev_records.append(
                {
                    "source": str(r.get("source") or ""),
                    "event_id": str(r.get("event_id") or ""),
                    "node": node,
                    "published_date": pub_date.isoformat(),
                    "event_ic": ev_ic,
                    "q5_q1_spread_bps": (top - bot) * 1e4,
                    "pairs": pairs,
                }
            )

        all_summary = _summarize_shock_cohort(ev_records, drop_top_shocks=drop_top_shocks)
        core_recs = [
            e
            for e in ev_records
            if e["source"]
            in ("primary_onset_exact_utc", "portwatch_structural_drop", "portwatch_disruption_db")
        ]
        core_summary = _summarize_shock_cohort(core_recs, drop_top_shocks=drop_top_shocks)
        strata: dict[str, Any] = {}
        for key, sources in (
            ("primary_onset", {"primary_onset_exact_utc"}),
            ("portwatch", {"portwatch_structural_drop", "portwatch_disruption_db"}),
            ("portwatch_structural_drop", {"portwatch_structural_drop"}),
            ("portwatch_disruption_db", {"portwatch_disruption_db"}),
            ("bis_ofac", {"federal_register_bis_ofac"}),
            ("asam", {"asam_maritime_attack"}),
            ("sec_8k", {"sec_8k_supply_shock"}),
        ):
            sub = [e for e in ev_records if e["source"] in sources]
            strata[key] = _summarize_shock_cohort(sub, drop_top_shocks=0)

        horizons_out[f"fwd_{horizon}d"] = {
            "all_shocks": all_summary,
            "physical_core": core_summary,
            "stratified_by_source": strata,
        }

    h5_core = horizons_out["fwd_5d"]["physical_core"]
    ic = h5_core.get("rank_ic")
    pcl = h5_core.get("event_clustered_p")
    hr = h5_core.get("top_vs_bottom_quintile_hit_rate")
    n_sh = int(h5_core.get("n_shocks") or 0)
    passed_b = bool(
        ic is not None
        and pcl is not None
        and hr is not None
        and n_sh >= GATE_PART_B_MIN_SHOCKS
        and float(ic) >= GATE_PART_B_RANK_IC_MIN
        and float(pcl) < GATE_PART_B_P_MAX
        and float(hr) >= GATE_PART_B_HIT_RATE_MIN
    )
    return {
        "graph_hash": str(leo["graph_hash"]),
        "spectral_radius_effective": float(leo["spectral_stats"]["spectral_radius_effective"]),
        "n_entities": len(leo["nodes"]),
        "n_edges": len(leo["edges"]),
        "drop_top_shocks": drop_top_shocks,
        "horizons": horizons_out,
        "passed_part_b_gate": passed_b,
    }


def evaluate_pillar4(
    split: SplitName,
    tier: str,
    *,
    data_dir: Path = Path("data/v5_ultra"),
    fa_budget_per_tm: float = 1.0,
    perturb_pw: bool = False,
    drop_top_shocks: int = 0,
) -> dict[str, Any]:
    """Deterministic Pillar 4 evaluator used by DEV/VAL escalation and Wave 3 certification.

    For ``split in ("DEV_TRAIN_CV", "LOCKED_VAL_2025")``, strictly enforces zero reads of
    any ``2026`` row (``date >= '2026-01-01'``).
    """
    if tier not in TIER_NAMES:
        raise ValueError(f"Unsupported tier {tier!r}; expected one of {TIER_NAMES}")
    allow_2026 = split in ("SEALED_HOLDOUT_2026", "GAUNTLET")

    by_theater = _load_hazard_panel(allow_2026=allow_2026)
    shocks = _load_physical_shocks(data_dir, allow_2026=allow_2026)
    pw_stress = _compute_portwatch_stress_by_theater(
        data_dir, by_theater, allow_2026=allow_2026, perturb_pw=perturb_pw
    )

    part_a = _evaluate_part_a(
        split,
        tier,
        by_theater=by_theater,
        shocks=shocks,
        pw_stress=pw_stress,
        fa_budget_per_tm=fa_budget_per_tm,
    )
    part_b = _evaluate_part_b(
        split,
        data_dir=data_dir,
        shocks=shocks,
        allow_2026=allow_2026,
        drop_top_shocks=drop_top_shocks,
    )

    hyp_payload = {
        "pillar": PILLAR_ID,
        "tier_config": TIER_CONFIGS[tier],
        "fa_budget_per_tm": fa_budget_per_tm,
        "leontief_graph_hash": part_b["graph_hash"],
        "lead_window_days": LEAD_WINDOW_DAYS,
        "beta_window_days": BETA_WINDOW_DAYS,
    }
    hyp_hash = compute_hypothesis_hash(hyp_payload)

    passed_a = bool(part_a["passed_part_a_gate"])
    passed_b = bool(part_b["passed_part_b_gate"])
    return {
        "pillar": PILLAR_ID,
        "split": split,
        "tier": tier,
        "hypothesis_hash": hyp_hash,
        "allow_2026": allow_2026,
        "perturb_pw": perturb_pw,
        "drop_top_shocks": drop_top_shocks,
        "part_a": part_a,
        "part_b": part_b,
        "passed_part_a": passed_a,
        "passed_part_b": passed_b,
        "passed_9_of_10": passed_a and passed_b,
        "generated_at_utc": datetime.now(UTC).isoformat(),
    }


def run_dev_val_suite(
    *,
    data_dir: Path = Path("data/v5_ultra"),
    summary_out: Path = DEFAULT_SUMMARY_OUT,
    dsn: str | None = DEFAULT_PG_DSN,
    register: bool = True,
) -> dict[str, Any]:
    """Run B0/T1/T2/T3 on DEV_TRAIN_CV & LOCKED_VAL_2025 (zero 2026 access) and log trials."""
    git_commit = _git_short_commit()
    results_by_split: dict[str, dict[str, Any]] = {"DEV_TRAIN_CV": {}, "LOCKED_VAL_2025": {}}
    trial_keys: list[str] = []

    for split in ("DEV_TRAIN_CV", "LOCKED_VAL_2025"):
        by_theater = _load_hazard_panel(allow_2026=False)
        shocks = _load_physical_shocks(data_dir, allow_2026=False)
        pw_stress = _compute_portwatch_stress_by_theater(
            data_dir, by_theater, allow_2026=False, perturb_pw=False
        )
        part_b_cached = _evaluate_part_b(
            split,
            data_dir=data_dir,
            shocks=shocks,
            allow_2026=False,
            drop_top_shocks=0,
        )
        for tier in TIER_NAMES:
            part_a = _evaluate_part_a(
                split,
                tier,
                by_theater=by_theater,
                shocks=shocks,
                pw_stress=pw_stress,
                fa_budget_per_tm=1.0,
            )
            hyp_hash = compute_hypothesis_hash(
                {
                    "pillar": PILLAR_ID,
                    "tier_config": TIER_CONFIGS[tier],
                    "fa_budget_per_tm": 1.0,
                    "leontief_graph_hash": part_b_cached["graph_hash"],
                    "lead_window_days": LEAD_WINDOW_DAYS,
                    "beta_window_days": BETA_WINDOW_DAYS,
                }
            )
            passed_a = bool(part_a["passed_part_a_gate"])
            passed_b = bool(part_b_cached["passed_part_b_gate"])
            res: dict[str, Any] = {
                "pillar": PILLAR_ID,
                "split": split,
                "tier": tier,
                "hypothesis_hash": hyp_hash,
                "allow_2026": False,
                "perturb_pw": False,
                "drop_top_shocks": 0,
                "part_a": part_a,
                "part_b": part_b_cached,
                "passed_part_a": passed_a,
                "passed_part_b": passed_b,
                "passed_9_of_10": passed_a and passed_b,
                "generated_at_utc": datetime.now(UTC).isoformat(),
            }
            results_by_split[split][tier] = res
            if register:
                n_obs = int(res["part_a"]["primary_onset_exact_utc"]["n_events"]) + int(
                    res["part_b"]["horizons"]["fwd_5d"]["all_shocks"]["n_shocks"]
                )
                n_eff = float(res["part_b"]["horizons"]["fwd_5d"]["physical_core"]["n_shocks"])
                exp_key = f"v5_p4_{split.lower()}_{tier.lower()}_{res['hypothesis_hash'][:8]}"
                rec = V5TrialRecord(
                    experiment_key=exp_key,
                    pillar="P4_REGIME_LEONTIEF",
                    tier=tier,
                    hypothesis_hash=res["hypothesis_hash"],
                    git_commit=git_commit,
                    split=split,
                    n_obs=n_obs,
                    n_eff=n_eff,
                    n_trials_cum=next_v5_trial_number(dsn=dsn),
                    metrics_json={
                        "part_a_primary": res["part_a"]["primary_onset_exact_utc"],
                        "part_a_expanded": res["part_a"]["expanded_physical_disruptions"],
                        "part_b_fwd5_core": res["part_b"]["horizons"]["fwd_5d"]["physical_core"],
                        "part_b_fwd5_all": res["part_b"]["horizons"]["fwd_5d"]["all_shocks"],
                        "passed_part_a": res["passed_part_a"],
                        "passed_part_b": res["passed_part_b"],
                    },
                    passed_9_of_10=bool(res["passed_9_of_10"]),
                    status="EVALUATED_NO_2026",
                )
                append_v5_trial(rec, dsn=dsn)
                trial_keys.append(exp_key)

    # Select winning tier strictly on DEV_TRAIN_CV primary + expanded recall (never VAL/2026!).
    def _dev_rank_key(t: str) -> tuple[float, float]:
        pa = results_by_split["DEV_TRAIN_CV"][t]["part_a"]
        rec_p = float(pa["primary_onset_exact_utc"]["recall_at_1fa_tm"] or 0.0)
        rec_e = float(pa["expanded_physical_disruptions"]["recall_at_1fa_tm"] or 0.0)
        return (rec_p, rec_e)

    winning_tier = max(TIER_NAMES, key=_dev_rank_key)
    win_dev = results_by_split["DEV_TRAIN_CV"][winning_tier]
    win_val = results_by_split["LOCKED_VAL_2025"][winning_tier]
    payload: dict[str, Any] = {
        "pillar": PILLAR_ID,
        "git_commit": git_commit,
        "zero_2026_enforced": True,
        "winning_tier": winning_tier,
        "winning_selection_rule": (
            "max DEV_TRAIN_CV (primary_recall, expanded_recall) @ <=1.0 FA/TM"
        ),
        "hypothesis_hash": win_dev["hypothesis_hash"],
        "dev_calibrated_threshold": win_dev["part_a"]["dev_calibrated_threshold"],
        "leontief_graph_hash": win_dev["part_b"]["graph_hash"],
        "winning_dev_passed_9_of_10": bool(win_dev["passed_9_of_10"]),
        "winning_val_passed_9_of_10": bool(win_val["passed_9_of_10"]),
        "registered_trial_keys": trial_keys,
        "results": results_by_split,
        "generated_at_utc": datetime.now(UTC).isoformat(),
    }
    summary_out.parent.mkdir(parents=True, exist_ok=True)
    summary_out.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
    return payload


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Neton v5 ULTRA Pillar 4 runner")
    parser.add_argument("--data-dir", type=Path, default=Path("data/v5_ultra"))
    parser.add_argument("--summary-out", type=Path, default=DEFAULT_SUMMARY_OUT)
    parser.add_argument("--pg-dsn", type=str, default=DEFAULT_PG_DSN)
    parser.add_argument("--no-register", action="store_true")
    return parser.parse_args()


if __name__ == "__main__":
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = _parse_args()
    out = run_dev_val_suite(
        data_dir=args.data_dir,
        summary_out=args.summary_out,
        dsn=None if args.no_register else args.pg_dsn,
        register=not args.no_register,
    )
    print(f"Winning tier: {out['winning_tier']} (hash={out['hypothesis_hash']})")
    for sp in ("DEV_TRAIN_CV", "LOCKED_VAL_2025"):
        print(f"\n=== {sp} ===")
        for tr in TIER_NAMES:
            pa = out["results"][sp][tr]["part_a"]
            p = pa["primary_onset_exact_utc"]
            e = pa["expanded_physical_disruptions"]
            print(
                f"  {tr}: P_rec={p['recall_at_1fa_tm']} ({p['n_hits']}/{p['n_events']}, "
                f"FA={p['fa_per_tm']}, dpp={p['delta_recall_pp_vs_gdelt']}, "
                f"p={p['delta_recall_bootstrap_p']}, lead={p['median_lead_days']}d) | "
                f"E_rec={e['recall_at_1fa_tm']} ({e['n_hits']}/{e['n_events']}, "
                f"dpp={e['delta_recall_pp_vs_gdelt']}, p={e['delta_recall_bootstrap_p']})"
            )
    pb = out["results"]["DEV_TRAIN_CV"][out["winning_tier"]]["part_b"]["horizons"]["fwd_5d"]
    print(f"\nPart B DEV fwd_5d core: {pb['physical_core']}")
    print(f"Part B DEV fwd_5d all : {pb['all_shocks']}")
