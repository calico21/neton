"""Unit tests for v3.2 calibration, NASA/CDSE connectors, warmup isolation & shadow_eval."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx
import pytest

from pipeline.backtest_verdicts import filter_live_records
from pipeline.shadow_eval import (
    check_buildup_long_eligibility,
    check_fade_bluff_eligibility,
    compute_net_trade_return,
    compute_shadow_summary_stats,
    round_trip_cost_bps,
    select_delayed_fill_bar,
)
from pipeline.signals.baseline import select_baseline_mode
from pipeline.signals.connectors._common import cb_record_ok
from pipeline.signals.connectors.energy_thermal import (
    build_firms_status_reading,
    fetch_firms_area_csv,
    parse_firms_viirs_csv,
)
from pipeline.signals.connectors.ew_net import score_bgp_microstructure
from pipeline.signals.connectors.gates import (
    build_eonet_gate_reading,
    check_eonet_natural_hazard,
)
from pipeline.signals.connectors.sar import (
    clear_cdse_token_cache,
    fetch_cdse_s1_statistics,
    parse_cdse_statistics_response,
    score_sar_matched_orbit_anomaly,
)
from pipeline.signals.contract import BaselineMode, ConnectorStatus, DomainId
from pipeline.verdict import (
    VerdictModel,
    apply_verdict_guardrails,
    compute_proportional_physical_floor,
)
from scripts.backfill_14d_warmup import check_disk_guard_gb, cleanup_temp_archive
from scripts.run_historical_benchmark_v3_2 import compute_roc_auc


# ---------------------------------------------------------------------------
# 1. v3.2 Calibration: Proportional Anchor, Pfx% Materiality & ROC-AUC
# ---------------------------------------------------------------------------
def test_proportional_anchor_and_empty_physical_cap() -> None:
    low_floor = compute_proportional_physical_floor(0.10)
    high_floor = compute_proportional_physical_floor(0.90)
    assert 0.18 <= low_floor < high_floor <= 0.42

    # 1 active domain with weak score -> proportional floor below legacy 0.40
    vm_single = VerdictModel(
        verdict="Single weak domain anomaly detected in theater",
        category="MIL_ACTIVITY",
        signal_vs_noise="MIXED",
        predicted_next="Monitor for second independent physical domain confirmation",
        p_materialize=0.30,
        p_noise_or_spin=0.60,
        evidence_ids=["ev:1"],
    )
    checked_low, flags_low = apply_verdict_guardrails(
        vm_single,
        {
            "physical_signals": [{"id": "ev:1", "domain": "EW_NET", "score": 15.0}],
            "active_physical_families": ["EW_NET"],
            "counter_indicators": ["DEESC_TEXT"],
            "max_active_domain_score": 0.15,
        },
        {"ev:1"},
        proportional_anchor=True,
    )
    assert checked_low.p_materialize == low_floor or checked_low.p_materialize < 0.40
    assert any(f.startswith("proportional_anchor_floor:") for f in flags_low)

    # 0 active domains strictly capped <= 0.35
    vm_empty = VerdictModel(
        verdict="High rhetoric without any physical corroboration",
        category="MIL_ACTIVITY",
        signal_vs_noise="CONFIRMED_PHYSICAL",
        predicted_next="Likely noise unless physical domains activate soon",
        p_materialize=0.88,
        p_noise_or_spin=0.10,
        evidence_ids=["ev:g1"],
    )
    checked_empty, _ = apply_verdict_guardrails(
        vm_empty,
        {"physical_signals": [], "active_physical_families": [], "counter_indicators": []},
        {"ev:g1"},
        proportional_anchor=True,
    )
    assert checked_empty.p_materialize <= 0.35
    assert checked_empty.signal_vs_noise == "NARRATIVE_ONLY"


def test_bgp_pfx_materiality_gate_blocks_flat_ripple() -> None:
    t0 = datetime(2026, 4, 21, 12, 0, tzinfo=UTC)
    stats = [
        {
            "stats_date": (t0 - timedelta(days=d)).isoformat(),
            "v4_prefixes_ris": 10000,
            "asns_ris": 500,
        }
        for d in range(2, 12)
    ] + [
        # Tiny 0.11% drop but sharp enough delta vs flat baseline
        {
            "stats_date": (t0 - timedelta(hours=8)).isoformat(),
            "v4_prefixes_ris": 9999,
            "asns_ris": 500,
        },
        {
            "stats_date": (t0 - timedelta(hours=2)).isoformat(),
            "v4_prefixes_ris": 9989,
            "asns_ris": 500,
        },
    ]
    # Add small ripple variance in recent vs completely flat baseline
    res_gated = score_bgp_microstructure(stats, t_c=t0, min_prefix_drop_pct=0.25)
    assert res_gated["prefix_drop_pct"] < 0.25
    assert res_gated["bgp_anomaly"] is False


def test_roc_auc_helper_with_ties() -> None:
    assert compute_roc_auc([0.9, 0.8, 0.2, 0.1], [1, 1, 0, 0]) == 1.0
    assert compute_roc_auc([0.5, 0.5, 0.5, 0.5], [1, 1, 0, 0]) == 0.5
    assert compute_roc_auc([0.1, 0.2, 0.8, 0.9], [1, 1, 0, 0]) == 0.0
    assert compute_roc_auc([0.6, 0.4, 0.4, 0.2], [1, 1, 0, 0]) == 0.875
    assert compute_roc_auc([], []) is None


# ---------------------------------------------------------------------------
# 2. NASA FIRMS CSV parsing, EONET scrubbing & missing/invalid key isolation
# ---------------------------------------------------------------------------
def test_firms_csv_parsing_and_missing_invalid_key_fallback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sample_csv = (
        "latitude,longitude,bright_ti4,scan,track,acq_date,acq_time,satellite,confidence,frp\n"
        "26.55,56.25,340.1,0.4,0.4,2026-12-28,0230,N20,h,45.2\n"
        "26.60,56.30,310.0,0.4,0.4,2026-12-28,0230,N20,l,50.0\n"  # low conf filtered
        "26.70,56.40,320.0,0.4,0.4,2026-12-28,0230,N20,n,8.0\n"   # low FRP filtered
    )
    rows = parse_firms_viirs_csv(sample_csv, min_frp=15.0)
    assert len(rows) == 1
    assert rows[0]["frp"] == 45.2
    assert rows[0]["confidence"] == "h"
    assert rows[0]["event_time"] == "2026-12-28T02:30:00+00:00"

    # Missing key -> AUTH_MISSING without touching network
    monkeypatch.delenv("FIRMS_MAP_KEY", raising=False)
    st, hs = fetch_firms_area_csv([55.0, 25.0, 57.0, 27.0])
    assert st == "AUTH_MISSING" and hs == []
    rd = build_firms_status_reading()
    assert rd.domain == DomainId.ENERGY_THERMAL
    assert rd.status == ConnectorStatus.AUTH_MISSING
    assert rd.is_optional is True

    # Invalid key (HTTP 403) -> AUTH_INVALID honestly
    monkeypatch.setenv("FIRMS_MAP_KEY", "dummy_fixture_value_not_real")
    cb_record_ok("nasa_firms")
    mock_resp = httpx.Response(403, text="Forbidden")
    with patch("pipeline.signals.connectors.energy_thermal.httpx.get", return_value=mock_resp):
        st2, hs2 = fetch_firms_area_csv([55.0, 25.0, 57.0, 27.0])
    assert st2 == "AUTH_INVALID" and hs2 == []
    cb_record_ok("nasa_firms")


def test_eonet_natural_hazard_scrubber_zero_votes() -> None:
    events = [
        {
            "id": "EONET_1",
            "title": "Test Wildfire",
            "categories": ["wildfires"],
            "lat": 26.55,
            "lon": 56.25,
            "date": "2026-12-28T00:00:00Z",
        }
    ]
    hit = check_eonet_natural_hazard(26.60, 56.30, events, radius_km=100.0)
    miss = check_eonet_natural_hazard(40.0, -5.0, events, radius_km=100.0)
    assert hit["natural_hazard_explained"] is True
    assert miss["natural_hazard_explained"] is False

    now = datetime.now(UTC)
    gate_rd = build_eonet_gate_reading(hit, t_v=now, t_k=now)
    assert gate_rd.domain == DomainId.ENVIRONMENTAL_GATE
    firms_rd = build_firms_status_reading(
        hotspots=[{"acq_date": "2026-12-28", "acq_time": "0230"}], eonet_explained=True
    )
    assert firms_rd.anomaly_score == 0.0


# ---------------------------------------------------------------------------
# 3. Copernicus CDSE: matched-orbit isolation, Stat API JSON, 429 & AUTH_MISSING
# ---------------------------------------------------------------------------
def test_cdse_matched_orbit_never_mixes_asc_and_desc() -> None:
    t_now = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    history = [
        # 3 ascending passes with ~-12 dB
        {
            "event_time": (t_now - timedelta(days=24)).isoformat(),
            "ingested_at": t_now.isoformat(),
            "orbit_state": "ascending",
            "relative_orbit": 42,
            "vv_mean_db": -12.0,
        },
        {
            "event_time": (t_now - timedelta(days=12)).isoformat(),
            "ingested_at": t_now.isoformat(),
            "orbit_state": "ascending",
            "relative_orbit": 42,
            "vv_mean_db": -12.1,
        },
        {
            "event_time": (t_now - timedelta(days=6)).isoformat(),
            "ingested_at": t_now.isoformat(),
            "orbit_state": "ascending",
            "relative_orbit": 42,
            "vv_mean_db": -11.9,
        },
        # 1 descending pass with -6 dB (must NOT mix with ascending!)
        {
            "event_time": (t_now - timedelta(days=10)).isoformat(),
            "ingested_at": t_now.isoformat(),
            "orbit_state": "descending",
            "relative_orbit": 93,
            "vv_mean_db": -6.0,
        },
    ]
    # Target descending pass has only 1 prior matched descending pass -> must stay WARMUP
    res_desc = score_sar_matched_orbit_anomaly(
        {"orbit_state": "descending", "relative_orbit": 93, "vv_mean_db": -2.0},
        history,
        t_v=t_now,
        t_k=t_now,
        min_passes=3,
    )
    assert res_desc["status"] == "WARMUP"
    assert res_desc["matched_passes"] == 1
    assert res_desc["anomaly"] is False

    # Target ascending pass matches 3 ascending passes and flags strong jump
    res_asc = score_sar_matched_orbit_anomaly(
        {"orbit_state": "ascending", "relative_orbit": 42, "vv_mean_db": -8.0},
        history,
        t_v=t_now,
        t_k=t_now,
        min_passes=3,
    )
    assert res_asc["status"] == "LIVE"
    assert res_asc["matched_passes"] == 3
    assert res_asc["anomaly"] is True


def test_cdse_stat_api_parsing_and_429_degraded(monkeypatch: pytest.MonkeyPatch) -> None:
    payload: dict[str, Any] = {
        "data": [
            {
                "interval": {"from": "2026-12-27T00:00:00Z", "to": "2026-12-28T00:00:00Z"},
                "outputs": {
                    "data": {
                        "bands": {
                            "B0": {
                                "stats": {
                                    "mean": -11.4,
                                    "stDev": 2.1,
                                    "sampleCount": 100,
                                    "noDataCount": 10,
                                    "percentiles": {"50.0": -11.2, "90.0": -8.5},
                                }
                            },
                            "B1": {
                                "stats": {
                                    "mean": -18.2,
                                    "sampleCount": 100,
                                    "noDataCount": 10,
                                    "percentiles": {"50.0": -18.0},
                                }
                            },
                        }
                    }
                },
            }
        ]
    }
    rows = parse_cdse_statistics_response(
        payload,
        aoi_id="hormuz_gulf",
        fetched_at="2026-12-29T12:00:00+00:00",
        scene_orbit_index={"2026-12-27": ("descending", 93)},
    )
    assert len(rows) == 1
    assert rows[0]["orbit_state"] == "descending"
    assert rows[0]["relative_orbit"] == 93
    assert rows[0]["vv_mean_db"] == -11.4
    assert rows[0]["backfill_mode"] == "RETROSPECTIVE_WARMUP"

    # 429 must return DEGRADED cleanly (no retry storm)
    clear_cdse_token_cache()
    cb_record_ok("cdse_stat")
    mock_429 = httpx.Response(429, text="rate limited")
    with patch("pipeline.signals.connectors.sar.httpx.post", return_value=mock_429):
        st, out = fetch_cdse_s1_statistics(
            "hormuz_gulf",
            [56.0, 26.0, 56.5, 26.5],
            datetime(2026, 12, 20, tzinfo=UTC),
            datetime(2026, 12, 29, tzinfo=UTC),
            access_token="dummy_tok",
        )
    assert st == "DEGRADED" and out == []
    cb_record_ok("cdse_stat")
    monkeypatch.delenv("CDSE_CLIENT_ID", raising=False)
    monkeypatch.delenv("CDSE_CLIENT_SECRET", raising=False)


# ---------------------------------------------------------------------------
# 4. Warmup isolation & adsb.lol disk guard / cleanup
# ---------------------------------------------------------------------------
def test_retrospective_warmup_excluded_from_live_scoring() -> None:
    recs = [
        {"id": "1", "backfill_mode": "LIVE"},
        {"id": "2", "backfill_mode": "RETROSPECTIVE_WARMUP"},
        {"id": "3"},
    ]
    live = filter_live_records(recs)
    assert [r["id"] for r in live] == ["1", "3"]
    assert select_baseline_mode(15.0, from_backfill=True) == BaselineMode.HOUR_OF_WEEK_BACKFILL
    assert select_baseline_mode(15.0, from_backfill=False) == BaselineMode.HOUR_OF_WEEK


def test_adsb_disk_guard_and_temp_cleanup(tmp_path: Path) -> None:
    from collections import namedtuple

    Usage = namedtuple("Usage", ["total", "used", "free"])
    with patch(
        "scripts.backfill_14d_warmup.shutil.disk_usage",
        return_value=Usage(100, 90, 5 * 1024**3),
    ):
        ok, free_gb = check_disk_guard_gb(tmp_path, min_free_gb=15.0)
        assert ok is False and free_gb == 5.0
    with patch(
        "scripts.backfill_14d_warmup.shutil.disk_usage",
        return_value=Usage(100, 50, 25 * 1024**3),
    ):
        ok2, free_gb2 = check_disk_guard_gb(tmp_path, min_free_gb=15.0)
        assert ok2 is True and free_gb2 == 25.0

    tmp_file = tmp_path / "adsb_tmp.tar"
    tmp_file.write_bytes(b"abc")
    assert cleanup_temp_archive(tmp_file) is True
    assert not tmp_file.exists()


# ---------------------------------------------------------------------------
# 5. shadow_eval eligibility, latency fill, cost math & sample gating
# ---------------------------------------------------------------------------
def test_shadow_eval_eligibility_latency_costs_and_sample_flag() -> None:
    assumptions = {
        "latency_minutes": 15,
        "spread_bps": 8.0,
        "fee_bps": 5.0,
        "slippage_bps": 7.0,
        "safety_margin_prob": 0.04,
        "rhetoric_min_fade_bluff": 0.45,
        "anti_echo_entropy_max_fade_bluff": 0.65,
    }
    assert round_trip_cost_bps(assumptions) == 20.0

    # FADE_BLUFF MUST be blocked when data_coverage_tag == INSUFFICIENT_PHYSICAL_DATA
    ok_blind, reason_blind = check_fade_bluff_eligibility(
        {
            "escalation_level": "DEADLINE_NO_EXECUTION",
            "data_coverage_tag": "INSUFFICIENT_PHYSICAL_DATA",
            "rhetoric_score": 0.72,
            "anti_echo_entropy": 0.30,
            "edge_vs_market": -0.20,
        },
        assumptions,
    )
    assert ok_blind is False and reason_blind == "BLOCKED_INSUFFICIENT_PHYSICAL_DATA"

    ok_fade, reason_fade = check_fade_bluff_eligibility(
        {
            "escalation_level": "DEADLINE_NO_EXECUTION",
            "data_coverage_tag": "OBSERVED_CLEAR",
            "rhetoric_score": 0.72,
            "anti_echo_entropy": 0.30,
            "edge_vs_market": -0.20,
        },
        assumptions,
    )
    assert ok_fade is True and reason_fade == "ELIGIBLE"

    assert (
        check_buildup_long_eligibility(
            {"escalation_level": "L2_ELEVATED", "voting_domains_active": 1}
        )[0]
        is False
    )
    assert (
        check_buildup_long_eligibility(
            {"escalation_level": "L3_HIGH", "voting_domains_active": 2}
        )[0]
        is True
    )

    # Latency fill MUST ignore contemporaneous bar (< t_k + 15m)
    tk = datetime(2026, 12, 29, 12, 0, tzinfo=UTC)
    bars = [
        {"bar_time": "2026-12-29T12:00:00+00:00", "close": 70.0, "status": "OK"},
        {"bar_time": "2026-12-29T12:10:00+00:00", "close": 70.5, "status": "OK"},
        {"bar_time": "2026-12-29T12:20:00+00:00", "close": 71.0, "status": "OK"},
    ]
    fill = select_delayed_fill_bar(bars, t_k=tk, latency_minutes=15)
    assert fill is not None and fill["close"] == 71.0

    # Cost deduction + bounded max loss cap
    ret_long = compute_net_trade_return(
        entry_price=100.0, exit_price=105.0, direction=1, cost_bps=20.0, max_loss_pct=2.0
    )
    assert ret_long == pytest.approx(0.048, abs=1e-6)
    ret_capped = compute_net_trade_return(
        entry_price=100.0, exit_price=90.0, direction=1, cost_bps=20.0, max_loss_pct=2.0
    )
    assert ret_capped == -0.02

    # INSUFFICIENT_SAMPLE when n_resolved < 30
    sample_trade = {
        "status": "RESOLVED",
        "net_return": 0.01,
        "outcome_label": 1,
        "p_materialize": 0.7,
        "polymarket_implied_p": 0.5,
    }
    stats = compute_shadow_summary_stats([sample_trade] * 5, min_resolved_for_stats=30)
    assert stats["sample_status"] == "INSUFFICIENT_SAMPLE"
    assert stats["sharpe"] is None and stats["sortino"] is None
    bss = stats["brier_skill_vs_polymarket"]
    assert bss is not None and bss > 0.0
