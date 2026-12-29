"""Immutable read-only paper-trading & market-edge ledger (`shadow_eval`).

Strictly research & shadow tracking only:
- Zero live orders, zero wallet signing, zero broker/exchange execution.
- Treats Polymarket strictly as a read-only probability sensor.
- Stores immutable Parquet + DuckDB artifacts under `data/shadow_eval/` without
  mutating live Postgres tables (`events`, `fusion_alerts`, `verdicts`).
- Enforces `t_k + latency_minutes` fill timing (zero contemporaneous fill / lookahead).
- Suppresses Sharpe/Sortino with `INSUFFICIENT_SAMPLE` when `n_resolved < 30`.
"""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import httpx
import pyarrow as pa
import pyarrow.parquet as pq

from pipeline.signals.connectors._common import USER_AGENT, as_utc

DEFAULT_WATCHLIST_PATH = Path("data/configs/shadow_watchlist.json")
DEFAULT_SHADOW_DIR = Path("data/shadow_eval")
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"


def load_watchlist(path: Path = DEFAULT_WATCHLIST_PATH) -> dict[str, Any]:
    return dict(json.loads(path.read_text(encoding="utf-8")))


def round_trip_cost_bps(assumptions: dict[str, Any]) -> float:
    return float(assumptions.get("spread_bps", 8.0)) + float(
        assumptions.get("fee_bps", 5.0)
    ) + float(assumptions.get("slippage_bps", 7.0))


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


def check_buildup_long_eligibility(snapshot: dict[str, Any]) -> tuple[bool, str]:
    """Check strict eligibility rules for the segregated `BUILDUP_LONG` shadow book."""
    esc = str(snapshot.get("escalation_level") or "")
    n_dom = int(snapshot.get("voting_domains_active") or 0)
    if esc not in ("L3_HIGH", "L4_CONFIRMED"):
        return False, "NOT_L3_OR_L4"
    if n_dom < 2:
        return False, "FEWER_THAN_2_PHYSICAL_DOMAINS"
    return True, "ELIGIBLE"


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
