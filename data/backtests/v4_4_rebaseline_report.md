# Neton v4.4 — Bugfix Re-Baseline Report (`v4_4_bugfix_rebaseline`)

- **Generated (UTC):** `2026-12-29T17:55:46.728312+00:00` | **Git:** `d0a1d1c`
- **Registry:** `46` -> **`61`** (+15 honest bugfix rows)
- **OOF predictions persisted:** `data/backtests/oof_v4_4/` (gitignored)
- **M4 OOF `max|p_M4 - p_M1|`:** `0.000000000000` (margin frozen at `1e-3`)

## 1. Side-by-Side `onset_next_7d` Comparison vs `d0a1d1c` (v4.2)

| Model | v4.2 DEV AUC | v4.4 DEV AUC | v4.2 DM p (flat lag=5) | v4.4 Panel DM p (lag=14) | v4.4 Panel DM p (lag=21) | v4.2 2026 AUC | v4.4 2026 AUC (censored) |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `M0_CLIMATOLOGY_PRIOR` | 0.565365 | 0.5650555532062516 | 1.0 | 1.0 | 1.0 | 0.716171 | 0.8233329622620505 |
| `M1_ARM_A_MACRO_PRICE` | 0.547382 | 0.5534306101768712 | 0.01187 | 0.42190793481466626 | 0.4502048153881132 | 0.564716 | 0.4811403020520242 |
| `M2_SPARSE_L2_LINEAR_V4_2` | 0.577853 | 0.5795176722470465 | 0.458992 | 0.736860984846019 | 0.7477583531550134 | 0.491639 | 0.5353630932502134 |
| `M3_MONOTONIC_SHALLOW_LGBM` | 0.589414 | 0.6041058784282216 | 4.6e-05 | 0.1435337331466809 | 0.16247267890022898 | 0.559935 | 0.6926602100263461 |
| `M4_NESTED_LOG_ODDS_STACKER` | 0.547382 | 0.5534306101768712 | 0.01187 | 0.42190793481466626 | 0.4502048153881132 | 0.564716 | 0.4811403020520242 |

## 2. `v4.4` `onset_next_7d` DEV Details (`panel_dm` + Cluster Bootstraps)

| Model | n_obs | n_pos | Brier | BSS vs M0 | Panel DM t (lag=14, p) | n_days | non_uniform | Month-Boot p | Episode-Boot p |
| :--- | ---: | ---: | ---: | ---: | :--- | ---: | :--- | ---: | ---: |
| `M0_CLIMATOLOGY_PRIOR` | 10711 | 244 | 0.022455 | 0.0 | 0.0 (1.0) | 1826 | True | 1.0 | 1.0 |
| `M1_ARM_A_MACRO_PRICE` | 10711 | 244 | 0.022537 | -0.0036547435012748153 | 0.8031155775336352 (0.42190793481466626) | 1826 | True | 0.506747 | 0.323838 |
| `M2_SPARSE_L2_LINEAR_V4_2` | 10711 | 244 | 0.022441 | 0.0006275239251548603 | -0.3360131040153269 (0.736860984846019) | 1826 | True | 0.726637 | 0.764618 |
| `M3_MONOTONIC_SHALLOW_LGBM` | 10711 | 244 | 0.022388 | 0.00296426557146523 | -1.462757547568678 (0.1435337331466809) | 1826 | True | 0.155922 | 0.174913 |
| `M4_NESTED_LOG_ODDS_STACKER` | 10711 | 244 | 0.022537 | -0.0036547435012748153 | 0.8031155775336352 (0.42190793481466626) | 1826 | True | 0.506747 | 0.323838 |

## 3. Right-Censoring Counts (`2026-12-23..29` censored `NaN`)

| Target | DEV NaN | Holdout NaN | Holdout Valid |
| :--- | ---: | ---: | ---: |
| `onset_next_7d` | 0 | 41 | 2099 |
| `onset_next_24h` | 0 | 5 | 2135 |
| `onset_next_72h` | 0 | 17 | 2123 |
