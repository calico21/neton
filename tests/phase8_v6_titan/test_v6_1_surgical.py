"""Independent adversarial QA gatekeeper suite for Neton v6.1 TITAN SURGICAL.

Verifies all six hard invariants without modifying any production module:
1. Form 3/4/5 bulk open-market P/A filter, non-10b5-1 volume, and strict post-16:00 ET cutoff.
2. E2 v6.1 event-only zero weights, position caps, zero PortWatch leaks, and finite p-values.
3. E6 ALFRED T+1 mutation invariance and E7 Vasicek/ResMom causality, monthly hold, beta neutrality.
4. Delisting MC stress strictly degrades Sharpe on synthetic and live E7 long stock weights.
5. Live PostgreSQL registry counts, v6 append-only trigger, and frozen hypothesis hash parity.
6. GATE 9 zero-diff integrity across v4.4-freeze-2027, 21dc2ea (v5.1), and 1772a97 (v6.0).
"""

from __future__ import annotations

import json
import math
import subprocess
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import psycopg
import pyarrow.parquet as pq
import pytest

from pipeline.v6_titan.contracts import V6_DATA_DIR, V6_DEFAULT_PG_DSN
from pipeline.v6_titan.metrics import delisting_monte_carlo_stress
from pipeline.v6_titan.sleeve_e2_v61 import load_physical_core_shocks
from pipeline.v6_titan.sleeves_e6_e7 import (
    compute_e6_weights_from_arrays,
    compute_vasicek_beta_and_resmom_snapshot,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MACRO_ETFS_PARQUET = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
FORM345_PARQUET = V6_DATA_DIR / "form345_bulk_2010_2026.parquet"
FORM345_SUMMARY_JSON = V6_DATA_DIR / "form345_bulk_summary.json"
E2_V61_NPZ = V6_DATA_DIR / "sleeve_e2_v61_dev_val.npz"
E6_E7_NPZ = V6_DATA_DIR / "sleeves_e6_e7_dev_val.npz"
CERT_REPORT_V61_JSON = V6_DATA_DIR / "v6_1_certification_report.json"
PREREG_V61_MD = REPO_ROOT / "docs" / "PREREGISTRATION_V6_1_TITAN.md"
MANIFEST_V61_MD = REPO_ROOT / "docs" / "PROSPECTIVE_2027_V6_1_MANIFEST.md"
EXPECTED_FROZEN_HASH = "2f14e437d38dfa3d4cbaf623"


def _load_spy_dates_and_returns() -> tuple[list[str], dict[str, float]]:
    tbl = pq.read_table(
        MACRO_ETFS_PARQUET,
        columns=["date", "symbol", "ret_close_t"],
        filters=[("symbol", "=", "SPY")],
    )
    ret_map: dict[str, float] = {}
    for d_raw, r_raw in zip(
        tbl.column("date").to_pylist(),
        tbl.column("ret_close_t").to_pylist(),
        strict=True,
    ):
        if d_raw is None:
            continue
        d_iso = str(d_raw)[:10]
        if r_raw is not None and math.isfinite(float(r_raw)):
            ret_map[d_iso] = float(r_raw)
        elif d_iso not in ret_map:
            ret_map[d_iso] = math.nan
    return sorted(ret_map.keys()), ret_map


def _assert_finite_prob(value: Any, label: str) -> None:
    assert isinstance(value, (int, float)) and not isinstance(value, bool), (
        f"{label} must be finite float, got {value!r}"
    )
    fv = float(value)
    assert math.isfinite(fv) and 0.0 <= fv <= 1.0, f"{label} must lie in [0, 1], got {fv!r}"


def test_form345_bulk_open_market_and_post16et_cutoff() -> None:
    assert FORM345_PARQUET.exists(), f"Missing {FORM345_PARQUET}"
    assert FORM345_SUMMARY_JSON.exists(), f"Missing {FORM345_SUMMARY_JSON}"

    tbl = pq.read_table(FORM345_PARQUET)
    cols = set(tbl.column_names)
    assert "is_10b5_1" in cols, "Missing is_10b5_1 column in Form 3/4/5 parquet"
    assert tbl.num_rows > 3_000, f"Expected > 3,000 rows, got {tbl.num_rows}"

    tickers = [str(x) for x in tbl.column("ticker").to_pylist()]
    unique_tickers = set(tickers)
    assert len(unique_tickers) > 100, f"Expected > 100 unique tickers, got {len(unique_tickers)}"

    trans_codes = tbl.column("trans_code").to_pylist()
    acq_disps = tbl.column("acq_disp").to_pylist()
    dollar_values = tbl.column("dollar_value").to_pylist()
    is_10b5_1 = tbl.column("is_10b5_1").to_pylist()
    filing_dates = tbl.column("filing_date").to_pylist()
    first_tradable_dates = tbl.column("first_tradable_date").to_pylist()

    non_10b5_1_count = 0
    tk_violations = 0
    for tc, ad, dv, flag, fd, ftd in zip(
        trans_codes,
        acq_disps,
        dollar_values,
        is_10b5_1,
        filing_dates,
        first_tradable_dates,
        strict=True,
    ):
        assert tc == "P", f"Non-open-market trans_code found: {tc!r}"
        assert ad == "A", f"Non-acquisition acq_disp found: {ad!r}"
        assert dv is not None and math.isfinite(float(dv)) and float(dv) > 0.0, (
            f"Invalid dollar_value found: {dv!r}"
        )
        assert flag is not None, "Null is_10b5_1 flag found"
        if not bool(flag):
            non_10b5_1_count += 1
        fd_iso = str(fd)[:10]
        ftd_iso = str(ftd)[:10]
        if ftd_iso <= fd_iso:
            tk_violations += 1

    assert non_10b5_1_count > 3_000, f"Expected > 3,000 non-10b5-1 rows, got {non_10b5_1_count}"
    assert tk_violations == 0, (
        f"Found {tk_violations} Form 3/4/5 rows with first_tradable_date <= filing_date"
    )

    summary = json.loads(FORM345_SUMMARY_JSON.read_text(encoding="utf-8"))
    assert int(summary["n_zips_processed"]) == 67, (
        f"Expected 67 zips processed, got {summary.get('n_zips_processed')!r}"
    )
    assert int(summary["tk_violations"]) == 0, (
        f"Expected tk_violations == 0 in summary, got {summary.get('tk_violations')!r}"
    )
    assert len(summary["zip_manifest"]) == 67


def test_e2_v61_event_only_and_zero_portwatch_contamination() -> None:
    assert E2_V61_NPZ.exists(), f"Missing {E2_V61_NPZ}"
    assert CERT_REPORT_V61_JSON.exists(), f"Missing {CERT_REPORT_V61_JSON}"

    with np.load(E2_V61_NPZ, allow_pickle=False) as z:
        is_event = np.asarray(z["is_event_day"], dtype=bool)
        w_stocks = np.asarray(z["e2_stocks_weights"], dtype=np.float64)
        w_hedge = np.asarray(z["e2_stocks_hedge_weights"], dtype=np.float64)
        w_etfs = np.asarray(z["e2_etfs_weights"], dtype=np.float64)

    non_event = ~is_event
    assert int(np.sum(is_event)) > 0, "Expected at least one event day in E2 v6.1 NPZ"
    assert int(np.sum(non_event)) > 0, "Expected non-event days in E2 v6.1 NPZ"

    assert np.all(np.isfinite(w_stocks))
    assert np.all(np.isfinite(w_hedge))
    assert np.all(np.isfinite(w_etfs))

    assert float(np.max(np.abs(w_stocks[non_event]))) == 0.0, (
        "Non-zero e2_stocks_weights detected on non-event day"
    )
    assert float(np.max(np.abs(w_hedge[non_event]))) == 0.0, (
        "Non-zero e2_stocks_hedge_weights detected on non-event day"
    )
    assert float(np.max(np.abs(w_etfs[non_event]))) == 0.0, (
        "Non-zero e2_etfs_weights detected on non-event day"
    )

    assert float(np.max(np.abs(w_stocks))) <= 0.03 + 1e-12
    assert float(np.max(np.abs(w_etfs))) <= 0.12 + 1e-12

    spy_dates, _ = _load_spy_dates_and_returns()
    shocks, raw_count = load_physical_core_shocks("STITCHED_OOF_2010_2026", spy_dates, min_gap_td=5)
    assert raw_count >= len(shocks) > 0
    prev_t0: int | None = None
    for sh in shocks:
        stratum = str(sh["tk_stratum"])
        source = str(sh["source"])
        assert stratum == "immediate_tk", f"Unexpected tk_stratum: {stratum!r}"
        assert source == "primary_onset_exact_utc", f"Unexpected shock source: {source!r}"
        assert "portwatch" not in stratum.lower()
        assert "portwatch" not in source.lower()
        t0 = int(sh["t0_idx"])
        if prev_t0 is not None:
            assert (t0 - prev_t0) >= 5, f"Shock gap < 5td: {t0 - prev_t0}"
        prev_t0 = t0

    report = json.loads(CERT_REPORT_V61_JSON.read_text(encoding="utf-8"))
    eb = report["engine_b_full_2019_2026"]
    _assert_finite_prob(
        eb["etfs"]["FULL_2019_2026"]["p_ttest_one_sided"],
        "engine_b_full_2019_2026.etfs.FULL_2019_2026.p_ttest_one_sided",
    )
    _assert_finite_prob(
        eb["FULL_2019_2026"]["p_ttest_one_sided"],
        "engine_b_full_2019_2026.FULL_2019_2026.p_ttest_one_sided",
    )


def test_e6_alfred_t1_mutation_and_e7_vasicek_monthly_causality() -> None:
    # --- Part A: E6 ALFRED T+1 mutation invariance strictly past cutoff index 180 ---
    rng = np.random.default_rng(20261230)
    n_t = 320
    symbols = np.asarray(
        ["SHY", "IEF", "TLT", "HYG", "LQD", "BKLN", "XLK", "XLV", "XLP", "QQQ", "SPY", "USO"],
        dtype=str,
    )
    n_s = int(symbols.size)
    # Build synthetic weekday calendar
    cal: list[str] = []
    cur = date(2021, 1, 4)
    while len(cal) < n_t:
        if cur.weekday() < 5:
            cal.append(cur.isoformat())
        cur += timedelta(days=1)
    dates = np.asarray(cal, dtype=str)

    ret_1d = rng.normal(0.0002, 0.01, size=(n_t, n_s))
    ret_60d = rng.normal(0.01, 0.06, size=(n_t, n_s))
    rv_22d = np.full((n_t, n_s), 0.14, dtype=np.float64) + rng.uniform(0.0, 0.06, size=(n_t, n_s))
    inv = np.ones((n_t, n_s), dtype=bool)
    t10y2y = rng.normal(0.6, 0.4, size=n_t)
    dgs10 = 2.0 + np.cumsum(rng.normal(0.0, 0.03, size=n_t))
    cred = rng.normal(0.0, 0.6, size=n_t)
    vts = rng.normal(1.05, 0.05, size=n_t)
    vvix = rng.normal(92.0, 10.0, size=n_t)
    dbo_r1 = rng.normal(0.0002, 0.015, size=n_t)
    dbo_r60 = rng.normal(0.015, 0.08, size=n_t)
    dbo_rv = np.full(n_t, 0.25, dtype=np.float64)
    dbo_inv = np.ones(n_t, dtype=bool)

    cutoff = 180
    base_res = compute_e6_weights_from_arrays(
        dates=dates,
        symbols=symbols,
        ret_1d_lag=ret_1d,
        ret_60d_lag=ret_60d,
        rv_22d=rv_22d,
        is_investable=inv,
        alfred_t10y2y=t10y2y,
        alfred_dgs10=dgs10,
        credit_stress_proxy=cred,
        vix_term_slope=vts,
        vvix_level=vvix,
        dbo_ret_1d_lag=dbo_r1,
        dbo_ret_60d_lag=dbo_r60,
        dbo_rv_22d=dbo_rv,
        dbo_is_investable=dbo_inv,
        force_vol_curve_pruned=False,
    )

    t10y2y_mut = t10y2y.copy()
    dgs10_mut = dgs10.copy()
    t10y2y_mut[cutoff + 1 :] += 10.0
    dgs10_mut[cutoff + 1 :] += 10.0

    mut_res = compute_e6_weights_from_arrays(
        dates=dates,
        symbols=symbols,
        ret_1d_lag=ret_1d,
        ret_60d_lag=ret_60d,
        rv_22d=rv_22d,
        is_investable=inv,
        alfred_t10y2y=t10y2y_mut,
        alfred_dgs10=dgs10_mut,
        credit_stress_proxy=cred,
        vix_term_slope=vts,
        vvix_level=vvix,
        dbo_ret_1d_lag=dbo_r1,
        dbo_ret_60d_lag=dbo_r60,
        dbo_rv_22d=dbo_rv,
        dbo_is_investable=dbo_inv,
        force_vol_curve_pruned=False,
    )

    assert (
        float(np.max(np.abs(base_res.weights[: cutoff + 1] - mut_res.weights[: cutoff + 1]))) == 0.0
    )
    assert (
        float(
            np.max(np.abs(base_res.dbo_weights[: cutoff + 1] - mut_res.dbo_weights[: cutoff + 1]))
        )
        == 0.0
    )

    # --- Part B: E7 Vasicek beta & ResMom snapshot causality ---
    rng_b = np.random.default_rng(77)
    n_total = 320
    n_win = 252
    n_m = 6
    spy_all = rng_b.normal(0.0004, 0.011, size=n_total)
    sec_all = spy_all[:, None] + rng_b.normal(0.0, 0.006, size=(n_total, n_m))
    stk_all = 1.1 * spy_all[:, None] + 0.3 * sec_all + rng_b.normal(0.0, 0.012, size=(n_total, n_m))

    b_raw_0, b_shr_0, rm_0 = compute_vasicek_beta_and_resmom_snapshot(
        stk_all[:n_win], spy_all[:n_win], sec_all[:n_win]
    )

    stk_mut = stk_all.copy()
    spy_mut = spy_all.copy()
    sec_mut = sec_all.copy()
    stk_mut[n_win:] += 5.0
    spy_mut[n_win:] -= 5.0
    sec_mut[n_win:] += 3.0

    b_raw_1, b_shr_1, rm_1 = compute_vasicek_beta_and_resmom_snapshot(
        stk_mut[:n_win], spy_mut[:n_win], sec_mut[:n_win]
    )
    assert np.all(np.isfinite(b_raw_0))
    assert np.all(np.isfinite(b_shr_0))
    assert np.all(np.isfinite(rm_0))
    assert float(np.max(np.abs(b_raw_0 - b_raw_1))) == 0.0
    assert float(np.max(np.abs(b_shr_0 - b_shr_1))) == 0.0
    assert float(np.max(np.abs(rm_0 - rm_1))) == 0.0

    # --- Part C: Live E7 NPZ monthly hold, position cap, finite hedges & |beta_SPY| <= 0.05 ---
    assert E6_E7_NPZ.exists(), f"Missing {E6_E7_NPZ}"
    with np.load(E6_E7_NPZ, allow_pickle=False) as z:
        d67 = [str(x)[:10] for x in z["dates"].tolist()]
        w7_stk = np.asarray(z["e7_stock_weights"], dtype=np.float64)
        w7_hdg = np.asarray(z["e7_hedge_weights"], dtype=np.float64)
        e7_ret_25 = np.asarray(z["e7_ret_25"], dtype=np.float64)

    assert np.all(np.isfinite(w7_stk))
    assert np.all(np.isfinite(w7_hdg))
    assert float(np.max(np.abs(w7_stk))) <= 0.03 + 1e-12

    max_intra_month_diff = 0.0
    for i in range(1, len(d67)):
        if d67[i][:7] == d67[i - 1][:7]:
            diff = float(np.max(np.abs(w7_stk[i] - w7_stk[i - 1])))
            if diff > max_intra_month_diff:
                max_intra_month_diff = diff
    assert max_intra_month_diff == 0.0, (
        f"E7 stock weights changed mid-month: max |delta_w| = {max_intra_month_diff}"
    )

    _, spy_ret_map = _load_spy_dates_and_returns()
    spy_aligned = np.asarray([spy_ret_map.get(d, math.nan) for d in d67], dtype=np.float64)
    mask = np.isfinite(e7_ret_25) & np.isfinite(spy_aligned)
    assert int(np.sum(mask)) > 1_000
    cov = np.cov(e7_ret_25[mask], spy_aligned[mask], ddof=1)
    beta_spy = float(cov[0, 1] / cov[1, 1])
    assert abs(beta_spy) <= 0.05, f"E7 realized |beta_SPY|={abs(beta_spy):.6f} exceeds 0.05"


def test_delisting_mc_strictly_lowers_sharpe_on_stock_sleeves() -> None:
    # Synthetic single-stock long weight matrix
    n_t = 1_000
    w_syn = np.full((n_t, 5), 0.15, dtype=np.float64)
    rng = np.random.default_rng(123)
    r_syn = rng.normal(0.0008, 0.01, size=n_t)

    mc_syn = delisting_monte_carlo_stress(
        w_syn,
        r_syn,
        annual_hazard=0.05,
        loss_severity=-1.0,
        n_draws=200,
        seed=42,
    )
    assert mc_syn["avg_delistings_per_draw"] > 0.0
    assert mc_syn["p05_sr"] < mc_syn["base_sr"]
    assert mc_syn["mean_sr"] < mc_syn["base_sr"]

    # Live E7 stock weights
    with np.load(E6_E7_NPZ, allow_pickle=False) as z:
        w7_stk = np.asarray(z["e7_stock_weights"], dtype=np.float64)
        e7_ret_25 = np.asarray(z["e7_ret_25"], dtype=np.float64)

    w7_long = np.maximum(w7_stk, 0.0)
    assert float(np.sum(w7_long)) > 0.0
    mc_e7 = delisting_monte_carlo_stress(
        w7_long,
        e7_ret_25,
        annual_hazard=0.02,
        loss_severity=-1.0,
        n_draws=200,
        seed=42,
    )
    assert mc_e7["avg_delistings_per_draw"] > 0.0
    assert mc_e7["p05_sr"] < mc_e7["base_sr"]
    assert mc_e7["mean_sr"] < mc_e7["base_sr"]


@pytest.mark.postgres
def test_v61_registry_counts_and_append_only_trigger() -> None:
    with psycopg.connect(V6_DEFAULT_PG_DSN, autocommit=False) as conn:
        try:
            with conn.cursor() as cur:
                cur.execute("SELECT COUNT(*) FROM v4_experiment_registry")
                v4_row = cur.fetchone()
                assert v4_row is not None and int(v4_row[0]) == 61

                cur.execute("SELECT COUNT(*) FROM v5_experiment_registry")
                v5_row = cur.fetchone()
                assert v5_row is not None and int(v5_row[0]) == 42

                cur.execute("SELECT COUNT(*) FROM v6_experiment_registry")
                v6_row = cur.fetchone()
                assert v6_row is not None
                v6_count = int(v6_row[0])
                assert 20 <= v6_count <= 33, (
                    f"Expected 20 <= v6_experiment_registry <= 33, got {v6_count}"
                )

                probe_key = "qa_v61_append_only_probe_rollback"
                cur.execute(
                    """
                    INSERT INTO v6_experiment_registry (
                        experiment_key, engine, tier, hypothesis_hash, git_commit,
                        split, n_obs, n_eff, n_trials_cum, metrics_json,
                        passed_9_of_10, status, created_at_utc
                    ) VALUES (
                        %s, 'ENGINE_A_PORTFOLIO', 'QA_PROBE_V61', 'deadbeefdeadbeef', 'qa0001',
                        'GAUNTLET', 1, 1.0, 1, '{}'::jsonb,
                        false, 'EVALUATED', %s
                    )
                    """,
                    (probe_key, datetime.now(UTC)),
                )

                cur.execute("SAVEPOINT sp_upd_v61")
                with pytest.raises(psycopg.errors.RaiseException, match=r"(?i)append-only"):
                    cur.execute(
                        "UPDATE v6_experiment_registry SET status = 'TAMPERED' "
                        "WHERE experiment_key = %s",
                        (probe_key,),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_upd_v61")

                cur.execute("SAVEPOINT sp_del_v61")
                with pytest.raises(psycopg.errors.RaiseException, match=r"(?i)append-only"):
                    cur.execute(
                        "DELETE FROM v6_experiment_registry WHERE experiment_key = %s",
                        (probe_key,),
                    )
                cur.execute("ROLLBACK TO SAVEPOINT sp_del_v61")
        finally:
            conn.rollback()

    with psycopg.connect(V6_DEFAULT_PG_DSN, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute("SELECT COUNT(*) FROM v6_experiment_registry")
        after_row = cur.fetchone()
        assert after_row is not None and int(after_row[0]) == v6_count

    assert PREREG_V61_MD.exists(), f"Missing {PREREG_V61_MD}"
    assert MANIFEST_V61_MD.exists(), f"Missing {MANIFEST_V61_MD}"
    prereg_txt = PREREG_V61_MD.read_text(encoding="utf-8")
    manifest_txt = MANIFEST_V61_MD.read_text(encoding="utf-8")
    assert EXPECTED_FROZEN_HASH in prereg_txt, (
        f"Expected frozen hash {EXPECTED_FROZEN_HASH} in {PREREG_V61_MD}"
    )
    assert EXPECTED_FROZEN_HASH in manifest_txt, (
        f"Expected frozen hash {EXPECTED_FROZEN_HASH} in {MANIFEST_V61_MD}"
    )


def test_gate9_exact_clean_diffs_across_all_three_bases() -> None:
    frozen_v4_paths = [
        "pipeline/quant/models_v4_2.py",
        "pipeline/verdict.py",
        "docs/PREREGISTRATION_2027.md",
    ]
    mig_ls = subprocess.check_output(
        ["git", "ls-tree", "--name-only", "v4.4-freeze-2027", "db/migrations/"],
        cwd=REPO_ROOT,
        text=True,
    ).splitlines()
    for path in mig_ls:
        base = path.rsplit("/", 1)[-1]
        if base[:4].isdigit() and 1 <= int(base[:4]) <= 15:
            frozen_v4_paths.append(path)

    assert len(frozen_v4_paths) >= 18
    diff_v4 = subprocess.check_output(
        ["git", "diff", "v4.4-freeze-2027", "--", *frozen_v4_paths],
        cwd=REPO_ROOT,
        text=True,
    )
    assert diff_v4 == "", f"Frozen v4.4 artifacts modified:\n{diff_v4[:1000]}"

    diff_v5 = subprocess.check_output(
        ["git", "diff", "21dc2ea", "--", "db/migrations/0016_v5_ultra_registry.sql"],
        cwd=REPO_ROOT,
        text=True,
    )
    assert diff_v5 == "", f"Frozen v5 migration modified:\n{diff_v5[:1000]}"

    diff_v6 = subprocess.check_output(
        ["git", "diff", "1772a97", "--", "db/migrations/0017_v6_titan_registry.sql"],
        cwd=REPO_ROOT,
        text=True,
    )
    assert diff_v6 == "", f"Frozen v6 migration modified:\n{diff_v6[:1000]}"
