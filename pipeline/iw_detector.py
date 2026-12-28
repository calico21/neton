"""Strictly causal, zero-lookahead Indications & Warnings (I&W) precursor detector.

Every rule evaluates at cutoff `T_k` using strictly past observations (`ts <= T_k`)
and rolling trailing baselines (`ts < T_eval`) — NEVER peeking into future rows.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any


@dataclass(frozen=True, slots=True)
class IwSignal:
    rule: str
    domain: str
    ts: datetime
    severity: str  # "info" | "elevated" | "high"
    value: float
    baseline: float | None
    detail: str
    evidence: dict[str, Any]


@dataclass(frozen=True, slots=True)
class CompositeAlert:
    level: str  # "ELEVATED_WATCH" | "HIGH_ALERT"
    ts: datetime
    domains: tuple[str, ...]
    signals: tuple[IwSignal, ...]


def _parse_iso(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _mean_std(vals: list[float]) -> tuple[float, float]:
    if not vals:
        return 0.0, 0.0
    mu = sum(vals) / len(vals)
    if len(vals) < 2:
        return mu, 0.0
    var = sum((v - mu) ** 2 for v in vals) / (len(vals) - 1)
    return mu, math.sqrt(var)


def detect_tanker_surge(
    hourly_counts: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
    lookback_hours: int = 72,
    min_baseline_pts: int = 12,
    z_thresh: float = 3.0,
    min_count: int = 6,
) -> list[IwSignal]:
    """Trigger when hourly tanker count >= min_count AND trailing z-score >= z_thresh."""
    tk = as_of_tk.astimezone(UTC)
    rows = sorted(
        (r for r in hourly_counts if _parse_iso(str(r["ts"])) <= tk),
        key=lambda r: _parse_iso(str(r["ts"])),
    )
    out: list[IwSignal] = []
    for i, cur in enumerate(rows):
        ts = _parse_iso(str(cur["ts"]))
        cnt = float(cur.get("count") or 0.0)
        cutoff = ts - timedelta(hours=lookback_hours)
        hist = [
            float(p.get("count") or 0.0)
            for p in rows[:i]
            if _parse_iso(str(p["ts"])) >= cutoff
        ]
        if len(hist) < min_baseline_pts:
            continue
        mu, sd = _mean_std(hist)
        z = (cnt - mu) / (sd if sd > 0.25 else 0.25)
        if cnt >= min_count and z >= z_thresh:
            out.append(
                IwSignal(
                    rule="tanker_surge_alert",
                    domain="aviation_mil",
                    ts=ts,
                    severity="high" if z >= 4.5 else "elevated",
                    value=cnt,
                    baseline=round(mu, 2),
                    detail=f"Tankers={int(cnt)} vs baseline={mu:.2f} (z={z:.2f})",
                    evidence={"z_score": round(z, 2), "baseline_n": len(hist)},
                )
            )
    return out


def detect_fir_traffic_drop(
    hourly_fir_counts: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
    min_baseline_days: int = 3,
    drop_frac: float = 0.45,
) -> list[IwSignal]:
    """Trigger when MUFH commercial count drops >= drop_frac vs same-hour trailing baseline."""
    tk = as_of_tk.astimezone(UTC)
    rows = sorted(
        (r for r in hourly_fir_counts if _parse_iso(str(r["ts"])) <= tk),
        key=lambda r: _parse_iso(str(r["ts"])),
    )
    out: list[IwSignal] = []
    for i, cur in enumerate(rows):
        ts = _parse_iso(str(cur["ts"]))
        cnt = float(cur.get("count") or 0.0)
        same_hr = [
            float(p.get("count") or 0.0)
            for p in rows[:i]
            if _parse_iso(str(p["ts"])).hour == ts.hour
        ]
        if len(same_hr) < min_baseline_days:
            continue
        mu, _ = _mean_std(same_hr)
        if mu >= 5.0 and cnt <= mu * (1.0 - drop_frac):
            pct = (1.0 - cnt / mu) * 100.0
            out.append(
                IwSignal(
                    rule="fir_traffic_drop",
                    domain="aviation_civil",
                    ts=ts,
                    severity="high" if pct >= 70.0 else "elevated",
                    value=cnt,
                    baseline=round(mu, 2),
                    detail=f"FIR traffic {int(cnt)} vs same-hour baseline {mu:.1f} (-{pct:.0f}%)",
                    evidence={"drop_pct": round(pct, 1), "baseline_n": len(same_hr)},
                )
            )
    return out


def detect_narrative_surge(
    gdelt_slices: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
    min_baseline_pts: int = 12,
    z_thresh: float = 3.0,
    min_domains: int = 8,
    min_strike_kw: int = 20,
) -> list[IwSignal]:
    """Trigger when GDELT strike-keyword rate & independent domains spike vs trailing window."""
    tk = as_of_tk.astimezone(UTC)
    rows = sorted(
        (r for r in gdelt_slices if r.get("http") == 200 and _parse_iso(str(r["ts"])) <= tk),
        key=lambda r: _parse_iso(str(r["ts"])),
    )
    out: list[IwSignal] = []
    for i, cur in enumerate(rows):
        ts = _parse_iso(str(cur["ts"]))
        strike_n = float(cur.get("strike_n") or 0.0)
        uniq_dom = int(cur.get("sources") or 0)
        # Strictly past baseline (exclude current slice and any slice within 30m? strictly < ts)
        hist = [float(p.get("strike_n") or 0.0) for p in rows[:i] if _parse_iso(str(p["ts"])) < ts]
        if len(hist) < min_baseline_pts:
            continue
        mu, sd = _mean_std(hist[-72:])
        z = (strike_n - mu) / (sd if sd > 1.0 else 1.0)
        if strike_n >= min_strike_kw and uniq_dom >= min_domains and z >= z_thresh:
            sample_url = ""
            samples = cur.get("sample") or []
            if samples and isinstance(samples[0], dict):
                sample_url = str(samples[0].get("url") or "")
            out.append(
                IwSignal(
                    rule="narrative_surge",
                    domain="narrative",
                    ts=ts,
                    severity="high" if uniq_dom >= 15 else "elevated",
                    value=strike_n,
                    baseline=round(mu, 2),
                    detail=(
                        f"GDELT strike_kw={int(strike_n)} uniq_dom={uniq_dom} "
                        f"vs trailing={mu:.1f} (z={z:.2f})"
                    ),
                    evidence={
                        "z_score": round(z, 2),
                        "unique_domains": uniq_dom,
                        "cuba_n": int(cur.get("cuba_n") or 0),
                        "sample_url": sample_url,
                    },
                )
            )
    return out


def detect_crowd_odds_jump(
    price_history: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
    market_name: str = "us_strike_cuba_dec31",
    window_hours: int = 6,
    jump_pp: float = 0.05,
) -> list[IwSignal]:
    """Trigger when implied probability jumps >= jump_pp (5pp) within window_hours (causal)."""
    tk = as_of_tk.astimezone(UTC)
    rows = sorted(
        (r for r in price_history if _parse_iso(str(r["iso"])) <= tk),
        key=lambda r: _parse_iso(str(r["iso"])),
    )
    out: list[IwSignal] = []
    for i, cur in enumerate(rows):
        ts = _parse_iso(str(cur["iso"]))
        p_now = float(cur["p"])
        win_start = ts - timedelta(hours=window_hours)
        prior = [r for r in rows[:i] if _parse_iso(str(r["iso"])) >= win_start]
        if not prior:
            continue
        p_ref = min(float(r["p"]) for r in prior)
        dp = p_now - p_ref
        if dp >= jump_pp:
            out.append(
                IwSignal(
                    rule="crowd_odds_jump",
                    domain="crowd_odds",
                    ts=ts,
                    severity="high" if dp >= 0.15 else "elevated",
                    value=round(p_now, 4),
                    baseline=round(p_ref, 4),
                    detail=(
                        f"{market_name}: {p_ref * 100:.1f}% -> {p_now * 100:.1f}% "
                        f"(+{dp * 100:.1f}pp in <= {window_hours}h)"
                    ),
                    evidence={"market": market_name, "delta_pp": round(dp * 100, 2)},
                )
            )
    return out


def detect_faa_special_ops(
    advisories: list[dict[str, Any]],
    *,
    as_of_tk: datetime,
) -> list[IwSignal]:
    """Trigger on FAA ATCSCC special ops / deep water reroute advisories."""
    tk = as_of_tk.astimezone(UTC)
    out: list[IwSignal] = []
    for adv in advisories:
        ds = str(adv.get("date") or "")
        if len(ds) != 8:
            continue
        mm, dd, yyyy = int(ds[:2]), int(ds[2:4]), int(ds[4:])
        ts = datetime(yyyy, mm, dd, 2, 0, tzinfo=UTC)
        if ts > tk:
            continue
        kws = [str(k).upper() for k in (adv.get("matched_kws") or [])]
        faa_hits = ("SPECIAL OPERATIONS", "DEEP WATER", "OFFSHORE", "FCA022", "MILITARY")
        if any(k in faa_hits for k in kws):
            out.append(
                IwSignal(
                    rule="faa_special_ops_advisory",
                    domain="airspace_advisory",
                    ts=ts,
                    severity="elevated",
                    value=1.0,
                    baseline=None,
                    detail=f"FAA ATCSCC {ds} #{adv.get('advn')}: {','.join(kws[:4])}",
                    evidence={"date": ds, "advn": adv.get("advn"), "url": adv.get("url")},
                )
            )
    out.sort(key=lambda s: s.ts)
    return out


def compute_composite_iw(
    signals: list[IwSignal],
    *,
    as_of_tk: datetime,
    window_hours: int = 24,
) -> list[CompositeAlert]:
    """Raise ELEVATED_WATCH (>= 2 domains in 24h) or HIGH_ALERT (>= 3 domains in 24h)."""
    tk = as_of_tk.astimezone(UTC)
    ordered = sorted((s for s in signals if s.ts <= tk), key=lambda s: s.ts)
    out: list[CompositeAlert] = []
    last_level: str | None = None
    for i, cur in enumerate(ordered):
        win_start = cur.ts - timedelta(hours=window_hours)
        active = [s for s in ordered[: i + 1] if s.ts >= win_start]
        domains = tuple(sorted({s.domain for s in active}))
        level: str | None = None
        if len(domains) >= 3:
            level = "HIGH_ALERT"
        elif len(domains) >= 2:
            level = "ELEVATED_WATCH"
        if level and level != last_level:
            out.append(
                CompositeAlert(
                    level=level,
                    ts=cur.ts,
                    domains=domains,
                    signals=tuple(active),
                )
            )
            last_level = level
    return out
