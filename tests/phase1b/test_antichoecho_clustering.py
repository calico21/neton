"""Phase 1B tests: deterministic anti-echo clustering & bitemporal no-lookahead."""

from __future__ import annotations

import io
import os
import zipfile
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from uuid import UUID

import psycopg
import pytest

from collectors.gdelt import ingest_gdelt_zip
from contracts.core import load_aoi_configs
from lake.bronze import BronzeStore
from pipeline.clustering import assign_event_to_cluster

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
TEST_DSN = os.environ.get("NETON_TEST_DSN", DEFAULT_DSN)

pytestmark = pytest.mark.postgres


def _row(geid: str, url: str, root: str, a1: str, a2: str, lat: float, lon: float) -> str:
    cols = [""] * 61
    cols[0] = geid
    cols[1] = "20261227"
    cols[5] = a1
    cols[6] = a1
    cols[15] = a2
    cols[16] = a2
    cols[26] = f"{root}0"
    cols[28] = root
    cols[29] = "4"
    cols[30] = "-5.0"
    cols[51] = "4"
    cols[52] = "Algeciras, Spain"
    cols[53] = "SP"
    cols[56] = f"{lat:.4f}"
    cols[57] = f"{lon:.4f}"
    cols[59] = "20261227090000"
    cols[60] = url
    return "\t".join(cols)


def _zip_rows(rows: list[str]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("20261227090000.export.CSV", ("\n".join(rows) + "\n").encode("utf-8"))
    return buf.getvalue()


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


def test_echo_storm_collapses_into_one_cluster_without_lookahead(
    pg_tx: psycopg.Connection[Any], tmp_path: Path
) -> None:
    aoi = next(
        a
        for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml")
        if a.aoi_id == "gibraltar_wmed"
    )
    bronze = BronzeStore(tmp_path / "bronze")
    t0 = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
    t_late = t0 + timedelta(seconds=10)

    # 8 syndicated/duplicate reports across 3 distinct domains + 2 distinct incidents.
    domains = ["reuters.example", "apnews.example", "reuters.example", "eldiario.example"]
    echo_rows = [
        _row(
            str(88000000 + i),
            f"https://{domains[i % len(domains)]}/world/"
            f"algeciras-port-crane-strike-halts-containers?utm_source=s{i}",
            "14",
            "ESP",
            "ESPPORT",
            36.13,
            -5.44,
        )
        for i in range(8)
    ]
    distinct_a = _row(
        "88000101",
        "https://maritime.example/gibraltar-tanker-collision-response",
        "19",
        "MAR",
        "GIB",
        35.95,
        -5.60,
    )
    distinct_b = _row(
        "88000102",
        "https://energy.example/cadiz-wind-substation-maintenance-schedule",
        "04",
        "ESP",
        "EU",
        36.45,
        -6.10,
    )

    # Ingest 7 echoes + 2 distinct at T0; hold 8th echo until T0 + 10s.
    ingest_gdelt_zip(
        raw_zip_bytes=_zip_rows([*echo_rows[:7], distinct_a, distinct_b]),
        uri="https://data.gdeltproject.org/gdeltv2/test_t0.export.CSV.zip",
        fetched_at=t0,
        ingested_at=t0,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    ev_rows_t0 = pg_tx.execute(
        "SELECT id FROM events WHERE logical_key LIKE 'gdelt:ev:8800%' ORDER BY logical_key ASC"
    ).fetchall()
    assert len(ev_rows_t0) == 9
    for (eid,) in ev_rows_t0:
        assign_event_to_cluster(pg_tx, UUID(str(eid)), as_of_tk=t0)

    # At T0: 3 clusters total (1 echo cluster of 7 members / 3 unique domains + 2 singletons).
    t_v = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    clusters_t0 = pg_tx.execute(
        """
        SELECT logical_key, member_count, unique_source_count
        FROM neton_event_clusters_at(%s, %s, %s)
        WHERE logical_key LIKE 'cluster:gdelt:gdelt:ev:8800%%'
        ORDER BY member_count DESC
        """,
        (t_v, t0, aoi.aoi_id),
    ).fetchall()
    assert len(clusters_t0) == 3
    assert clusters_t0[0][1] == 7
    assert clusters_t0[0][2] == 3

    # Ingest 8th echo at T0 + 10s and cluster it.
    ingest_gdelt_zip(
        raw_zip_bytes=_zip_rows([echo_rows[7]]),
        uri="https://data.gdeltproject.org/gdeltv2/test_t1.export.CSV.zip",
        fetched_at=t_late,
        ingested_at=t_late,
        aoi=aoi,
        bronze=bronze,
        conn=pg_tx,
    )
    late_id = pg_tx.execute(
        "SELECT id FROM events WHERE logical_key = 'gdelt:ev:88000007'"
    ).fetchone()
    assert late_id is not None
    out_late = assign_event_to_cluster(pg_tx, UUID(str(late_id[0])), as_of_tk=t_late)
    assert out_late is not None
    assert out_late.superseded_cluster is True
    assert out_late.member_count == 8

    # Past replay at T0 MUST STILL show member_count=7 (no lookahead!).
    past_echo = pg_tx.execute(
        """
        SELECT member_count FROM neton_event_clusters_at(%s, %s, %s)
        WHERE logical_key = %s
        """,
        (t_v, t0, aoi.aoi_id, out_late.cluster_key),
    ).fetchone()
    assert past_echo is not None and past_echo[0] == 7

    # same_incident_cluster links exist for the 7 non-representative members.
    lk_count = pg_tx.execute(
        """
        SELECT count(*) FROM event_links
        WHERE relation_type = 'same_incident_cluster'
          AND logical_key LIKE 'link:cluster:gdelt:ev:8800%%'
        """
    ).fetchone()
    assert lk_count is not None and lk_count[0] == 7
