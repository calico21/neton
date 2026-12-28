#!/usr/bin/env python3
"""Run Neton's strict bitemporal Situation Verdict backtest and save artifacts."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

import psycopg

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.backtest_verdicts import (  # noqa: E402
    DEFAULT_OUTPUT_JSON,
    DEFAULT_OUTPUT_MD,
    run_bitemporal_backtest,
    save_backtest_artifacts,
)
from pipeline.verdict import generate_and_persist_verdicts  # noqa: E402

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"


def main() -> int:
    parser = argparse.ArgumentParser(description="Run bitemporal Verdict Engine backtest")
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--days-back", type=int, default=5)
    parser.add_argument("--horizon-hours", type=int, default=72)
    parser.add_argument("--max-targets", type=int, default=8)
    parser.add_argument("--use-ollama", action="store_true", help="Call local Ollama (GPU mutex)")
    parser.add_argument("--no-intraday", action="store_true", help="Daily cutoffs only")
    parser.add_argument("--persist-live", action="store_true", help="Persist T0 verdicts to DB")
    parser.add_argument("--out-json", default=str(DEFAULT_OUTPUT_JSON))
    parser.add_argument("--out-md", default=str(DEFAULT_OUTPUT_MD))
    args = parser.parse_args()

    with psycopg.connect(args.dsn) as conn:
        report = run_bitemporal_backtest(
            conn,
            days_back=args.days_back,
            horizon_hours=args.horizon_hours,
            max_targets=args.max_targets,
            use_ollama=args.use_ollama,
            include_intraday=not args.no_intraday,
        )
        j_path, m_path = save_backtest_artifacts(
            report,
            json_path=Path(args.out_json),
            md_path=Path(args.out_md),
        )
        if args.persist_live:
            saved = generate_and_persist_verdicts(
                conn,
                use_ollama=args.use_ollama,
                persist=True,
                max_targets=12,
            )
            print(f"Persisted {len(saved)} live verdicts to PostgreSQL.")

    m = report["metrics"]
    print("\n=== NETON BITEMPORAL VERDICT BACKTEST ===")
    print(f"Anchor UTC   : {report['anchor_utc']}")
    print(
        f"Horizon      : {report['horizon_hours']}h | "
        f"Samples: {report['sample_count']} ({report['resolved_sample_count']} resolved, "
        f"{report['target_count']} targets)"
    )
    print(f"Engine Mode  : {report['engine_mode']}")
    print(
        f"Brier (mat)  : {m['brier_materialize']}  "
        f"| LogLoss (mat)  : {m['log_loss_materialize']}  [resolved]"
    )
    print(
        f"Brier (noise): {m['brier_noise_or_spin']}  "
        f"| LogLoss (noise): {m['log_loss_noise_or_spin']}  [resolved]"
    )
    rm = report.get("raw_all_metrics") or {}
    if rm:
        print(
            f"Raw All      : Brier(mat)={rm.get('brier_materialize')} "
            f"LogLoss(mat)={rm.get('log_loss_materialize')} "
            f"[incl. pre-ingestion & pending T0]"
        )
    print(
        f"Lead Bonus   : {m['lead_time_bonus']}  "
        f"| Spin Reject    : {m['spin_rejection_score']}  "
        f"| False Alarms: {m['false_alarms']}"
    )
    print(f"Breakdown    : {report['error_breakdown']}\n")

    print(f"{'DAY':<6} {'TARGET':<24} {'p_mat':>5} {'ERROR_TYPE':<20} {'OUTCOME':<28} VERDICT")
    print("-" * 124)
    for r in report["top_discrepancies"][:12]:
        print(
            f"{r['day']:<6} {r['target_name'][:23]:<24} {r['p_materialize']:>5.2f} "
            f"{r['error_type']:<20} {r['outcome_reason'][:27]:<28} {r['verdict']}"
        )
    print(f"\nSaved: {j_path} & {m_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
