# Neton Bitemporal Verdict Backtest Report

- Generated: `2026-12-28T18:39:57.560703+00:00`
- Anchor: `2026-12-28T18:39:28.502666+00:00` | Horizon: `72h` | Samples: `88` (8 targets)
- Engine: `deterministic_fallback`

## Metrics

| Metric | Value |
|---|---|
| Brier (`p_materialize`) | `0.2547` |
| Log Loss (`p_materialize`) | `0.7903` |
| Brier (`p_noise_or_spin`) | `0.1825` |
| Log Loss (`p_noise_or_spin`) | `0.5588` |
| Lead-Time Bonus | `0.6128` |
| Spin/BS Rejection Score | `0.0` |
| False Alarms (`p>=0.60, y=0`) | `0` |

## Top Discrepancies

| Day | Target | Predicted Verdict | p_mat | Actual Outcome | Error Type |
|---|---|---|---:|---|---|
| T-20h | Havana FIR (MUFH) | No actionable anomaly detected in Havana FIR (MUFH) | 0.08 | CZIB+1; multi_domain(ADS-B/MIL,CONVERGENCE,CZIB/NOTAM) | `MISSED_EARLY` |
| T-20h | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-4h | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-3h | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-4h | Havana FIR (MUFH) | Unverified narrative only in Havana FIR (MUFH) | 0.28 | CZIB+1; multi_domain(ADS-B/MIL,CONVERGENCE,CZIB/NOTAM) | `MISSED_EARLY` |
| T-2h | Iran & Strait of Hormuz | MIL air ops with GNSS jamming near Iran & Strait | 0.70 | multi_domain(CONVERGENCE,GPSJam/EW); high_alerts+21 | `NARROW_HIT_EARLY` |
| T-20h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST | 0.78 | multi_domain(CONVERGENCE,GPSJam/EW) | `NARROW_HIT_EARLY` |
| T-20h | Baltic & Nordic | Sanctioned vessel active near Baltic & Nordic | 0.78 | multi_domain(ADS-B/MIL,CONVERGENCE,GPSJam/EW); high_alerts+38 | `NARROW_HIT_EARLY` |
| T-4h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST | 0.78 | multi_domain(CONVERGENCE,GPSJam/EW) | `NARROW_HIT_EARLY` |
| T-4h | Baltic & Nordic | Sanctioned vessel active near Baltic & Nordic | 0.78 | multi_domain(ADS-B/MIL,CONVERGENCE,GPSJam/EW); high_alerts+36 | `NARROW_HIT_EARLY` |
| T-3h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST | 0.78 | multi_domain(CONVERGENCE,GPSJam/EW) | `NARROW_HIT_EARLY` |
| T-3h | Baltic & Nordic | Sanctioned vessel active near Baltic & Nordic | 0.78 | multi_domain(ADS-B/MIL,CONVERGENCE,GPSJam/EW); high_alerts+35 | `NARROW_HIT_EARLY` |
| T-2h | Baltic & Nordic | Sanctioned vessel active near Baltic & Nordic | 0.78 | multi_domain(ADS-B/MIL,CONVERGENCE,GPSJam/EW); high_alerts+28 | `NARROW_HIT_EARLY` |
| T-1h | Baltic & Nordic | Sanctioned vessel active near Baltic & Nordic | 0.78 | multi_domain(ADS-B/MIL,CONVERGENCE) | `NARROW_HIT_EARLY` |
| T-3h | Havana FIR (MUFH) | Active airspace restriction over Havana FIR (MUFH) | 0.80 | multi_domain(ADS-B/MIL,CONVERGENCE) | `NARROW_HIT_EARLY` |
