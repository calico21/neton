"""Adversarial Leontief v6 spectral-clamp, shock T_k, and EDGAR quote-grounding tests."""

from __future__ import annotations

import math
import re
from datetime import date, timedelta
from itertools import pairwise
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq

from pipeline.v6_titan.leontief_v6 import (
    compute_effective_matrix,
    deduplicate_non_overlapping,
    load_leontief_v6,
    propagate_shock,
)

SHOCKS_PARQUET = Path("data/v6_titan/leontief_shocks_tk_audited.parquet")
EDGAR_PARQUET = Path("data/v6_titan/edgar_events_2010_2026.parquet")


def test_leontief_v6_frozen_integrity_and_spectral_clamp() -> None:
    graph = load_leontief_v6()
    assert len(graph.nodes) >= 150
    assert len(graph.edges) >= 400
    assert re.fullmatch(r"[0-9a-f]{64}", graph.w0_sha256) is not None
    assert graph.rho_w0 < 0.90

    # Extreme adversarial tightness / amplification / gamma stress
    w_eff, gamma_eff, rho_eff = compute_effective_matrix(
        graph, z_tightness=100.0, alpha=5.0, gamma=0.95
    )
    assert np.all(np.isfinite(w_eff))
    assert math.isfinite(gamma_eff) and gamma_eff > 0.0
    assert rho_eff <= 0.90 + 1e-12

    # Independent eigenvalue check directly on gamma_eff * W_eff
    eigs = np.linalg.eigvals(gamma_eff * w_eff)
    rho_indep = float(np.max(np.abs(eigs)))
    assert rho_indep <= 0.90 + 1e-12

    # Physical sign sanity for CHOKE_HORMUZ disruption
    dx = propagate_shock(
        graph, "CHOKE_HORMUZ", magnitude=1.0, z_tightness=1.0, alpha=0.5, gamma=0.65
    )
    assert all(math.isfinite(v) for v in dx.values())
    assert dx["USO"] > 0.0
    assert dx["FRO"] > 0.0
    assert dx["STNG"] > 0.0
    assert dx["JETS"] < 0.0
    assert dx["DAL"] < 0.0


def test_leontief_shocks_tk_audited_strata_and_deduplication() -> None:
    assert SHOCKS_PARQUET.exists(), f"Missing {SHOCKS_PARQUET}"
    tbl = pq.read_table(
        SHOCKS_PARQUET,
        columns=[
            "event_id",
            "tk_stratum",
            "event_date",
            "effective_trade_date",
            "shock_magnitude",
            "lag_days",
        ],
    )
    strata = set(tbl["tk_stratum"].to_pylist())
    assert "immediate_tk" in strata
    assert "portwatch_tuesday_tk" in strata

    ev_dates = tbl["event_date"].to_pylist()
    eff_dates = tbl["effective_trade_date"].to_pylist()
    stratum_list = tbl["tk_stratum"].to_pylist()

    pw_violations = 0
    pw_count = 0
    for st, ev_d, eff_d in zip(stratum_list, ev_dates, eff_dates, strict=True):
        if st == "portwatch_tuesday_tk":
            pw_count += 1
            if eff_d <= ev_d + timedelta(days=1):
                pw_violations += 1
    assert pw_count > 0
    assert pw_violations == 0, (
        f"Found {pw_violations} portwatch_tuesday_tk shocks with "
        "effective_trade_date <= event_date + 1d"
    )

    # Adversarial synthetic deduplication test with tight clustering
    base = date(2024, 1, 1)
    trading_dates: list[date] = []
    cur = base
    while len(trading_dates) < 40:
        if cur.weekday() < 5:
            trading_dates.append(cur)
        cur += timedelta(days=1)
    td_pos = {d: i for i, d in enumerate(trading_dates)}

    synthetic = [
        {
            "event_id": f"e{i}",
            "tk_stratum": "immediate_tk",
            "effective_trade_date": trading_dates[i],
            "shock_magnitude": float(i % 4 + 1),
        }
        for i in range(25)
    ]
    synthetic.append(
        {
            "event_id": "pw0",
            "tk_stratum": "portwatch_tuesday_tk",
            "effective_trade_date": trading_dates[1],
            "shock_magnitude": 2.0,
        }
    )
    synthetic.append(
        {
            "event_id": "pw1",
            "tk_stratum": "portwatch_tuesday_tk",
            "effective_trade_date": trading_dates[3],
            "shock_magnitude": 3.0,
        }
    )
    synthetic.append(
        {
            "event_id": "pw2",
            "tk_stratum": "portwatch_tuesday_tk",
            "effective_trade_date": trading_dates[6],
            "shock_magnitude": 2.5,
        }
    )

    dedup = deduplicate_non_overlapping(synthetic, trading_dates, min_gap_td=5)
    by_stratum: dict[str, list[int]] = {}
    for row in dedup:
        st = str(row["tk_stratum"])
        eff = row["effective_trade_date"]
        d_obj = eff if isinstance(eff, date) else date.fromisoformat(str(eff)[:10])
        by_stratum.setdefault(st, []).append(td_pos[d_obj])

    for st, positions in by_stratum.items():
        positions_sorted = sorted(positions)
        for a, b in pairwise(positions_sorted):
            assert b - a >= 5, f"Stratum {st} violated min_gap_td=5: {a} -> {b}"


def test_edgar_events_llm_quote_grounding_zero_violations() -> None:
    assert EDGAR_PARQUET.exists(), f"Missing {EDGAR_PARQUET}"
    tbl = pq.read_table(
        EDGAR_PARQUET,
        columns=["event_id", "polarity_source", "quote_grounded", "quote", "title", "source_text"],
    )
    event_ids = tbl["event_id"].to_pylist()
    pol_srcs = tbl["polarity_source"].to_pylist()
    q_flags = tbl["quote_grounded"].to_pylist()
    quotes = tbl["quote"].to_pylist()
    titles = tbl["title"].to_pylist()
    texts = tbl["source_text"].to_pylist()

    llm_rows = 0
    violations: list[str] = []
    for eid, ps, qf, q, title, txt in zip(
        event_ids, pol_srcs, q_flags, quotes, titles, texts, strict=True
    ):
        if ps == "llm_grounded":
            llm_rows += 1
            q_str = "" if q is None else str(q)
            t_str = "" if title is None else str(title)
            s_str = "" if txt is None else str(txt)
            haystack = f"{t_str} {s_str}"
            if not qf or not q_str.strip() or (q_str not in s_str and q_str not in haystack):
                violations.append(f"{eid}: quote={q_str!r}")

    assert llm_rows > 0, "Expected at least 1 llm_grounded row in edgar_events_2010_2026.parquet"
    assert len(violations) == 0, (
        f"Found {len(violations)} quote-grounding violations: {violations[:5]}"
    )
