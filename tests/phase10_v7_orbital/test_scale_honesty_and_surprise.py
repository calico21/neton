"""Adversarial QA tests: physical scale honesty, walk-forward surprise & anti-echo."""

from __future__ import annotations

import ast
import inspect
import re
from datetime import UTC, datetime, timedelta
from pathlib import Path

import numpy as np
import pytest

from pipeline.v7_orbital import detectors_physical
from pipeline.v7_orbital.contracts import EvidenceCitation
from pipeline.v7_orbital.surprise_model import (
    SurprisePassRecord,
    build_surprise_payload,
    cluster_anti_echo,
    compute_contradiction_entropy,
)

FORBIDDEN_DETECTOR_NAME_RE = re.compile(
    r"(parking|car_count|truck_count|vehicle_count|count_car|count_truck|count_vehicle|\bcars?\b|\btrucks?\b|\bvehicles?\b)",
    re.IGNORECASE,
)


def _make_citation(
    eid: str,
    *,
    title: str,
    quote: str,
    direction: str = "CORROBORATES",
) -> EvidenceCitation:
    return EvidenceCitation(
        evidence_id=eid,
        source="gdelt",
        title=title,
        verbatim_quote=quote,
        published_at_utc="2026-12-20T10:00:00+00:00",
        valid_at_utc="2026-12-20T09:00:00+00:00",
        artifact_sha256="e" * 64,
        locator="$.articles[0]",
        direction=direction,  # type: ignore[arg-type]
    )


def _make_series(n: int, *, roi_id: str = "roi_test") -> list[SurprisePassRecord]:
    base_dt = datetime(2026, 6, 1, 6, 0, tzinfo=UTC)
    records: list[SurprisePassRecord] = []
    for i in range(n):
        acq = base_dt + timedelta(days=5 * i)
        pred = acq + timedelta(hours=1)
        obs_pub = acq + timedelta(hours=3)
        # Smooth seasonal-ish deterministic signal for honest scoring test
        val = 20.0 + 4.0 * np.sin(0.55 * i) + 0.15 * i
        records.append(
            SurprisePassRecord(
                event_id=f"pass_{i:03d}",
                roi_id=roi_id,
                chip_id=f"chip_{i:03d}",
                acquired_at_utc=acq.isoformat(),
                predicted_at_utc=pred.isoformat(),
                observed_published_at_utc=obs_pub.isoformat(),
                observed_channels={"sar_vessel_count": float(round(val, 4))},
                evidence=[
                    _make_citation(
                        f"ev_{i:03d}",
                        title="Maritime chokepoint traffic update",
                        quote="Tanker queue remained elevated near the eastern anchorage.",
                        direction="CORROBORATES" if i % 2 == 0 else "CONTRADICTS",
                    )
                ],
                source_sha256="f" * 64,
                locator=f"$.passes[{i}]",
            )
        )
    return records


def test_no_vehicle_or_parking_lot_detectors_in_module() -> None:
    src_path = Path(inspect.getfile(detectors_physical))
    tree = ast.parse(src_path.read_text(encoding="utf-8"), filename=str(src_path))

    symbols: list[str] = []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            symbols.append(node.name)
        elif isinstance(node, ast.Name):
            symbols.append(node.id)
        elif isinstance(node, ast.arg):
            symbols.append(node.arg)

    offenders = [s for s in set(symbols) if FORBIDDEN_DETECTOR_NAME_RE.search(s)]
    assert offenders == [], f"Forbidden vehicle/parking symbols detected: {offenders}"

    public_names = [n for n in dir(detectors_physical) if not n.startswith("_")]
    public_offenders = [n for n in public_names if FORBIDDEN_DETECTOR_NAME_RE.search(n)]
    assert public_offenders == [], f"Forbidden public exports: {public_offenders}"


def test_tank_shadow_proxy_skips_when_disabled_and_caps_confidence() -> None:
    red = np.full((32, 32), 0.12, dtype=np.float32)
    nir = np.full((32, 32), 0.18, dtype=np.float32)

    skipped = detectors_physical.compute_tank_shadow_proxy(red, nir, has_large_tanks=False)
    assert skipped["status"] == "SKIPPED"
    assert skipped["shadow_fraction"] is None
    assert skipped["fill_proxy_index"] is None

    # Create bright tank roof + dark interior crescent shadow
    red[10:16, 10:16] = 0.40
    nir[10:16, 10:16] = 0.42
    red[10:12, 16:18] = 0.03
    nir[10:12, 16:18] = 0.03
    active = detectors_physical.compute_tank_shadow_proxy(
        red, nir, has_large_tanks=True, gsd_m=10.0
    )
    assert active["status"] == "OK"
    assert active["confidence"] in ("MEDIUM", "LOW")
    assert active["confidence"] != "HIGH"


def test_structural_footprint_change_strictly_gt_400_m2() -> None:
    prev = np.full((40, 40, 3), 0.2, dtype=np.float32)
    curr = prev.copy()

    # Exact 400 m2 block at 10m GSD (2x2 px = 4 * 100 = 400 m2) -> MUST be rejected!
    curr[4:6, 4:6, :] = 0.8
    exact_res = detectors_physical.compute_structural_footprint_change(
        prev, curr, gsd_m=10.0, bbox=(56.1, 26.4, 56.4, 26.7)
    )
    assert exact_res["polygon_count"] == 0
    assert exact_res["changed_area_m2"] == 0.0

    # Add a 5-pixel block = 500 m2 (> 400 m2) -> MUST be kept!
    curr[20:22, 20:22, :] = 0.8
    curr[22, 20, :] = 0.8
    kept_res = detectors_physical.compute_structural_footprint_change(
        prev, curr, gsd_m=10.0, bbox=(56.1, 26.4, 56.4, 26.7)
    )
    assert kept_res["polygon_count"] == 1
    assert kept_res["changed_area_m2"] == pytest.approx(500.0, abs=0.1)
    for feat in kept_res["polygons_geojson"]:
        assert feat["properties"]["area_m2"] > 400.0


def test_surprise_embargo_and_causality_guards() -> None:
    recs = _make_series(5)
    with pytest.raises(ValueError, match="embargo_passes"):
        build_surprise_payload(recs, embargo_passes=0)

    bad = SurprisePassRecord(
        event_id="bad_pred",
        roi_id="roi_test",
        chip_id="chip_bad",
        acquired_at_utc="2026-12-20T01:00:00+00:00",
        predicted_at_utc="2026-12-20T05:00:00+00:00",
        observed_published_at_utc="2026-12-20T04:00:00+00:00",  # Earlier than prediction!
        observed_channels={"sar_vessel_count": 5.0},
    )
    with pytest.raises(ValueError, match="Causality violation"):
        build_surprise_payload([bad], embargo_passes=1)


def test_surprise_insufficient_passes_and_scored_walkforward(tmp_path: Path) -> None:
    missing_pw = tmp_path / "no_portwatch.parquet"

    # 11 passes < 12 -> honest INSUFFICIENT_PASSES with None metrics
    payload_short = build_surprise_payload(
        _make_series(11),
        portwatch_path=missing_pw,
        embargo_passes=1,
        generated_at_utc="2026-12-30T12:00:00+00:00",
    )
    assert payload_short.model_status == "INSUFFICIENT_PASSES"
    assert len(payload_short.scorecards) == 1
    sc_short = payload_short.scorecards[0]
    assert sc_short.status == "INSUFFICIENT_PASSES"
    assert sc_short.n_passes == 11
    assert sc_short.rmse_model is None
    assert sc_short.rmse_persistence is None
    assert sc_short.delta_rmse_pct is None
    assert sc_short.mae_model is None
    assert sc_short.aci_coverage is None

    # 18 passes >= 12 -> honest SCORED metrics
    base_recs = _make_series(18)
    payload_scored = build_surprise_payload(
        base_recs,
        portwatch_path=missing_pw,
        embargo_passes=1,
        generated_at_utc="2026-12-30T12:00:00+00:00",
    )
    assert payload_scored.model_status == "OK"
    sc = payload_scored.scorecards[0]
    assert sc.status == "SCORED"
    assert sc.n_passes == 18
    assert sc.rmse_model is not None and sc.rmse_model >= 0.0
    assert sc.rmse_persistence is not None and sc.rmse_persistence >= 0.0
    assert sc.delta_rmse_pct is not None
    assert sc.aci_coverage is not None and 0.0 <= sc.aci_coverage <= 1.0
    print(
        "SURPRISE_SCORECARD:",
        f"channel={sc.channel}",
        f"n_passes={sc.n_passes}",
        f"rmse_model={sc.rmse_model}",
        f"rmse_persistence={sc.rmse_persistence}",
        f"delta_rmse_pct={sc.delta_rmse_pct}",
        f"aci_coverage={sc.aci_coverage}",
    )

    # Walk-forward future-label leak test: violently corrupt passes >= 10,
    # predictions for passes < 10 MUST remain byte-identical!
    corrupted: list[SurprisePassRecord] = []
    for i, rec in enumerate(base_recs):
        if i >= 10:
            corrupted.append(
                SurprisePassRecord(
                    event_id=rec.event_id,
                    roi_id=rec.roi_id,
                    chip_id=rec.chip_id,
                    acquired_at_utc=rec.acquired_at_utc,
                    predicted_at_utc=rec.predicted_at_utc,
                    observed_published_at_utc=rec.observed_published_at_utc,
                    observed_channels={"sar_vessel_count": 999999.0},
                    evidence=rec.evidence,
                    source_sha256=rec.source_sha256,
                    locator=rec.locator,
                )
            )
        else:
            corrupted.append(rec)

    payload_corrupted = build_surprise_payload(
        corrupted,
        portwatch_path=missing_pw,
        embargo_passes=1,
        generated_at_utc="2026-12-30T12:00:00+00:00",
    )
    for idx in range(10):
        ev_orig = payload_scored.events[idx].channels[0]
        ev_corr = payload_corrupted.events[idx].channels[0]
        assert ev_orig.model_dump() == ev_corr.model_dump(), (
            f"Lookahead leak detected at pass {idx}"
        )


def test_anti_echo_clustering_and_shannon_entropy_bounds() -> None:
    # 20 syndicated near-duplicate corroborating wires + 1 independent contradicting report
    echo_spam = [
        _make_citation(
            f"spam_{i}",
            title="Hormuz tanker traffic flows normally today",
            quote=(
                "Shipping officials confirmed normal tanker transit through the Strait of Hormuz."
            ),
            direction="CORROBORATES",
        )
        for i in range(20)
    ]
    contra = _make_citation(
        "indep_contra",
        title="Sentinel radar shows anchorage queue spike",
        quote="Satellite backscatter detected forty stalled VLCCs outside Fujairah.",
        direction="CONTRADICTS",
    )

    clusters = cluster_anti_echo([*echo_spam, contra])
    assert len(clusters) == 2

    h_val = compute_contradiction_entropy([*echo_spam, contra])
    assert 0.0 <= h_val <= 1.0
    # Because anti-echo collapses 20 duplicates into 1 cluster, entropy must be ~1.0 bit!
    assert h_val == pytest.approx(1.0, abs=1e-6)

    # Pure unanimous corroboration -> H = 0.0
    assert compute_contradiction_entropy(echo_spam) == 0.0
    # Empty evidence -> H = 0.0
    assert compute_contradiction_entropy([]) == 0.0
