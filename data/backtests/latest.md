# Neton Bitemporal Verdict Backtest Report

- Generated: `2026-12-28T18:35:59.962312+00:00`
- Anchor: `2026-12-28T18:33:29.308433+00:00` | Horizon: `72h` | Samples: `88` (8 targets)
- Engine: `deterministic_fallback`

## Metrics

| Metric | Value |
|---|---|
| Brier (`p_materialize`) | `0.2431` |
| Log Loss (`p_materialize`) | `0.7222` |
| Brier (`p_noise_or_spin`) | `0.2496` |
| Log Loss (`p_noise_or_spin`) | `0.7203` |
| Lead-Time Bonus | `0.5883` |
| Spin/BS Rejection Score | `-0.77` |
| False Alarms (`p>=0.60, y=0`) | `4` |

## Top Discrepancies

| Day | Target | Predicted Verdict | p_mat | Actual Outcome | Error Type |
|---|---|---|---:|---|---|
| T-20h | Havana FIR (MUFH) | No actionable anomaly detected in Havana FIR (MUFH) | 0.08 | CZIB+1; multi_domain(ADS-B/MIL,CONVERGENCE,CZIB/NOTAM) | `MISSED_EARLY` |
| T-20h | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-4h | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-3h | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-2h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST (MMSI | 0.78 | no_escalation | `FALSE_ALARM` |
| T-1h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST (MMSI | 0.78 | no_escalation | `FALSE_ALARM` |
| T-4h | Havana FIR (MUFH) | Unverified narrative only in Havana FIR (MUFH) | 0.28 | CZIB+1; multi_domain(ADS-B/MIL,CONVERGENCE,CZIB/NOTAM) | `MISSED_EARLY` |
| T-1h | Iran & Strait of Hormuz | MIL air ops with GNSS jamming near Iran & Strait | 0.70 | no_escalation | `FALSE_ALARM` |
| T-1h | New York, United States | Elevated military air activity near New York, United | 0.62 | no_escalation | `FALSE_ALARM` |
| T-2h | Iran & Strait of Hormuz | MIL air ops with GNSS jamming near Iran & Strait | 0.70 | multi_domain(CONVERGENCE,GPSJam/EW); high_alerts+22 | `NARROW_HIT_EARLY` |
| T-20h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST (MMSI | 0.78 | multi_domain(CONVERGENCE,GPSJam/EW) | `NARROW_HIT_EARLY` |
| T-20h | Baltic & Nordic | Sanctioned vessel active near Baltic & Nordic | 0.78 | multi_domain(ADS-B/MIL,CONVERGENCE,GPSJam/EW); high_alerts+38 | `NARROW_HIT_EARLY` |
| T-4h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST (MMSI | 0.78 | multi_domain(CONVERGENCE,GPSJam/EW) | `NARROW_HIT_EARLY` |
| T-4h | Baltic & Nordic | Sanctioned vessel active near Baltic & Nordic | 0.78 | multi_domain(ADS-B/MIL,CONVERGENCE,GPSJam/EW); high_alerts+38 | `NARROW_HIT_EARLY` |
| T-3h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST (MMSI | 0.78 | multi_domain(CONVERGENCE,GPSJam/EW) | `NARROW_HIT_EARLY` |
