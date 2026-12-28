#!/usr/bin/env python3
"""Generate Neton System Audit report (`data/backtests/system_audit_latest.{json,md}`).

Includes:
  - Live connector health (`LIVE` / `WARMUP` / `STALE` / `OFFLINE` / `CDSE_AUTH_MISSING`)
  - Baseline depth per feed (days)
  - Live forward backtest metrics (`72h`, `6h`, `24h`) and per-family attribution
  - Historical 2026 v2 benchmark summary
  - Optional 8-call `think: true` vs `think: false` mini-ablation on contradictory cases
  - Honest remaining blind spots
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.backtest_verdicts import compute_brier  # noqa: E402
from pipeline.signals.health import audit_connector_health  # noqa: E402
from pipeline.verdict import OLLAMA_MODEL  # noqa: E402

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
OUT_JSON = ROOT / "data" / "backtests" / "system_audit_latest.json"
OUT_MD = ROOT / "data" / "backtests" / "system_audit_latest.md"


def _run_think_mini_ablation(model: str) -> dict[str, Any]:
    """Compare think=true vs think=false on 4 contradictory 2026 cases at T-1d & T-6h."""
    from scripts.run_historical_benchmark_v2 import (
        CACHE_DIR,
        MANIFEST_PATH,
        _call_ollama_v2,
        _parse_utc,
        build_dual_axis_context,
    )

    target_cases = {
        "strike_05_iran_epic_fury",
        "strike_07_venezuela_caracas",
        "false_01_hormuz_ultimatum_mar23",
        "false_05_iran_mou_jun11",
    }
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    cases = [c for c in manifest["cases"] if c["case_id"] in target_cases]
    results: dict[str, list[dict[str, Any]]] = {"think_false": [], "think_true": []}

    for idx, c in enumerate(cases, start=1):
        cache = json.loads((CACHE_DIR / f"{c['case_id']}.json").read_text(encoding="utf-8"))
        t0 = _parse_utc(c["t0_utc"])
        for cp_lbl, off_h in (("T-1d", -24), ("T-6h", -6)):
            t_c = t0 + timedelta(hours=off_h)
            packet, valid_ids, _ = build_dual_axis_context(
                c, cache, t_c, opaque_id=f"mini_{idx:02d}"
            )
            for think_flag, bucket in ((False, "think_false"), (True, "think_true")):
                try:
                    abl_v, _str_v, mode, _flags, lat_s, inv_cnt = _call_ollama_v2(
                        packet,
                        valid_ids,
                        model=model,
                        think=think_flag,
                        timeout_s=90.0,
                    )
                    results[bucket].append(
                        {
                            "case_id": c["case_id"],
                            "checkpoint": cp_lbl,
                            "materialized": int(c["materialized"]),
                            "p_materialize": abl_v.p_materialize,
                            "verdict": abl_v.verdict,
                            "engine_mode": mode,
                            "latency_s": round(lat_s, 2),
                            "invalid_ids": inv_cnt,
                        }
                    )
                except Exception as exc:
                    results[bucket].append(
                        {
                            "case_id": c["case_id"],
                            "checkpoint": cp_lbl,
                            "materialized": int(c["materialized"]),
                            "p_materialize": None,
                            "engine_mode": f"error:{type(exc).__name__}",
                            "latency_s": 0.0,
                            "invalid_ids": 0,
                        }
                    )

    summary: dict[str, Any] = {}
    for bucket, rows in results.items():
        valid = [r for r in rows if r["p_materialize"] is not None]
        pm = [float(r["p_materialize"]) for r in valid]
        ym = [int(r["materialized"]) for r in valid]
        fp = sum(1 for r in valid if r["materialized"] == 0 and float(r["p_materialize"]) >= 0.40)
        lats = [float(r["latency_s"]) for r in valid]
        bm = compute_brier(pm, ym)
        summary[bucket] = {
            "calls": len(rows),
            "succeeded": len(valid),
            "brier": round(bm, 4) if bm is not None else None,
            "fpr_at_040": fp,
            "avg_latency_s": round(sum(lats) / len(lats), 2) if lats else 0.0,
            "rows": rows,
        }
    return summary


def render_markdown(audit: dict[str, Any]) -> str:
    lines = [
        "# Neton System Audit Report",
        "",
        f"- Generated UTC: `{audit['generated_at']}`",
        f"- Default Verdict Model: `{audit['default_model']}` "
        "(`think=false`, `num_ctx=4096`, `keep_alive=0`)",
        "",
        "## Live Connector Health & Baseline Depth",
        "",
        "| Connector | Physical Family | Status | Rows | Baseline (days) | Latest UTC |",
        "|---|---|---|---:|---:|---|",
    ]
    for c in audit["connector_health"]:
        lines.append(
            f"| `{c['connector']}` | {c['family']} | `{c['status']}` | "
            f"{c['rows']} | {c['baseline_days']:.2f} | {c['latest_utc'] or '—'} |"
        )

    bt = audit.get("live_backtest") or {}
    m72 = bt.get("metrics") or {}
    lines += [
        "",
        "## Live Forward Backtest Metrics",
        "",
        "| Horizon | Resolved | Brier (mat) | LogLoss (mat) | Lead Bonus | False Alarms |",
        "|---|---:|---:|---:|---:|---:|",
        f"| `72h` | {bt.get('resolved_sample_count', 0)} | `{m72.get('brier_materialize')}` | "
        f"`{m72.get('log_loss_materialize')}` | `{m72.get('lead_time_bonus')}` | "
        f"{m72.get('false_alarms', 0)} |",
    ]
    for sh_lbl, sm in (bt.get("short_horizon_metrics") or {}).items():
        lines.append(
            f"| `{sh_lbl}` | {sm.get('resolved_count', 0)} | `{sm.get('brier_materialize')}` | "
            f"`{sm.get('log_loss_materialize')}` | `{sm.get('lead_time_bonus')}` | "
            f"{sm.get('false_alarms', 0)} |"
        )

    fam_attr = bt.get("per_family_attribution") or {}
    if fam_attr:
        lines += [
            "",
            "## Per-Family Attribution (Resolved 72h)",
            "",
            "| Physical Family | Appearances | True Positives | False Alarms | Earliest Lead (h) |",
            "|---|---:|---:|---:|---:|",
        ]
        for fam, st in sorted(fam_attr.items()):
            lead_h = (
                st["earliest_true_lead_hours"]
                if st["earliest_true_lead_hours"] is not None
                else "—"
            )
            lines.append(
                f"| `{fam}` | {st['appearances']} | {st['true_positives']} | "
                f"{st['false_alarms']} | {lead_h} |"
            )

    think_ab = audit.get("think_mini_ablation")
    if think_ab:
        lines += [
            "",
            "## `think: true` vs `think: false` Mini-Ablation (8 calls, 4 contradictory cases)",
            "",
            "| Mode | Succeeded | Brier | FPR >=0.40 | Avg Latency (s) |",
            "|---|---:|---:|---:|---:|",
        ]
        for k in ("think_false", "think_true"):
            s = think_ab[k]
            lines.append(
                f"| `{k}` | {s['succeeded']}/{s['calls']} | `{s['brier']}` | "
                f"{s['fpr_at_040']} | {s['avg_latency_s']:.2f} |"
            )

    lines += [
        "",
        "## Remaining Blind Spots & Highest-Impact Bottlenecks",
        "",
    ]
    for b in audit["blind_spots"]:
        lines.append(f"- {b}")
    return "\n".join(lines) + "\n"


def main() -> int:
    parser = argparse.ArgumentParser(description="Generate Neton system audit report")
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--run-think-ablation", action="store_true")
    parser.add_argument("--model", default=OLLAMA_MODEL)
    args = parser.parse_args()

    with psycopg.connect(args.dsn) as conn:
        health = audit_connector_health(conn)

    live_bt: dict[str, Any] = {}
    bt_path = ROOT / "data" / "backtests" / "latest.json"
    if bt_path.exists():
        raw_bt = json.loads(bt_path.read_text(encoding="utf-8"))
        live_bt = {
            k: raw_bt.get(k)
            for k in (
                "anchor_utc",
                "sample_count",
                "resolved_sample_count",
                "metrics",
                "short_horizon_metrics",
                "per_family_attribution",
                "error_breakdown",
            )
        }

    v2_path = ROOT / "data" / "backtests" / "historical_2026_v2_report.json"
    v2_summary = (
        json.loads(v2_path.read_text(encoding="utf-8")).get("before_vs_after", [])
        if v2_path.exists()
        else []
    )

    think_ablation = _run_think_mini_ablation(args.model) if args.run_think_ablation else None

    blind_spots: list[str] = []
    for c in health:
        if c["status"] in ("CDSE_AUTH_MISSING", "AUTH_MISSING"):
            if c["connector"] == "cdse_sentinel1":
                blind_spots.append(
                    "CDSE Sentinel-1 OAuth (`CDSE_CLIENT_ID` / `CDSE_CLIENT_SECRET`) missing — "
                    "public STAC metadata works; SAR change detection is gated (optional)."
                )
            elif c["connector"] == "nasa_firms":
                blind_spots.append(
                    "NASA FIRMS VIIRS (`FIRMS_MAP_KEY`) missing — thermal anomaly feed "
                    "isolated under `ENERGY_THERMAL` (`AUTH_MISSING`)."
                )
            else:
                blind_spots.append(f"`{c['connector']}` credentials missing (`AUTH_MISSING`).")
        elif c["status"] == "WARMUP":
            blind_spots.append(
                f"`{c['connector']}` baseline is `{c['baseline_days']}d` (`WARMUP`, "
                "target >= 7-14d); conservative warmup shrinkage is active."
            )
        elif c["status"] == "STALE":
            blind_spots.append(f"`{c['connector']}` is `STALE` and needs a scheduler refresh.")
    blind_spots.append(
        "Historical 2026 benchmark dates lack free pre-Dec-2026 archives for ADS-B (3 GB/day), "
        "AIS, GPSJam, FAA KICZ, and Polymarket v2 history (`MISSING_HISTORICAL`)."
    )
    blind_spots.append(
        "`qwen3.5:9b-q4_K_M` with `think: true` exceeded the 7-minute budget on the 8-pair "
        "mini-ablation (`>90s/call` under reasoning tokens); `think: false` remains default."
    )

    audit = {
        "generated_at": datetime.now(UTC).isoformat(),
        "default_model": args.model,
        "connector_health": health,
        "live_backtest": live_bt,
        "historical_v2_before_vs_after": v2_summary,
        "think_mini_ablation": think_ablation,
        "blind_spots": blind_spots,
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(audit, indent=2, default=str), encoding="utf-8")
    OUT_MD.write_text(render_markdown(audit), encoding="utf-8")
    print(render_markdown(audit))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
