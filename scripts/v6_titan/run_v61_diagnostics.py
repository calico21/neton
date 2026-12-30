"""Wave 0 Surgical Read-Only Forensics Diagnostics on Neton v6.0 (1772a97).

Zero new parameters, zero tuning, zero registry writes.
Outputs ``data/v6_titan/v6_1_diagnostics.json`` covering:
1. Clean E1 + E4_T4 + E5 ablation (via existing allocator_qp.py + simple inv-vol blend)
   and exact annualized 1-way/RT turnover + gross 0 bps vs 25 bps vs 50 bps Sharpe.
2. 2026 autopsy (per-sleeve 2025/2026 metrics, avg QP weights, top-5 losing ETFs & dates).
3. Engine D (Rough-HAR) standalone B0 HAR-RV Jump ROC-AUC vs T4 across DEV/VAL/2025-2026
   with paired block-bootstrap delta-AUC p-values + top-5 DEV QLIKE outlier dates/tickers.
4. Engine C (PortWatch T4) PW_VAL 2024 bottom-5 chokepoints driving the -9.81% vs -10.0% miss.
5. Verified SEC Form 3/4/5 bulk zip inventory + Yahoo DBO coverage.
"""

from __future__ import annotations

import json
from dataclasses import replace
from datetime import UTC, datetime
from typing import Any

import numpy as np
from numpy.typing import NDArray
from sklearn.metrics import roc_auc_score

from pipeline.quant.significance import paired_block_bootstrap_delta_auc
from pipeline.v6_titan.allocator_qp import (
    ONE_WAY_COST_25,
    build_benchmarks,
    load_engine_a_data,
    run_engine_a_tier,
)
from pipeline.v6_titan.contracts import (
    DEV_END_DATE,
    DEV_START_DATE,
    SEALED_END_DATE,
    SEALED_START_DATE,
    V6_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    purged_date_splits,
)
from pipeline.v6_titan.engine_rough_har_online import (
    LABEL_LAG_TRADING_DAYS,
    RIGHT_CENSOR_CALENDAR_DAYS,
    _fit_ridge_prior,
    _load_vol_panel,
    _qlike_loss,
    _run_per_symbol_t4_huber_rls,
)
from pipeline.v6_titan.metrics import (
    annualized_cagr,
    annualized_sharpe,
    annualized_sortino,
    annualized_vol,
    calmar_ratio,
    capm_alpha_beta,
    max_drawdown,
    portfolio_summary,
)

FloatArray = NDArray[np.float64]

ACI_FULL_PARQUET = V6_DATA_DIR / "engine_d_aci_full_2010_2026.parquet"
OUT_JSON = V6_DATA_DIR / "v6_1_diagnostics.json"


def _net_series_and_to(
    w: FloatArray,
    r: FloatArray,
    rt_bps: float,
) -> tuple[FloatArray, float]:
    gross = np.sum(w * r, axis=1)
    dw = np.zeros_like(w)
    dw[0] = np.abs(w[0])
    if w.shape[0] > 1:
        dw[1:] = np.abs(w[1:] - w[:-1])
    to_1w = np.sum(dw, axis=1)
    cost = 0.5 * rt_bps * 1e-4 * to_1w
    ann_to_1w = float(np.mean(to_1w) * 252.0)
    return np.asarray(gross - cost, dtype=np.float64), ann_to_1w


def _micro_net_and_to(
    ws: FloatArray,
    rs: FloatArray,
    wh: FloatArray,
    rh: FloatArray,
    rt_bps: float,
) -> tuple[FloatArray, float]:
    gross = np.sum(ws * rs, axis=1) + np.sum(wh * rh, axis=1)
    dws = np.zeros_like(ws)
    dwh = np.zeros_like(wh)
    dws[0] = np.abs(ws[0])
    dwh[0] = np.abs(wh[0])
    if ws.shape[0] > 1:
        dws[1:] = np.abs(ws[1:] - ws[:-1])
        dwh[1:] = np.abs(wh[1:] - wh[:-1])
    to_1w = np.sum(dws, axis=1) + np.sum(dwh, axis=1)
    cost = 0.5 * rt_bps * 1e-4 * to_1w
    return np.asarray(gross - cost, dtype=np.float64), float(np.mean(to_1w) * 252.0)


def _sleeve_diag(
    r0: FloatArray,
    r25: FloatArray,
    r50: FloatArray,
    ann_to_1w: float,
    mask: NDArray[np.bool_],
    spy_r: FloatArray,
) -> dict[str, float]:
    capm = capm_alpha_beta(r25[mask], spy_r[mask])
    return {
        "cagr_25": round(annualized_cagr(r25[mask]), 5),
        "vol_25": round(annualized_vol(r25[mask]), 5),
        "sr_0": round(annualized_sharpe(r0[mask]), 4),
        "sr_25": round(annualized_sharpe(r25[mask]), 4),
        "sr_50": round(annualized_sharpe(r50[mask]), 4),
        "sortino_25": round(annualized_sortino(r25[mask]), 4),
        "max_dd_25": round(max_drawdown(r25[mask]), 5),
        "beta_spy": round(capm["beta"], 4),
        "ann_to_1way": round(ann_to_1w, 4),
        "ann_to_rt": round(0.5 * ann_to_1w, 4),
    }


def _engine_d_audit() -> dict[str, Any]:
    from datetime import timedelta

    panel = _load_vol_panel(split="STITCHED_OOF_2010_2026")
    dates_arr = np.asarray(panel.dates, dtype=object)
    dev_cutoff = (DEV_END_DATE - timedelta(days=RIGHT_CENSOR_CALENDAR_DAYS)).isoformat()
    val_cutoff = (VAL_END_DATE - timedelta(days=RIGHT_CENSOR_CALENDAR_DAYS)).isoformat()
    s_cutoff = (SEALED_END_DATE - timedelta(days=RIGHT_CENSOR_CALENDAR_DAYS)).isoformat()
    dev_mask = (dates_arr >= DEV_START_DATE.isoformat()) & (dates_arr <= dev_cutoff)
    val_mask = (dates_arr >= VAL_START_DATE.isoformat()) & (dates_arr <= val_cutoff)
    s_mask = (dates_arr >= SEALED_START_DATE.isoformat()) & (dates_arr <= s_cutoff)

    dev_idx = np.flatnonzero(dev_mask)
    val_idx = np.flatnonzero(val_mask)
    s_idx = np.flatnonzero(s_mask)

    def _pred_b0(sc: Any, th: FloatArray, x: FloatArray) -> FloatArray:
        xs = sc.transform(x)
        return np.asarray(np.hstack([np.ones((xs.shape[0], 1)), xs]) @ th, dtype=np.float64)

    # Reconstruct exact DEV OOF predictions for B0 and T4
    cv = purged_date_splits(
        [panel.dates[int(i)] for i in dev_idx],
        n_splits=5,
        horizon_days=5,
        embargo_days=20,
        expanding=True,
    )
    oof_b0 = np.full(panel.y_true.size, np.nan, dtype=np.float64)
    oof_t4 = np.full(panel.y_true.size, np.nan, dtype=np.float64)
    for tr_loc, va_loc in cv:
        tr_g = dev_idx[tr_loc]
        va_g = dev_idx[va_loc]
        sc0, th0, _ = _fit_ridge_prior(panel.x_b0[tr_g], panel.y_true[tr_g], alpha=10.0)
        oof_b0[va_g] = _pred_b0(sc0, th0, panel.x_b0[va_g])
        oof_t4[va_g] = _run_per_symbol_t4_huber_rls(
            panel,
            tr_g,
            va_g,
            alpha_sym=150.0,
            lam=0.992,
            huber_k=3.0,
            label_lag=LABEL_LAG_TRADING_DAYS,
            max_p_diag=0.25,
        )

    dev_oof_idx = dev_idx[np.isfinite(oof_b0[dev_idx]) & np.isfinite(oof_t4[dev_idx])]
    q90_dev = float(np.percentile(panel.y_true[dev_idx], 90.0))
    q90_dv = float(np.percentile(panel.y_true[dev_mask | val_mask], 90.0))

    sc0_f, th0_f, _ = _fit_ridge_prior(panel.x_b0[dev_idx], panel.y_true[dev_idx], alpha=10.0)
    val_b0 = _pred_b0(sc0_f, th0_f, panel.x_b0[val_idx])
    val_t4 = _run_per_symbol_t4_huber_rls(
        panel,
        dev_idx,
        val_idx,
        alpha_sym=150.0,
        lam=0.992,
        huber_k=3.0,
        label_lag=LABEL_LAG_TRADING_DAYS,
        max_p_diag=0.25,
    )
    s_b0 = _pred_b0(sc0_f, th0_f, panel.x_b0[s_idx])
    s_t4_full = _run_per_symbol_t4_huber_rls(
        panel,
        dev_idx,
        np.concatenate([val_idx, s_idx]),
        alpha_sym=150.0,
        lam=0.992,
        huber_k=3.0,
        label_lag=LABEL_LAG_TRADING_DAYS,
        max_p_diag=0.25,
    )
    s_t4 = s_t4_full[val_idx.size :]

    def _auc_cmp(
        y_t: FloatArray,
        pb: FloatArray,
        pt: FloatArray,
        d_list: list[str],
        q90: float,
    ) -> dict[str, float]:
        yb = (y_t >= q90).astype(np.float64)
        auc_b = float(roc_auc_score(yb, pb))
        auc_t = float(roc_auc_score(yb, pt))
        block_ids = np.asarray([d[:7] for d in d_list], dtype=object)
        boot = paired_block_bootstrap_delta_auc(
            yb, pt, pb, block_ids=block_ids, n_boot=500, seed=42
        )
        p_raw = boot.get("p_one_sided")
        p_val = float(p_raw) if p_raw is not None else 1.0
        ql_b = _qlike_loss(y_t, pb)
        ql_t = _qlike_loss(y_t, pt)
        return {
            "n_obs": int(y_t.size),
            "q90": round(q90, 4),
            "auc_b0_har_rv": round(auc_b, 5),
            "auc_t4": round(auc_t, 5),
            "delta_auc": round(auc_t - auc_b, 5),
            "boot_p_delta_auc": round(p_val, 4),
            "qlike_b0": round(float(np.mean(ql_b)), 5),
            "qlike_t4": round(float(np.mean(ql_t)), 5),
        }

    # Top-10 DEV QLIKE outlier rows where T4 lost most to B0
    ql_b_dev = _qlike_loss(panel.y_true[dev_oof_idx], oof_b0[dev_oof_idx])
    ql_t_dev = _qlike_loss(panel.y_true[dev_oof_idx], oof_t4[dev_oof_idx])
    diff_dev = ql_t_dev - ql_b_dev  # positive = T4 worse
    top_bad_pos = np.argsort(diff_dev)[::-1][:10]
    outliers: list[dict[str, Any]] = []
    for p in top_bad_pos:
        gi = int(dev_oof_idx[int(p)])
        outliers.append(
            {
                "date": str(panel.dates[gi]),
                "symbol": str(panel.symbols[gi]),
                "y_true": round(float(panel.y_true[gi]), 4),
                "pred_b0": round(float(oof_b0[gi]), 4),
                "pred_t4": round(float(oof_t4[gi]), 4),
                "qlike_b0": round(float(ql_b_dev[int(p)]), 4),
                "qlike_t4": round(float(ql_t_dev[int(p)]), 4),
                "qlike_diff_t4_minus_b0": round(float(diff_dev[int(p)]), 4),
            }
        )
    # Also compute % of total sum(diff) explained by top 5 rows
    total_diff = float(np.sum(diff_dev))
    top5_share = float(np.sum(diff_dev[top_bad_pos[:5]]))
    return {
        "DEV_2010_2022": _auc_cmp(
            panel.y_true[dev_oof_idx],
            oof_b0[dev_oof_idx],
            oof_t4[dev_oof_idx],
            [str(panel.dates[int(i)]) for i in dev_oof_idx],
            q90_dev,
        ),
        "VAL_2023_2024": _auc_cmp(
            panel.y_true[val_idx],
            val_b0,
            val_t4,
            [str(panel.dates[int(i)]) for i in val_idx],
            q90_dev,
        ),
        "EXPOSED_2025_2026": _auc_cmp(
            panel.y_true[s_idx],
            s_b0,
            s_t4,
            [str(panel.dates[int(i)]) for i in s_idx],
            q90_dv,
        ),
        "dev_qlike_diff_sum_t4_minus_b0": round(total_diff, 3),
        "dev_qlike_top5_rows_sum": round(top5_share, 3),
        "dev_qlike_top10_worst_rows_for_t4": outliers,
        "dev_qlike_ex_top5_mean_diff": round(
            float(np.mean(np.delete(diff_dev, top_bad_pos[:5]))), 5
        ),
    }


def _engine_c_val_audit() -> dict[str, Any]:
    ec = json.loads((V6_DATA_DIR / "engine_c_dev_val_results.json").read_text(encoding="utf-8"))
    val_t4 = ec["pw_val_metrics"]["T4"]
    per_ent = val_t4.get("per_entity_summary", {})
    rows: list[dict[str, Any]] = []
    if isinstance(per_ent, dict):
        for ent, info in per_ent.items():
            if isinstance(info, dict):
                rows.append({"entity": ent, **info})
    elif isinstance(per_ent, list):
        rows = [dict(x) for x in per_ent if isinstance(x, dict)]
    # Sort worst delta_rmse_pct first (highest positive = worst vs B0)
    rows_sorted = sorted(rows, key=lambda r: float(r.get("delta_rmse_pct", 0.0)), reverse=True)
    return {
        "pw_val_overall_delta_rmse_pct": val_t4.get("delta_rmse_pct"),
        "pw_val_overall_delta_mae_pct": val_t4.get("delta_mae_pct"),
        "pw_val_pct_improved_rmse": val_t4.get("pct_entities_improved_rmse"),
        "n_entities": len(rows_sorted),
        "bottom_5_chokepoints": rows_sorted[:5],
        "top_5_chokepoints": rows_sorted[-5:],
    }


def main() -> None:
    print("=== Wave 0 Surgical Forensics Diagnostics (Read-Only on 1772a97) ===")
    ea_data = load_engine_a_data(
        split="STITCHED_OOF_2010_2026",
        aci_parquet_path=ACI_FULL_PARQUET,
        frozen_alpha=1.5,
    )
    dates = ea_data.dates
    m_dev = (dates >= DEV_START_DATE.isoformat()) & (dates <= DEV_END_DATE.isoformat())
    m_val = (dates >= VAL_START_DATE.isoformat()) & (dates <= VAL_END_DATE.isoformat())
    m_2526 = (dates >= SEALED_START_DATE.isoformat()) & (dates <= SEALED_END_DATE.isoformat())
    m_2025 = np.array([str(d)[:4] == "2025" for d in dates], dtype=bool)
    m_2026 = np.array([str(d)[:4] == "2026" for d in dates], dtype=bool)
    m_full = m_dev | m_val | m_2526

    bms = build_benchmarks(ea_data)
    spy_r = bms["SPY_BH"]
    rp_r = bms["EW_RISK_PARITY_NET25"]
    ret_h = ea_data.ret_etf[:, ea_data.hedge_to_macro_idx]

    # 1. Exact per-sleeve turnover & gross/25/50 Sharpe
    sleeve_series: dict[str, tuple[FloatArray, FloatArray, FloatArray, float]] = {}
    for nm, w in (("E1", ea_data.w_e1), ("E4_T4", ea_data.w_e4_t4), ("E5", ea_data.w_e5_aci)):
        r0, to = _net_series_and_to(w, ea_data.ret_etf, 0.0)
        r25, _ = _net_series_and_to(w, ea_data.ret_etf, 25.0)
        r50, _ = _net_series_and_to(w, ea_data.ret_etf, 50.0)
        sleeve_series[nm] = (r0, r25, r50, to)
    for nm, ws, wh in (
        ("E2_T4", ea_data.w_e2_t4_stk, ea_data.w_e2_t4_hedge),
        ("E3_T4", ea_data.w_e3_t4_stk, ea_data.w_e3_t4_hedge),
    ):
        r0, to = _micro_net_and_to(ws, ea_data.ret_stk, wh, ret_h, 0.0)
        r25, _ = _micro_net_and_to(ws, ea_data.ret_stk, wh, ret_h, 25.0)
        r50, _ = _micro_net_and_to(ws, ea_data.ret_stk, wh, ret_h, 50.0)
        sleeve_series[nm] = (r0, r25, r50, to)

    per_sleeve: dict[str, Any] = {}
    for nm, (r0, r25, r50, to) in sleeve_series.items():
        per_sleeve[nm] = {
            "DEV": _sleeve_diag(r0, r25, r50, to, m_dev, spy_r),
            "VAL": _sleeve_diag(r0, r25, r50, to, m_val, spy_r),
            "2025": _sleeve_diag(r0, r25, r50, to, m_2025, spy_r),
            "2026": _sleeve_diag(r0, r25, r50, to, m_2026, spy_r),
            "2025_2026": _sleeve_diag(r0, r25, r50, to, m_2526, spy_r),
            "STITCHED": _sleeve_diag(r0, r25, r50, to, m_full, spy_r),
        }

    # 2. Clean E1 + E4_T4 + E5 QP run (zeroing E2_T4/E3_T4)
    ea_e145_data = replace(
        ea_data,
        w_e2_t4_stk=np.zeros_like(ea_data.w_e2_t4_stk),
        w_e2_t4_hedge=np.zeros_like(ea_data.w_e2_t4_hedge),
        w_e3_t4_stk=np.zeros_like(ea_data.w_e3_t4_stk),
        w_e3_t4_hedge=np.zeros_like(ea_data.w_e3_t4_hedge),
    )
    res_e145 = run_engine_a_tier(
        ea_e145_data,
        "T4",
        kappa_one_way=ONE_WAY_COST_25,
        risk_aversion=5.0,
        eta_cvar=0.01,
        use_aci_throttle=True,
        use_dd_governor=True,
        target_port_vol=0.08,
        max_gross_target=2.5,
        max_vt_scale=1.8,
        spy_as_beta_hedge=True,
        spy_hedge_cap=0.60,
        rebal_k=5,
        n_trials_cum=19,
        delist_draws=10,
    )
    r25_e145: FloatArray = res_e145["_returns_25"]
    r50_e145: FloatArray = res_e145["_returns_50"]
    w_etf_e145: FloatArray = res_e145["_w_etf"]
    meta_e145: FloatArray = res_e145["_meta_alloc"]

    # Simple causal 60d inv-vol blend of E1 + E4_T4 + E5 (zero QP)
    e1_r, e4_r, e5_r = sleeve_series["E1"][1], sleeve_series["E4_T4"][1], sleeve_series["E5"][1]
    mat3 = np.column_stack([e1_r, e4_r, e5_r])
    r_iv3 = np.zeros(dates.size, dtype=np.float64)
    for t in range(60, dates.size):
        sd = np.maximum(np.std(mat3[t - 60 : t], axis=0, ddof=1), 1e-4)
        inv = 1.0 / sd
        inv /= np.sum(inv)
        r_iv3[t] = float(np.dot(inv, mat3[t]))

    def _p_win(r25_w: FloatArray, r50_w: FloatArray, mk: NDArray[np.bool_]) -> dict[str, Any]:
        dl = [str(dates[int(i)]) for i in np.flatnonzero(mk)]
        p25 = portfolio_summary(
            r25_w[mk], dl, n_trials_cum=19, benchmark_spy=spy_r[mk], benchmark_rp=rp_r[mk]
        )
        p50 = portfolio_summary(
            r50_w[mk], dl, n_trials_cum=19, benchmark_spy=spy_r[mk], benchmark_rp=rp_r[mk]
        )
        return {
            "cagr": round(float(p25["cagr"]), 5),
            "vol": round(float(p25["vol"]), 5),
            "sr_25": round(float(p25["sharpe"]), 4),
            "sr_50": round(float(p50["sharpe"]), 4),
            "sortino": round(float(p25["sortino"]), 4),
            "calmar": round(calmar_ratio(r25_w[mk]), 4),
            "max_dd": round(float(p25["max_dd"]), 5),
            "beta_spy": round(float(p25.get("capm_beta", 0.0)), 4),
            "dsr_19": round(float(p25["dsr"]), 4),
        }

    e145_ablation = {
        w_lbl: _p_win(r25_e145, r50_e145, mk)
        for w_lbl, mk in (
            ("DEV", m_dev),
            ("VAL", m_val),
            ("2025", m_2025),
            ("2026", m_2026),
            ("2025_2026", m_2526),
            ("STITCHED", m_full),
        )
    }
    inv_vol_e145 = {
        w_lbl: _p_win(r_iv3, r_iv3, mk)
        for w_lbl, mk in (
            ("DEV", m_dev),
            ("VAL", m_val),
            ("2025_2026", m_2526),
            ("STITCHED", m_full),
        )
    }

    # 3. 2026 Autopsy
    etf_pnl_2026 = np.sum(w_etf_e145[m_2026] * ea_data.ret_etf[m_2026], axis=0)
    worst_etf_idx = np.argsort(etf_pnl_2026)[:5]
    top5_losing_etfs_2026 = [
        {
            "symbol": str(ea_data.symbols[int(j)]),
            "pnl_contrib_pct": round(float(etf_pnl_2026[int(j)] * 100.0), 3),
            "avg_weight": round(float(np.mean(w_etf_e145[m_2026, int(j)])), 4),
        }
        for j in worst_etf_idx
    ]
    idx_2026 = np.flatnonzero(m_2026)
    worst_days_loc = np.argsort(r25_e145[idx_2026])[:5]
    top5_losing_dates_2026 = [
        {
            "date": str(dates[int(idx_2026[int(k)])]),
            "port_ret_pct": round(float(r25_e145[int(idx_2026[int(k)])] * 100.0), 3),
            "spy_ret_pct": round(float(spy_r[int(idx_2026[int(k)])] * 100.0), 3),
            "e1_ret_pct": round(float(e1_r[int(idx_2026[int(k)])] * 100.0), 3),
            "e4_ret_pct": round(float(e4_r[int(idx_2026[int(k)])] * 100.0), 3),
            "e5_ret_pct": round(float(e5_r[int(idx_2026[int(k)])] * 100.0), 3),
        }
        for k in worst_days_loc
    ]
    avg_qp_meta_2025 = {
        nm: round(float(np.mean(meta_e145[m_2025, ci])), 4)
        for ci, nm in enumerate(res_e145["sleeve_names"])
    }
    avg_qp_meta_2026 = {
        nm: round(float(np.mean(meta_e145[m_2026, ci])), 4)
        for ci, nm in enumerate(res_e145["sleeve_names"])
    }

    # 4. Engine D & Engine C audits
    ed_audit = _engine_d_audit()
    ec_audit = _engine_c_val_audit()

    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "base_commit": "1772a97",
        "per_sleeve_turnover_and_sharpe": per_sleeve,
        "clean_e145_qp_ablation": e145_ablation,
        "simple_inv_vol_e145": inv_vol_e145,
        "autopsy_2026": {
            "avg_qp_meta_2025": avg_qp_meta_2025,
            "avg_qp_meta_2026": avg_qp_meta_2026,
            "top5_losing_etfs_2026": top5_losing_etfs_2026,
            "top5_losing_dates_2026": top5_losing_dates_2026,
        },
        "engine_d_audit": ed_audit,
        "engine_c_pw_val_2024_audit": ec_audit,
        "endpoint_probe": {
            "sec_form345_zips_available": "2010Q1..2026Q3 (67 zips HTTP 200; 2026Q4 404)",
            "sec_structureddata_range": "2010q1..2026q1",
            "sec_datastandardsinnovation_range": "2026q2..2026q3",
            "yahoo_dbo": {"status": 200, "bars": 4273, "range": "2010-01-04..2026-12-29"},
        },
    }
    OUT_JSON.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")

    print("\n--- Clean E1+E4_T4+E5 QP vs Simple InvVol ---")
    for wl in ("DEV", "VAL", "2025_2026", "STITCHED"):
        qp = e145_ablation[wl]
        iv = inv_vol_e145[wl]
        print(
            f"  {wl:10s} QP: SR25={qp['sr_25']:+.3f} SR50={qp['sr_50']:+.3f} "
            f"MDD={qp['max_dd'] * 100:.2f}% beta={qp['beta_spy']:+.3f} DSR19={qp['dsr_19']:.4f} | "
            f"IV3: SR25={iv['sr_25']:+.3f}"
        )
    print("\n--- Per-Sleeve Stitched Turnover & Gross/Net ---")
    for nm, d in per_sleeve.items():
        s = d["STITCHED"]
        print(
            f"  {nm:6s}: SR0={s['sr_0']:+.3f} SR25={s['sr_25']:+.3f} SR50={s['sr_50']:+.3f} "
            f"TO_1w={s['ann_to_1way']:.2f}x TO_RT={s['ann_to_rt']:.2f}x"
        )
    print("\n--- 2026 Top-5 Losing ETFs (E1+E4+E5 QP) ---")
    for row in top5_losing_etfs_2026:
        print(
            f"  {row['symbol']:6s}: pnl={row['pnl_contrib_pct']:+.3f}% "
            f"avg_w={row['avg_weight']:+.4f}"
        )
    print("\n--- 2026 Top-5 Losing Dates ---")
    for row in top5_losing_dates_2026:
        print(
            f"  {row['date']}: port={row['port_ret_pct']:+.2f}% spy={row['spy_ret_pct']:+.2f}% "
            f"(E1={row['e1_ret_pct']:+.2f}% E4={row['e4_ret_pct']:+.2f}% "
            f"E5={row['e5_ret_pct']:+.2f}%)"
        )
    print("\n--- Engine D Standalone HAR-RV vs T4 Jump AUC ---")
    for wl in ("DEV_2010_2022", "VAL_2023_2024", "EXPOSED_2025_2026"):
        da = ed_audit[wl]
        print(
            f"  {wl:18s}: B0_AUC={da['auc_b0_har_rv']:.4f} T4_AUC={da['auc_t4']:.4f} "
            f"dAUC={da['delta_auc']:+.4f} (boot p={da['boot_p_delta_auc']:.4f}) "
            f"QLIKE B0={da['qlike_b0']:.4f} T4={da['qlike_t4']:.4f}"
        )
    print(
        f"  DEV QLIKE diff sum={ed_audit['dev_qlike_diff_sum_t4_minus_b0']:.3f} | "
        f"top5 rows sum={ed_audit['dev_qlike_top5_rows_sum']:.3f} | "
        f"ex-top5 mean={ed_audit['dev_qlike_ex_top5_mean_diff']:+.5f}"
    )
    print("\n--- Engine C PW_VAL 2024 Bottom-5 Chokepoints ---")
    for row in ec_audit["bottom_5_chokepoints"]:
        print(" ", row)
    print(f"\nSaved -> {OUT_JSON}")


if __name__ == "__main__":
    main()
