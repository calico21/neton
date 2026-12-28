# Neton Historical 2026 Head-to-Head Model Comparison (14-Day Baseline)

- Generated: `2026-12-28T19:27:48.741788+00:00`
- Lookback baseline: `14 days` (`T-5d` has ~9d prior baseline vs. prior 2d floor)
- Cases: `14` (`7` confirmed strikes, `7` postponed/cancelled deadlines)
- Checkpoints: `deterministic_fallback` = 8 (`T-5d..T0`); LLMs = 4 (`T-1d, T-3d, T-6h, T0`)
- Prompts: `strict_production` enforces `p_materialize <= 0.35` when physical empty; `narrative_only_ablation` uses dedicated uncapped prompt (zero hindsight labels).

## Calibration & FPR Head-to-Head

| Engine | Mode | N | Brier (mat) | LogLoss (mat) | Brier (noise) | LogLoss (noise) | FPR >=0.40 | FPR >=0.60 |
|---|---|---:|---:|---:|---:|---:|---:|---:|
| `deterministic_fallback` | `strict_production` | 112 | `0.3077` | `0.8368` | `0.298` | `0.8167` | 0/7 (0.0%) | 0/7 (0.0%) |
| `deterministic_fallback` | `narrative_only_ablation` | 112 | `0.298` | `0.8167` | `0.298` | `0.8167` | 1/7 (14.3%) | 0/7 (0.0%) |
| `qwen2.5-coder:7b` | `strict_production` | 56 | `0.4496` | `1.5059` | `0.4496` | `1.5059` | 0/7 (0.0%) | 0/7 (0.0%) |
| `qwen2.5-coder:7b` | `narrative_only_ablation` | 56 | `0.4496` | `1.5059` | `0.4496` | `1.5059` | 0/7 (0.0%) | 0/7 (0.0%) |
| `qwen3.5:9b-q4_K_M` | `strict_production` | 56 | `0.303` | `0.8227` | `0.3355` | `0.8847` | 0/7 (0.0%) | 0/7 (0.0%) |
| `qwen3.5:9b-q4_K_M` | `narrative_only_ablation` | 56 | `0.3295` | `0.8773` | `0.3355` | `0.8847` | 7/7 (100.0%) | 7/7 (100.0%) |

## Reliability & Latency

| Engine | Calls | Fallbacks | Invalid Evidence IDs | Avg Latency (s) |
|---|---:|---:|---:|---:|
| `deterministic_fallback` | 0 | 0 (0.0%) | 0 (0.0%) | 0.00 |
| `qwen2.5-coder:7b` | 56 | 0 (0.0%) | 0 (0.0%) | 7.39 |
| `qwen3.5:9b-q4_K_M` | 56 | 0 (0.0%) | 0 (0.0%) | 9.43 |

## Per-Case Strike Lead Times (`narrative_only_ablation`)

| Strike Case | deterministic_fallback >=0.40 / >=0.60 (max) | qwen2.5-coder:7b >=0.40 / >=0.60 (max) | qwen3.5:9b-q4_K_M >=0.40 / >=0.60 (max) |
|---|---|---|---|
| Cuba (Port of Havana) | T-6h / — (0.51) | — / — (0.05) | T0 / T0 (0.62) |
| Iran (Military Facilities, Jul 25-26) | — / — (0.32) | — / — (0.05) | T-3d / T0 (0.62) |
| Iran (CENTCOM Night 6, Jul 17) | — / — (0.35) | — / — (0.05) | T-3d / T-3d (0.62) |
| Iran (Greater Tunb Island, Jul 15) | T-2d / T-2d (0.62) | — / — (0.05) | T-1d / T-1d (0.78) |
| Iran (Op Epic Fury, Feb 28) | — / — (0.30) | — / — (0.05) | T-3d / T0 (0.62) |
| Syria (Op Hawkeye Strike, Jan 10) | — / — (0.29) | — / — (0.15) | T-3d / T-3d (0.62) |
| Venezuela (Op Absolute Resolve, Jan 3) | — / — (0.36) | — / — (0.05) | T-6h / T0 (0.62) |
