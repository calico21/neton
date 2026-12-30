"""Focused unit tests for scripts/v6_titan/log_prospective_2027.py."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import pytest

from pipeline.v6_titan.allocator_v61 import apply_causal_target_vol
from scripts.v6_titan.log_prospective_2027 import (
    DAILY_LOG_SCHEMA,
    append_jsonl_row,
    append_parquet_row,
    compute_raw_turnover_1w,
    compute_split_tag,
    compute_tv10_turnover_1w,
    reconcile_daily_pnl,
)


def _sample_row(as_of_date: str, t_k_utc: str) -> dict[str, object]:
    return {
        "as_of_date": as_of_date,
        "t_k_utc": t_k_utc,
        "split_tag": compute_split_tag(as_of_date),
        "architecture": "V61_TITAN_FULL",
        "hypothesis_hash": "2f14e437d38dfa3d4cbaf623",
        "tv10_scale_source": "r25_trailing_63d_lag1",
        "tv10_scale_t": 2.0,
        "net_exposure_raw": 0.4,
        "net_exposure_tv10": 0.8,
        "gross_etf_raw": 1.2,
        "gross_stk_raw": 0.2,
        "gross_total_raw": 1.4,
        "short_stk_raw": 0.1,
        "excess_margin_raw": 0.0,
        "gross_excess_over_1_raw": 0.4,
        "gross_etf_tv10": 2.4,
        "gross_stk_tv10": 0.4,
        "gross_total_tv10": 2.8,
        "short_stk_tv10": 0.2,
        "excess_margin_tv10": 0.0,
        "gross_excess_over_1_tv10": 1.8,
        "turnover_1w_raw": 0.05,
        "turnover_1w_tv10": 0.15,
        "dgs2_rate_ann": 0.04,
        "pnl_raw_gross": 0.001,
        "pnl_raw_net_25bps": 0.0009375,
        "pnl_raw_net_50bps": 0.000875,
        "drag_raw_borrow100_short_stk": 0.000004,
        "pnl_raw_net_25bps_minus_borrow100": 0.0009335,
        "drag_raw_excess_funding_dgs2_p50": 0.0,
        "pnl_raw_net_excess_over_dgs2": 0.0009335,
        "pnl_tv10_gross": 0.002,
        "pnl_tv10_net_25bps": 0.0018125,
        "pnl_tv10_net_50bps": 0.001625,
        "drag_tv10_borrow100_short_stk": 0.000008,
        "pnl_tv10_net_25bps_minus_borrow100": 0.0018045,
        "drag_tv10_excess_funding_dgs2_p50": 0.0,
        "pnl_tv10_net_excess_over_dgs2": 0.0018045,
        "engine_c_last_pub_tuesday_obs_date": "2026-12-22",
        "engine_c_pub_age_days": 7,
        "engine_c_n_chokepoints": 28,
        "engine_c_n_ports": 19,
        "engine_c_forecast_fitted": True,
        "engine_c_mean_pred_t4_log1p": 2.5,
        "engine_c_mean_pred_b0_log1p": 2.4,
        "engine_c_mean_imm_p_disr": 0.12,
        "engine_c_realized_7d_log1p_if_released": None,
        "engine_d_as_of_date": "2026-12-22",
        "engine_d_n_symbols": 11,
        "engine_d_spy_pred_log_rv5": -2.1,
        "engine_d_spy_aci_low": -2.8,
        "engine_d_spy_aci_high": -1.4,
        "engine_d_spy_aci_width": 1.4,
        "engine_d_mean_pred_log_rv5": -1.9,
        "engine_d_aci_width_ratio_mkt": 0.9,
        "weights_snapshot_path": "w.parquet",
        "engine_c_snapshot_path": "ec.parquet",
    }


def test_split_tag_boundary() -> None:
    assert compute_split_tag("2026-12-29") == "DRYRUN_PRE_2027"
    assert compute_split_tag("2026-12-30") == "DRYRUN_PRE_2027"
    assert compute_split_tag("2026-12-31") == "DRYRUN_PRE_2027"
    assert compute_split_tag("2027-01-01") == "PROSPECTIVE_2027"
    assert compute_split_tag("2027-06-15") == "PROSPECTIVE_2027"
    with pytest.raises(ValueError):
        compute_split_tag("not-a-date")


def test_append_only_refuses_overwrite_jsonl_and_parquet(tmp_path: Path) -> None:
    jp = tmp_path / "daily_log.jsonl"
    pp = tmp_path / "daily_log.parquet"
    r1 = _sample_row("2026-12-30", "2026-12-30T22:15:00+00:00")
    r2 = _sample_row("2027-01-01", "2027-01-01T22:15:00+00:00")

    append_jsonl_row(jp, r1)
    append_parquet_row(pp, r1, schema=DAILY_LOG_SCHEMA)

    # Same as_of_date must be refused even with a new t_k_utc
    r_dup_d = _sample_row("2026-12-30", "2026-12-30T23:00:00+00:00")
    with pytest.raises(FileExistsError):
        append_jsonl_row(jp, r_dup_d)
    with pytest.raises(FileExistsError):
        append_parquet_row(pp, r_dup_d, schema=DAILY_LOG_SCHEMA)

    # Same t_k_utc must be refused even with a new as_of_date
    r_dup_tk = _sample_row("2027-01-04", "2026-12-30T22:15:00+00:00")
    with pytest.raises(FileExistsError):
        append_jsonl_row(jp, r_dup_tk)
    with pytest.raises(FileExistsError):
        append_parquet_row(pp, r_dup_tk, schema=DAILY_LOG_SCHEMA)

    # Distinct date and timestamp appends cleanly while preserving row 1
    append_jsonl_row(jp, r2)
    append_parquet_row(pp, r2, schema=DAILY_LOG_SCHEMA)
    lines = jp.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["split_tag"] == "DRYRUN_PRE_2027"
    assert json.loads(lines[1])["split_tag"] == "PROSPECTIVE_2027"
    tbl = pq.read_table(pp)
    assert tbl.num_rows == 2
    assert tbl["as_of_date"].to_pylist() == ["2026-12-30", "2027-01-01"]


def test_exact_tv10_turnover_includes_rescaling_term() -> None:
    # Weights held constant between t=0 and t=1, while scale jumps 1.0 -> 2.0
    w_etf = np.array([[0.50, -0.20], [0.50, -0.20]], dtype=np.float64)
    w_stk = np.array([[0.10, -0.10], [0.10, -0.10]], dtype=np.float64)
    scales = np.array([1.0, 2.0], dtype=np.float64)

    to_raw = compute_raw_turnover_1w(w_etf, w_stk)
    to_tv10 = compute_tv10_turnover_1w(w_etf, w_stk, scales)

    # Day 0: gross = 0.5 + 0.2 + 0.1 + 0.1 = 0.9
    assert np.isclose(to_raw[0], 0.90)
    assert np.isclose(to_tv10[0], 0.90)
    # Day 1: raw turnover is 0.0, exact |Delta(s_t * w_t)| = |2 - 1| * 0.9 = 0.9
    assert np.isclose(to_raw[1], 0.0)
    assert np.isclose(to_tv10[1], 0.90)


def test_r25_scale_reuse_and_pnl_reconciliation() -> None:
    rng = np.random.default_rng(7)
    r25 = rng.normal(0.0003, 0.005, size=100)
    # Simulate higher cost series r50 whose scale WOULD differ if recomputed
    r50 = r25 - 0.0005 * np.abs(rng.normal(1.0, 0.4, size=100))
    _, s_r25 = apply_causal_target_vol(r25, target_vol=0.10)
    _, s_r50 = apply_causal_target_vol(r50, target_vol=0.10)
    assert not np.allclose(s_r25[20:], s_r50[20:])

    # Pass s_r25 explicitly; verify exact algebraic reconciliation at t = -1
    w_etf_t = np.array([0.80, -0.10], dtype=np.float64)
    w_stk_t = np.array([0.15, -0.15], dtype=np.float64)
    s_t = float(s_r25[-1])
    out = reconcile_daily_pnl(
        w_etf_t=w_etf_t,
        w_stk_t=w_stk_t,
        r0_t=0.0020,
        to1_raw_t=0.04,
        to1_tv10_t=0.10,
        scale_t=s_t,
        dgs2_rate_ann=0.04,
    )
    assert np.isclose(out["tv10_scale_t"], s_t)
    assert np.isclose(out["net_exposure_raw"], 0.70)
    assert np.isclose(out["net_exposure_tv10"], s_t * 0.70)
    assert np.isclose(out["short_stk_raw"], 0.15)
    assert np.isclose(out["short_stk_tv10"], s_t * 0.15)

    # Exact TV10 lines use s_t (from r25) and exact to1_tv10_t
    c25 = 0.5 * 25.0 * 1e-4
    c50 = 0.5 * 50.0 * 1e-4
    assert np.isclose(out["pnl_tv10_gross"], s_t * 0.0020)
    assert np.isclose(out["pnl_tv10_net_25bps"], s_t * 0.0020 - c25 * 0.10)
    assert np.isclose(out["pnl_tv10_net_50bps"], s_t * 0.0020 - c50 * 0.10)
    exp_brw = (s_t * 0.15) * (0.01 / 252.0)
    exp_exc_m = max(s_t * 0.70 - 1.0, 0.0)
    exp_fund = exp_exc_m * ((0.04 + 0.0050) / 252.0)
    assert np.isclose(out["drag_tv10_borrow100_short_stk"], exp_brw)
    assert np.isclose(out["drag_tv10_excess_funding_dgs2_p50"], exp_fund)
    assert np.isclose(
        out["pnl_tv10_net_excess_over_dgs2"],
        out["pnl_tv10_net_25bps"] - exp_brw - exp_fund,
    )


def test_file_hashes_addendum_matches_disk() -> None:
    hash_path = Path("docs/PROSPECTIVE_2027_V6_1_FILE_HASHES.json")
    assert hash_path.exists()
    doc = json.loads(hash_path.read_text(encoding="utf-8"))
    assert doc["hypothesis_hash"] == "2f14e437d38dfa3d4cbaf623"
    assert doc["base_git_commit"] == "2c92b24"
    checked = 0
    for key in (
        "pipeline_v6_titan_py",
        "frozen_artifact_json",
        "frozen_artifact_parquet",
    ):
        for entry in doc[key]:
            fp = Path(entry["path"])
            assert fp.exists(), f"Missing hashed file: {fp}"
            digest = hashlib.sha256(fp.read_bytes()).hexdigest()
            assert digest == entry["sha256"], f"SHA-256 mismatch for {fp}"
            checked += 1
    assert checked >= 25
    add_path = Path("docs/PROSPECTIVE_2027_V6_1_LOGGER_ADDENDUM_HASHES.json")
    assert add_path.exists()
    add_doc = json.loads(add_path.read_text(encoding="utf-8"))
    for key in ("prospective_logger_py", "live_overlay_py"):
        for entry in add_doc[key]:
            fp = Path(entry["path"])
            assert fp.exists(), f"Missing addendum file: {fp}"
            assert hashlib.sha256(fp.read_bytes()).hexdigest() == entry["sha256"]
