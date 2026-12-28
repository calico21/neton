# Neton Signal Architecture (v3)

Single declarative source of truth (`pipeline/signals/`) enforcing a unified
`SignalReading` contract, strict bitemporal safety (`event_time <= t_v AND ingested_at <= t_k`),
environmental false-positive scrubbing, domain-level anti-double-counting vote aggregation,
and deterministic causal sequence motifs.

## Package Layout

```text
pipeline/signals/
  contract.py      # Enums, SignalReading, DomainAssessment, DomainSpec, ConnectorSpec
  registry.py      # Single Source of Truth: DOMAIN_REGISTRY & CONNECTOR_REGISTRY
  baseline.py      # Shared z-score, spike ratio, warmup shrinkage, HOUR_OF_WEEK helper
  aggregator.py    # Anti-double-counting boundary + WEATHER_EXPLAINED air scrub
  motifs.py        # 5 deterministic bitemporal causal-sequence motifs (6h-48h)
  health.py        # Registry-driven core / context / gate / optional / planned audit
  connectors/
    _common.py        # Circuit breakers, cache R/W, parquet glob, DEAD_MANS_SWITCH
    air.py            # ADS-B roles (tanker/ISR, airlift, VIP STAND_DOWN), geometric NOTAM/CZIB/KICZ
    maritime.py       # Deep AIS semantics (dest, speed, draught, STS, aux), OFAC SDN, MARAD MSCI
    ew_net.py         # GPSJam H3 (Kp<5, n>=10), IODA/BGP, RIPEstat microstructure, RIPE Atlas
    geophysical.py    # USGS & EMSC FDSN shallow seismic / blast anomaly screening
    sar.py            # cdse_sentinel1 (optional STAC hook, AUTH_MISSING when OAuth unset)
    orbital.py        # celestrak_gp maneuver/element jumps (Space-Track hist AUTH_MISSING)
    markets.py        # Polymarket v2 prices + /v2/trades wallet HHI & sibling divergence
    gates.py          # NOAA SWPC Kp, METAR/SIGMET/Open-Meteo Marine wx, lunar illumination
    context.py        # GDELT anti-echo entropy/divergence & Wikimedia edit velocity (0 votes)
    energy_thermal.py # NASA FIRMS VIIRS parser (env-gated AUTH_MISSING)
    institutional.py  # US State RSS, UK FCDO JSON change_history, Spain Exteriores
    land_logistics.py # Tabular public-webcam queue schema (OPTIONAL_DISABLED)
```

## Domain Map

| Domain | Category | Max Votes | High Alert? | Connectors | 2026 Historical |
|---|---|---:|---|---|---|
| `AIR` | `voting` | `1` | Yes | `adsb_states`, `easa_czib`, `faa_kicz` | `MISSING_HISTORICAL` |
| `MARITIME` | `voting` | `1` | Yes | `ais_positions`, `digitraffic_ais`, `ofac_sdn`, `marad_msci` | `MISSING_HISTORICAL` |
| `EW_NET` | `voting` | `1` | Yes | `gpsjam_h3`, `cyber_outages`, `ripestat_bgp`, `ripe_atlas` | `RIPEstat AVAILABLE` |
| `GEOPHYSICAL` | `voting` | `1` | Yes | `usgs_fdsn` | `AVAILABLE` |
| `SAR_OPTICAL` | `voting` | `1` | Yes | `cdse_sentinel1` (`is_optional=True`) | `AUTH_MISSING` |
| `ORBITAL` | `voting` | `1` | No | `celestrak_gp` (`is_optional=True`) | `AUTH_MISSING` |
| `MARKETS_BEHAVIOR` | `voting` | `1` | No | `macro_vintages` (Polymarket v2) | `PARTIAL / MISSING` |
| `ENERGY_THERMAL` | `planned` | `0` | No | `nasa_firms` (env-gated) | `AUTH_MISSING` |
| `LAND_LOGISTICS` | `planned` | `0` | No | `land_queue_cams` (`OPTIONAL_DISABLED`) | `NOT_CONFIGURED` |
| `INSTITUTIONAL` | `planned` | `0` | No | `institutional_travel` (US State / UK FCDO) | `UK_FCDO_PARTIAL` |
| `CONTEXT` | `context` | `0` | No | `gdelt` (anti-echo), `wikimedia_revisions` | `AVAILABLE` |
| `ENVIRONMENTAL_GATE` | `gate` | `0` | No | `space_weather` (Kp), `metar_sigmet_wx` + lunar | `AVAILABLE` |

## Causal Sequence Motifs (`motifs.py`)

- `ESCALATION_CHAIN_AIR`: airspace/orbital shift → tanker/airlift → civil avoidance (unexplained by wx) → optional market confirm
- `ESCALATION_CHAIN_EW_NET`: BGP microstructure → GPSJam/DMS → IODA/DMS drop
- `MARITIME_CRISIS_CHAIN`: AIS dark/STS/DMS → OFAC convergence
- `GEOPHYSICAL_CORROBORATED`: shallow seismic/blast anomaly + non-echo GDELT or EW/AIR drop
- `STAND_DOWN_CHAIN`: GDELT echo + VIP mediation / diplo stand-down / market decoupling

## Anti-Double-Counting & Onboarding Rule

1. Register `ConnectorSpec` in `pipeline/signals/registry.py`.
2. Implement `SignalReading` producer in `pipeline/signals/connectors/<domain>.py` (`event_time <= t_v`, `ingested_at <= t_k`).
3. Add unit tests in `tests/phase4/test_signals_v3.py`.
4. Verify `ruff`, `mypy --strict`, and `pytest`.
5. Confirm UI renders dynamically via `GET /api/sources`.

> **Rule:** Never edit `verdict.py` or `TargetDossierCard.tsx` for a new connector unless changing domain voting policy.
