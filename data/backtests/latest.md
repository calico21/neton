# Neton Bitemporal Verdict Backtest Report

- Generated: `2026-12-28T20:07:56.446599+00:00`
- Anchor: `2026-12-28T20:05:53.999587+00:00` | Horizon: `72h` | Samples: `88` (8 targets)
- Engine: `deterministic_fallback`

## Metrics

| Metric | Value |
|---|---|
| Brier (`p_materialize`) | `0.2619` |
| Log Loss (`p_materialize`) | `0.8316` |
| Brier (`p_noise_or_spin`) | `0.1949` |
| Log Loss (`p_noise_or_spin`) | `0.5924` |
| Lead-Time Bonus | `0.6935` |
| Spin/BS Rejection Score | `0.0` |
| False Alarms (`p>=0.60, y=0`) | `0` |

## Top Discrepancies

| Day | Target | Predicted Verdict | p_mat | Actual Outcome | Error Type |
|---|---|---|---:|---|---|
| T-20h | Havana FIR (MUFH) | No actionable anomaly detected in Havana FIR (MUFH) | 0.08 | CZIB+1; multi_domain(ADS-B/MIL,CONVERGENCE,CZIB/NOTAM) | `MISSED_EARLY` |
| T-20h | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-4h | New York, United States | No actionable anomaly detected in New York, United | 0.08 | multi_domain(ADS-B/MIL,CONVERGENCE) | `MISSED_EARLY` |
| T-4h | Iran & Strait of Hormuz | MIL air ops with GNSS jamming near Iran & Strait | 0.70 | multi_domain(CONVERGENCE,GPSJam/EW); high_alerts+23 | `NARROW_HIT_EARLY` |
| T-3h | Iran & Strait of Hormuz | MIL air ops with GNSS jamming near Iran & Strait | 0.70 | multi_domain(CONVERGENCE,GPSJam/EW); high_alerts+13 | `NARROW_HIT_EARLY` |
| T-20h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST | 0.78 | multi_domain(CONVERGENCE,GPSJam/EW) | `NARROW_HIT_EARLY` |
| T-4h | GAZPROMNEFT NORDWEST (MMSI | Sanctioned vessel active near GAZPROMNEFT NORDWEST | 0.78 | multi_domain(CONVERGENCE,GPSJam/EW) | `NARROW_HIT_EARLY` |
| T-4h | Havana FIR (MUFH) | Active airspace restriction over Havana FIR (MUFH) | 0.80 | multi_domain(ADS-B/MIL,CONVERGENCE) | `NARROW_HIT_EARLY` |
| T-3h | Havana FIR (MUFH) | Active airspace restriction over Havana FIR (MUFH) | 0.80 | multi_domain(ADS-B/MIL,CONVERGENCE) | `NARROW_HIT_EARLY` |
| T-2h | Havana FIR (MUFH) | Active airspace restriction over Havana FIR (MUFH) | 0.80 | multi_domain(ADS-B/MIL,CONVERGENCE) | `NARROW_HIT_EARLY` |
| T-1h | Havana FIR (MUFH) | Active airspace restriction over Havana FIR (MUFH) | 0.80 | multi_domain(ADS-B/MIL,CONVERGENCE) | `NARROW_HIT_EARLY` |
| T-20h | Iran & Strait of Hormuz | Low-Kp GNSS interference cluster over Iran & Strait | 0.52 | multi_domain(ADS-B/MIL,CONVERGENCE,GPSJam/EW); high_alerts+26 | `CALIBRATED` |
| T-20h | Moscow, Moskva, Russia | Low-Kp GNSS interference cluster over Moscow, Moskva, Russia | 0.52 | high_alerts+18 | `CALIBRATED` |
| T-4h | Moscow, Moskva, Russia | Low-Kp GNSS interference cluster over Moscow, Moskva, Russia | 0.52 | high_alerts+10 | `CALIBRATED` |
| T-3d | GAZPROMNEFT NORDWEST (MMSI | No actionable anomaly detected in GAZPROMNEFT NORDWEST | 0.08 | OFAC+2; multi_domain(AIS/OFAC,CONVERGENCE,GPSJam/EW); high_alerts+5 | `COLD_START_MISS` |
