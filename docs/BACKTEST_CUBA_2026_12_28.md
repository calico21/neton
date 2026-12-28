# Neton Historical Replay Backtest — Cuba Port Strike (`2026-12-20` to `2026-12-28`)

- **Reference strike time (`T_0`):** `2026-12-28T07:00:00Z`
- **Negative-control baseline:** `2026-12-20T00:00:00Z` – `2026-12-23T23:59:59Z`
- **Pre-strike buildup window:** `2026-12-24T00:00:00Z` – `2026-12-28T06:59:59Z`
- **Detector:** [`pipeline/iw_detector.py`](../pipeline/iw_detector.py) — strictly causal (`ts <= T_k`, rolling trailing baseline `ts < T_eval`, zero look-ahead).
- **Causality unit tests:** [`tests/backtests/test_cuba_replay_causality.py`](../tests/backtests/test_cuba_replay_causality.py) (`3/3 passed`).

---

## 1. Archive Reachability & Disk Hygiene

| Archive | Target Dates | Status | Footprint | Notes |
| --- | --- | --- | --- | --- |
| **Polymarket Data API v2** (`data-api.polymarket.com/v2/prices-history`) | `2026-12-20`–`2026-12-28T12:00Z` | **`LIVE_OK` (`HTTP 200`)** | `< 0.1 MB` | Legacy `clob.polymarket.com/prices-history` returned **`HTTP 410 Gone`** (migrated to Data API v2 `token_id` + `bucket_seconds`). Retrieved `204` hourly points (`us_strike_cuba_dec31`, `$11.55M` vol), `198` (`us_cuba_clash_2026`), `205` (`us_invade_cuba_2026`), plus `185` **5-min** points around `T_0`. |
| **GDELT 2.0 Events** (`data.gdeltproject.org/gdeltv2/`) | `2026-12-20`–`2026-12-28T11:00Z` | **`LIVE_OK` (`HTTP 200`)** | **`6.01 MB`** (`124/124` zips) | `2h` sampled baseline (`2026-12-20`–`2026-12-28T04:00Z`) + every `15-min` slice across `2026-12-28T05:00Z`–`11:00Z`. |
| **FAA ATCSCC Advisories** (`fly.faa.gov/adv/adv_otherdis`) | `2026-12-20`–`2026-12-28` | **`LIVE_OK` (`HTTP 200`)** | `< 4 MB` | Checked `advn=1..54` across 9 days (`481` valid advisories, `81` ZMA/special-ops hits). Note: `adv_list` returned HTML without inline `advn=` links. |
| **GPSJam Daily H3 r4 CSVs** (`gpsjam.org/data/`) | `2026-12-20`–`2026-12-27` | **`LIVE_OK` (`HTTP 200`)** | `~2.4 MB` | `2026-12-28` returned **`HTTP 404`** (daily aggregate not yet finalized). `0` elevated (`>= 10%`) cells in Cuba/Caribbean theater on all 8 days (`max_score = 0.001..0.011`). |
| **NOAA SWPC Planetary Kp** | `2026-12-21T03:00Z`–`2026-12-28T12:00Z` | **`LIVE_OK` (`HTTP 200`)** | `< 0.1 MB` | `61` 3-hour rows; peaked at **`Kp = 5.67`** on `2026-12-24` (`03:00Z`, `15:00Z`, `18:00Z` — geomagnetic suppression active). |
| **`adsblol/globe_history_2026`** (GitHub Releases) | `2026-12-20`–`2026-12-27` | **`SKIPPED_SIZE_CAP`** (`HTTP 200`) | `25.6 GB` total (not downloaded) | Releases `v2026.12.20`..`v2026.12.27-planes-readsb-prod-0` exist (`2.28–3.54 GB`/day). Skipped raw download to obey the `< 150 MB` disk bound; `tanker_surge_alert` and `fir_traffic_drop` were **not evaluated** on historical tracks (zero fabrication). |

---

## 2. Negative-Control False-Positive Rate (`2026-12-20` – `2026-12-23`)

| Rule | Control-Period Triggers (4 days) | Assessment |
| --- | --- | --- |
| `faa_special_ops_advisory` (`FCA022`, `MAPYL`/`GRATX`/`CNNOR`, `SPECIAL OPERATIONS`) | **`37` hits (`4/4` days = `100%` daily rate)** | **CHRONIC FALSE POSITIVE.** Fires **every single day (`9/9` days total)** — including Dec 20 `#07`/`#19`, Dec 21 `#10`/`#16`, Dec 22 `#02`. Must be **excluded** from I&W scoring until differentiated by route geometry / duration. |
| `crowd_odds_jump` (`>= +5pp` in `6h`) | **`2` hits** (`2026-12-23T21:00Z` window) | Low noise (`0.5/day`). |
| `narrative_surge` (`GDELT`, `z >= 3.0`, `uniq_dom >= 8`) | **`0` hits** | **Clean (`0%` control FP).** |
| `gpsjam` (`score >= 0.10`, Cuba theater) | **`0` hits** | **Clean (`0%` control FP; note `Kp = 5.67` on Dec 24).** |
| `tanker_surge_alert` / `fir_traffic_drop` | N/A (`SKIPPED_SIZE_CAP`) | Not evaluated due to `25.6 GB` archive size cap. |

> **Key lesson:** Without the negative-control baseline, `ATCSCC ADVZY 019 (12/26/2026)` *"IMPLEMENTED DUE TO SPECIAL OPERATIONS"* would have looked like a smoking-gun precursor. Running Dec 20–23 proved `FCA022` is routine daily Miami traffic management.

---

## 3. Causal Detection Timeline (`Δ = T_detect - 2026-12-28T07:00:00Z`)

| Timestamp (UTC) | `Δ vs T_0` | Rule / Source | Evidence |
| --- | --- | --- | --- |
| `2026-12-24 03:00–18:00Z` | `-100h..-85h` | `noaa_swpc` (`Kp = 5.33–5.67`) | Geomagnetic storm window (suppresses EW alerts). |
| `2026-12-25T17:00Z` | **`-62.0h`** | `crowd_odds_jump` (`us_cuba_clash_2026`) | `5.2% -> 10.9%` (`+5.7pp` in `<= 6h`). |
| `2026-12-25T21:00Z` | **`-58.0h`** | `crowd_odds_jump` (`us_strike_cuba_dec31`) | `7.8% -> 14.0%` (`+6.2pp` in `<= 6h`). |
| `2026-12-26T13:00Z` | **`-42.0h`** | Polymarket peak (`us_strike_cuba_dec31`) | Hit **`41.3%`** before retreating to `~11–13%` by Dec 28. |
| `2026-12-27T00:00Z` | **`-31.0h`** | `narrative_surge` (`GDELT`) | `strike_kw=73`, `uniq_dom=8` vs trailing `7.9` (**`z=4.67`**). |
| `2026-12-27T00:00Z` | **`-31.0h`** | **Composite `ELEVATED_WATCH`** (clean, excl. FAA FP) | `2` independent domains within `24h`: `('crowd_odds', 'narrative')`. |
| `2026-12-28T00:00Z` | **`-7.0h`** | `narrative_surge` (`GDELT`) | `strike_kw=107`, `uniq_dom=12` vs trailing `12.5` (**`z=4.42`**). |
| `2026-12-28T07:00Z` | `0m` | **`T_0` (Strike)** | Polymarket `us_strike_cuba_dec31_5m` at `12.70%` (`07:05Z`: `12.85%`). |
| `2026-12-28T07:10Z` | **`+10m`** | `crowd_odds_jump` (`5-min` Polymarket) | **`12.85% -> 97.75%`** vertical cliff (`07:15Z`: `99.30%`, `07:45Z`: `99.95%`). |
| `2026-12-28T08:00Z` | **`+60m`** | First GDELT raw confirmation batch | `56` strike events, `11` unique domains — `dw.com/en/trump-says-us-military-launched-strike-on-cuba`. |
| `2026-12-28T08:15Z` | **`+75m`** | `narrative_surge` (`GDELT 15-min` rule) | `140` strike events, **`22` unique domains**, **`z=4.90`** — `cbsnews.com/news/cuba-us-military-strikes/`. |

---

## 4. Direct Answers to the 3 Backtest Questions

1. **First genuine precursor detected (before `07:00Z`, excl. chronic FAA FP):**
   - **`crowd_odds_jump`** on `us_cuba_clash_2026` at **`2026-12-25T17:00Z` (`-62.0 hours` before `T_0`)**, and `us_strike_cuba_dec31` at **`2026-12-25T21:00Z` (`-58.0 hours`)**.
   - First **non-market** OSINT precursor: **`narrative_surge` (`GDELT`)** at **`2026-12-27T00:00Z` (`-31.0 hours`)**, repeating at **`2026-12-28T00:00Z` (`-7.0 hours`)**.
2. **First confirmation of the strike itself (after `07:00Z`):**
   - **Polymarket 5-min odds:** **`+10 minutes`** (`2026-12-28T07:10Z`, `12.85% -> 97.75%`).
   - **GDELT 2.0 15-min export (raw batch):** **`+60 minutes`** (`2026-12-28T08:00Z`, `dw.com`).
   - **GDELT 2.0 `narrative_surge` rule trigger:** **`+75 minutes`** (`2026-12-28T08:15Z`, `cbsnews.com`, `22` domains, `z=4.90`).
3. **Would composite I&W have reached `HIGH_ALERT` before `07:00Z`?**
   - **Honestly: NO (with clean signals).** Excluding the chronic daily `FCA022` false positive (`37/37` routine hits in Dec 20–23), Neton reached **`ELEVATED_WATCH` (`2/3` domains: `crowd_odds` + `narrative`) at `-31.0h` (`2026-12-27T00:00Z`)**, **not `HIGH_ALERT` (`3` domains)**.
   - Achieving a legitimate `HIGH_ALERT` before `T_0` requires adding the 3rd independent physical domain (`aviation_mil` tanker surge or `aviation_civil` `MUFH` traffic drop via live continuous collection going forward, avoiding `25.6 GB` retroactive tarballs).
   - *(Naively keeping uncalibrated `faa_special_ops_advisory` triggers `HIGH_ALERT` at `-31.0h`, but only by polluting the composite score with a `100%` daily false-positive channel — rejected.)*
