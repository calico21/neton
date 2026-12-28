# Neton Bitemporal Verdict Backtest Report

- Generated: `2026-12-28T22:43:25.630569+00:00`
- Anchor: `2026-12-28T21:14:23.255396+00:00` | Horizon: `72h` | Samples: `88` (8 targets)
- Engine: `deterministic_fallback`

## Metrics

| Metric | Value |
|---|---|
| Brier (`p_materialize`) | `0.3838` |
| Log Loss (`p_materialize`) | `1.1397` |
| Brier (`p_noise_or_spin`) | `0.2819` |
| Log Loss (`p_noise_or_spin`) | `0.8083` |
| Lead-Time Bonus | `0.2976` |
| Spin/BS Rejection Score | `0.0` |
| False Alarms (`p>=0.60, y=0`) | `0` |

## Top Discrepancies

| Day | Target | Predicted Verdict | p_mat | Actual Outcome | Error Type |
|---|---|---|---:|---|---|
| T-1d | Havana FIR (MUFH) | No actionable anomaly detected in Havana FIR (MUFH) | 0.08 | CZIB+1; multi_domain(ADS-B/MIL,CONVERGENCE,CZIB/NOTAM) | `MISSED_EARLY` |
| T-1d | San Diego, California, Uni | No actionable anomaly detected in San Diego, California | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-1d | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-20h | Havana FIR (MUFH) | No actionable anomaly detected in Havana FIR (MUFH) | 0.08 | CZIB+1; multi_domain(ADS-B/MIL,CONVERGENCE,CZIB/NOTAM) | `MISSED_EARLY` |
| T-20h | San Diego, California, Uni | No actionable anomaly detected in San Diego, California | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-20h | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-2h | Iran & Strait of Hormuz | Elevated military air activity near Iran & Strait | 0.62 | multi_domain(ADS-B/MIL,CONVERGENCE) | `NARROW_HIT_EARLY` |
| T-1h | Iran & Strait of Hormuz | Elevated military air activity near Iran & Strait | 0.62 | multi_domain(ADS-B/MIL,CONVERGENCE) | `NARROW_HIT_EARLY` |
| T-4h | Iran & Strait of Hormuz | MIL air ops with GNSS jamming near Iran & Strait | 0.70 | multi_domain(ADS-B/MIL,CONVERGENCE,GPSJam/EW); high_alerts+9 | `NARROW_HIT_EARLY` |
| T-3h | Iran & Strait of Hormuz | MIL air ops with GNSS jamming near Iran & Strait | 0.70 | multi_domain(ADS-B/MIL,CONVERGENCE) | `NARROW_HIT_EARLY` |
| T-20h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST | 0.78 | multi_domain(CONVERGENCE,GPSJam/EW) | `NARROW_HIT_EARLY` |
| T-4h | San Diego, California, Uni | Elevated military air activity near San Diego, California | 0.46 | multi_domain(ADS-B/MIL,CONVERGENCE) | `CALIBRATED` |
| T-3h | San Diego, California, Uni | Elevated military air activity near San Diego, California | 0.46 | multi_domain(ADS-B/MIL,CONVERGENCE) | `CALIBRATED` |
| T-2h | San Diego, California, Uni | Elevated military air activity near San Diego, California | 0.46 | multi_domain(ADS-B/MIL,CONVERGENCE) | `CALIBRATED` |
| T-1h | San Diego, California, Uni | Elevated military air activity near San Diego, California | 0.46 | multi_domain(ADS-B/MIL,CONVERGENCE) | `CALIBRATED` |
