"""Adversarial Suite 7: FastAPI legacy + v4 integration tests against live Postgres."""

from __future__ import annotations

import os
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from api.app import create_app


@pytest.fixture(scope="module")
def client() -> TestClient:
    dsn = os.environ.get(
        "NETON_TEST_DSN",
        "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo",
    )
    os.environ["NETON_DATABASE_URL"] = dsn
    os.environ["DATABASE_URL"] = dsn
    app = create_app()
    return TestClient(app)


def test_legacy_routes_remain_healthy(client: TestClient) -> None:
    for path in ("/api/health", "/api/verdicts", "/api/sources", "/api/shadow/summary"):
        resp = client.get(path)
        assert resp.status_code == 200, f"{path} returned {resp.status_code}: {resp.text[:200]}"
        assert isinstance(resp.json(), (dict, list))


def test_v4_world_state_and_graph_routes(client: TestClient) -> None:
    t_iso = datetime.now(UTC).isoformat()

    ws_resp = client.get("/api/v4/world-state", params={"t_v": t_iso, "t_k": t_iso})
    assert ws_resp.status_code == 200
    ws_data = ws_resp.json()
    for key in (
        "t_v",
        "t_k",
        "entities",
        "assertions",
        "posteriors",
        "layers",
        "counts",
        "builtin_scenarios",
    ):
        assert key in ws_data
    assert isinstance(ws_data["entities"], list)
    assert isinstance(ws_data["counts"], dict)

    g_resp = client.get("/api/v4/graph", params={"t_v": t_iso, "t_k": t_iso})
    assert g_resp.status_code == 200
    g_data = g_resp.json()
    for key in ("t_v", "t_k", "nodes", "edges", "spectral_summary", "available_channels"):
        assert key in g_data
    assert "RELATED_TO" not in g_data["available_channels"]

    # Reject unknown/forbidden channel RELATED_TO with 422
    bad_ch = client.get("/api/v4/graph", params={"channel": "RELATED_TO"})
    assert bad_ch.status_code == 422


def test_v4_what_if_simulate_non_destructive(client: TestClient) -> None:
    t_iso = datetime.now(UTC).isoformat()
    resp = client.post(
        "/api/v4/what-if/simulate",
        json={
            "scenario_id": "hormuz_disruption_14d",
            "t_v": t_iso,
            "t_k": t_iso,
            "damping_gamma": 0.65,
            "persist": False,
        },
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["persisted"] is False
    assert body["scenario_id"] == "hormuz_disruption_14d"
    assert body["rho_effective"] <= 0.90 + 1e-9
    assert isinstance(body["delta_x"], dict)
    assert isinstance(body["top_deltas"], list)


def test_v4_dossiers_quant_ablation_and_shadow_ledger(client: TestClient) -> None:
    t_iso = datetime.now(UTC).isoformat()

    dos_resp = client.get("/api/v4/dossiers/hormuz_gulf", params={"t_v": t_iso, "t_k": t_iso})
    assert dos_resp.status_code == 200
    dos = dos_resp.json()
    assert dos["aoi_id"] == "hormuz_gulf"
    assert "hypotheses" in dos
    codes = {h["hypothesis_code"] for h in dos["hypotheses"]}
    assert {
        "H1_KINETIC_ESCALATION",
        "H2_COERCIVE_BLUFF",
        "H3_BENIGN_NULL",
    }.issubset(codes)
    assert "strongest_benign_counterargument" in dos

    ab_resp = client.get("/api/v4/quant/ablation")
    assert ab_resp.status_code == 200
    ab = ab_resp.json()
    assert "available" in ab and "experiment_registry" in ab

    sh_resp = client.get("/api/v4/shadow/ledger")
    assert sh_resp.status_code == 200
    sh = sh_resp.json()
    assert "available" in sh and "source_reliability_history" in sh


def test_v4_rejects_naive_timestamp_with_422(client: TestClient) -> None:
    naive_ts = "2026-12-20T12:00:00"
    assert client.get("/api/v4/world-state", params={"t_v": naive_ts}).status_code == 422
    assert client.get("/api/v4/graph", params={"t_k": naive_ts}).status_code == 422
    assert (
        client.post(
            "/api/v4/what-if/simulate",
            json={"scenario_id": "hormuz_disruption_14d", "t_v": naive_ts, "persist": False},
        ).status_code
        == 422
    )


def test_v4_websocket_stream_hello(client: TestClient) -> None:
    with client.websocket_connect("/api/v4/stream") as ws:
        msg = ws.receive_json()
        assert msg["type"] == "hello"
        assert "timestamp_utc" in msg
        assert isinstance(msg["counts"], dict)
