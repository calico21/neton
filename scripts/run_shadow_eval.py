#!/usr/bin/env python3
"""Initialize or update the immutable `shadow_eval` paper-trading & market-edge ledger.

Strictly read-only against Postgres (`verdicts` table) — zero writes to live DB tables.
Writes immutable Parquet ledgers and summary report under `data/shadow_eval/`.
"""

from __future__ import annotations

import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.shadow_eval import (  # noqa: E402
    DEFAULT_SHADOW_DIR,
    DEFAULT_WATCHLIST_PATH,
    append_parquet_immutable,
    check_buildup_long_eligibility,
    check_fade_bluff_eligibility,
    compute_shadow_summary_stats,
    fetch_watchlist_bars,
    load_watchlist,
    make_snapshot_id,
    round_trip_cost_bps,
    select_delayed_fill_bar,
)

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"


def _load_latest_verdicts(dsn: str, limit: int = 25) -> list[dict[str, Any]]:
    try:
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (verdict_id)
                    verdict_id, t_v, t_k, escalation_level,
                    rhetoric_score, physical_commitment_score,
                    p_materialize, p_noise_or_spin,
                    active_physical_families, counter_indicators,
                    context_summary
                FROM verdicts
                ORDER BY verdict_id, t_k DESC
                LIMIT %s
                """,
                (limit,),
            )
            rows = cur.fetchall()
    except Exception:
        return []

    out: list[dict[str, Any]] = []
    for r in rows:
        (
            vid,
            tv,
            tk,
            esc,
            rhet,
            phys,
            pmat,
            pnoise,
            act_fams,
            counters,
            ctx_sum,
        ) = r
        cs = ctx_sum if isinstance(ctx_sum, dict) else {}
        ae = cs.get("anti_echo_metrics") or {}
        doms = cs.get("domain_assessments") or []
        motifs = cs.get("sequence_motifs") or []
        tv_iso = tv.astimezone(UTC).isoformat() if tv else datetime.now(UTC).isoformat()
        tk_iso = tk.astimezone(UTC).isoformat() if tk else tv_iso
        fams = list(act_fams or [])
        c_list = list(counters or [])
        out.append(
            {
                "snapshot_id": make_snapshot_id(str(vid), tv_iso, tk_iso),
                "t_v": tv_iso,
                "t_k": tk_iso,
                "aoi_id": str(vid),
                "escalation_level": str(esc or "L1_WATCH"),
                "data_coverage_tag": str(
                    cs.get("data_coverage_tag") or "INSUFFICIENT_PHYSICAL_DATA"
                ),
                "rhetoric_score": float(rhet or 0.0),
                "physical_commitment_score": float(phys or 0.0),
                "p_materialize": float(pmat or 0.0),
                "p_noise_or_spin": float(pnoise or 0.0),
                "voting_domains_active": len(fams),
                "domain_assessments_json": json.dumps(doms, default=str),
                "counter_indicators_count": len(c_list),
                "sequence_motifs_json": json.dumps(motifs, default=str),
                "anti_echo_entropy": (
                    float(ae["domain_entropy_norm"])
                    if ae.get("domain_entropy_norm") is not None
                    else None
                ),
                "polymarket_implied_p": None,
                "edge_vs_market": None,
            }
        )
    return out


def main() -> int:
    shadow_dir = ROOT / DEFAULT_SHADOW_DIR
    watchlist = load_watchlist(ROOT / DEFAULT_WATCHLIST_PATH)
    assumptions = dict(watchlist.get("execution_assumptions") or {})
    cost_bps = round_trip_cost_bps(assumptions)
    latency_min = int(assumptions.get("latency_minutes", 15))
    max_loss_pct = float(assumptions.get("max_loss_per_event_pct", 2.0))
    min_res = int(assumptions.get("min_resolved_for_stats", 30))

    snapshots = _load_latest_verdicts(DEFAULT_DSN)
    added_snaps = append_parquet_immutable(
        shadow_dir / "verdict_snapshots.parquet", snapshots, dedupe_key="snapshot_id"
    )

    bars, bar_status = fetch_watchlist_bars(watchlist)
    # Deduplicate bar entries via composite key
    for b in bars:
        b["bar_id"] = f"{b['symbol']}|{b['bar_time']}"
    added_bars = append_parquet_immutable(
        shadow_dir / "market_bars.parquet", bars, dedupe_key="bar_id"
    )

    # Evaluate segregated books (FADE_BLUFF vs BUILDUP_LONG)
    fade_trades: list[dict[str, Any]] = []
    buildup_trades: list[dict[str, Any]] = []
    brent_bars = [b for b in bars if b.get("symbol") == "BZ=F" and b.get("status") == "OK"]
    for s in snapshots:
        tk_dt = datetime.fromisoformat(str(s["t_k"]).replace("Z", "+00:00"))
        fill_bar = select_delayed_fill_bar(brent_bars, t_k=tk_dt, latency_minutes=latency_min)
        fade_ok, _ = check_fade_bluff_eligibility(s, assumptions)
        if fade_ok:
            fade_trades.append(
                {
                    "trade_id": f"FADE:{s['snapshot_id']}",
                    "book": "FADE_BLUFF",
                    "aoi_id": s["aoi_id"],
                    "symbol": "BZ=F",
                    "t_k": s["t_k"],
                    "fill_time": fill_bar["bar_time"] if fill_bar else None,
                    "entry_price": fill_bar["close"] if fill_bar else None,
                    "direction": -1,
                    "p_materialize": s["p_materialize"],
                    "polymarket_implied_p": s["polymarket_implied_p"],
                    "max_loss_pct": max_loss_pct,
                    "cost_bps": cost_bps,
                    "status": "PENDING_OPEN",
                    "net_return": None,
                    "outcome_label": None,
                }
            )
        long_ok, _ = check_buildup_long_eligibility(s)
        if long_ok:
            buildup_trades.append(
                {
                    "trade_id": f"LONG:{s['snapshot_id']}",
                    "book": "BUILDUP_LONG",
                    "aoi_id": s["aoi_id"],
                    "symbol": "BZ=F",
                    "t_k": s["t_k"],
                    "fill_time": fill_bar["bar_time"] if fill_bar else None,
                    "entry_price": fill_bar["close"] if fill_bar else None,
                    "direction": 1,
                    "p_materialize": s["p_materialize"],
                    "polymarket_implied_p": s["polymarket_implied_p"],
                    "max_loss_pct": max_loss_pct,
                    "cost_bps": cost_bps,
                    "status": "PENDING_OPEN",
                    "net_return": None,
                    "outcome_label": None,
                }
            )

    all_new_trades = fade_trades + buildup_trades
    added_trades = append_parquet_immutable(
        shadow_dir / "shadow_trades.parquet", all_new_trades, dedupe_key="trade_id"
    )

    # Read full trade ledger for honest stats
    import pyarrow.parquet as pq

    trades_path = shadow_dir / "shadow_trades.parquet"
    all_trades = pq.read_table(trades_path).to_pylist() if trades_path.exists() else []
    snaps_path = shadow_dir / "verdict_snapshots.parquet"
    total_snaps = len(pq.read_table(snaps_path).to_pylist()) if snaps_path.exists() else 0

    fade_stats = compute_shadow_summary_stats(
        [t for t in all_trades if t.get("book") == "FADE_BLUFF"],
        min_resolved_for_stats=min_res,
    )
    buildup_stats = compute_shadow_summary_stats(
        [t for t in all_trades if t.get("book") == "BUILDUP_LONG"],
        min_resolved_for_stats=min_res,
    )
    reachable = sum(1 for v in bar_status.values() if v == "OK")
    unavailable = sum(1 for v in bar_status.values() if v != "OK")

    books: dict[str, dict[str, Any]] = {
        "FADE_BLUFF": fade_stats,
        "BUILDUP_LONG": buildup_stats,
    }
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": "READ_ONLY_PAPER_LEDGER",
        "execution_assumptions": {
            "latency_minutes": latency_min,
            "spread_bps": float(assumptions.get("spread_bps", 8.0)),
            "fee_bps": float(assumptions.get("fee_bps", 5.0)),
            "slippage_bps": float(assumptions.get("slippage_bps", 7.0)),
            "total_cost_bps": cost_bps,
            "max_loss_per_event_pct": max_loss_pct,
            "safety_margin_prob": float(assumptions.get("safety_margin_prob", 0.04)),
        },
        "watchlist_status": bar_status,
        "watchlist_reachable": reachable,
        "watchlist_unavailable": unavailable,
        "verdict_snapshots_total": total_snaps,
        "verdict_snapshots_added": added_snaps,
        "market_bars_added": added_bars,
        "shadow_trades_added": added_trades,
        "books": books,
        "sample_status": (
            "MATURE"
            if (
                fade_stats["sample_status"] == "MATURE"
                and buildup_stats["sample_status"] == "MATURE"
            )
            else "INSUFFICIENT_SAMPLE"
        ),
    }

    shadow_dir.mkdir(parents=True, exist_ok=True)
    (shadow_dir / "shadow_report_latest.json").write_text(
        json.dumps(report, indent=2, default=str), encoding="utf-8"
    )
    sp_bps = assumptions.get("spread_bps", 8.0)
    fe_bps = assumptions.get("fee_bps", 5.0)
    sl_bps = assumptions.get("slippage_bps", 7.0)
    md = [
        "# Neton `shadow_eval` Paper Ledger Report",
        "",
        f"- Generated UTC: `{report['generated_at']}` | Mode: `READ_ONLY_PAPER_LEDGER`",
        f"- Execution Assumptions: latency=`{latency_min}m`, spread=`{sp_bps}bps`, "
        f"fee=`{fe_bps}bps`, slippage=`{sl_bps}bps` "
        f"(total=`{cost_bps}bps`), max_loss_cap=`{max_loss_pct}%`",
        f"- Watchlist Proxies: `{reachable}` reachable / `{unavailable}` `UNAVAILABLE`",
        f"- Immutable Verdict Snapshots: `{total_snaps}` (`+{added_snaps}` added)",
        "",
        "## Segregated Shadow Books",
        "",
        "| Book | n_trades | PENDING_OPEN | RESOLVED | Sample Status | BSS vs PM "
        "| Net Return | Hit Rate | Sharpe | Sortino | Max DD |",
        "|---|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|",
    ]
    for bname, bs in books.items():
        md.append(
            f"| `{bname}` | {bs['n_trades']} | {bs['n_pending_open']} | {bs['n_resolved']} | "
            f"`{bs['sample_status']}` | `{bs['brier_skill_vs_polymarket']}` | "
            f"`{bs['net_return']}` | `{bs['hit_rate']}` | `{bs['sharpe']}` | "
            f"`{bs['sortino']}` | `{bs['max_drawdown']}` |"
        )
    (shadow_dir / "shadow_report_latest.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
