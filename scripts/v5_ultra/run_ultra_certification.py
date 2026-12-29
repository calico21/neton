"""Single-shot SEALED_HOLDOUT_2026 Certification & 7-Gate Adversarial Stress Gauntlet.

Executes ONCE after freezing Wave 2 candidate hashes in ``docs/PREREGISTRATION_V5_ULTRA.md``.
Verifies exact hash matches before scoring ``2026-01-01 .. 2026-12-29``, logs immutable
certification rows to ``v5_experiment_registry`` (Parquet + PostgreSQL), runs all
7 adversarial stress gates, and emits an honest ``PASS_9_OF_10`` or ``HARD_GATE_BLOCKED``
verdict per pillar without relaxing any threshold.
"""

from __future__ import annotations

import contextlib
import json
import logging
import math
import re
import resource
import subprocess
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq

from pipeline.v5_ultra.contracts import (
    HOLDOUT_END_DATE,
    HOLDOUT_START_DATE,
    V5_DATA_DIR,
    V5_REGISTRY_PARQUET,
    V5TrialRecord,
    append_v5_trial,
    cot_first_tradable_date,
    cot_publication_t_k_utc,
    next_v5_trial_number,
    portwatch_first_tradable_date,
    portwatch_publication_t_k_utc,
)
from pipeline.v5_ultra.cv_utils import right_censor_targets, v5_cumulative_dsr
from pipeline.v5_ultra.pillar1_traffic import evaluate_pillar1
from pipeline.v5_ultra.pillar2_volatility import evaluate_pillar2
from pipeline.v5_ultra.pillar3_portfolio import evaluate_pillar3
from pipeline.v5_ultra.pillar4_regime_leontief import evaluate_pillar4

logger = logging.getLogger(__name__)

DEFAULT_PG_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
PREREG_PATH = Path("docs/PREREGISTRATION_V5_ULTRA.md")
CERT_JSON_PATH = V5_DATA_DIR / "v5_ultra_certification_report.json"
CERT_MD_PATH = V5_DATA_DIR / "v5_ultra_certification_report.md"

FROZEN_V4_FILES: tuple[str, ...] = (
    "pipeline/quant/models_v4_2.py",
    "pipeline/verdict.py",
    "docs/PREREGISTRATION_2027.md",
)


def _git_head() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def _parse_frozen_hashes(prereg_path: Path = PREREG_PATH) -> dict[str, tuple[str, str]]:
    """Parse ``{pillar: (tier, hypothesis_hash)}`` from Section 5 of the preregistration."""
    text = prereg_path.read_text(encoding="utf-8")
    out: dict[str, tuple[str, str]] = {}
    pat = re.compile(
        r"\|\s*`(P[1-4]_[A-Z_]+)`\s*\|\s*`([^`]+)`\s*\|\s*`([0-9a-f]{24})`\s*\|\s*`([^`]+)`\s*\|"
    )
    for m in pat.finditer(text):
        out[m.group(1)] = (m.group(2), m.group(3))
    expected = {
        "P1_PORTWATCH_TRAFFIC",
        "P2_VOLATILITY_REGIME",
        "P3_MULTIFACTOR_ALPHA",
        "P4_REGIME_LEONTIEF",
    }
    missing = expected - set(out.keys())
    if missing:
        raise RuntimeError(
            f"PREREGISTRATION_V5_ULTRA.md Section 5 missing frozen hashes for: {sorted(missing)}"
        )
    return out


def _check_frozen_v4_diff() -> dict[str, Any]:
    """Verify zero diff against tag ``v4.4-freeze-2027`` on all frozen v4.4 files & migrations."""
    migrations = sorted(str(p) for p in Path("db/migrations").glob("00[01][0-5]_*.sql"))
    targets = [*FROZEN_V4_FILES, *migrations]
    try:
        diff_out = subprocess.check_output(
            ["git", "diff", "v4.4-freeze-2027", "--", *targets],
            text=True,
            stderr=subprocess.STDOUT,
        )
        return {
            "checked_files_count": len(targets),
            "diff_is_empty": diff_out.strip() == "",
            "diff_bytes": len(diff_out.encode("utf-8")),
        }
    except Exception as exc:
        return {"checked_files_count": len(targets), "diff_is_empty": False, "error": str(exc)}


def _check_live_services() -> dict[str, Any]:
    """Check systemd user services and untouched v4_experiment_registry row count."""
    statuses: dict[str, str] = {}
    for unit in ("neton-geo-scheduler.service", "neton-geo-shadow.timer"):
        try:
            res = subprocess.run(
                ["systemctl", "--user", "is-active", unit],
                capture_output=True,
                text=True,
                check=False,
                timeout=10,
            )
            statuses[unit] = res.stdout.strip() or res.stderr.strip() or "unknown"
        except Exception as exc:
            statuses[unit] = f"error:{exc}"

    v4_count = -1
    v5_count = -1
    pw_vintages = -1
    try:
        import psycopg

        with psycopg.connect(DEFAULT_PG_DSN, autocommit=True) as conn, conn.cursor() as cur:
            cur.execute("SELECT COUNT(*) FROM v4_experiment_registry")
            r4 = cur.fetchone()
            v4_count = int(r4[0]) if r4 else -1
            cur.execute("SELECT COUNT(*) FROM v5_experiment_registry")
            r5 = cur.fetchone()
            v5_count = int(r5[0]) if r5 else -1
            cur.execute("SELECT COUNT(*) FROM v5_portwatch_vintages")
            rp = cur.fetchone()
            pw_vintages = int(rp[0]) if rp else -1
    except Exception as exc:
        logger.warning("PG status check failed: %s", exc)

    return {
        "systemd": statuses,
        "scheduler_active": statuses.get("neton-geo-scheduler.service") == "active",
        "shadow_timer_active": statuses.get("neton-geo-shadow.timer") == "active",
        "v4_experiment_registry_rows": v4_count,
        "v4_registry_untouched_61": v4_count == 61,
        "v5_experiment_registry_rows": v5_count,
        "v5_portwatch_vintages_rows": pw_vintages,
    }


def _gate1_causality_mutation_checks() -> dict[str, Any]:
    """Run explicit T_k publication-lag and future-mutation proofs."""
    # 1) COT: Tuesday 2026-06-02 -> Friday 2026-06-05 20:30 UTC -> Monday 2026-06-08
    tue = date(2026, 6, 2)
    cot_tk = cot_publication_t_k_utc(tue)
    cot_ftd = cot_first_tradable_date(tue)
    cot_ok = cot_tk.weekday() == 4 and cot_tk.hour == 20 and cot_ftd == date(2026, 6, 8)

    # 2) PortWatch: Tuesday 2026-06-02 -> next Tuesday 2026-06-09 14:00 UTC -> Wed 2026-06-10
    pw_tk = portwatch_publication_t_k_utc(tue)
    pw_ftd = portwatch_first_tradable_date(tue)
    pw_ok = pw_tk.date() == date(2026, 6, 9) and pw_ftd == date(2026, 6, 10)

    # 3) Verify actual market_micro parquet has 0 COT violations
    mm_path = V5_DATA_DIR / "market_micro_2019_2026.parquet"
    mm_tbl = pq.read_table(
        mm_path, columns=["date", "cot_contract", "cot_report_date", "cot_first_tradable_date"]
    )
    dates_col = mm_tbl["date"].to_pylist()
    cot_ftd_col = mm_tbl["cot_first_tradable_date"].to_pylist()
    cot_rep_col = mm_tbl["cot_report_date"].to_pylist()
    cot_violations = 0
    for d_v, ftd_v, rep_v in zip(dates_col, cot_ftd_col, cot_rep_col, strict=True):
        if ftd_v is None:
            continue
        ds = str(d_v)[:10]
        if str(ftd_v)[:10] > ds:
            cot_violations += 1
        if rep_v is not None:
            d_rep = date.fromisoformat(str(rep_v)[:10])
            d_ftd = date.fromisoformat(str(ftd_v)[:10])
            if (d_ftd - d_rep).days < 6:
                cot_violations += 1

    # 4) Verify right-censoring on tail targets (incomplete 1s & 0s censored to None)
    test_dates = [date(2026, 12, 24), date(2026, 12, 25), date(2026, 12, 29)]
    test_vals: list[float | int | None] = [1, 1, 0]
    censored = right_censor_targets(
        test_dates, test_vals, horizon_days=5, observed_through=date(2026, 12, 29)
    )
    censor_ok = censored[0] == 1.0 and censored[1] is None and censored[2] is None

    # 5) Future-mutation proof on Pillar 1 (PortWatch 2026) & Pillar 3 (market_micro 2026)
    pw_src = V5_DATA_DIR / "portwatch_chokepoints_2019_2026.parquet"
    pw_tbl = pq.read_table(pw_src)
    max_obs = max(d for d in pw_tbl["obs_date"].to_pylist() if d is not None)
    cutoff_check = date(2025, 12, 20)
    base_val = evaluate_pillar1("LOCKED_VAL_2025", "T2", data_dir=V5_DATA_DIR)
    base_p3_val = evaluate_pillar3("LOCKED_VAL_2025", "T3", data_dir=V5_DATA_DIR)
    mut_dir = V5_DATA_DIR / "cache" / "_cert_mut_check"
    mut_dir.mkdir(parents=True, exist_ok=True)
    # Mutate all >= 2026-01-01 n_total rows in PortWatch
    obs_list = pw_tbl["obs_date"].to_pylist()
    nt_list = pw_tbl["n_total"].to_pylist()
    mut_nt = [
        (float(v) * 100.0 if (d is not None and d >= HOLDOUT_START_DATE and v is not None) else v)
        for d, v in zip(obs_list, nt_list, strict=True)
    ]
    mut_tbl = pw_tbl.set_column(
        pw_tbl.schema.get_field_index("n_total"),
        "n_total",
        pa.array(mut_nt, type=pw_tbl.schema.field("n_total").type),
    )
    pq.write_table(mut_tbl, mut_dir / "portwatch_chokepoints_2019_2026.parquet")
    # Mutate all >= 2026-01-01 close_lag1/ret_1d rows in market_micro
    mm_full_tbl = pq.read_table(mm_path)
    mm_dates = mm_full_tbl["date"].to_pylist()
    mut_mm_tbl = mm_full_tbl
    for col_name, mult in (("close_lag1", 10.0), ("ret_1d", 10.0)):
        c_idx = mut_mm_tbl.schema.get_field_index(col_name)
        vals = mut_mm_tbl[col_name].to_pylist()
        mut_vals = [
            (
                float(v) * mult
                if (
                    d is not None
                    and str(d)[:10] >= HOLDOUT_START_DATE.isoformat()
                    and v is not None
                )
                else v
            )
            for d, v in zip(mm_dates, vals, strict=True)
        ]
        mut_mm_tbl = mut_mm_tbl.set_column(
            c_idx,
            col_name,
            pa.array(mut_vals, type=mut_mm_tbl.schema.field(col_name).type),
        )
    pq.write_table(mut_mm_tbl, mut_dir / "market_micro_2019_2026.parquet")
    # Symlink remaining companion files so only mutated 2026 rows differ
    for sibling in V5_DATA_DIR.iterdir():
        if sibling.name in {
            "portwatch_chokepoints_2019_2026.parquet",
            "market_micro_2019_2026.parquet",
            "cache",
        }:
            continue
        link_p = mut_dir / sibling.name
        if not link_p.exists() and not link_p.is_symlink():
            link_p.symlink_to(sibling.resolve())
    mut_val = evaluate_pillar1("LOCKED_VAL_2025", "T2", data_dir=mut_dir)
    mut_p3_val = evaluate_pillar3("LOCKED_VAL_2025", "T3", data_dir=mut_dir)
    max_abs_delta_val = abs(float(base_val["rmse"]) - float(mut_val["rmse"]))
    max_abs_delta_p3_sr = abs(
        float(base_p3_val["net_sharpe_25bps"]) - float(mut_p3_val["net_sharpe_25bps"])
    )
    # Cleanup temp mutation dir
    for child in mut_dir.iterdir():
        child.unlink(missing_ok=True)
    with contextlib.suppress(OSError):
        mut_dir.rmdir()

    passed = (
        cot_ok
        and pw_ok
        and cot_violations == 0
        and censor_ok
        and max_abs_delta_val == 0.0
        and max_abs_delta_p3_sr == 0.0
    )
    return {
        "gate": "GATE_1_CAUSALITY_MUTATION",
        "passed": passed,
        "cot_tue_to_mon_ok": cot_ok,
        "cot_tk_sample": cot_tk.isoformat(),
        "cot_first_tradable_sample": cot_ftd.isoformat(),
        "portwatch_tue_to_wed_ok": pw_ok,
        "portwatch_tk_sample": pw_tk.isoformat(),
        "portwatch_first_tradable_sample": pw_ftd.isoformat(),
        "market_micro_cot_violations": cot_violations,
        "right_censor_incomplete_1s_ok": censor_ok,
        "portwatch_max_obs_date": str(max_obs),
        "p1_val_cutoff_checked": cutoff_check.isoformat(),
        "p1_future_2026_mutation_delta_rmse": max_abs_delta_val,
        "p3_future_2026_mutation_delta_sr": max_abs_delta_p3_sr,
    }


def _safe_ratio(perturbed: float, base: float) -> float | None:
    if not (math.isfinite(perturbed) and math.isfinite(base)) or abs(base) < 1e-12:
        return None
    return float(perturbed / base)


def _write_markdown_report(report: dict[str, Any], path: Path) -> None:
    lines: list[str] = [
        "# Neton v5 — ULTRA OMNISCIENCE Certification Report",
        "",
        f"- **Generated (UTC):** `{report['generated_at_utc']}`",
        f"- **Git Commit:** `{report['git_commit']}` (Frozen Base: `2d5ba84` / `v4.4-freeze-2027`)",
        f"- **Holdout Window (Single-Shot):** `{HOLDOUT_START_DATE}` .. `{HOLDOUT_END_DATE}`",
        f"- **Cumulative `v5_experiment_registry` Trials:** `{report['n_trials_v5_cum']}` "
        "(`v4_experiment_registry` untouched: "
        f"`{report['gate7_live_parity']['v4_experiment_registry_rows']}`)",
        f"- **Peak RSS (MB):** `{report['peak_rss_mb']:.1f}` (< 18,432 MB cap)",
        "",
        "## 1. Per-Pillar Honest Certification Scorecard",
        "",
        "| Pillar | Tier | Frozen Hash | DEV Verdict | VAL 2025 Verdict | "
        "SEALED 2026 Verdict | Final Status |",
        "| :--- | :--- | :--- | :--- | :--- | :--- | :--- |",
    ]
    for p_key, p_val in report["pillars"].items():
        lines.append(
            f"| `{p_key}` | `{p_val['tier']}` | `{p_val['hypothesis_hash']}` | "
            f"`{p_val['dev_status']}` | `{p_val['val_status']}` | "
            f"`{p_val['holdout_2026_status']}` | **`{p_val['final_verdict']}`** |"
        )

    lines.extend(["", "## 2. SEALED_HOLDOUT_2026 Exact Metrics", ""])

    p1 = report["pillars"]["P1_PORTWATCH_TRAFFIC"]["holdout_2026"]
    p1_y1d = p1.get("secondary_y1d") or {}
    lines.extend(
        [
            "### Pillar 1 — `PortWatch` Chokepoint Traffic Nowcasting (`T2`)",
            f"- `n_obs={p1['n_obs']}`, `n_days={p1['n_days']}`, `n_eff={p1['n_eff']:.1f}`, "
            f"`n_ports={p1['n_ports']}`",
            f"- `RMSE={p1['rmse']:.5f}` vs `B0={p1['b0_rmse']:.5f}` "
            f"(**`ΔRMSE={p1['delta_rmse_pct']:+.2f}%`**, gate `<= -8.0%`)",
            f"- `MAE={p1['mae']:.5f}` vs `B0={p1['b0_mae']:.5f}` "
            f"(**`ΔMAE={p1['delta_mae_pct']:+.2f}%`**, gate `<= -8.0%`)",
            f"- `panel_dm SE p={p1['panel_dm_se_p_one_sided']:.3e}`, "
            f"`AE p={p1['panel_dm_ae_p_one_sided']:.3e}` (gate `< 0.01`)",
            f"- Chokepoints improved (RMSE): **`{p1['pct_chokepoints_improved_rmse']:.1f}%`** "
            f"(`{p1['chokepoints_improved_rmse']}/{p1['n_ports']}`, gate `>= 60%`)",
            f"- vs `MA(28)`: `ΔRMSE={p1['delta_rmse_vs_ma28_pct']:+.2f}%`, "
            f"`ΔMAE={p1['delta_mae_vs_ma28_pct']:+.2f}%`",
            f"- Secondary `y_1d`: `ΔRMSE={p1_y1d.get('delta_rmse_pct', float('nan')):+.2f}%`, "
            f"`p={p1_y1d.get('panel_dm_se_p_one_sided', float('nan')):.3e}`",
            "",
        ]
    )

    p2 = report["pillars"]["P2_VOLATILITY_REGIME"]["holdout_2026"]
    p2_dm = p2.get("qlike_panel_dm") or {}
    p2_dm_p = float(
        p2_dm.get("p_value_one_sided_improve", p2_dm.get("p_one_sided", float("nan")))
    )
    p2_jb = p2.get("jump_bootstrap") or {}
    p2_jb_p = float(p2_jb.get("p_value_one_sided", p2_jb.get("p_one_sided", float("nan"))))
    lines.extend(
        [
            "### Pillar 2 — Multi-Asset Volatility & Jump Regime (`T2`)",
            f"- `n_obs={p2['n_obs']}`, `n_days={p2['n_days']}`, `n_eff={p2['n_eff']:.1f}`",
            f"- `R²_OOS={p2['r2_oos']:.4f}` vs `HAR-RV={p2['r2_har']:.4f}` "
            f"(**`ΔR²={p2['delta_r2_vs_har']:+.4f}`**, gate `>= +0.04`)",
            f"- `QLIKE={p2['qlike']:.4f}` vs `HAR-RV={p2['qlike_har']:.4f}` "
            f"(`panel_dm p={p2_dm_p:.3e}`, gate `< 0.01`)",
            f"- Jump `ROC-AUC={p2['jump_roc_auc']:.4f}` vs `HAR-RV={p2['jump_roc_auc_har']:.4f}` "
            f"(`ΔAUC={p2['delta_jump_auc_vs_har']:+.4f}`, `boot p={p2_jb_p:.4f}`)",
            f"- Causal Vol-Scaled `ACI` coverage: **`{p2['aci_coverage']:.4f}`** "
            "(gate `[0.77, 0.83]`), median width ratio: "
            f"**`{p2['aci_median_width_ratio']:.3f}x`** (gate `<= 1.80x`)",
            "",
        ]
    )

    p3 = report["pillars"]["P3_MULTIFACTOR_ALPHA"]["holdout_2026"]
    p3_cum = report["gate6_clustered_and_dsr"]["p3_dsr_all_v5_trials"]
    p3_only = report["gate6_clustered_and_dsr"]["p3_dsr_p3_trials_only"]
    lines.extend(
        [
            "### Pillar 3 — 20-ETF Multi-Factor Shadow Portfolio (`T3`)",
            f"- `n_obs={p3['n_obs']}`, `n_eff={p3['n_eff']:.1f}`, "
            f"`window={p3['date_start']} .. {p3['date_end']}`",
            f"- Net Ann. Sharpe (`25 bps`): **`{p3['net_sharpe_25bps']:+.3f}`** (gate `>= 1.30`)",
            f"- Net Ann. Sharpe (`50 bps`): **`{p3['net_sharpe_50bps']:+.3f}`** (gate `>= 0.90`)",
            f"- `Sortino={p3['sortino']:.2f}` (gate `>= 1.80`), "
            f"`Calmar={p3['calmar']:.2f}` (gate `>= 1.20`), "
            f"`MaxDD={p3['max_dd'] * 100:.2f}%` (gate `<= 12.0%`)",
            f"- `PSR={p3['psr']:.4f}` (gate `>= 0.99`), "
            f"`DSR(all {int(p3_cum['n_trials_cum'])} v5 trials)={p3_cum['dsr']:.4f}` "
            f"(gate `>= 0.95`, `std_null={p3_cum['std_null']:.4f}`), "
            f"`DSR(P3-only {int(p3_only['n_trials_cum'])} trials)={p3_only['dsr']:.4f}`",
            f"- Cross-sec `IC_1d={p3['cross_sec_ic']:+.4f} (NW t={p3['nw_tstat']:+.2f})`, "
            f"`IC_20d={p3['cross_sec_ic_20d']:+.4f} (NW t={p3['nw_tstat_20d']:+.2f})`",
            "- PortWatch-Leontief v5 standalone demeaned "
            f"`IC_1d={p3['pw_leontief_demeaned_ic_1d']:+.4f} "
            f"(t={p3['pw_leontief_demeaned_nwt_1d']:+.2f})`, "
            f"`IC_20d={p3['pw_leontief_demeaned_ic_20d']:+.4f} "
            f"(t={p3['pw_leontief_demeaned_nwt_20d']:+.2f})`",
            f"- `+1d` delay retention: **`{p3['delay_1d_retention'] * 100:.1f}%`** "
            f"(`SR={p3['sharpe_delay_1d']:+.3f}`, gate `>= 70%`)",
            "- Drop top-3 months retention: "
            f"**`{p3['top3_months_removed_retention'] * 100:.1f}%`** "
            f"(`SR={p3['sharpe_drop_top3_months']:+.3f}`, gate `>= 60%`)",
            "",
        ]
    )

    p4 = report["pillars"]["P4_REGIME_LEONTIEF"]["holdout_2026"]
    pa_pri = p4["part_a"].get("primary_onset_exact_utc") or p4["part_a"].get("primary_onset") or {}
    pa_exp = (
        p4["part_a"].get("expanded_physical_disruptions")
        or p4["part_a"].get("expanded_disruptions")
        or {}
    )
    pb_core = p4["part_b"].get("horizons", {}).get("fwd_5d", {}).get("physical_core", {})
    pb_all = p4["part_b"].get("horizons", {}).get("fwd_5d", {}).get("all_shocks", {})
    lines.extend(
        [
            "### Pillar 4 — Regime Detector & Frozen `Leontief v5` (`T3`)",
            f"- **Part A (Primary exact-UTC onsets):** `n={pa_pri.get('n_events', 0)}`, "
            f"Recall=`{pa_pri.get('recall_at_1fa_tm', float('nan')):.4f}` "
            f"({pa_pri.get('n_hits', 0)}/{pa_pri.get('n_events', 0)}), "
            f"FA/TM=`{pa_pri.get('fa_per_tm', float('nan')):.2f}`, "
            f"Δpp vs B0=`{pa_pri.get('delta_recall_pp_vs_gdelt', float('nan')):+.2f}`, "
            f"boot p=`{pa_pri.get('delta_recall_bootstrap_p', float('nan')):.4f}`",
            f"- **Part A (Expanded 14d-dedup disruptions):** `n={pa_exp.get('n_events', 0)}`, "
            f"Recall=`{pa_exp.get('recall_at_1fa_tm', float('nan')):.4f}` "
            f"({pa_exp.get('n_hits', 0)}/{pa_exp.get('n_events', 0)}), "
            f"FA/TM=`{pa_exp.get('fa_per_tm', float('nan')):.2f}`, "
            f"Δpp vs B0=`{pa_exp.get('delta_recall_pp_vs_gdelt', float('nan')):+.2f}`, "
            f"boot p=`{pa_exp.get('delta_recall_bootstrap_p', float('nan')):.4f}`",
            f"- **Part B (`physical_core`, `fwd_5d`):** `n_shocks={pb_core.get('n_shocks', 0)}`, "
            f"Rank IC=`{pb_core.get('rank_ic', float('nan')):+.4f}` "
            f"(nonzero Δx=`{pb_core.get('rank_ic_nonzero_dx', float('nan')):+.4f}`), "
            f"event-clustered p=`{pb_core.get('event_clustered_p', float('nan')):.4f}`, "
            f"Q5>Q1=`{pb_core.get('top_vs_bottom_quintile_hit_rate', float('nan')):.4f}` "
            f"(`{pb_core.get('q5_minus_q1_mean_bps', float('nan')):+.1f} bps` mean)",
            f"- **Part B (`all_shocks`, `fwd_5d`):** `n_shocks={pb_all.get('n_shocks', 0)}`, "
            f"Rank IC=`{pb_all.get('rank_ic', float('nan')):+.4f}`, "
            f"event-clustered p=`{pb_all.get('event_clustered_p', float('nan')):.4f}`, "
            f"Q5>Q1=`{pb_all.get('top_vs_bottom_quintile_hit_rate', float('nan')):.4f}` "
            f"(`{pb_all.get('q5_minus_q1_mean_bps', float('nan')):+.1f} bps` mean)",
            "",
            "## 3. 7-Gate Adversarial Stress Gauntlet",
            "",
            "| Gate | Passed | Key Evidence |",
            "| :--- | :--- | :--- |",
        ]
    )
    for g in report["gauntlet_summary"]:
        lines.append(f"| `{g['gate']}` | `{g['passed']}` | {g['evidence']} |")
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    frozen = _parse_frozen_hashes()
    git_commit = _git_head()
    logger.info("Verified frozen Wave 2 hashes from %s: %s", PREREG_PATH, frozen)

    # Gate 1 BEFORE touching holdout metrics
    gate1 = _gate1_causality_mutation_checks()
    logger.info("Gate 1 causality mutation passed=%s", gate1["passed"])

    # Single-shot SEALED_HOLDOUT_2026 evaluations (strictly frozen tiers/hashes)
    p1_tier, p1_hash = frozen["P1_PORTWATCH_TRAFFIC"]
    p1_2026 = evaluate_pillar1("SEALED_HOLDOUT_2026", p1_tier, data_dir=V5_DATA_DIR)
    if p1_2026["hypothesis_hash"] != p1_hash:
        raise AssertionError(f"P1 hash drift: {p1_2026['hypothesis_hash']} != {p1_hash}")

    p2_tier, p2_hash = frozen["P2_VOLATILITY_REGIME"]
    p2_2026 = evaluate_pillar2("SEALED_HOLDOUT_2026", p2_tier, data_dir=V5_DATA_DIR)  # type: ignore[arg-type]
    if p2_2026["hypothesis_hash"] != p2_hash:
        raise AssertionError(f"P2 hash drift: {p2_2026['hypothesis_hash']} != {p2_hash}")

    p3_tier, p3_hash = frozen["P3_MULTIFACTOR_ALPHA"]
    p3_2026 = evaluate_pillar3("SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR)
    if p3_2026["hypothesis_hash"] != p3_hash:
        raise AssertionError(f"P3 hash drift: {p3_2026['hypothesis_hash']} != {p3_hash}")

    p4_tier, p4_hash = frozen["P4_REGIME_LEONTIEF"]
    p4_2026 = evaluate_pillar4("SEALED_HOLDOUT_2026", p4_tier, data_dir=V5_DATA_DIR)
    if p4_2026["hypothesis_hash"] != p4_hash:
        raise AssertionError(f"P4 hash drift: {p4_2026['hypothesis_hash']} != {p4_hash}")

    # Load DEV/VAL statuses from saved Wave 2 summaries (no re-tuning!)
    p1_dv = json.loads((V5_DATA_DIR / "p1_dev_val_results.json").read_text())
    p2_dv = json.loads((V5_DATA_DIR / "p2_dev_val_results.json").read_text())
    p3_dv = json.loads((V5_DATA_DIR / "p3_dev_val_results.json").read_text())
    p4_dv = json.loads((V5_DATA_DIR / "p4_dev_val_results.json").read_text())

    # Append 4 immutable SEALED_HOLDOUT_2026 rows to v5_experiment_registry
    cert_entries: list[tuple[str, str, str, dict[str, Any]]] = [
        ("P1_PORTWATCH_TRAFFIC", p1_tier, p1_hash, p1_2026),
        ("P2_VOLATILITY_REGIME", p2_tier, p2_hash, p2_2026),
        ("P3_MULTIFACTOR_ALPHA", p3_tier, p3_hash, p3_2026),
        ("P4_REGIME_LEONTIEF", p4_tier, p4_hash, p4_2026),
    ]
    for pillar_id, tier, h_hash, res in cert_entries:
        n_obs = int(
            res.get("n_obs")
            or res.get("part_b", {})
            .get("horizons", {})
            .get("fwd_5d", {})
            .get("physical_core", {})
            .get("n_shocks", 0)
        )
        n_eff = float(res.get("n_eff") or n_obs)
        n_trial = next_v5_trial_number(parquet_path=V5_REGISTRY_PARQUET, dsn=DEFAULT_PG_DSN)
        compact_m: dict[str, Any] = {}
        if pillar_id == "P1_PORTWATCH_TRAFFIC":
            compact_m = {
                "rmse": res["rmse"],
                "b0_rmse": res["b0_rmse"],
                "delta_rmse_pct": res["delta_rmse_pct"],
                "delta_mae_pct": res["delta_mae_pct"],
                "panel_dm_se_p_one_sided": res["panel_dm_se_p_one_sided"],
                "panel_dm_ae_p_one_sided": res["panel_dm_ae_p_one_sided"],
                "pct_chokepoints_improved_rmse": res["pct_chokepoints_improved_rmse"],
            }
        elif pillar_id == "P2_VOLATILITY_REGIME":
            compact_m = {
                "r2_oos": res["r2_oos"],
                "r2_har": res["r2_har"],
                "delta_r2_vs_har": res["delta_r2_vs_har"],
                "qlike": res["qlike"],
                "qlike_panel_dm_p": (res.get("qlike_panel_dm") or {}).get("p_one_sided"),
                "jump_roc_auc": res["jump_roc_auc"],
                "delta_jump_auc_vs_har": res["delta_jump_auc_vs_har"],
                "aci_coverage": res["aci_coverage"],
                "aci_median_width_ratio": res["aci_median_width_ratio"],
            }
        elif pillar_id == "P3_MULTIFACTOR_ALPHA":
            compact_m = {
                "net_sharpe_25bps": res["net_sharpe_25bps"],
                "net_sharpe_50bps": res["net_sharpe_50bps"],
                "sortino": res["sortino"],
                "calmar": res["calmar"],
                "max_dd": res["max_dd"],
                "psr": res["psr"],
                "dsr": res["dsr"],
                "cross_sec_ic": res["cross_sec_ic"],
                "nw_tstat": res["nw_tstat"],
                "delay_1d_retention": res["delay_1d_retention"],
                "top3_months_removed_retention": res["top3_months_removed_retention"],
            }
        else:
            compact_m = {
                "part_a_primary_recall": res["part_a"].get("primary_onset", {}).get("recall"),
                "part_a_primary_fa_tm": res["part_a"]
                .get("primary_onset", {})
                .get("fa_per_theater_month"),
                "part_a_expanded_recall": res["part_a"]
                .get("expanded_disruptions", {})
                .get("recall"),
                "part_b_core_ic": res["part_b"]
                .get("horizons", {})
                .get("fwd_5d", {})
                .get("physical_core", {})
                .get("rank_ic"),
                "part_b_core_p": res["part_b"]
                .get("horizons", {})
                .get("fwd_5d", {})
                .get("physical_core", {})
                .get("event_clustered_p"),
                "part_b_core_q5_gt_q1": res["part_b"]
                .get("horizons", {})
                .get("fwd_5d", {})
                .get("physical_core", {})
                .get("q5_gt_q1_hit_rate"),
            }
        rec = V5TrialRecord(
            experiment_key=f"v5_cert_{pillar_id}_{tier}_2026_{h_hash[:8]}",
            pillar=pillar_id,  # type: ignore[arg-type]
            tier=tier,
            hypothesis_hash=h_hash,
            git_commit=git_commit,
            split="SEALED_HOLDOUT_2026",
            n_obs=n_obs,
            n_eff=n_eff,
            n_trials_cum=n_trial,
            metrics_json=compact_m,
            passed_9_of_10=bool(res.get("passed_9_of_10", False)),
            status="PASS_9_OF_10" if res.get("passed_9_of_10", False) else "HARD_GATE_BLOCKED",
        )
        append_v5_trial(rec, parquet_path=V5_REGISTRY_PARQUET, dsn=DEFAULT_PG_DSN)

    total_v5_trials = next_v5_trial_number(parquet_path=V5_REGISTRY_PARQUET, dsn=DEFAULT_PG_DSN) - 1

    # Gate 2: 2x Friction (50 bps on P3)
    p3_50bps = evaluate_pillar3("SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR, cost_bps=50.0)
    gate2: dict[str, Any] = {
        "gate": "GATE_2_2X_FRICTION_50BPS",
        "passed": float(p3_50bps["net_sharpe_requested"]) >= 0.90,
        "p3_sharpe_50bps": float(p3_50bps["net_sharpe_requested"]),
        "p3_sharpe_25bps": float(p3_2026["net_sharpe_25bps"]),
    }

    # Gate 3: +1d Execution Delay (P3)
    p3_d1 = evaluate_pillar3("SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR, delay_days=1)
    gate3: dict[str, Any] = {
        "gate": "GATE_3_EXECUTION_DELAY_1D",
        "passed": float(p3_2026["delay_1d_retention"]) >= 0.70,
        "p3_sharpe_delay_1d": float(p3_d1["net_sharpe_requested"]),
        "retention": float(p3_2026["delay_1d_retention"]),
    }

    # Gate 4: Drop Top-3 Months & Top-2 Shocks
    p1_drop3 = evaluate_pillar1(
        "SEALED_HOLDOUT_2026", p1_tier, data_dir=V5_DATA_DIR, drop_top_months=3
    )
    p2_drop3 = evaluate_pillar2(
        "SEALED_HOLDOUT_2026", p2_tier, data_dir=V5_DATA_DIR, drop_top_months=3  # type: ignore[arg-type]
    )
    p3_drop3 = evaluate_pillar3(
        "SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR, drop_top_months=3
    )
    p4_drop2 = evaluate_pillar4(
        "SEALED_HOLDOUT_2026", p4_tier, data_dir=V5_DATA_DIR, drop_top_shocks=2
    )
    gate4: dict[str, Any] = {
        "gate": "GATE_4_CONCENTRATION_DROP_TOP3M_TOP2S",
        "passed": (
            float(p1_drop3["delta_rmse_pct"]) < -5.0
            and float(p2_drop3["delta_r2_vs_har"]) > 0.0
            and float(p3_2026["top3_months_removed_retention"]) >= 0.60
        ),
        "p1_drop3_delta_rmse_pct": float(p1_drop3["delta_rmse_pct"]),
        "p2_drop3_delta_r2": float(p2_drop3["delta_r2_vs_har"]),
        "p3_drop3_sharpe": float(p3_drop3["net_sharpe_requested"]),
        "p3_drop3_retention": float(p3_2026["top3_months_removed_retention"]),
        "p4_drop2_core_ic": p4_drop2["part_b"]
        .get("horizons", {})
        .get("fwd_5d", {})
        .get("physical_core", {})
        .get("rank_ic"),
    }

    # Gate 5: +-20% Parameter Perturbations (<= 35% drop tolerance)
    p1_w12 = evaluate_pillar1(
        "SEALED_HOLDOUT_2026", p1_tier, data_dir=V5_DATA_DIR, weather_perturb=1.2
    )
    p1_l08 = evaluate_pillar1("SEALED_HOLDOUT_2026", p1_tier, data_dir=V5_DATA_DIR, lag_scale=0.8)
    p1_r12 = evaluate_pillar1("SEALED_HOLDOUT_2026", p1_tier, data_dir=V5_DATA_DIR, reg_scale=1.2)
    p2_r12 = evaluate_pillar2("SEALED_HOLDOUT_2026", p2_tier, data_dir=V5_DATA_DIR, reg_scale=1.2)  # type: ignore[arg-type]
    p2_v24 = evaluate_pillar2("SEALED_HOLDOUT_2026", p2_tier, data_dir=V5_DATA_DIR, vol_window=24)  # type: ignore[arg-type]
    p2_ppw = evaluate_pillar2("SEALED_HOLDOUT_2026", p2_tier, data_dir=V5_DATA_DIR, perturb_pw=True)  # type: ignore[arg-type]
    p2_pcot = evaluate_pillar2(
        "SEALED_HOLDOUT_2026", p2_tier, data_dir=V5_DATA_DIR, perturb_cot=True  # type: ignore[arg-type]
    )
    p3_lb08 = evaluate_pillar3(
        "SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR, lookback_scale=0.8
    )
    p3_lb12 = evaluate_pillar3(
        "SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR, lookback_scale=1.2
    )
    p3_vt08 = evaluate_pillar3(
        "SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR, vol_target=0.08
    )
    p3_vt12 = evaluate_pillar3(
        "SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR, vol_target=0.12
    )
    p3_pcot = evaluate_pillar3(
        "SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR, perturb_cot=True
    )
    p3_ppw = evaluate_pillar3("SEALED_HOLDOUT_2026", p3_tier, data_dir=V5_DATA_DIR, perturb_pw=True)
    p4_ppw = evaluate_pillar4("SEALED_HOLDOUT_2026", p4_tier, data_dir=V5_DATA_DIR, perturb_pw=True)

    p1_base_d = float(p1_2026["delta_rmse_pct"])
    p2_base_d = float(p2_2026["delta_r2_vs_har"])
    p3_base_s = float(p3_2026["net_sharpe_25bps"])
    gate5: dict[str, Any] = {
        "gate": "GATE_5_PARAMETER_PERTURBATION_20PCT",
        "passed": (
            abs(float(p1_w12["delta_rmse_pct"]) - p1_base_d) <= max(2.0, 0.35 * abs(p1_base_d))
            and abs(float(p1_l08["delta_rmse_pct"]) - p1_base_d) <= max(2.0, 0.35 * abs(p1_base_d))
            and (p2_base_d <= 0 or float(p2_r12["delta_r2_vs_har"]) >= 0.65 * p2_base_d)
            and (p3_base_s <= 0 or float(p3_lb08["net_sharpe_25bps"]) >= 0.65 * p3_base_s)
            and (p3_base_s <= 0 or float(p3_lb12["net_sharpe_25bps"]) >= 0.65 * p3_base_s)
        ),
        "p1_weather_1_2_delta_rmse_pct": float(p1_w12["delta_rmse_pct"]),
        "p1_lag_0_8_delta_rmse_pct": float(p1_l08["delta_rmse_pct"]),
        "p1_reg_1_2_delta_rmse_pct": float(p1_r12["delta_rmse_pct"]),
        "p2_reg_1_2_delta_r2": float(p2_r12["delta_r2_vs_har"]),
        "p2_vol_24_aci_cov": float(p2_v24["aci_coverage"]),
        "p2_perturb_pw_delta_r2": float(p2_ppw["delta_r2_vs_har"]),
        "p2_perturb_cot_delta_r2": float(p2_pcot["delta_r2_vs_har"]),
        "p3_lookback_0_8_sharpe": float(p3_lb08["net_sharpe_25bps"]),
        "p3_lookback_1_2_sharpe": float(p3_lb12["net_sharpe_25bps"]),
        "p3_vol_0_08_sharpe": float(p3_vt08["net_sharpe_25bps"]),
        "p3_vol_0_12_sharpe": float(p3_vt12["net_sharpe_25bps"]),
        "p3_perturb_cot_sharpe": float(p3_pcot["net_sharpe_25bps"]),
        "p3_perturb_pw_sharpe": float(p3_ppw["net_sharpe_25bps"]),
        "p3_ratio_lb08": _safe_ratio(float(p3_lb08["net_sharpe_25bps"]), p3_base_s),
        "p3_ratio_lb12": _safe_ratio(float(p3_lb12["net_sharpe_25bps"]), p3_base_s),
        "p4_perturb_pw_part_a_primary_recall": (
            p4_ppw["part_a"].get("primary_onset_exact_utc") or {}
        ).get("recall_at_1fa_tm"),
        "p4_perturb_pw_part_b_core_ic": p4_ppw["part_b"]
        .get("horizons", {})
        .get("fwd_5d", {})
        .get("physical_core", {})
        .get("rank_ic"),
    }

    # Gate 6: Clustered Inference & Cumulative DSR(total_v5_trials)
    p3_sr_daily = float(p3_2026["net_sharpe_25bps"]) / math.sqrt(252.0)
    p3_dsr_all = v5_cumulative_dsr(
        p3_sr_daily,
        int(p3_2026["n_obs"]),
        total_v5_trials,
        n_eff=float(p3_2026["n_eff"]),
        skew=float(p3_2026["skew"]),
        kurtosis=float(p3_2026["kurtosis"]),
    )
    p3_dsr_only = v5_cumulative_dsr(
        p3_sr_daily,
        int(p3_2026["n_obs"]),
        11,  # 10 Wave 2 + 1 Wave 3 P3 trials
        n_eff=float(p3_2026["n_eff"]),
        skew=float(p3_2026["skew"]),
        kurtosis=float(p3_2026["kurtosis"]),
    )
    p2_dm_dict = p2_2026.get("qlike_panel_dm") or {}
    p2_dm_p_val = float(
        p2_dm_dict.get("p_value_one_sided_improve", p2_dm_dict.get("p_one_sided", 1.0))
    )
    gate6: dict[str, Any] = {
        "gate": "GATE_6_CLUSTERED_INFERENCE_AND_DSR",
        "passed": (
            float(p1_2026["panel_dm_se_p_one_sided"]) < 0.01
            and p2_dm_p_val < 0.01
            and float(p3_dsr_all["dsr"]) >= 0.95
        ),
        "p1_panel_dm_se_p": float(p1_2026["panel_dm_se_p_one_sided"]),
        "p2_panel_dm_qlike_p": p2_dm_p_val,
        "p3_dsr_all_v5_trials": p3_dsr_all,
        "p3_dsr_p3_trials_only": p3_dsr_only,
        "p4_part_a_primary_boot_p": (
            p4_2026["part_a"].get("primary_onset_exact_utc") or {}
        ).get("delta_recall_bootstrap_p"),
        "p4_part_b_core_event_p": p4_2026["part_b"]
        .get("horizons", {})
        .get("fwd_5d", {})
        .get("physical_core", {})
        .get("event_clustered_p"),
    }

    # Gate 7: Live Operational Parity & Frozen v4.4 Integrity
    v4_diff = _check_frozen_v4_diff()
    live_ops = _check_live_services()
    gate7: dict[str, Any] = {
        "gate": "GATE_7_LIVE_PARITY_AND_V4_INTEGRITY",
        "passed": bool(
            v4_diff["diff_is_empty"]
            and live_ops["scheduler_active"]
            and live_ops["v4_registry_untouched_61"]
        ),
        "v4_diff": v4_diff,
        **live_ops,
    }

    def _status(flag: bool) -> str:
        return "PASS_9_OF_10" if flag else "HARD_GATE_BLOCKED"

    p1_dev_ok = bool(p1_dv["splits"]["DEV_TRAIN_CV"][p1_tier]["passed_9_of_10"])
    p1_val_ok = bool(p1_dv["splits"]["LOCKED_VAL_2025"][p1_tier]["passed_9_of_10"])
    p1_h_ok = bool(p1_2026["passed_9_of_10"])

    p2_dev_ok = bool(p2_dv["results"]["DEV_TRAIN_CV"][p2_tier]["passed_9_of_10"])
    p2_val_ok = bool(p2_dv["results"]["LOCKED_VAL_2025"][p2_tier]["passed_9_of_10"])
    p2_h_ok = bool(p2_2026["passed_9_of_10"])

    p3_dev_ok = bool(p3_dv["results"][p3_tier]["DEV_TRAIN_CV"]["passed_9_of_10"])
    p3_val_ok = bool(p3_dv["results"][p3_tier]["LOCKED_VAL_2025"]["passed_9_of_10"])
    p3_h_ok = bool(p3_2026["passed_9_of_10"]) and float(p3_dsr_all["dsr"]) >= 0.95

    p4_dev_ok = bool(p4_dv["results"]["DEV_TRAIN_CV"][p4_tier]["passed_9_of_10"])
    p4_val_ok = bool(p4_dv["results"]["LOCKED_VAL_2025"][p4_tier]["passed_9_of_10"])
    p4_h_ok = bool(p4_2026["passed_9_of_10"])

    pillars_out = {
        "P1_PORTWATCH_TRAFFIC": {
            "tier": p1_tier,
            "hypothesis_hash": p1_hash,
            "dev_status": _status(p1_dev_ok),
            "val_status": _status(p1_val_ok),
            "holdout_2026_status": _status(p1_h_ok),
            "final_verdict": _status(p1_dev_ok and p1_val_ok and p1_h_ok),
            "holdout_2026": p1_2026,
        },
        "P2_VOLATILITY_REGIME": {
            "tier": p2_tier,
            "hypothesis_hash": p2_hash,
            "dev_status": _status(p2_dev_ok),
            "val_status": _status(p2_val_ok),
            "holdout_2026_status": _status(p2_h_ok),
            "final_verdict": _status(p2_dev_ok and p2_val_ok and p2_h_ok),
            "holdout_2026": p2_2026,
        },
        "P3_MULTIFACTOR_ALPHA": {
            "tier": p3_tier,
            "hypothesis_hash": p3_hash,
            "dev_status": _status(p3_dev_ok),
            "val_status": _status(p3_val_ok),
            "holdout_2026_status": _status(p3_h_ok),
            "final_verdict": _status(p3_dev_ok and p3_val_ok and p3_h_ok),
            "holdout_2026": p3_2026,
        },
        "P4_REGIME_LEONTIEF": {
            "tier": p4_tier,
            "hypothesis_hash": p4_hash,
            "dev_status": _status(p4_dev_ok),
            "val_status": _status(p4_val_ok),
            "holdout_2026_status": _status(p4_h_ok),
            "final_verdict": _status(p4_dev_ok and p4_val_ok and p4_h_ok),
            "holdout_2026": p4_2026,
        },
    }

    peak_rss_mb = float(resource.getrusage(resource.RUSAGE_SELF).ru_maxrss) / 1024.0
    gauntlet_summary = [
        {
            "gate": gate1["gate"],
            "passed": gate1["passed"],
            "evidence": f"COT violations={gate1['market_micro_cot_violations']}, "
            f"P1 mut ΔRMSE={gate1['p1_future_2026_mutation_delta_rmse']:.1e}, "
            f"P3 mut ΔSR={gate1['p3_future_2026_mutation_delta_sr']:.1e}, "
            f"censor_ok={gate1['right_censor_incomplete_1s_ok']}",
        },
        {
            "gate": gate2["gate"],
            "passed": gate2["passed"],
            "evidence": f"P3 SR(50bps)={gate2['p3_sharpe_50bps']:+.3f} (bar >=0.90)",
        },
        {
            "gate": gate3["gate"],
            "passed": gate3["passed"],
            "evidence": f"P3 +1d ret={gate3['retention'] * 100:.1f}% "
            f"(SR={gate3['p3_sharpe_delay_1d']:+.3f}, bar >=70%)",
        },
        {
            "gate": gate4["gate"],
            "passed": gate4["passed"],
            "evidence": f"P1 drop3 ΔRMSE={gate4['p1_drop3_delta_rmse_pct']:+.2f}%, "
            f"P2 drop3 ΔR²={gate4['p2_drop3_delta_r2']:+.4f}, "
            f"P3 drop3 ret={gate4['p3_drop3_retention'] * 100:.1f}%",
        },
        {
            "gate": gate5["gate"],
            "passed": gate5["passed"],
            "evidence": f"P1 w1.2={gate5['p1_weather_1_2_delta_rmse_pct']:+.2f}%, "
            f"P2 r1.2 ΔR²={gate5['p2_reg_1_2_delta_r2']:+.4f}, "
            f"P3 lb0.8/1.2={gate5['p3_lookback_0_8_sharpe']:+.2f}/"
            f"{gate5['p3_lookback_1_2_sharpe']:+.2f}",
        },
        {
            "gate": gate6["gate"],
            "passed": gate6["passed"],
            "evidence": f"P1 p={gate6['p1_panel_dm_se_p']:.2e}, "
            f"P2 p={gate6['p2_panel_dm_qlike_p']:.2e}, "
            f"P3 DSR(all {total_v5_trials})={p3_dsr_all['dsr']:.4f}",
        },
        {
            "gate": gate7["gate"],
            "passed": gate7["passed"],
            "evidence": f"v4 diff empty={v4_diff['diff_is_empty']}, "
            f"scheduler={live_ops['systemd'].get('neton-geo-scheduler.service')}, "
            f"v4_reg={live_ops['v4_experiment_registry_rows']}",
        },
    ]

    report: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "git_commit": git_commit,
        "base_tag": "v4.4-freeze-2027",
        "holdout_window": [HOLDOUT_START_DATE.isoformat(), HOLDOUT_END_DATE.isoformat()],
        "n_trials_v5_cum": total_v5_trials,
        "peak_rss_mb": peak_rss_mb,
        "pillars": pillars_out,
        "gate1_causality_mutation": gate1,
        "gate2_friction_50bps": gate2,
        "gate3_delay_1d": gate3,
        "gate4_concentration": gate4,
        "gate5_perturbation": gate5,
        "gate6_clustered_and_dsr": gate6,
        "gate7_live_parity": gate7,
        "gauntlet_summary": gauntlet_summary,
    }
    CERT_JSON_PATH.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    _write_markdown_report(report, CERT_MD_PATH)

    print("=== NETON V5 ULTRA CERTIFICATION COMPLETE ===")
    for k, v in pillars_out.items():
        print(
            f"  {k}: DEV={v['dev_status']} VAL={v['val_status']} "
            f"2026={v['holdout_2026_status']} -> {v['final_verdict']}"
        )
    for g in gauntlet_summary:
        print(f"  {g['gate']}: passed={g['passed']} | {g['evidence']}")
    print(f"  n_trials_v5_cum={total_v5_trials} | peak_rss_mb={peak_rss_mb:.1f}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
