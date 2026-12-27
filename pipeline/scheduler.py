"""Polite continuous background collector loop with error isolation & heartbeat JSON.

Usage:
    .venv/bin/python -m pipeline.scheduler --once
    .venv/bin/python -m pipeline.scheduler
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import random
import signal
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import psycopg

from collectors.celestrak import fetch_and_ingest_celestrak
from collectors.cyber import fetch_and_ingest_cyber
from collectors.digitraffic_ais import fetch_and_ingest_digitraffic_ais
from collectors.firms import fetch_and_ingest_firms
from collectors.gdelt import fetch_and_ingest_gdelt
from collectors.ign_quakes import fetch_and_ingest_ign
from collectors.open_meteo import fetch_and_ingest_open_meteo
from collectors.opensky import fetch_and_ingest_opensky
from collectors.osm_dense import fetch_and_ingest_dense_infra
from collectors.sentinel2 import fetch_and_ingest_latest_sentinel2
from collectors.usgs import fetch_and_ingest_usgs
from contracts.core import AoiConfig, load_aoi_configs
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.worker import run_worker_once
from sar.sentinel1_cfar import fetch_and_detect_sentinel1_quicklook

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
HEARTBEAT_PATH = Path("data/scheduler_heartbeat.json")
_LOG = logging.getLogger("neton.scheduler")


@dataclass(slots=True)
class JobSpec:
    name: str
    interval_sec: int
    fn: Callable[[], str]
    last_run_mono: float = 0.0
    last_status: str = "pending"
    last_message: str = ""
    last_utc: str | None = None


def _write_heartbeat(specs: list[JobSpec], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "updated_at": datetime.now(UTC).isoformat(),
        "jobs": {
            s.name: {
                "interval_sec": s.interval_sec,
                "status": s.last_status,
                "message": s.last_message,
                "last_utc": s.last_utc,
            }
            for s in specs
        },
    }
    path.write_text(json.dumps(doc, indent=2), encoding="utf-8")


def _build_jobs(
    *,
    dsn: str,
    bronze: BronzeStore,
    silver: SilverStore,
    gib: AoiConfig,
    baltic: AoiConfig,
    include_heavy_once: bool = True,
) -> list[JobSpec]:
    def _run_with_conn(fn: Callable[[psycopg.Connection[Any]], str]) -> str:
        with psycopg.connect(dsn, autocommit=False) as conn:
            return fn(conn)

    jobs: list[JobSpec] = [
        JobSpec(
            "opensky",
            240,
            lambda: _run_with_conn(
                lambda c: str(
                    fetch_and_ingest_opensky(
                        aoi=gib, bronze=bronze, silver=silver, conn=c, snapshots=1, interval_sec=0
                    )[0]
                )
            ),
        ),
        JobSpec(
            "digitraffic_ais",
            180,
            lambda: _run_with_conn(
                lambda c: str(
                    fetch_and_ingest_digitraffic_ais(
                        aoi=baltic, bronze=bronze, silver=silver, conn=c
                    )
                )
            ),
        ),
        JobSpec(
            "ign_quakes",
            600,
            lambda: _run_with_conn(lambda c: str(fetch_and_ingest_ign(aoi=gib, bronze=bronze, conn=c))),
        ),
        JobSpec(
            "usgs_quakes",
            900,
            lambda: _run_with_conn(
                lambda c: str(
                    fetch_and_ingest_usgs(
                        aoi=gib,
                        start=datetime.now(UTC) - timedelta(days=90),
                        end=datetime.now(UTC),
                        bronze=bronze,
                        conn=c,
                    )
                )
            ),
        ),
        JobSpec(
            "open_meteo",
            1800,
            lambda: _run_with_conn(
                lambda c: str(
                    fetch_and_ingest_open_meteo(aoi=gib, bronze=bronze, silver=silver, conn=c)
                )
            ),
        ),
        JobSpec(
            "gdelt_latest",
            900,
            lambda: _run_with_conn(
                lambda c: str(fetch_and_ingest_gdelt(aoi=gib, bronze=bronze, conn=c, slices=2))
            ),
        ),
        JobSpec(
            "celestrak",
            21600,
            lambda: _run_with_conn(lambda c: str(fetch_and_ingest_celestrak(bronze=bronze, conn=c))),
        ),
        JobSpec(
            "cyber",
            1800,
            lambda: _run_with_conn(lambda c: str(fetch_and_ingest_cyber(aoi=gib, bronze=bronze, conn=c))),
        ),
        JobSpec(
            "firms",
            1800,
            lambda: _run_with_conn(
                lambda c: str(
                    fetch_and_ingest_firms(aoi=gib, bronze=bronze, conn=c)
                    or "SKIPPED (missing FIRMS_MAP_KEY)"
                )
            ),
        ),
    ]
    if include_heavy_once:
        jobs.extend(
            [
                JobSpec(
                    "osm_dense",
                    86400,
                    lambda: _run_with_conn(
                        lambda c: str(fetch_and_ingest_dense_infra(aoi=gib, bronze=bronze, conn=c))
                    ),
                ),
                JobSpec(
                    "sentinel2",
                    86400,
                    lambda: _run_with_conn(
                        lambda c: str(fetch_and_ingest_latest_sentinel2(aoi=gib, bronze=bronze, conn=c))
                    ),
                ),
                JobSpec(
                    "sentinel1_quicklook_cfar",
                    86400,
                    lambda: _run_with_conn(
                        lambda c: str(
                            fetch_and_detect_sentinel1_quicklook(aoi=gib, bronze=bronze, conn=c)
                        )
                    ),
                ),
            ]
        )
    jobs.append(
        JobSpec(
            "outbox_worker",
            60,
            lambda: _run_with_conn(lambda c: str(run_worker_once(c, max_jobs=200))),
        )
    )
    return jobs


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="Neton polite background collector scheduler")
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--aois", type=Path, default=Path("configs/aois.yaml"))
    parser.add_argument(
        "--bronze-dir", type=Path, default=Path(os.environ.get("NETON_BRONZE_DIR", "data/bronze"))
    )
    parser.add_argument(
        "--silver-dir", type=Path, default=Path(os.environ.get("NETON_SILVER_DIR", "data/silver"))
    )
    parser.add_argument("--once", action="store_true", help="Run every job once and exit")
    args = parser.parse_args(argv)

    aois = {a.aoi_id: a for a in load_aoi_configs(args.aois)}
    gib = aois["gibraltar_wmed"]
    baltic = aois.get("baltic_ais", gib)
    bronze = BronzeStore(args.bronze_dir)
    silver = SilverStore(args.silver_dir)
    jobs = _build_jobs(dsn=args.dsn, bronze=bronze, silver=silver, gib=gib, baltic=baltic)

    stop = False

    def _handle_sig(_sig: int, _frame: object) -> None:
        nonlocal stop
        stop = True

    signal.signal(signal.SIGINT, _handle_sig)
    signal.signal(signal.SIGTERM, _handle_sig)

    while not stop:
        now_mono = time.monotonic()
        for spec in jobs:
            if stop:
                break
            if args.once or spec.last_run_mono == 0.0 or (now_mono - spec.last_run_mono) >= spec.interval_sec:
                try:
                    msg = spec.fn()
                    spec.last_status = "ok"
                    spec.last_message = msg[:300]
                    _LOG.info("[%s] OK: %s", spec.name, msg[:220])
                except Exception as exc:
                    spec.last_status = "error"
                    spec.last_message = str(exc)[:300]
                    _LOG.warning("[%s] ERROR: %s", spec.name, exc)
                spec.last_run_mono = time.monotonic() + random.uniform(0.0, 5.0)
                spec.last_utc = datetime.now(UTC).isoformat()
                _write_heartbeat(jobs, HEARTBEAT_PATH)
        if args.once:
            break
        time.sleep(10)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
