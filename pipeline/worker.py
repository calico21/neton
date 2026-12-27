"""Minimal FOR UPDATE SKIP LOCKED outbox_jobs worker for clustering & spatial linking.

Usage:
    .venv/bin/python -m pipeline.worker --once [--max-jobs 500] [--batch-size 25]
"""

from __future__ import annotations

import argparse
import os
import socket
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any
from uuid import UUID

import psycopg
from psycopg.types.json import Jsonb

from pipeline.clustering import assign_event_to_cluster
from pipeline.linker import link_event_to_infra_and_cooccurrences

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
SUPPORTED_JOB_TYPES = ("event_postprocess", "event_ingested", "event_superseded")


@dataclass(frozen=True, slots=True)
class WorkerStats:
    """Summary of one worker drain run."""

    claimed: int = 0
    succeeded: int = 0
    retried: int = 0
    dead_lettered: int = 0
    clusters_created: int = 0
    clusters_superseded: int = 0
    cluster_links_created: int = 0
    infra_links_created: int = 0
    cooc_links_created: int = 0


def claim_jobs(
    conn: psycopg.Connection[Any],
    *,
    worker_id: str,
    batch_size: int = 25,
    job_types: tuple[str, ...] = SUPPORTED_JOB_TYPES,
) -> list[tuple[int, str, str, dict[str, Any], int, int]]:
    """Atomically claim pending jobs via FOR UPDATE SKIP LOCKED."""
    rows = conn.execute(
        """
        WITH next_jobs AS (
            SELECT id
            FROM outbox_jobs
            WHERE status = 'pending'
              AND job_type = ANY(%s)
              AND available_at <= clock_timestamp()
            ORDER BY priority ASC, available_at ASC, id ASC
            LIMIT %s
            FOR UPDATE SKIP LOCKED
        )
        UPDATE outbox_jobs AS o
        SET
            status = 'processing',
            attempts = o.attempts + 1,
            locked_by = %s,
            locked_at = clock_timestamp(),
            updated_at = clock_timestamp()
        FROM next_jobs
        WHERE o.id = next_jobs.id
        RETURNING o.id, o.job_type, o.idempotency_key, o.payload, o.attempts, o.max_attempts
        """,
        (list(job_types), batch_size, worker_id),
    ).fetchall()
    return [(int(r[0]), str(r[1]), str(r[2]), dict(r[3]), int(r[4]), int(r[5])) for r in rows]


def _default_handler(
    conn: psycopg.Connection[Any], job_type: str, payload: dict[str, Any]
) -> dict[str, int]:
    if job_type not in SUPPORTED_JOB_TYPES:
        raise ValueError(f"Unsupported job_type: {job_type!r}")
    raw_event_id = payload.get("event_id")
    if not raw_event_id:
        raise ValueError("Job payload missing 'event_id'")
    ev_id = UUID(str(raw_event_id))

    cl_created = 0
    cl_superseded = 0
    cl_links = 0
    cluster_res = assign_event_to_cluster(conn, ev_id)
    if cluster_res is not None:
        cl_created = int(cluster_res.created_new)
        cl_superseded = int(cluster_res.superseded_cluster)
        cl_links = int(cluster_res.link_created)

    link_res = link_event_to_infra_and_cooccurrences(conn, ev_id)
    return {
        "clusters_created": cl_created,
        "clusters_superseded": cl_superseded,
        "cluster_links_created": cl_links,
        "infra_links_created": link_res.infra_links_created,
        "cooc_links_created": link_res.cooccurrence_links_created,
    }


def run_worker_once(
    conn: psycopg.Connection[Any],
    *,
    worker_id: str | None = None,
    batch_size: int = 25,
    max_jobs: int = 500,
    job_types: tuple[str, ...] = SUPPORTED_JOB_TYPES,
    handler: Callable[[psycopg.Connection[Any], str, dict[str, Any]], dict[str, int]] | None = None,
) -> WorkerStats:
    """Drain currently available outbox jobs once (gracefully exits when idle or max_jobs hit)."""
    wid = worker_id or f"{socket.gethostname()}:{os.getpid()}"
    proc = handler or _default_handler

    claimed = 0
    succeeded = 0
    retried = 0
    dead = 0
    cl_created = 0
    cl_superseded = 0
    cl_links = 0
    infra_links = 0
    cooc_links = 0

    while claimed < max_jobs:
        limit = min(batch_size, max_jobs - claimed)
        with conn.transaction():
            jobs = claim_jobs(conn, worker_id=wid, batch_size=limit, job_types=job_types)
        if not jobs:
            break

        for job_id, job_type, idem_key, payload, attempts, max_attempts in jobs:
            claimed += 1
            try:
                with conn.transaction():
                    delta = proc(conn, job_type, payload)
                    conn.execute(
                        """
                        UPDATE outbox_jobs
                        SET status = 'succeeded',
                            completed_at = clock_timestamp(),
                            updated_at = clock_timestamp()
                        WHERE id = %s AND locked_by = %s
                        """,
                        (job_id, wid),
                    )
                succeeded += 1
                cl_created += delta.get("clusters_created", 0)
                cl_superseded += delta.get("clusters_superseded", 0)
                cl_links += delta.get("cluster_links_created", 0)
                infra_links += delta.get("infra_links_created", 0)
                cooc_links += delta.get("cooc_links_created", 0)
            except Exception as exc:
                err_msg = str(exc)[:1024]
                with conn.transaction():
                    if attempts >= max_attempts:
                        conn.execute(
                            """
                            UPDATE outbox_jobs
                            SET status = 'dead',
                                locked_by = NULL,
                                locked_at = NULL,
                                last_error = %s,
                                updated_at = clock_timestamp()
                            WHERE id = %s AND locked_by = %s
                            """,
                            (err_msg, job_id, wid),
                        )
                        conn.execute(
                            """
                            INSERT INTO dlq_events (
                                outbox_job_id, source_id, error_class, error_message,
                                retryable, raw_snippet, context
                            )
                            VALUES (%s, %s, %s, %s, false, %s, %s)
                            """,
                            (
                                job_id,
                                payload.get("source_id"),
                                type(exc).__name__,
                                err_msg,
                                idem_key,
                                Jsonb(
                                    {"job_type": job_type, "attempts": attempts, "payload": payload}
                                ),
                            ),
                        )
                        dead += 1
                    else:
                        backoff_s = min(60.0, float(2 ** min(attempts, 6)))
                        conn.execute(
                            """
                            UPDATE outbox_jobs
                            SET status = 'pending',
                                available_at = clock_timestamp() + make_interval(secs => %s),
                                locked_by = NULL,
                                locked_at = NULL,
                                last_error = %s,
                                updated_at = clock_timestamp()
                            WHERE id = %s AND locked_by = %s
                            """,
                            (backoff_s, err_msg, job_id, wid),
                        )
                        retried += 1

    return WorkerStats(
        claimed=claimed,
        succeeded=succeeded,
        retried=retried,
        dead_lettered=dead,
        clusters_created=cl_created,
        clusters_superseded=cl_superseded,
        cluster_links_created=cl_links,
        infra_links_created=infra_links,
        cooc_links_created=cooc_links,
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Drain Neton outbox_jobs via SKIP LOCKED")
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--once", action="store_true", help="Exit once queue is empty")
    parser.add_argument("--batch-size", type=int, default=25)
    parser.add_argument("--max-jobs", type=int, default=500)
    parser.add_argument("--worker-id", default=None)
    args = parser.parse_args(argv)

    with psycopg.connect(args.dsn, autocommit=True) as conn:
        stats = run_worker_once(
            conn,
            worker_id=args.worker_id,
            batch_size=args.batch_size,
            max_jobs=args.max_jobs,
        )
    print(f"WORKER: {stats}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
