# Neton v6.1 — TITAN SURGICAL Preregistration (`PREREGISTRATION_V6_1_TITAN.md`)

- **Base Commit (frozen untouched):** `1772a97` (preserving `v4.4-freeze-2027` at `2d5ba84` and `v5.1` at `21dc2ea`)
- **Registry Namespace:** `v6_experiment_registry` (append-only trigger intact; ZERO edits/deletes to the first `19` v6.0 rows, `42` v5 rows, or `61` v4 rows)
- **Closed Cumulative Trial Budget:** **`<= 14` new v6.1 trials** -> total **`n_trials <= 33`** (`19 + new_v6_1_trials`)
- **Prospective Virgin Holdout:** **`2027-01-01 .. 2027-12-31`** (locked in `docs/PROSPECTIVE_2027_V6_1_MANIFEST.md`)

## 1. Honest Evaluation Regime Classification

Because `1772a97` already scored `2025-01-01 .. 2026-12-29` once:
- **`DEV (2010-01-01 .. 2022-12-31)`**: Training / design / ablation / parameter selection.
- **`VAL (2023-01-01 .. 2024-12-31)`**: Out-of-sample sleeve inclusion & architecture confirmation.
- **`EXPOSED_REGRESSION_CHECK (2025-01-01 .. 2026-12-29)`**: **NOT** a virgin sealed holdout! Scored **once** in Wave 3 only after locking Section 5 hashes below.
- **`PROSPECTIVE_HOLDOUT_2027 (2027-01-01 .. 2027-12-31)`**: Clean virgin prospective shadow window.

## 2. Exact Bitemporal Publication Lags (`T_k`)

| Feed | Valid Time (`T_v`) | Publication Lag (`T_k`) | First Tradable Date |
| :--- | :--- | :--- | :--- |
| Daily OHLCV (`63` ETFs + `DBO` + `146` equities) | Close `t-1` | Completed close `< t` | Next trading day `t` |
| `CFTC COT` (Disagg + TFF) | Tuesday report | Friday `20:30 UTC` | **Monday** (`cot_first_tradable_date <= t`) |
| `ALFRED` (`DGS10`, `T10Y2Y`, `BAMLH0A0HYM2`) | `obs_date` | `T+1` completed obs (`obs_date <= d_{i-2}`) | Next trading day |
| `SEC Form 3/4/5` Bulk TSV Zips (`2010Q1..2026Q3`) | `FILING_DATE` | Conservative post-16:00 ET (`21:00 UTC`) | Next live SPY session (`edgar_first_tradable_date`) |
| `SEC 8-K` (no Item `2.02`) & `BIS/OFAC` | `filed_at / pub_at` | ET `16:00` cutoff | Next live SPY session |
| `E2_v61` `physical_core_immediate` shocks | Exact UTC onset | Strictly `tk_stratum == 'immediate_tk'` (ZERO `portwatch_tuesday_tk`) | `effective_trade_date` |
| `E7` Monthly `BAB` + `Residual Momentum` | Month-end close `t-1` | Rolling `252d` OLS `<= t-1` | First trading day of next month |

## 3. Closed Candidate Sleeve & Ablation Budget (`<= 14` New Trials -> Total `<= 33`)

- **Wave 1 (5 trials max):**
  1. `E3_v61_FORM345_ONLY` (`Form 3/4/5` bulk open-market `TRANS_CODE=='P'`, `ACQ_DISP=='A'` clusters; horizon selected inside DEV from `{10d, 20d, 30d}`)
  2. `E3_v61_FORM345_PLUS_8K` (`Form 3/4/5` + cleaned physical-keyword 8-K no-2.02 + BIS/OFAC, quote-grounded `qwen3.5:9b-q4_K_M`)
  3. `E2_v61_EVENT_STOCKS` (`physical_core_immediate` `5d`, non-overlap `gap>=5td`, supply-chain equities, beta/sector neutral)
  4. `E2_v61_EVENT_ETFS` (`physical_core_immediate` `5d`, non-overlap `gap>=5td`, 20 core ETFs, frozen `W_0`/tightness `W_eff`)
  5. `E6_CARRY_CURVE` & `E7_BAB_RESMOM` (2 trials -> actually 6 Wave 1 trials if separated, well under 14!)
- **Wave 2 (4 ablation trials):**
  - `V61_BASE_E145`: Clean `E1 + E4_T4 + E5` (matched vol & 10% ex-ante target vol)
  - `V61_PLUS_STRUCT_E67`: `E1 + E4_T4 + E5 + kept(E6, E7)`
  - `V61_PLUS_MICRO_E23`: `E1 + E4_T4 + E5 + kept(E2_v61, E3_v61)`
  - `V61_TITAN_FULL`: All kept sleeves in Convex `QP/KKT` (`Ledoit-Wolf + EWMA`, `L1` turnover, `CVaR_95`, `|beta| <= 0.15`, `ACI`, DD governor)
- **Strict Inclusion Gate (DEV + VAL ONLY):** Keep a sleeve only if `DEV SR@25 > 0` (or negative crisis beta / tail hedge like `E5`) AND `max pairwise corr <= 0.45` against existing kept sleeves.
- **Wave 3 (1 single-pass check trial):** `V61_EXPOSED_REGRESSION_CHECK_2025_2026` (total `<= 30 <= 33`).

## 4. Standardized Metrics & Survival Gates

- Full-period Sortino: `ann_ret / (sqrt(mean(min(r_daily, 0)^2)) * sqrt(252))`
- Analytical `DSR`: exact cumulative `n_trials = 19 + new_v6_1_trials` (plus contextual `v4+v5+v6` report)
- Cost stress: `25 bps` & `50 bps` RT (`0.5 * rt_bps * 1e-4 * L1_turnover`); explicit annualized 1-way & RT turnover
- Single-stock sleeves (`E3_v61`, `E7`, `E2_STOCKS`): `|beta_SPY| <= 0.05` + `500`-draw Delisting MC (`2.0%/yr`, `-100%`)
- `GATE_9`: `0001..0015` + v4 frozen files vs `v4.4-freeze-2027` (`2d5ba84`), `0016` vs `21dc2ea`, `0017` vs `1772a97`.

## 5. Frozen Wave 2 Winning Architecture Hash (Locked Strictly Before Wave 3)

| Field | Value |
| :--- | :--- |
| Winning Architecture | `V61_TITAN_FULL` |
| Kept Sleeves | `E1, E2_ETFS, E3_FORM345_ONLY, E5, E6, E7` (`E4_T4` pruned `corr=0.468>0.45` vs `E6`; `E2_STOCKS` & `E3_FORM345_PLUS_8K` pruned) |
| `hypothesis_hash` | `2f14e437d38dfa3d4cbaf623` |
| Suite `hypothesis_hash` | `a3a1aebd5094763b95cfdfa7` |
| Cumulative Trials at Freeze | `29` / `33` (`19` v6.0 + `6` Wave 1 + `4` Wave 2) |
| Frozen At (UTC) | `2026-12-30T09:37:25Z` |
