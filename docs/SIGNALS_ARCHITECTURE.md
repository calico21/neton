# Neton Signal Architecture

Single declarative source of truth (`pipeline/signals/`) enforcing a unified
`SignalReading` contract, strict bitemporal safety (`event_time <= t_v AND ingested_at <= t_k`),
and domain-level anti-double-counting vote aggregation.

## Package Layout

```text
pipeline/signals/
  contract.py     # Enums, SignalReading, DomainAssessment, DomainSpec, ConnectorSpec
  registry.py     # Single Source of Truth: DOMAIN_REGISTRY & CONNECTOR_REGISTRY
  baseline.py     # Shared z-score, spike ratio, warmup shrinkage, HOUR_OF_WEEK helper
  aggregator.py   # Anti-double-counting boundary (readings -> DomainAssessment)
  health.py       # Registry-driven core / context / gate / optional / planned audit
  connectors/
    _common.py    # Circuit breakers, cache helpers, parquet globbing, UTC utils
    air.py        # adsb_states, easa_czib, faa_kicz
    maritime.py   # ais_positions, digitraffic_ais, ofac_sdn
    ew_net.py     # gpsjam_h3 (Kp < 5.0 & n_obs >= 10), cyber_outages (IODA/BGP)
    sar.py        # cdse_sentinel1 (optional STAC hook)
    markets.py    # macro_vintages / polymarket (read-only corroborator)
    gates.py      # space_weather (NOAA SWPC Kp filter gate)
    context.py    # gdelt rhetoric & stand-down counter-indicators
```

## Domain Map

| Domain | Category | Max Votes | High Alert? | Current Connectors | Status |
|---|---|---:|---|---|---|
| `AIR` | `voting` | `1` | Yes | `adsb_states`, `easa_czib`, `faa_kicz` | Active (`WARMUP`/`LIVE`) |
| `MARITIME` | `voting` | `1` | Yes | `ais_positions`, `digitraffic_ais`, `ofac_sdn` | Active (`WARMUP`/`LIVE`) |
| `EW_NET` | `voting` | `1` | Yes | `gpsjam_h3`, `cyber_outages` | Active (`WARMUP`) |
| `SAR_OPTICAL` | `voting` | `1` | Yes | `cdse_sentinel1` (`is_optional=True`) | Optional (`AUTH_MISSING`) |
| `MARKETS_BEHAVIOR` | `voting` | `1` | No | `macro_vintages` (Polymarket v2) | Corroborator (`WARMUP`) |
| `ENERGY_THERMAL` | `planned` | `0` | No | — (`nasa_firms`, `entsog`, `gie_agsi_alsi`) | `NOT_CONFIGURED` |
| `LAND_LOGISTICS` | `planned` | `0` | No | — (`public_cams`, `deepstate`) | `NOT_CONFIGURED` |
| `INSTITUTIONAL` | `planned` | `0` | No | — (`embassy_advisories`, `opensanctions`) | `NOT_CONFIGURED` |
| `CONTEXT` | `context` | `0` | No | `gdelt` (`CONTEXT_ONLY`) | Cueing & `rhetoric_score` only |
| `ENVIRONMENTAL_GATE` | `gate` | `0` | No | `space_weather` (`FILTER_GATE`) | Filters `EW_NET` only |

## Anti-Double-Counting Rules

- Multiple sub-signals inside one domain (e.g., `EASA CZIB` + `FAA KICZ` + `CIVIL_AIR_AVOIDANCE`)
  increment `corroboration_count` on `AIR`, emitting **at most 1 vote** (`vote_weight=1`).
- `CONTEXT_ONLY` (`gdelt`) and `FILTER_GATE` (`space_weather`) never enter `voting_domains`
  and can never push `p_materialize > 0.35`.
- `ENERGY_THERMAL`, `LAND_LOGISTICS`, and `INSTITUTIONAL` are empty reserved slots
  (`enabled=False`, zero queries, zero synthetic readings).
- `cdse_sentinel1` is explicitly `is_optional=True` and never flips core pipeline health to failed.

## Adding a Future Connector (5-Step Checklist)

1. **Register** a `ConnectorSpec` in `pipeline/signals/registry.py` (`domain`, `role`, `cadence`,
   `is_optional`, `scheduler_job`, `min_baseline_days`, `ui_badge`, `module_name`).
2. **Implement** `evaluate_<connector>_readings(...) -> list[SignalReading]` under
   `pipeline/signals/connectors/<domain>.py` using `baseline.py` and strict
   `event_time <= t_v AND ingested_at <= t_k` filtering.
3. **Add tests** in `tests/phase4/test_signal_architecture.py` (or a dedicated test file)
   covering schema bounds, bitemporal zero-leakage, and vote collapsing.
4. **Verify guardrails**: run `ruff check`, `mypy`, and
   `pytest -v tests/phase4/test_signal_architecture.py tests/phase4/test_verdict_backtest.py`.
5. **Confirm UI renders dynamically**: verify `GET /api/sources` and `SourcesWorkspace`
   display the new connector automatically.

> **Rule:** Never edit `pipeline/verdict.py` internals or `TargetDossierCard.tsx` to add a new
> connector unless changing domain-level voting policy.
