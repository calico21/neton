#!/usr/bin/env python3
"""Initialize or update the immutable `shadow_eval` paper-trading & market-edge ledger.

Strictly read-only against live Postgres tables (`verdicts`) — zero mutations to
`events`, `fusion_alerts`, `verdicts`, `artifacts`, or `entities`.
Writes immutable Parquet ledgers and summary report under `data/shadow_eval/`.
Optional closed-loop append-only insert into `v4_source_reliability_history` when
resolved trade outcomes exist.

Upgraded for Neton v4:
- Episode cooldown deduplication (`cooldown_hours=72.0`)
- Three segregated shadow books: `FADE_BLUFF`, `BUILDUP_LONG`, `SUPPLY_SHOCK_SPREAD`
- Includes `futures_roll_bps` in round-trip cost assumptions
- Enforces `t_k + 15m` fill lag and `INSUFFICIENT_SAMPLE` guard
- Updates `v4_source_reliability_history` from resolved records when present
"""

from __future__ import annotations

import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import psycopg
import pyarrow.parquet as pq

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.shadow_eval import (  # noqa: E402
    DEFAULT_MIN_P_MATERIALIZE_BUILDUP,
    DEFAULT_SHADOW_DIR,
    DEFAULT_WATCHLIST_PATH,
    append_parquet_immutable,
    build_leontief_spread_basket,
    check_buildup_cooldown,
    check_buildup_long_eligibility,
    check_fade_bluff_eligibility,
    check_supply_shock_spread_eligibility,
    compute_shadow_summary_stats,
    deduplicate_episodes,
    fetch_watchlist_bars,
    fractional_kelly_size,
    load_watchlist,
    make_snapshot_id,
    resolve_canonical_theater,
    resolve_theater_instrument,
    round_trip_cost_bps,
    select_delayed_fill_bar,
    update_source_reliability_history,
)

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
DEFAULT_COOLDOWN_HOURS = 72.0
DEFAULT_FUTURES_ROLL_BPS = 5.0

_AOI_SCENARIO_MAP: dict[str, str] = {
    "strait_of_hormuz": "hormuz_disruption_14d",
    "hormuz_gulf": "hormuz_disruption_14d",
    "taiwan_strait": "taiwan_blockade_30d",
    "bab_el_mandeb": "red_sea_cable_reroute",
    "suez_canal": "red_sea_cable_reroute",
    "red_sea_suez": "red_sea_cable_reroute",
}


def _load_latest_verdicts(dsn: str, limit: int = 50) -> list[dict[str, Any]]:
    try:
        with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute(
                """
                SELECT DISTINCT ON (verdict_id)
                    verdict_id, name, t_v, t_k, escalation_level,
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
            vname,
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
        canon_th = resolve_canonical_theater(str(vid), name=str(vname or ""))
        out.append(
            {
                "snapshot_id": make_snapshot_id(str(vid), tv_iso, tk_iso),
                "t_v": tv_iso,
                "t_k": tk_iso,
                "aoi_id": str(vid),
                "name": str(vname or ""),
                "canonical_theater": canon_th,
                "instrument": resolve_theater_instrument(canon_th),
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


def _compute_leontief_delta_x_for_snapshot(
    snapshot: dict[str, Any],
) -> dict[str, float] | None:
    """Compute real deterministic Leontief delta_x for a snapshot AOI when mapped."""
    raw_aoi = str(snapshot.get("aoi_id") or "").lower()
    scenario_id: str | None = None
    for key, sid in _AOI_SCENARIO_MAP.items():
        if key in raw_aoi:
            scenario_id = sid
            break
    if scenario_id is None:
        return None
    try:
        import tempfile

        from pipeline.bronze import BronzeV4Store
        from pipeline.graph.repository import InMemoryGraphRepository
        from pipeline.graph.seed_vertical_slice_1 import (
            SEED_INGESTED_AT,
            seed_into_repo,
        )
        from pipeline.graph.what_if_branch import run_what_if_scenario

        with tempfile.TemporaryDirectory(prefix="neton_shadow_bronze_") as tmp_dir:
            repo = InMemoryGraphRepository()
            store = BronzeV4Store(root=Path(tmp_dir))
            seed_into_repo(repo, bronze_store=store)
            res = run_what_if_scenario(
                repo,
                scenario_id,
                t_v=SEED_INGESTED_AT,
                t_k=SEED_INGESTED_AT,
                persist=False,
            )
        delta_raw = res.get("delta_x")
        if isinstance(delta_raw, dict):
            return {str(k): float(v) for k, v in delta_raw.items()}
    except Exception:
        return None
    return None


def main() -> int:
    dsn = os.environ.get("NETON_DATABASE_URL") or os.environ.get("DATABASE_URL") or DEFAULT_DSN
    shadow_dir = ROOT / DEFAULT_SHADOW_DIR
    watchlist = load_watchlist(ROOT / DEFAULT_WATCHLIST_PATH)
    assumptions = dict(watchlist.get("execution_assumptions") or {})
    futures_roll_bps = float(assumptions.get("futures_roll_bps", DEFAULT_FUTURES_ROLL_BPS))
    cost_bps = round_trip_cost_bps(assumptions, futures_roll_bps=futures_roll_bps)
    latency_min = int(assumptions.get("latency_minutes", 15))
    max_loss_pct = float(assumptions.get("max_loss_per_event_pct", 2.0))
    min_res = int(assumptions.get("min_resolved_for_stats", 30))
    cooldown_hours = float(assumptions.get("episode_cooldown_hours", DEFAULT_COOLDOWN_HOURS))

    raw_snapshots = _load_latest_verdicts(dsn)
    added_snaps = append_parquet_immutable(
        shadow_dir / "verdict_snapshots.parquet",
        raw_snapshots,
        dedupe_key="snapshot_id",
    )
    episodes = deduplicate_episodes(raw_snapshots, cooldown_hours=cooldown_hours)
    suppressed_dupes = max(0, len(raw_snapshots) - len(episodes))

    bars, bar_status = fetch_watchlist_bars(watchlist)
    for b in bars:
        b["bar_id"] = f"{b['symbol']}|{b['bar_time']}"
    added_bars = append_parquet_immutable(
        shadow_dir / "market_bars.parquet", bars, dedupe_key="bar_id"
    )

    fade_trades: list[dict[str, Any]] = []
    buildup_trades: list[dict[str, Any]] = []
    spread_trades: list[dict[str, Any]] = []
    brent_bars = [b for b in bars if b.get("symbol") == "BZ=F" and b.get("status") == "OK"]

    for s in episodes:
        tk_dt = datetime.fromisoformat(str(s["t_k"]).replace("Z", "+00:00"))
        fill_bar = select_delayed_fill_bar(brent_bars, t_k=tk_dt, latency_minutes=latency_min)
        p_mat = float(s.get("p_materialize") or 0.0)
        kelly_sz = fractional_kelly_size(p_mat, 1.5, fraction=0.25, max_size=0.10)

        fade_ok, _ = check_fade_bluff_eligibility(s, assumptions)
        if fade_ok:
            fade_trades.append(
                {
                    "trade_id": f"FADE:{s['episode_id']}",
                    "book": "FADE_BLUFF",
                    "aoi_id": s["aoi_id"],
                    "symbol": "BZ=F",
                    "t_k": s["t_k"],
                    "fill_time": fill_bar["bar_time"] if fill_bar else None,
                    "entry_price": fill_bar["close"] if fill_bar else None,
                    "direction": -1,
                    "size_frac": kelly_sz,
                    "p_materialize": p_mat,
                    "polymarket_implied_p": s["polymarket_implied_p"],
                    "max_loss_pct": max_loss_pct,
                    "cost_bps": cost_bps,
                    "status": "PENDING_OPEN",
                    "net_return": None,
                    "outcome_label": None,
                }
            )

        long_ok, _ = check_buildup_long_eligibility(
            s,
            min_p_materialize=float(
                assumptions.get("min_p_materialize_buildup", DEFAULT_MIN_P_MATERIALIZE_BUILDUP)
            ),
            require_canonical_theater=True,
        )
        canon_th = s.get("canonical_theater") or resolve_canonical_theater(
            str(s.get("aoi_id") or ""), name=str(s.get("name") or "")
        )
        instr = resolve_theater_instrument(str(canon_th)) if canon_th else None
        if long_ok and canon_th and instr:
            instr_bars = [b for b in bars if b.get("symbol") == instr and b.get("status") == "OK"]
            i_fill = select_delayed_fill_bar(
                instr_bars or brent_bars, t_k=tk_dt, latency_minutes=latency_min
            )
            buildup_trades.append(
                {
                    "trade_id": f"LONG:{s['episode_id']}",
                    "book": "BUILDUP_LONG",
                    "aoi_id": s["aoi_id"],
                    "canonical_theater": canon_th,
                    "symbol": instr,
                    "t_k": s["t_k"],
                    "fill_time": i_fill["bar_time"] if i_fill else None,
                    "entry_price": i_fill["close"] if i_fill else None,
                    "direction": 1,
                    "size_frac": kelly_sz,
                    "p_materialize": p_mat,
                    "polymarket_implied_p": s["polymarket_implied_p"],
                    "max_loss_pct": max_loss_pct,
                    "cost_bps": cost_bps,
                    "status": "PENDING_OPEN",
                    "net_return": None,
                    "outcome_label": None,
                }
            )

        delta_x = _compute_leontief_delta_x_for_snapshot(s) if canon_th else None
        spread_ok, _ = check_supply_shock_spread_eligibility(s, delta_x)
        if spread_ok and delta_x is not None and canon_th:
            basket = build_leontief_spread_basket(
                delta_x,
                top_k=3,
                kelly_fraction=0.25,
                realized_vol=0.20,
                target_vol=0.10,
            )
            spread_trades.append(
                {
                    "trade_id": f"SPREAD:{s['episode_id']}",
                    "book": "SUPPLY_SHOCK_SPREAD",
                    "aoi_id": s["aoi_id"],
                    "symbol": json.dumps(basket["weights"], sort_keys=True),
                    "t_k": s["t_k"],
                    "fill_time": fill_bar["bar_time"] if fill_bar else None,
                    "entry_price": fill_bar["close"] if fill_bar else None,
                    "direction": 0,  # Market-neutral relative-value basket
                    "size_frac": basket["gross_exposure"],
                    "p_materialize": p_mat,
                    "polymarket_implied_p": s["polymarket_implied_p"],
                    "max_loss_pct": max_loss_pct,
                    "cost_bps": cost_bps,
                    "status": "PENDING_OPEN",
                    "net_return": None,
                    "outcome_label": None,
                }
            )

    trades_path = shadow_dir / "shadow_trades.parquet"
    legacy_archive_path = shadow_dir / "shadow_trades_v3_2_legacy.parquet"
    raw_existing = pq.read_table(trades_path).to_pylist() if trades_path.exists() else []

    # Preserve raw legacy snapshot immutably once if it contains pre-v4 entries
    has_legacy = any(
        not str(t.get("trade_id") or "").split(":", 1)[-1].startswith("ep_")
        and str(t.get("ledger_version") or "") != "v4_dedup"
        for t in raw_existing
    )
    if has_legacy and not legacy_archive_path.exists() and raw_existing:
        import pyarrow as pa

        legacy_archive_path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(raw_existing), legacy_archive_path)

    # Reconcile existing rows vs new v4.4 entries using true >= cooldown_hours elapsed
    # timestamp checks per (canonical_theater, book, instrument) — NEVER string hour truncation!
    invalid_archive_path = shadow_dir / "shadow_trades_invalid_pre_v4_4.parquet"
    kept_trades: list[dict[str, Any]] = []
    newly_invalid: list[dict[str, Any]] = []
    for row in raw_existing:
        if str(row.get("status") or "") == "INVALID_CONUS_FILTER":
            continue
        book = str(row.get("book") or "")
        aoi_id = str(row.get("aoi_id") or "")
        canon_th = str(row.get("canonical_theater") or "") or resolve_canonical_theater(aoi_id)
        if book in ("BUILDUP_LONG", "SUPPLY_SHOCK_SPREAD") and not canon_th:
            bad = dict(row)
            bad["status"] = "INVALID_CONUS_FILTER"
            bad["canonical_theater"] = None
            newly_invalid.append(bad)
            continue
        tagged = dict(row)
        tagged["canonical_theater"] = canon_th
        kept_trades.append(tagged)

    if newly_invalid:
        import pyarrow as pa

        prev_inv = (
            pq.read_table(invalid_archive_path).to_pylist()
            if invalid_archive_path.exists()
            else []
        )
        seen_inv = {str(r.get("trade_id") or "") for r in prev_inv}
        merged_inv = [
            *prev_inv,
            *[r for r in newly_invalid if str(r.get("trade_id") or "") not in seen_inv],
        ]
        invalid_archive_path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(pa.Table.from_pylist(merged_inv), invalid_archive_path)

    all_new_trades = fade_trades + buildup_trades + spread_trades
    added_trades = 0
    seen_ids = {str(r.get("trade_id") or "") for r in kept_trades}
    for row in all_new_trades:
        tid = str(row.get("trade_id") or "")
        if tid in seen_ids:
            continue
        book = str(row.get("book") or "")
        aoi_id = str(row.get("aoi_id") or "")
        instr = str(row.get("symbol") or "BZ=F")
        canon_th = str(row.get("canonical_theater") or "") or resolve_canonical_theater(aoi_id)
        tk_dt = datetime.fromisoformat(str(row.get("t_k") or "").replace("Z", "+00:00"))
        if book in ("BUILDUP_LONG", "SUPPLY_SHOCK_SPREAD"):
            if not canon_th:
                continue
            ok_cd, _ = check_buildup_cooldown(
                canon_th,
                book,
                instr,
                tk_dt,
                kept_trades,
                cooldown_hours=cooldown_hours,
            )
            if not ok_cd:
                continue
        tagged = dict(row)
        tagged["canonical_theater"] = canon_th
        tagged["ledger_version"] = "v4_4_clean"
        tagged["episode_key"] = f"{book}|{canon_th or aoi_id}|{instr}|{tk_dt.isoformat()}"
        kept_trades.append(tagged)
        seen_ids.add(tid)
        added_trades += 1

    all_trades = sorted(
        kept_trades,
        key=lambda r: (str(r.get("t_k") or ""), str(r.get("trade_id") or "")),
    )
    import pyarrow as pa

    trades_path.parent.mkdir(parents=True, exist_ok=True)
    if all_trades:
        pq.write_table(pa.Table.from_pylist(all_trades), trades_path)
    elif trades_path.exists():
        empty_schema = pq.read_table(trades_path).schema
        pq.write_table(empty_schema.empty_table(), trades_path)

    snaps_path = shadow_dir / "verdict_snapshots.parquet"
    total_snaps = len(pq.read_table(snaps_path).to_pylist()) if snaps_path.exists() else 0

    legacy_rows_by_book: dict[str, int] = {}
    if legacy_archive_path.exists():
        for lr in pq.read_table(legacy_archive_path).to_pylist():
            tid = str(lr.get("trade_id") or "")
            if not tid.split(":", 1)[-1].startswith("ep_"):
                bk = str(lr.get("book") or "")
                legacy_rows_by_book[bk] = legacy_rows_by_book.get(bk, 0) + 1

    # Closed-loop reliability update when resolved records exist
    resolved_for_rel = [
        {
            "source_id": str(t.get("book") or "shadow_eval"),
            "outcome_label": t.get("outcome_label"),
            "p_pred": t.get("p_materialize"),
            "ref_prob": t.get("polymarket_implied_p") or 0.5,
            "t_k": t.get("t_k"),
        }
        for t in all_trades
        if str(t.get("status") or "") == "RESOLVED"
        and t.get("outcome_label") is not None
        and t.get("p_materialize") is not None
    ]
    rel_updates = update_source_reliability_history(
        resolved_for_rel,
        dsn=dsn if resolved_for_rel else None,
        window_days=90,
    )

    fade_stats = compute_shadow_summary_stats(
        [t for t in all_trades if t.get("book") == "FADE_BLUFF"],
        min_resolved_for_stats=min_res,
    )
    buildup_rows = [t for t in all_trades if t.get("book") == "BUILDUP_LONG"]
    buildup_stats = compute_shadow_summary_stats(
        buildup_rows,
        min_resolved_for_stats=min_res,
    )
    spread_stats = compute_shadow_summary_stats(
        [t for t in all_trades if t.get("book") == "SUPPLY_SHOCK_SPREAD"],
        min_resolved_for_stats=min_res,
    )
    for bname, bstats in (
        ("FADE_BLUFF", fade_stats),
        ("BUILDUP_LONG", buildup_stats),
        ("SUPPLY_SHOCK_SPREAD", spread_stats),
    ):
        brows = [t for t in all_trades if t.get("book") == bname]
        bstats["unique_aoi_episodes"] = len(
            {(str(t.get("aoi_id") or ""), str(t.get("episode_key") or "")) for t in brows}
        )
        bstats["v4_dedup_count"] = sum(
            1 for t in brows if t.get("ledger_version") == "v4_dedup"
        )
        bstats["legacy_archived_count"] = legacy_rows_by_book.get(bname, 0)
    reachable = sum(1 for v in bar_status.values() if v == "OK")
    unavailable = sum(1 for v in bar_status.values() if v != "OK")

    books: dict[str, dict[str, Any]] = {
        "FADE_BLUFF": fade_stats,
        "BUILDUP_LONG": buildup_stats,
        "SUPPLY_SHOCK_SPREAD": spread_stats,
    }
    report: dict[str, Any] = {
        "generated_at": datetime.now(UTC).isoformat(),
        "mode": "READ_ONLY_PAPER_LEDGER",
        "execution_assumptions": {
            "latency_minutes": latency_min,
            "spread_bps": float(assumptions.get("spread_bps", 8.0)),
            "fee_bps": float(assumptions.get("fee_bps", 5.0)),
            "slippage_bps": float(assumptions.get("slippage_bps", 7.0)),
            "futures_roll_bps": futures_roll_bps,
            "total_cost_bps": cost_bps,
            "max_loss_per_event_pct": max_loss_pct,
            "safety_margin_prob": float(assumptions.get("safety_margin_prob", 0.04)),
            "episode_cooldown_hours": cooldown_hours,
        },
        "watchlist_status": bar_status,
        "watchlist_reachable": reachable,
        "watchlist_unavailable": unavailable,
        "verdict_snapshots_total": total_snaps,
        "verdict_snapshots_added": added_snaps,
        "episodes_kept": len(episodes),
        "episodes_suppressed_cooldown": suppressed_dupes,
        "market_bars_added": added_bars,
        "shadow_trades_added": added_trades,
        "reliability_updates_count": len(rel_updates),
        "books": books,
        "sample_status": (
            "MATURE"
            if all(bs["sample_status"] == "MATURE" for bs in books.values())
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
        "# Neton v4 `shadow_eval` Paper Ledger Report",
        "",
        f"- Generated UTC: `{report['generated_at']}` | Mode: `READ_ONLY_PAPER_LEDGER`",
        f"- Execution Assumptions: latency=`{latency_min}m`, spread=`{sp_bps}bps`, "
        f"fee=`{fe_bps}bps`, slippage=`{sl_bps}bps`, roll=`{futures_roll_bps}bps` "
        f"(total=`{cost_bps}bps`), max_loss_cap=`{max_loss_pct}%`, "
        f"cooldown=`{cooldown_hours}h`",
        f"- Watchlist Proxies: `{reachable}` reachable / `{unavailable}` `UNAVAILABLE`",
        f"- Immutable Verdict Snapshots: `{total_snaps}` (`+{added_snaps}` added) | "
        f"Episodes kept: `{len(episodes)}` (`{suppressed_dupes}` suppressed)",
        f"- Source Reliability Updates: `{len(rel_updates)}`",
        "",
        "## Segregated Shadow Books",
        "",
        "| Book | n_trades | unique_ep | v4_dedup | legacy_arch | PENDING_OPEN | RESOLVED "
        "| Sample Status | BSS vs PM | Net Return | Hit Rate | Sharpe | Sortino | Max DD |",
        "|---|---:|---:|---:|---:|---:|---:|---|---:|---:|---:|---:|---:|---:|",
    ]
    for bname, bs in books.items():
        md.append(
            f"| `{bname}` | {bs['n_trades']} | {bs.get('unique_aoi_episodes', bs['n_trades'])} | "
            f"{bs.get('v4_dedup_count', 0)} | {bs.get('legacy_archived_count', 0)} | "
            f"{bs['n_pending_open']} | {bs['n_resolved']} | "
            f"`{bs['sample_status']}` | `{bs['brier_skill_vs_polymarket']}` | "
            f"`{bs['net_return']}` | `{bs['hit_rate']}` | `{bs['sharpe']}` | "
            f"`{bs['sortino']}` | `{bs['max_drawdown']}` |"
        )
    (shadow_dir / "shadow_report_latest.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
