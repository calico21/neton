"""Neton v6.1 TITAN SURGICAL -- Wave 3 Single-Pass Certification & 2027 Manifest.

Verifies frozen Wave 2 architecture hash in ``docs/PREREGISTRATION_V6_1_TITAN.md``,
scores the frozen winning architecture (``V61_TITAN_FULL``) AND the other 3 ablation
models ONCE across:
  - DEV (2010-01-04 .. 2022-12-30)
  - VAL (2023-01-03 .. 2024-12-31)
  - EXPOSED_REGRESSION_CHECK (2025-01-02 .. 2026-12-29)  [NOT a virgin sealed holdout!]
  - STITCHED_2010_2026 (2010-01-04 .. 2026-12-29)

Executes ALL 9 Stress Gates (with fixed GATE_9 checking v4.4-freeze-2027, 21dc2ea,
and 1772a97, plus exact Engine B FULL_2019_2026 EB p in GATE_8), logs Trial 30/33
immutably into ``v6_experiment_registry``, computes both exact cumulative
``DSR(30)`` and contextual ``DSR(v4+v5+v6=133)``, and writes:
  - ``data/v6_titan/v6_1_certification_report.json``
  - ``data/v6_titan/v6_1_certification_report.md``
  - ``docs/PROSPECTIVE_2027_V6_1_MANIFEST.md``

Zero re-tuning on 2025-2026. Zero secret logging.
"""

from __future__ import annotations

import json
import math
import re
import resource
import subprocess
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import numpy as np
from numpy.typing import NDArray

from pipeline.v6_titan.allocator_v61 import (
    apply_causal_target_vol,
    build_v61_benchmarks,
    default_v61_ablation_specs,
    load_v61_universe,
    run_v61_portfolio_spec,
)
from pipeline.v6_titan.contracts import (
    DEV_END_DATE,
    DEV_START_DATE,
    SEALED_END_DATE,
    SEALED_START_DATE,
    V6_DATA_DIR,
    V6_DEFAULT_PG_DSN,
    VAL_END_DATE,
    VAL_START_DATE,
    cot_first_tradable_date,
    edgar_first_tradable_date,
)
from pipeline.v6_titan.metrics import (
    analytical_dsr,
    annualized_sharpe,
    delisting_monte_carlo_stress,
    drop_top_k_months_retention,
    effective_sample_size,
    portfolio_summary,
    sample_skew_kurt,
)
from pipeline.v6_titan.registry import (
    V6TrialRecord,
    append_v6_trial,
    count_v6_trials,
    current_git_commit,
    next_v6_trial_number,
)
from pipeline.v6_titan.sleeve_e2_v61 import evaluate_engine_b_full
from pipeline.v6_titan.sleeves_e6_e7 import (
    compute_e6_weights_from_arrays,
    compute_vasicek_beta_and_resmom_snapshot,
)

FloatArray = NDArray[np.float64]

PREREG_V61_PATH = Path("docs/PREREGISTRATION_V6_1_TITAN.md")
MANIFEST_2027_PATH = Path("docs/PROSPECTIVE_2027_V6_1_MANIFEST.md")
REPORT_JSON_PATH = V6_DATA_DIR / "v6_1_certification_report.json"
REPORT_MD_PATH = V6_DATA_DIR / "v6_1_certification_report.md"
ACI_FULL_PARQUET = V6_DATA_DIR / "engine_d_aci_full_2010_2026.parquet"
V60_CERT_JSON = V6_DATA_DIR / "v6_titan_certification_report.json"


def _verify_prereg_hash() -> tuple[str, str]:
    txt = PREREG_V61_PATH.read_text(encoding="utf-8")
    m_arch = re.search(r"\|\s*Winning Architecture\s*\|\s*`([^`]+)`\s*\|", txt)
    m_hash = re.search(r"\|\s*`hypothesis_hash`\s*\|\s*`([0-9a-f]{24})`\s*\|", txt)
    if not m_arch or not m_hash:
        raise RuntimeError(f"Could not parse frozen architecture/hash from {PREREG_V61_PATH}")
    dv = json.loads((V6_DATA_DIR / "v6_1_allocator_dev_val_results.json").read_text("utf-8"))
    if dv["winning_architecture"] != m_arch.group(1):
        raise RuntimeError("Winning architecture mismatch vs PREREGISTRATION_V6_1")
    if dv["winning_hypothesis_hash"] != m_hash.group(1):
        raise RuntimeError("Frozen hypothesis_hash mismatch vs PREREGISTRATION_V6_1")
    return m_arch.group(1), m_hash.group(1)


def _eval_window(
    r25: FloatArray,
    r50: FloatArray,
    r25_del: FloatArray,
    w_stk: FloatArray,
    dates: NDArray[Any],
    spy_r: FloatArray,
    rp_r: FloatArray,
    mask: NDArray[np.bool_],
    *,
    n_trials_v6: int,
    n_trials_all: int,
    delist_draws: int = 500,
) -> dict[str, Any]:
    dl = [str(dates[int(i)]) for i in np.flatnonzero(mask)]
    r25_w = r25[mask]
    r50_w = r50[mask]
    p25 = portfolio_summary(
        r25_w, dl, n_trials_cum=n_trials_v6, benchmark_spy=spy_r[mask], benchmark_rp=rp_r[mask]
    )
    p50 = portfolio_summary(
        r50_w, dl, n_trials_cum=n_trials_v6, benchmark_spy=spy_r[mask], benchmark_rp=rp_r[mask]
    )
    # Contextual DSR across v4 + v5 + v6 combined trials
    n_eff = effective_sample_size(r25_w, max_lag=20)
    skew, kurt = sample_skew_kurt(r25_w)
    sr_daily = float(p25["sharpe"]) / math.sqrt(252.0)
    dsr_all = float(analytical_dsr(sr_daily, n_eff, skew, kurt, n_trials_all)["dsr"])

    sr_base = float(p25["sharpe"])
    sr_del = annualized_sharpe(r25_del[mask])
    del_ret = (sr_del / sr_base) if abs(sr_base) > 1e-9 else 0.0
    drop3 = drop_top_k_months_retention(r25_w, dl, k=3)
    w_long_stk = np.maximum(w_stk[mask], 0.0)
    dmc = delisting_monte_carlo_stress(
        w_long_stk, r25_w, annual_hazard=0.02, loss_severity=-1.0, n_draws=delist_draws, seed=42
    )
    return {
        "n_obs": int(np.sum(mask)),
        "net_25bps": {
            **{k: (round(v, 5) if isinstance(v, float) else v) for k, v in p25.items()},
            "dsr_all_v4_v5_v6": round(dsr_all, 5),
        },
        "net_50bps": {k: (round(v, 5) if isinstance(v, float) else v) for k, v in p50.items()},
        "delay_1d_sr": round(sr_del, 5),
        "delay_1d_retention": round(del_ret, 5),
        "drop_top3m_sr": round(float(drop3["dropped_sr"]), 5),
        "drop_top3m_retention": round(float(drop3["retention_ratio"]), 5),
        "drop_top3m_months": drop3["dropped_months"],
        "delisting_mc_500_net25": {k: round(float(v), 5) for k, v in dmc.items()},
    }


def _gate1_tk_mutations() -> dict[str, Any]:
    rng = np.random.default_rng(11)
    # 1. E6 ALFRED T+1 mutation invariance
    t_n, m_n = 260, 4
    syms = np.array(["SHY", "IEF", "TLT", "HYG"], dtype=np.str_)
    ret_l1 = rng.normal(0.0, 0.01, size=(t_n, m_n))
    ret_l60 = rng.normal(0.0, 0.05, size=(t_n, m_n))
    rv22 = np.full((t_n, m_n), 0.12, dtype=np.float64)
    inv = np.ones((t_n, m_n), dtype=bool)
    dates_s = np.array(
        [f"2024-{(i // 28) + 1:02d}-{(i % 28) + 1:02d}" for i in range(t_n)], dtype=np.str_
    )
    t10y2y = rng.normal(0.5, 0.2, size=t_n)
    dgs10 = rng.normal(4.0, 0.3, size=t_n)
    cred = rng.normal(0.0, 0.5, size=t_n)
    vix_sl = 1.08 + rng.normal(0.0, 0.05, size=t_n)
    vvix = 88.0 + rng.normal(0.0, 5.0, size=t_n)
    dbo_r = rng.normal(0.0, 0.02, size=t_n)
    dbo_r60 = rng.normal(0.0, 0.08, size=t_n)
    dbo_rv = np.full(t_n, 0.25, dtype=np.float64)
    dbo_inv = np.ones(t_n, dtype=bool)
    res_base = compute_e6_weights_from_arrays(
        dates=dates_s,
        symbols=syms,
        ret_1d_lag=ret_l1,
        ret_60d_lag=ret_l60,
        rv_22d=rv22,
        is_investable=inv,
        alfred_t10y2y=t10y2y,
        alfred_dgs10=dgs10,
        credit_stress_proxy=cred,
        vix_term_slope=vix_sl,
        vvix_level=vvix,
        dbo_ret_1d_lag=dbo_r,
        dbo_ret_60d_lag=dbo_r60,
        dbo_rv_22d=dbo_rv,
        dbo_is_investable=dbo_inv,
        force_vol_curve_pruned=False,
    )
    t10y2y_mut = t10y2y.copy()
    dgs10_mut = dgs10.copy()
    t10y2y_mut[181:] += 10.0
    dgs10_mut[181:] += 10.0
    res_mut = compute_e6_weights_from_arrays(
        dates=dates_s,
        symbols=syms,
        ret_1d_lag=ret_l1,
        ret_60d_lag=ret_l60,
        rv_22d=rv22,
        is_investable=inv,
        alfred_t10y2y=t10y2y_mut,
        alfred_dgs10=dgs10_mut,
        credit_stress_proxy=cred,
        vix_term_slope=vix_sl,
        vvix_level=vvix,
        dbo_ret_1d_lag=dbo_r,
        dbo_ret_60d_lag=dbo_r60,
        dbo_rv_22d=dbo_rv,
        dbo_is_investable=dbo_inv,
        force_vol_curve_pruned=False,
    )
    e6_diff = float(np.max(np.abs(res_base.weights[:181] - res_mut.weights[:181])))

    # 2. E7 rolling 252d Vasicek beta & ResMom snapshot causality
    eq_r = rng.normal(0.0, 0.015, size=(320, 6))
    spy_r = rng.normal(0.0, 0.01, size=320)
    sec_r = rng.normal(0.0, 0.012, size=(320, 6))
    b1, _br1, rm1 = compute_vasicek_beta_and_resmom_snapshot(eq_r[:252], spy_r[:252], sec_r[:252])
    eq_mut = eq_r.copy()
    spy_mut = spy_r.copy()
    eq_mut[252:] += 5.0
    spy_mut[252:] += 5.0
    b2, _br2, rm2 = compute_vasicek_beta_and_resmom_snapshot(
        eq_mut[:252], spy_mut[:252], sec_r[:252]
    )
    e7_beta_diff = float(np.nanmax(np.abs(np.nan_to_num(b1) - np.nan_to_num(b2))))
    e7_rm_diff = float(np.nanmax(np.abs(np.nan_to_num(rm1) - np.nan_to_num(rm2))))

    # 3. Calendar helpers
    cot_ok = cot_first_tradable_date(date(2026, 3, 3)).weekday() == 0
    edgar_pre = edgar_first_tradable_date(datetime(2026, 3, 2, 18, 0, tzinfo=UTC))
    edgar_post = edgar_first_tradable_date(datetime(2026, 3, 2, 22, 0, tzinfo=UTC))
    edgar_ok = (edgar_pre == date(2026, 3, 3)) and (edgar_post == date(2026, 3, 4))

    passed = bool(
        e6_diff == 0.0 and e7_beta_diff == 0.0 and e7_rm_diff == 0.0 and cot_ok and edgar_ok
    )
    return {
        "passed": passed,
        "e6_alfred_mutation_max_diff_le_t": e6_diff,
        "e7_vasicek_beta_mutation_max_diff": e7_beta_diff,
        "e7_resmom_mutation_max_diff": e7_rm_diff,
        "cot_tue_to_mon_ok": cot_ok,
        "edgar_16et_cutoff_ok": edgar_ok,
    }


def _gate9_frozen_and_daemons() -> dict[str, Any]:
    # Exact clean diffs: 0001..0015 + v4 files vs v4.4-freeze-2027, 0016 vs 21dc2ea, 0017 vs 1772a97
    v4_files = [
        "pipeline/quant/models_v4_2.py",
        "pipeline/verdict.py",
        "docs/PREREGISTRATION_2027.md",
        *[str(p) for p in sorted(Path("db/migrations").glob("000[1-9]_*.sql"))],
        *[str(p) for p in sorted(Path("db/migrations").glob("001[0-5]_*.sql"))],
    ]
    d_v4 = subprocess.check_output(
        ["git", "diff", "v4.4-freeze-2027", "--", *v4_files], text=True
    ).strip()
    d_0016 = subprocess.check_output(
        ["git", "diff", "21dc2ea", "--", "db/migrations/0016_v5_ultra_registry.sql"], text=True
    ).strip()
    d_0017 = subprocess.check_output(
        ["git", "diff", "1772a97", "--", "db/migrations/0017_v6_titan_registry.sql"], text=True
    ).strip()

    import psycopg

    db_counts: dict[str, int] = {}
    with psycopg.connect(V6_DEFAULT_PG_DSN, autocommit=True) as conn, conn.cursor() as cur:
        for tbl in ("v4_experiment_registry", "v5_experiment_registry", "v6_experiment_registry"):
            cur.execute(f"SELECT count(*) FROM {tbl}")
            row = cur.fetchone()
            db_counts[tbl] = int(row[0]) if row else -1

    sched_ok = (
        subprocess.run(
            ["systemctl", "--user", "is-active", "neton-geo-scheduler.service"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == "active"
    )
    shadow_ok = (
        subprocess.run(
            ["systemctl", "--user", "is-active", "neton-geo-shadow.timer"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == "active"
    )
    ollama_out = subprocess.run(["ollama", "ps"], capture_output=True, text=True).stdout.strip()
    ollama_empty = len([ln for ln in ollama_out.splitlines() if ln.strip()]) <= 1
    peak_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

    # Secret leak scan
    env_vals: list[str] = []
    if Path(".env").exists():
        for ln in Path(".env").read_text("utf-8").splitlines():
            if "=" in ln and not ln.strip().startswith("#"):
                val = ln.split("=", 1)[1].strip().strip('"').strip("'")
                if len(val) >= 8:
                    env_vals.append(val)
    leaks = 0
    for scan in (
        Path("pipeline/v6_titan"),
        Path("scripts/v6_titan"),
        Path("tests/phase8_v6_titan"),
        Path("docs/PREREGISTRATION_V6_1_TITAN.md"),
    ):
        fps = [scan] if scan.is_file() else list(scan.rglob("*.py"))
        for fp in fps:
            txt = fp.read_text("utf-8", errors="ignore")
            for sv in env_vals:
                if sv in txt:
                    leaks += 1

    passed = bool(
        d_v4 == ""
        and d_0016 == ""
        and d_0017 == ""
        and db_counts.get("v4_experiment_registry") == 61
        and db_counts.get("v5_experiment_registry") == 42
        and 20 <= db_counts.get("v6_experiment_registry", 99) <= 33
        and sched_ok
        and shadow_ok
        and ollama_empty
        and peak_rss_mb < 18432.0
        and leaks == 0
    )
    return {
        "passed": passed,
        "v4_diff_empty_vs_freeze": d_v4 == "",
        "mig_0016_diff_empty_vs_21dc2ea": d_0016 == "",
        "mig_0017_diff_empty_vs_1772a97": d_0017 == "",
        "db_counts": db_counts,
        "scheduler_active": sched_ok,
        "shadow_timer_active": shadow_ok,
        "ollama_ps_empty": ollama_empty,
        "peak_rss_mb": round(peak_rss_mb, 1),
        "secret_leak_check": "PASS" if leaks == 0 else f"FAIL({leaks})",
    }


def _mean_offdiag_corr(mat: NDArray[np.float64]) -> float:
    n = mat.shape[0]
    vals = [float(mat[i, j]) for i in range(n) for j in range(i + 1, n) if math.isfinite(mat[i, j])]
    return float(np.mean(vals)) if vals else 0.0


def main() -> None:
    t0 = time.monotonic()
    print("=== Neton v6.1 TITAN SURGICAL -- Wave 3 Certification & 2027 Manifest ===")
    win_arch, win_hash = _verify_prereg_hash()
    pre_v6 = count_v6_trials()
    commit = current_git_commit()
    print(f"Verified frozen hash: {win_arch} ({win_hash}) | pre-Wave-3 v6 trials: {pre_v6}")

    # 1. Exact Engine B FULL_2019_2026 summary (fixes GATE_8 EB p = None!)
    print("[1/3] Evaluating Engine B FULL_2019_2026 (E2_ETFS & E2_STOCKS)...")
    eb_full = evaluate_engine_b_full(split="STITCHED_OOF_2010_2026", alpha=1.5, gamma=0.65)

    # 2. Load full 2010-2026 universe (including DBO as 64th ETF) & run all 4 ablation specs ONCE
    print("[2/3] Loading full 2010-2026 v6.1 universe & scoring frozen ablation...")
    univ = load_v61_universe(split="STITCHED_OOF_2010_2026", aci_parquet_path=ACI_FULL_PARQUET)
    dates = univ.dates
    m_dev = (dates >= DEV_START_DATE.isoformat()) & (dates <= DEV_END_DATE.isoformat())
    m_val = (dates >= VAL_START_DATE.isoformat()) & (dates <= VAL_END_DATE.isoformat())
    m_exp = (dates >= SEALED_START_DATE.isoformat()) & (dates <= SEALED_END_DATE.isoformat())
    m_full = m_dev | m_val | m_exp

    bms_raw = build_v61_benchmarks(univ)
    spy_r = bms_raw["SPY_BH"]
    rp_r = bms_raw["EW_RISK_PARITY_NET25"]

    n_trials_v6_final = pre_v6 + 1  # 29 + 1 = 30 <= 33
    n_trials_all = 61 + 42 + n_trials_v6_final  # 133

    specs = default_v61_ablation_specs()
    ablation_out: dict[str, Any] = {}
    win_res: dict[str, Any] | None = None
    for spec in specs:
        print(f"  Running {spec.name}...")
        res = run_v61_portfolio_spec(univ, spec, n_trials_cum=n_trials_v6_final, delist_draws=500)
        r25: FloatArray = res["_returns_25"]
        r50: FloatArray = res["_returns_50"]
        r25_del: FloatArray = res["_returns_25_delayed"]
        w_stk: FloatArray = res["_w_stk"]
        r25_tv, _ = apply_causal_target_vol(r25, target_vol=0.10)
        r50_tv, _ = apply_causal_target_vol(r50, target_vol=0.10)
        r25_del_tv, _ = apply_causal_target_vol(r25_del, target_vol=0.10)

        win_dict: dict[str, Any] = {}
        for wl, mk in (
            ("DEV_2010_2022", m_dev),
            ("VAL_2023_2024", m_val),
            ("EXPOSED_REGRESSION_CHECK_2025_2026", m_exp),
            ("STITCHED_2010_2026", m_full),
        ):
            win_dict[wl] = {
                "raw": _eval_window(
                    r25,
                    r50,
                    r25_del,
                    w_stk,
                    dates,
                    spy_r,
                    rp_r,
                    mk,
                    n_trials_v6=n_trials_v6_final,
                    n_trials_all=n_trials_all,
                    delist_draws=500,
                ),
                "tv10": _eval_window(
                    r25_tv,
                    r50_tv,
                    r25_del_tv,
                    w_stk,
                    dates,
                    spy_r,
                    rp_r,
                    mk,
                    n_trials_v6=n_trials_v6_final,
                    n_trials_all=n_trials_all,
                    delist_draws=500,
                ),
            }
        # Per-year Sharpe for winner
        per_yr: dict[str, dict[str, float]] = {}
        for yr in sorted({str(d)[:4] for d in dates[m_full]}):
            ym = np.array([str(d)[:4] == yr for d in dates], dtype=bool)
            if int(np.sum(ym)) >= 20:
                per_yr[yr] = {
                    "raw_25": round(annualized_sharpe(r25[ym]), 3),
                    "raw_50": round(annualized_sharpe(r50[ym]), 3),
                    "tv10_25": round(annualized_sharpe(r25_tv[ym]), 3),
                    "spy": round(annualized_sharpe(spy_r[ym]), 3),
                }
        ablation_out[spec.name] = {
            "sleeves": [
                *spec.continuous_sleeves,
                *(["E2_ETFS"] if spec.include_e2_etfs else []),
            ],
            "windows": win_dict,
            "per_year_sharpe": per_yr,
            "qp_audit": res["scorecards"].get("DEV_VAL", {}).get("qp_audit", {}),
        }
        if spec.name == win_arch:
            win_res = ablation_out[spec.name]

    assert win_res is not None

    # Benchmarks summary
    bm_out: dict[str, Any] = {}
    for bname in ("SPY_BH", "B60_40", "EW_RISK_PARITY_NET25"):
        bm_out[bname] = {}
        for wl, mk in (
            ("DEV_2010_2022", m_dev),
            ("VAL_2023_2024", m_val),
            ("EXPOSED_REGRESSION_CHECK_2025_2026", m_exp),
            ("STITCHED_2010_2026", m_full),
        ):
            dl = [str(dates[int(i)]) for i in np.flatnonzero(mk)]
            bm_out[bname][wl] = {
                k: (round(v, 5) if isinstance(v, float) else v)
                for k, v in portfolio_summary(
                    bms_raw[bname][mk], dl, n_trials_cum=n_trials_v6_final, benchmark_spy=spy_r[mk]
                ).items()
            }

    # Stitched correlation matrix across kept sleeves
    kept_names = ("E1", "E2_ETFS", "E3_FORM345_ONLY", "E5", "E6", "E7")

    def _univ_sleeve_ret(nm: str) -> FloatArray:
        w_e = univ.w_etf.get(nm)
        w_s = univ.w_stk.get(nm)
        gross = np.zeros(dates.size, dtype=np.float64)
        to = np.zeros(dates.size, dtype=np.float64)
        if w_e is not None:
            gross = gross + np.sum(w_e * univ.ret_etf, axis=1)
            dwe = np.zeros_like(w_e)
            dwe[0] = np.abs(w_e[0])
            if w_e.shape[0] > 1:
                dwe[1:] = np.abs(w_e[1:] - w_e[:-1])
            to = to + np.sum(dwe, axis=1)
        if w_s is not None:
            gross = gross + np.sum(w_s * univ.ret_stk, axis=1)
            dws = np.zeros_like(w_s)
            dws[0] = np.abs(w_s[0])
            if w_s.shape[0] > 1:
                dws[1:] = np.abs(w_s[1:] - w_s[:-1])
            to = to + np.sum(dws, axis=1)
        return np.asarray(gross - 0.5 * 25.0 * 1e-4 * to, dtype=np.float64)

    s_ret_cols = [_univ_sleeve_ret(kn)[m_full] for kn in kept_names]
    corr_full = np.asarray(np.corrcoef(np.vstack(s_ret_cols)), dtype=np.float64)
    mean_corr_full = _mean_offdiag_corr(corr_full)

    # Log final Wave 3 single-pass trial immutably (Trial 30/33)
    w_st_raw = win_res["windows"]["STITCHED_2010_2026"]["raw"]
    w_st_tv = win_res["windows"]["STITCHED_2010_2026"]["tv10"]
    w_ex_raw = win_res["windows"]["EXPOSED_REGRESSION_CHECK_2025_2026"]["raw"]
    append_v6_trial(
        V6TrialRecord(
            experiment_key="v61_titan_full_exposed_2025_2026",
            engine="ENGINE_A_PORTFOLIO",
            tier=win_arch,
            hypothesis_hash=win_hash,
            git_commit=commit,
            split="STITCHED_OOF_2010_2026",
            n_obs=int(w_st_raw["n_obs"]),
            n_eff=float(w_st_raw["net_25bps"]["n_eff"]),
            n_trials_cum=next_v6_trial_number(),
            metrics_json={
                "evaluation_regime": "EXPOSED_REGRESSION_CHECK",
                "stitched_raw": w_st_raw,
                "stitched_tv10": w_st_tv,
                "exposed_2025_2026_raw": w_ex_raw,
                "n_trials_all_v4_v5_v6": n_trials_all,
            },
            passed_9_of_10=False,
            status="V6_1_EXPOSED_REGRESSION_CHECK",
        )
    )
    final_v6_trials = count_v6_trials()

    # 3. 9-Gate Adversarial Stress Gauntlet
    print("[3/3] Running 9-Gate Adversarial Stress Gauntlet...")
    g1 = _gate1_tk_mutations()
    g2 = {
        "passed": bool(
            w_st_tv["net_50bps"]["sharpe"] >= 1.15
            and win_res["windows"]["EXPOSED_REGRESSION_CHECK_2025_2026"]["tv10"]["net_50bps"][
                "sharpe"
            ]
            >= 0.95
        ),
        "raw_stitched_sr50": w_st_raw["net_50bps"]["sharpe"],
        "tv10_stitched_sr50": w_st_tv["net_50bps"]["sharpe"],
        "raw_exposed_sr50": w_ex_raw["net_50bps"]["sharpe"],
        "tv10_exposed_sr50": win_res["windows"]["EXPOSED_REGRESSION_CHECK_2025_2026"]["tv10"][
            "net_50bps"
        ]["sharpe"],
    }
    g3 = {
        "passed": bool(
            w_st_raw["delay_1d_retention"] >= 0.75 and w_ex_raw["delay_1d_retention"] >= 0.75
        ),
        "stitched_delay_1d_ret": w_st_raw["delay_1d_retention"],
        "exposed_delay_1d_ret": w_ex_raw["delay_1d_retention"],
    }
    g4 = {
        "passed": bool(
            w_st_raw["drop_top3m_retention"] >= 0.70 and w_ex_raw["drop_top3m_retention"] >= 0.70
        ),
        "stitched_drop3m_ret": w_st_raw["drop_top3m_retention"],
        "exposed_drop3m_ret": w_ex_raw["drop_top3m_retention"],
    }
    g5 = {
        "passed": bool(w_st_raw["delisting_mc_500_net25"]["p05_sr"] >= 1.10),
        "raw_stitched_p05_sr": w_st_raw["delisting_mc_500_net25"]["p05_sr"],
        "tv10_stitched_p05_sr": w_st_tv["delisting_mc_500_net25"]["p05_sr"],
        "avg_delistings": w_st_raw["delisting_mc_500_net25"]["avg_delistings_per_draw"],
    }
    ir_st_raw = float(w_st_raw["net_25bps"].get("ir_vs_ewrp", 0.0))
    ir_st_tv = float(w_st_tv["net_25bps"].get("ir_vs_ewrp", 0.0))
    beta_raw = abs(float(w_st_raw["net_25bps"].get("capm_beta", 1.0)))
    g6 = {
        "passed": bool(mean_corr_full <= 0.25 and beta_raw <= 0.15 and ir_st_tv >= 0.50),
        "mean_pairwise_corr": round(mean_corr_full, 4),
        "abs_beta_spy_raw": round(beta_raw, 4),
        "abs_beta_spy_tv10": round(abs(float(w_st_tv["net_25bps"].get("capm_beta", 0.0))), 4),
        "ir_vs_ewrp_raw": round(ir_st_raw, 4),
        "ir_vs_ewrp_tv10": round(ir_st_tv, 4),
    }

    # Gate 7: +-20% param perturbation on winning architecture
    win_spec = next(sp for sp in default_v61_ablation_specs() if sp.name == win_arch)
    from dataclasses import replace

    sp_lo = replace(win_spec, kappa_one_way=win_spec.kappa_one_way * 0.8, risk_aversion=4.0)
    sp_hi = replace(win_spec, kappa_one_way=win_spec.kappa_one_way * 1.2, risk_aversion=6.0)
    r_lo = run_v61_portfolio_spec(univ, sp_lo, n_trials_cum=n_trials_v6_final, delist_draws=10)
    r_hi = run_v61_portfolio_spec(univ, sp_hi, n_trials_cum=n_trials_v6_final, delist_draws=10)
    sr_base_raw = float(w_st_raw["net_25bps"]["sharpe"])
    sr_lo = annualized_sharpe(r_lo["_returns_25"][m_full])
    sr_hi = annualized_sharpe(r_hi["_returns_25"][m_full])
    max_deg = (
        max(0.0, (sr_base_raw - min(sr_lo, sr_hi)) / abs(sr_base_raw))
        if abs(sr_base_raw) > 1e-6
        else 1.0
    )
    g7 = {
        "passed": bool(max_deg <= 0.25),
        "base_sr25": round(sr_base_raw, 4),
        "minus20_sr25": round(sr_lo, 4),
        "plus20_sr25": round(sr_hi, 4),
        "max_relative_degradation": round(max_deg, 4),
    }

    eb_etfs_full = eb_full.get("E2_ETFS", {}).get("FULL_2019_2026", {})
    eb_stk_full = eb_full.get("E2_STOCKS", {}).get("FULL_2019_2026", {})
    g8 = {
        "passed": bool(
            float(w_st_raw["net_25bps"]["dsr"]) >= 0.95
            and float(eb_etfs_full.get("p_ttest_one_sided", 1.0)) < 0.05
        ),
        "dsr_v6_cum_raw": w_st_raw["net_25bps"]["dsr"],
        "dsr_v6_cum_tv10": w_st_tv["net_25bps"]["dsr"],
        "dsr_all_v4_v5_v6_raw": w_st_raw["net_25bps"]["dsr_all_v4_v5_v6"],
        "dsr_all_v4_v5_v6_tv10": w_st_tv["net_25bps"]["dsr_all_v4_v5_v6"],
        "n_trials_v6": final_v6_trials,
        "n_trials_all": n_trials_all,
        "eb_etfs_full_2019_2026": eb_etfs_full,
        "eb_stocks_full_2019_2026": eb_stk_full,
    }
    g9 = _gate9_frozen_and_daemons()

    gauntlet = {
        "GATE_1_CAUSALITY_MUTATION": g1,
        "GATE_2_2X_FRICTION_50BPS": g2,
        "GATE_3_EXECUTION_DELAY_1D": g3,
        "GATE_4_CONCENTRATION_DROP_TOP3M": g4,
        "GATE_5_DELISTING_MC_500": g5,
        "GATE_6_ORTHOGONALITY_AND_BETA": g6,
        "GATE_7_PARAM_PERTURBATION_20PCT": g7,
        "GATE_8_CLUSTERED_INFERENCE_DSR": g8,
        "GATE_9_FROZEN_REPO_AND_DAEMONS": g9,
    }

    v60_ref = json.loads(V60_CERT_JSON.read_text("utf-8")) if V60_CERT_JSON.exists() else {}
    elapsed_s = time.monotonic() - t0
    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "elapsed_seconds": round(elapsed_s, 2),
        "git_commit": commit,
        "evaluation_regime_2025_2026": "EXPOSED_REGRESSION_CHECK",
        "winning_architecture": win_arch,
        "winning_hypothesis_hash": win_hash,
        "cumulative_v6_trials": final_v6_trials,
        "cumulative_all_v4_v5_v6_trials": n_trials_all,
        "engine_b_full_2019_2026": eb_full,
        "ablation": ablation_out,
        "benchmarks": bm_out,
        "v6_0_t4_reference": v60_ref.get("engine_a", {}).get("windows", {}),
        "kept_sleeve_mean_corr_stitched": round(mean_corr_full, 4),
        "gauntlet": gauntlet,
    }
    REPORT_JSON_PATH.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")

    # Prospective 2027 manifest
    manifest = [
        "# Neton v6.1 TITAN SURGICAL -- Prospective 2027 Shadow Manifest",
        "",
        f"- **Locked At (UTC):** `{report['generated_at_utc']}`",
        "- **Prospective Virgin Window:** **`2027-01-01 .. 2027-12-31`**",
        f"- **Winning Frozen Architecture:** `{win_arch}`",
        f"- **Frozen `hypothesis_hash`:** `{win_hash}`",
        f"- **Kept Sleeves:** `{', '.join(kept_names)}`",
        f"- **Cumulative `v6_experiment_registry` Trials:** `{final_v6_trials}` / `33`",
        "- **Cost & Risk Rules:** `25 bps` RT baseline / `50 bps` stress, "
        "`|beta_SPY| <= 0.15`, `|w_alpha_etf| <= 0.12`, `|w_stk| <= 0.03`, "
        "`sector_cap <= 0.30`, `SPY` beta hedge overlay `<= 0.60`, causal `ACI` throttle.",
        "- **Evaluation Contract:** Zero parameter edits during 2027; "
        "exact standardized full-period Sortino, `DSR(30 + new_2027_trials)`, "
        "and 500-draw Delisting MC (`2.0%/yr`, `-100%`).",
        "",
    ]
    MANIFEST_2027_PATH.write_text("\n".join(manifest), encoding="utf-8")

    # Markdown certification report
    def _row(lbl: str, d: dict[str, Any]) -> str:
        m25 = d["net_25bps"]
        m50 = d["net_50bps"]
        return (
            f"| {lbl} | `{m25['cagr'] * 100:+.2f}%` | `{m25['vol'] * 100:.2f}%` | "
            f"`{m25['sharpe']:+.3f}` | `{m50['sharpe']:+.3f}` | `{m25['sortino']:+.3f}` | "
            f"`{m25['calmar']:+.3f}` | `{m25['max_dd'] * 100:.2f}%` | `{m25['capm_beta']:+.3f}` | "
            f"`{m25['dsr']:.4f}` | `{m25['dsr_all_v4_v5_v6']:.4f}` | "
            f"`{d['drop_top3m_retention'] * 100:.1f}%` | `{d['delay_1d_retention'] * 100:.1f}%` | "
            f"`{d['delisting_mc_500_net25']['p05_sr']:+.3f}` |"
        )

    md = [
        "# Neton v6.1 -- TITAN SURGICAL Certification Report",
        "",
        f"- **Generated (UTC):** `{report['generated_at_utc']}`",
        f"- **Winning Architecture:** `{win_arch}` (`{win_hash}`)",
        "- **2025-2026 Label:** **`EXPOSED_REGRESSION_CHECK`** (NOT a virgin sealed holdout)",
        f"- **Cumulative Trials:** `v6={final_v6_trials}` / `33` (`v4+v5+v6={n_trials_all}`)",
        f"- **Peak RSS (MB):** `{g9['peak_rss_mb']}` | **Elapsed (s):** `{elapsed_s:.1f}`",
        "",
        "| Window / Mode | CAGR | Vol | SR@25 | SR@50 | Sort | Cal | MDD | Beta "
        "| DSR(v6) | DSR(all) | D3m | +1d | DelMC p05 |",
        "| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: "
        "| ---: | ---: | ---: | ---: | ---: |",
        _row("`DEV 2010-22` RAW", win_res["windows"]["DEV_2010_2022"]["raw"]),
        _row("`DEV 2010-22` TV10", win_res["windows"]["DEV_2010_2022"]["tv10"]),
        _row("`VAL 2023-24` RAW", win_res["windows"]["VAL_2023_2024"]["raw"]),
        _row("`VAL 2023-24` TV10", win_res["windows"]["VAL_2023_2024"]["tv10"]),
        _row("`EXPOSED 25-26` RAW", w_ex_raw),
        _row(
            "`EXPOSED 25-26` TV10",
            win_res["windows"]["EXPOSED_REGRESSION_CHECK_2025_2026"]["tv10"],
        ),
        _row("`STITCHED 10-26` RAW", w_st_raw),
        _row("`STITCHED 10-26` TV10", w_st_tv),
        "",
        "## 9-Gate Stress Gauntlet",
        "",
        "| Gate | Passed |",
        "| :--- | :---: |",
        *[f"| `{k}` | `{v['passed']}` |" for k, v in gauntlet.items()],
        "",
    ]
    REPORT_MD_PATH.write_text("\n".join(md), encoding="utf-8")
    print("\n" + "\n".join(md))
    print(f"Saved -> {REPORT_JSON_PATH}, {REPORT_MD_PATH}, {MANIFEST_2027_PATH}")


if __name__ == "__main__":
    main()
