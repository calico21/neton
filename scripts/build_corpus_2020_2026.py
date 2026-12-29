#!/usr/bin/env python3
"""Build the 2020-2026 bitemporal multi-modal Neton v4 event corpus.

Downloads/caches real public historical archives politely under
``data/corpus_2020_2026/cache/``, reuses existing 2026 benchmark caches for the
14 locked cases, and writes:
  - ``data/corpus_2020_2026/panel_v4.parquet``
  - ``data/corpus_2020_2026/corpus_summary.json``
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.quant.corpus import (  # noqa: E402
    DEFAULT_CACHE_DIR,
    DEFAULT_CORPUS_DIR,
    DEFAULT_REGISTRY_PATH,
    build_panel,
    fetch_all_corpus_caches,
    load_events_registry,
    summarize_corpus_table,
)


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Build Neton v4 2020-2026 historical event corpus."
    )
    parser.add_argument("--registry", type=Path, default=DEFAULT_REGISTRY_PATH)
    parser.add_argument("--corpus-dir", type=Path, default=DEFAULT_CORPUS_DIR)
    parser.add_argument("--cache-dir", type=Path, default=DEFAULT_CACHE_DIR)
    parser.add_argument("--max-workers", type=int, default=6)
    parser.add_argument("--execution-lag-days", type=int, default=1)
    parser.add_argument("--skip-fetch", action="store_true")
    parser.add_argument("--skip-gdelt", action="store_true")
    parser.add_argument("--skip-firms", action="store_true")
    parser.add_argument("--skip-cdse", action="store_true")
    args = parser.parse_args()

    t_start = time.monotonic()
    events = load_events_registry(args.registry)
    n_pos = sum(1 for e in events if int(e["label"]) == 1)
    n_neg = len(events) - n_pos
    n_2026 = sum(1 for e in events if bool(e.get("is_2026_benchmark")))
    print(
        f"[corpus] Loaded {len(events)} events (pos={n_pos}, neg={n_neg}, "
        f"locked_2026={n_2026}) from {args.registry}",
        flush=True,
    )

    fetch_summary: dict[str, object] = {"skipped": True}
    if not args.skip_fetch:
        fetch_summary = fetch_all_corpus_caches(
            events,
            args.cache_dir,
            max_workers=args.max_workers,
            fetch_gdelt=not args.skip_gdelt,
            fetch_firms=not args.skip_firms,
            fetch_cdse=not args.skip_cdse,
            log_progress=True,
        )

    panel_path = args.corpus_dir / "panel_v4.parquet"
    summary_path = args.corpus_dir / "corpus_summary.json"
    table = build_panel(
        events,
        args.cache_dir,
        execution_lag_days=args.execution_lag_days,
        horizons=(1, 5, 20),
        output_path=panel_path,
    )
    summary = summarize_corpus_table(table)
    summary["fetch_summary"] = fetch_summary
    summary["elapsed_s"] = round(time.monotonic() - t_start, 2)
    summary_path.parent.mkdir(parents=True, exist_ok=True)
    summary_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")

    print(f"[panel] Wrote {table.num_rows} rows x {table.num_columns} cols -> {panel_path}")
    print(f"[summary] Wrote -> {summary_path} (elapsed={summary['elapsed_s']:.1f}s)")
    print("\n--- Per-Modality Coverage ---")
    for mod, info in summary["coverage"].items():
        print(
            f"  {mod:<10s} OBSERVED={info['observed']:>2}/{summary['n_total']} "
            f"({info['observed_pct']:>5.1f}%) DEGRADED={info['degraded']:>2} "
            f"MISSING={info['missing_historical']:>2}"
        )

    print("\n--- Standalone ROC-AUC (ALL vs excl-2026 vs only-2026) ---")
    by_ex = {r["feature"]: r for r in summary["standalone_auc_excl_2026"]}
    by_26 = {r["feature"]: r for r in summary["standalone_auc_only_2026"]}
    hdr = (
        f"  {'Feature':<26s} {'AUC_all':>8s} {'n':>4s} "
        f"{'AUC_ex26':>8s} {'n_ex':>4s} {'AUC_26':>8s} {'Flag_all'}"
    )
    print(hdr)
    for row in summary["standalone_auc_all"]:
        fn = row["feature"]
        r_ex = by_ex[fn]
        r_26 = by_26[fn]
        a_all = f"{row['roc_auc']:.4f}" if row["roc_auc"] is not None else "   N/A"
        a_ex = f"{r_ex['roc_auc']:.4f}" if r_ex["roc_auc"] is not None else "   N/A"
        a_26 = f"{r_26['roc_auc']:.4f}" if r_26["roc_auc"] is not None else "   N/A"
        print(
            f"  {fn:<26s} {a_all:>8s} {row['n_valid']:>4d} {a_ex:>8s} "
            f"{r_ex['n_valid']:>4d} {a_26:>8s} {row['flag']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
