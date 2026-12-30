"""Neton v6 TITAN — Wave 3 Single-Shot SEALED_TEST_2025_2026 Certification & 9-Gate Gauntlet.

Verifies frozen Wave 2 candidate hashes in ``docs/PREREGISTRATION_V6_TITAN.md``,
executes EXACTLY ONE single-shot evaluation on ``SEALED_TEST_2025_2026`` across
all four engines (plus full stitched OOF), appends 4 immutable certification records
to ``v6_experiment_registry`` (bringing cumulative count to 19 <= 24), executes
the 9-Gate Adversarial Stress Gauntlet, and persists:
  - ``data/v6_titan/v6_titan_certification_report.json``
  - ``data/v6_titan/v6_titan_certification_report.md``

Zero re-tuning on 2025-2026. Zero secret logging. Zero mutations to frozen v4/v5.
"""

from __future__ import annotations

import json
import math
import re
import resource
import subprocess
import time
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from numpy.typing import NDArray

from pipeline.v6_titan.allocator_qp import (
    ONE_WAY_COST_25,
    build_benchmarks,
    compute_5x5_corr,
    load_engine_a_data,
    run_engine_a_tier,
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
    portwatch_first_tradable_date,
    portwatch_last_published_obs_date,
    right_censor_targets,
)
from pipeline.v6_titan.engine_portwatch_kalman import (
    run_engine_c,
    run_imm_kalman_filter_for_entity,
)
from pipeline.v6_titan.engine_rough_har_online import (
    online_rls_predict_update,
    run_engine_d,
)
from pipeline.v6_titan.leontief_v6 import (
    compute_effective_matrix,
    load_leontief_v6,
)
from pipeline.v6_titan.metrics import (
    annualized_cagr,
    annualized_sharpe,
    annualized_sortino,
    annualized_vol,
    calmar_ratio,
    capm_alpha_beta,
    delisting_monte_carlo_stress,
    drop_top_k_months_retention,
    max_drawdown,
    portfolio_summary,
)
from pipeline.v6_titan.registry import (
    V6TrialRecord,
    append_v6_trial,
    count_v6_trials,
    current_git_commit,
    next_v6_trial_number,
)
from pipeline.v6_titan.sleeves_micro_event import (
    _load_audited_shocks,
    load_panel_data,
    run_engine_b,
)

FloatArray = NDArray[np.float64]

PREREG_PATH = Path("docs/PREREGISTRATION_V6_TITAN.md")
REPORT_JSON_PATH = V6_DATA_DIR / "v6_titan_certification_report.json"
REPORT_MD_PATH = V6_DATA_DIR / "v6_titan_certification_report.md"

ACI_DEV_VAL_PARQUET = V6_DATA_DIR / "engine_d_aci_dev_val.parquet"
ACI_SEALED_PARQUET = V6_DATA_DIR / "engine_d_aci_sealed.parquet"
ACI_FULL_PARQUET = V6_DATA_DIR / "engine_d_aci_full_2010_2026.parquet"

FROZEN_V4_V5_PATHS: tuple[str, ...] = (
    "pipeline/quant/models_v4_2.py",
    "pipeline/verdict.py",
    "docs/PREREGISTRATION_2027.md",
    *[f"db/migrations/{i:04d}_" for i in range(1, 17)],
)


def _parse_prereg_hashes() -> dict[str, tuple[str, str]]:
    """Extract ``engine -> (winning_tier, hypothesis_hash)`` from PREREGISTRATION Section 5."""
    text = PREREG_PATH.read_text(encoding="utf-8")
    out: dict[str, tuple[str, str]] = {}
    pat = re.compile(
        r"\|\s*`(ENGINE_[A-D]_[A-Z0-9_]+)`\s*\|\s*`([^`]+)`\s*\|\s*`([0-9a-f]{24})`\s*\|"
    )
    for m in pat.finditer(text):
        out[m.group(1)] = (m.group(2), m.group(3))
    return out


def _verify_frozen_hashes() -> dict[str, tuple[str, str]]:
    """Assert exact match between PREREGISTRATION Section 5 and Wave 2 JSON outputs."""
    prereg = _parse_prereg_hashes()
    required: dict[str, tuple[Path, Callable[[dict[str, Any]], str]]] = {
        "ENGINE_A_PORTFOLIO": (
            V6_DATA_DIR / "engine_a_dev_val_results.json",
            lambda d: str(d["hypothesis_hash"]),
        ),
        "ENGINE_B_LEONTIEF": (
            V6_DATA_DIR / "engine_b_dev_val_results.json",
            lambda d: str(d["tiers"]["T2_NONLINEAR_STATE"]["hypothesis_hash"]),
        ),
        "ENGINE_C_PORTWATCH_KF": (
            V6_DATA_DIR / "engine_c_dev_val_results.json",
            lambda d: str(d["hypothesis_hash"]),
        ),
        "ENGINE_D_ROUGH_HAR_ACI": (
            V6_DATA_DIR / "engine_d_dev_val_results.json",
            lambda d: str(d["hypothesis_hash"]),
        ),
    }
    for eng, (path, getter) in required.items():
        if eng not in prereg:
            raise RuntimeError(f"Missing frozen hash for {eng} in {PREREG_PATH}")
        data = json.loads(path.read_text(encoding="utf-8"))
        actual = getter(data)
        expected = prereg[eng][1]
        if actual != expected:
            raise RuntimeError(
                f"FROZEN HASH MISMATCH for {eng}: prereg={expected} vs actual={actual}"
            )
    return prereg


def _combine_aci_parquets(dev_val_path: Path, sealed_path: Path, out_path: Path) -> int:
    """Concatenate DEV+VAL and SEALED ACI parquet files into full 2010-2026 causal ACI table."""
    t_dv = pq.read_table(dev_val_path)
    t_s = pq.read_table(sealed_path)
    combined = pa.concat_tables([t_dv, t_s], promote_options="default")
    out_path.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(combined, out_path)
    return int(combined.num_rows)


def _mean_offdiag_corr(corr_mat: dict[str, dict[str, float]]) -> float:
    keys = sorted(corr_mat.keys())
    vals: list[float] = []
    for i, a in enumerate(keys):
        for j, b in enumerate(keys):
            if j > i:
                v = float(corr_mat[a].get(b, 0.0))
                if math.isfinite(v):
                    vals.append(v)
    return float(np.mean(vals)) if vals else 0.0


def _check_engine_a_pass(
    stitched: dict[str, Any],
    sealed: dict[str, Any],
    mean_corr_stitched: float,
) -> bool:
    m25_16 = stitched["net_25bps"]
    m50_16 = stitched["net_50bps"]
    m25_s = sealed["net_25bps"]
    m50_s = sealed["net_50bps"]
    return bool(
        m25_16["sharpe"] >= 1.50
        and m50_16["sharpe"] >= 1.15
        and m25_s["sharpe"] >= 1.30
        and m50_s["sharpe"] >= 0.95
        and m25_16["dsr"] >= 0.95
        and m25_16["psr"] >= 0.995
        and m25_16["sortino"] >= 2.00
        and m25_16["calmar"] >= 1.50
        and m25_16["max_dd"] <= 0.10
        and abs(m25_16.get("capm_beta", 1.0)) <= 0.15
        and m25_16.get("capm_alpha_tstat", 0.0) >= 3.5
        and m25_16.get("ir_vs_ewrp", -1.0) >= 0.50
        and mean_corr_stitched <= 0.25
        and stitched["drop_top3m_retention"] >= 0.70
        and sealed["drop_top3m_retention"] >= 0.70
        and stitched["delay_1d_retention"] >= 0.75
        and stitched["delisting_mc_500_net25"]["p05_sr"] >= 1.10
    )


def _check_engine_b_pass(full_all_core: dict[str, Any], sealed_all_core: dict[str, Any]) -> bool:
    return bool(
        float(full_all_core.get("mean_rank_ic", -1.0)) >= 0.25
        and float(full_all_core.get("p_ttest_one_sided", 1.0)) < 0.01
        and float(full_all_core.get("q5_gt_q1_hit_rate", 0.0)) >= 0.70
        and float(full_all_core.get("q5_minus_q1_net50_bps", -1.0)) > 0.0
        and float(sealed_all_core.get("mean_rank_ic", -1.0)) >= 0.20
    )


def _check_engine_c_pass(
    dev_m: dict[str, Any], val_m: dict[str, Any], sealed_m: dict[str, Any]
) -> bool:
    return bool(
        dev_m.get("gate_pass", False)
        and val_m.get("gate_pass", False)
        and sealed_m.get("gate_pass", False)
    )


def _check_engine_d_pass(
    dev_m: dict[str, Any], val_m: dict[str, Any], sealed_m: dict[str, Any]
) -> bool:
    return bool(
        dev_m.get("gate_pass", False)
        and val_m.get("gate_pass", False)
        and sealed_m.get("gate_pass", False)
    )


def _eval_engine_a_window(
    r25: FloatArray,
    r50: FloatArray,
    r25_del: FloatArray,
    w_exec_stk: FloatArray,
    dates: NDArray[Any],
    bms_raw: dict[str, FloatArray],
    mask: NDArray[np.bool_],
    *,
    n_trials_cum: int,
    delist_draws: int = 500,
) -> dict[str, Any]:
    d_list = [str(dates[int(i)]) for i in np.flatnonzero(mask)]
    r25_w = r25[mask]
    r50_w = r50[mask]
    r25_del_w = r25_del[mask]
    spy_w = bms_raw["SPY_BH"][mask]
    rp_w = bms_raw["EW_RISK_PARITY_NET25"][mask]
    p25 = portfolio_summary(
        r25_w, d_list, n_trials_cum=n_trials_cum, benchmark_spy=spy_w, benchmark_rp=rp_w
    )
    p50 = portfolio_summary(
        r50_w, d_list, n_trials_cum=n_trials_cum, benchmark_spy=spy_w, benchmark_rp=rp_w
    )
    # True weight-delayed (+1 trading day) execution return series from allocator_qp
    sr_base = float(p25["sharpe"])
    sr_del = annualized_sharpe(r25_del_w)
    del_ret = (sr_del / sr_base) if abs(sr_base) > 1e-9 else 0.0
    drop3 = drop_top_k_months_retention(r25_w, d_list, k=3)
    w_long_stk = np.maximum(w_exec_stk[mask], 0.0)
    delist_mc = delisting_monte_carlo_stress(
        w_long_stk, r25_w, annual_hazard=0.02, loss_severity=-1.0, n_draws=delist_draws, seed=42
    )
    return {
        "n_obs": int(np.sum(mask)),
        "net_25bps": {k: (round(v, 5) if isinstance(v, float) else v) for k, v in p25.items()},
        "net_50bps": {k: (round(v, 5) if isinstance(v, float) else v) for k, v in p50.items()},
        "delay_1d_sr": round(sr_del, 5),
        "delay_1d_retention": round(del_ret, 5),
        "drop_top3m_sr": round(float(drop3["dropped_sr"]), 5),
        "drop_top3m_retention": round(float(drop3["retention_ratio"]), 5),
        "drop_top3m_months": drop3["dropped_months"],
        "delisting_mc_500_net25": {k: round(float(v), 5) for k, v in delist_mc.items()},
    }


def _run_gate1_causality_mutation() -> dict[str, Any]:
    """Gate 1: T_k causality mutation invariants across COT, PortWatch, EDGAR, RLS, Leontief."""
    # 1. PortWatch IMM Kalman Tuesday T_k invariance
    rng = np.random.default_rng(7)
    n = 120
    y_base = 3.0 + 0.05 * rng.standard_normal(n)
    seas = np.zeros(n, dtype=np.float64)
    w_std = rng.standard_normal((n, 4))
    last_pub = np.array([max(-1, i - (2 + (i % 7))) for i in range(n)], dtype=np.int64)
    r_base = run_imm_kalman_filter_for_entity(y_base, seas, w_std, last_pub)
    t_probe = 80
    cutoff = int(last_pub[t_probe])
    y_mut = y_base.copy()
    y_mut[cutoff + 1 :] += 50.0  # mutate unpublished post-T_k observations!
    r_mut = run_imm_kalman_filter_for_entity(y_mut, seas, w_std, last_pub)
    pw_diff = abs(float(r_base.kf_pred_7d[t_probe] - r_mut.kf_pred_7d[t_probe]))

    # 2. Online Huber-RLS label_lag=5 invariance
    x_rls = rng.standard_normal((100, 5))
    y_rls = rng.standard_normal(100)
    dates_rls = [(date(2024, 1, 2) + timedelta(days=i)).isoformat() for i in range(100)]
    th0 = np.zeros(5, dtype=np.float64)
    p0 = np.eye(5, dtype=np.float64) * 0.25
    pred1 = online_rls_predict_update(
        x_rls, y_rls, dates_rls, theta0=th0, p0=p0, lam=0.992, label_lag=5, huber_k=3.0
    )
    y_rls_mut = y_rls.copy()
    y_rls_mut[56:] += 100.0  # mutate unrevealed targets t-4..t for t=60
    pred2 = online_rls_predict_update(
        x_rls, y_rls_mut, dates_rls, theta0=th0, p0=p0, lam=0.992, label_lag=5, huber_k=3.0
    )
    rls_diff = abs(float(pred1[60] - pred2[60]))

    # 3. COT, PortWatch & EDGAR calendar rules
    cot_tue = date(2026, 3, 3)  # Tuesday
    cot_mon = cot_first_tradable_date(cot_tue)
    pw_obs = date(2026, 3, 3)  # Tuesday
    pw_wed = portwatch_first_tradable_date(pw_obs)
    pw_age = (pw_wed - pw_obs).days
    pw_last_tue = portwatch_last_published_obs_date(date(2026, 3, 10))
    edgar_pre = edgar_first_tradable_date(datetime(2026, 3, 2, 18, 0, tzinfo=UTC))  # Mon 13:00 EST
    edgar_post = edgar_first_tradable_date(datetime(2026, 3, 2, 22, 0, tzinfo=UTC))  # Mon 17:00 EST
    cens = right_censor_targets(
        [date(2026, 12, 25), date(2026, 12, 20)],
        [1.0, 1.0],
        horizon_days=5,
        observed_through=date(2026, 12, 29),
    )

    ok = bool(
        pw_diff == 0.0
        and rls_diff == 0.0
        and cot_mon.weekday() == 0
        and 2 <= pw_age <= 8
        and pw_last_tue == date(2026, 3, 2)
        and edgar_pre == date(2026, 3, 3)
        and edgar_post == date(2026, 3, 4)
        and cens[0] is None
        and cens[1] == 1.0
    )
    return {
        "passed": ok,
        "portwatch_imm_mutation_max_diff": pw_diff,
        "rls_lag5_mutation_max_diff": rls_diff,
        "cot_tue_to_mon": f"{cot_tue} -> {cot_mon} (wd={cot_mon.weekday()})",
        "pw_tue_to_wed_age": pw_age,
        "edgar_pre_16et": str(edgar_pre),
        "edgar_post_16et": str(edgar_post),
        "right_censor_incomplete_1_is_none": cens[0] is None,
    }


def _check_frozen_repo_and_daemons() -> dict[str, Any]:
    """Gate 9: Verify frozen v4/v5 repo zero-diff, DB counts, daemons, RSS, ollama, secrets."""
    frozen_files = [
        "pipeline/quant/models_v4_2.py",
        "pipeline/verdict.py",
        "docs/PREREGISTRATION_2027.md",
        *[str(p) for p in sorted(Path("db/migrations").glob("000[1-9]_*.sql"))],
        *[str(p) for p in sorted(Path("db/migrations").glob("001[0-6]_*.sql"))],
    ]
    diff_out = subprocess.check_output(
        ["git", "diff", "v4.4-freeze-2027", "--", *frozen_files], text=True
    ).strip()
    frozen_diff_empty = diff_out == ""

    # DB counts
    import psycopg

    db_counts: dict[str, int] = {}
    with psycopg.connect(V6_DEFAULT_PG_DSN, autocommit=True) as conn, conn.cursor() as cur:
        for tbl in ("v4_experiment_registry", "v5_experiment_registry", "v6_experiment_registry"):
            cur.execute(f"SELECT count(*) FROM {tbl}")
            row = cur.fetchone()
            db_counts[tbl] = int(row[0]) if row else -1

    # Daemons
    sched_active = (
        subprocess.run(
            ["systemctl", "--user", "is-active", "neton-geo-scheduler.service"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == "active"
    )
    shadow_active = (
        subprocess.run(
            ["systemctl", "--user", "is-active", "neton-geo-shadow.timer"],
            capture_output=True,
            text=True,
        ).stdout.strip()
        == "active"
    )

    # Ollama ps empty
    ollama_out = subprocess.run(["ollama", "ps"], capture_output=True, text=True).stdout.strip()
    ollama_lines = [ln for ln in ollama_out.splitlines() if ln.strip()]
    ollama_empty = len(ollama_lines) <= 1

    # Peak RSS (MB)
    peak_rss_mb = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024.0

    # Secret leak scan across v6 code/docs
    env_secrets: list[str] = []
    env_path = Path(".env")
    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                val = line.split("=", 1)[1].strip().strip('"').strip("'")
                if len(val) >= 8:
                    env_secrets.append(val)
    leaks = 0
    for scan_dir in (
        Path("pipeline/v6_titan"),
        Path("scripts/v6_titan"),
        Path("docs/PREREGISTRATION_V6_TITAN.md"),
    ):
        targets = [scan_dir] if scan_dir.is_file() else list(scan_dir.rglob("*.py"))
        for fp in targets:
            txt = fp.read_text(encoding="utf-8", errors="ignore")
            for sec in env_secrets:
                if sec in txt:
                    leaks += 1
    secret_check = "PASS" if leaks == 0 else f"FAIL({leaks})"

    passed = bool(
        frozen_diff_empty
        and db_counts.get("v4_experiment_registry") == 61
        and db_counts.get("v5_experiment_registry") == 42
        and db_counts.get("v6_experiment_registry", 99) <= 24
        and sched_active
        and shadow_active
        and ollama_empty
        and peak_rss_mb < 18432.0
        and leaks == 0
    )
    return {
        "passed": passed,
        "frozen_diff_empty": frozen_diff_empty,
        "db_counts": db_counts,
        "scheduler_active": sched_active,
        "shadow_timer_active": shadow_active,
        "ollama_ps_empty": ollama_empty,
        "peak_rss_mb": round(peak_rss_mb, 1),
        "secret_leak_check": secret_check,
    }


def main() -> None:
    t0 = time.monotonic()
    print("=== Neton v6 TITAN — Wave 3 Single-Shot SEALED_TEST_2025_2026 Certification ===")

    # 1. Verify frozen Wave 2 hashes
    prereg_hashes = _verify_frozen_hashes()
    pre_trials = count_v6_trials()
    print(f"Verified 4 frozen Wave 2 hashes in {PREREG_PATH}. Pre-sealed v6 trials: {pre_trials}")
    commit = current_git_commit()

    # Load Wave 2 DEV+VAL artifacts (zero re-fitting!)
    ec_dv = json.loads((V6_DATA_DIR / "engine_c_dev_val_results.json").read_text(encoding="utf-8"))
    ed_dv = json.loads((V6_DATA_DIR / "engine_d_dev_val_results.json").read_text(encoding="utf-8"))
    eb_dv = json.loads((V6_DATA_DIR / "engine_b_dev_val_results.json").read_text(encoding="utf-8"))

    # 2. Single-shot Engine D (T4, exports sealed ACI parquet)
    print("[1/4] Running single-shot Engine D (T4) on SEALED_TEST_2025_2026...")
    ed_sealed = run_engine_d(split="SEALED_TEST_2025_2026", export_aci_path=ACI_SEALED_PARQUET)
    n_aci_full = _combine_aci_parquets(ACI_DEV_VAL_PARQUET, ACI_SEALED_PARQUET, ACI_FULL_PARQUET)
    print(f"  Combined full causal ACI table: {n_aci_full} rows -> {ACI_FULL_PARQUET}")

    # 3. Single-shot Engine C (T4)
    print("[2/4] Running single-shot Engine C (T4) on SEALED_TEST_2025_2026...")
    ec_sealed = run_engine_c(split="SEALED_TEST_2025_2026", tier="T4")

    # 4. Single-shot Engine B (T2_NONLINEAR_STATE, frozen alpha=1.5, w_ll=0.25 from DEV)
    print("[3/4] Running single-shot Engine B (T2_NONLINEAR_STATE) across 2019-2026...")
    eb_panel = load_panel_data(split="STITCHED_OOF_2010_2026")
    eb_graph = load_leontief_v6()
    eb_shocks = _load_audited_shocks(split="STITCHED_OOF_2010_2026")
    eb_full = run_engine_b(
        eb_panel,
        eb_graph,
        eb_shocks,
        frozen_alpha=float(eb_dv["frozen_alpha_dev"]),
        frozen_w_ll=float(eb_dv["frozen_w_ll_dev"]),
    )

    # 5. Single-shot Engine A (T4, stitched 16-year OOF 2010-2026 + SEALED 2025-2026)
    print("[4/4] Running single-shot Engine A (T4) across stitched 2010-2026...")
    ea_data = load_engine_a_data(
        split="STITCHED_OOF_2010_2026",
        aci_parquet_path=ACI_FULL_PARQUET,
        frozen_alpha=float(eb_dv["frozen_alpha_dev"]),
    )
    n_trials_final = pre_trials + 4  # 15 + 4 = 19 <= 24!
    ea_t4 = run_engine_a_tier(
        ea_data,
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
        n_trials_cum=n_trials_final,
        delist_draws=500,
    )

    dates_a = ea_data.dates
    mask_dev = (dates_a >= DEV_START_DATE.isoformat()) & (dates_a <= DEV_END_DATE.isoformat())
    mask_val = (dates_a >= VAL_START_DATE.isoformat()) & (dates_a <= VAL_END_DATE.isoformat())
    mask_sealed = (dates_a >= SEALED_START_DATE.isoformat()) & (
        dates_a <= SEALED_END_DATE.isoformat()
    )
    mask_full = mask_dev | mask_val | mask_sealed

    bms_raw = build_benchmarks(ea_data)
    r25_a: FloatArray = ea_t4["_returns_25"]
    r50_a: FloatArray = ea_t4["_returns_50"]
    r25_del_a: FloatArray = ea_t4["_returns_25_delayed"]
    w_exec_stk_a: FloatArray = ea_t4["_w_stk"]

    ea_windows: dict[str, dict[str, Any]] = {
        "DEV_2010_2022": _eval_engine_a_window(
            r25_a,
            r50_a,
            r25_del_a,
            w_exec_stk_a,
            dates_a,
            bms_raw,
            mask_dev,
            n_trials_cum=n_trials_final,
        ),
        "VAL_2023_2024": _eval_engine_a_window(
            r25_a,
            r50_a,
            r25_del_a,
            w_exec_stk_a,
            dates_a,
            bms_raw,
            mask_val,
            n_trials_cum=n_trials_final,
        ),
        "SEALED_2025_2026": _eval_engine_a_window(
            r25_a,
            r50_a,
            r25_del_a,
            w_exec_stk_a,
            dates_a,
            bms_raw,
            mask_sealed,
            n_trials_cum=n_trials_final,
        ),
        "STITCHED_2010_2026": _eval_engine_a_window(
            r25_a,
            r50_a,
            r25_del_a,
            w_exec_stk_a,
            dates_a,
            bms_raw,
            mask_full,
            n_trials_cum=n_trials_final,
        ),
    }

    # Benchmarks across SEALED & STITCHED
    bm_summaries: dict[str, dict[str, Any]] = {}
    for bm_name in ("SPY_BH", "B60_40", "EW_RISK_PARITY_NET25", "EW_RISK_PARITY_GROSS"):
        bm_arr = bms_raw[bm_name]
        bm_summaries[bm_name] = {}
        for wl, mk in (
            ("DEV_2010_2022", mask_dev),
            ("VAL_2023_2024", mask_val),
            ("SEALED_2025_2026", mask_sealed),
            ("STITCHED_2010_2026", mask_full),
        ):
            dl = [str(dates_a[int(i)]) for i in np.flatnonzero(mk)]
            bm_summaries[bm_name][wl] = {
                k: (round(v, 5) if isinstance(v, float) else v)
                for k, v in portfolio_summary(
                    bm_arr[mk], dl, n_trials_cum=n_trials_final, benchmark_spy=bms_raw["SPY_BH"][mk]
                ).items()
            }

    def _etf_sleeve_net(w: FloatArray, r: FloatArray, rt_bps: float) -> FloatArray:
        gross = np.sum(w * r, axis=1)
        dw = np.zeros_like(w)
        dw[0] = np.abs(w[0])
        if w.shape[0] > 1:
            dw[1:] = np.abs(w[1:] - w[:-1])
        cost = 0.5 * rt_bps * 1e-4 * np.sum(dw, axis=1)
        return np.asarray(gross - cost, dtype=np.float64)

    def _micro_sleeve_net(
        w_s: FloatArray,
        r_s: FloatArray,
        w_h: FloatArray,
        r_h: FloatArray,
        rt_bps: float,
    ) -> FloatArray:
        gross = np.sum(w_s * r_s, axis=1) + np.sum(w_h * r_h, axis=1)
        dws = np.zeros_like(w_s)
        dws[0] = np.abs(w_s[0])
        dwh = np.zeros_like(w_h)
        dwh[0] = np.abs(w_h[0])
        if w_s.shape[0] > 1:
            dws[1:] = np.abs(w_s[1:] - w_s[:-1])
            dwh[1:] = np.abs(w_h[1:] - w_h[:-1])
        cost = 0.5 * rt_bps * 1e-4 * (np.sum(dws, axis=1) + np.sum(dwh, axis=1))
        return np.asarray(gross - cost, dtype=np.float64)

    ret_hedge = ea_data.ret_etf[:, ea_data.hedge_to_macro_idx]
    sleeve_rets_25: dict[str, FloatArray] = {
        "E1": _etf_sleeve_net(ea_data.w_e1, ea_data.ret_etf, 25.0),
        "E2_T4": _micro_sleeve_net(
            ea_data.w_e2_t4_stk, ea_data.ret_stk, ea_data.w_e2_t4_hedge, ret_hedge, 25.0
        ),
        "E3_T4": _micro_sleeve_net(
            ea_data.w_e3_t4_stk, ea_data.ret_stk, ea_data.w_e3_t4_hedge, ret_hedge, 25.0
        ),
        "E4_T4": _etf_sleeve_net(ea_data.w_e4_t4, ea_data.ret_etf, 25.0),
        "E5": _etf_sleeve_net(ea_data.w_e5_aci, ea_data.ret_etf, 25.0),
    }
    sleeve_rets_50: dict[str, FloatArray] = {
        "E1": _etf_sleeve_net(ea_data.w_e1, ea_data.ret_etf, 50.0),
        "E2_T4": _micro_sleeve_net(
            ea_data.w_e2_t4_stk, ea_data.ret_stk, ea_data.w_e2_t4_hedge, ret_hedge, 50.0
        ),
        "E3_T4": _micro_sleeve_net(
            ea_data.w_e3_t4_stk, ea_data.ret_stk, ea_data.w_e3_t4_hedge, ret_hedge, 50.0
        ),
        "E4_T4": _etf_sleeve_net(ea_data.w_e4_t4, ea_data.ret_etf, 50.0),
        "E5": _etf_sleeve_net(ea_data.w_e5_aci, ea_data.ret_etf, 50.0),
    }

    # Per-sleeve standalone summary + 5x5 correlation matrix
    sleeve_names_t4 = ("E1", "E2_T4", "E3_T4", "E4_T4", "E5")
    corr_stitched = compute_5x5_corr(sleeve_rets_25, mask_full)
    corr_sealed = compute_5x5_corr(sleeve_rets_25, mask_sealed)
    mean_corr_stitched = _mean_offdiag_corr(corr_stitched)
    mean_corr_sealed = _mean_offdiag_corr(corr_sealed)

    per_sleeve_stitched: dict[str, dict[str, float]] = {}
    for nm in sleeve_names_t4:
        r_s = sleeve_rets_25[nm][mask_full]
        r_s50 = sleeve_rets_50[nm][mask_full]
        capm = capm_alpha_beta(r_s, bms_raw["SPY_BH"][mask_full])
        per_sleeve_stitched[nm] = {
            "cagr_25": round(annualized_cagr(r_s), 5),
            "vol_25": round(annualized_vol(r_s), 5),
            "sharpe_25": round(annualized_sharpe(r_s), 5),
            "sharpe_50": round(annualized_sharpe(r_s50), 5),
            "sortino_25": round(annualized_sortino(r_s), 5),
            "calmar_25": round(calmar_ratio(r_s), 5),
            "max_dd_25": round(max_drawdown(r_s), 5),
            "beta_spy": round(capm["beta"], 5),
        }

    # Per-year Sharpe breakdown (2010..2026)
    per_year_sharpe: dict[str, dict[str, float]] = {}
    years = sorted({str(d)[:4] for d in dates_a[mask_full]})
    for yr in years:
        ym = np.array([str(d)[:4] == yr for d in dates_a], dtype=bool)
        if int(np.sum(ym)) >= 20:
            per_year_sharpe[yr] = {
                "T4_25bps": round(annualized_sharpe(r25_a[ym]), 3),
                "T4_50bps": round(annualized_sharpe(r50_a[ym]), 3),
                "SPY": round(annualized_sharpe(bms_raw["SPY_BH"][ym]), 3),
                "E1_25bps": round(annualized_sharpe(sleeve_rets_25["E1"][ym]), 3),
                "E4_T4_25bps": round(annualized_sharpe(sleeve_rets_25["E4_T4"][ym]), 3),
            }

    # Engine B verdicts
    eb_t2 = eb_full["tiers"]["T2_NONLINEAR_STATE"]
    eb_m = eb_t2.get("metrics", {})
    eb_full_all = eb_m.get("FULL_2019_2026", {}).get("all_core_tk", {}).get("5d", {})
    eb_sealed_all = eb_m.get("SEALED_2025_2026", {}).get("all_core_tk", {}).get("5d", {})
    eb_pass = _check_engine_b_pass(eb_full_all, eb_sealed_all)

    # Engine C verdicts
    ec_dev_t4 = ec_dv["pw_dev_metrics"]["T4"]
    ec_val_t4 = ec_dv["pw_val_metrics"]["T4"]
    ec_sealed_t4 = ec_sealed["sealed_metrics"]["T4"]
    ec_pass = _check_engine_c_pass(ec_dev_t4, ec_val_t4, ec_sealed_t4)

    # Engine D verdicts
    ed_dev_t4 = ed_dv["dev_metrics"]["T4"]
    ed_val_t4 = ed_dv["val_metrics"]["T4"]
    ed_sealed_t4 = ed_sealed["sealed_metrics"]["T4"]
    ed_pass = _check_engine_d_pass(ed_dev_t4, ed_val_t4, ed_sealed_t4)

    # Engine A verdict
    ea_pass = _check_engine_a_pass(
        ea_windows["STITCHED_2010_2026"], ea_windows["SEALED_2025_2026"], mean_corr_stitched
    )

    # Log 4 sealed trials immutably to v6_experiment_registry (16..19 <= 24)
    sealed_records = [
        V6TrialRecord(
            experiment_key="v6_engine_a_t4_sealed_2025_2026",
            engine="ENGINE_A_PORTFOLIO",
            tier="T4",
            hypothesis_hash=prereg_hashes["ENGINE_A_PORTFOLIO"][1],
            git_commit=commit,
            split="SEALED_TEST_2025_2026",
            n_obs=int(ea_windows["SEALED_2025_2026"]["n_obs"]),
            n_eff=float(ea_windows["SEALED_2025_2026"]["net_25bps"]["n_eff"]),
            n_trials_cum=next_v6_trial_number(),
            metrics_json={
                "sealed": ea_windows["SEALED_2025_2026"],
                "stitched": ea_windows["STITCHED_2010_2026"],
            },
            passed_9_of_10=ea_pass,
            status="PASS_>9_OF_10" if ea_pass else "HARD_GATE_BLOCKED",
        ),
    ]
    append_v6_trial(sealed_records[0])

    append_v6_trial(
        V6TrialRecord(
            experiment_key="v6_engine_b_t2_sealed_2025_2026",
            engine="ENGINE_B_LEONTIEF",
            tier="T2_NONLINEAR_STATE",
            hypothesis_hash=prereg_hashes["ENGINE_B_LEONTIEF"][1],
            git_commit=commit,
            split="SEALED_TEST_2025_2026",
            n_obs=int(eb_sealed_all.get("n_shocks", 0)),
            n_eff=float(eb_sealed_all.get("n_shocks", 0)),
            n_trials_cum=next_v6_trial_number(),
            metrics_json={
                "sealed": eb_m.get("SEALED_2025_2026", {}),
                "full_2019_2026": eb_m.get("FULL_2019_2026", {}),
            },
            passed_9_of_10=eb_pass,
            status="PASS_>9_OF_10" if eb_pass else "HARD_GATE_BLOCKED",
        )
    )

    append_v6_trial(
        V6TrialRecord(
            experiment_key="v6_engine_c_t4_sealed_2025_2026",
            engine="ENGINE_C_PORTWATCH_KF",
            tier="T4",
            hypothesis_hash=prereg_hashes["ENGINE_C_PORTWATCH_KF"][1],
            git_commit=commit,
            split="SEALED_TEST_2025_2026",
            n_obs=int(ec_sealed_t4.get("n_obs", 0)),
            n_eff=float(ec_sealed_t4.get("n_days", 0.0)),
            n_trials_cum=next_v6_trial_number(),
            metrics_json={"sealed": ec_sealed_t4},
            passed_9_of_10=ec_pass,
            status="PASS_>9_OF_10" if ec_pass else "HARD_GATE_BLOCKED",
        )
    )

    append_v6_trial(
        V6TrialRecord(
            experiment_key="v6_engine_d_t4_sealed_2025_2026",
            engine="ENGINE_D_ROUGH_HAR_ACI",
            tier="T4",
            hypothesis_hash=prereg_hashes["ENGINE_D_ROUGH_HAR_ACI"][1],
            git_commit=commit,
            split="SEALED_TEST_2025_2026",
            n_obs=int(ed_sealed_t4.get("n_obs", 0)),
            n_eff=float(ed_sealed_t4.get("n_eff", 0.0)),
            n_trials_cum=next_v6_trial_number(),
            metrics_json={"sealed": ed_sealed_t4},
            passed_9_of_10=ed_pass,
            status="PASS_>9_OF_10" if ed_pass else "HARD_GATE_BLOCKED",
        )
    )

    final_v6_trials = count_v6_trials()

    # =====================================================================
    # 9-GATE ADVERSARIAL STRESS GAUNTLET
    # =====================================================================
    print("Running 9-Gate Adversarial Stress Gauntlet...")
    g1 = _run_gate1_causality_mutation()

    g2_pass = bool(
        ea_windows["STITCHED_2010_2026"]["net_50bps"]["sharpe"] >= 1.15
        and ea_windows["SEALED_2025_2026"]["net_50bps"]["sharpe"] >= 0.95
    )
    g2 = {
        "passed": g2_pass,
        "stitched_sr_50bps": ea_windows["STITCHED_2010_2026"]["net_50bps"]["sharpe"],
        "sealed_sr_50bps": ea_windows["SEALED_2025_2026"]["net_50bps"]["sharpe"],
        "target_stitched": 1.15,
        "target_sealed": 0.95,
    }

    g3_pass = bool(
        ea_windows["STITCHED_2010_2026"]["delay_1d_retention"] >= 0.75
        and ea_windows["SEALED_2025_2026"]["delay_1d_retention"] >= 0.75
    )
    g3 = {
        "passed": g3_pass,
        "stitched_delay_1d_retention": ea_windows["STITCHED_2010_2026"]["delay_1d_retention"],
        "sealed_delay_1d_retention": ea_windows["SEALED_2025_2026"]["delay_1d_retention"],
        "target": 0.75,
    }

    g4_pass = bool(
        ea_windows["STITCHED_2010_2026"]["drop_top3m_retention"] >= 0.70
        and ea_windows["SEALED_2025_2026"]["drop_top3m_retention"] >= 0.70
    )
    g4 = {
        "passed": g4_pass,
        "stitched_drop3m_retention": ea_windows["STITCHED_2010_2026"]["drop_top3m_retention"],
        "sealed_drop3m_retention": ea_windows["SEALED_2025_2026"]["drop_top3m_retention"],
        "target": 0.70,
    }

    g5_p05_stitched = float(ea_windows["STITCHED_2010_2026"]["delisting_mc_500_net25"]["p05_sr"])
    g5_p05_sealed = float(ea_windows["SEALED_2025_2026"]["delisting_mc_500_net25"]["p05_sr"])
    g5 = {
        "passed": bool(g5_p05_stitched >= 1.10),
        "stitched_p05_sr": g5_p05_stitched,
        "sealed_p05_sr": g5_p05_sealed,
        "avg_delistings_stitched": ea_windows["STITCHED_2010_2026"]["delisting_mc_500_net25"][
            "avg_delistings_per_draw"
        ],
        "target_p05": 1.10,
    }

    ir_stitched = float(ea_windows["STITCHED_2010_2026"]["net_25bps"].get("ir_vs_ewrp", 0.0))
    beta_stitched = abs(float(ea_windows["STITCHED_2010_2026"]["net_25bps"].get("capm_beta", 1.0)))
    g6 = {
        "passed": bool(
            mean_corr_stitched <= 0.25 and beta_stitched <= 0.15 and ir_stitched >= 0.50
        ),
        "mean_pairwise_corr_stitched": round(mean_corr_stitched, 4),
        "mean_pairwise_corr_sealed": round(mean_corr_sealed, 4),
        "abs_beta_spy_stitched": round(beta_stitched, 4),
        "abs_beta_spy_sealed": round(
            abs(float(ea_windows["SEALED_2025_2026"]["net_25bps"].get("capm_beta", 0.0))), 4
        ),
        "ir_vs_ewrp_stitched": round(ir_stitched, 4),
    }

    # Gate 7: +-20% parameter perturbation (Engine A risk_aversion & kappa; Leontief alpha spectral)
    p_base_sr = float(ea_windows["STITCHED_2010_2026"]["net_25bps"]["sharpe"])
    ea_ra_lo = run_engine_a_tier(
        ea_data,
        "T4",
        kappa_one_way=ONE_WAY_COST_25 * 0.8,
        risk_aversion=4.0,
        eta_cvar=0.008,
        use_aci_throttle=True,
        use_dd_governor=True,
        target_port_vol=0.08,
        max_gross_target=2.5,
        max_vt_scale=1.8,
        spy_as_beta_hedge=True,
        spy_hedge_cap=0.60,
        rebal_k=5,
        n_trials_cum=n_trials_final,
        delist_draws=10,
    )
    ea_ra_hi = run_engine_a_tier(
        ea_data,
        "T4",
        kappa_one_way=ONE_WAY_COST_25 * 1.2,
        risk_aversion=6.0,
        eta_cvar=0.012,
        use_aci_throttle=True,
        use_dd_governor=True,
        target_port_vol=0.08,
        max_gross_target=2.5,
        max_vt_scale=1.8,
        spy_as_beta_hedge=True,
        spy_hedge_cap=0.60,
        rebal_k=5,
        n_trials_cum=n_trials_final,
        delist_draws=10,
    )
    sr_lo = annualized_sharpe(ea_ra_lo["_returns_25"][mask_full])
    sr_hi = annualized_sharpe(ea_ra_hi["_returns_25"][mask_full])
    max_deg = (
        max(0.0, (p_base_sr - min(sr_lo, sr_hi)) / abs(p_base_sr)) if abs(p_base_sr) > 1e-6 else 1.0
    )
    _, _, rho_alpha_hi = compute_effective_matrix(eb_graph, z_tightness=10.0, alpha=1.8, gamma=0.65)
    g7 = {
        "passed": bool(max_deg <= 0.25 and rho_alpha_hi <= 0.90 + 1e-9),
        "ea_base_sr25": round(p_base_sr, 4),
        "ea_minus20_sr25": round(sr_lo, 4),
        "ea_plus20_sr25": round(sr_hi, 4),
        "max_relative_degradation": round(max_deg, 4),
        "leontief_alpha_plus20_rho_eff": round(rho_alpha_hi, 5),
    }

    # Gate 8: Clustered Inference & Exact Cumulative DSR
    dsr_16 = float(ea_windows["STITCHED_2010_2026"]["net_25bps"]["dsr"])
    g8 = {
        "passed": bool(
            dsr_16 >= 0.95
            and float(ec_sealed_t4.get("dm_sq_lag14_p", 1.0)) < 0.01
            and float(ed_sealed_t4.get("dm_qlike_lag14_p", 1.0)) < 0.01
            and float(eb_full_all.get("p_ttest_one_sided", 1.0)) < 0.01
        ),
        "ea_stitched_dsr_cum": round(dsr_16, 4),
        "ea_stitched_n_trials": final_v6_trials,
        "ea_stitched_sortino": ea_windows["STITCHED_2010_2026"]["net_25bps"]["sortino"],
        "ec_sealed_dm14_p": ec_sealed_t4.get("dm_sq_lag14_p"),
        "ec_sealed_dm21_p": ec_sealed_t4.get("dm_sq_lag21_p"),
        "ed_sealed_dm14_p": ed_sealed_t4.get("dm_qlike_lag14_p"),
        "ed_sealed_dm21_p": ed_sealed_t4.get("dm_qlike_lag21_p"),
        "eb_full_p_ttest_5d": eb_full_all.get("p_ttest_one_sided"),
    }

    g9 = _check_frozen_repo_and_daemons()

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

    elapsed_s = time.monotonic() - t0
    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "elapsed_seconds": round(elapsed_s, 2),
        "git_commit": commit,
        "frozen_hashes": {k: {"tier": v[0], "hash": v[1]} for k, v in prereg_hashes.items()},
        "cumulative_v6_trials": final_v6_trials,
        "verdicts": {
            "ENGINE_A_PORTFOLIO": "PASS_>9_OF_10" if ea_pass else "HARD_GATE_BLOCKED",
            "ENGINE_B_LEONTIEF": "PASS_>9_OF_10" if eb_pass else "HARD_GATE_BLOCKED",
            "ENGINE_C_PORTWATCH_KF": "PASS_>9_OF_10" if ec_pass else "HARD_GATE_BLOCKED",
            "ENGINE_D_ROUGH_HAR_ACI": "PASS_>9_OF_10" if ed_pass else "HARD_GATE_BLOCKED",
        },
        "engine_a": {
            "tier": "T4",
            "windows": ea_windows,
            "benchmarks": bm_summaries,
            "per_sleeve_stitched_2010_2026": per_sleeve_stitched,
            "corr_5x5_stitched": corr_stitched,
            "corr_5x5_sealed": corr_sealed,
            "mean_pairwise_corr_stitched": round(mean_corr_stitched, 4),
            "mean_pairwise_corr_sealed": round(mean_corr_sealed, 4),
            "per_year_sharpe": per_year_sharpe,
            "qp_audit_stitched": ea_t4["scorecards"].get("FULL", {}).get("qp_audit", {}),
        },
        "engine_b": {
            "tier": "T2_NONLINEAR_STATE",
            "frozen_alpha": float(eb_dv["frozen_alpha_dev"]),
            "frozen_w_ll": float(eb_dv["frozen_w_ll_dev"]),
            "w0_sha256": eb_full["w0_sha256"],
            "results": eb_t2,
        },
        "engine_c": {
            "tier": "T4",
            "pw_dev": ec_dev_t4,
            "pw_val": ec_val_t4,
            "pw_sealed_2025_2026": ec_sealed_t4,
            "n_chokepoints": ec_sealed.get("n_chokepoints"),
            "n_ports": ec_sealed.get("n_ports"),
        },
        "engine_d": {
            "tier": "T4",
            "dev": ed_dev_t4,
            "val": ed_val_t4,
            "sealed_2025_2026": ed_sealed_t4,
            "aci_full_rows": n_aci_full,
        },
        "gauntlet": gauntlet,
    }

    REPORT_JSON_PATH.write_text(json.dumps(report, indent=2, default=str) + "\n", encoding="utf-8")

    # Build concise Markdown certification report
    m16_25 = ea_windows["STITCHED_2010_2026"]["net_25bps"]
    m16_50 = ea_windows["STITCHED_2010_2026"]["net_50bps"]
    ms_25 = ea_windows["SEALED_2025_2026"]["net_25bps"]
    ms_50 = ea_windows["SEALED_2025_2026"]["net_50bps"]

    def _fmt_ea(label: str, m25: dict[str, Any], m50: dict[str, Any]) -> str:
        return (
            f"- **{label}:** `SR@25={m25['sharpe']:+.3f}`, `SR@50={m50['sharpe']:+.3f}`, "
            f"`Sortino={m25['sortino']:+.3f}`, `Calmar={m25['calmar']:+.3f}`, "
            f"`MDD={m25['max_dd'] * 100:.2f}%`, `Beta={m25['capm_beta']:+.3f}`, "
            f"`Alpha={m25['capm_alpha_ann'] * 100:+.2f}% (t={m25['capm_alpha_tstat']:+.2f})`, "
            f"`PSR={m25['psr']:.4f}`, `DSR({final_v6_trials})={m25['dsr']:.4f}`"
        )

    def _fmt_ec(label: str, m: dict[str, Any]) -> str:
        return (
            f"- **{label}:** `dRMSE={m['delta_rmse_pct']:+.2f}%`, "
            f"`dMAE={m['delta_mae_pct']:+.2f}%`, `DM14 p={m['dm_sq_lag14_p']:.2e}`, "
            f"`Imp={m['pct_entities_improved_rmse']:.1f}%`"
        )

    def _fmt_ed(label: str, m: dict[str, Any]) -> str:
        return (
            f"- **{label}:** `R2={m['r2_oos']:.4f}`, `dR2={m['delta_r2_oos']:+.4f}`, "
            f"`DM14 p={m['dm_qlike_lag14_p']:.2e}`, `AUC={m['jump_roc_auc']:.4f}`, "
            f"`ACI={m['aci_coverage']:.3f}/{m['aci_median_width_ratio']:.3f}x`"
        )

    def _fmt_v(eng: str, tier: str) -> str:
        h = prereg_hashes[eng][1]
        v = report["verdicts"][eng]
        return f"| `{eng}` | `{tier}` | `{h}` | **`{v}`** |"

    md_lines = [
        "# Neton v6 -- TITAN Certification Report (Single-Shot `SEALED_TEST_2025_2026`)",
        "",
        f"- **Generated (UTC):** `{report['generated_at_utc']}`",
        f"- **Git Commit:** `{commit}` (Frozen Base: `v4.4-freeze-2027` / `2d5ba84`)",
        f"- **Cumulative `v6_experiment_registry` Trials:** `{final_v6_trials}` / `24`",
        f"- **Peak RSS (MB):** `{g9['peak_rss_mb']}` (< `18,432` MB cap)",
        f"- **Elapsed (s):** `{elapsed_s:.1f}`",
        "",
        "## Engine Certification Verdicts",
        "",
        "| Engine | Frozen Tier | Hash | Final Status |",
        "| :--- | :--- | :--- | :--- |",
        _fmt_v("ENGINE_A_PORTFOLIO", "T4"),
        _fmt_v("ENGINE_B_LEONTIEF", "T2_NONLINEAR_STATE"),
        _fmt_v("ENGINE_C_PORTWATCH_KF", "T4"),
        _fmt_v("ENGINE_D_ROUGH_HAR_ACI", "T4"),
        "",
        "## Engine A -- Key Metrics (`T4`)",
        _fmt_ea("Stitched 16-yr (2010-2026)", m16_25, m16_50),
        _fmt_ea("SEALED (2025-2026)", ms_25, ms_50),
        "",
        "## Engine C -- PortWatch IMM Kalman (`T4`, True Tuesday `T_k`)",
        _fmt_ec("PW_DEV (2019-2023)", ec_dev_t4),
        _fmt_ec("PW_VAL (2024)", ec_val_t4),
        _fmt_ec("PW_SEALED (2025-2026)", ec_sealed_t4),
        "",
        "## Engine D -- Per-Symbol Huber-RLS Rough-HAR + ACI (`T4`)",
        _fmt_ed("DEV (2010-2022)", ed_dev_t4),
        _fmt_ed("VAL (2023-2024)", ed_val_t4),
        _fmt_ed("SEALED (2025-2026)", ed_sealed_t4),
        "",
        "## 9-Gate Adversarial Stress Gauntlet",
        "",
        "| Gate | Passed |",
        "| :--- | :---: |",
        *[f"| `{k}` | `{v['passed']}` |" for k, v in gauntlet.items()],
        "",
    ]
    REPORT_MD_PATH.write_text("\n".join(md_lines), encoding="utf-8")

    print("\n" + "\n".join(md_lines))
    print(f"Saved -> {REPORT_JSON_PATH} and {REPORT_MD_PATH}")


if __name__ == "__main__":
    main()
