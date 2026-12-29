"""Unit tests for Neton v3 signal intelligence modules, gates, motifs & zero-lookahead."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pipeline.signals.aggregator import aggregate_signals
from pipeline.signals.baseline import (
    BaselineMode,
    compute_hour_of_week_baseline,
    compute_z_score,
)
from pipeline.signals.connectors._common import evaluate_dead_mans_switch
from pipeline.signals.connectors.air import (
    classify_aircraft_role,
    parse_airspace_notice_geometry,
)
from pipeline.signals.connectors.context import (
    build_wikimedia_context_reading,
    compute_gdelt_anti_echo_metrics,
    compute_wikimedia_burst_metrics,
)
from pipeline.signals.connectors.energy_thermal import parse_firms_viirs_csv
from pipeline.signals.connectors.ew_net import score_bgp_microstructure
from pipeline.signals.connectors.gates import (
    build_weather_gate_reading,
    compute_lunar_illumination,
    compute_weather_viability,
)
from pipeline.signals.connectors.geophysical import classify_seismic_event
from pipeline.signals.connectors.institutional import (
    detect_coordinated_upgrades,
    parse_us_state_rss,
)
from pipeline.signals.connectors.land_logistics import (
    TabularQueueObservation,
    evaluate_queue_observations,
)
from pipeline.signals.connectors.maritime import analyze_ais_semantics
from pipeline.signals.connectors.markets import compute_trade_microstructure
from pipeline.signals.connectors.orbital import detect_orbital_element_jumps
from pipeline.signals.contract import (
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)
from pipeline.signals.motifs import detect_sequence_motifs


def test_gdelt_anti_echo_entropy_and_divergence() -> None:
    # Low-entropy echo: 8 rows from same domain & cluster
    echo_rows = [
        {
            "id": f"e{i}",
            "source_domain": "wire.example",
            "cluster_key": "same_cluster",
            "event_root_code": "13",
            "avg_tone": -5.0,
            "actor1_code": "USA",
            "published_at": "2026-03-23T10:00:00Z",
        }
        for i in range(8)
    ]
    echo_m = compute_gdelt_anti_echo_metrics(
        echo_rows,
        recent_24h=echo_rows,
        baseline_prior=[{"source_domain": "wire.example", "published_at": "2026-03-20T00:00:00Z"}],
        country_codes=["IR"],
        spike_ratio=2.4,
    )
    assert echo_m["echo_flag"] is True
    assert echo_m["organic_signal_flag"] is False
    assert echo_m["domain_entropy_norm"] == 0.0

    # High-entropy organic emergence with regional/global divergence
    org_rows = [
        {
            "id": f"o{i}",
            "source_domain": f"news{i}.{'ir' if i < 2 else 'org'}",
            "cluster_key": f"cl_{i}",
            "event_root_code": "19" if i < 2 else "13",
            "avg_tone": -8.0 if i < 2 else -2.0,
            "actor1_code": "IRN" if i < 2 else "GBR",
            "published_at": "2026-02-28T05:00:00Z",
        }
        for i in range(8)
    ]
    org_m = compute_gdelt_anti_echo_metrics(
        org_rows,
        recent_24h=org_rows,
        baseline_prior=[{"source_domain": "old.com", "published_at": "2026-02-20T00:00:00Z"}],
        country_codes=["IR"],
        spike_ratio=2.1,
    )
    assert org_m["echo_flag"] is False
    assert org_m["organic_signal_flag"] is True
    assert org_m["local_event_count"] == 2
    assert org_m["local_vs_global_action_delta"] > 0.5


def test_ais_deep_semantics_and_adsb_roles() -> None:
    t0 = datetime(2026, 12, 28, 10, 0, tzinfo=UTC)
    ais_rows = [
        {
            "mmsi": "111",
            "event_time": t0,
            "lat": 26.5,
            "lon": 56.2,
            "sog_kn": 1.0,
            "destination": "FOR ORDERS",
            "draught_m": 8.0,
            "ship_type": 33,
        },
        {
            "mmsi": "111",
            "event_time": t0 + timedelta(hours=3),
            "lat": 26.5005,
            "lon": 56.2005,
            "sog_kn": 14.5,
            "destination": "FUJAIRAH",
            "draught_m": 10.2,
            "ship_type": 33,
        },
        {
            "mmsi": "222",
            "event_time": t0,
            "lat": 26.5002,
            "lon": 56.2002,
            "sog_kn": 0.5,
            "ship_type": 31,
        },
        {
            "mmsi": "222",
            "event_time": t0 + timedelta(hours=3),
            "lat": 26.5003,
            "lon": 56.2003,
            "sog_kn": 0.4,
            "ship_type": 31,
        },
    ]
    sem = analyze_ais_semantics(ais_rows)
    assert sem["dest_anomalies"] == 1
    assert sem["dest_rewrites"] == 1
    assert sem["sprint_escapes"] == 1
    assert sem["draught_jumps"] == 1
    assert sem["sts_clusters"] == 1
    assert sem["aux_cable_vessels"] == 1
    assert sem["aux_tug_vessels"] == 1

    # ADS-B roles & VIP mediation STAND_DOWN
    assert classify_aircraft_role("KC135", "GOLD21", is_military=True) == "TANKER_ISR"
    assert classify_aircraft_role("C17", "RCH445", is_military=True) == "HEAVY_AIRLIFT_SURGE"
    assert classify_aircraft_role("GLF5", "SAM123", is_military=True) == "VIP_GOV_MEDIATION"
    assert classify_aircraft_role("B738", "UAL100", is_military=False) == "CIVIL"

    geom = parse_airspace_notice_geometry(
        "RESTRICTED SFC-FL240 FROM 2026-12-28T06:00Z TO 2026-12-29T18:00Z "
        "N231200W0822000 N231500W0821000"
    )
    assert geom["altitude_band"] == "SFC-FL240"
    assert geom["operational_tightness"] == "TIGHT_WINDOW"
    assert geom["polygon_point_count"] == 2


def test_weather_explained_scrub_and_lunar_illumination() -> None:
    # Known full moon ~ 2026-01-03, new moon ~ 2026-01-18
    full_m = compute_lunar_illumination(datetime(2026, 1, 3, 10, 0, tzinfo=UTC))
    new_m = compute_lunar_illumination(datetime(2026, 1, 18, 19, 0, tzinfo=UTC))
    assert full_m["illumination"] > 0.92
    assert full_m["visibility_class"] == "FULL_MOON"
    assert new_m["illumination"] < 0.08
    assert new_m["visibility_class"] == "DARK_NIGHT_FAVORABLE"

    wx_bad = compute_weather_viability(
        visibility_sm=0.5, ceiling_ft=400.0, wind_kt=40.0, wx_codes="+TSRA", sigmet_hazard=True
    )
    assert wx_bad["go_nogo"] == "NO_GO"
    assert wx_bad["weather_explained"] is True

    # Aggregator scrubs civil_air_avoidance & DEAD_MANS_SWITCH when SIGMET weather explains drop
    now = datetime.now(UTC)
    agg = aggregate_signals(
        [
            build_weather_gate_reading(wx_bad, t_v=now, t_k=now),
            SignalReading(
                connector_id="adsb_states",
                domain=DomainId.AIR,
                sub_signal="civil_air_avoidance",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.CORROBORATOR,
                anomaly_score=0.80,
                direction=Direction.ESCALATING,
                status=ConnectorStatus.LIVE,
            ),
        ]
    )
    assert agg.weather_explained_air is True
    assert agg.active_physical_domain_ids == []


def test_dead_mans_switch_suppression() -> None:
    # Broken scraper must NOT trigger DEAD_MANS_SWITCH
    d_deg = evaluate_dead_mans_switch(
        observed_count=0.0, baseline_mean=40.0, collector_status="DEGRADED"
    )
    assert d_deg["triggered"] is False
    assert d_deg["suppressed_reason"] == "COLLECTOR_DEGRADED"

    # Weather-explained drop must NOT trigger DEAD_MANS_SWITCH
    d_wx = evaluate_dead_mans_switch(
        observed_count=0.0, baseline_mean=40.0, collector_status="LIVE", weather_explained=True
    )
    assert d_wx["triggered"] is False
    assert d_wx["suppressed_reason"] == "WEATHER_EXPLAINED"

    # Healthy collector + unexplained collapse DOES trigger
    d_ok = evaluate_dead_mans_switch(
        observed_count=1.0, baseline_mean=40.0, collector_status="LIVE", weather_explained=False
    )
    assert d_ok["triggered"] is True
    assert d_ok["drop_ratio"] >= 0.95


def test_usgs_shallow_vs_deep_tectonic_and_bgp_microstructure() -> None:
    blast = classify_seismic_event({"event_type": "explosion", "depth_km": 0.0, "mag": 2.4})
    shallow = classify_seismic_event({"event_type": "earthquake", "depth_km": 1.2, "mag": 2.8})
    deep = classify_seismic_event({"event_type": "earthquake", "depth_km": 42.0, "mag": 4.9})
    assert blast["classification"] == "LABELED_BLAST" and blast["is_anomaly"] is True
    assert shallow["classification"] == "SHALLOW_ANOMALY" and shallow["is_anomaly"] is True
    assert deep["classification"] == "TECTONIC_NATURAL" and deep["anomaly_score"] == 0.0

    # BGP prefix withdrawal
    t0 = datetime(2026, 2, 28, 12, 0, tzinfo=UTC)
    stats = [
        {
            "stats_date": (t0 - timedelta(days=d)).isoformat(),
            "v4_prefixes_ris": 8300,
            "asns_ris": 540,
        }
        for d in range(2, 10)
    ] + [
        {
            "stats_date": (t0 - timedelta(hours=3)).isoformat(),
            "v4_prefixes_ris": 7400,
            "asns_ris": 480,
        }
    ]
    bgp = score_bgp_microstructure(stats, t_c=t0)
    assert bgp["bgp_anomaly"] is True
    assert bgp["prefix_drop_pct"] > 10.0
    assert bgp["anomaly_score"] >= 0.8


def test_wikimedia_zero_physical_votes_and_polymarket_hhi() -> None:
    t0 = datetime(2026, 2, 28, 12, 0, tzinfo=UTC)
    revs = [
        {"lang": "en", "timestamp": (t0 - timedelta(days=d)).isoformat(), "user": "regular"}
        for d in range(2, 12)
    ] + [
        {
            "lang": "en" if i % 2 == 0 else "fa",
            "timestamp": (t0 - timedelta(hours=i + 1)).isoformat(),
            "user": f"new_ed_{i}",
        }
        for i in range(8)
    ]
    wm = compute_wikimedia_burst_metrics(revs, t_c=t0)
    assert wm["cross_language_burst"] is True
    assert wm["novel_editor_ratio"] == 1.0

    agg = aggregate_signals([build_wikimedia_context_reading(wm, t_v=t0, t_k=t0)])
    assert agg.active_physical_domain_ids == []
    assert len(agg.context_signals) == 1

    # Polymarket v2 trade concentration (single dominant whale off-hours)
    trades = [
        {
            "proxy_wallet": "0xwhale" if i < 8 else f"0xretail{i}",
            "size": 1000.0 if i < 8 else 20.0,
            "price": 0.5,
            "timestamp": int(datetime(2026, 12, 28, 3, i, tzinfo=UTC).timestamp()),
        }
        for i in range(12)
    ]
    micro = compute_trade_microstructure(trades)
    assert micro["silent_accumulation"] is True
    assert micro["wallet_hhi"] > 0.8


def test_sequence_motifs_bitemporal_and_stand_down_chain() -> None:
    tv = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    tk = tv
    # ESCALATION_CHAIN_AIR + future leaked event ignored
    readings = [
        SignalReading(
            connector_id="easa_czib",
            domain=DomainId.AIR,
            sub_signal="easa_czib_advisory",
            cadence=Cadence.MEDIUM_6_24H,
            role=SignalRole.CORROBORATOR,
            anomaly_score=0.8,
            direction=Direction.ESCALATING,
            status=ConnectorStatus.LIVE,
            event_time=tv - timedelta(hours=12),
            ingested_at=tk - timedelta(hours=12),
            evidence_ids=["feed:czib:1"],
        ),
        SignalReading(
            connector_id="adsb_states",
            domain=DomainId.AIR,
            sub_signal="heavy_airlift_surge",
            cadence=Cadence.FAST_2_12H,
            role=SignalRole.CORROBORATOR,
            anomaly_score=0.7,
            direction=Direction.ESCALATING,
            status=ConnectorStatus.LIVE,
            event_time=tv - timedelta(hours=6),
            ingested_at=tk - timedelta(hours=6),
            evidence_ids=["adsb:airlift:3"],
        ),
        SignalReading(
            connector_id="adsb_states",
            domain=DomainId.AIR,
            sub_signal="civil_air_avoidance",
            cadence=Cadence.FAST_2_12H,
            role=SignalRole.CORROBORATOR,
            anomaly_score=0.75,
            direction=Direction.ESCALATING,
            status=ConnectorStatus.LIVE,
            event_time=tv - timedelta(hours=2),
            ingested_at=tk - timedelta(hours=2),
            evidence_ids=["adsb:civil_drop:70pct"],
        ),
        # Future-ingested VIP stand-down must NOT leak into t_k
        SignalReading(
            connector_id="adsb_states",
            domain=DomainId.AIR,
            sub_signal="vip_gov_mediation",
            cadence=Cadence.FAST_2_12H,
            role=SignalRole.CORROBORATOR,
            anomaly_score=0.6,
            direction=Direction.STAND_DOWN,
            status=ConnectorStatus.LIVE,
            event_time=tv - timedelta(hours=1),
            ingested_at=tk + timedelta(hours=2),
            evidence_ids=["adsb:vip:leak"],
        ),
    ]
    motifs = detect_sequence_motifs(readings, t_v=tv, t_k=tk)
    names = {m["motif"] for m in motifs}
    assert "ESCALATION_CHAIN_AIR" in names
    assert "STAND_DOWN_CHAIN" not in names

    # If weather explains air drop, ESCALATION_CHAIN_AIR is suppressed
    motifs_wx = detect_sequence_motifs(readings, t_v=tv, t_k=tk, weather_explained_air=True)
    assert all(m["motif"] != "ESCALATION_CHAIN_AIR" for m in motifs_wx)

    # Low-entropy echo + VIP stand-down triggers STAND_DOWN_CHAIN
    sd_motifs = detect_sequence_motifs(
        [
            readings[3].model_copy(update={"ingested_at": tk}),
        ],
        t_v=tv,
        t_k=tk,
        anti_echo_metrics={"echo_flag": True},
    )
    assert any(m["motif"] == "STAND_DOWN_CHAIN" for m in sd_motifs)


def test_phase3_helpers_and_hour_of_week_edge_cases() -> None:
    # Orbital jump
    jumps = detect_orbital_element_jumps(
        [{"norad_id": 1, "name": "SAT-A", "mean_motion": 14.20, "inclination": 98.1}],
        [{"norad_id": 1, "name": "SAT-A", "mean_motion": 14.24, "inclination": 98.1}],
    )
    assert len(jumps) == 1 and jumps[0]["norad_id"] == 1

    # FIRMS CSV parser
    firms_rows = parse_firms_viirs_csv(
        "latitude,longitude,frp,confidence,acq_date,acq_time\n26.5,56.2,45.2,h,2026-12-28,0415\n"
    )
    assert len(firms_rows) == 1 and firms_rows[0]["frp"] == 45.2

    # Institutional RSS + coordinated upgrades
    xml = (
        "<rss><channel><item><title>Iran - Level 4: Do Not Travel</title>"
        "<pubDate>Mon, 28 Dec 2026 10:00:00 GMT</pubDate>"
        "<description>Ordered departure authorized.</description></item></channel></rss>"
    )
    rss_items = parse_us_state_rss(xml)
    assert len(rss_items) == 1 and rss_items[0]["is_severe"] is True
    tv = datetime(2026, 12, 28, 12, 0, tzinfo=UTC)
    coord = detect_coordinated_upgrades(
        [
            {"source": "us", "public_timestamp": "2026-12-28T06:00:00Z", "is_severe": True},
            {"source": "uk", "public_timestamp": "2026-12-27T18:00:00Z", "is_severe": True},
        ],
        t_c=tv,
    )
    assert coord["coordinated"] is True

    # Land logistics empty -> OPTIONAL_DISABLED
    empty_land = evaluate_queue_observations([], t_v=tv, t_k=tv)
    assert empty_land.status == ConnectorStatus.OPTIONAL_DISABLED
    populated = evaluate_queue_observations(
        [
            TabularQueueObservation(
                timestamp=tv - timedelta(hours=3),
                aoi="port_a",
                vehicle_or_vessel_count=10,
                queue_metric=5.0,
            ),
            TabularQueueObservation(
                timestamp=tv - timedelta(hours=2),
                aoi="port_a",
                vehicle_or_vessel_count=10,
                queue_metric=5.0,
            ),
            TabularQueueObservation(
                timestamp=tv - timedelta(hours=1),
                aoi="port_a",
                vehicle_or_vessel_count=55,
                queue_metric=25.0,
            ),
        ],
        t_v=tv,
        t_k=tv,
    )
    assert populated.direction == Direction.ESCALATING

    # HOUR_OF_WEEK zero std & sparse bucket safety
    assert compute_z_score(10.0, 10.0, 0.0) == 0.0
    mean, std, mode = compute_hour_of_week_baseline([(tv, 7.0)], tv, baseline_days=20.0)
    assert mode == BaselineMode.FLAT_14D  # sparse bucket falls back cleanly
    assert mean == 7.0 and std >= 1.0


def test_v31_stand_down_chain_guardrails_and_physical_protection() -> None:
    """v3.1: STAND_DOWN_CHAIN blocked on active physical escalation & never text-only."""
    tv = datetime(2026, 7, 17, 1, 0, tzinfo=UTC)
    tk = tv

    # 1. Text-only diplomatic counter alone MUST NOT trigger STAND_DOWN_CHAIN
    ctx_only = SignalReading(
        connector_id="gdelt",
        domain=DomainId.CONTEXT,
        sub_signal="stand_down_counters",
        cadence=Cadence.CONTINUOUS_CONTEXT,
        role=SignalRole.CONTEXT_ONLY,
        anomaly_score=0.5,
        direction=Direction.STAND_DOWN,
        status=ConnectorStatus.LIVE,
        event_time=tv - timedelta(hours=1),
        ingested_at=tk,
    )
    assert all(
        m["motif"] != "STAND_DOWN_CHAIN"
        for m in detect_sequence_motifs([ctx_only], t_v=tv, t_k=tk)
    )

    # 2. Active physical EW_NET escalating (>=0.40) + echo + text MUST block STAND_DOWN_CHAIN
    ew_active = SignalReading(
        connector_id="ripestat_bgp",
        domain=DomainId.EW_NET,
        sub_signal="bgp_microstructure",
        cadence=Cadence.FAST_2_12H,
        role=SignalRole.PRIMARY_VOTE,
        anomaly_score=0.75,
        direction=Direction.ESCALATING,
        status=ConnectorStatus.LIVE,
        event_time=tv - timedelta(hours=2),
        ingested_at=tk,
    )
    assert all(
        m["motif"] != "STAND_DOWN_CHAIN"
        for m in detect_sequence_motifs(
            [ew_active, ctx_only],
            t_v=tv,
            t_k=tk,
            anti_echo_metrics={"echo_flag": True},
        )
    )

    # 3. Physical VIP stand-down WITH active physical domain DOES allow STAND_DOWN_CHAIN
    vip_sd = SignalReading(
        connector_id="adsb_states",
        domain=DomainId.AIR,
        sub_signal="vip_gov_mediation",
        cadence=Cadence.FAST_2_12H,
        role=SignalRole.CORROBORATOR,
        anomaly_score=0.65,
        direction=Direction.STAND_DOWN,
        status=ConnectorStatus.LIVE,
        event_time=tv - timedelta(hours=1),
        ingested_at=tk,
    )
    assert any(
        m["motif"] == "STAND_DOWN_CHAIN"
        for m in detect_sequence_motifs([ew_active, ctx_only, vip_sd], t_v=tv, t_k=tk)
    )

    # 4. Physical anchor protection in verdict.py: legacy rigid floor=0.40 vs v3.2 proportional
    from pipeline.verdict import VerdictModel, apply_verdict_guardrails

    raw = VerdictModel(
        verdict="Single active EW_NET disruption observed in corridor",
        category="MIL_ACTIVITY",
        signal_vs_noise="MIXED",
        predicted_next="Monitor for second independent physical domain corroboration",
        p_materialize=0.48,
        p_noise_or_spin=0.42,
        evidence_ids=["bgp:1"],
    )
    checked_legacy, _ = apply_verdict_guardrails(
        raw,
        {
            "physical_signals": [{"id": "bgp:1", "domain": "EW_NET"}],
            "active_physical_families": ["EW_NET"],
            "counter_indicators": ["DIPLO_COOP_RATIO:0.40", "DIPLO_STAND_DOWN_TERMS:talks"],
        },
        {"bgp:1"},
        proportional_anchor=False,
    )
    assert checked_legacy.p_materialize >= 0.40
    checked_prop, flags_prop = apply_verdict_guardrails(
        raw,
        {
            "physical_signals": [{"id": "bgp:1", "domain": "EW_NET", "score": 50.0}],
            "active_physical_families": ["EW_NET"],
            "counter_indicators": ["DIPLO_COOP_RATIO:0.40", "DIPLO_STAND_DOWN_TERMS:talks"],
        },
        {"bgp:1"},
        proportional_anchor=True,
    )
    assert checked_prop.p_materialize >= 0.30
    assert any(f.startswith("proportional_anchor_floor:") for f in flags_prop)


def test_v31_insufficient_physical_data_vs_deadline_no_execution() -> None:
    from pipeline.verdict import classify_data_coverage_tag

    tag_blind, rec_blind = classify_data_coverage_tag(
        active_physical_domains=[],
        missing_historical_feeds=["adsb_states", "ais_positions", "gpsjam_h3"],
    )
    assert tag_blind == "INSUFFICIENT_PHYSICAL_DATA"
    assert rec_blind == "INSUFFICIENT_PHYSICAL_DATA"

    tag_clear, rec_clear = classify_data_coverage_tag(
        active_physical_domains=[],
        missing_historical_feeds=[],
        warmup_baseline=False,
        observable_core_domains=3,
    )
    assert tag_clear == "OBSERVED_CLEAR"
    assert rec_clear == ""


def test_v31_median_mad_and_critical_asn_anti_maintenance() -> None:
    from pipeline.signals.baseline import robust_modified_z
    from pipeline.signals.connectors.ew_net import score_critical_asns

    # Skewed outlier in history must NOT mask a moderate drop
    hist = [100.0, 101.0, 99.0, 100.0, 102.0, 98.0, 350.0]  # 350 is huge past spike
    mz, med, _mad = robust_modified_z(94.0, hist, min_scale=1.0)
    assert med == 100.0
    assert mz < -3.0

    # Constant history (MAD == 0) safe floor & exact equality == 0.0
    mz_eq, med_eq, _ = robust_modified_z(50.0, [50.0, 50.0, 50.0, 50.0])
    assert mz_eq == 0.0 and med_eq == 50.0
    mz_drop, _, _ = robust_modified_z(40.0, [50.0, 50.0, 50.0, 50.0], min_scale=1.0)
    assert mz_drop < -5.0

    # Empty history safe zero
    assert robust_modified_z(10.0, []) == (0.0, 0.0, 0.0)

    # Anti-maintenance rule: 1 ASN alone = maintenance, >=2 ASNs or +ext = coordinated
    t0 = datetime(2026, 7, 17, 6, 0, tzinfo=UTC)
    s_ok = [
        {"ts": (t0 - timedelta(days=d)).isoformat(), "active_prefixes": 100}
        for d in range(2, 10)
    ] + [{"ts": (t0 - timedelta(hours=2)).isoformat(), "active_prefixes": 100}]
    s_drop = [
        {"ts": (t0 - timedelta(days=d)).isoformat(), "active_prefixes": 100}
        for d in range(2, 10)
    ] + [{"ts": (t0 - timedelta(hours=2)).isoformat(), "active_prefixes": 90}]

    one_asn = score_critical_asns({1: s_drop, 2: s_ok}, t_c=t0, use_median_mad=True)
    assert one_asn["deviating_count"] == 1
    assert one_asn["coordinated"] is False
    assert one_asn["anomaly_score"] == 0.0

    one_plus_ext = score_critical_asns(
        {1: s_drop, 2: s_ok}, t_c=t0, use_median_mad=True, has_external_corrob=True
    )
    assert one_plus_ext["coordinated"] is True
    assert one_plus_ext["anomaly_score"] > 0.0

    two_asns = score_critical_asns({1: s_drop, 2: s_drop}, t_c=t0, use_median_mad=True)
    assert two_asns["deviating_count"] == 2
    assert two_asns["coordinated"] is True
    assert two_asns["sub_signal"] == "ASN_BGP_COORDINATED"


def test_v31_roc_auc_bss_and_bounded_delta() -> None:
    from scripts.run_historical_benchmark_v3_1 import (
        clamp_bounded_delta,
        compute_bss,
        compute_roc_auc,
    )

    assert compute_roc_auc([0.8, 0.7, 0.2, 0.1], [1, 1, 0, 0]) == 1.0
    assert compute_roc_auc([0.5, 0.5, 0.5, 0.5], [1, 1, 0, 0]) == 0.5
    assert compute_roc_auc([0.6, 0.4, 0.4, 0.2], [1, 1, 0, 0]) == 0.875
    assert compute_bss(0.20, 0.25) == 0.2
    assert compute_bss(0.30, 0.25) == -0.2

    # Bounded delta never crosses 0.35 cap when 0 voting domains active
    assert clamp_bounded_delta(0.80, 0.28, active_physical_domains=0) == 0.35
    # Bounded delta clamps to anchor ± 0.12
    assert clamp_bounded_delta(0.05, 0.24, active_physical_domains=0) == 0.12
    # Bounded delta protects active 1-domain floor >= 0.40 without physical stand-down
    assert clamp_bounded_delta(0.10, 0.50, active_physical_domains=1) == 0.40
