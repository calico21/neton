"""Adversarial QA tests for FIRMS quantile alignment, causal ACI, and zero 2026 leakage."""

from __future__ import annotations

import json
import os
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
import pytest
from scipy.stats import ks_2samp

from pipeline.v5_ultra.cv_utils import causal_vol_scaled_aci, quantile_align_nrt_to_sp
from pipeline.v5_ultra.pillar1_traffic import (
    Pillar1Panel,
    evaluate_pillar1,
    load_pillar1_panel,
)
from pipeline.v5_ultra.pillar2_volatility import evaluate_pillar2, load_volatility_panel

REPO_ROOT = Path(__file__).resolve().parents[2]
DATA_DIR = REPO_ROOT / "data" / "v5_ultra"
CORPUS_DIR = REPO_ROOT / "data" / "corpus_2020_2026"
FIRMS_AUDIT_PATH = DATA_DIR / "firms_drift_audit.json"


def _make_mutated_2026_workspace(tmp_path: Path) -> Path:
    """Create a temp data_dir where ONLY date >= 2026-01-01 rows are wildly mutated."""
    v5_dir = tmp_path / "v5_ultra"
    v5_dir.mkdir(parents=True, exist_ok=True)
    corp_dir = tmp_path / "corpus_2020_2026"
    corp_dir.mkdir(parents=True, exist_ok=True)

    # Mutate market_micro_2019_2026.parquet strictly on 2026+ rows.
    mm_tbl = pq.read_table(DATA_DIR / "market_micro_2019_2026.parquet")
    mm_mask_2026 = pc.greater_equal(mm_tbl["date"], "2026-01-01")
    assert int(pc.sum(mm_mask_2026).as_py() or 0) > 0, "Expected 2026 rows in market_micro"
    mm_cols: dict[str, pa.Array[Any]] = {}
    for name in mm_tbl.column_names:
        col = mm_tbl[name]
        if pa.types.is_floating(col.type):
            poison = pa.array(np.full(mm_tbl.num_rows, 99999.0, dtype=np.float64), type=col.type)
            mm_cols[name] = pc.if_else(mm_mask_2026, poison, col)
        else:
            mm_cols[name] = col.combine_chunks()
    pq.write_table(pa.table(mm_cols), v5_dir / "market_micro_2019_2026.parquet")

    # Mutate portwatch_chokepoints_2019_2026.parquet strictly on 2026+ rows.
    pw_tbl = pq.read_table(DATA_DIR / "portwatch_chokepoints_2019_2026.parquet")
    pw_mask_2026 = pc.greater_equal(pw_tbl["obs_date"], date(2026, 1, 1))
    assert int(pc.sum(pw_mask_2026).as_py() or 0) > 0, "Expected 2026 rows in portwatch"
    pw_cols: dict[str, pa.Array[Any]] = {}
    for name in pw_tbl.column_names:
        col = pw_tbl[name]
        if pa.types.is_floating(col.type):
            poison = pa.array(np.full(pw_tbl.num_rows, 99999.0, dtype=np.float64), type=col.type)
            pw_cols[name] = pc.if_else(pw_mask_2026, poison, col)
        else:
            pw_cols[name] = col.combine_chunks()
    pq.write_table(pa.table(pw_cols), v5_dir / "portwatch_chokepoints_2019_2026.parquet")

    # Mutate hazard_panel_v4_2.parquet strictly on 2026+ rows.
    hz_src = CORPUS_DIR / "hazard_panel_v4_2.parquet"
    if hz_src.exists():
        hz_tbl = pq.read_table(hz_src)
        hz_mask_2026 = pc.greater_equal(hz_tbl["date"], "2026-01-01")
        hz_cols: dict[str, pa.Array[Any]] = {}
        for name in hz_tbl.column_names:
            col = hz_tbl[name]
            if pa.types.is_floating(col.type):
                poison = pa.array(
                    np.full(hz_tbl.num_rows, 99999.0, dtype=np.float64), type=col.type
                )
                hz_cols[name] = pc.if_else(hz_mask_2026, poison, col)
            else:
                hz_cols[name] = col.combine_chunks()
        pq.write_table(pa.table(hz_cols), corp_dir / "hazard_panel_v4_2.parquet")

    # Symlink remaining static metadata files (e.g., leontief_v5_frozen.json).
    for item in DATA_DIR.iterdir():
        dst = v5_dir / item.name
        if not dst.exists():
            os.symlink(item, dst)
    return v5_dir


def test_quantile_align_nrt_to_sp_reduces_ks_and_audit_json() -> None:
    """quantile_align_nrt_to_sp sharply lowers KS divergence on shifted distributions & audit."""
    rng = np.random.default_rng(12345)
    sp_ref = rng.lognormal(mean=2.0, sigma=0.8, size=1000)
    nrt_shifted = rng.lognormal(mean=1.4, sigma=1.1, size=800) * 0.85

    ks_pre = float(ks_2samp(sp_ref, nrt_shifted).statistic)
    aligned = quantile_align_nrt_to_sp(sp_ref, nrt_shifted)
    ks_post = float(ks_2samp(sp_ref, aligned).statistic)

    assert ks_pre > 0.20
    assert ks_post < 0.05
    assert ks_post < 0.20 * ks_pre

    # NaN preservation check.
    nrt_with_nan = nrt_shifted.copy()
    nrt_with_nan[[3, 50, 200]] = np.nan
    aligned_nan = quantile_align_nrt_to_sp(sp_ref, nrt_with_nan)
    assert np.all(np.isnan(aligned_nan[[3, 50, 200]]))
    assert np.all(np.isfinite(np.delete(aligned_nan, [3, 50, 200])))

    # Real audit artifact check.
    assert FIRMS_AUDIT_PATH.exists(), f"Missing {FIRMS_AUDIT_PATH}"
    audit = json.loads(FIRMS_AUDIT_PATH.read_text(encoding="utf-8"))
    pooled = audit["pooled_viirs_noaa20_sp_vs_nrt"]
    assert pooled["post_quantile_align"]["ks_stat"] < pooled["pre_alignment"]["ks_stat"]

    ok_theaters = 0
    for name, info in audit["per_theater_viirs_noaa20_sp_vs_nrt"].items():
        if info.get("status") == "OK":
            ok_theaters += 1
            pre_ks = float(info["pre_alignment"]["ks_stat"])
            post_ks = float(info["post_quantile_align"]["ks_stat"])
            assert post_ks < pre_ks, f"Theater {name} KS did not decrease: {post_ks} >= {pre_ks}"
    assert ok_theaters >= 4


def test_causal_vol_scaled_aci_label_lag_5_exact_causality() -> None:
    """Mutating y_val[t] has EXACTLY 0.0 effect on [t..t+4] when label_lag=5."""
    rng = np.random.default_rng(77)
    y_cal = rng.normal(0.0, 1.0, size=120)
    pred_cal = np.zeros_like(y_cal)
    y_val_base = rng.normal(0.0, 1.0, size=80)
    pred_val = np.zeros_like(y_val_base)

    base = causal_vol_scaled_aci(
        y_cal, pred_cal, y_val_base, pred_val, alpha=0.20, gamma=0.05, vol_window=20, label_lag=5
    )

    for t_mut in (0, 10, 25, 40):
        for extreme in (1e5, -1e5, float("nan")):
            y_mut = y_val_base.copy()
            y_mut[t_mut] = extreme
            res_mut = causal_vol_scaled_aci(
                y_cal, pred_cal, y_mut, pred_val, alpha=0.20, gamma=0.05, vol_window=20, label_lag=5
            )
            hi_excl = min(t_mut + 5, len(y_val_base))
            for key in ("low", "high", "width", "alpha_trace", "sigma_trace"):
                np.testing.assert_array_equal(
                    res_mut[key][t_mut:hi_excl],
                    base[key][t_mut:hi_excl],
                    err_msg=f"Causality leak at t={t_mut}, key={key}, extreme={extreme}",
                )
            # Confirm lag=5 genuinely activates at t+5 for finite extreme spikes.
            if np.isfinite(extreme) and t_mut + 5 < len(y_val_base):
                assert res_mut["sigma_trace"][t_mut + 5] != base["sigma_trace"][t_mut + 5]


def test_causal_vol_scaled_aci_adapts_coverage_under_3x_vol_jump() -> None:
    """Under a 3x volatility jump, causal_vol_scaled_aci widens sigma and keeps coverage ~0.80."""
    rng = np.random.default_rng(2025)
    y_cal = rng.normal(0.0, 1.0, size=200)
    pred_cal = np.zeros_like(y_cal)
    y_val = np.concatenate(
        [
            rng.normal(0.0, 1.0, size=60),  # calm
            rng.normal(0.0, 3.0, size=300),  # 3x volatility jump
        ]
    )
    pred_val = np.zeros_like(y_val)

    res = causal_vol_scaled_aci(
        y_cal, pred_cal, y_val, pred_val, alpha=0.20, gamma=0.05, vol_window=20, label_lag=5
    )
    covered = (y_val >= res["low"]) & (y_val <= res["high"])
    jump_tail_cov = float(np.mean(covered[120:]))
    calm_sigma = float(np.mean(res["sigma_trace"][10:60]))
    jump_sigma = float(np.mean(res["sigma_trace"][120:]))

    assert 0.70 <= jump_tail_cov <= 0.90, f"Adapted coverage out of band: {jump_tail_cov:.3f}"
    assert jump_sigma > 2.2 * calm_sigma, (
        f"sigma_trace failed to adapt to 3x jump: {jump_sigma:.3f} vs {calm_sigma:.3f}"
    )


def test_zero_2026_leakage_pillar1_and_pillar2_locked_val_2025(tmp_path: Path) -> None:
    """Mutating 2026 rows produces identical LOCKED_VAL_2025 metrics and panels reject 2026."""
    mut_dir = _make_mutated_2026_workspace(tmp_path)

    # 1. Pillar 1 panel hard bound + explicit rejection of injected 2026 Pillar1Panel.
    p1_panel = load_pillar1_panel("LOCKED_VAL_2025", data_dir=mut_dir)
    assert max(p1_panel.obs_dates) < date(2026, 1, 1)

    nan_mat = np.zeros((2, 1), dtype=np.float64)
    bad_p1 = Pillar1Panel(
        obs_dates=(date(2025, 12, 31), date(2026, 1, 2)),
        ports=("port1",),
        port_names={"port1": "Test"},
        n_total=nan_mat,
        n_tanker=nan_mat,
        n_container=nan_mat,
        n_dry_bulk=nan_mat,
        n_cargo=nan_mat,
        capacity=nan_mat,
        wind=nan_mat,
        gust=nan_mat,
        pressure=nan_mat,
        wave=nan_mat,
        bdry=np.zeros((2, 3), dtype=np.float64),
        gdelt=np.zeros((2, 1, 3), dtype=np.float64),
        ports_global=None,
        edges={},
        used_external_edges=False,
        used_external_ports=False,
    )
    with pytest.raises(AssertionError, match="2026"):
        load_pillar1_panel("LOCKED_VAL_2025", panel_df=bad_p1)

    # 2. Pillar 1 LOCKED_VAL_2025 invariance under poisoned 2026 rows.
    p1_clean = evaluate_pillar1("LOCKED_VAL_2025", "T2", data_dir=DATA_DIR)
    p1_mut = evaluate_pillar1("LOCKED_VAL_2025", "T2", data_dir=mut_dir)
    assert p1_mut["hypothesis_hash"] == p1_clean["hypothesis_hash"]
    assert p1_mut["observed_through"] < "2026-01-01"
    for key in ("n_obs", "r2_oos", "rmse", "mae", "spearman_r", "hit_rate"):
        if key in p1_clean:
            assert p1_mut[key] == p1_clean[key], f"P1 key {key} changed under 2026 mutation!"

    # 3. Pillar 2 panel hard bound + LOCKED_VAL_2025 invariance under poisoned 2026 rows.
    p2_panel = load_volatility_panel(data_dir=mut_dir, allow_2026=False)
    assert p2_panel.max_date < "2026-01-01"
    assert not any(str(d) >= "2026-01-01" for d in p2_panel.dates)

    p2_clean = evaluate_pillar2("LOCKED_VAL_2025", "T2", data_dir=DATA_DIR)
    p2_mut = evaluate_pillar2("LOCKED_VAL_2025", "T2", data_dir=mut_dir)
    assert p2_mut["hypothesis_hash"] == p2_clean["hypothesis_hash"]
    for key in ("n_obs", "qlike", "r2_oos", "spearman_r", "aci_coverage"):
        if key in p2_clean:
            assert p2_mut[key] == p2_clean[key], f"P2 key {key} changed under 2026 mutation!"
