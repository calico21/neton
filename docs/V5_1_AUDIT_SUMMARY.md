# Neton v5.1 — Audit-Only & Bugfix Closure Summary

- **Base Audited Commit:** `7dcb1b2` (frozen `v4.4-freeze-2027` / `2d5ba84` untouched)
- **Registry Counts (Unmodified):** `v5_experiment_registry = 42`, `v4_experiment_registry = 61`
- **No 2026 Hyperparameter Tuning / No New Feature Searches:** Audit-only re-scoring + targeted `adsb_tracks.py` regex/CONUS bugfix.

---

## 1. Pillar 1 — PortWatch Tuesday `T_k` Release-Lag Audit

**Code inspected:** [pillar1_traffic.py](file:///home/alexr/Neton/pipeline/v5_ultra/pillar1_traffic.py) (`CANONICAL_CHOKEPOINT_EDGES`, `_build_precomputed_features`).

- **Finding (Honest Bug / Semantic Clarification):**
  - `CANONICAL_CHOKEPOINT_EDGES` has **`92` edges** (`min=1d, max=14d`), of which **`72/92 (78.3%)` use lags `< 7d`**.
  - `_build_precomputed_features` feeds `t-1` daily PortWatch observations (`y_ema7`, `y_lags[0..6]`, `sp_l1`, `sp_m7`, `gmed_l1`, `loo_l1`, `t_sh_l1`, `c_sh_l1`, `d_sh_l1`).
  - Therefore, the original `P1 T2` headline metrics measure **retrospective backcast/nowcast accuracy using `t-1` rows once published**, *not* strictly pre-Tuesday-release live forecasting.
  - `portwatch_ports_2019_2026.parquet` (`54,488` rows, `19` ports, `2019-01-01..2026-12-25`) uses column `portcalls` instead of `n_total`, so `pillar1_traffic.py` cleanly skipped it across all splits (keeping Wave 2 vs Wave 3 feature parity identical).

- **Re-Scored `P1 T2` vs Unshifted Target `y_7d` Under True Published Tuesday `T_k` Lag:**

| Split | Lag Regime | `RMSE` | `B0 RMSE` | `ΔRMSE` | `ΔMAE` | `panel_dm p_SE` | Chokepoints Improved |
| :--- | :--- | ---: | ---: | ---: | ---: | ---: | ---: |
| `DEV_TRAIN_CV` | `t-1` (backcast/orig) | `0.14044` | `0.17113` | `-17.94%` | `-22.92%` | `1.39e-21` | `92.9%` (`26/28`) |
| `DEV_TRAIN_CV` | **True Tue `T_k` (`2..8d`)** | `0.18316` | `0.20937` | **`-12.52%`** | `-14.94%` | `8.69e-06` | `57.1%` (`16/28`) |
| `DEV_TRAIN_CV` | Worst-case `8d` (`+7`) | `0.16072` | `0.18953` | **`-15.20%`** | `-22.30%` | `1.90e-07` | `85.7%` (`24/28`) |
| `LOCKED_VAL_2025` | `t-1` (backcast/orig) | `0.14747` | `0.15732` | `-6.26%` | `-11.27%` | `8.94e-06` | `85.7%` (`24/28`) |
| `LOCKED_VAL_2025` | **True Tue `T_k` (`2..8d`)** | `0.17927` | `0.17705` | **`+1.25%`** | `-3.57%` | `6.62e-01` | `42.9%` (`12/28`) |
| `LOCKED_VAL_2025` | Worst-case `8d` (`+7`) | `0.17263` | `0.18182` | **`-5.05%`** | `-8.79%` | `3.30e-02` | `78.6%` (`22/28`) |
| `SEALED_HOLDOUT_2026` | `t-1` (backcast/orig) | `0.16857` | `0.22493` | `-25.06%` | `-25.94%` | `8.74e-11` | `82.1%` (`23/28`) |
| `SEALED_HOLDOUT_2026` | **True Tue `T_k` (`2..8d`)** | `0.22809` | `0.33158` | **`-31.21%`** | `-26.72%` | `1.85e-09` | `64.3%` (`18/28`) |
| `SEALED_HOLDOUT_2026` | Worst-case `8d` (`+7`) | `0.21757` | `0.27267` | **`-20.21%`** | `-23.53%` | `2.98e-07` | `67.9%` (`19/28`) |

- **Verdict:** Absolute RMSE worsens `+25–35%` under true Tuesday publication lag. Relative `ΔRMSE <= -8.0%` **survives on `DEV` (`-12.52%`) and `2026` (`-31.21%`), but COLLAPSES on `VAL 2025` (`+1.25%`, `p=0.662`)** (sawtooth `2..8d` release jumps also distort `AR(7)` lag indices; fixed `8d` lag preserves `-5.05%` on `VAL 2025` and `-15.20%` / `-20.21%` on `DEV`/`2026`). Keep `P1 T2` classified honestly as **Tuesday-published nowcast / gap-filler**, not zero-lag real-time feed.

---

## 2. Pillar 3 — Full 8-Year Stitched OOF Ablation (`2019-03-29 .. 2026-12-28`, `n = 1,946`)

> **Methodology note:** Sortino here uses conditional negative-day RMS downside deviation `sqrt(mean(r[r < 0]^2))` (more conservative than full-sample semi-deviation `sqrt(mean(min(r, 0)^2))`, which reported `1.96` on `2026`). `EW-20 InvVol RP` is un-costed gross using causal `t-1` `rv_22d`.

| Strategy | `CAGR` | `Vol` | `SR` | `Sortino` | `Calmar` | `MaxDD` | `PSR` | `DSR(42)` | `DSR(11)` | `CAPM α` | `β` | `IR 60/40` | `IR RP` | `drop-3m` Ret | `+1d` Delay Ret |
| :--- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `T1 (25bps)` | `+9.39%` | `8.77%` | **`+1.067`** | `+1.01` | `+0.77` | `12.19%` | `0.9928` | `0.6127` | `0.8052` | `+5.93%` | `+0.22` | `+0.05` | `-0.16` | `78.7%` (`+0.840`) | `96.0%` (`+1.025`) |
| `T1 (50bps)` | `+7.92%` | `8.77%` | `+0.914` | `+0.86` | `+0.63` | `12.66%` | `0.9820` | `0.4715` | `0.6930` | `+4.59%` | `+0.22` | `-0.07` | `-0.34` | `75.8%` (`+0.692`) | — |
| `T2 (25bps)` | `+9.04%` | `8.45%` | **`+1.067`** | `+1.02` | `+0.85` | `10.66%` | `0.9931` | `0.6131` | `0.8066` | `+5.85%` | `+0.20` | `+0.02` | `-0.20` | `79.2%` (`+0.845`) | `98.7%` (`+1.053`) |
| `T2 (50bps)` | `+7.44%` | `8.46%` | `+0.891` | `+0.85` | `+0.61` | `12.18%` | `0.9799` | `0.4483` | `0.6735` | `+4.38%` | `+0.20` | `-0.11` | `-0.40` | `75.3%` (`+0.671`) | — |
| **`T3 (25bps)`** | `+9.27%` | `8.49%` | **`+1.087`** | `+1.03` | `+0.85` | **`10.90%`** | **`0.9932`** | `0.6154` | `0.8082` | **`+6.15%`** | **`+0.20`** | `+0.04` | `-0.17` | **`78.8%`** (`+0.856`) | **`96.2%`** (`+1.045`) |
| `T3 (50bps)` | `+7.68%` | `8.50%` | **`+0.913`** | `+0.87` | `+0.61` | `12.59%` | `0.9810` | `0.4573` | `0.6816` | `+4.69%` | `+0.19` | `-0.09` | `-0.37` | `75.4%` (`+0.689`) | — |
| `SPY Buy&Hold` | `+14.87%` | `19.50%` | `+0.809` | `+0.77` | `+0.44` | `33.72%` | `0.9372` | `0.2575` | `0.4715` | `0.00%` | `+1.00` | `+0.65` | `+0.41` | `74.9%` (`+0.606`) | — |
| `60/40 SPY/TLT` | `+8.31%` | `12.62%` | `+0.696` | `+0.66` | `+0.31` | `27.24%` | `0.9304` | `0.2366` | `0.4466` | `-0.05%` | `+0.56` | `0.00` | `-0.20` | `65.8%` (`+0.458`) | — |
| `EW-20 InvVol RP` | `+10.44%` | `10.87%` | `+0.968` | `+0.88` | `+0.44` | `23.64%` | `0.9813` | `0.4805` | `0.6973` | `+3.64%` | `+0.44` | `+0.20` | `0.00` | `82.1%` (`+0.795`) | — |

- **Per-Year Sharpe (`25 bps`, `8/8` positive years for `T1`/`T2`/`T3`):**
  - `2019`: `T1=+1.998`, `T2=+1.948`, `T3=+1.976` (`SPY=+1.720`)
  - `2020`: `T1=+0.918`, `T2=+0.847`, `T3=+0.854` (`SPY=+0.601`)
  - `2021`: `T1=+1.695`, `T2=+1.738`, `T3=+1.751` (`SPY=+2.172`)
  - `2022`: `T1=+0.062`, `T2=+0.681`, `T3=+0.787` (`SPY=-0.751`)
  - `2023`: `T1=+0.206`, `T2=+0.282`, `T3=+0.287` (`SPY=+1.847`)
  - `2024`: `T1=+1.164`, `T2=+1.049`, `T3=+1.061` (`SPY=+1.882`)
  - `2025`: `T1=+0.970`, `T2=+0.942`, `T3=+0.878` (`SPY=+0.955`)
  - `2026`: `T1=+1.811`, `T2=+1.360`, `T3=+1.410` (`SPY=+0.622`)
- **`T3` `PortWatch-Leontief v5` Overlay Isolation:**
  - `T3 − T2`: **`+0.21%/yr` mean, `1.02%/yr` vol, `IR = +0.207`** — **helped in `7/8` years**, hurt only in `2025 (-0.064 SR)`.
  - `T3 − T1`: `-0.13%/yr` mean, `1.99%/yr` vol, `IR = -0.065` (`T2` regime scaling cut `2022` pain drastically but trimmed `2026` upside).
- **Verdict:** Solid, low-beta (`β=0.20`), all-weather strategy (`PSR=0.993`, `MaxDD=10.90%` vs `23.6%–33.7%`, `+6.15%/yr` CAPM alpha), **still honestly below** `SR >= 1.30` and `DSR(42) >= 0.95` over 8 years.

---

## 3. Pillar 4-B — `Leontief v5` Event-Overlap & Pre-Registration Check

- **Exact deterministic `physical_core` rule ([pillar4_regime_leontief.py](file:///home/alexr/Neton/pipeline/v5_ultra/pillar4_regime_leontief.py)):**
  - `source in {"primary_onset_exact_utc", "portwatch_structural_drop", "portwatch_disruption_db"}` AND `_map_shock_to_leontief_node(r) is not None` AND finite `fwd_5d` SPY-beta-adjusted returns across `>= 10` ETFs.
  - Across `2019–2026` (continuous unsplit window): `64` mapped `fwd_5d` events (`63` when split-bounded: `DEV=44, VAL=9, 2026=10` due to 1 boundary-censored shock).
- **Exact `10` `2026` `physical_core` shocks (`6` overlapping pairs with `gap <= 5` trading days!):**
  1. `2026-01-03` (`td=2026-01-05`) `CHOKE_PANAMA` `primary_onset_exact_utc` `IC=+0.349` `Q5-Q1=+493.4 bps` (`strike_07_venezuela_caracas`)
  2. `2026-01-10` (`td=2026-01-12`, `gap=5` **[OVERLAP]**) `CHOKE_HORMUZ` `primary_onset_exact_utc` `IC=+0.020` `-40.3 bps` (`strike_06_syria_hawkeye`)
  3. `2026-02-28` (`td=2026-03-02`, `gap=33`) `CHOKE_HORMUZ` `primary_onset_exact_utc` `IC=+0.427` `+1260.8 bps` (`strike_05_iran_epic_fury`)
  4. `2026-03-03` (`td=2026-03-03`, `gap=1` **[OVERLAP]**) `CHOKE_HORMUZ` `portwatch_disruption_db` `IC=+0.388` `+1032.4 bps` (`pw_disr_10000004`)
  5. `2026-03-10` (`td=2026-03-10`, `gap=5` **[OVERLAP]**) `CHOKE_HORMUZ` `portwatch_structural_drop` `IC=+0.385` `+930.2 bps` (`pw_drop_strait_of_hormuz_2026-03-04`)
  6. `2026-07-07` (`td=2026-07-07`, `gap=81`) `CHOKE_TAIWAN_STRAIT` `portwatch_disruption_db` `IC=-0.039` `-4.4 bps` (`pw_disr_1001279`)
  7. `2026-07-14` (`td=2026-07-14`, `gap=5` **[OVERLAP]**) `CHOKE_TAIWAN_STRAIT` `portwatch_structural_drop` `IC=+0.400` `+219.3 bps` (`pw_drop_taiwan_strait_2026-07-11`)
  8. `2026-07-15` (`td=2026-07-15`, `gap=1` **[OVERLAP]**) `CHOKE_HORMUZ` `primary_onset_exact_utc` `IC=+0.698` `+587.5 bps` (`strike_04_iran_tunb_july15`)
  9. `2026-07-17` (`td=2026-07-17`, `gap=2` **[OVERLAP]**) `CHOKE_HORMUZ` `primary_onset_exact_utc` `IC=+0.612` `+599.1 bps` (`strike_03_iran_july17`)
  10. `2026-07-25` (`td=2026-07-27`, `gap=6`) `CHOKE_HORMUZ` `primary_onset_exact_utc` `IC=+0.262` `+440.5 bps` (`strike_02_iran_july25`)
- **Non-Overlapping `Rank IC` (Strict Greedy Deduplication):**
  - `fwd_5d` `2019–2026` ALL (`n=64`): `IC=+0.1495`, `p=0.0015`, `Q5>Q1=70.3%`, `+204.8 bps`
  - **`fwd_5d` `2019–2026` NON-OVERLAPPING (`gap >= 5td`, `n=50`):** **`IC=+0.1231`, `p=0.0120`, `Q5>Q1=68.0% (34/50)`, `+190.3 bps`**
  - **`fwd_5d` `2026` NON-OVERLAPPING (`gap >= 5td`, `n=7`):** **`IC=+0.1835`, `p=0.0015`, `Q5>Q1=71.4% (5/7)`, `+471.3 bps`** (down honestly from overlapping `+0.2883`!)
  - `fwd_1d` `2019–2026` NON-OVERLAPPING (`gap >= 1td`, `n=63`): `IC=+0.0341`, `p=0.228`, `Q5>Q1=58.7%`, `+24.5 bps`

---

## 4. `adsb_tracks.py` Substring Bugfix (`C172` → `C17`)

- Replaced loose prefix tuple `_AIRLIFT_PREFIXES = ("C17", ...)` in [adsb_tracks.py](file:///home/alexr/Neton/pipeline/kinematics/adsb_tracks.py) with strictly anchored ICAO regex `_AIRLIFT_TYPE_RE` (`C17`, `C17A`, `C5`, `C5B`, `C5M`, `A124`, `AN124`, `IL76`, `IL76MD`, `IL76TD`, `A400`, `A400M`, `C130`, `C130H`, `C130J`, `C30J`, `C2`, `C390`, `KC390`, `Y20`, `AN12`, `AN26`) — civil lookalikes (`C172`, `C172S`, `C175`, `C177`, `C182`, `C130T`) are rejected.
- Added `include_domestic_conus: bool = False` to `detect_strategic_airbridge_surge` suppressing routine domestic CONUS hub traffic (`24..50N, -125..-66W`) unless explicitly opted in.
- Added regression suite [test_v5_1_adsb_type_matching.py](file:///home/alexr/Neton/tests/phase7_v5_ultra/test_v5_1_adsb_type_matching.py).

---

## 5. Formal v5.1 Component Dispositions (Zero Frozen Mutations)

| Component | v5.1 Disposition | Rationale |
| :--- | :--- | :--- |
| **`P1 T2` (`PortWatch`)** | `TUESDAY_PUBLISHED_NOWCAST_ONLY` | Real-time Tuesday `T_k` lag survives `DEV (-12.52%)` & `2026 (-31.21%)` but collapses on `VAL 2025 (+1.25%, p=0.662)`. |
| **`P2 T2` (`Volatility`)** | **`DEGRADED_KEEP_HAR_RV_ACI`** | Reversed vs `HAR-RV` on blind `2026` (`ΔR²=-0.0210, p=0.813`). Keep `HAR-RV` point model + causal vol-scaled `ACI` (`cov=0.7923, wR=1.044x`). |
| **`P3 T3` (`Multi-Factor`)** | `KEEP_SHADOW_LOW_BETA_BENCHMARK` | `8/8` positive years, `SR=+1.087`, `MaxDD=10.90%`, `PSR=0.9932`, `+6.15%/yr` α (`β=0.20`), `T3-T2 IR=+0.207`; below `SR>=1.30`/`DSR(42)>=0.95`. |
| **`P4-A` (`Pre-T0 Regime`)** | **`CLOSED_PRE_T0_BELOW_GDELT_Z30`** | `2026` primary `0/7 (0.0%, -14.29 pp vs B0)`, expanded `2/9 (22.2%, -22.22 pp vs B0)`. Closed. |
| **`P4-B` (`Leontief v5`)** | `KEEP_EXPLORATORY_NON_OVERLAP_IC_0_12` | Real zero-fit structural signal survives strict non-overlap (`n=50, IC=+0.1231, p=0.012, Q5>Q1=68.0%`), below `0.25` bar. |
