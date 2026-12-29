# Neton v5 — ULTRA OMNISCIENCE Preregistration (`PREREGISTRATION_V5_ULTRA.md`)

- **Base Commit (frozen untouched):** `2d5ba84` (tag `v4.4-freeze-2027`)
- **Registry Namespace:** `v5_experiment_registry` (`db/migrations/0016_v5_ultra_registry.sql`, append-only trigger)
- **Trial Budget Cap:** `<= 12` pre-registered trials per pillar (every failure logged immutably; enters cumulative `DSR(n_trials)` with `std_null = 1 / sqrt(n_eff - 1)`).

## 1. Strict Temporal Partition

| Split | Date Window | Purpose |
| :--- | :--- | :--- |
| `DEV_TRAIN_CV` | `2019-01-01 .. 2024-12-31` | Purged & embargoed date-based walk-forward CV (`purge >= max(2*h, 10d)`, `embargo >= 20d`) |
| `LOCKED_VAL_2025` | `2025-01-01 .. 2025-12-31` | Generalization check for T1 -> T2 -> T3 escalation candidates |
| `SEALED_HOLDOUT_2026` | `2026-01-01 .. 2026-12-29` | **SINGLE-SHOT** final certification after freezing hashes below |

## 2. Exact Bitemporal Publication Lags (`T_k`)

| Feed | Valid Time (`T_v`) | Publication Lag (`T_k`) | First Usable Date |
| :--- | :--- | :--- | :--- |
| Yahoo 20-ETF + 3 Index Bars | Market close day `t` | Completed close `< t_cutoff` | Next trading day `t + 1` |
| CFTC COT (Disagg + TFF) | Tuesday report date | Friday `15:30 ET` (`20:30 UTC` conservative) | **Monday** |
| IMF PortWatch (Pillar 1 nowcast) | Daily transit day `d` | Weekly Tuesday `14:00 UTC` release | Same-week Tuesday release |
| IMF PortWatch (Pillar 2/3 market) | Daily transit day `d` | Strictly next Tuesday `14:00 UTC` | **Wednesday** (`d + 2..8d`) |
| ALFRED Macro Vintages | `obs_date` | `vintage_date <= t_cutoff AND obs_date < t_cutoff` | Next day |
| Federal Register / OFAC / SEC 8-K | Filing/action date | `published_at / filed_at <= t_cutoff_utc` | Strictly post-publication |
| NASA FIRMS SP vs NRT | Acquisition UTC | Quantile-aligned NRT -> SP reference | Next day |

## 3. Hard 9/10 Certification Gates

- **Pillar 1 (`PortWatch` Traffic Nowcasting):** `ΔRMSE <= -8.0%`, `ΔMAE <= -8.0%` vs `AR(7) + DoW + Month sin/cos`, `panel_dm(HAC lag >= 14)` `p < 0.01`, `>= 60%` chokepoints improved.
- **Pillar 2 (Multi-Asset Vol & Jump Regime):** `ΔR²_OOS >= +0.04` over `HAR-RV` on `log(RV_next_5d)`, `panel_dm ΔQLIKE < 0 (p < 0.01)`, Jump `ROC-AUC >= 0.78` (`>= +0.03` vs HAR-RV, `p < 0.01`), Causal Vol-Scaled `ACI` coverage in `[0.77, 0.83]` (`median width ratio <= 1.8x`).
- **Pillar 3 (20-ETF Multi-Factor Shadow Portfolio):** Net Ann. Sharpe `>= 1.30` (`25 bps`) & `>= 0.90` (`50 bps`), cumulative `DSR >= 0.95`, `PSR >= 0.99`, `Sortino >= 1.80`, `Calmar >= 1.20`, `MaxDD <= 12.0%`, `IC >= 0.05 (NW t >= 3.0)`, top-3-months-removed Sharpe `>= 60%`, `+1d` delay Sharpe `>= 70%`.
- **Pillar 4 (Regime Detector & Frozen `Leontief v5`):** Pre-`T0` Recall `>= 55%` @ `1.0 FA / theater-month`, `>= +20 pp` over `GDELT volume z30` (`p < 0.05`); Frozen `Leontief v5` (`>= 50` nodes, `>= 120` edges, `rho <= 0.90`) over `>= 40` real shocks: `Rank IC >= 0.25 (p < 0.01)`, top-vs-bottom quintile hit rate `>= 65%`.

## 4. Escalation Tier Specs (DEV + VAL ONLY — Zero 2026 Peeking)

- **Pillar 1:** `B0` AR(7)+DoW+Month -> `T1` + Open-Meteo marine/weather (`t-1`) -> `T2` + maritime travel-time spillover graph -> `T3` + GDELT maritime conflict / FIRMS / `BDRY` (Monotonic LightGBM + L2 Ridge).
- **Pillar 2:** `B0` HAR-RV -> `T1` HAR-RV-CJ + GK/Parkinson + leverage + jump -> `T2` + VRP + Diebold-Yilmaz + COT (`T_k` Mon) + ALFRED HY OAS/DGS10 -> `T3` + PortWatch (`T_k` Wed) + GDELT + BOCPD + ACI (`label_lag=5`).
- **Pillar 3:** `T1` Vol-managed momentum + HAR-RV-CJ de-risking (`10%` vol target) -> `T2` + VRP + COT contrarian crowding + ALFRED macro filter -> `T3` + PortWatch/Leontief v5 tilt + BOCPD/HMM drawdown throttle.
- **Pillar 4:** Part A: Causal BOCPD+Hawkes+HMM @ `1.0 FA/TM` vs GDELT `z30`. Part B: Frozen `leontief_v5.py` `Δx` vs `1d/5d` SPY-beta-adjusted abnormal returns over `>= 40` real shocks.

## 5. Frozen Wave 2 Candidate Hashes (Locked Strictly BEFORE Wave 3 2026 Holdout)

| Pillar | Winning Tier | `hypothesis_hash` | Frozen At (UTC) |
| :--- | :--- | :--- | :--- |
| `P1_PORTWATCH_TRAFFIC` | `T2` | `a6f3c4c2a64751d2db13a454` | `2026-12-29T23:12:00Z` |
| `P2_VOLATILITY_REGIME` | `T2` | `cf6d4264df3ed9aaa77ecd83` | `2026-12-29T23:12:00Z` |
| `P3_MULTIFACTOR_ALPHA` | `T3` | `4c46cdf39d4b30f62c77f94a` | `2026-12-29T23:12:00Z` |
| `P4_REGIME_LEONTIEF` | `T3` | `42d27c1b203a613e84a76c61` | `2026-12-29T23:12:00Z` |

> **Freeze Note:** Selected strictly from `DEV_TRAIN_CV` (`2019–2024`) and checked on `LOCKED_VAL_2025` (`2025`). Cumulative `v5_experiment_registry` count at freeze time: **`38` trials** (`P1=12`, `P2=8`, `P3=10`, `P4=8`). `v4_experiment_registry` untouched at **`61` rows**. Zero `2026` rows read, fitted, or scored prior to this freeze.
