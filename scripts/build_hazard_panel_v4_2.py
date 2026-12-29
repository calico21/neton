#!/usr/bin/env python3
"""CLI to populate 7-year continuous hazard caches and build hazard_panel_v4_2.parquet."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

from pipeline.quant.corpus.archive_fetcher import DEFAULT_CACHE_DIR
from pipeline.quant.hazard_panel import (
    DEFAULT_HAZARD_CACHE_DIR,
    DEFAULT_OUT_PARQUET,
    DEFAULT_OUT_SUMMARY,
    build_hazard_panel_v4_2,
    fetch_all_hazard_caches,
)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Build the continuous 2020-2026 daily theater-day hazard panel (v4.2)."
    )
    parser.add_argument("--fetch-only", action="store_true", help="Populate disk caches only.")
    parser.add_argument("--skip-gdelt", action="store_true", help="Skip daily GDELT 12Z downloads.")
    parser.add_argument("--force", action="store_true", help="Force re-fetch of cached streams.")
    parser.add_argument("--gdelt-workers", type=int, default=10, help="Bounded GDELT worker count.")
    parser.add_argument("--start-date", default="2020-01-01")
    parser.add_argument("--end-date", default="2026-12-29")
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_HAZARD_CACHE_DIR)
    parser.add_argument("--corpus-cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--out-parquet", type=Path, default=DEFAULT_OUT_PARQUET)
    parser.add_argument("--out-summary", type=Path, default=DEFAULT_OUT_SUMMARY)
    args = parser.parse_args(argv)

    fetch_summary = fetch_all_hazard_caches(
        start_date=args.start_date,
        end_date=args.end_date,
        cache_dir=args.cache_dir,
        skip_gdelt_download=args.skip_gdelt,
        gdelt_workers=args.gdelt_workers,
        force=args.force,
    )
    if args.fetch_only:
        print(json.dumps({"mode": "fetch_only", "fetch_summary": fetch_summary}, indent=2))
        return 0

    table = build_hazard_panel_v4_2(
        start_date=args.start_date,
        end_date=args.end_date,
        cache_dir=args.cache_dir,
        corpus_cache_dir=args.corpus_cache_dir,
        out_parquet=args.out_parquet,
        out_summary=args.out_summary,
        skip_gdelt_download=args.skip_gdelt,
    )
    summary_text = args.out_summary.read_text(encoding="utf-8")
    summary_obj = json.loads(summary_text)
    print(
        json.dumps(
            {
                "mode": "build",
                "num_rows": table.num_rows,
                "num_cols": table.num_columns,
                "fetch_summary": fetch_summary,
                "n_primary_onsets": summary_obj.get("n_primary_onsets"),
                "n_bluff_deescalation_days": summary_obj.get("n_bluff_deescalation_days"),
                "out_parquet": str(args.out_parquet),
                "out_summary": str(args.out_summary),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
