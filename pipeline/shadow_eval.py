"""Immutable read-only paper-trading & market-edge ledger (`shadow_eval`).

Strictly research & shadow tracking only:
- Zero live orders, zero wallet signing, zero broker/exchange execution.
- Treats Polymarket strictly as a read-only probability sensor.
- Stores immutable Parquet + DuckDB artifacts under `data/shadow_eval/` without
  mutating live Postgres tables (`events`, `fusion_alerts`, `verdicts`).
- Enforces `t_k + latency_minutes` fill timing (zero contemporaneous fill / lookahead).
- Suppresses Sharpe/Sortino with `INSUFFICIENT_SAMPLE` when `n_resolved < 30`.
- v4 institutional upgrades: episode cooldown deduplication, `futures_roll_bps`,
  `SUPPLY_SHOCK_SPREAD` Leontief hedged basket book, fractional Kelly sizing, and
  closed-loop rolling BSS source reliability updates.
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pyarrow as pa
import pyarrow.parquet as pq

from pipeline.signals.connectors._common import USER_AGENT, as_utc

logger = logging.getLogger(__name__)

DEFAULT_WATCHLIST_PATH = Path("data/configs/shadow_watchlist.json")
DEFAULT_SHADOW_DIR = Path("data/shadow_eval")
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
DEFAULT_MIN_P_MATERIALIZE_BUILDUP = 0.50

# Explicit (canonical_theater -> primary instrument) whitelist for live shadow books.
# Prevents CONUS US H3 cells, Ireland, or unmapped dynamic cells from opening BZ=F!
CANONICAL_THEATER_INSTRUMENT_MAP: dict[str, str] = {
    "middle_east_hormuz": "BZ=F",
    "red_sea_suez": "BZ=F",
    "eastern_europe_black_sea": "TTF=F",
    "taiwan_strait_east_asia": "SMH",
    "latam_caribbean": "CL=F",
    "baltic": "TTF=F",
}

_THEATER_ALIAS_TOKENS: tuple[tuple[str, str], ...] = (
    ("hormuz", "middle_east_hormuz"),
    ("iran", "middle_east_hormuz"),
    ("persian_gulf", "middle_east_hormuz"),
    ("middle_east", "middle_east_hormuz"),
    ("bab_el_mandeb", "red_sea_suez"),
    ("red_sea", "red_sea_suez"),
    ("suez", "red_sea_suez"),
    ("hodeidah", "red_sea_suez"),
    ("ukraine", "eastern_europe_black_sea"),
    ("black_sea", "eastern_europe_black_sea"),
    ("crimea", "eastern_europe_black_sea"),
    ("eastern_europe", "eastern_europe_black_sea"),
    ("taiwan", "taiwan_strait_east_asia"),
    ("east_asia", "taiwan_strait_east_asia"),
    ("south_china_sea", "taiwan_strait_east_asia"),
    ("cuba", "latam_caribbean"),
    ("havana", "latam_caribbean"),
    ("mufh", "latam_caribbean"),
    ("venezuela", "latam_caribbean"),
    ("caribbean", "latam_caribbean"),
    ("latam", "latam_caribbean"),
    ("baltic", "baltic"),
    ("nordic", "baltic"),
)


def resolve_canonical_theater(aoi_id: str, *, name: str = "") -> str | None:
    """Map an ``aoi_id`` (and optional human name) to a whitelisted canonical theater.

    Returns ``None`` for CONUS US H3 cells, Ireland, or any unmapped dynamic cell so
    ``BUILDUP_LONG`` and ``SUPPLY_SHOCK_SPREAD`` never open spurious macro trades.
    """
    raw_aoi = str(aoi_id or "").strip().lower()
    raw_name = str(name or "").strip().lower()
    if raw_aoi in CANONICAL_THEATER_INSTRUMENT_MAP:
        return raw_aoi
    hay = f"{raw_aoi} {raw_name}"
    # Explicit geographic veto: never map US CONUS or Ireland dynamic cells to oil/gas theaters.
    if raw_aoi.startswith("dyn:") and not any(tok in raw_name for tok, _ in _THEATER_ALIAS_TOKENS):
        return None
    for tok, theater in _THEATER_ALIAS_TOKENS:
        if tok in hay:
            return theater
    return None


def resolve_theater_instrument(canonical_theater: str | None) -> str | None:
    """Return the locked instrument symbol for a whitelisted canonical theater."""
    if not canonical_theater:
        return None
    return CANONICAL_THEATER_INSTRUMENT_MAP.get(canonical_theater)


def check_buildup_cooldown(
    canonical_theater: str,
    book: str,
    instrument: str,
    t_k: datetime,
    existing_trades: Sequence[Mapping[str, Any]],
    *,
    cooldown_hours: float = 72.0,
) -> tuple[bool, str]:
    """Enforce true elapsed ``>= cooldown_hours`` per ``(canonical_theater, book, instrument)``."""
    tk_dt = as_utc(t_k)
    cooldown = timedelta(hours=float(cooldown_hours))
    for row in existing_trades:
        if str(row.get("status") or "") == "INVALID_CONUS_FILTER":
            continue
        if str(row.get("book") or "") != book:
            continue
        row_sym = str(row.get("symbol") or "")
        if row_sym != instrument and book != "SUPPLY_SHOCK_SPREAD":
            continue
        row_th = str(row.get("canonical_theater") or "") or (
            resolve_canonical_theater(str(row.get("aoi_id") or "")) or ""
        )
        if row_th != canonical_theater:
            continue
        row_tk = _parse_iso_utc(row.get("t_k"))
        if row_tk is not None and abs((tk_dt - row_tk).total_seconds()) < cooldown.total_seconds():
            return False, "COOLDOWN_ACTIVE"
    return True, "OK"


def load_watchlist(path: Path = DEFAULT_WATCHLIST_PATH) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8")))


def round_trip_cost_bps(
    assumptions: dict[str, Any],
    *,
    futures_roll_bps: float = 0.0,
) -> float:
    """Compute total round-trip execution friction in basis points.

    Defaults ``futures_roll_bps=0.0`` to preserve Phase 4 parity (20.0 bps baseline).
    """
    roll = float(futures_roll_bps)
    if roll == 0.0 and "futures_roll_bps" in assumptions:
        roll = float(assumptions.get("futures_roll_bps") or 0.0)
    return (
        float(assumptions.get("spread_bps", 8.0))
        + float(assumptions.get("fee_bps", 5.0))
        + float(assumptions.get("slippage_bps", 7.0))
        + roll
    )


def check_fade_bluff_eligibility(
    snapshot: dict[str, Any],
    assumptions: dict[str, Any],
) -> tuple[bool, str]:
    """Check strict eligibility rules for the segregated `FADE_BLUFF` shadow book."""
    if str(snapshot.get("escalation_level") or "") != "DEADLINE_NO_EXECUTION":
        return False, "NOT_DEADLINE_NO_EXECUTION"
    if str(snapshot.get("data_coverage_tag") or "") == "INSUFFICIENT_PHYSICAL_DATA":
        return False, "BLOCKED_INSUFFICIENT_PHYSICAL_DATA"
    rhet = float(snapshot.get("rhetoric_score") or 0.0)
    if rhet < float(assumptions.get("rhetoric_min_fade_bluff", 0.45)):
        return False, "RHETORIC_BELOW_THRESHOLD"
    ent = snapshot.get("anti_echo_entropy")
    max_ent = float(assumptions.get("anti_echo_entropy_max_fade_bluff", 0.65))
    if ent is not None and float(ent) > max_ent:
        return False, "HIGH_ENTROPY_NOT_ECHO"
    edge = snapshot.get("edge_vs_market")
    if edge is None:
        return False, "NO_POLYMARKET_SENSOR_EDGE"
    min_edge = round_trip_cost_bps(assumptions) / 10000.0 + float(
        assumptions.get("safety_margin_prob", 0.04)
    )
    if abs(float(edge)) <= min_edge:
        return False, "EDGE_BELOW_COST_PLUS_MARGIN"
    return True, "ELIGIBLE"


def check_buildup_long_eligibility(
    snapshot: dict[str, Any],
    *,
    min_p_materialize: float = DEFAULT_MIN_P_MATERIALIZE_BUILDUP,
    require_canonical_theater: bool = False,
) -> tuple[bool, str]:
    """Check strict eligibility rules for the segregated `BUILDUP_LONG` shadow book."""
    esc = str(snapshot.get("escalation_level") or "")
    n_dom = int(snapshot.get("voting_domains_active") or 0)
    if esc not in ("L3_HIGH", "L4_CONFIRMED"):
        return False, "NOT_L3_OR_L4"
    if n_dom < 2:
        return False, "FEWER_THAN_2_PHYSICAL_DOMAINS"
    if (
        "p_materialize" in snapshot
        and snapshot.get("p_materialize") is not None
        and float(snapshot["p_materialize"]) < float(min_p_materialize)
    ):
        return False, "P_MATERIALIZE_BELOW_THRESHOLD"
    if require_canonical_theater:
        canon = snapshot.get("canonical_theater") or resolve_canonical_theater(
            str(snapshot.get("aoi_id") or ""),
            name=str(snapshot.get("name") or ""),
        )
        if not canon or resolve_theater_instrument(str(canon)) is None:
            return False, "NON_CANONICAL_THEATER"
    return True, "ELIGIBLE"


def check_supply_shock_spread_eligibility(
    snapshot: dict[str, Any],
    leontief_delta_x: Mapping[str, float] | None,
) -> tuple[bool, str]:
    """Check eligibility for the segregated `SUPPLY_SHOCK_SPREAD` relative-value book.

    Requires physical confirmation (never `INSUFFICIENT_PHYSICAL_DATA`), at least 2
    active physical voting domains, and non-trivial two-sided or differentiated
    Leontief ``delta_x`` impact dispersion across graph nodes.
    """
    if str(snapshot.get("data_coverage_tag") or "") == "INSUFFICIENT_PHYSICAL_DATA":
        return False, "BLOCKED_INSUFFICIENT_PHYSICAL_DATA"
    if int(snapshot.get("voting_domains_active") or 0) < 2:
        return False, "FEWER_THAN_2_PHYSICAL_DOMAINS"
    if not leontief_delta_x:
        return False, "EMPTY_LEONTIEF_DELTA_X"
    vals = [float(v) for v in leontief_delta_x.values() if math.isfinite(float(v))]
    if len(vals) < 2:
        return False, "INSUFFICIENT_BASKET_DISPERSION"
    spread = max(vals) - min(vals)
    if spread < 0.05:
        return False, "LEONTIEF_SPREAD_BELOW_THRESHOLD"
    return True, "ELIGIBLE"


def check_vol_regime_long_eligibility(
    snapshot: Mapping[str, Any],
    *,
    ovx_expansion_pred: float,
    ovx_model_promoted: bool = False,
    threshold: float = 0.25,
) -> tuple[bool, str]:
    """Check strict eligibility for a volatility-regime long shadow entry.

    Gates on explicit promotion status (``ovx_model_promoted=True``), physical
    data sufficiency, and the predicted log volatility expansion exceeding
    ``threshold``.
    """
    if not ovx_model_promoted:
        return False, "MODEL_NOT_PROMOTED"
    if str(snapshot.get("data_coverage_tag") or "") == "INSUFFICIENT_PHYSICAL_DATA":
        return False, "BLOCKED_INSUFFICIENT_PHYSICAL_DATA"
    if not math.isfinite(float(ovx_expansion_pred)):
        return False, "NON_FINITE_PREDICTION"
    if float(ovx_expansion_pred) >= float(threshold):
        return True, "ELIGIBLE"
    return False, "PREDICTION_BELOW_THRESHOLD"


def volatility_targeted_kelly_size(
    p_win: float,
    win_loss_ratio: float,
    realized_vol_ann: float,
    *,
    target_vol_ann: float = 0.10,
    kelly_fraction: float = 0.25,
    max_weight: float = 0.25,
    max_loss_cap: float = 0.02,
) -> float:
    """Compute volatility-targeted fractional Kelly position weight in ``[0, max_weight]``.

    Formula:
        ``f_kelly = max(0.0, p_win - (1 - p_win) / max(1e-6, win_loss_ratio)) * kelly_fraction``
        ``vol_scale = target_vol_ann / max(0.05, realized_vol_ann)``
        ``weight = clip(f_kelly * vol_scale, 0.0, max_weight)``

    Risk-cap note (``max_loss_cap``):
        ``max_loss_cap`` (default ``0.02``, i.e. 2% portfolio loss cap) documents the
        per-trade hard-stop loss budget paired with this weight. Callers enforcing
        a portfolio-level hard stop should bound each trade's net P&L by
        ``max(-max_loss_cap, weight * trade_net_return)`` (or equivalently apply a
        stop distance of ``max_loss_cap / weight``) so that ``position * 1.0`` loss
        exposure respects the hard stop cap without collapsing ``max_weight``.
        Passing ``max_loss_cap <= 0.0`` disables risk budget and returns ``0.0``.
    """
    if not (
        math.isfinite(p_win)
        and math.isfinite(win_loss_ratio)
        and math.isfinite(realized_vol_ann)
        and math.isfinite(target_vol_ann)
        and math.isfinite(kelly_fraction)
        and math.isfinite(max_weight)
        and math.isfinite(max_loss_cap)
    ):
        return 0.0
    if (
        win_loss_ratio <= 0.0
        or target_vol_ann <= 0.0
        or kelly_fraction <= 0.0
        or max_weight <= 0.0
        or max_loss_cap <= 0.0
    ):
        return 0.0
    p = min(1.0, max(0.0, float(p_win)))
    denom_b = max(1e-6, float(win_loss_ratio))
    f_kelly = max(0.0, p - (1.0 - p) / denom_b) * float(kelly_fraction)
    if f_kelly <= 0.0:
        return 0.0
    vol_scale = float(target_vol_ann) / max(0.05, float(realized_vol_ann))
    raw_weight = f_kelly * vol_scale
    clipped = min(float(max_weight), max(0.0, raw_weight))
    return round(clipped, 6)


def fractional_kelly_size(
    p_win: float,
    win_loss_ratio: float,
    *,
    fraction: float = 0.25,
    max_size: float = 0.10,
) -> float:
    """Compute bounded fractional Kelly position fraction ``f* >= 0``.

    Classic binary Kelly: ``f_full = p - (1 - p) / b`` where ``b = win_loss_ratio``.
    Scaled by ``fraction`` (default ``0.25`` quarter-Kelly) and capped at ``max_size``.
    """
    if not (math.isfinite(p_win) and math.isfinite(win_loss_ratio)):
        return 0.0
    if win_loss_ratio <= 0.0 or fraction <= 0.0 or max_size <= 0.0:
        return 0.0
    p = min(1.0, max(0.0, float(p_win)))
    q = 1.0 - p
    full_kelly = p - (q / float(win_loss_ratio))
    if full_kelly <= 0.0:
        return 0.0
    return round(min(float(max_size), full_kelly * float(fraction)), 6)


def build_leontief_spread_basket(
    delta_x: Mapping[str, float],
    *,
    top_k: int = 3,
    kelly_fraction: float = 0.25,
    realized_vol: float = 0.20,
    target_vol: float = 0.10,
) -> dict[str, Any]:
    """Construct a hedged market-neutral long/short basket from Leontief ``delta_x``.

    - Longs receive positive exposure ranked by highest ``delta_x``.
    - Shorts receive negative exposure ranked by lowest ``delta_x`` (or inverse
      tail nodes when all impacts are strictly non-negative).
    - Gross scale is capped by fractional Kelly (``kelly_fraction``) multiplied by
      inverse volatility scaling ``min(1.0, target_vol / realized_vol)``.
    - Guarantees net exposure sums to ``0.0`` (market-neutral relative value).
    """
    if top_k < 1:
        raise ValueError(f"top_k must be >= 1, got {top_k}")
    clean = [
        (str(k), float(v))
        for k, v in delta_x.items()
        if math.isfinite(float(v)) and abs(float(v)) > 1e-12
    ]
    if len(clean) < 2:
        return {
            "status": "INSUFFICIENT_NODES",
            "long_legs": {},
            "short_legs": {},
            "weights": {},
            "gross_exposure": 0.0,
            "net_exposure": 0.0,
            "vol_scale": 0.0,
            "kelly_fraction": float(kelly_fraction),
        }

    # Sort descending by delta_x; break ties deterministically by entity_id.
    ranked = sorted(clean, key=lambda kv: (-kv[1], kv[0]))
    k_eff = min(top_k, len(ranked) // 2)
    if k_eff < 1:
        k_eff = 1
    long_candidates = ranked[:k_eff]
    short_candidates = ranked[-k_eff:]

    # Ensure strictly disjoint legs.
    long_ids = {eid for eid, _ in long_candidates}
    short_candidates = [(eid, v) for eid, v in short_candidates if eid not in long_ids]
    if not long_candidates or not short_candidates:
        return {
            "status": "NO_DISJOINT_LEGS",
            "long_legs": {},
            "short_legs": {},
            "weights": {},
            "gross_exposure": 0.0,
            "net_exposure": 0.0,
            "vol_scale": 0.0,
            "kelly_fraction": float(kelly_fraction),
        }

    long_raw = [max(abs(v), 1e-9) for _, v in long_candidates]
    short_raw = [max(abs(v), 1e-9) for _, v in short_candidates]
    long_sum = sum(long_raw)
    short_sum = sum(short_raw)

    # Vol targeting cap: scale down in high-vol regimes, never lever above 1.0.
    safe_rvol = max(float(realized_vol), 1e-6)
    vol_scale = min(1.0, max(0.0, float(target_vol)) / safe_rvol)
    # Fractional Kelly budget (bounded half-gross per side <= 0.5 * kelly_fraction * vol_scale).
    side_budget = max(0.0, float(kelly_fraction)) * vol_scale * 0.5

    long_legs: dict[str, float] = {
        eid: round(side_budget * (mag / long_sum), 6)
        for (eid, _), mag in zip(long_candidates, long_raw, strict=True)
    }
    short_legs: dict[str, float] = {
        eid: round(-side_budget * (mag / short_sum), 6)
        for (eid, _), mag in zip(short_candidates, short_raw, strict=True)
    }

    # Exact rounding reconciliation so net exposure == 0.000000.
    net_diff = round(sum(long_legs.values()) + sum(short_legs.values()), 6)
    if abs(net_diff) > 0.0:
        first_short = next(iter(short_legs))
        short_legs[first_short] = round(short_legs[first_short] - net_diff, 6)

    weights: dict[str, float] = {**long_legs, **short_legs}
    gross = round(sum(abs(w) for w in weights.values()), 6)
    net = round(sum(weights.values()), 6)
    return {
        "status": "OK",
        "long_legs": long_legs,
        "short_legs": short_legs,
        "weights": weights,
        "gross_exposure": gross,
        "net_exposure": net,
        "vol_scale": round(vol_scale, 6),
        "kelly_fraction": float(kelly_fraction),
    }


def _parse_iso_utc(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return as_utc(raw)
    try:
        return as_utc(datetime.fromisoformat(str(raw).replace("Z", "+00:00")))
    except ValueError:
        return None


def deduplicate_episodes(
    snapshots: Sequence[dict[str, Any]],
    *,
    cooldown_hours: float = 72.0,
) -> list[dict[str, Any]]:
    """Collapse repeated scheduler ticks into distinct episodes via cooldown window.

    Sorts snapshots chronologically by ``t_k`` (then ``snapshot_id`` for determinism)
    and suppresses duplicate records for the same ``(aoi_id, book_or_escalation_level)``
    within ``cooldown_hours``. Every kept record receives a deterministic ``episode_id``.
    """
    if cooldown_hours < 0.0:
        raise ValueError(f"cooldown_hours must be >= 0, got {cooldown_hours}")

    sortable: list[tuple[datetime, str, dict[str, Any]]] = []
    fallback_dt = datetime.min.replace(tzinfo=UTC)
    for snap in snapshots:
        tk = _parse_iso_utc(snap.get("t_k")) or _parse_iso_utc(snap.get("t_v")) or fallback_dt
        sid = str(snap.get("snapshot_id") or "")
        sortable.append((tk, sid, dict(snap)))
    sortable.sort(key=lambda item: (item[0], item[1]))

    cooldown = timedelta(hours=float(cooldown_hours))
    last_seen: dict[tuple[str, str], datetime] = {}
    kept: list[dict[str, Any]] = []

    for tk, _sid, snap in sortable:
        aoi = str(snap.get("aoi_id") or "")
        state_key = str(snap.get("book") or snap.get("escalation_level") or "")
        dedupe_key = (aoi, state_key)
        prev = last_seen.get(dedupe_key)
        if prev is not None and (tk - prev) < cooldown:
            continue
        last_seen[dedupe_key] = tk
        ep_hash = hashlib.sha256(
            f"{aoi}|{state_key}|{tk.isoformat()}".encode()
        ).hexdigest()[:16]
        snap["episode_id"] = f"ep_{ep_hash}"
        kept.append(snap)
    return kept


def update_source_reliability_history(
    resolved_records: Sequence[dict[str, Any]],
    *,
    dsn: str | None = None,
    window_days: int = 90,
) -> list[dict[str, Any]]:
    """Compute rolling Brier Skill Score -> reliability weight ``R_s in [0, 1]``.

    Maps BSS relative to climatology/base rate (default ``ref_prob=0.5`` if absent):
        ``R_s = clip(0.5 + 0.5 * bss, 0.0, 1.0)``
    so a model equal to the reference scores ``0.5`` (zero fusion weight under the
    ``R_s <= 0.50`` gate), strictly informative sources score ``> 0.5``, and degraded
    sources score ``< 0.5``. Optionally appends rows to ``v4_source_reliability_history``.
    """
    now_utc = datetime.now(UTC)
    cutoff = now_utc - timedelta(days=max(1, int(window_days)))

    by_source: dict[str, list[tuple[float, float, float]]] = {}
    for rec in resolved_records:
        sid = str(rec.get("source_id") or "").strip()
        if not sid:
            continue
        y_raw = rec.get("outcome_label")
        p_raw = rec.get("p_pred")
        if y_raw is None or p_raw is None:
            continue
        ev_dt = _parse_iso_utc(rec.get("resolved_at")) or _parse_iso_utc(rec.get("t_k"))
        if ev_dt is not None and ev_dt < cutoff:
            continue
        yv = float(y_raw)
        pv = min(1.0, max(0.0, float(p_raw)))
        ref_raw = rec.get("ref_prob")
        rv = min(1.0, max(0.0, float(ref_raw))) if ref_raw is not None else 0.5
        by_source.setdefault(sid, []).append((yv, pv, rv))

    updates: list[dict[str, Any]] = []
    for sid in sorted(by_source):
        triples = by_source[sid]
        n = len(triples)
        brier = sum((p - y) ** 2 for y, p, _ in triples) / n
        brier_ref = sum((r - y) ** 2 for y, _, r in triples) / n
        bss: float | None = None
        if brier_ref > 1e-12:
            bss = 1.0 - (brier / brier_ref)
            r_s = min(1.0, max(0.0, 0.5 + 0.5 * bss))
        else:
            r_s = 0.5
        updates.append(
            {
                "source_id": sid,
                "evaluated_at": now_utc.isoformat(),
                "n_resolved": n,
                "brier_score": round(brier, 6),
                "brier_skill": round(bss, 6) if bss is not None else None,
                "reliability_r_s": round(r_s, 6),
                "window_days": int(window_days),
                "notes": (
                    "ACTIVE"
                    if r_s > 0.50
                    else "GATED_ZERO_WEIGHT_R_S_LE_0_50"
                ),
            }
        )

    if dsn and updates:
        try:
            import psycopg

            with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
                for u in updates:
                    cur.execute(
                        """
                        INSERT INTO v4_source_reliability_history (
                            source_id, evaluated_at, n_resolved, brier_score,
                            brier_skill, reliability_r_s, window_days, notes
                        ) VALUES (
                            %(source_id)s, %(evaluated_at)s, %(n_resolved)s,
                            %(brier_score)s, %(brier_skill)s, %(reliability_r_s)s,
                            %(window_days)s, %(notes)s
                        )
                        """,
                        u,
                    )
        except Exception as exc:
            logger.warning("Could not insert v4_source_reliability_history: %s", exc)

    return updates


def select_delayed_fill_bar(
    bars: list[dict[str, Any]],
    *,
    t_k: datetime,
    latency_minutes: int = 15,
) -> dict[str, Any] | None:
    """Select the earliest quote bar strictly at or after `t_k + latency_minutes`."""
    cutoff = as_utc(t_k) + timedelta(minutes=max(0, int(latency_minutes)))
    candidates: list[tuple[datetime, dict[str, Any]]] = []
    for b in bars:
        if str(b.get("status") or "OK") != "OK" or b.get("close") is None:
            continue
        ts_raw = b.get("bar_time")
        if not ts_raw:
            continue
        try:
            bt = as_utc(datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")))
        except ValueError:
            continue
        if bt >= cutoff:
            candidates.append((bt, b))
    if not candidates:
        return None
    candidates.sort(key=lambda x: x[0])
    return candidates[0][1]


def compute_net_trade_return(
    *,
    entry_price: float,
    exit_price: float,
    direction: int,  # +1 long, -1 short/fade
    cost_bps: float,
    max_loss_pct: float = 2.0,
) -> float:
    """Compute bounded-risk net fractional return after spread + fee + slippage."""
    if entry_price <= 0.0:
        return 0.0
    gross = float(direction) * ((float(exit_price) - float(entry_price)) / float(entry_price))
    net = gross - (float(cost_bps) / 10000.0)
    floor = -abs(float(max_loss_pct)) / 100.0
    return round(max(floor, net), 6)


def compute_shadow_summary_stats(
    trades: list[dict[str, Any]],
    *,
    min_resolved_for_stats: int = 30,
) -> dict[str, Any]:
    """Compute honest paper-ledger performance metrics, gating small samples honestly."""
    pending = [t for t in trades if str(t.get("status") or "") == "PENDING_OPEN"]
    resolved = [t for t in trades if str(t.get("status") or "") == "RESOLVED"]
    n_res = len(resolved)

    # Brier Skill Score vs Polymarket implied odds (when resolved labels exist)
    brier_model_vals: list[float] = []
    brier_mkt_vals: list[float] = []
    for t in resolved:
        y = t.get("outcome_label")
        pm = t.get("p_materialize")
        mk = t.get("polymarket_implied_p")
        if y is None or pm is None or mk is None:
            continue
        yv = float(y)
        brier_model_vals.append((float(pm) - yv) ** 2)
        brier_mkt_vals.append((float(mk) - yv) ** 2)

    bss_vs_pm: float | None = None
    if brier_model_vals and brier_mkt_vals:
        bm = sum(brier_model_vals) / len(brier_model_vals)
        bref = sum(brier_mkt_vals) / len(brier_mkt_vals)
        if bref > 0:
            bss_vs_pm = round(1.0 - (bm / bref), 4)

    returns = [float(t.get("net_return") or 0.0) for t in resolved]
    cum_ret = round(sum(returns), 6) if returns else 0.0
    hit_rate = (
        round(sum(1 for r in returns if r > 0.0) / n_res, 4) if n_res > 0 else None
    )

    # Max drawdown on additive equity curve
    eq = 0.0
    peak = 0.0
    max_dd = 0.0
    for r in returns:
        eq += r
        if eq > peak:
            peak = eq
        dd = peak - eq
        if dd > max_dd:
            max_dd = dd

    insufficient = n_res < min_resolved_for_stats
    sharpe: float | None = None
    sortino: float | None = None
    if not insufficient and n_res >= 2:
        mean_r = sum(returns) / n_res
        var = sum((r - mean_r) ** 2 for r in returns) / (n_res - 1)
        std = math.sqrt(var)
        downside = [min(0.0, r) for r in returns]
        d_std = math.sqrt(sum(d * d for d in downside) / n_res)
        sharpe = round(mean_r / std, 3) if std > 0 else 0.0
        sortino = round(mean_r / d_std, 3) if d_std > 0 else 0.0

    return {
        "n_trades": len(trades),
        "n_pending_open": len(pending),
        "n_resolved": n_res,
        "sample_status": "INSUFFICIENT_SAMPLE" if insufficient else "MATURE",
        "min_resolved_required": min_resolved_for_stats,
        "brier_skill_vs_polymarket": bss_vs_pm,
        "net_return": cum_ret,
        "hit_rate": hit_rate,
        "sharpe": sharpe,
        "sortino": sortino,
        "max_drawdown": round(max_dd, 6),
        "note": (
            f"INSUFFICIENT_SAMPLE (n_resolved={n_res} < {min_resolved_for_stats}); "
            "Sharpe/Sortino suppressed. ~100+ independent signals recommended."
            if insufficient
            else "Sample meets minimum threshold; monitor ongoing forward decay."
        ),
    }


def make_snapshot_id(aoi_id: str, t_v: str, t_k: str) -> str:
    return hashlib.sha256(f"{aoi_id}|{t_v}|{t_k}".encode()).hexdigest()[:16]


def fetch_watchlist_bars(
    watchlist: dict[str, Any],
    *,
    timeout_s: float = 10.0,
) -> tuple[list[dict[str, Any]], dict[str, str]]:
    """Fetch delayed/public OHLC snapshot quotes via Yahoo Finance chart API (best-effort)."""
    fetched_at = datetime.now(UTC).isoformat()
    bars: list[dict[str, Any]] = []
    status_by_sym: dict[str, str] = {}
    for entry in watchlist.get("symbols") or []:
        sym = str(entry["symbol"])
        bucket = str(entry.get("bucket") or "proxy")
        try:
            resp = httpx.get(
                YAHOO_CHART_URL.format(symbol=sym),
                params={"range": "5d", "interval": "1h"},
                timeout=timeout_s,
                headers={"User-Agent": USER_AGENT},
            )
            if resp.status_code != 200:
                status_by_sym[sym] = "UNAVAILABLE"
                bars.append(
                    {
                        "symbol": sym,
                        "bucket": bucket,
                        "bar_time": fetched_at,
                        "ingested_at": fetched_at,
                        "open": None,
                        "high": None,
                        "low": None,
                        "close": None,
                        "volume": None,
                        "status": "UNAVAILABLE",
                    }
                )
                continue
            res_list = ((resp.json() or {}).get("chart") or {}).get("result") or []
            if not res_list:
                status_by_sym[sym] = "UNAVAILABLE"
                continue
            res0 = res_list[0]
            ts_arr = res0.get("timestamp") or []
            quote = ((res0.get("indicators") or {}).get("quote") or [{}])[0]
            opens = quote.get("open") or []
            highs = quote.get("high") or []
            lows = quote.get("low") or []
            closes = quote.get("close") or []
            vols = quote.get("volume") or []
            cnt = 0
            for idx, ts in enumerate(ts_arr):
                cl = closes[idx] if idx < len(closes) else None
                if ts is None or cl is None:
                    continue
                bars.append(
                    {
                        "symbol": sym,
                        "bucket": bucket,
                        "bar_time": datetime.fromtimestamp(int(ts), tz=UTC).isoformat(),
                        "ingested_at": fetched_at,
                        "open": (
                            float(opens[idx])
                            if idx < len(opens) and opens[idx] is not None
                            else None
                        ),
                        "high": (
                            float(highs[idx])
                            if idx < len(highs) and highs[idx] is not None
                            else None
                        ),
                        "low": (
                            float(lows[idx])
                            if idx < len(lows) and lows[idx] is not None
                            else None
                        ),
                        "close": float(cl),
                        "volume": (
                            float(vols[idx])
                            if idx < len(vols) and vols[idx] is not None
                            else 0.0
                        ),
                        "status": "OK",
                    }
                )
                cnt += 1
            status_by_sym[sym] = "OK" if cnt > 0 else "UNAVAILABLE"
        except Exception:
            status_by_sym[sym] = "UNAVAILABLE"
    return bars, status_by_sym


def append_parquet_immutable(
    path: Path, rows: list[dict[str, Any]], *, dedupe_key: str | None = None
) -> int:
    """Append new immutable rows to a Parquet ledger (never overwrites existing keys)."""
    if not rows:
        return 0
    path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if path.exists():
        existing = pq.read_table(path).to_pylist()
    seen: set[str] = set()
    if dedupe_key:
        seen = {str(r.get(dedupe_key) or "") for r in existing}
    to_add = [
        r for r in rows if not dedupe_key or str(r.get(dedupe_key) or "") not in seen
    ]
    if not to_add and path.exists():
        return 0
    merged = existing + to_add
    table = pa.Table.from_pylist(merged)
    pq.write_table(table, path)
    return len(to_add)


def read_shadow_summary(shadow_dir: Path = DEFAULT_SHADOW_DIR) -> dict[str, Any]:
    """Read-only DuckDB summary for `/api/shadow/summary`."""
    rep_path = shadow_dir / "shadow_report_latest.json"
    if rep_path.exists():
        return dict(json.loads(rep_path.read_text(encoding="utf-8")))
    snap_path = shadow_dir / "verdict_snapshots.parquet"
    snap_cnt = 0
    if snap_path.exists():
        dcon = duckdb.connect()
        try:
            row = dcon.execute(f"SELECT COUNT(*) FROM read_parquet('{snap_path}')").fetchone()
            snap_cnt = int(row[0] or 0) if row else 0
        finally:
            dcon.close()
    return {
        "status": "INITIALIZED_EMPTY",
        "verdict_snapshots_count": snap_cnt,
        "sample_status": "INSUFFICIENT_SAMPLE",
    }
