"""Phase 0 PostgreSQL 16 verification: bitemporal no-lookahead, immutability, SKIP LOCKED.

Runs against a real PostgreSQL 16 instance (pgvector + btree_gist) specified by NETON_TEST_DSN.
Skips explicitly ONLY when PostgreSQL is unreachable — never fabricates a pass.
"""

from __future__ import annotations

import hashlib
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID, uuid4

import psycopg
import pytest
from psycopg import errors
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb
from psycopg.types.range import TimestamptzRange

from contracts.core import EventLink, GlobeSnapshot, H3Cells, WorldEvent, compute_h3_cells

REPO_ROOT = Path(__file__).resolve().parents[2]
MIGRATION_SQL = (REPO_ROOT / "db" / "migrations" / "0001_neton_core.sql").read_text(
    encoding="utf-8"
)
MIGRATION_0002_SQL = (REPO_ROOT / "db" / "migrations" / "0002_bitemporal_hardening.sql").read_text(
    encoding="utf-8"
)
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
TEST_DSN = os.environ.get("NETON_TEST_DSN", DEFAULT_DSN)

pytestmark = pytest.mark.postgres


def _check_postgres_reachable() -> str | None:
    try:
        with psycopg.connect(TEST_DSN, connect_timeout=3) as conn:
            conn.execute("SELECT 1")
        return None
    except Exception as exc:
        return f"PostgreSQL unreachable at NETON_TEST_DSN ({exc}); start via `make up`."


@pytest.fixture
def pg_tx() -> Iterator[psycopg.Connection[Any]]:
    reason = _check_postgres_reachable()
    if reason:
        pytest.skip(reason)
    conn = psycopg.connect(TEST_DSN, autocommit=False)
    try:
        yield conn
    finally:
        conn.rollback()
        conn.close()


def _seed_base(conn: psycopg.Connection[Any], tag: str) -> tuple[str, str, str]:
    """Insert isolated source, AOI, and immutable Bronze artifact inside current tx."""
    source_id = f"src_{tag}"
    aoi_id = f"aoi_{tag}"
    raw_bytes = f"neton-artifact-{tag}".encode()
    art_id = hashlib.sha256(raw_bytes).hexdigest()

    conn.execute(
        """
        INSERT INTO sources (source_id, display_name, domain, enabled)
        VALUES (%s, %s, 'earth_sensor', true)
        """,
        (source_id, f"Test Source {tag}"),
    )
    conn.execute(
        """
        INSERT INTO aois (aoi_id, name, status, priority, min_lon, min_lat, max_lon, max_lat)
        VALUES (%s, %s, 'active', 1, -6.4, 35.4, -4.6, 36.6)
        """,
        (aoi_id, f"Test AOI {tag}"),
    )
    conn.execute(
        """
        INSERT INTO artifacts (
            artifact_id, source_id, uri, storage_relpath, compression, content_type,
            raw_size_bytes, stored_size_bytes, stored_sha256, fetched_at
        )
        VALUES (%s, %s, %s, %s, 'zstd', 'application/json', %s, %s, %s, %s)
        """,
        (
            art_id,
            source_id,
            f"https://example.invalid/{tag}",
            f"{art_id[:2]}/{art_id[2:4]}/{art_id}.zst",
            len(raw_bytes),
            len(raw_bytes),
            art_id,
            datetime(2026, 6, 1, 10, 0, tzinfo=UTC),
        ),
    )
    return source_id, aoi_id, art_id


def _insert_event(
    conn: psycopg.Connection[Any],
    *,
    logical_key: str,
    revision_no: int,
    record_kind: str,
    supersedes_id: UUID | None,
    source_id: str,
    aoi_id: str,
    artifact_id: str,
    event_type: str,
    event_time: datetime,
    valid_from: datetime,
    valid_to: datetime | None,
    ingested_at: datetime,
    lat: float = 35.95,
    lon: float = -5.60,
    summary: str = "obs",
) -> UUID:
    cells = compute_h3_cells(lat, lon)
    row = conn.execute(
        """
        INSERT INTO events (
            logical_key, revision_no, record_kind, supersedes_id,
            source_id, source_record_id, aoi_id, event_type,
            severity, confidence, event_time, time_precision,
            valid_range, ingested_at,
            lat, lon, geo_precision, h3_r3, h3_r4, h3_r5, h3_r6, h3_r7,
            summary, payload, artifact_id, provenance_locator
        )
        VALUES (
            %s, %s, %s, %s,
            %s, %s, %s, %s,
            50, 0.9, %s, 'minute',
            %s, %s,
            %s, %s, 'point', %s, %s, %s, %s, %s,
            %s, %s, %s, %s
        )
        RETURNING id
        """,
        (
            logical_key,
            revision_no,
            record_kind,
            supersedes_id,
            source_id,
            logical_key,
            aoi_id,
            event_type,
            event_time,
            TimestamptzRange(valid_from, valid_to, "[)"),
            ingested_at,
            lat,
            lon,
            cells.h3_r3,
            cells.h3_r4,
            cells.h3_r5,
            cells.h3_r6,
            cells.h3_r7,
            summary,
            Jsonb({"summary": summary}),
            artifact_id,
            Jsonb({"json_path": "$.features[0]"}),
        ),
    ).fetchone()
    assert row is not None
    result: UUID = row[0]
    return result


def _insert_link(
    conn: psycopg.Connection[Any],
    *,
    logical_key: str,
    revision_no: int,
    record_kind: str,
    supersedes_id: UUID | None,
    src_event_id: UUID,
    dst_event_id: UUID,
    relation_type: str,
    score: float,
    valid_from: datetime,
    valid_to: datetime | None,
    ingested_at: datetime,
    artifact_id: str,
) -> UUID:
    row = conn.execute(
        """
        INSERT INTO event_links (
            logical_key, revision_no, record_kind, supersedes_id,
            src_event_id, dst_event_id, relation_type, score, method_version,
            valid_range, ingested_at, artifact_id, evidence
        )
        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'h3_join_v1', %s, %s, %s, %s)
        RETURNING id
        """,
        (
            logical_key,
            revision_no,
            record_kind,
            supersedes_id,
            src_event_id,
            dst_event_id,
            relation_type,
            score,
            TimestamptzRange(valid_from, valid_to, "[)"),
            ingested_at,
            artifact_id,
            Jsonb({"ring_k": 1}),
        ),
    ).fetchone()
    assert row is not None
    result: UUID = row[0]
    return result


def _fetch_snapshot(
    conn: psycopg.Connection[Any], t_v: datetime, t_k: datetime, aoi_id: str
) -> GlobeSnapshot:
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute("SELECT * FROM neton_events_at(%s, %s, %s)", (t_v, t_k, aoi_id))
        events = [
            WorldEvent(
                id=r["id"],
                logical_key=r["logical_key"],
                revision_no=r["revision_no"],
                record_kind=r["record_kind"],
                supersedes_id=r["supersedes_id"],
                source_id=r["source_id"],
                source_record_id=r["source_record_id"],
                aoi_id=r["aoi_id"],
                entity_id=r["entity_id"],
                cluster_key=r["cluster_key"],
                event_type=r["event_type"],
                severity=r["severity"],
                confidence=r["confidence"],
                event_time=r["event_time"],
                source_event_time=r["source_event_time"],
                time_precision=r["time_precision"],
                valid_from=r["valid_range"].lower,
                valid_to=r["valid_range"].upper,
                ingested_at=r["ingested_at"],
                knowledge_mode=r["knowledge_mode"],
                lat=r["lat"],
                lon=r["lon"],
                geo_precision=r["geo_precision"],
                geo_radius_m=r["geo_radius_m"],
                h3=H3Cells(
                    h3_r3=r["h3_r3"],
                    h3_r4=r["h3_r4"],
                    h3_r5=r["h3_r5"],
                    h3_r6=r["h3_r6"],
                    h3_r7=r["h3_r7"],
                )
                if r["h3_r3"] is not None
                else None,
                summary=r["summary"],
                payload=r["payload"],
                artifact_id=r["artifact_id"],
                provenance_locator=r["provenance_locator"],
            )
            for r in cur.fetchall()
        ]
        cur.execute("SELECT * FROM neton_event_links_at(%s, %s, %s)", (t_v, t_k, aoi_id))
        links = [
            EventLink(
                id=r["id"],
                logical_key=r["logical_key"],
                revision_no=r["revision_no"],
                record_kind=r["record_kind"],
                supersedes_id=r["supersedes_id"],
                src_event_id=r["src_event_id"],
                dst_event_id=r["dst_event_id"],
                relation_type=r["relation_type"],
                score=r["score"],
                method_version=r["method_version"],
                valid_from=r["valid_range"].lower,
                valid_to=r["valid_range"].upper,
                ingested_at=r["ingested_at"],
                artifact_id=r["artifact_id"],
                evidence=r["evidence"],
            )
            for r in cur.fetchall()
        ]
    return GlobeSnapshot(t_v=t_v, t_k=t_k, aoi_id=aoi_id, events=tuple(events), links=tuple(links))


def test_no_lookahead_event_and_link_at_tk_plus_1s(pg_tx: psycopg.Connection[Any]) -> None:
    tag = uuid4().hex[:8]
    src, aoi, art = _seed_base(pg_tx, tag)
    t_v = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)
    t_k = datetime(2026, 6, 1, 12, 5, 0, tzinfo=UTC)
    t_future = t_k + timedelta(seconds=1)

    ev1 = _insert_event(
        pg_tx,
        logical_key=f"{tag}_ev1",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="earthquake",
        event_time=t_v - timedelta(minutes=2),
        valid_from=t_v - timedelta(minutes=10),
        valid_to=None,
        ingested_at=t_k - timedelta(seconds=30),
        summary="initial-eq",
    )
    ev2 = _insert_event(
        pg_tx,
        logical_key=f"{tag}_ev2",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="thermal_anomaly",
        event_time=t_v - timedelta(minutes=1),
        valid_from=t_v - timedelta(minutes=5),
        valid_to=None,
        ingested_at=t_k,
        summary="initial-firms",
    )
    link1 = _insert_link(
        pg_tx,
        logical_key=f"{tag}_lk1",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        src_event_id=ev1,
        dst_event_id=ev2,
        relation_type="spatiotemporal_cooccurrence",
        score=0.72,
        valid_from=t_v - timedelta(minutes=5),
        valid_to=None,
        ingested_at=t_k,
        artifact_id=art,
    )

    before_bytes = _fetch_snapshot(pg_tx, t_v, t_k, aoi).to_canonical_bytes()

    # Future mutations arriving at T_k + 1s:
    # 1. Brand-new event that physically occurred before T_v
    ev3 = _insert_event(
        pg_tx,
        logical_key=f"{tag}_ev3",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="news_incident",
        event_time=t_v - timedelta(minutes=3),
        valid_from=t_v - timedelta(minutes=3),
        valid_to=None,
        ingested_at=t_future,
        summary="late-gdelt",
    )
    # 2. Superseding revision of ev1
    ev1_v2 = _insert_event(
        pg_tx,
        logical_key=f"{tag}_ev1",
        revision_no=2,
        record_kind="supersede",
        supersedes_id=ev1,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="earthquake",
        event_time=t_v - timedelta(minutes=2),
        valid_from=t_v - timedelta(minutes=10),
        valid_to=None,
        ingested_at=t_future,
        summary="revised-magnitude-eq",
    )
    # 3. Retraction of ev2 (which also invalidates link1 at T_future)
    _insert_event(
        pg_tx,
        logical_key=f"{tag}_ev2",
        revision_no=2,
        record_kind="retract",
        supersedes_id=ev2,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="thermal_anomaly",
        event_time=t_v - timedelta(minutes=1),
        valid_from=t_v - timedelta(minutes=5),
        valid_to=None,
        ingested_at=t_future,
        summary="false-positive-retracted",
    )
    # 4. New link referencing active revision ev1_v2 and late event ev3 (ADR-0006)
    _insert_link(
        pg_tx,
        logical_key=f"{tag}_lk2",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        src_event_id=ev1_v2,
        dst_event_id=ev3,
        relation_type="corroborates",
        score=0.88,
        valid_from=t_v - timedelta(minutes=3),
        valid_to=None,
        ingested_at=t_future,
        artifact_id=art,
    )
    # 5. Supersede link1 at T_future
    _insert_link(
        pg_tx,
        logical_key=f"{tag}_lk1",
        revision_no=2,
        record_kind="supersede",
        supersedes_id=link1,
        src_event_id=ev1,
        dst_event_id=ev2,
        relation_type="spatiotemporal_cooccurrence",
        score=0.95,
        valid_from=t_v - timedelta(minutes=5),
        valid_to=None,
        ingested_at=t_future,
        artifact_id=art,
    )

    after_bytes = _fetch_snapshot(pg_tx, t_v, t_k, aoi).to_canonical_bytes()
    assert after_bytes == before_bytes, "Lookahead leak: G(T_v, T_k) changed after T_k + 1s inserts"

    # At T_k + 1s, retracted ev2 MUST stay gone (never resurrect v1), ev1 shows v2, ev3 appears.
    future_snap = _fetch_snapshot(pg_tx, t_v, t_future, aoi)
    keys = {e.logical_key: e for e in future_snap.events}
    assert f"{tag}_ev2" not in keys, "Retracted event resurrected prior assert revision!"
    assert keys[f"{tag}_ev1"].summary == "revised-magnitude-eq"
    assert f"{tag}_ev3" in keys
    link_keys = {lk.logical_key for lk in future_snap.links}
    assert f"{tag}_lk2" in link_keys
    assert f"{tag}_lk1" not in link_keys, "Link attached to retracted event should be hidden!"


def test_link_endpoint_lookahead_excluded(pg_tx: psycopg.Connection[Any]) -> None:
    """Even if a link were stamped <= T_k, referencing a future event revision must be blocked."""
    tag = uuid4().hex[:8]
    src, aoi, art = _seed_base(pg_tx, tag)
    t_v = datetime(2026, 6, 2, 0, 0, tzinfo=UTC)
    t_k = datetime(2026, 6, 2, 0, 5, tzinfo=UTC)

    ev1 = _insert_event(
        pg_tx,
        logical_key=f"{tag}_a",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="earthquake",
        event_time=t_v,
        valid_from=t_v,
        valid_to=None,
        ingested_at=t_k,
    )
    ev2_future = _insert_event(
        pg_tx,
        logical_key=f"{tag}_b",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="weather_alert",
        event_time=t_v,
        valid_from=t_v,
        valid_to=None,
        ingested_at=t_k + timedelta(seconds=10),
    )
    _insert_link(
        pg_tx,
        logical_key=f"{tag}_bad_lk",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        src_event_id=ev1,
        dst_event_id=ev2_future,
        relation_type="corroborates",
        score=0.5,
        valid_from=t_v,
        valid_to=None,
        ingested_at=t_k,
        artifact_id=art,
    )
    snap = _fetch_snapshot(pg_tx, t_v, t_k, aoi)
    assert snap.links == ()


def test_immutability_triggers_block_update_and_delete(pg_tx: psycopg.Connection[Any]) -> None:
    tag = uuid4().hex[:8]
    src, aoi, art = _seed_base(pg_tx, tag)
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    ev_id = _insert_event(
        pg_tx,
        logical_key=f"{tag}_imm_ev",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="earthquake",
        event_time=t0,
        valid_from=t0,
        valid_to=None,
        ingested_at=t0,
    )
    # Artifacts UPDATE/DELETE
    with pytest.raises(errors.RestrictViolation), pg_tx.transaction():
        pg_tx.execute(
            "UPDATE artifacts SET content_type = 'text/plain' WHERE artifact_id = %s",
            (art,),
        )
    with pytest.raises(errors.RestrictViolation), pg_tx.transaction():
        pg_tx.execute("DELETE FROM artifacts WHERE artifact_id = %s", (art,))

    # Events UPDATE/DELETE
    with pytest.raises(errors.RestrictViolation), pg_tx.transaction():
        pg_tx.execute("UPDATE events SET summary = 'mutated' WHERE id = %s", (ev_id,))
    with pytest.raises(errors.RestrictViolation), pg_tx.transaction():
        pg_tx.execute("DELETE FROM events WHERE id = %s", (ev_id,))

    # Experiments UPDATE/DELETE
    exp_row = pg_tx.execute(
        """
        INSERT INTO experiments (
            run_name, model_family, baseline_tier, target_definition, horizon, cv_scheme,
            fold_index, train_window, eval_window, purge_gap, embargo_gap
        )
        VALUES (%s, 'base_rate', 'baseline_a', 'port_slowdown', '24h', 'purged_walk_forward',
                0, '[2026-01-01T00:00Z, 2026-02-01T00:00Z)',
                '[2026-02-02T00:00Z, 2026-03-01T00:00Z)', interval '24 hours', interval '6 hours')
        RETURNING experiment_id
        """,
        (f"exp_{tag}",),
    ).fetchone()
    assert exp_row is not None
    with pytest.raises(errors.RestrictViolation), pg_tx.transaction():
        pg_tx.execute(
            "UPDATE experiments SET pr_auc = 0.99 WHERE experiment_id = %s",
            (exp_row[0],),
        )


def test_ddl_check_and_exclusion_constraints(pg_tx: psycopg.Connection[Any]) -> None:
    tag = uuid4().hex[:8]
    src, aoi, art = _seed_base(pg_tx, tag)
    t0 = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)

    # Reject empty/reversed valid_range
    with pytest.raises(errors.CheckViolation), pg_tx.transaction():
        pg_tx.execute(
            """
            INSERT INTO events (
                logical_key, revision_no, record_kind, source_id, source_record_id, aoi_id,
                event_type, event_time, valid_range, ingested_at, artifact_id, provenance_locator
            ) VALUES (
                %s, 1, 'assert', %s, 'x', %s, 'earthquake', %s,
                'empty'::tstzrange, %s, %s, '{"p":"$"}'
            )
            """,
            (f"{tag}_empty", src, aoi, t0, t0, art),
        )

    # Reject overlapping train_window and eval_window in experiments
    with pytest.raises(errors.CheckViolation), pg_tx.transaction():
        pg_tx.execute(
            """
            INSERT INTO experiments (
                run_name, model_family, baseline_tier, target_definition, horizon, cv_scheme,
                fold_index, train_window, eval_window, purge_gap, embargo_gap
            ) VALUES (
                %s, 'lgbm', 'model_c', 'anomaly', '24h', 'walk_forward', 0,
                '[2026-01-01T00:00Z, 2026-02-10T00:00Z)',
                '[2026-02-01T00:00Z, 2026-03-01T00:00Z)',
                interval '0', interval '0'
            )
            """,
            (f"overlap_{tag}",),
        )

    # Reject generic RELATED_TO link
    ev1 = _insert_event(
        pg_tx,
        logical_key=f"{tag}_c1",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="earthquake",
        event_time=t0,
        valid_from=t0,
        valid_to=None,
        ingested_at=t0,
    )
    ev2 = _insert_event(
        pg_tx,
        logical_key=f"{tag}_c2",
        revision_no=1,
        record_kind="assert",
        supersedes_id=None,
        source_id=src,
        aoi_id=aoi,
        artifact_id=art,
        event_type="wildfire",
        event_time=t0,
        valid_from=t0,
        valid_to=None,
        ingested_at=t0,
    )
    with pytest.raises(errors.CheckViolation), pg_tx.transaction():
        pg_tx.execute(
            """
            INSERT INTO event_links (
                logical_key, revision_no, record_kind, src_event_id, dst_event_id,
                relation_type, score, method_version, valid_range, ingested_at,
                artifact_id, evidence
            ) VALUES (%s, 1, 'assert', %s, %s, 'RELATED_TO', 0.5, 'v1', %s, %s, %s, '{"k":1}')
            """,
            (f"{tag}_rel", ev1, ev2, TimestamptzRange(t0, None, "[)"), t0, art),
        )

    # Reject overlapping hard identifier assignment across two entities (GiST EXCLUDE)
    e1 = pg_tx.execute(
        "INSERT INTO entities (entity_type, canonical_name) "
        "VALUES ('port', 'Algeciras') RETURNING entity_id"
    ).fetchone()
    e2 = pg_tx.execute(
        "INSERT INTO entities (entity_type, canonical_name) "
        "VALUES ('port', 'Duplicate') RETURNING entity_id"
    ).fetchone()
    assert e1 is not None and e2 is not None
    pg_tx.execute(
        """
        INSERT INTO entity_identifiers (entity_id, id_scheme, id_value, valid_range)
        VALUES (%s, 'UNLOCODE', %s, %s)
        """,
        (e1[0], f"T{tag.upper()}", TimestamptzRange(t0, None, "[)")),
    )
    with pytest.raises(errors.ExclusionViolation), pg_tx.transaction():
        pg_tx.execute(
            """
            INSERT INTO entity_identifiers (entity_id, id_scheme, id_value, valid_range)
            VALUES (%s, 'UNLOCODE', %s, %s)
            """,
            (e2[0], f"T{tag.upper()}", TimestamptzRange(t0 + timedelta(days=1), None, "[)")),
        )


def test_outbox_skip_locked_concurrency() -> None:
    reason = _check_postgres_reachable()
    if reason:
        pytest.skip(reason)

    tag = uuid4().hex[:8]
    job_type = f"phase0_test_{tag}"
    keys = [f"{job_type}:{i}" for i in range(6)]
    claim_sql = """
        WITH next_jobs AS (
            SELECT id
            FROM outbox_jobs
            WHERE status = 'pending'
              AND job_type = %s
              AND available_at <= clock_timestamp()
            ORDER BY priority ASC, available_at ASC, id ASC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE outbox_jobs AS o
        SET status = 'processing',
            attempts = o.attempts + 1,
            locked_by = %s,
            locked_at = clock_timestamp(),
            updated_at = clock_timestamp()
        FROM next_jobs
        WHERE o.id = next_jobs.id
        RETURNING o.idempotency_key;
    """

    with psycopg.connect(TEST_DSN, autocommit=True) as admin:
        for k in keys:
            admin.execute(
                "INSERT INTO outbox_jobs (job_type, idempotency_key, payload) "
                "VALUES (%s, %s, '{}'::jsonb)",
                (job_type, k),
            )

    def _claim(worker_id: str) -> set[str]:
        with psycopg.connect(TEST_DSN, autocommit=False) as conn:
            rows = conn.execute(claim_sql, (job_type, 3, worker_id)).fetchall()
            conn.commit()
            return {r[0] for r in rows}

    try:
        with ThreadPoolExecutor(max_workers=2) as pool:
            f1 = pool.submit(_claim, f"w1_{tag}")
            f2 = pool.submit(_claim, f"w2_{tag}")
            c1, c2 = f1.result(), f2.result()

        assert c1.isdisjoint(c2), f"Duplicate SKIP LOCKED claims: {c1 & c2}"
        assert c1 | c2 == set(keys), f"Missing claimed jobs: {set(keys) - (c1 | c2)}"
    finally:
        with psycopg.connect(TEST_DSN, autocommit=True) as admin:
            admin.execute("DELETE FROM outbox_jobs WHERE job_type = %s", (job_type,))


def test_migration_is_idempotent() -> None:
    reason = _check_postgres_reachable()
    if reason:
        pytest.skip(reason)
    with psycopg.connect(TEST_DSN, autocommit=True) as conn:
        conn.execute(MIGRATION_SQL)
        conn.execute(MIGRATION_0002_SQL)
