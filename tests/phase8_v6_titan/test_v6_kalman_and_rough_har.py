"""Adversarial PortWatch IMM Kalman, strategic ports coverage, and online RLS tests."""

from __future__ import annotations

import json
from datetime import date, timedelta
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

from pipeline.v6_titan.engine_portwatch_kalman import (
    run_imm_kalman_filter_for_entity,
    run_kalman_filter_for_entity,
)
from pipeline.v6_titan.engine_rough_har_online import online_rls_predict_update

PORTWATCH_PARQUET = Path("data/v6_titan/portwatch_unified_mf.parquet")
ENGINE_C_JSON = Path("data/v6_titan/engine_c_dev_val_results.json")


def _synthetic_tuesday_last_pub_idx(n_days: int) -> np.ndarray[tuple[int], np.dtype[np.int64]]:
    # Start on a Monday; release every Tuesday -> Wednesday sees up to Monday (age 2..8)
    last_pub = np.full(n_days, -1, dtype=np.int64)
    cur_pub = -1
    start = date(2024, 1, 1)  # Monday
    for t in range(n_days):
        d = start + timedelta(days=t)
        if d.weekday() == 2 and t >= 2:  # Wednesday reveals up to Monday
            cur_pub = t - 2
        last_pub[t] = cur_pub
    return last_pub


def test_portwatch_all_28_chokepoints_and_19_ports_non_null_volume() -> None:
    assert PORTWATCH_PARQUET.exists(), f"Missing {PORTWATCH_PARQUET}"
    tbl = pq.read_table(PORTWATCH_PARQUET, columns=["entity_kind", "entity_id", "volume_count"])
    kinds = tbl["entity_kind"].to_pylist()
    eids = tbl["entity_id"].to_pylist()
    vols = tbl["volume_count"].to_pylist()

    chokepoints: set[str] = set()
    ports: set[str] = set()
    null_vols = 0
    for k, eid, v in zip(kinds, eids, vols, strict=True):
        if k == "chokepoint":
            chokepoints.add(str(eid))
        elif k == "port":
            ports.add(str(eid))
        if v is None or (isinstance(v, float) and np.isnan(v)):
            null_vols += 1

    assert len(chokepoints) == 28, f"Expected 28 chokepoints, got {len(chokepoints)}"
    assert len(ports) == 19, f"Expected 19 strategic ports, got {len(ports)}"
    assert null_vols == 0, f"Found {null_vols} null volume_count rows (portcalls skipped?)"

    assert ENGINE_C_JSON.exists(), f"Missing {ENGINE_C_JSON}"
    ec = json.loads(ENGINE_C_JSON.read_text())
    assert int(ec["n_ports"]) == 19
    assert int(ec["n_port_rows_loaded"]) > 0
    assert int(ec["n_port_features_t2_t3"]) > 0


def test_kalman_and_imm_bit_exact_tuesday_tk_mutation_invariance() -> None:
    rng = np.random.default_rng(11)
    n_days = 160
    last_pub = _synthetic_tuesday_last_pub_idx(n_days)
    y_obs = 3.0 + rng.normal(0.0, 0.15, size=n_days)
    seasonal = np.zeros(n_days, dtype=np.float64)
    weather = rng.normal(0.0, 1.0, size=(n_days, 2))
    weather_beta = np.array([0.02, -0.01], dtype=np.float64)

    base_kf = run_kalman_filter_for_entity(
        y_obs,
        seasonal,
        weather,
        last_pub,
        weather_beta=weather_beta,
        robust=False,
    )
    base_imm = run_imm_kalman_filter_for_entity(
        y_obs,
        seasonal,
        weather,
        last_pub,
        weather_beta=weather_beta,
    )

    for probe_t in (40, 63, 95, 130):
        lp = int(last_pub[probe_t])
        assert lp >= 0
        y_mut = y_obs.copy()
        y_mut[lp + 1 :] += 50.0

        mut_kf = run_kalman_filter_for_entity(
            y_mut,
            seasonal,
            weather,
            last_pub,
            weather_beta=weather_beta,
            robust=False,
        )
        mut_imm = run_imm_kalman_filter_for_entity(
            y_mut,
            seasonal,
            weather,
            last_pub,
            weather_beta=weather_beta,
        )

        # Bit-exact 0.0 invariance at probe_t
        assert float(mut_kf.kf_pred_7d[probe_t] - base_kf.kf_pred_7d[probe_t]) == 0.0
        assert float(mut_imm.kf_pred_7d[probe_t] - base_imm.kf_pred_7d[probe_t]) == 0.0
        assert float(mut_imm.p_disr[probe_t] - base_imm.p_disr[probe_t]) == 0.0


def test_imm_kalman_adapts_faster_than_low_q_linear_on_kerch_style_drop() -> None:
    rng = np.random.default_rng(77)
    n_days = 220
    last_pub = _synthetic_tuesday_last_pub_idx(n_days)
    # Level 5.0 drops by 80% -> 1.0 (in log1p space: log1p(100) ~ 4.615 -> log1p(20) ~ 3.045)
    true_level = np.full(n_days, np.log1p(100.0), dtype=np.float64)
    shock_day = 120
    true_level[shock_day:] = np.log1p(20.0)
    y_obs = true_level + rng.normal(0.0, 0.08, size=n_days)
    seasonal = np.zeros(n_days, dtype=np.float64)
    weather = np.zeros((n_days, 2), dtype=np.float64)

    lin_kf = run_kalman_filter_for_entity(
        y_obs,
        seasonal,
        weather,
        last_pub,
        r_obs=0.05,
        q_to_r_ratio=0.002,
        robust=False,
    )
    imm_kf = run_imm_kalman_filter_for_entity(
        y_obs,
        seasonal,
        weather,
        last_pub,
        r_obs=0.05,
        q_to_r_ratio=0.002,
        q_disr_mult=25.0,
    )

    pre_p_disr = float(np.mean(imm_kf.p_disr[40 : shock_day - 2]))
    post_p_disr = float(np.max(imm_kf.p_disr[shock_day + 5 : shock_day + 45]))
    assert post_p_disr > pre_p_disr + 0.35, (
        f"IMM p_disr failed to jump on 80% drop: pre={pre_p_disr:.3f}, post={post_p_disr:.3f}"
    )

    win = slice(shock_day + 10, shock_day + 55)
    mae_lin = float(np.mean(np.abs(lin_kf.kf_level[win] - true_level[win])))
    mae_imm = float(np.mean(np.abs(imm_kf.kf_level[win] - true_level[win])))
    assert mae_imm < mae_lin, (
        f"Expected IMM Kalman ({mae_imm:.4f}) to adapt strictly faster than low-Q linear "
        f"({mae_lin:.4f})"
    )


def test_online_rls_bit_exact_label_lag_5_mutation_invariance() -> None:
    rng = np.random.default_rng(5)
    n_days = 80
    rows_per_day = 3
    dates = np.asarray(
        [
            (date(2024, 1, 1) + timedelta(days=i)).isoformat()
            for i in range(n_days)
            for _ in range(rows_per_day)
        ]
    )
    n = n_days * rows_per_day
    x_aug = np.column_stack([np.ones(n), rng.normal(0.0, 1.0, size=(n, 2))])
    y_obs = x_aug @ np.array([0.2, 0.7, -0.4]) + rng.normal(0.0, 0.1, size=n)
    theta0 = np.array([0.1, 0.5, -0.2], dtype=np.float64)
    p0 = np.eye(3, dtype=np.float64) * 0.1

    for huber_k in (None, 3.0):
        pred_base = online_rls_predict_update(
            x_aug,
            y_obs,
            dates,
            theta0=theta0,
            p0=p0,
            lam=0.992,
            label_lag=5,
            huber_k=huber_k,
        )
        # Mutate y from day t - 4 onward (must leave day t bit-exact unchanged!)
        probe_day = 50
        y_mut = y_obs.copy()
        y_mut[(probe_day - 4) * rows_per_day :] += 100.0
        pred_mut = online_rls_predict_update(
            x_aug,
            y_mut,
            dates,
            theta0=theta0,
            p0=p0,
            lam=0.992,
            label_lag=5,
            huber_k=huber_k,
        )
        day_slice = slice(probe_day * rows_per_day, (probe_day + 1) * rows_per_day)
        assert float(np.max(np.abs(pred_mut[day_slice] - pred_base[day_slice]))) == 0.0, (
            f"label_lag=5 mutation leaked for huber_k={huber_k}"
        )


def test_online_rls_adapts_to_3x_vol_regime_shift() -> None:
    rng = np.random.default_rng(101)
    n_days = 400
    dates = np.asarray([(date(2023, 1, 1) + timedelta(days=i)).isoformat() for i in range(n_days)])
    x_feat = rng.uniform(0.5, 1.5, size=n_days)
    x_aug = np.column_stack([np.ones(n_days), x_feat])

    theta_pre = np.array([0.0, 1.0], dtype=np.float64)
    theta_post = np.array([0.0, 3.0], dtype=np.float64)  # 3x regime shift
    y_obs = np.zeros(n_days, dtype=np.float64)
    shift = 120
    y_obs[:shift] = x_aug[:shift] @ theta_pre + rng.normal(0.0, 0.05, size=shift)
    y_obs[shift:] = x_aug[shift:] @ theta_post + rng.normal(0.0, 0.05, size=n_days - shift)

    pred_static = x_aug @ theta_pre
    pred_rls = online_rls_predict_update(
        x_aug,
        y_obs,
        dates,
        theta0=theta_pre,
        p0=np.eye(2, dtype=np.float64) * 0.2,
        lam=0.985,
        label_lag=5,
        max_p_diag=0.5,
    )
    tail = slice(shift + 80, n_days)
    mae_static = float(np.mean(np.abs(pred_static[tail] - y_obs[tail])))
    mae_rls = float(np.mean(np.abs(pred_rls[tail] - y_obs[tail])))
    assert mae_rls < mae_static * 0.25, (
        f"Expected online RLS ({mae_rls:.4f}) to track 3x shift far closer than static "
        f"({mae_static:.4f})"
    )
