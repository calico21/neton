"""Permanent anti-sprawl & anti-double-counting architecture tests for `pipeline/signals/`."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from pipeline.signals.aggregator import aggregate_signals
from pipeline.signals.baseline import (
    apply_warmup_shrinkage,
    compute_hour_of_week_baseline,
    select_baseline_mode,
)
from pipeline.signals.connectors.air import compute_airspace_closure_compound
from pipeline.signals.connectors.sar import build_cdse_status_reading
from pipeline.signals.contract import (
    BaselineMode,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)
from pipeline.signals.health import build_sources_domain_payload
from pipeline.signals.registry import (
    CONNECTOR_REGISTRY,
    DOMAIN_BY_ID,
    DOMAIN_REGISTRY,
    list_planned_domains,
    validate_scheduler_jobs,
)
from pipeline.verdict import VerdictModel, apply_verdict_guardrails

CONNECTORS_DIR = Path(__file__).resolve().parents[2] / "pipeline" / "signals" / "connectors"


def test_every_connector_module_is_registered() -> None:
    """No orphan connector modules outside `registry.py`."""
    disk_modules = {
        p.stem
        for p in CONNECTORS_DIR.glob("*.py")
        if not p.name.startswith("_") and p.stem != "__init__"
    }
    registered_modules = {spec.module_name for spec in CONNECTOR_REGISTRY}
    assert disk_modules, "Expected connector modules in pipeline/signals/connectors/"
    missing = disk_modules - registered_modules
    assert not missing, f"Unregistered connector modules: {sorted(missing)}"

    # Every connector points to a declared domain
    for spec in CONNECTOR_REGISTRY:
        assert spec.domain in DOMAIN_BY_ID
        assert spec.circuit_breaker_threshold >= 1


def test_scheduler_jobs_declared_in_registry_cover_enabled_connectors() -> None:
    """Every enabled connector declaring a `scheduler_job` maps to a known scheduler job."""
    from pipeline.scheduler import _build_jobs

    class _Dummy:
        pass

    from unittest.mock import MagicMock

    dummy_aoi = MagicMock()
    dummy_aoi.model_copy.return_value = dummy_aoi
    jobs = _build_jobs(
        dsn="postgresql://unused",
        bronze=_Dummy(),  # type: ignore[arg-type]
        silver=_Dummy(),  # type: ignore[arg-type]
        gib=dummy_aoi,
        baltic=dummy_aoi,
        cuba=dummy_aoi,
    )
    res = validate_scheduler_jobs({j.source_id for j in jobs})
    assert res["missing_jobs"] == [], f"Missing scheduler jobs: {res}"
    assert res["unscheduled_connectors"] == [], f"Unscheduled connectors: {res}"


def test_signal_reading_schema_bounds() -> None:
    """`SignalReading` enforces `[0.0, 1.0]` anomaly_score and `baseline_days >= 0`."""
    now = datetime.now(UTC)
    ok = SignalReading(
        connector_id="adsb_states",
        domain=DomainId.AIR,
        sub_signal="tanker_isr_surge",
        cadence=Cadence.FAST_2_12H,
        role=SignalRole.PRIMARY_VOTE,
        anomaly_score=0.72,
        baseline_days=2.5,
        direction=Direction.ESCALATING,
        status=ConnectorStatus.WARMUP,
        event_time=now - timedelta(minutes=5),
        ingested_at=now,
    )
    assert 0.0 <= ok.anomaly_score <= 1.0
    assert ok.baseline_days >= 0.0
    assert ok.event_time is not None and ok.ingested_at is not None
    assert ok.event_time <= ok.ingested_at

    with pytest.raises(ValidationError):
        SignalReading(
            connector_id="adsb_states",
            domain=DomainId.AIR,
            sub_signal="bad_high",
            cadence=Cadence.FAST_2_12H,
            role=SignalRole.PRIMARY_VOTE,
            anomaly_score=1.25,
            status=ConnectorStatus.LIVE,
        )
    with pytest.raises(ValidationError):
        SignalReading(
            connector_id="adsb_states",
            domain=DomainId.AIR,
            sub_signal="bad_neg_days",
            cadence=Cadence.FAST_2_12H,
            role=SignalRole.PRIMARY_VOTE,
            baseline_days=-1.0,
            status=ConnectorStatus.LIVE,
        )


def test_context_and_filter_gate_never_vote_or_exceed_035() -> None:
    """`CONTEXT_ONLY` (`GDELT`) and `FILTER_GATE` (`space_weather`) emit 0 physical votes."""
    now = datetime.now(UTC)
    readings = [
        SignalReading(
            connector_id="gdelt",
            domain=DomainId.CONTEXT,
            sub_signal="gdelt_rhetoric_clusters",
            cadence=Cadence.CONTINUOUS_CONTEXT,
            role=SignalRole.CONTEXT_ONLY,
            value=12.0,
            anomaly_score=0.98,
            direction=Direction.ESCALATING,
            status=ConnectorStatus.LIVE,
            event_time=now,
            ingested_at=now,
            evidence_ids=["ev:gdelt-1"],
        ),
        SignalReading(
            connector_id="space_weather",
            domain=DomainId.ENVIRONMENTAL_GATE,
            sub_signal="kp_geomagnetic_gate",
            cadence=Cadence.FILTER_GATE,
            role=SignalRole.FILTER_GATE,
            value=6.5,
            anomaly_score=0.72,
            direction=Direction.ESCALATING,
            status=ConnectorStatus.LIVE,
            event_time=now,
            ingested_at=now,
        ),
    ]
    agg = aggregate_signals(readings)
    assert agg.voting_domains == []
    assert agg.active_physical_domain_ids == []
    assert len(agg.context_signals) == 1
    assert "space_weather" in agg.gate_status

    raw = VerdictModel(
        verdict="High escalation rhetoric without physical action",
        category="MIL_ACTIVITY",
        signal_vs_noise="CONFIRMED_PHYSICAL",
        predicted_next="Unlikely to materialize without physical corroboration",
        p_materialize=0.91,
        p_noise_or_spin=0.05,
        evidence_ids=["ev:gdelt-1"],
    )
    checked, flags = apply_verdict_guardrails(
        raw,
        {
            "physical_signals": [],
            "active_physical_families": agg.active_physical_domain_ids,
            "counter_indicators": [],
        },
        {"ev:gdelt-1"},
    )
    assert checked.p_materialize <= 0.35
    assert checked.signal_vs_noise == "NARRATIVE_ONLY"
    assert "and_gate_0_families_cap_035" in flags


def test_air_sub_signals_collapse_to_single_vote_anti_double_counting() -> None:
    """`EASA CZIB` + `FAA KICZ` + `CIVIL_AIR_AVOIDANCE` collapse to at most 1 `AIR` vote."""
    now = datetime.now(UTC)
    readings = [
        SignalReading(
            connector_id="adsb_states",
            domain=DomainId.AIR,
            sub_signal="civil_air_avoidance",
            cadence=Cadence.FAST_2_12H,
            role=SignalRole.CORROBORATOR,
            anomaly_score=0.75,
            direction=Direction.ESCALATING,
            status=ConnectorStatus.WARMUP,
            event_time=now,
            ingested_at=now,
            evidence_ids=["adsb:civil_drop:70pct"],
        ),
        SignalReading(
            connector_id="easa_czib",
            domain=DomainId.AIR,
            sub_signal="easa_czib_advisory",
            cadence=Cadence.MEDIUM_6_24H,
            role=SignalRole.CORROBORATOR,
            anomaly_score=0.80,
            direction=Direction.ESCALATING,
            status=ConnectorStatus.LIVE,
            event_time=now,
            ingested_at=now,
            evidence_ids=["feed:easa:czib:1"],
        ),
        SignalReading(
            connector_id="faa_kicz",
            domain=DomainId.AIR,
            sub_signal="faa_kicz_restriction",
            cadence=Cadence.MEDIUM_6_24H,
            role=SignalRole.CORROBORATOR,
            anomaly_score=0.80,
            direction=Direction.ESCALATING,
            status=ConnectorStatus.LIVE,
            event_time=now,
            ingested_at=now,
            evidence_ids=["faa:kicz:MUFH"],
        ),
    ]
    agg = aggregate_signals(readings)
    assert len(agg.voting_domains) == 1
    air = agg.voting_domains[0]
    assert air.domain == DomainId.AIR
    assert air.vote_weight == 1
    assert air.active_vote is True
    assert air.corroboration_count == 3
    assert agg.active_physical_domain_ids == ["AIR"]
    assert agg.compound_airspace_closure is True

    # EW_GNSS_CLEAN + IODA/BGP inside EW_NET also collapse to 1 vote
    ew_agg = aggregate_signals(
        [
            SignalReading(
                connector_id="gpsjam_h3",
                domain=DomainId.EW_NET,
                sub_signal="gpsjam_clean_cluster",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.PRIMARY_VOTE,
                anomaly_score=0.60,
                direction=Direction.ESCALATING,
                status=ConnectorStatus.WARMUP,
            ),
            SignalReading(
                connector_id="cyber_outages",
                domain=DomainId.EW_NET,
                sub_signal="ioda_bgp_outage",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.PRIMARY_VOTE,
                anomaly_score=0.75,
                direction=Direction.ESCALATING,
                status=ConnectorStatus.WARMUP,
            ),
        ]
    )
    assert len(ew_agg.voting_domains) == 1
    assert ew_agg.voting_domains[0].vote_weight == 1
    assert ew_agg.voting_domains[0].corroboration_count == 2
    assert ew_agg.active_physical_domain_ids == ["EW_NET"]


def test_planned_domains_emit_zero_votes_and_zero_readings() -> None:
    """Planned slots stay empty; `ENERGY_THERMAL` & `SAR_OPTICAL` stay at max_votes=1."""
    planned = {d.domain for d in list_planned_domains()}
    assert planned == {
        DomainId.LAND_LOGISTICS,
        DomainId.INSTITUTIONAL,
    }
    for dspec in DOMAIN_REGISTRY:
        if dspec.domain in planned:
            assert dspec.enabled is False
            assert dspec.max_votes == 0
            assert dspec.can_trigger_high_alert is False
        elif dspec.domain in (DomainId.ENERGY_THERMAL, DomainId.SAR_OPTICAL):
            assert dspec.max_votes == 1
        elif dspec.domain == DomainId.ENVIRONMENTAL_GATE:
            assert dspec.max_votes == 0

    # Even if an erroneous reading were passed for a planned domain, aggregator drops it
    agg = aggregate_signals(
        [
            SignalReading(
                connector_id="fake_land",
                domain=DomainId.LAND_LOGISTICS,
                sub_signal="should_drop",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.PRIMARY_VOTE,
                anomaly_score=0.95,
                direction=Direction.ESCALATING,
                status=ConnectorStatus.NOT_CONFIGURED,
            )
        ]
    )
    assert agg.voting_domains == []
    assert agg.active_physical_domain_ids == []


def test_optional_cdse_missing_auth_does_not_fail_core_health(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Missing CDSE OAuth marks `cdse_sentinel1` optional `AUTH_MISSING`, outside `core_health`."""
    monkeypatch.delenv("CDSE_CLIENT_ID", raising=False)
    monkeypatch.delenv("CDSE_CLIENT_SECRET", raising=False)
    rd = build_cdse_status_reading()
    assert rd.is_optional is True
    assert rd.status == ConnectorStatus.AUTH_MISSING
    assert rd.domain == DomainId.SAR_OPTICAL

    payload = build_sources_domain_payload(
        None,  # type: ignore[arg-type]
        silver_dir=Path("/tmp/nonexistent_neton_silver_test"),
    )
    core_ids = {c["connector"] for c in payload["core_health"]}
    opt_ids = {c["connector"] for c in payload["optional_connectors"]}
    gate_ids = {c["connector"] for c in payload["gates"]}
    assert "cdse_sentinel1" in opt_ids
    assert "cdse_sentinel1" not in core_ids
    assert "space_weather" in gate_ids
    assert "space_weather" not in core_ids


def test_faa_kicz_bitemporal_snapshot_guard_prevents_leak(tmp_path: Path) -> None:
    """A live `faa_kicz.json` snapshot MUST NOT leak into historical `t_k < fetched_at`."""
    now = datetime(2026, 12, 28, 20, 0, tzinfo=UTC)
    past_tk = now - timedelta(days=2)
    (tmp_path / "faa_kicz.json").write_text(
        json.dumps(
            {
                "status": "OK",
                "fetched_at": now.isoformat(),
                "fir_mentions": ["MUFH"],
            }
        ),
        encoding="utf-8",
    )

    class _FakeCur:
        def __enter__(self) -> _FakeCur:
            return self

        def __exit__(self, *_a: Any) -> None:
            return None

        def execute(self, *_a: Any, **_kw: Any) -> None:
            return None

        def fetchall(self) -> list[tuple[Any, ...]]:
            return []

    class _FakeConn:
        def cursor(self) -> _FakeCur:
            return _FakeCur()

    past_res = compute_airspace_closure_compound(
        _FakeConn(),  # type: ignore[arg-type]
        fir_codes=["MUFH"],
        civil_avoidance_flagged=True,
        t_v=past_tk,
        t_k=past_tk,
        cache_dir=tmp_path,
        allow_network=False,
    )
    assert past_res["kicz_firs"] == []
    assert past_res["compound_closure_confirmed"] is False

    now_res = compute_airspace_closure_compound(
        _FakeConn(),  # type: ignore[arg-type]
        fir_codes=["MUFH"],
        civil_avoidance_flagged=True,
        t_v=now,
        t_k=now,
        cache_dir=tmp_path,
        allow_network=False,
    )
    assert now_res["kicz_firs"] == ["MUFH"]
    assert now_res["compound_closure_confirmed"] is True


def test_baseline_helper_hour_of_week_transition() -> None:
    """Baseline mode switches to `HOUR_OF_WEEK` only at `>= 14.0` baseline days."""
    assert select_baseline_mode(0.9) == BaselineMode.WARMUP_SHRINK
    assert select_baseline_mode(6.0) == BaselineMode.FLAT_14D
    assert select_baseline_mode(14.0) == BaselineMode.HOUR_OF_WEEK
    assert apply_warmup_shrinkage(3.0, 0.0) == 1.0

    t0 = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    samples = [(t0 - timedelta(days=7 * i), float(10 + i)) for i in range(1, 4)]
    mean, std, mode = compute_hour_of_week_baseline(samples, t0, baseline_days=21.0)
    assert mode == BaselineMode.HOUR_OF_WEEK
    assert mean == 12.0
    assert std >= 1.0
