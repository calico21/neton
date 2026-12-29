#!/usr/bin/env python3
"""Run the Neton v4 OMNISCIENCE 4-arm Purged & Embargoed Walk-Forward CV ablation.

Outputs:
- ``data/backtests/v4_omniscience_ablation.json``
- ``data/backtests/v4_omniscience_ablation.md``
- Appends immutable trial rows to ``data/backtests/experiment_registry.parquet``
  (and PostgreSQL ``v4_experiment_registry`` when ``--dsn`` or ``DATABASE_URL`` is set).
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.quant.dsr_registry import DEFAULT_REGISTRY_PARQUET  # noqa: E402
from pipeline.quant.walkforward_ml import (  # noqa: E402
    DEFAULT_ABLATION_JSON,
    DEFAULT_ABLATION_MD,
    DEFAULT_PANEL_PATH,
    DEFAULT_V32_REPORT_PATH,
    run_v4_ablation,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run Neton v4 OMNISCIENCE 4-arm ablation with PSR/DSR registry."
    )
    parser.add_argument("--panel", type=Path, default=ROOT / DEFAULT_PANEL_PATH)
    parser.add_argument("--v32-report", type=Path, default=ROOT / DEFAULT_V32_REPORT_PATH)
    parser.add_argument("--out-json", type=Path, default=ROOT / DEFAULT_ABLATION_JSON)
    parser.add_argument("--out-md", type=Path, default=ROOT / DEFAULT_ABLATION_MD)
    parser.add_argument("--registry", type=Path, default=ROOT / DEFAULT_REGISTRY_PARQUET)
    parser.add_argument(
        "--dsn",
        type=str,
        default=os.environ.get("NETON_DATABASE_URL") or os.environ.get("DATABASE_URL"),
    )
    parser.add_argument("--no-torch", action="store_true")
    parser.add_argument("--n-splits", type=int, default=5)
    parser.add_argument("--purge-days", type=int, default=20)
    parser.add_argument("--embargo-pct", type=float, default=0.05)
    args = parser.parse_args()

    run_v4_ablation(
        args.panel,
        v32_report_path=args.v32_report,
        try_arm_d_torch=not args.no_torch,
        out_json=args.out_json,
        out_md=args.out_md,
        registry_parquet=args.registry,
        dsn=args.dsn,
        n_splits=args.n_splits,
        purge_days=args.purge_days,
        embargo_pct=args.embargo_pct,
    )
    if args.out_md.exists():
        print(args.out_md.read_text(encoding="utf-8"))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
