# Neton v6 — TITAN Preregistration (`PREREGISTRATION_V6_TITAN.md`)

- **Base Commit (frozen untouched):** `21dc2ea` (with frozen tag `v4.4-freeze-2027` at `2d5ba84`)
- **Registry Namespace:** `v6_experiment_registry` (`db/migrations/0017_v6_titan_registry.sql`, append-only trigger forbidding `UPDATE`/`DELETE`)
- **Closed Hypothesis Budget:** `<= 24` total trials across ALL of Neton v6 TITAN (every failed and winning trial logged immutably; enters exact cumulative `DSR(n_trials)` with `std_null = 1 / sqrt(n_eff - 1)`).
- **Prior Registries Untouched:** `v4_experiment_registry = 61` rows, `v5_experiment_registry = 42` rows.

## 1. Strict Three-Way Temporal Partition

| Track | `DEV_TRAIN_CV` | `LOCKED_VAL` | `SEALED_TEST_2025_2026` (Single-Shot) |
| :--- | :--- | :--- | :--- |
| Market / Equity / Volatility / Portfolio (Engines A, B, D) | `2010-01-01 .. 2022-12-31` | `2023-01-01 .. 2024-12-31` | `2025-01-01 .. 2026-12-29` |
| `PortWatch` Traffic (Engine C) | `2019-01-01 .. 2023-12-31` | `2024-01-01 .. 2024-12-31` | `2025-01-01 .. 2026-12-27` |

- Purged & embargoed **date-based** walk-forward CV inside `DEV_TRAIN_CV`: `purge >= max(2*h, 10d)`, `embargo >= 20d`.
- ZERO `2025-01-01 .. 2026-12-29` rows read, fitted, or scored prior to freezing Section 5 hashes.

## 2. Exact Bitemporal Publication Lags (`T_k`)

| Feed | Valid Time (`T_v`) | Publication Lag (`T_k`) | First Tradable Date |
| :--- | :--- | :--- | :--- |
| Yahoo Daily ETFs / Equities / Vol Indices | Market close day `t` | Completed close `< t_cutoff` | Next trading day `t + 1` (dynamic `valid_from = inception + 60d`) |
| `CFTC COT` (Disagg + TFF) | Tuesday report date | Friday `15:30 ET` (`20:30 UTC` conservative) | **Monday** (`cot_first_tradable_date <= t`) |
| `IMF PortWatch` (Engines B & C) | Daily transit/portcall day `d` | Weekly Tuesday `14:00 UTC` release | **Wednesday** (`d + 2..8d` exact age) |
| `ALFRED` Macro Vintages | `obs_date` | `vintage_date <= t_cutoff AND obs_date < t_cutoff` (+ `T+1` lag) | Next trading day |
| `SEC EDGAR Form 4 / 8-K` & `BIS/OFAC` | Filing/action UTC | `filed_at / published_at` converted to ET (`>= 16:00 ET` -> next session) | Next trading day (`edgar_first_tradable_date <= t`) |
| Right-Censoring | Forward window `[t, t + h]` | Exceeds `observed_through` or split end | `NaN` (never `0`) |

## 3. Hard >9/10 Certification Gates

### Engine A — 5-Sleeve Orthogonal Multi-Asset + Supply-Chain Portfolio (`E1–E5` + Convex `QP/KKT` + `ACI`)
- Net Ann. Sharpe `>= 1.50` (`25 bps`) AND `>= 1.15` (`50 bps`) over stitched 16-yr OOF (`2010–2026`)
- Net Ann. Sharpe `>= 1.30` (`25 bps`) AND `>= 0.95` (`50 bps`) on `SEALED_TEST_2025_2026`
- Cumulative `DSR >= 0.95` (exact v6 `n_trials`, empirical skew/kurt, `n_eff`) AND `PSR >= 0.995`
- Standardized full-period `Sortino >= 2.00` (`ann_ret / (sqrt(mean(min(r,0)^2)) * sqrt(252))`), `Calmar >= 1.50`, `MaxDD <= 10.0%`
- `|CAPM Beta vs SPY| <= 0.15`, positive `CAPM Alpha` (`t >= 3.5`), `IR vs EW-RP >= 0.50`, mean pairwise sleeve correlation `<= 0.25`
- Drop top-3 best months retains `>= 70%` Sharpe (16-yr & 2-yr); `+1d` delay retains `>= 75%`; Delisting MC (500 draws, `2.0%/yr`, `-100%`) 5th-pct Sharpe `>= 1.10`; `±20%` param perturbation `<= 25%` degradation.

### Engine B — Nonlinear State-Dependent `Leontief v6` (`1–5d` on 120–160 Supply-Chain Equities)
- Non-overlapping (`gap >= 5td`), `T_k`-audited shocks stratified cleanly into `immediate_tk` vs `portwatch_tuesday_tk`
- `Rank IC >= 0.25` (event-clustered `p < 0.01`), `Q5 > Q1 >= 70%`, positive net `Q5 - Q1` after `50 bps` (`2019–2026`) AND `Rank IC >= 0.20` on `SEALED_TEST_2025_2026`
- Zero return-fitting of base graph topology `W_0`; scalar tightness amplification `alpha` fit strictly inside `DEV`.

### Engine C — `PortWatch` Mixed-Frequency Kalman Nowcaster (True Tuesday `T_k`)
- Both rival `B0` (`AR(7) + DoW + Month sin/cos`) and Kalman tiers use identical Tuesday `T_k` lag (`2..8d`)
- Consumes ALL `28` chokepoints AND all `19+` strategic ports (`portcalls` wired cleanly)
- `ΔRMSE <= -10.0%` AND `ΔMAE <= -10.0%` (`panel_dm` daily-summed `HAC lag=14` & `21`, `p < 0.01`) across `DEV (2019–2023)`, `VAL (2024)`, AND `SEALED_TEST_2025_2026`, with `>= 65%` chokepoints improved in every split.

### Engine D — Adaptive Online `Rough-HAR` Volatility + Causal Vol-Scaled `ACI`
- On `log(RV_next_5d)`: `ΔR²_OOS >= +0.04` over classic `HAR-RV` (`RV_1d, 5d, 22d`) AND `panel_dm ΔQLIKE < 0 (p < 0.01)` across `DEV`, `VAL`, AND `SEALED_TEST_2025_2026`
- Top-decile Jump `ROC-AUC >= 0.80` (beating `HAR-RV`, block-bootstrap `p < 0.01`)
- Causal Vol-Scaled `ACI` coverage in `[0.77, 0.83]` (`0.80` nominal), median width ratio `<= 1.6x`.

## 4. Pre-Registered Escalation Ladders (`T1 -> T2 -> T3`, DEV + VAL ONLY)

- **Engine A (`allocator_qp.py`):** `T1` (`E4` + `E1` Ledoit-Wolf QP) -> `T2` (+ `E2` + `E3` beta/sector-neutral equity sleeves) -> `T3` (+ `E5` Crisis-Alpha & ACI Convex Shield + CVaR penalty + smooth ACI/DD governor).
- **Engine B (`leontief_v6.py` + `sleeves_micro_event.py`):** `T1` (linear frozen `W_0`) -> `T2` (nonlinear tightness-amplified `W_eff(t)` with scalar `alpha` fit strictly in `DEV`) -> `T3` (`T2` + continuous upstream->downstream `1–5d` lead-lag).
- **Engine C (`engine_portwatch_kalman.py`):** `T1` (univariate mixed-freq Kalman + weather) -> `T2` (+ 19-port `portcalls` & cross-chokepoint spatio-temporal coupling) -> `T3` (+ Huber/Student-t adaptive robust innovation scaling + `t-1` shipping/GDELT/FIRMS daily updates).
- **Engine D (`engine_rough_har_online.py`):** `T1` (Rough-HAR power-law kernel + GK/Parkinson + leverage + jump) -> `T2` (+ implied vol surface `^VIX/^VIX3M/^VVIX/^SKEW/^OVX/VRP` + spillover) -> `T3` (+ Online Recursive Ridge RLS with exponential forgetting strictly at `label_lag=5` + causal vol-scaled ACI).

## 5. Frozen Wave 2 Candidate Hashes (Locked Strictly BEFORE Wave 3 `SEALED_TEST_2025_2026`)

| Engine | Winning Tier | `hypothesis_hash` | Frozen At (UTC) |
| :--- | :--- | :--- | :--- |
| `ENGINE_A_PORTFOLIO` | `T4` | `f424bfdf6cb1d220d6c8b863` | `2026-12-30T08:16:17Z` |
| `ENGINE_B_LEONTIEF` | `T2_NONLINEAR_STATE` | `064f388ddbf7c1d7ec5da4c0` | `2026-12-30T08:16:17Z` |
| `ENGINE_C_PORTWATCH_KF` | `T4` | `5a3577d6ec1d3e4354571760` | `2026-12-30T08:16:17Z` |
| `ENGINE_D_ROUGH_HAR_ACI` | `T4` | `6a0879804b3ca57d7cad155e` | `2026-12-30T08:16:17Z` |

> **Freeze Note:** Selected strictly from `DEV_TRAIN_CV` (`2010–2022` / `2019–2023`) and `LOCKED_VAL` (`2023–2024` / `2024`). Cumulative `v6_experiment_registry` count at freeze time: **`15` trials** (`ENGINE_A=4`, `ENGINE_B=3`, `ENGINE_C=4`, `ENGINE_D=4`). Zero `2025–2026` rows read, fitted, or scored prior to this freeze. `v4_experiment_registry` untouched at **`61`** rows; `v5_experiment_registry` untouched at **`42`** rows.
