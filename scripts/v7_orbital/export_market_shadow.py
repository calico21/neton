#!/usr/bin/env python3
"""Read-only market shadow ledger exporter for Neton v7.

Strictly read-only contextual reference: reads frozen certification reports
from `/home/alexr/Neton/data/v6_titan/` and (if present) `/home/alexr/Neton_v62/`
without mutating either repo, never invents numbers, and emits a validated
`MarketShadowPayload` JSON.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq

# Ensure `/home/alexr/Neton_v7` is importable when invoked as a standalone script.
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from pipeline.v7_orbital.contracts import (  # noqa: E402
    MarketShadowPayload,
    MarketShadowStrategy,
)

DEFAULT_V61_REPORT = Path("/home/alexr/Neton/data/v6_titan/v6_1_certification_report.json")
DEFAULT_ACI_PARQUET = Path("/home/alexr/Neton/data/v6_titan/engine_d_aci_full_2010_2026.parquet")
DEFAULT_V62_MANIFEST = Path(
    "/home/alexr/Neton_v62/docs/PROSPECTIVE_2027_V6_2_CANDIDATE_MANIFEST.md"
)
DEFAULT_V62_REPORT = Path(
    "/home/alexr/Neton_v62/data/v6_2_apex/v6_2_apex_certification_report.json"
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _pct(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return round(float(val) * 100.0, 2)
    except (TypeError, ValueError):
        return None


def _num(val: Any) -> float | None:
    if val is None:
        return None
    try:
        return round(float(val), 4)
    except (TypeError, ValueError):
        return None


def _classify_aci_regime(ratio: float | None) -> str:
    if ratio is None:
        return "UNKNOWN"
    if ratio < 0.85:
        return "COMPRESSED"
    if ratio <= 1.15:
        return "NORMAL"
    if ratio <= 1.50:
        return "ELEVATED"
    return "STRESSED"


def _read_latest_aci(aci_path: Path) -> tuple[float | None, str, str | None]:
    if not aci_path.exists():
        return None, "UNKNOWN", None
    table = pq.read_table(aci_path, columns=["date", "aci_width_ratio_mkt"])
    if table.num_rows == 0:
        return None, "UNKNOWN", None
    dates = table.column("date").to_pylist()
    ratios = table.column("aci_width_ratio_mkt").to_pylist()
    latest_idx = max(range(len(dates)), key=lambda i: str(dates[i] or ""))
    raw_ratio = ratios[latest_idx]
    ratio = round(float(raw_ratio), 4) if raw_ratio is not None else None
    return ratio, _classify_aci_regime(ratio), str(dates[latest_idx])


def _extract_v61_strategies(report: dict[str, Any]) -> list[MarketShadowStrategy]:
    commit = str(report.get("git_commit", "unknown"))
    window_key = "STITCHED_2010_2026"
    strategies: list[MarketShadowStrategy] = []

    v61_full = report.get("ablation", {}).get("V61_TITAN_FULL", {}).get("windows", {})
    stitched_tv10 = v61_full.get(window_key, {}).get("tv10", {}).get("net_25bps", {})
    strategies.append(
        MarketShadowStrategy(
            strategy_id="V61_TITAN_FULL_TV10",
            label="v6.1 Titan Full (TV10, net 25bps)",
            source_commit=commit,
            window=window_key,
            sharpe_net=_num(stitched_tv10.get("sharpe")),
            sortino_net=_num(stitched_tv10.get("sortino")),
            max_dd_pct=_pct(stitched_tv10.get("max_dd")),
            ann_return_pct=_pct(stitched_tv10.get("cagr")),
            note="Read-only historical reference; 2025-2026 is EXPOSED_REGRESSION_CHECK.",
        )
    )

    stitched_raw = v61_full.get(window_key, {}).get("raw", {}).get("net_25bps", {})
    strategies.append(
        MarketShadowStrategy(
            strategy_id="V61_TITAN_FULL_RAW",
            label="v6.1 Titan Full (RAW, net 25bps)",
            source_commit=commit,
            window=window_key,
            sharpe_net=_num(stitched_raw.get("sharpe")),
            sortino_net=_num(stitched_raw.get("sortino")),
            max_dd_pct=_pct(stitched_raw.get("max_dd")),
            ann_return_pct=_pct(stitched_raw.get("cagr")),
            note="Read-only historical reference; unlevered raw sleeve blend.",
        )
    )

    v60_ref = report.get("v6_0_t4_reference", {}).get(window_key, {}).get("net_25bps", {})
    strategies.append(
        MarketShadowStrategy(
            strategy_id="V60_T4_REFERENCE",
            label="v6.0 T4 Reference (net 25bps)",
            source_commit=commit,
            window=window_key,
            sharpe_net=_num(v60_ref.get("sharpe")),
            sortino_net=_num(v60_ref.get("sortino")),
            max_dd_pct=_pct(v60_ref.get("max_dd")),
            ann_return_pct=_pct(v60_ref.get("cagr")),
            note="Read-only v6.0 baseline carried inside v6.1 certification report.",
        )
    )

    benchmarks = report.get("benchmarks", {})
    for bid, label in (("SPY_BH", "SPY Buy & Hold Benchmark"), ("B60_40", "60/40 Benchmark")):
        b_data = benchmarks.get(bid, {}).get(window_key, {})
        strategies.append(
            MarketShadowStrategy(
                strategy_id=bid,
                label=label,
                source_commit=commit,
                window=window_key,
                sharpe_net=_num(b_data.get("sharpe")),
                sortino_net=_num(b_data.get("sortino")),
                max_dd_pct=_pct(b_data.get("max_dd")),
                ann_return_pct=_pct(b_data.get("cagr")),
                note="Read-only passive benchmark context.",
            )
        )
    return strategies


def _extract_v62_strategy(
    manifest_path: Path,
    report_path: Path,
) -> MarketShadowStrategy:
    if report_path.exists():
        r62 = json.loads(report_path.read_text(encoding="utf-8"))
        commit = str(r62.get("git_commit", "b0f670f"))
        tier = str(r62.get("winning_tier", "T6_DIRECT_PRIME_BLEND_T3"))
        t6 = (
            r62.get("models", {})
            .get("T6_DIRECT_T3_1_0x_REGT_PM", {})
            .get("STITCHED_2010_2026", {})
            .get("summary", {})
        )
        return MarketShadowStrategy(
            strategy_id=tier,
            label="v6.2 Apex T6 Direct Blend T3 (1.0x Reg-T PM, net 25bps)",
            source_commit=commit,
            window="STITCHED_2010_2026",
            sharpe_net=_num(t6.get("sr_prime_25")),
            sortino_net=_num(t6.get("sortino_mar0")),
            max_dd_pct=_pct(t6.get("max_dd")),
            ann_return_pct=_pct(t6.get("cagr")),
            note=(
                f"Verdict={r62.get('verdict', 'UNKNOWN')} "
                f"(gates={r62.get('gates_passed', 'n/a')}); 2025-2026 is EXPOSED_REGRESSION_CHECK."
            ),
        )

    note = (
        f"Referenced in {manifest_path.name}; summary JSON not found under "
        "/home/alexr/Neton_v62/data/ — metrics withheld as None."
        if manifest_path.exists()
        else "v6.2 manifest and summary JSON unavailable — metrics withheld as None."
    )
    return MarketShadowStrategy(
        strategy_id="T6_DIRECT_PRIME_BLEND_T3",
        label="v6.2 Apex T6 Direct Blend T3 (unverified metrics)",
        source_commit="v6.2-titan-apex",
        window="STITCHED_2010_2026",
        sharpe_net=None,
        sortino_net=None,
        max_dd_pct=None,
        ann_return_pct=None,
        note=note,
    )


def build_market_shadow_payload(
    *,
    v61_report_path: Path = DEFAULT_V61_REPORT,
    aci_parquet_path: Path = DEFAULT_ACI_PARQUET,
    v62_manifest_path: Path = DEFAULT_V62_MANIFEST,
    v62_report_path: Path = DEFAULT_V62_REPORT,
) -> MarketShadowPayload:
    """Build strictly read-only `MarketShadowPayload` from verified v6/v6.2 files."""
    sources: dict[str, str] = {}
    strategies: list[MarketShadowStrategy] = []

    if v61_report_path.exists():
        report = json.loads(v61_report_path.read_text(encoding="utf-8"))
        v61_sha = _sha256_file(v61_report_path)
        sources["v6_1_certification_report"] = f"{v61_report_path} (sha256={v61_sha})"
        strategies.extend(_extract_v61_strategies(report))
    else:
        sources["v6_1_certification_report"] = f"MISSING: {v61_report_path}"

    if v62_manifest_path.exists():
        sources["v6_2_candidate_manifest"] = (
            f"{v62_manifest_path} (sha256={_sha256_file(v62_manifest_path)})"
        )
    if v62_report_path.exists():
        sources["v6_2_apex_report"] = f"{v62_report_path} (sha256={_sha256_file(v62_report_path)})"
    strategies.append(_extract_v62_strategy(v62_manifest_path, v62_report_path))

    aci_ratio, aci_regime, aci_date = _read_latest_aci(aci_parquet_path)
    if aci_parquet_path.exists():
        sources["engine_d_aci_parquet"] = (
            f"{aci_parquet_path} (latest_date={aci_date}, sha256={_sha256_file(aci_parquet_path)})"
        )
    else:
        sources["engine_d_aci_parquet"] = f"MISSING: {aci_parquet_path}"

    return MarketShadowPayload(
        generated_at_utc=datetime.now(UTC).isoformat(),
        read_only=True,
        aci_vol_ratio_latest=aci_ratio,
        aci_regime_label=aci_regime,
        strategies=strategies,
        sources=sources,
    )


def main() -> int:
    parser = argparse.ArgumentParser(description="Export read-only Neton v7 market shadow ledger.")
    parser.add_argument(
        "--output",
        type=Path,
        default=None,
        help="Optional output JSON path. Prints JSON to stdout if omitted.",
    )
    args = parser.parse_args()

    payload = build_market_shadow_payload()
    encoded = payload.model_dump_json(indent=2)
    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded + "\n", encoding="utf-8")
    else:
        print(encoded)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
