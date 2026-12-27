"""Phase 1A tests for migration 0002 bitemporal chain integrity & ADR-0006 link pinning."""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import errors
from psycopg.types.json import Jsonb
from psycopg.types.range import TimestamptzRange

from pipeline.spatial import compute_h3_cells

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
TEST_DSN = os.environ.get("NETON_TEST_DSN", DEFAULT_DSN)

pytestmark = pytest.mark.postgres


@pytest.fixture
def pg_tx() -> Iterator[psycopg.Connection[Any]]:
    try:
        conn = psycopg.connect(TEST_DSN, autocommit=False, connect_timeout=3)
    except Exception as exc:
        pytest.skip(f"PostgreSQL unreachable ({exc})")
    try:
        with conn.transaction(force_rollback=True):
            yield conn
    finally:
        conn.close()


def _seed(conn: psycopg.Connection[Any], tag: str) -> tuple[str, str, str, str]:
    src = f"h02_{tag}"
    aoi_in = f"in_{tag}"
    aoi_out = f"out_{tag}"
    art = hashlib.sha256(f"art-{tag}".encode()).hexdigest()
    conn.execute(
        "INSERT INTO sources (source_id, display_name, domain, enabled) "
        "VALUES (%s, %s, 'earth_sensor', true)",
        (src, src),
    )
    conn.execute(
        "INSERT INTO aois (aoi_id, name, status, min_lon, min_lat, max_lon, max_lat) "
        "VALUES (%s, 'in', 'active', -6.4, 35.4, -4.6, 36.6)",
        (aoi_in,),
    )
    conn.execute(
        "INSERT INTO aois (aoi_id, name, status, min_lon, min_lat, max_lon, max_lat) "
        "VALUES (%s, 'out', 'active', 0.0, 40.0, 2.0, 42.0)",
        (aoi_out,),
    )
    conn.execute(
        """
        INSERT INTO artifacts (
            artifact_id, source_id, uri, storage_relpath, compression, content_type,
            raw_size_bytes, stored_size_bytes, stored_sha256, fetched_at
        ) VALUES (%s, %s, 'https://example.invalid', %s, 'zstd', 'application/json', 10, 10, %s, %s)
        """,
        (art, src, f"{art[:2]}/{art[2:4]}/{art}.zst", art, datetime(2026, 6, 1, tzinfo=UTC)),
    )
    return src, aoi_in, aoi_out, art


def _ins_event(
    conn: psycopg.Connection[Any],
    *,
    key: str,
    rev: int,
    kind: str,
    supersedes: UUID | None,
    src: str,
    aoi: str,
    art: str,
    tv: datetime,
    tk: datetime,
) -> UUID:
    c = compute_h3_cells(35.95, -5.60)
    row = conn.execute(
        """
        INSERT INTO events (
            logical_key, revision_no, record_kind, supersedes_id,
            source_id, source_record_id, aoi_id, event_type,
            event_time, valid_range, ingested_at,
            lat, lon, geo_precision, h3_r3, h3_r4, h3_r5, h3_r6, h3_r7,
            artifact_id, provenance_locator
        ) VALUES (
            %s, %s, %s, %s,
            %s, %s, %s, 'earthquake',
            %s, %s, %s,
            35.95, -5.60, 'point', %s, %s, %s, %s, %s,
            %s, %s
        ) RETURNING id
        """,
        (
            key,
            rev,
            kind,
            supersedes,
            src,
            key,
            aoi,
            tv,
            TimestamptzRange(tv, None, "[)"),
            tk,
            c.h3_r3,
            c.h3_r4,
            c.h3_r5,
            c.h3_r6,
            c.h3_r7,
            art,
            Jsonb({"p": "$"}),
        ),
    ).fetchone()
    assert row is not None
    return UUID(str(row[0]))


def test_cross_key_supersede_blocked(pg_tx: psycopg.Connection[Any]) -> None:
    tag = uuid4().hex[:8]
    src, aoi_in, _, art = _seed(pg_tx, tag)
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    ev_a = _ins_event(
        pg_tx,
        key=f"{tag}_a",
        rev=1,
        kind="assert",
        supersedes=None,
        src=src,
        aoi=aoi_in,
        art=art,
        tv=t0,
        tk=t0,
    )
    with pytest.raises((errors.ForeignKeyViolation, errors.CheckViolation)), pg_tx.transaction():
        _ins_event(
            pg_tx,
            key=f"{tag}_b",
            rev=2,
            kind="supersede",
            supersedes=ev_a,  # Wrong logical_key!
            src=src,
            aoi=aoi_in,
            art=art,
            tv=t0,
            tk=t0 + timedelta(seconds=5),
        )


def test_backdated_ingested_at_and_revision_gap_blocked(pg_tx: psycopg.Connection[Any]) -> None:
    tag = uuid4().hex[:8]
    src, aoi_in, _, art = _seed(pg_tx, tag)
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    ev_v1 = _ins_event(
        pg_tx,
        key=f"{tag}_m",
        rev=1,
        kind="assert",
        supersedes=None,
        src=src,
        aoi=aoi_in,
        art=art,
        tv=t0,
        tk=t0,
    )
    # Backdated ingested_at < prev.ingested_at
    with pytest.raises(errors.CheckViolation), pg_tx.transaction():
        _ins_event(
            pg_tx,
            key=f"{tag}_m",
            rev=2,
            kind="supersede",
            supersedes=ev_v1,
            src=src,
            aoi=aoi_in,
            art=art,
            tv=t0,
            tk=t0 - timedelta(seconds=1),
        )
    # Non-contiguous revision_no (1 -> 3)
    with pytest.raises(errors.CheckViolation), pg_tx.transaction():
        _ins_event(
            pg_tx,
            key=f"{tag}_m",
            rev=3,
            kind="supersede",
            supersedes=ev_v1,
            src=src,
            aoi=aoi_in,
            art=art,
            tv=t0,
            tk=t0 + timedelta(seconds=5),
        )


def test_adr0006_endpoint_revision_hides_stale_link(pg_tx: psycopg.Connection[Any]) -> None:
    """When ev1 v1 is superseded by v2, pinned link to v1 disappears at T1."""
    tag = uuid4().hex[:8]
    src, aoi_in, aoi_out, art = _seed(pg_tx, tag)
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    t1 = t0 + timedelta(minutes=5)

    ev1_v1 = _ins_event(
        pg_tx,
        key=f"{tag}_e1",
        rev=1,
        kind="assert",
        supersedes=None,
        src=src,
        aoi=aoi_in,
        art=art,
        tv=t0,
        tk=t0,
    )
    ev2_v1 = _ins_event(
        pg_tx,
        key=f"{tag}_e2",
        rev=1,
        kind="assert",
        supersedes=None,
        src=src,
        aoi=aoi_in,
        art=art,
        tv=t0,
        tk=t0,
    )
    pg_tx.execute(
        """
        INSERT INTO event_links (
            logical_key, revision_no, record_kind, src_event_id, dst_event_id,
            relation_type, score, method_version, valid_range, ingested_at, artifact_id, evidence
        ) VALUES (%s, 1, 'assert', %s, %s, 'corroborates', 0.8, 'v1', %s, %s, %s, '{"k":1}')
        """,
        (f"{tag}_lk", ev1_v1, ev2_v1, TimestamptzRange(t0, None, "[)"), t0, art),
    )

    # At T0 both endpoints are pinned at v1 -> link visible.
    at_t0 = pg_tx.execute(
        "SELECT logical_key FROM neton_event_links_at(%s, %s, %s)", (t0, t0, aoi_in)
    ).fetchall()
    assert [r[0] for r in at_t0] == [f"{tag}_lk"]

    # Supersede ev1 -> v2 (moved outside AOI) at T1.
    _ins_event(
        pg_tx,
        key=f"{tag}_e1",
        rev=2,
        kind="supersede",
        supersedes=ev1_v1,
        src=src,
        aoi=aoi_out,
        art=art,
        tv=t0,
        tk=t1,
    )

    # Past replay at T0 MUST still show the link.
    still_t0 = pg_tx.execute(
        "SELECT logical_key FROM neton_event_links_at(%s, %s, %s)", (t0, t0, aoi_in)
    ).fetchall()
    assert [r[0] for r in still_t0] == [f"{tag}_lk"]

    # Replay at T1 must suppress stale link pointing to obsolete ev1_v1 (with or without AOI).
    at_t1_aoi = pg_tx.execute(
        "SELECT logical_key FROM neton_event_links_at(%s, %s, %s)", (t0, t1, aoi_in)
    ).fetchall()
    at_t1_all = pg_tx.execute(
        "SELECT logical_key FROM neton_event_links_at(%s, %s, NULL)", (t0, t1)
    ).fetchall()
    assert at_t1_aoi == []
    assert at_t1_all == []
