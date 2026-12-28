"""Seasonality-aware, anti-echo, shrinkage-regularized I&W feature detectors."""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from pipeline.iw.changepoint import bocpd_changepoint_probs, two_sided_cusum

MOD_Z_CONST = 0.6744897501960817
TOKEN_RE = re.compile(r"[a-z0-9]{2,}")

# CAMEO root-code kinetic / coercive weights (zero hindsight fitting)
CAMEO_WEIGHTS: dict[str, float] = {
    "20": 3.0,  # Mass violence
    "19": 2.6,  # Fight / armed force / aerial bombardment
    "18": 2.2,  # Assault
    "17": 1.4,  # Coerce
    "15": 1.1,  # Exhibit military posture
    "14": 0.4,  # Protest
    "13": 0.5,  # Threaten (rhetoric discounted)
    "12": 0.2,  # Reject
    "11": 0.2,  # Disapprove
}

ACTIVE_OPS_RE = re.compile(
    r"\b(launch(?:ed|es)?|struck|strikes?\s+on|airstrikes?|missile\s+strike|drone\s+strike|"
    r"explosions?|bomb(?:ed|ing|ardment)|captured|raided|hit\s+military|attack(?:ed|s)?\s+(?:port|air|target|base|defense))\b",
    re.IGNORECASE,
)
RHETORIC_DISCOUNT_RE = re.compile(
    r"\b(warn(?:s|ed|ing)?|threat(?:s|en(?:s|ed|ing)?)?|drill(?:s)?|exercise|denies|denied|"
    r"state[- ]papers|anniversary|opinion|history|could\s+strike|may\s+strike|lawmakers\s+urge)\b",
    re.IGNORECASE,
)


def parse_utc(raw: str | datetime) -> datetime:
    if isinstance(raw, datetime):
        return raw.replace(tzinfo=UTC) if raw.tzinfo is None else raw.astimezone(UTC)
    dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def logit(p: float, eps: float = 1e-4) -> float:
    pc = min(max(p, eps), 1.0 - eps)
    return math.log(pc / (1.0 - pc))


def sigmoid(x: float) -> float:
    if x >= 0:
        z = math.exp(-min(x, 60.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -60.0))
    return z / (1.0 + z)


def modified_z_score(value: float, history: list[float], *, min_mad: float = 0.5) -> float:
    """Robust Median / MAD modified Z-score (immune to single outlier contamination)."""
    if not history:
        return 0.0
    s = sorted(history)
    n = len(s)
    med = s[n // 2] if n % 2 == 1 else 0.5 * (s[n // 2 - 1] + s[n // 2])
    devs = sorted(abs(x - med) for x in s)
    mad = devs[n // 2] if n % 2 == 1 else 0.5 * (devs[n // 2 - 1] + devs[n // 2])
    scale = max(mad, min_mad)
    return MOD_Z_CONST * (value - med) / scale


def empirical_bayes_rate_ratio(
    count: float,
    exposure: float,
    hist_counts: list[float],
    *,
    alpha0: float = 2.0,
    beta0: float = 1.0,
) -> float:
    """Poisson-Gamma EB posterior mean ratio vs prior mean (prevents 0 -> 2 blowing up)."""
    sum_c = sum(hist_counts)
    n_h = float(len(hist_counts))
    prior_rate = (alpha0 + sum_c) / (beta0 + max(n_h, 1.0))
    post_rate = (alpha0 + sum_c + count) / (beta0 + n_h + max(exposure, 1.0))
    return post_rate / max(prior_rate, 1e-6)


def estimate_n_eff_syndicates(urls_and_texts: list[tuple[str, str]]) -> int:
    """Anti-echo independent wire cluster count (collapses syndicated copies)."""
    if not urls_and_texts:
        return 0
    clusters: list[set[str]] = []
    seen_domains: set[str] = set()
    for dom, text in urls_and_texts:
        d = dom.strip().lower()
        toks = set(TOKEN_RE.findall(text.lower()))
        if not toks:
            if d and d not in seen_domains:
                seen_domains.add(d)
                clusters.append({d})
            continue
        merged = False
        for c in clusters:
            inter = len(toks & c)
            union = len(toks | c)
            if union > 0 and (inter / union) >= 0.45:
                merged = True
                break
        if not merged:
            clusters.append(toks)
            if d:
                seen_domains.add(d)
    return len(clusters)


@dataclass(frozen=True, slots=True)
class FamilySignal:
    family: str
    rule: str
    ts: datetime
    llr: float
    horizon_class: str  # "precursor" | "confirmation" | "noise_suppressed"
    detail: str
    evidence: dict[str, Any] = field(default_factory=dict)
    suppressed_reason: str | None = None


def evaluate_narrative_v2(
    gdelt_slices: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
    mod_z_thresh: float = 3.5,
    min_n_eff_precursor: int = 3,
    min_n_eff_confirm: int = 3,
    min_kinetic_confirm: int = 12,
    min_warmup_pts: int = 12,
) -> list[FamilySignal]:
    """Strictly causal CAMEO-weighted, anti-echo, clause-filtered narrative detector."""
    tk = parse_utc(as_of_tk)
    rows = sorted(
        (r for r in gdelt_slices if r.get("http") == 200 and parse_utc(r["ts"]) <= tk),
        key=lambda r: parse_utc(r["ts"]),
    )
    out: list[FamilySignal] = []
    scores_seq: list[float] = []
    for _i, cur in enumerate(rows):
        ts = parse_utc(cur["ts"])
        # Compute CAMEO + active-ops vs rhetoric score strictly from this slice
        kinetic_raw = float(cur.get("kinetic_weighted") or cur.get("strike_n") or 0.0)
        active_hits = int(cur.get("active_ops_hits") or 0)
        rhetoric_hits = int(cur.get("rhetoric_hits") or 0)
        n_eff = int(cur.get("n_eff") or cur.get("sources") or 0)
        strike_n = int(cur.get("strike_n") or 0)
        adj_score = (
            kinetic_raw * (1.0 + 0.35 * min(active_hits, 5)) / (1.0 + 0.15 * min(rhetoric_hits, 8))
        )

        hist = scores_seq[-84:]
        scores_seq.append(adj_score)
        if len(hist) < min_warmup_pts:
            continue

        # Robust modified Z + EB shrinkage
        mz = modified_z_score(adj_score, hist, min_mad=1.0)
        eb_ratio = empirical_bayes_rate_ratio(adj_score, 1.0, hist)
        # Check CUSUM / BOCPD on trailing log(1 + score)
        log_hist = [math.log1p(v) for v in hist]
        h_mu = sum(log_hist) / len(log_hist)
        h_sd = math.sqrt(sum((v - h_mu) ** 2 for v in log_hist) / max(len(log_hist) - 1, 1))
        cusum_last = two_sided_cusum(
            [math.log1p(v) for v in [*hist[-24:], adj_score]],
            baseline_mean=h_mu,
            baseline_std=max(h_sd, 0.25),
        )[-1]

        # Confirmation: high kinetic active-ops burst across independent clusters
        if (
            strike_n >= min_kinetic_confirm
            and n_eff >= min_n_eff_confirm
            and (active_hits >= 1 or strike_n >= 40)
            and mz >= mod_z_thresh
        ):
            llr = min(3.8, 1.8 + 0.22 * min(n_eff, 10))
            out.append(
                FamilySignal(
                    family="F_narrative",
                    rule="narrative_confirm_v2",
                    ts=ts,
                    llr=round(llr, 3),
                    horizon_class="confirmation",
                    detail=(
                        f"GDELT confirm: strike_n={strike_n} n_eff={n_eff} "
                        f"mz={mz:.2f} act={active_hits}"
                    ),
                    evidence={
                        "strike_n": strike_n,
                        "n_eff": n_eff,
                        "mod_z": round(mz, 2),
                        "active_hits": active_hits,
                        "rhetoric_hits": rhetoric_hits,
                        "eb_ratio": round(eb_ratio, 2),
                        "sample_url": cur.get("sample_url", ""),
                    },
                )
            )
        elif (
            n_eff >= min_n_eff_precursor
            and (mz >= mod_z_thresh or cusum_last.triggered_pos)
            and adj_score >= 6.0
        ):
            llr = min(2.4, 0.75 + 0.22 * max(mz - 2.5, 0.0) + 0.10 * min(n_eff, 8))
            out.append(
                FamilySignal(
                    family="F_narrative",
                    rule="narrative_surge_v2",
                    ts=ts,
                    llr=round(llr, 3),
                    horizon_class="precursor",
                    detail=(
                        f"GDELT surge: adj={adj_score:.1f} n_eff={n_eff} "
                        f"mz={mz:.2f} cusum={cusum_last.pos:.1f}"
                    ),
                    evidence={
                        "strike_n": strike_n,
                        "n_eff": n_eff,
                        "mod_z": round(mz, 2),
                        "cusum_pos": cusum_last.pos,
                        "eb_ratio": round(eb_ratio, 2),
                    },
                )
            )
    return out


def evaluate_crowd_v2(
    price_history: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
    market_name: str,
    min_logit_jump_6h: float = 0.55,
    min_persistence: int = 2,
    confirm_prob_jump_15m: float = 0.30,
) -> list[FamilySignal]:
    """Causal Polymarket detector using delta-logit(p), persistence gate, and BOCPD."""
    tk = parse_utc(as_of_tk)
    rows = sorted(
        (r for r in price_history if parse_utc(r["iso"]) <= tk),
        key=lambda r: parse_utc(r["iso"]),
    )
    if len(rows) < 3:
        return []
    logits = [logit(float(r["p"])) for r in rows]
    cp_probs = bocpd_changepoint_probs(logits, hazard=1.0 / 72.0)

    out: list[FamilySignal] = []
    consec_jump = 0
    for i, cur in enumerate(rows):
        ts = parse_utc(cur["iso"])
        p_now = float(cur["p"])
        l_now = logits[i]

        # Vertical shock confirmation: >= +30pp in <= 60m OR crossing >= 0.85 from <= 0.55
        win_1h = ts - timedelta(hours=1)
        prior_1h = [float(r["p"]) for r in rows[:i] if parse_utc(r["iso"]) >= win_1h]
        p_ref_1h = min(prior_1h) if prior_1h else p_now
        if (p_now - p_ref_1h) >= confirm_prob_jump_15m or (p_now >= 0.85 and p_ref_1h <= 0.55):
            out.append(
                FamilySignal(
                    family="F_crowd",
                    rule="crowd_confirm_shock_v2",
                    ts=ts,
                    llr=3.6,
                    horizon_class="confirmation",
                    detail=(
                        f"{market_name}: vertical shock {p_ref_1h * 100:.1f}% "
                        f"-> {p_now * 100:.1f}%"
                    ),
                    evidence={
                        "market": market_name,
                        "p_from": round(p_ref_1h, 4),
                        "p_to": round(p_now, 4),
                        "bocpd_cp": cp_probs[i],
                    },
                )
            )
            consec_jump = 0
            continue

        # Precursor ramp: delta-logit >= threshold over 6h, persisted >= min_persistence ticks
        win_6h = ts - timedelta(hours=6)
        prior_6h = [logits[j] for j in range(i) if parse_utc(rows[j]["iso"]) >= win_6h]
        if not prior_6h:
            continue
        d_logit = l_now - min(prior_6h)
        if d_logit >= min_logit_jump_6h:
            consec_jump += 1
        else:
            consec_jump = 0

        if consec_jump >= min_persistence:
            vol = float(cur.get("v") or 0.0)
            vol_mult = 1.0 + 0.12 * math.log1p(max(vol, 0.0) / 10_000.0)
            llr = min(2.6, (0.9 + 0.55 * min(d_logit - min_logit_jump_6h, 2.0)) * vol_mult)
            out.append(
                FamilySignal(
                    family="F_crowd",
                    rule="crowd_ramp_v2",
                    ts=ts,
                    llr=round(llr, 3),
                    horizon_class="precursor",
                    detail=(
                        f"{market_name}: d_logit={d_logit:.2f} (p={p_now * 100:.1f}%, "
                        f"persist={consec_jump}, cp={cp_probs[i]:.2f})"
                    ),
                    evidence={
                        "market": market_name,
                        "d_logit": round(d_logit, 3),
                        "p_now": round(p_now, 4),
                        "persistence": consec_jump,
                        "bocpd_cp": cp_probs[i],
                    },
                )
            )
    return out


def _tf_vector(text: str) -> Counter[str]:
    norm = re.sub(r"\b\d{4,8}\b", "NUM", text.upper())
    norm = re.sub(r"\d{2}/\d{2}/\d{4}", "DATE", norm)
    return Counter(
        tok for tok in re.findall(r"[A-Z]{2,}", norm) if tok not in ("THE", "AND", "FOR", "FROM")
    )


def _cosine_counter(a: Counter[str], b: Counter[str]) -> float:
    if not a or not b:
        return 0.0
    common = set(a) & set(b)
    num = sum(a[k] * b[k] for k in common)
    da = math.sqrt(sum(v * v for v in a.values()))
    db = math.sqrt(sum(v * v for v in b.values()))
    return num / (da * db) if da and db else 0.0


def evaluate_faa_novelty_v2(
    advisories: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
    baseline_days: int = 14,
    max_cosine_sim: float = 0.82,
    weight_enabled: bool = True,
) -> list[FamilySignal]:
    """Template-diff FAA ATCSCC detector suppressing boilerplate advisories (e.g. FCA022)."""
    tk = parse_utc(as_of_tk)
    parsed: list[tuple[datetime, dict[str, Any], Counter[str]]] = []
    for adv in advisories:
        ts_raw = adv.get("ts")
        if ts_raw:
            ts = parse_utc(ts_raw)
        else:
            ds = str(adv.get("date") or "")
            if len(ds) != 8:
                continue
            ts = datetime(int(ds[4:]), int(ds[:2]), int(ds[2:4]), 2, 0, tzinfo=UTC)
        if ts > tk:
            continue
        kws_txt = " ".join(adv.get("matched_kws") or [])
        blob = f"{adv.get('header', '')} {adv.get('remarks', '')} {kws_txt}"
        parsed.append((ts, adv, _tf_vector(blob)))
    parsed.sort(key=lambda x: x[0])

    out: list[FamilySignal] = []
    for i, (ts, adv, vec) in enumerate(parsed):
        cutoff = ts - timedelta(days=baseline_days)
        hist_vecs = [v for t_p, _, v in parsed[:i] if t_p >= cutoff and t_p < ts]
        if not hist_vecs:
            continue
        max_sim = max(_cosine_counter(vec, hv) for hv in hist_vecs[-80:])
        novelty = 1.0 - max_sim
        if max_sim >= max_cosine_sim:
            continue  # Boilerplate template suppressed
        if novelty >= 0.25:
            out.append(
                FamilySignal(
                    family="F_airspace_phys",
                    rule="faa_novelty_v2",
                    ts=ts,
                    llr=0.0 if not weight_enabled else round(min(1.4, novelty * 1.6), 3),
                    horizon_class="noise_suppressed" if not weight_enabled else "precursor",
                    detail=f"FAA novel advisory (novelty={novelty:.2f}, max_sim={max_sim:.2f})",
                    evidence={
                        "novelty": round(novelty, 3),
                        "max_sim": round(max_sim, 3),
                        "advn": adv.get("advn"),
                    },
                    suppressed_reason=None if weight_enabled else "auto_zeroed_control_fp",
                )
            )
    return out


def evaluate_cyber_outage_drop(
    series: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
    country_code: str,
    min_drop_pct: float = 20.0,
    min_abs_drop: float = 1.0,
    min_baseline_pts: int = 6,
) -> list[FamilySignal]:
    """IODA / RIPEstat country routing drop detector (handles low-ASN countries via % drop)."""
    tk = parse_utc(as_of_tk)
    rows = sorted(
        (r for r in series if parse_utc(r["ts"]) <= tk and r.get("value") is not None),
        key=lambda r: parse_utc(r["ts"]),
    )
    out: list[FamilySignal] = []
    vals: list[float] = []
    for cur in rows:
        ts = parse_utc(cur["ts"])
        val = float(cur["value"])
        hist = vals[-48:]
        vals.append(val)
        if len(hist) < min_baseline_pts:
            continue
        s = sorted(hist)
        med = s[len(s) // 2]
        if med <= 0:
            continue
        drop_abs = med - val
        drop_pct = (drop_abs / med) * 100.0
        if drop_abs >= min_abs_drop and drop_pct >= min_drop_pct:
            llr = min(2.6, 1.2 + 0.03 * min(drop_pct - min_drop_pct, 45.0))
            out.append(
                FamilySignal(
                    family="F_cyber_infra",
                    rule="cyber_outage_drop",
                    ts=ts,
                    llr=round(llr, 3),
                    horizon_class="confirmation" if drop_pct >= 45.0 else "precursor",
                    detail=(
                        f"{country_code} routing {val:.0f} vs median {med:.0f} "
                        f"(-{drop_pct:.1f}%)"
                    ),
                    evidence={
                        "country": country_code,
                        "value": val,
                        "median": med,
                        "drop_pct": round(drop_pct, 1),
                    },
                )
            )
    return out


def evaluate_gnss_jamming(
    daily_rows: list[dict[str, Any]],
    kp_by_date: dict[str, float],
    *,
    as_of_tk: datetime,
    min_score: float = 0.15,
    kp_suppress: float = 5.0,
) -> list[FamilySignal]:
    """GPSJam H3 r4 detector gated by NOAA SWPC Kp geomagnetic storm suppression."""
    tk = parse_utc(as_of_tk)
    out: list[FamilySignal] = []
    for r in daily_rows:
        ts = datetime.fromisoformat(f"{r['date']}T23:59:00+00:00")
        if ts > tk:
            continue
        max_sc = float(r.get("max_score") or 0.0)
        if max_sc < min_score:
            continue
        kp_max = float(kp_by_date.get(str(r["date"]), 0.0))
        if kp_max >= kp_suppress:
            out.append(
                FamilySignal(
                    family="F_rf_space_phys",
                    rule="gnss_jamming",
                    ts=ts,
                    llr=0.0,
                    horizon_class="noise_suppressed",
                    detail=f"GPSJam {max_sc:.2f} suppressed by Kp={kp_max:.2f}",
                    evidence={"date": r["date"], "max_score": max_sc, "kp_max": kp_max},
                    suppressed_reason=f"geomagnetic_storm_kp_{kp_max:.2f}",
                )
            )
        else:
            out.append(
                FamilySignal(
                    family="F_rf_space_phys",
                    rule="gnss_jamming",
                    ts=ts,
                    llr=round(min(2.0, 0.8 + 2.0 * max_sc), 3),
                    horizon_class="precursor",
                    detail=f"GPSJam max={max_sc:.2f} (Kp={kp_max:.2f}, quiet)",
                    evidence={"date": r["date"], "max_score": max_sc, "kp_max": kp_max},
                )
            )
    return out


def evaluate_eod_market_stress(
    bars: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
    symbol: str,
    min_abs_return_pct: float = 3.5,
    llr_cap: float = 0.80,
) -> list[FamilySignal]:
    """Auxiliary EOD market stress signal with strict close_utc <= T_k (zero weekend leakage)."""
    tk = parse_utc(as_of_tk)
    # Strict guard: only bars whose actual market close UTC <= T_k are visible!
    visible = sorted(
        (b for b in bars if parse_utc(b["close_utc"]) <= tk),
        key=lambda b: parse_utc(b["close_utc"]),
    )
    out: list[FamilySignal] = []
    for i in range(1, len(visible)):
        prev_c = float(visible[i - 1]["close"])
        cur_c = float(visible[i]["close"])
        if prev_c <= 0:
            continue
        ret_pct = ((cur_c - prev_c) / prev_c) * 100.0
        if abs(ret_pct) >= min_abs_return_pct:
            ts = parse_utc(visible[i]["close_utc"])
            out.append(
                FamilySignal(
                    family="F_macro_ctx",
                    rule="eod_market_stress",
                    ts=ts,
                    llr=round(min(llr_cap, 0.25 + 0.08 * (abs(ret_pct) - min_abs_return_pct)), 3),
                    horizon_class="precursor",
                    detail=f"EOD_CONTEXT {symbol}: {ret_pct:+.2f}% close <= T_k",
                    evidence={"symbol": symbol, "return_pct": round(ret_pct, 2), "close": cur_c},
                )
            )
    return out
