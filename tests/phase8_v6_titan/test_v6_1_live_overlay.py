"""Unit tests for the additive 2027+ live-bar overlay and v6.1 logger upgrades."""

from __future__ import annotations

import hashlib
import json
from datetime import date
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from scripts.v6_titan.log_prospective_2027 import (
    DAILY_LOG_SCHEMA,
    append_parquet_row,
    extract_engine_d_live_forecast,
    reconcile_prime_pnl,
)
from scripts.v6_titan.refresh_live_overlay_2027 import (
    YAHOO_BAR_SCHEMA,
    append_new_rows_parquet,
    is_us_market_holiday,
    merge_yahoo_bars_with_sealed,
    verify_sealed_parquet_hashes,
)


def test_sealed_parquet_hashes_unchanged() -> None:
    verified = verify_sealed_parquet_hashes()
    assert len(verified) == 8
    doc = json.loads(Path("docs/PROSPECTIVE_2027_V6_1_FILE_HASHES.json").read_text("utf-8"))
    for entry in doc["frozen_artifact_parquet"]:
        fp = Path(entry["path"])
        assert fp.exists()
        assert hashlib.sha256(fp.read_bytes()).hexdigest() == entry["sha256"]


def test_overlay_merges_cleanly_with_t_minus_1_lag_and_idempotency(tmp_path: Path) -> None:
    ov_path = tmp_path / "yahoo_etfs_2027.parquet"
    rows_batch_1 = [
        # Pre-cutoff row must be ignored by merge_yahoo_bars_with_sealed
        {
            "date": "2026-12-29",
            "symbol": "SPY",
            "open": 599.0,
            "high": 601.0,
            "low": 598.0,
            "close": 600.0,
            "adj_close": 600.0,
            "volume": 1000.0,
            "fetched_at_utc": "2026-12-30T22:15:00+00:00",
        },
        {
            "date": "2027-01-04",
            "symbol": "SPY",
            "open": 600.0,
            "high": 605.0,
            "low": 599.0,
            "close": 604.0,
            "adj_close": 604.0,
            "volume": 1200.0,
            "fetched_at_utc": "2027-01-04T22:15:00+00:00",
        },
        {
            "date": "2027-01-05",
            "symbol": "SPY",
            "open": 604.0,
            "high": 606.0,
            "low": 602.0,
            "close": 605.0,
            "adj_close": 605.0,
            "volume": 1100.0,
            "fetched_at_utc": "2027-01-05T22:15:00+00:00",
        },
    ]
    added1 = append_new_rows_parquet(
        ov_path, rows_batch_1, schema=YAHOO_BAR_SCHEMA, key_cols=("date", "symbol")
    )
    assert added1 == 3
    # Re-appending same keys must be idempotent (0 added, zero overwrite)
    added2 = append_new_rows_parquet(
        ov_path, rows_batch_1, schema=YAHOO_BAR_SCHEMA, key_cols=("date", "symbol")
    )
    assert added2 == 0

    sealed_dates = ["2026-12-28", "2026-12-29"]
    sealed_syms = ["SPY", "TLT"]
    sealed_px = np.array([[598.0, 95.0], [600.0, 95.5]], dtype=np.float64)
    # Respect max_date (strict t-1 completed bar cutoff excludes 2027-01-05)
    m_dates, m_px, n_add = merge_yahoo_bars_with_sealed(
        sealed_dates, sealed_syms, sealed_px, ov_path, max_date="2027-01-04"
    )
    assert n_add == 1
    assert m_dates == ["2026-12-28", "2026-12-29", "2027-01-04"]
    assert m_px.shape == (3, 2)
    assert np.isclose(m_px[2, 0], 604.0)
    # Missing TLT on 2027-01-04 carries forward last completed close (95.5)
    assert np.isclose(m_px[2, 1], 95.5)
    # Original sealed array untouched
    assert sealed_px.shape == (2, 2)


def test_us_market_holiday_detection() -> None:
    assert is_us_market_holiday(date(2027, 1, 1)) is True  # New Year's Day (Fri)
    assert is_us_market_holiday(date(2027, 1, 2)) is True  # Saturday
    assert is_us_market_holiday(date(2027, 1, 3)) is True  # Sunday
    assert is_us_market_holiday(date(2027, 1, 4)) is False  # Regular Monday
    assert is_us_market_holiday(date(2027, 1, 18)) is True  # MLK Day
    assert is_us_market_holiday(date(2027, 3, 26)) is True  # Good Friday
    assert is_us_market_holiday(date(2027, 7, 5)) is True  # Independence Day observed (Mon)
    assert is_us_market_holiday(date(2027, 11, 25)) is True  # Thanksgiving


def test_realistic_prime_rebate_math_on_337x_gross_099x_net() -> None:
    # Build exact TV10 book with Gross = 3.37x, Net = 0.99x => L = 2.18x, S = 1.19x
    # (since L + S = 3.37 and L - S = 0.99)
    w_etf_tv10 = np.array([2.00, -1.00], dtype=np.float64)
    w_stk_tv10 = np.array([0.18, -0.19], dtype=np.float64)
    pnl_25 = -0.000143
    dgs2 = 0.0485  # 4.85%

    out = reconcile_prime_pnl(
        w_etf_tv10=w_etf_tv10,
        w_stk_tv10=w_stk_tv10,
        pnl_tv10_net_25bps=pnl_25,
        dgs2_rate_ann=dgs2,
    )
    assert np.isclose(out["long_notional_tv10"], 2.18)
    assert np.isclose(out["short_notional_tv10"], 1.19)
    exp_debit = (2.18 - 1.0) * ((0.0485 + 0.0050) / 252.0)
    exp_rebate = 1.19 * ((0.0485 - 0.0040) / 252.0)
    exp_borrow = 0.19 * (0.0100 / 252.0)
    exp_prime = pnl_25 - exp_debit + exp_rebate - exp_borrow
    assert np.isclose(out["drag_tv10_prime_long_debit"], exp_debit)
    assert np.isclose(out["credit_tv10_prime_short_rebate"], exp_rebate)
    assert np.isclose(out["pnl_tv10_net_realistic_prime"], exp_prime)


def test_engine_d_live_forecast_logs_realized_none() -> None:
    live = extract_engine_d_live_forecast("2026-12-29", audit_aci_width=0.90)
    assert live["ed_live_as_of_date"] == "2026-12-29"
    assert live["ed_live_realized"] is None
    assert np.isfinite(float(live["ed_live_pred_log_rv5"]))
    assert np.isclose(float(live["ed_live_aci_hi"]) - float(live["ed_live_aci_lo"]), 0.90)


def test_additive_schema_evolution_preserves_old_parquet_row(tmp_path: Path) -> None:
    p = tmp_path / "daily_log.parquet"
    old_schema = pa.schema(
        [
            ("as_of_date", pa.string()),
            ("t_k_utc", pa.string()),
            ("net_exposure_raw", pa.float64()),
        ]
    )
    pq.write_table(
        pa.table(
            {
                "as_of_date": ["2026-12-29"],
                "t_k_utc": ["2026-12-30T11:14:03+00:00"],
                "net_exposure_raw": [0.396],
            },
            schema=old_schema,
        ),
        p,
    )
    new_row: dict[str, object] = {f.name: None for f in DAILY_LOG_SCHEMA}
    new_row["as_of_date"] = "2027-01-04"
    new_row["t_k_utc"] = "2027-01-04T22:15:00+00:00"
    new_row["net_exposure_raw"] = 0.42
    new_row["pnl_tv10_net_realistic_prime"] = 0.00123
    new_row["dgs2_obs_date"] = "2026-12-31"
    append_parquet_row(p, new_row, schema=DAILY_LOG_SCHEMA)

    tbl = pq.read_table(p)
    assert tbl.num_rows == 2
    assert tbl["as_of_date"].to_pylist() == ["2026-12-29", "2027-01-04"]
    assert np.isclose(tbl["net_exposure_raw"][0].as_py(), 0.396)
    assert tbl["pnl_tv10_net_realistic_prime"][0].as_py() is None
    assert np.isclose(tbl["pnl_tv10_net_realistic_prime"][1].as_py(), 0.00123)
