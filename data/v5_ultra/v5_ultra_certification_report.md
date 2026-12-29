# Neton v5 — ULTRA OMNISCIENCE Certification Report

- **Generated (UTC):** `2026-12-29T23:18:57.394295+00:00`
- **Git Commit:** `2d5ba84` (Frozen Base: `2d5ba84` / `v4.4-freeze-2027`)
- **Holdout Window (Single-Shot):** `2026-01-01` .. `2026-12-29`
- **Cumulative `v5_experiment_registry` Trials:** `42` (`v4_experiment_registry` untouched: `61`)
- **Peak RSS (MB):** `781.1` (< 18,432 MB cap)

## 1. Per-Pillar Honest Certification Scorecard

| Pillar | Tier | Frozen Hash | DEV Verdict | VAL 2025 Verdict | SEALED 2026 Verdict | Final Status |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| `P1_PORTWATCH_TRAFFIC` | `T2` | `a6f3c4c2a64751d2db13a454` | `PASS_9_OF_10` | `HARD_GATE_BLOCKED` | `PASS_9_OF_10` | **`HARD_GATE_BLOCKED`** |
| `P2_VOLATILITY_REGIME` | `T2` | `cf6d4264df3ed9aaa77ecd83` | `HARD_GATE_BLOCKED` | `HARD_GATE_BLOCKED` | `HARD_GATE_BLOCKED` | **`HARD_GATE_BLOCKED`** |
| `P3_MULTIFACTOR_ALPHA` | `T3` | `4c46cdf39d4b30f62c77f94a` | `HARD_GATE_BLOCKED` | `HARD_GATE_BLOCKED` | `HARD_GATE_BLOCKED` | **`HARD_GATE_BLOCKED`** |
| `P4_REGIME_LEONTIEF` | `T3` | `42d27c1b203a613e84a76c61` | `HARD_GATE_BLOCKED` | `HARD_GATE_BLOCKED` | `HARD_GATE_BLOCKED` | **`HARD_GATE_BLOCKED`** |

## 2. SEALED_HOLDOUT_2026 Exact Metrics

### Pillar 1 — `PortWatch` Chokepoint Traffic Nowcasting (`T2`)
- `n_obs=9940`, `n_days=355`, `n_eff=31.9`, `n_ports=28`
- `RMSE=0.16857` vs `B0=0.22493` (**`ΔRMSE=-25.06%`**, gate `<= -8.0%`)
- `MAE=0.09374` vs `B0=0.12657` (**`ΔMAE=-25.94%`**, gate `<= -8.0%`)
- `panel_dm SE p=8.742e-11`, `AE p=1.782e-17` (gate `< 0.01`)
- Chokepoints improved (RMSE): **`82.1%`** (`23/28`, gate `>= 60%`)
- vs `MA(28)`: `ΔRMSE=-18.36%`, `ΔMAE=-9.97%`
- Secondary `y_1d`: `ΔRMSE=-8.32%`, `p=7.151e-12`

### Pillar 2 — Multi-Asset Volatility & Jump Regime (`T2`)
- `n_obs=1960`, `n_days=245`, `n_eff=52.7`
- `R²_OOS=0.3394` vs `HAR-RV=0.3604` (**`ΔR²=-0.0210`**, gate `>= +0.04`)
- `QLIKE=0.3582` vs `HAR-RV=0.3478` (`panel_dm p=8.129e-01`, gate `< 0.01`)
- Jump `ROC-AUC=0.8349` vs `HAR-RV=0.8405` (`ΔAUC=-0.0056`, `boot p=0.7223`)
- Causal Vol-Scaled `ACI` coverage: **`0.7923`** (gate `[0.77, 0.83]`), median width ratio: **`1.044x`** (gate `<= 1.80x`)

### Pillar 3 — 20-ETF Multi-Factor Shadow Portfolio (`T3`)
- `n_obs=248`, `n_eff=117.8`, `window=2026-01-02 .. 2026-12-28`
- Net Ann. Sharpe (`25 bps`): **`+1.410`** (gate `>= 1.30`)
- Net Ann. Sharpe (`50 bps`): **`+1.104`** (gate `>= 0.90`)
- `Sortino=1.96` (gate `>= 1.80`), `Calmar=1.52` (gate `>= 1.20`), `MaxDD=7.63%` (gate `<= 12.0%`)
- `PSR=0.8238` (gate `>= 0.99`), `DSR(all 42 v5 trials)=0.1135` (gate `>= 0.95`, `std_null=0.0925`), `DSR(P3-only 11 trials)=0.2609`
- Cross-sec `IC_1d=+0.0141 (NW t=+0.77)`, `IC_20d=-0.0755 (NW t=-3.34)`
- PortWatch-Leontief v5 standalone demeaned `IC_1d=-0.0145 (t=-0.64)`, `IC_20d=-0.1489 (t=-4.02)`
- `+1d` delay retention: **`106.8%`** (`SR=+1.506`, gate `>= 70%`)
- Drop top-3 months retention: **`-33.5%`** (`SR=-0.472`, gate `>= 60%`)

### Pillar 4 — Regime Detector & Frozen `Leontief v5` (`T3`)
- **Part A (Primary exact-UTC onsets):** `n=7`, Recall=`0.0000` (0/7), FA/TM=`1.02`, Δpp vs B0=`-14.29`, boot p=`1.0000`
- **Part A (Expanded 14d-dedup disruptions):** `n=9`, Recall=`0.2222` (2/9), FA/TM=`1.01`, Δpp vs B0=`-22.22`, boot p=`0.8236`
- **Part B (`physical_core`, `fwd_5d`):** `n_shocks=10`, Rank IC=`+0.2883` (nonzero Δx=`+0.3392`), event-clustered p=`0.0005`, Q5>Q1=`0.8000` (`+551.8 bps` mean)
- **Part B (`all_shocks`, `fwd_5d`):** `n_shocks=30`, Rank IC=`+0.1090`, event-clustered p=`0.0305`, Q5>Q1=`0.6333` (`+244.3 bps` mean)

## 3. 7-Gate Adversarial Stress Gauntlet

| Gate | Passed | Key Evidence |
| :--- | :--- | :--- |
| `GATE_1_CAUSALITY_MUTATION` | `True` | COT violations=0, P1 mut ΔRMSE=0.0e+00, P3 mut ΔSR=0.0e+00, censor_ok=True |
| `GATE_2_2X_FRICTION_50BPS` | `True` | P3 SR(50bps)=+1.104 (bar >=0.90) |
| `GATE_3_EXECUTION_DELAY_1D` | `True` | P3 +1d ret=106.8% (SR=+1.506, bar >=70%) |
| `GATE_4_CONCENTRATION_DROP_TOP3M_TOP2S` | `False` | P1 drop3 ΔRMSE=-18.77%, P2 drop3 ΔR²=-0.0443, P3 drop3 ret=-33.5% |
| `GATE_5_PARAMETER_PERTURBATION_20PCT` | `True` | P1 w1.2=-24.89%, P2 r1.2 ΔR²=-0.0210, P3 lb0.8/1.2=+1.24/+1.66 |
| `GATE_6_CLUSTERED_INFERENCE_AND_DSR` | `False` | P1 p=8.74e-11, P2 p=0.813, P3 DSR(all 42)=0.1135 |
| `GATE_7_LIVE_PARITY_AND_V4_INTEGRITY` | `True` | v4 diff empty=True, scheduler=active, v4_reg=61 |
