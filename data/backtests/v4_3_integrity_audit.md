# Neton v4.3 — Spread Roll/PnL Integrity Audit, DSR Fix & ACI Report

- **Generated (UTC):** `2026-12-29T17:20:34.777250+00:00`
- **Git Hash:** `18b5eda`
- **Prior `n_trials`:** `42` → **Final `n_trials`:** `46`
- **Deliverable 1 Verdict:** **`ROLL_OR_SCALE_ARTIFACT`**

## 1. `brent_wti_spread_chg_5d` Roll, Shock & PnL Denominator Audit

- **Root cause of v4.2 `99.97%–100.00%` MaxDD:** brent_wti_spread_chg_5d in hazard_panel_v4_2.parquet is raw $/bbl difference (std=$1.66/bbl, median |Δ|=$0.48/bbl, min=-$16.63, max=+$9.44). run_breakthrough_ablation_v4_2.py clipped it to [-0.50, +0.50] as if it were a percentage return, slamming 48.7% of days into +/-50% 5d swings — destroying naive compounding (99.97%-100% MaxDD) and forcing VT-Kelly weights down to ~0.0018-0.0021.

### Diagnostic Slices (Notional Return `(Δspread) / (BZ+CL)`, 25 bps RT Cost)

| Model | Split | Slice | n | IC (NW p) | Naive AnnSR / MaxDD | +10bps Roll AnnSR / MaxDD | VT-Kelly AnnSR / MaxDD |
| :--- | :--- | :--- | ---: | :--- | :--- | :--- | :--- |
| `M1_ARM_A_MACRO_PRICE` | `DEV_OOF` | `(a) full_series` | 1826 | +0.2403 (7.32e-08) | +0.87 / 7.28% | +0.67 / 8.67% | +0.73 / 0.71% |
| `M1_ARM_A_MACRO_PRICE` | `DEV_OOF` | `(b) ex_2020_03_05_shock` | 1826 | +0.2403 (7.32e-08) | +0.87 / 7.28% | +0.67 / 8.67% | +0.73 / 0.71% |
| `M1_ARM_A_MACRO_PRICE` | `DEV_OOF` | `(c1) roll_safe_entry_day1_14` | 840 | +0.0718 (2.48e-01) | +0.40 / 4.13% | -0.17 / 7.45% | +0.35 / 0.50% |
| `M1_ARM_A_MACRO_PRICE` | `DEV_OOF` | `(c2) roll_safe_entry_and_exit_day1_14` | 392 | +0.0391 (6.38e-01) | -1.30 / 4.58% | -2.94 / 10.05% | -1.23 / 0.60% |
| `M1_ARM_A_MACRO_PRICE` | `HOLDOUT_2026` | `(a) full_series` | 355 | +0.4674 (3.12e-05) | +2.33 / 3.86% | +2.26 / 3.86% | +2.16 / 0.47% |
| `M1_ARM_A_MACRO_PRICE` | `HOLDOUT_2026` | `(c1) roll_safe_entry_day1_14` | 168 | +0.4635 (6.77e-03) | +2.03 / 6.20% | +1.86 / 6.49% | -0.14 / 0.98% |
| `M1_ARM_A_MACRO_PRICE` | `HOLDOUT_2026` | `(c2) roll_safe_entry_and_exit_day1_14` | 76 | +0.4994 (1.69e-02) | +1.99 / 4.18% | +1.54 / 4.56% | +0.34 / 0.20% |
| `M2_SPARSE_L2_LINEAR_V4_2` | `DEV_OOF` | `(a) full_series` | 1826 | +0.1982 (7.80e-07) | +0.49 / 4.92% | +0.30 / 6.03% | +0.44 / 0.63% |
| `M2_SPARSE_L2_LINEAR_V4_2` | `DEV_OOF` | `(b) ex_2020_03_05_shock` | 1826 | +0.1982 (7.80e-07) | +0.49 / 4.92% | +0.30 / 6.03% | +0.44 / 0.63% |
| `M2_SPARSE_L2_LINEAR_V4_2` | `DEV_OOF` | `(c1) roll_safe_entry_day1_14` | 840 | +0.0486 (4.14e-01) | -0.27 / 5.69% | -0.81 / 9.40% | -0.22 / 0.83% |
| `M2_SPARSE_L2_LINEAR_V4_2` | `DEV_OOF` | `(c2) roll_safe_entry_and_exit_day1_14` | 392 | +0.0118 (8.82e-01) | -1.27 / 4.33% | -2.83 / 9.72% | -1.39 / 0.60% |
| `M2_SPARSE_L2_LINEAR_V4_2` | `HOLDOUT_2026` | `(a) full_series` | 355 | +0.4222 (9.63e-05) | +2.57 / 3.86% | +2.50 / 3.86% | +2.34 / 0.49% |
| `M2_SPARSE_L2_LINEAR_V4_2` | `HOLDOUT_2026` | `(c1) roll_safe_entry_day1_14` | 168 | +0.4373 (8.61e-03) | +2.37 / 7.27% | +2.18 / 7.64% | +0.16 / 0.96% |
| `M2_SPARSE_L2_LINEAR_V4_2` | `HOLDOUT_2026` | `(c2) roll_safe_entry_and_exit_day1_14` | 76 | +0.3398 (1.10e-01) | +1.34 / 5.31% | +0.91 / 5.79% | +0.32 / 0.11% |

### Buggy v4.2 Unnormalized Dollar Clip vs Corrected Notional Return (DEV Full)

| Model | Representation | Naive CumRet | Naive AnnSR | Naive MaxDD | VT-Kelly AvgW | VT-Kelly MaxDD |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: |
| `M1_ARM_A_MACRO_PRICE` | v4.2 buggy `clip(Δ$,±0.50)` | -97.11% | +1.27 | 100.00% | 0.00187 | 1.30% |
| `M1_ARM_A_MACRO_PRICE` | v4.3 fixed `Δ$/(BZ+CL)` | +29.22% | +0.87 | 7.28% | 0.11808 | 0.71% |
| `M2_SPARSE_L2_LINEAR_V4_2` | v4.2 buggy `clip(Δ$,±0.50)` | -98.10% | +1.27 | 99.99% | 0.00176 | 0.54% |
| `M2_SPARSE_L2_LINEAR_V4_2` | v4.3 fixed `Δ$/(BZ+CL)` | +15.38% | +0.49 | 4.92% | 0.10299 | 0.63% |

### ETF Proxy Sanity Check (`BNO` vs `USO`, zero futures roll mismatch)

| Spec | Split | IC (NW p) | Naive AnnSR / MaxDD | VT-Kelly AnnSR / MaxDD |
| :--- | :--- | :--- | :--- | :--- |
| `Ridge(z60,bw_z60) DEV` | — | -0.0517 (2.53e-01) | -0.69 / 14.27% | -0.18 / 0.51% |
| `Ridge(z60,bw_z60) 2026` | — | -0.2202 (5.87e-02) | -0.53 / 15.59% | -0.87 / 0.80% |
| `-BNO/USO z60 DEV` | — | -0.0132 (7.57e-01) | -0.77 / 43.77% | -0.60 / 0.61% |
| `-BNO/USO z60 2026` | — | +0.2190 (5.93e-02) | +0.41 / 8.12% | +0.61 / 0.90% |

## 2. Homogeneous Period-Space DSR Fix

- **Why `expected_max_sr(42) = 0.5522`:** `trial_sr_std = 0.25` hardcoded in period space (`4.78×` above null IID `1/sqrt(365) = 0.05234`).

| Model | sr_hat (period) | n_eff | Null-IID E[max SR] | DSR_null_iid (N_total) | n_hom | Hom E[max SR] | DSR_homogeneous | Legacy E[max SR] (0.25) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `M1_ARM_A_MACRO_PRICE` | +0.1229 | 208 | 0.1560 | 0.3052 | 4 | 0.0702 | 0.7916 | 0.5610 |
| `M2_SPARSE_L2_LINEAR_V4_2` | +0.0695 | 284 | 0.1334 | 0.1351 | 4 | 0.0702 | 0.4958 | 0.5610 |

## 3. Causal Vol-Scaled ACI vs Split CQR (`brent_wti_spread_chg_5d`, nominal 0.80)

| Model | Split | Split CQR Cov (width) | ACI lag=5 Cov (width) | ACI lag=1 Cov (width) |
| :--- | :--- | :--- | :--- | :--- |
| `M1_ARM_A_MACRO_PRICE` | `DEV_OOF` | 0.789 (2.383) | 0.815 (2.810) | 0.825 (2.423) |
| `M1_ARM_A_MACRO_PRICE` | `HOLDOUT_2026` | 0.358 (1.867) | 0.735 (8.735) | 0.780 (7.071) |
| `M2_SPARSE_L2_LINEAR_V4_2` | `DEV_OOF` | 0.772 (2.321) | 0.813 (2.852) | 0.827 (2.449) |
| `M2_SPARSE_L2_LINEAR_V4_2` | `HOLDOUT_2026` | 0.304 (1.540) | 0.724 (9.332) | 0.780 (6.943) |

## 4. 14-Case 2026 Continuity Bayes Prior Shift (`pi_train=0.0192`, `Δlogit=+3.936`)

| Model | AUC | Raw Brier (BSS) | Raw LL | Shifted Brier (BSS) | Shifted LL |
| :--- | ---: | :--- | ---: | :--- | ---: |
| `M0_CLIMATOLOGY_PRIOR` | 0.3571 | 0.4760 (-0.9040) | 1.8842 | 0.2834 (-0.1336) | 0.7609 |
| `M1_ARM_A_MACRO_PRICE` | 0.5306 | 0.4759 (-0.9035) | 1.8638 | 0.2479 (+0.0084) | 0.6902 |
| `M2_SPARSE_L2_LINEAR_V4_2` | 0.0612 | 0.4822 (-0.9289) | 2.0183 | 0.2779 (-0.1118) | 0.7493 |
| `M3_MONOTONIC_SHALLOW_LGBM` | 0.6939 | 0.4732 (-0.8927) | 1.8341 | 0.2327 (+0.0692) | 0.6567 |
| `M4_NESTED_LOG_ODDS_STACKER` | 0.5306 | 0.4759 (-0.9035) | 1.8638 | 0.2479 (+0.0084) | 0.6902 |
