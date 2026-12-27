"""Deterministic H3 grid_disk linker for infrastructure exposure & cross-layer co-occurrence."""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, cast
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg.types.range import TimestamptzRange

from contracts.core import GeoPrecision
from pipeline.spatial import can_join_at_resolution, grid_disk_ids, haversine_m

LINKER_METHOD_VERSION = "h3_grid_disk_v1"
INFRA_TYPES = ("port", "refinery", "power_plant", "airport", "chokepoint")


@dataclass(frozen=True, slots=True)
class LinkOutcome:
    """Counts of typed links emitted for a single processed event."""

    infra_links_created: int = 0
    cooccurrence_links_created: int = 0


def link_event_to_infra_and_cooccurrences(
    conn: psycopg.Connection[Any],
    event_id: UUID,
    *,
    as_of_tk: datetime | None = None,
    time_window_hours: int = 24,
) -> LinkOutcome:
    """Link an active event to nearby infrastructure entities and cross-source events.

    Strictly respects geo_precision gating: country/admin1/centroid_fallback/unknown
    events NEVER generate facility-level infrastructure_exposure links.
    """
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM events WHERE id = %s", (event_id,))
        ev = cur.fetchone()
    if ev is None or ev["record_kind"] == "retract":
        return LinkOutcome()

    tk = (as_of_tk or ev["ingested_at"]).astimezone(UTC)
    if ev["ingested_at"] > tk:
        return LinkOutcome()

    geo_precision = str(ev["geo_precision"])
    h3_r5: int | None = ev["h3_r5"]
    ev_time: datetime = ev["event_time"]

    infra_created = 0
    cooc_created = 0

    # 1. Infrastructure exposure links (strictly blocked for coarse geocodes)
    if (
        h3_r5 is not None
        and geo_precision in ("point", "admin2")
        and can_join_at_resolution(cast(GeoPrecision, geo_precision), "point", 6)
    ):
        ring_r5 = list(grid_disk_ids(h3_r5, k=1))
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                SELECT entity_id, entity_type, canonical_name, h3_r5, lat, lon
                FROM entities
                WHERE entity_type = ANY(%s)
                  AND h3_r5 = ANY(%s)
                ORDER BY entity_id ASC
                """,
                (list(INFRA_TYPES), ring_r5),
            )
            nearby_entities = cur.fetchall()

        ev_lat: float | None = ev["lat"]
        ev_lon: float | None = ev["lon"]
        for ent in nearby_entities:
            same_cell = int(ent["h3_r5"]) == h3_r5
            dist_m: float | None = None
            if (
                ev_lat is not None
                and ev_lon is not None
                and ent["lat"] is not None
                and ent["lon"] is not None
            ):
                dist_m = round(haversine_m(ev_lat, ev_lon, float(ent["lat"]), float(ent["lon"])), 1)
                # Distance-weighted proximity score decaying over 15 km scale.
                score = round(max(0.1, min(1.0, math.exp(-dist_m / 15_000.0))), 4)
            else:
                score = 0.85 if same_cell else 0.55
            lk_key = f"entlink:infra:{ev['logical_key']}->{ent['entity_id']}"
            exists = conn.execute(
                "SELECT 1 FROM event_entity_links WHERE logical_key = %s LIMIT 1", (lk_key,)
            ).fetchone()
            if exists is not None:
                continue
            evidence_doc: dict[str, Any] = {
                "join_res": 5,
                "ring_k": 0 if same_cell else 1,
                "event_geo_precision": geo_precision,
                "entity_type": ent["entity_type"],
                "entity_name": ent["canonical_name"],
            }
            if dist_m is not None:
                evidence_doc["haversine_m"] = dist_m
            conn.execute(
                """
                INSERT INTO event_entity_links (
                    logical_key, revision_no, record_kind, supersedes_id,
                    event_id, entity_id, relation_type, score, method_version,
                    valid_range, ingested_at, artifact_id, evidence
                )
                VALUES (
                    %s, 1, 'assert', NULL, %s, %s, 'infrastructure_exposure',
                    %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    lk_key,
                    event_id,
                    ent["entity_id"],
                    score,
                    LINKER_METHOD_VERSION,
                    ev["valid_range"],
                    tk,
                    ev["artifact_id"],
                    Jsonb(evidence_doc),
                ),
            )
            infra_created += 1

    # 2. Cross-source spatiotemporal co-occurrence links at permitted precision
    if h3_r5 is not None and geo_precision in ("point", "admin2"):
        ring_r5 = list(grid_disk_ids(h3_r5, k=1))
        w_start = ev_time - timedelta(hours=time_window_hours)
        w_end = ev_time + timedelta(hours=time_window_hours)
        with conn.cursor(row_factory=dict_row) as cur:
            cur.execute(
                """
                WITH latest_known AS (
                    SELECT DISTINCT ON (e.logical_key) e.*
                    FROM events e
                    WHERE e.ingested_at <= %s
                    ORDER BY e.logical_key, e.ingested_at DESC, e.revision_no DESC, e.id DESC
                )
                SELECT id, logical_key, source_id, geo_precision, h3_r5, valid_range
                FROM latest_known
                WHERE record_kind <> 'retract'
                  AND id <> %s
                  AND source_id <> %s
                  AND geo_precision IN ('point', 'admin2')
                  AND h3_r5 = ANY(%s)
                  AND valid_range && %s
                ORDER BY logical_key ASC
                """,
                (
                    tk,
                    event_id,
                    ev["source_id"],
                    ring_r5,
                    TimestamptzRange(w_start, w_end, "[)"),
                ),
            )
            peers = cur.fetchall()

        for peer in peers:
            # Canonical ordering so (A, B) and (B, A) don't emit duplicate links.
            a_key, b_key = sorted((str(ev["logical_key"]), str(peer["logical_key"])))
            lk_key = f"link:cooc:{a_key}<->{b_key}"
            exists = conn.execute(
                "SELECT 1 FROM event_links WHERE logical_key = %s LIMIT 1", (lk_key,)
            ).fetchone()
            if exists is not None:
                continue
            same_cell = int(peer["h3_r5"]) == h3_r5
            peer_range = peer["valid_range"]
            ev_range = ev["valid_range"]
            ov_lower = max(ev_range.lower, peer_range.lower)
            if ev_range.upper is None:
                ov_upper = peer_range.upper
            elif peer_range.upper is None:
                ov_upper = ev_range.upper
            else:
                ov_upper = min(ev_range.upper, peer_range.upper)
            if ov_upper is not None and ov_upper <= ov_lower:
                continue

            conn.execute(
                """
                INSERT INTO event_links (
                    logical_key, revision_no, record_kind, supersedes_id,
                    src_event_id, dst_event_id, relation_type, score, method_version,
                    valid_range, ingested_at, artifact_id, evidence
                )
                VALUES (
                    %s, 1, 'assert', NULL, %s, %s, 'spatiotemporal_cooccurrence',
                    %s, %s, %s, %s, %s, %s
                )
                """,
                (
                    lk_key,
                    event_id,
                    peer["id"],
                    0.8 if same_cell else 0.6,
                    LINKER_METHOD_VERSION,
                    TimestamptzRange(ov_lower, ov_upper, "[)"),
                    tk,
                    ev["artifact_id"],
                    Jsonb(
                        {
                            "join_res": 5,
                            "ring_k": 0 if same_cell else 1,
                            "src_source": ev["source_id"],
                            "dst_source": peer["source_id"],
                        }
                    ),
                ),
            )
            cooc_created += 1

    return LinkOutcome(
        infra_links_created=infra_created,
        cooccurrence_links_created=cooc_created,
    )
