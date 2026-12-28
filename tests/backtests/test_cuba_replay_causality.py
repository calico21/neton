"""Zero-lookahead (causality) unit tests for pipeline.iw_detector."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pipeline.iw_detector import (
    compute_composite_iw,
    detect_crowd_odds_jump,
    detect_narrative_surge,
    detect_tanker_surge,
)


def test_crowd_odds_jump_no_lookahead() -> None:
    t0 = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    base = [
        {"iso": (t0 + timedelta(hours=h)).isoformat(), "p": 0.12}
        for h in range(48)
    ]
    cutoff = t0 + timedelta(hours=47)
    with_future_spike = [
        *base,
        {"iso": (t0 + timedelta(hours=48)).isoformat(), "p": 0.98},
        {"iso": (t0 + timedelta(hours=49)).isoformat(), "p": 0.99},
    ]
    s_clean = detect_crowd_odds_jump(base, as_of_tk=cutoff)
    s_future = detect_crowd_odds_jump(with_future_spike, as_of_tk=cutoff)
    assert s_clean == s_future == []


def test_narrative_surge_no_lookahead() -> None:
    t0 = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    base = [
        {"ts": (t0 + timedelta(hours=h)).isoformat(), "http": 200, "strike_n": 2, "sources": 1}
        for h in range(24)
    ]
    cutoff = t0 + timedelta(hours=23)
    with_future_burst = [
        *base,
        {"ts": (t0 + timedelta(hours=24)).isoformat(), "http": 200, "strike_n": 250, "sources": 30},
    ]
    assert detect_narrative_surge(base, as_of_tk=cutoff) == []
    assert detect_narrative_surge(with_future_burst, as_of_tk=cutoff) == []
    assert len(detect_narrative_surge(with_future_burst, as_of_tk=t0 + timedelta(hours=25))) == 1


def test_tanker_surge_and_composite_gating() -> None:
    t0 = datetime(2026, 12, 20, 0, 0, tzinfo=UTC)
    counts = [
        {"ts": (t0 + timedelta(hours=h)).isoformat(), "count": 1}
        for h in range(24)
    ]
    counts.append({"ts": (t0 + timedelta(hours=24)).isoformat(), "count": 9})
    tk_pre = t0 + timedelta(hours=23)
    tk_post = t0 + timedelta(hours=25)
    assert detect_tanker_surge(counts, as_of_tk=tk_pre) == []
    tanker_hits = detect_tanker_surge(counts, as_of_tk=tk_post)
    assert len(tanker_hits) == 1

    # Single domain must NOT trigger ELEVATED_WATCH
    assert compute_composite_iw(tanker_hits, as_of_tk=tk_post) == []

    odds_hits = detect_crowd_odds_jump(
        [
            {"iso": (t0 + timedelta(hours=22)).isoformat(), "p": 0.12},
            {"iso": (t0 + timedelta(hours=24)).isoformat(), "p": 0.28},
        ],
        as_of_tk=tk_post,
    )
    comp = compute_composite_iw([*tanker_hits, *odds_hits], as_of_tk=tk_post)
    assert len(comp) == 1
    assert comp[0].level == "ELEVATED_WATCH"
