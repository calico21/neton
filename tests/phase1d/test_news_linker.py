"""Unit tests for deterministic news_linker word-boundary, anti-echo & spatial rules."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

from pipeline.news_linker import (
    TextItem,
    build_story_clusters,
    compile_entity_matcher,
    find_spatiotemporal_links,
    match_mentions,
)


def test_word_boundary_blocks_short_substrings_and_country_brand_collisions() -> None:
    entities = [
        {
            "entity_id": "ent-nvda",
            "entity_type": "company",
            "canonical_name": "NVIDIA CORP",
            "attributes": {"source_id": "sec_edgar", "ticker": "NVDA"},
            "identifiers": [{"scheme": "CIK", "value": "0001045810"}, {"scheme": "TICKER", "value": "NVDA"}],
        },
        {
            "entity_id": "ent-tsm",
            "entity_type": "company",
            "canonical_name": "TAIWAN SEMICONDUCTOR MANUFACTURING CO LTD",
            "attributes": {"source_id": "sec_edgar", "ticker": "TSM"},
            "identifiers": [{"scheme": "TICKER", "value": "TSM"}],
        },
        {
            "entity_id": "ent-feb",
            "entity_type": "organization",
            "canonical_name": "Far Eastern Bank",
            "attributes": {"sanctioned": False},
            "identifiers": [],
        },
    ]
    matcher = compile_entity_matcher(entities)

    # Short/unrelated words must NOT false-match NVDA, AI, OS, or Far Eastern Bank
    noise_text = "Coastal Flood Warning issued by NWS Eastern Region for mosaic platform updates"
    hits = match_mentions(noise_text, matcher)
    assert not any(h.target_id.startswith("company:") for h in hits)
    assert not any(h.label == "Far Eastern Bank" for h in hits)

    # Taiwan Strait must match chokepoint & country, NOT Taiwan Semiconductor!
    strait_hits = match_mentions("PortWatch Taiwan Strait: 210 vessel transits", matcher)
    assert any(h.target_id == "chokepoint:taiwan_strait" for h in strait_hits)
    assert not any(h.target_id == "company:ent-tsm" for h in strait_hits)

    # Exact brand / CIK / ticker MUST match cleanly
    nvda_hits = match_mentions("SEC filing for NVIDIA (NVDA) CIK 0001045810", matcher)
    assert any(h.target_id == "company:ent-nvda" and h.match_method == "hard_id" for h in nvda_hits)


def test_anti_echo_story_clustering_tracks_independent_sources() -> None:
    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    items = [
        TextItem(
            id="f1",
            kind="feed_item",
            source_id="gdacs",
            domain="earth",
            title="Orange earthquake magnitude 5.8 near Algeciras Spain",
            text="Strong tremor shook Strait of Gibraltar ports",
            event_time=t0,
            ingested_at=t0,
        ),
        TextItem(
            id="f2",
            kind="feed_item",
            source_id="gdacs",
            domain="earth",
            title="Orange earthquake magnitude 5.8 near Algeciras Spain",
            text="Strong tremor shook Strait of Gibraltar ports",
            event_time=t0 + timedelta(hours=2),
            ingested_at=t0 + timedelta(hours=2),
        ),
        TextItem(
            id="f3",
            kind="event",
            source_id="usgs_eq",
            domain="earth",
            title="Magnitude 5.8 earthquake near Algeciras Spain Gibraltar ports",
            text="Strong tremor shook Strait of Gibraltar",
            event_time=t0 + timedelta(hours=1),
            ingested_at=t0 + timedelta(hours=1),
        ),
    ]
    clusters, edges = build_story_clusters(items, window_hours=48.0, cosine_threshold=0.45)
    assert len(clusters) == 1
    assert clusters[0]["member_count"] == 3
    assert clusters[0]["unique_source_count"] == 2
    assert clusters[0]["echo_only"] is False
    rels = {e["relation"] for e in edges}
    assert "SAME_STORY_CLUSTER" in rels  # gdacs <-> gdacs echo
    assert "CORROBORATES" in rels        # gdacs <-> usgs_eq independent corroboration


def test_spatiotemporal_join_blocks_country_precision() -> None:
    t0 = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    coarse = [
        TextItem(
            id="ev-coarse",
            kind="event",
            source_id="gdelt_events",
            domain="geopolitics",
            title="Generic national notice",
            text="",
            event_time=t0,
            ingested_at=t0,
            lat=36.13,
            lon=-5.35,
            geo_precision="country",
        )
    ]
    fine = [
        TextItem(
            id="ev-fine",
            kind="event",
            source_id="ign_eq",
            domain="earth",
            title="M3.2 quake Strait of Gibraltar",
            text="",
            event_time=t0,
            ingested_at=t0,
            lat=36.13,
            lon=-5.35,
            geo_precision="point",
        )
    ]
    targets = [
        {"id": "port-alg", "kind": "port", "lat": 36.127, "lon": -5.44, "geo_precision": "point"}
    ]
    assert find_spatiotemporal_links(coarse, targets) == []
    links = find_spatiotemporal_links(fine, targets)
    assert len(links) == 1
    assert links[0]["relation"] == "SPATIOTEMPORAL_NEAR"
    assert links[0]["match_method"] == "h3_temporal_join"
