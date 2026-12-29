"""Adversarial Suite 1: Strict bitemporal no-lookahead verification across all v4 layers."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pytest

from pipeline.contracts_v4 import (
    CanonicalEntity,
    CausalChannel,
    ObjectType,
    TemporalAssertion,
    TypedCausalEdge,
)
from pipeline.graph.repository import InMemoryGraphRepository
from pipeline.inference.bocpd import NormalInverseGammaBOCPD
from pipeline.inference.hawkes_cascade import MultivariateHawkes
from pipeline.inference.regime_hmm import default_prior_hmm
from pipeline.kinematics.sar_dark_vessel import detect_dark_vessels_cfar
from pipeline.shadow_eval import select_delayed_fill_bar
from pipeline.signals.connectors.sar import score_sar_matched_orbit_anomaly
from pipeline.telemetry.macro_physical import _parse_alfred_csv, fetch_alfred_vintage
from pipeline.telemetry.thermal_industrial import (
    build_persistent_flare_mask,
    score_thermal_anomalies,
)
from tests.phase5_v4.fixtures.geometry import build_sar_cfar_scene, make_sha256_id


def _snapshot_projection_bytes(proj: Any) -> bytes:
    payload = {
        "nodes": {k: v.model_dump(mode="json") for k, v in proj.nodes.items()},
        "assertions": [a.model_dump(mode="json") for a in proj.assertions],
        "edges": [e.model_dump(mode="json") for e in proj.edges],
        "idx_to_node": proj.idx_to_node,
        "csr": {
            ch.value: {
                "data": mat.data.tolist(),
                "indices": mat.indices.tolist(),
                "indptr": mat.indptr.tolist(),
                "shape": list(mat.shape),
            }
            for ch, mat in sorted(proj.csr_by_channel.items(), key=lambda kv: kv[0].value)
        },
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


def test_graph_repository_ignores_future_knowledge_assertion() -> None:
    t_v = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    t_k = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)
    art_id = make_sha256_id("no-lookahead-graph")

    repo = InMemoryGraphRepository()
    repo.upsert_entity(
        CanonicalEntity(
            entity_id="CHOKEPOINT_HORMUZ",
            object_type=ObjectType.CHOKEPOINT,
            canonical_name="Strait of Hormuz",
            valid_from=t_v - timedelta(days=10),
            ingested_at=t_k - timedelta(days=10),
            provenance_artifact_id=art_id,
        )
    )
    repo.upsert_entity(
        CanonicalEntity(
            entity_id="BRENT_CRUDE",
            object_type=ObjectType.MARKET_INSTRUMENT,
            canonical_name="Brent Crude",
            valid_from=t_v - timedelta(days=10),
            ingested_at=t_k - timedelta(days=10),
            provenance_artifact_id=art_id,
        )
    )
    repo.upsert_edge(
        TypedCausalEdge(
            edge_id="e_base",
            src_entity_id="CHOKEPOINT_HORMUZ",
            dst_entity_id="BRENT_CRUDE",
            channel=CausalChannel.INPUT_COST,
            weight=0.45,
            valid_from=t_v - timedelta(days=10),
            ingested_at=t_k - timedelta(days=10),
            artifact_id=art_id,
        )
    )
    repo.upsert_assertion(
        TemporalAssertion(
            assertion_id="a_known",
            subject_entity_id="CHOKEPOINT_HORMUZ",
            predicate="status",
            object_value="NORMAL",
            confidence=0.9,
            valid_from=t_v - timedelta(days=1),
            ingested_at=t_k,
            artifact_id=art_id,
            provenance_span_hash="deadbeef12345678",
        )
    )

    before_bytes = _snapshot_projection_bytes(repo.project_graph(t_v, t_k))

    # Inject future assertion + future edge + future retraction at t_k + 1s
    repo.upsert_assertion(
        TemporalAssertion(
            assertion_id="a_future",
            subject_entity_id="CHOKEPOINT_HORMUZ",
            predicate="status",
            object_value="CLOSED",
            confidence=0.99,
            valid_from=t_v - timedelta(hours=1),
            ingested_at=t_k + timedelta(seconds=1),
            artifact_id=art_id,
            provenance_span_hash="cafebabe12345678",
        )
    )
    repo.upsert_assertion(
        TemporalAssertion(
            assertion_id="a_known",
            subject_entity_id="CHOKEPOINT_HORMUZ",
            predicate="status",
            object_value="NORMAL",
            confidence=0.9,
            valid_from=t_v - timedelta(days=1),
            ingested_at=t_k + timedelta(seconds=1),
            retracted_at=t_k + timedelta(seconds=1),
            artifact_id=art_id,
            provenance_span_hash="deadbeef12345678",
        )
    )
    repo.upsert_edge(
        TypedCausalEdge(
            edge_id="e_base",
            src_entity_id="CHOKEPOINT_HORMUZ",
            dst_entity_id="BRENT_CRUDE",
            channel=CausalChannel.INPUT_COST,
            weight=0.99,
            valid_from=t_v - timedelta(days=10),
            ingested_at=t_k + timedelta(seconds=1),
            artifact_id=art_id,
        )
    )

    after_bytes = _snapshot_projection_bytes(repo.project_graph(t_v, t_k))
    assert after_bytes == before_bytes


def test_sar_scoring_and_cfar_ignore_future_ingested_data() -> None:
    t_v = datetime(2026, 12, 10, 6, 0, tzinfo=UTC)
    t_k = datetime(2026, 12, 10, 6, 30, tzinfo=UTC)

    history = [
        {
            "orbit_state": "ascending",
            "relative_orbit": 108,
            "event_time": (t_v - timedelta(days=d)).isoformat(),
            "ingested_at": (t_k - timedelta(days=d)).isoformat(),
            "vv_mean_db": -12.0 + 0.1 * d,
        }
        for d in (36, 24, 12)
    ]
    target = {
        "orbit_state": "ascending",
        "relative_orbit": 108,
        "event_time": t_v.isoformat(),
        "ingested_at": t_k.isoformat(),
        "vv_mean_db": -7.0,
    }

    baseline = score_sar_matched_orbit_anomaly(target, history, t_v=t_v, t_k=t_k)

    # Inject a future-ingested SAR pass at t_k + 1s with massive backscatter
    poisoned_history = [
        *history,
        {
            "orbit_state": "ascending",
            "relative_orbit": 108,
            "event_time": (t_v - timedelta(days=6)).isoformat(),
            "ingested_at": (t_k + timedelta(seconds=1)).isoformat(),
            "vv_mean_db": 50.0,
        },
    ]
    after = score_sar_matched_orbit_anomaly(target, poisoned_history, t_v=t_v, t_k=t_k)
    assert after == baseline

    # Verify detect_dark_vessels_cfar ignores AIS fixes ingested at t_k + 1s
    bbox = (56.0, 26.2, 56.25, 26.45)
    grid, coords = build_sar_cfar_scene(bbox=bbox, target_pixels=[(30, 30), (65, 65)])
    t_sense = t_v
    ais_future_only = [
        {
            "mmsi": "111222333",
            "event_time": t_sense.isoformat(),
            "ingested_at": (t_k + timedelta(seconds=1)).isoformat(),
            "lat": coords[0][0],
            "lon": coords[0][1],
            "sog_kn": 0.0,
            "cog_deg": 0.0,
        }
    ]
    det = detect_dark_vessels_cfar(
        grid,
        bbox,
        scene_id="S1A_TEST_NO_LOOKAHEAD",
        aoi_id="hormuz_gulf",
        orbit_state="ascending",
        relative_orbit=108,
        sensing_time=t_sense,
        ingested_at=t_k,
        ais_tracks=ais_future_only,
    )
    assert det.total_cfar_targets == 2
    assert det.matched_ais_targets == 0
    assert det.dark_vessel_excess == 2


def test_thermal_flare_mask_and_scoring_ignore_future_hotspots() -> None:
    ref_time = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)
    t_k = datetime(2026, 12, 10, 0, 0, tzinfo=UTC)

    base_hist = [
        {
            "lat": 26.55,
            "lon": 56.25,
            "frp": 40.0,
            "event_time": (ref_time - timedelta(days=d)).isoformat(),
            "ingested_at": (t_k - timedelta(days=d)).isoformat(),
        }
        for d in range(1, 10)
    ]
    base_mask = build_persistent_flare_mask(
        base_hist, reference_time_utc=ref_time, lookback_days=90, min_active_days=5, t_k=t_k
    )

    poisoned_hist = [
        *base_hist,
        # event_time == reference_time_utc must be excluded
        {
            "lat": 26.55,
            "lon": 56.25,
            "frp": 5000.0,
            "event_time": ref_time.isoformat(),
            "ingested_at": (t_k - timedelta(hours=1)).isoformat(),
        },
        # event_time > reference_time_utc must be excluded
        {
            "lat": 26.70,
            "lon": 56.40,
            "frp": 900.0,
            "event_time": (ref_time + timedelta(hours=2)).isoformat(),
            "ingested_at": (t_k - timedelta(hours=1)).isoformat(),
        },
        # ingested_at > t_k must be excluded
        {
            "lat": 26.55,
            "lon": 56.25,
            "frp": 9000.0,
            "event_time": (ref_time - timedelta(days=2)).isoformat(),
            "ingested_at": (t_k + timedelta(seconds=1)).isoformat(),
        },
    ]
    poisoned_mask = build_persistent_flare_mask(
        poisoned_hist, reference_time_utc=ref_time, lookback_days=90, min_active_days=5, t_k=t_k
    )
    assert poisoned_mask == base_mask

    curr_clean = [
        {
            "lat": 26.55,
            "lon": 56.25,
            "frp": 42.0,
            "event_time": ref_time.isoformat(),
            "ingested_at": t_k.isoformat(),
        }
    ]
    curr_poisoned = [
        *curr_clean,
        {
            "lat": 26.90,
            "lon": 56.90,
            "frp": 500.0,
            "event_time": ref_time.isoformat(),
            "ingested_at": (t_k + timedelta(seconds=1)).isoformat(),
            "confidence": "high",
        },
    ]
    res_clean = score_thermal_anomalies(curr_clean, base_mask, t_k=t_k)
    res_poisoned = score_thermal_anomalies(curr_poisoned, base_mask, t_k=t_k)
    assert res_poisoned == res_clean


def test_alfred_vintage_blocks_future_observations_and_real_cache_is_clean() -> None:
    vintage = "2025-01-15"
    poisoned_csv = (
        "observation_date,DCOILBRENTEU_20250115\n"
        "2025-01-10,79.76\n"
        "2025-01-15,81.00\n"
        "2025-01-16,999.99\n"
        "2026-06-01,150.00\n"
    )
    parsed = _parse_alfred_csv(
        poisoned_csv,
        series_id="DCOILBRENTEU",
        vintage_str=vintage,
        ingested_at_iso="2025-01-15T23:59:59+00:00",
    )
    assert [r["observation_date"] for r in parsed] == ["2025-01-10", "2025-01-15"]
    assert all(r["observation_date"] <= vintage for r in parsed)

    cache_dir = Path("data/corpus_2020_2026/cache/alfred")
    cached_csv = cache_dir / "DCOILBRENTEU_2025-01-15.csv"
    if not cached_csv.exists():
        pytest.skip("Real cached ALFRED CSV not present")
    real_rows = fetch_alfred_vintage("DCOILBRENTEU", "2025-01-15", cache_dir=cache_dir)
    assert len(real_rows) > 100
    assert max(r["observation_date"] for r in real_rows) <= "2025-01-15"


def test_stochastic_filters_prefix_bit_exact_with_future_observations() -> None:
    # 1. NormalInverseGammaBOCPD
    prefix = [0.1, 0.2, 0.15, 0.12, 0.18, 2.5, 3.0]
    extended = [*prefix, 50.0, -100.0, 1e6, None, float("nan")]
    b_short = NormalInverseGammaBOCPD(hazard_lambda=25.0, beta0=0.5).run(prefix)
    b_long = NormalInverseGammaBOCPD(hazard_lambda=25.0, beta0=0.5).run(extended)
    n = len(prefix)
    assert np.array_equal(b_short.cp_probs, b_long.cp_probs[:n])
    assert np.array_equal(b_short.cp_prob_short, b_long.cp_prob_short[:n])
    assert np.array_equal(b_short.run_length_map, b_long.run_length_map[:n])
    assert np.array_equal(b_short.posterior_matrix, b_long.posterior_matrix[:n])

    # 2. MultivariateHawkes
    hawkes = MultivariateHawkes(
        mu=[0.1, 0.2],
        alpha=[[0.2, 0.1], [0.15, 0.25]],
        beta=[[1.0, 0.8], [0.5, 1.2]],
    )
    ev_prefix = [(0.5, 0), (1.0, 1), (1.0, 0), (2.2, 1), (3.1, 0)]
    ev_extended = [*ev_prefix, (3.2, 1), (4.0, 0), (9.9, 1)]
    h_short = hawkes.evaluate(ev_prefix)
    h_long = hawkes.evaluate(ev_extended)
    assert np.array_equal(h_short.intensities, h_long.intensities[: len(ev_prefix)])

    # 3. EscalationHMM.forward()
    hmm = default_prior_hmm()
    obs_prefix = np.array(
        [
            [0.1, 0.1, 0.0, 0.2, 0.0],
            [0.5, 0.2, 0.1, 0.1, 0.7],
            [0.8, 0.8, 0.3, 0.1, 1.9],
            [0.9, 0.9, 0.85, 0.05, 3.2],
        ],
        dtype=np.float64,
    )
    obs_extended = np.vstack(
        [
            obs_prefix,
            np.array(
                [
                    [0.0, 0.0, 0.0, 1.0, 0.0],
                    [10.0, 10.0, 10.0, -5.0, 10.0],
                ],
                dtype=np.float64,
            ),
        ]
    )
    hmm_short = hmm.forward(obs_prefix)
    hmm_long = hmm.forward(obs_extended)
    assert np.array_equal(
        hmm_short.state_probs_seq, hmm_long.state_probs_seq[: len(obs_prefix)]
    )


def test_shadow_eval_ignores_contemporaneous_bars_before_t_k_plus_15m() -> None:
    t_k = datetime(2026, 12, 15, 14, 0, tzinfo=UTC)
    bars = [
        {"bar_time": (t_k - timedelta(minutes=5)).isoformat(), "close": 70.0, "status": "OK"},
        {"bar_time": t_k.isoformat(), "close": 71.0, "status": "OK"},
        {
            "bar_time": (t_k + timedelta(minutes=14, seconds=59)).isoformat(),
            "close": 72.0,
            "status": "OK",
        },
        {"bar_time": (t_k + timedelta(minutes=15)).isoformat(), "close": 73.5, "status": "OK"},
        {"bar_time": (t_k + timedelta(minutes=60)).isoformat(), "close": 75.0, "status": "OK"},
    ]
    selected = select_delayed_fill_bar(bars, t_k=t_k, latency_minutes=15)
    assert selected is not None
    assert selected["close"] == 73.5

    # Only pre-lag bars -> MUST return None
    early_only = bars[:3]
    assert select_delayed_fill_bar(early_only, t_k=t_k, latency_minutes=15) is None
