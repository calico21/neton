"""Deterministic anti-echo event clustering (`antichoecho_v1`) with bitemporal discipline.

No LLM calls. Groups duplicate/syndicated GDELT reports using:
- Normalized URL path slug tokens + EventRootCode + sorted actor codes + SQLDATE
- 64-bit signed SimHash (Hamming distance threshold)
- H3 spatial bucket + strict geo_precision compatibility (country centroids never swallow cities)
- Strictly queries candidates with ingested_at <= as_of_tk
"""

from __future__ import annotations

import hashlib
import itertools
import re
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlparse
from uuid import UUID

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg.types.range import TimestamptzRange

from pipeline.spatial import grid_disk_ids

CLUSTER_METHOD_VERSION = "antichoecho_v1"
SIMHASH_HAMMING_MAX = 8
CLUSTER_WINDOW_HOURS = 48

_TOKEN_RE = re.compile(r"[a-z]{3,}")
_STOPWORDS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "into",
        "over",
        "after",
        "news",
        "article",
        "story",
        "html",
        "htm",
        "php",
        "aspx",
        "index",
        "world",
        "report",
    }
)


@dataclass(frozen=True, slots=True)
class ClusterOutcome:
    """Result of assigning one event to an anti-echo incident cluster."""

    cluster_key: str
    cluster_id: UUID
    representative_event_id: UUID
    created_new: bool
    superseded_cluster: bool
    member_count: int
    unique_source_count: int
    link_created: bool


def _to_signed_int64(val: int) -> int:
    val &= (1 << 64) - 1
    return val - (1 << 64) if val >= (1 << 63) else val


def hamming_distance_64(a: int, b: int) -> int:
    """Hamming distance between two 64-bit (signed or unsigned) integers."""
    mask = (1 << 64) - 1
    return ((a & mask) ^ (b & mask)).bit_count()


def extract_url_slug_tokens(normalized_url: str) -> list[str]:
    """Extract informative headline tokens from a normalized article URL path."""
    if not normalized_url:
        return []
    path = urlparse(normalized_url).path.lower()
    raw_tokens = _TOKEN_RE.findall(path)
    return [t for t in raw_tokens if t not in _STOPWORDS]


def compute_event_simhash64(payload: dict[str, Any], source_event_time: str | None) -> int:
    """Compute deterministic signed 64-bit SimHash from URL slug, event root, actors, and date."""
    tokens: list[str] = []
    norm_url = str(payload.get("normalized_url") or "")
    slug_tokens = extract_url_slug_tokens(norm_url)
    # Weight headline slug tokens heavily via bigrams + unigrams.
    tokens.extend(f"u:{t}" for t in slug_tokens)
    tokens.extend(f"b:{a}_{b}" for a, b in itertools.pairwise(slug_tokens))

    root = str(payload.get("event_root_code") or "").strip()
    if root:
        tokens.append(f"rc:{root}")
    actors = sorted(
        a
        for a in (
            str(payload.get("actor1_code") or payload.get("actor1_country") or "").strip().upper(),
            str(payload.get("actor2_code") or payload.get("actor2_country") or "").strip().upper(),
        )
        if a
    )
    for actor in actors:
        tokens.append(f"act:{actor}")
    if source_event_time:
        tokens.append(f"dt:{source_event_time[:10]}")

    if not tokens:
        tokens.append("empty")

    weights = [0] * 64
    for tok in tokens:
        digest = hashlib.blake2b(tok.encode("utf-8"), digest_size=8).digest()
        h = int.from_bytes(digest, "big", signed=False)
        for bit in range(64):
            weights[bit] += 1 if (h >> bit) & 1 else -1

    fp = 0
    for bit, w in enumerate(weights):
        if w > 0:
            fp |= 1 << bit
    return _to_signed_int64(fp)


def _precision_band(geo_precision: str) -> str:
    if geo_precision == "country":
        return "country"
    if geo_precision == "admin1":
        return "admin1"
    return "local"


def _signature_key(payload: dict[str, Any], source_event_time: str | None) -> tuple[str, ...]:
    root = str(payload.get("event_root_code") or "").strip()
    actors = tuple(
        sorted(
            a
            for a in (
                str(payload.get("actor1_code") or payload.get("actor1_country") or "")
                .strip()
                .upper(),
                str(payload.get("actor2_code") or payload.get("actor2_country") or "")
                .strip()
                .upper(),
            )
            if a
        )
    )
    day = (source_event_time or "")[:10]
    return (root, *actors, day)


def assign_event_to_cluster(
    conn: psycopg.Connection[Any],
    event_id: UUID,
    *,
    as_of_tk: datetime | None = None,
    hamming_max: int = SIMHASH_HAMMING_MAX,
    window_hours: int = CLUSTER_WINDOW_HOURS,
) -> ClusterOutcome | None:
    """Assign an active GDELT event to an existing or new anti-echo `event_clusters` row."""
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM events WHERE id = %s", (event_id,))
        ev = cur.fetchone()
    if ev is None or ev["record_kind"] == "retract":
        return None
    if ev["source_id"] != "gdelt_events":
        return None

    tk = (as_of_tk or ev["ingested_at"]).astimezone(UTC)
    if ev["ingested_at"] > tk:
        return None

    payload = dict(ev["payload"] or {})
    simhash = compute_event_simhash64(payload, ev["source_event_time"])
    sig_key = _signature_key(payload, ev["source_event_time"])
    band = _precision_band(str(ev["geo_precision"]))
    ev_h3_r5: int | None = ev["h3_r5"]
    ev_time: datetime = ev["event_time"]
    ev_domain = str(payload.get("source_domain") or "").strip().lower()
    ev_slug = set(extract_url_slug_tokens(str(payload.get("normalized_url") or "")))

    # Candidate clusters strictly known at or before tk within valid time window.
    window_start = ev_time - timedelta(hours=window_hours)
    window_end = ev_time + timedelta(hours=window_hours)
    with conn.cursor(row_factory=dict_row) as cur:
        if ev_h3_r5 is not None and band != "country":
            ring = list(grid_disk_ids(ev_h3_r5, k=1))
            cur.execute(
                """
                WITH latest_clusters AS (
                    SELECT DISTINCT ON (ec.logical_key) ec.*
                    FROM event_clusters ec
                    WHERE ec.ingested_at <= %s
                    ORDER BY ec.logical_key, ec.ingested_at DESC, ec.revision_no DESC, ec.id DESC
                )
                SELECT lc.*, rep.payload AS rep_payload, rep.geo_precision AS rep_geo_precision,
                       rep.source_event_time AS rep_source_event_time
                FROM latest_clusters lc
                LEFT JOIN events rep ON rep.id = lc.representative_event_id
                WHERE lc.record_kind <> 'retract'
                  AND lc.aoi_id IS NOT DISTINCT FROM %s
                  AND lc.h3_r5 = ANY(%s)
                  AND lc.valid_range && %s
                ORDER BY lc.ingested_at ASC, lc.logical_key ASC
                """,
                (tk, ev["aoi_id"], ring, TimestamptzRange(window_start, window_end, "[)")),
            )
        else:
            cur.execute(
                """
                WITH latest_clusters AS (
                    SELECT DISTINCT ON (ec.logical_key) ec.*
                    FROM event_clusters ec
                    WHERE ec.ingested_at <= %s
                    ORDER BY ec.logical_key, ec.ingested_at DESC, ec.revision_no DESC, ec.id DESC
                )
                SELECT lc.*, rep.payload AS rep_payload, rep.geo_precision AS rep_geo_precision,
                       rep.source_event_time AS rep_source_event_time
                FROM latest_clusters lc
                LEFT JOIN events rep ON rep.id = lc.representative_event_id
                WHERE lc.record_kind <> 'retract'
                  AND lc.aoi_id IS NOT DISTINCT FROM %s
                  AND lc.h3_r3 IS NOT DISTINCT FROM %s
                  AND lc.valid_range && %s
                ORDER BY lc.ingested_at ASC, lc.logical_key ASC
                """,
                (tk, ev["aoi_id"], ev["h3_r3"], TimestamptzRange(window_start, window_end, "[)")),
            )
        candidates = cur.fetchall()

    matched_cluster: dict[str, Any] | None = None
    best_score = 0.0
    for cand in candidates:
        rep_geo = str(cand.get("rep_geo_precision") or "")
        if rep_geo and _precision_band(rep_geo) != band:
            continue
        cand_hash = cand.get("signature_simhash64")
        rep_payload = dict(cand.get("rep_payload") or {})
        rep_sig = _signature_key(rep_payload, cand.get("rep_source_event_time"))
        rep_slug = set(extract_url_slug_tokens(str(rep_payload.get("normalized_url") or "")))

        url_match = bool(
            ev_slug
            and rep_slug
            and (len(ev_slug & rep_slug) / max(1, len(ev_slug | rep_slug))) >= 0.5
        )
        sig_match = bool(sig_key[0] and sig_key == rep_sig)
        hash_match = False
        sim_score = 0.0
        if isinstance(cand_hash, int):
            dist = hamming_distance_64(simhash, cand_hash)
            sim_score = max(0.0, 1.0 - (dist / 64.0))
            hash_match = dist <= hamming_max

        if url_match or (sig_match and hash_match) or (url_match and sig_match):
            score = max(sim_score, 0.9 if url_match else 0.75)
            if score > best_score:
                best_score = score
                matched_cluster = cand

    if matched_cluster is None:
        cluster_key = f"cluster:gdelt:{ev['logical_key']}"
        existing_self = conn.execute(
            """
            SELECT id, member_count, unique_source_count, representative_event_id
            FROM event_clusters
            WHERE logical_key = %s
            ORDER BY revision_no DESC
            LIMIT 1
            """,
            (cluster_key,),
        ).fetchone()
        if existing_self is not None:
            return ClusterOutcome(
                cluster_key=cluster_key,
                cluster_id=existing_self[0],
                representative_event_id=existing_self[3] or event_id,
                created_new=False,
                superseded_cluster=False,
                member_count=int(existing_self[1]),
                unique_source_count=int(existing_self[2]),
                link_created=False,
            )

        title = str(ev["summary"] or f"Cluster for {ev['logical_key']}")[:240]
        row = conn.execute(
            """
            INSERT INTO event_clusters (
                logical_key, revision_no, record_kind, supersedes_id,
                aoi_id, cluster_title, method_version,
                member_count, unique_source_count,
                representative_lat, representative_lon, h3_r3, h3_r5,
                valid_range, artifact_id, provenance_locator, ingested_at,
                representative_event_id, signature_simhash64
            )
            VALUES (
                %s, 1, 'assert', NULL,
                %s, %s, %s,
                1, %s,
                %s, %s, %s, %s,
                %s, %s, %s, %s,
                %s, %s
            )
            RETURNING id
            """,
            (
                cluster_key,
                ev["aoi_id"],
                title,
                CLUSTER_METHOD_VERSION,
                1,
                ev["lat"],
                ev["lon"],
                ev["h3_r3"],
                ev["h3_r5"],
                ev["valid_range"],
                ev["artifact_id"],
                Jsonb(
                    {
                        "member_events": [str(event_id)],
                        "member_keys": [ev["logical_key"]],
                        "domains": [ev_domain] if ev_domain else [],
                        "method": CLUSTER_METHOD_VERSION,
                    }
                ),
                tk,
                event_id,
                simhash,
            ),
        ).fetchone()
        assert row is not None
        return ClusterOutcome(
            cluster_key=cluster_key,
            cluster_id=row[0],
            representative_event_id=event_id,
            created_new=True,
            superseded_cluster=False,
            member_count=1,
            unique_source_count=1,
            link_created=False,
        )

    # Joining existing cluster: check idempotency first.
    cluster_key = str(matched_cluster["logical_key"])
    rep_id: UUID = matched_cluster["representative_event_id"]
    if rep_id == event_id:
        return ClusterOutcome(
            cluster_key=cluster_key,
            cluster_id=matched_cluster["id"],
            representative_event_id=rep_id,
            created_new=False,
            superseded_cluster=False,
            member_count=int(matched_cluster["member_count"]),
            unique_source_count=int(matched_cluster["unique_source_count"]),
            link_created=False,
        )

    loc = dict(matched_cluster["provenance_locator"] or {})
    member_keys = list(loc.get("member_keys") or [])
    member_events = list(loc.get("member_events") or [])
    domains = set(loc.get("domains") or [])

    if ev["logical_key"] in member_keys:
        return ClusterOutcome(
            cluster_key=cluster_key,
            cluster_id=matched_cluster["id"],
            representative_event_id=rep_id,
            created_new=False,
            superseded_cluster=False,
            member_count=int(matched_cluster["member_count"]),
            unique_source_count=int(matched_cluster["unique_source_count"]),
            link_created=False,
        )

    member_keys.append(ev["logical_key"])
    member_events.append(str(event_id))
    if ev_domain:
        domains.add(ev_domain)
    new_member_count = len(member_keys)
    new_domain_count = min(new_member_count, max(1, len(domains)))

    # Merge valid range conservatively without exceeding existing lower/upper bounds unnecessarily.
    prev_range = matched_cluster["valid_range"]
    ev_range = ev["valid_range"]
    merged_lower = min(prev_range.lower, ev_range.lower)
    if prev_range.upper is None or ev_range.upper is None:
        merged_upper = None
    else:
        merged_upper = max(prev_range.upper, ev_range.upper)

    prev_tk: datetime = matched_cluster["ingested_at"]
    effective_tk = max(tk, prev_tk)
    new_rev = int(matched_cluster["revision_no"]) + 1

    new_row = conn.execute(
        """
        INSERT INTO event_clusters (
            logical_key, revision_no, record_kind, supersedes_id,
            aoi_id, cluster_title, method_version,
            member_count, unique_source_count,
            representative_lat, representative_lon, h3_r3, h3_r5,
            valid_range, artifact_id, provenance_locator, ingested_at,
            representative_event_id, signature_simhash64
        )
        VALUES (
            %s, %s, 'supersede', %s,
            %s, %s, %s,
            %s, %s,
            %s, %s, %s, %s,
            %s, %s, %s, %s,
            %s, %s
        )
        RETURNING id
        """,
        (
            cluster_key,
            new_rev,
            matched_cluster["id"],
            matched_cluster["aoi_id"],
            matched_cluster["cluster_title"],
            CLUSTER_METHOD_VERSION,
            new_member_count,
            new_domain_count,
            matched_cluster["representative_lat"],
            matched_cluster["representative_lon"],
            matched_cluster["h3_r3"],
            matched_cluster["h3_r5"],
            TimestamptzRange(merged_lower, merged_upper, "[)"),
            ev["artifact_id"],
            Jsonb(
                {
                    "member_events": member_events,
                    "member_keys": member_keys,
                    "domains": sorted(domains),
                    "method": CLUSTER_METHOD_VERSION,
                }
            ),
            effective_tk,
            rep_id,
            matched_cluster["signature_simhash64"],
        ),
    ).fetchone()
    assert new_row is not None

    link_key = f"link:cluster:{ev['logical_key']}->{cluster_key}"
    link_exists = conn.execute(
        "SELECT 1 FROM event_links WHERE logical_key = %s LIMIT 1", (link_key,)
    ).fetchone()
    link_created = False
    if link_exists is None and rep_id != event_id:
        conn.execute(
            """
            INSERT INTO event_links (
                logical_key, revision_no, record_kind, supersedes_id,
                src_event_id, dst_event_id, relation_type, score, method_version,
                valid_range, ingested_at, artifact_id, evidence
            )
            VALUES (%s, 1, 'assert', NULL, %s, %s, 'same_incident_cluster', %s, %s, %s, %s, %s, %s)
            """,
            (
                link_key,
                event_id,
                rep_id,
                round(min(1.0, max(0.0, best_score)), 4),
                CLUSTER_METHOD_VERSION,
                ev["valid_range"],
                effective_tk,
                ev["artifact_id"],
                Jsonb(
                    {
                        "cluster_key": cluster_key,
                        "simhash64": str(simhash),
                        "source_domain": ev_domain,
                    }
                ),
            ),
        )
        link_created = True

    return ClusterOutcome(
        cluster_key=cluster_key,
        cluster_id=new_row[0],
        representative_event_id=rep_id,
        created_new=False,
        superseded_cluster=True,
        member_count=new_member_count,
        unique_source_count=new_domain_count,
        link_created=link_created,
    )
