# Neton v6 -- TITAN Certification Report (Single-Shot `SEALED_TEST_2025_2026`)

- **Generated (UTC):** `2026-12-30T08:31:54.904025+00:00`
- **Git Commit:** `21dc2ea` (Frozen Base: `v4.4-freeze-2027` / `2d5ba84`)
- **Cumulative `v6_experiment_registry` Trials:** `19` / `24`
- **Peak RSS (MB):** `826.6` (< `18,432` MB cap)
- **Elapsed (s):** `456.2`

## Engine Certification Verdicts

| Engine | Frozen Tier | Hash | Final Status |
| :--- | :--- | :--- | :--- |
| `ENGINE_A_PORTFOLIO` | `T4` | `f424bfdf6cb1d220d6c8b863` | **`HARD_GATE_BLOCKED`** |
| `ENGINE_B_LEONTIEF` | `T2_NONLINEAR_STATE` | `064f388ddbf7c1d7ec5da4c0` | **`HARD_GATE_BLOCKED`** |
| `ENGINE_C_PORTWATCH_KF` | `T4` | `5a3577d6ec1d3e4354571760` | **`HARD_GATE_BLOCKED`** |
| `ENGINE_D_ROUGH_HAR_ACI` | `T4` | `6a0879804b3ca57d7cad155e` | **`HARD_GATE_BLOCKED`** |

## Engine A -- Key Metrics (`T4`)
- **Stitched 16-yr (2010-2026):** `SR@25=+0.966`, `SR@50=+0.906`, `Sortino=+1.381`, `Calmar=+0.620`, `MDD=7.73%`, `Beta=+0.058`, `Alpha=+3.98% (t=+3.28)`, `PSR=0.9997`, `DSR(19)=0.9408`
- **SEALED (2025-2026):** `SR@25=+0.543`, `SR@50=+0.487`, `Sortino=+0.753`, `Calmar=+0.395`, `MDD=6.83%`, `Beta=+0.124`, `Alpha=+1.03% (t=+0.31)`, `PSR=0.7199`, `DSR(19)=0.1013`

## Engine C -- PortWatch IMM Kalman (`T4`, True Tuesday `T_k`)
- **PW_DEV (2019-2023):** `dRMSE=-15.73%`, `dMAE=-20.40%`, `DM14 p=1.25e-06`, `Imp=85.7%`
- **PW_VAL (2024):** `dRMSE=-9.81%`, `dMAE=-20.03%`, `DM14 p=1.36e-04`, `Imp=64.3%`
- **PW_SEALED (2025-2026):** `dRMSE=-16.11%`, `dMAE=-20.49%`, `DM14 p=6.14e-07`, `Imp=89.3%`

## Engine D -- Per-Symbol Huber-RLS Rough-HAR + ACI (`T4`)
- **DEV (2010-2022):** `R2=0.6356`, `dR2=+0.0516`, `DM14 p=2.85e-01`, `AUC=0.9288`, `ACI=0.792/0.972x`
- **VAL (2023-2024):** `R2=0.6598`, `dR2=+0.0270`, `DM14 p=6.78e-02`, `AUC=0.9515`, `ACI=0.790/1.009x`
- **SEALED (2025-2026):** `R2=0.6078`, `dR2=+0.0448`, `DM14 p=5.87e-03`, `AUC=0.8805`, `ACI=0.790/0.998x`

## 9-Gate Adversarial Stress Gauntlet

| Gate | Passed |
| :--- | :---: |
| `GATE_1_CAUSALITY_MUTATION` | `True` |
| `GATE_2_2X_FRICTION_50BPS` | `False` |
| `GATE_3_EXECUTION_DELAY_1D` | `True` |
| `GATE_4_CONCENTRATION_DROP_TOP3M` | `False` |
| `GATE_5_DELISTING_MC_500` | `False` |
| `GATE_6_ORTHOGONALITY_AND_BETA` | `False` |
| `GATE_7_PARAM_PERTURBATION_20PCT` | `True` |
| `GATE_8_CLUSTERED_INFERENCE_DSR` | `False` |
| `GATE_9_FROZEN_REPO_AND_DAEMONS` | `False` |
