"""Fault-isolated multi-domain collector scheduler with collector_runs DB logging.

Usage:
    .venv/bin/python -m pipeline.scheduler --once
    .venv/bin/python -m pipeline.scheduler --once --only adsb_lol,noaa_swpc,sec_edgar
    .venv/bin/python -m pipeline.scheduler --once --commercial-safe-only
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

from collectors.aviation.adsb_fi import fetch_and_ingest_adsb_fi
from collectors.aviation.adsb_lol import (
    fetch_and_ingest_adsb_lol,
    fetch_and_ingest_adsb_lol_point,
)
from collectors.aviation.avio_adsb import fetch_and_ingest_avio_adsb
from collectors.aviation.gpsjam import fetch_and_ingest_gpsjam
from collectors.celestrak import fetch_and_ingest_celestrak
from collectors.core.multidomain import record_collector_run_tx
from collectors.cyber.cisa_kev import fetch_and_ingest_cisa_kev
from collectors.cyber.cloudflare_radar import fetch_and_ingest_cloudflare_radar
from collectors.cyber.network_outages import fetch_and_ingest_network_outages
from collectors.digitraffic_ais import fetch_and_ingest_digitraffic_ais
from collectors.earth.eonet import fetch_and_ingest_eonet
from collectors.earth.gdacs import fetch_and_ingest_gdacs
from collectors.earth.noaa_gfs import fetch_and_ingest_noaa_gfs
from collectors.earth.nws import fetch_and_ingest_nws
from collectors.earth.openzenith import fetch_and_ingest_openzenith
from collectors.earth.rainviewer import fetch_and_ingest_rainviewer
from collectors.earth.safecast import fetch_and_ingest_safecast
from collectors.firms import fetch_and_ingest_firms
from collectors.gdelt import fetch_and_ingest_gdelt
from collectors.geopolitics.deepstate import fetch_and_ingest_deepstate
from collectors.geopolitics.opensanctions import fetch_and_ingest_opensanctions
from collectors.geopolitics.polymarket import fetch_and_ingest_polymarket
from collectors.geopolitics.reliefweb import fetch_and_ingest_reliefweb
from collectors.ign_quakes import fetch_and_ingest_ign
from collectors.infra.elexon import fetch_and_ingest_elexon
from collectors.infra.entsog import fetch_and_ingest_entsog
from collectors.infra.gie import fetch_and_ingest_gie
from collectors.infra.kiwisdr import fetch_and_ingest_kiwisdr
from collectors.infra.public_cams import fetch_and_ingest_public_cams
from collectors.infra.ree import fetch_and_ingest_ree
from collectors.infra.telegeography import fetch_and_ingest_telegeography
from collectors.macro.cftc_cot import fetch_and_ingest_cftc_cot
from collectors.macro.fred_alfred import fetch_and_ingest_fred
from collectors.macro.gleif import fetch_and_ingest_gleif
from collectors.macro.market_eod import fetch_and_ingest_market_eod
from collectors.macro.sec_edgar import fetch_and_ingest_sec_edgar
from collectors.maritime.emodnet import fetch_and_ingest_emodnet
from collectors.maritime.gfw import fetch_and_ingest_gfw
from collectors.maritime.open_waters import fetch_and_ingest_open_waters
from collectors.maritime.portwatch import fetch_and_ingest_portwatch
from collectors.open_meteo import fetch_and_ingest_open_meteo
from collectors.opensky import fetch_and_ingest_opensky
from collectors.osm_dense import fetch_and_ingest_dense_infra
from collectors.registry import SOURCE_BY_ID, sync_sources_registry_tx
from collectors.sentinel2 import fetch_and_ingest_latest_sentinel2
from collectors.space.noaa_swpc import fetch_and_ingest_noaa_swpc
from collectors.space.satnogs import fetch_and_ingest_satnogs
from collectors.usgs import fetch_and_ingest_usgs
from contracts.core import AoiConfig, load_aoi_configs
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.conclusions import build_and_persist_conclusions
from pipeline.extraction import run_claim_extraction_batch
from pipeline.fusion import run_fusion
from pipeline.hotspots import compute_and_persist_hotspots
from pipeline.iw.live_runner import GLOBAL_THEATERS, evaluate_all_theaters_live
from pipeline.signals.connectors.air import fetch_faa_kicz_advisories
from pipeline.signals.registry import validate_scheduler_jobs
from pipeline.v4_live_runner import (
    run_rolling_adsb_tick,
    run_v4_inference_cycle,
    run_v4_redteam_ach_cycle,
    run_v4_source_reliability_cycle,
)
from pipeline.verdict import generate_and_persist_verdicts
from pipeline.worker import run_worker_once
from sar.sentinel1_cfar import fetch_and_detect_sentinel1_quicklook

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
HEARTBEAT_PATH = Path("data/scheduler_heartbeat.json")
_LOG = logging.getLogger("neton.scheduler")


@dataclass(slots=True)
class JobSpec:
    source_id: str
    interval_sec: int
    fn: Callable[[], tuple[str, int, str]]  # returns (status, rows_written, message)
    last_run_mono: float = 0.0
    last_status: str = "pending"
    last_message: str = ""
    last_utc: str | None = None
    consecutive_errors: int = 0
    consecutive_zero_rows: int = 0
    backoff_until_mono: float = 0.0


def _write_heartbeat(specs: list[JobSpec], path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "updated_at": datetime.now(UTC).isoformat(),
        "jobs": {
            s.source_id: {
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
    cuba: AoiConfig | None = None,
) -> list[JobSpec]:
    def _w(fn: Callable[[psycopg.Connection[Any]], tuple[str, int, str]]) -> tuple[str, int, str]:
        with psycopg.connect(dsn, autocommit=False) as conn:
            return fn(conn)

    def _cuba_ais_aoi() -> AoiConfig:
        base = cuba or gib
        # Focused Florida Strait corridor <= 100 sq deg anon Open Waters v1 limit
        return base.model_copy(update={"bbox": (-84.5, 22.0, -78.5, 26.5)})

    rot_idx = [0]

    def _rotate_civil_adsb(c: psycopg.Connection[Any]) -> tuple[str, int, str]:
        th = GLOBAL_THEATERS[rot_idx[0] % len(GLOBAL_THEATERS)]
        rot_idx[0] += 1
        stats = fetch_and_ingest_adsb_lol_point(
            lat=th.center[0],
            lon=th.center[1],
            dist_nm=250,
            aoi=gib,
            bronze=bronze,
            silver=silver,
            conn=c,
        )
        return "ok", stats.rows_written, f"adsb_lol /v2/point ({th.theater_id})"

    def _int_job(
        label: str, fn: Callable[[psycopg.Connection[Any]], int | None]
    ) -> Callable[[], tuple[str, int, str]]:
        def _run() -> tuple[str, int, str]:
            with psycopg.connect(dsn, autocommit=False) as conn:
                n = fn(conn)
            if n is None:
                return "skipped_auth", 0, f"SKIPPED (missing env for {label})"
            return "ok", int(n), f"rows={n}"

        return _run

    return [
        # Domain A — Maritime (T0: 60s cadence)
        JobSpec(
            "digitraffic_ais",
            60,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_digitraffic_ais(
                        aoi=baltic, bronze=bronze, silver=silver, conn=c
                    ).valid_rows,
                    "digitraffic",
                )
            ),
        ),
        JobSpec(
            "open_waters_ais",
            60,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_open_waters(
                        aoi=_cuba_ais_aoi(),
                        bronze=bronze,
                        silver=silver,
                        conn=c,
                        duration_sec=8,
                        max_messages=100,
                    ).position_rows,
                    "open_waters_v1 (fl_strait)",
                )
            ),
        ),
        JobSpec(
            "imf_portwatch",
            21600,
            _int_job(
                "imf_portwatch",
                lambda c: fetch_and_ingest_portwatch(bronze=bronze, conn=c, max_ports=60),
            ),
        ),
        JobSpec(
            "emodnet",
            86400,
            _int_job("emodnet", lambda c: fetch_and_ingest_emodnet(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "gfw",
            3600,
            _int_job("gfw", lambda c: fetch_and_ingest_gfw(aoi=gib, bronze=bronze, conn=c)),
        ),
        # Domain B — Aviation & EW
        JobSpec(
            "opensky_adsb",
            240,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_opensky(
                        aoi=gib, bronze=bronze, silver=silver, conn=c, snapshots=1, interval_sec=0
                    )[0].valid_rows,
                    "opensky",
                )
            ),
        ),
        JobSpec(
            "adsb_lol",
            300,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_adsb_lol(
                        aoi=gib, bronze=bronze, silver=silver, conn=c
                    ).rows_written,
                    "adsb_lol /v2/mil",
                )
            ),
        ),
        JobSpec(
            "adsb_lol_civil_rotate",
            300,
            lambda: _w(_rotate_civil_adsb),
        ),
        JobSpec(
            "avio_adsb",
            900,
            _int_job(
                "avio_adsb",
                lambda c: fetch_and_ingest_avio_adsb(aoi=gib, bronze=bronze, silver=silver, conn=c),
            ),
        ),
        JobSpec(
            "adsb_fi",
            600,
            _int_job(
                "adsb_fi",
                lambda c: fetch_and_ingest_adsb_fi(aoi=gib, bronze=bronze, silver=silver, conn=c),
            ),
        ),
        JobSpec(
            "gpsjam",
            21600,
            _int_job(
                "gpsjam",
                lambda c: fetch_and_ingest_gpsjam(aoi=gib, bronze=bronze, silver=silver, conn=c),
            ),
        ),
        # Domain C — Space
        JobSpec(
            "celestrak_tle",
            21600,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_celestrak(bronze=bronze, conn=c).tles_inserted,
                    "celestrak",
                )
            ),
        ),
        JobSpec(
            "satnogs",
            86400,
            _int_job("satnogs", lambda c: fetch_and_ingest_satnogs(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "noaa_swpc",
            900,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_noaa_swpc(aoi=gib, bronze=bronze, silver=silver, conn=c)[0],
                    "swpc kp",
                )
            ),
        ),
        JobSpec(
            "cdse_sar",
            86400,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_detect_sentinel1_quicklook(
                        aoi=gib, bronze=bronze, conn=c
                    ).detections_inserted,
                    "s1 cfar",
                )
            ),
        ),
        JobSpec(
            "cdse_sentinel2",
            86400,
            lambda: _w(
                lambda c: (
                    "ok",
                    1 if fetch_and_ingest_latest_sentinel2(aoi=gib, bronze=bronze, conn=c) else 0,
                    "s2",
                )
            ),
        ),
        # Domain D — Earth & Weather
        JobSpec(
            "open_meteo",
            1800,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_open_meteo(
                        aoi=gib, bronze=bronze, silver=silver, conn=c
                    ).grid_points,
                    "open_meteo",
                )
            ),
        ),
        JobSpec(
            "ign_eq",
            600,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_ign(aoi=gib, bronze=bronze, conn=c).events_inserted,
                    "ign_eq",
                )
            ),
        ),
        JobSpec(
            "usgs_eq",
            900,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_usgs(
                        aoi=gib,
                        start=datetime.now(UTC) - timedelta(days=90),
                        end=datetime.now(UTC),
                        bronze=bronze,
                        conn=c,
                    ).events_inserted,
                    "usgs",
                )
            ),
        ),
        JobSpec(
            "noaa_gfs",
            21600,
            _int_job("noaa_gfs", lambda c: fetch_and_ingest_noaa_gfs(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "rainviewer",
            600,
            lambda: _w(
                lambda c: (
                    "ok",
                    fetch_and_ingest_rainviewer(bronze=bronze, conn=c).get("frames_count", 0),
                    "rainviewer",
                )
            ),
        ),
        JobSpec(
            "gdacs",
            1800,
            _int_job("gdacs", lambda c: fetch_and_ingest_gdacs(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "nasa_eonet",
            3600,
            _int_job("nasa_eonet", lambda c: fetch_and_ingest_eonet(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "nws_alerts",
            900,
            _int_job("nws_alerts", lambda c: fetch_and_ingest_nws(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "safecast",
            21600,
            _int_job("safecast", lambda c: fetch_and_ingest_safecast(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "openzenith",
            86400,
            _int_job("openzenith", lambda c: fetch_and_ingest_openzenith(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "nasa_firms",
            1800,
            _int_job(
                "nasa_firms",
                lambda c: (
                    None
                    if (r := fetch_and_ingest_firms(aoi=gib, bronze=bronze, conn=c)) is None
                    else r.events_inserted
                ),
            ),
        ),
        # Domain E — Infra, Energy, Cables, Cams & RF
        JobSpec(
            "osm_dense",
            86400,
            lambda: _w(
                lambda c: (
                    "ok",
                    sum(fetch_and_ingest_dense_infra(aoi=gib, bronze=bronze, conn=c).values()),
                    "osm_dense",
                )
            ),
        ),
        JobSpec(
            "telegeography",
            86400,
            _int_job(
                "telegeography", lambda c: fetch_and_ingest_telegeography(bronze=bronze, conn=c)
            ),
        ),
        JobSpec(
            "ree",
            3600,
            _int_job("ree", lambda c: fetch_and_ingest_ree(bronze=bronze, silver=silver, conn=c)),
        ),
        JobSpec(
            "elexon_bmrs",
            3600,
            _int_job(
                "elexon_bmrs",
                lambda c: fetch_and_ingest_elexon(bronze=bronze, silver=silver, conn=c),
            ),
        ),
        JobSpec(
            "entsog",
            7200,
            _int_job(
                "entsog", lambda c: fetch_and_ingest_entsog(bronze=bronze, silver=silver, conn=c)
            ),
        ),
        JobSpec(
            "gie_agsi_alsi",
            21600,
            _int_job(
                "gie_agsi_alsi",
                lambda c: (
                    None
                    if (r := fetch_and_ingest_gie(bronze=bronze, silver=silver, conn=c)) is None
                    else r.rows_written
                ),
            ),
        ),
        JobSpec(
            "public_cams",
            21600,
            _int_job("public_cams", lambda c: fetch_and_ingest_public_cams(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "kiwisdr",
            86400,
            _int_job("kiwisdr", lambda c: fetch_and_ingest_kiwisdr(bronze=bronze, conn=c)),
        ),
        # Domain F — Geopolitics
        JobSpec(
            "gdelt_events",
            900,
            lambda: _w(
                lambda c: (
                    "ok",
                    sum(
                        s.events_inserted
                        for s in fetch_and_ingest_gdelt(
                            aoi=gib,
                            bronze=bronze,
                            conn=c,
                            slices=2,
                            global_kinetic_cap=200,
                        )
                    ),
                    "gdelt (aoi+global kinetic)",
                )
            ),
        ),
        JobSpec(
            "opensanctions",
            86400,
            _int_job(
                "opensanctions",
                lambda c: fetch_and_ingest_opensanctions(bronze=bronze, conn=c),
            ),
        ),
        JobSpec(
            "reliefweb",
            3600,
            _int_job("reliefweb", lambda c: fetch_and_ingest_reliefweb(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "deepstate",
            21600,
            _int_job("deepstate", lambda c: fetch_and_ingest_deepstate(bronze=bronze, conn=c)),
        ),
        # Domain G — Cyber
        JobSpec(
            "cisa_kev",
            3600,
            _int_job("cisa_kev", lambda c: fetch_and_ingest_cisa_kev(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "ioda_ripestat",
            1800,
            _int_job(
                "ioda_ripestat",
                lambda c: fetch_and_ingest_network_outages(bronze=bronze, silver=silver, conn=c),
            ),
        ),
        JobSpec(
            "cloudflare_radar",
            1800,
            _int_job(
                "cloudflare_radar",
                lambda c: fetch_and_ingest_cloudflare_radar(bronze=bronze, conn=c),
            ),
        ),
        # Domain H — Corporate & Macro
        JobSpec(
            "sec_edgar",
            21600,
            _int_job(
                "sec_edgar",
                lambda c: fetch_and_ingest_sec_edgar(bronze=bronze, conn=c, max_tickers=6),
            ),
        ),
        JobSpec(
            "gleif",
            86400,
            _int_job("gleif", lambda c: fetch_and_ingest_gleif(bronze=bronze, conn=c)),
        ),
        JobSpec(
            "fred_alfred",
            21600,
            _int_job(
                "fred_alfred", lambda c: fetch_and_ingest_fred(bronze=bronze, silver=silver, conn=c)
            ),
        ),
        JobSpec(
            "cftc_cot",
            86400,
            _int_job(
                "cftc_cot",
                lambda c: fetch_and_ingest_cftc_cot(bronze=bronze, silver=silver, conn=c),
            ),
        ),
        JobSpec(
            "market_eod",
            21600,
            _int_job(
                "market_eod",
                lambda c: fetch_and_ingest_market_eod(bronze=bronze, silver=silver, conn=c),
            ),
        ),
        # Domain G — Epistemic Crowd Signal (Read-Only Data API v2; Zero Trading)
        JobSpec(
            "polymarket",
            900,
            _int_job(
                "polymarket",
                lambda c: fetch_and_ingest_polymarket(bronze=bronze, silver=silver, conn=c),
            ),
        ),
        # Internal Pipeline
        JobSpec(
            "outbox_worker",
            60,
            lambda: _w(lambda c: ("ok", run_worker_once(c, max_jobs=200).succeeded, "worker")),
        ),
        JobSpec(
            "fusion",
            300,
            lambda: _w(lambda c: ("ok", sum(run_fusion(c, silver).values()), "fusion")),
        ),
        JobSpec(
            "iw_v21_baseline",
            300,
            lambda: _w(
                lambda c: (
                    "ok",
                    len(evaluate_all_theaters_live(c, silver, persist=True)),
                    "iw_v2.2 8-theater live evaluation persisted",
                )
            ),
        ),
        JobSpec(
            "global_hotspots",
            300,
            lambda: _w(
                lambda c: (
                    "ok",
                    len(compute_and_persist_hotspots(c, silver, persist=True)),
                    "global dynamic hotspots updated",
                )
            ),
        ),
        JobSpec(
            "claim_extraction",
            600,
            lambda: _w(
                lambda c: (
                    "ok",
                    run_claim_extraction_batch(
                        c, bronze=bronze, max_items=10, use_ollama=True
                    )["verified_claims"],
                    "quote-verified claims extracted",
                )
            ),
        ),
        JobSpec(
            "conclusions",
            300,
            lambda: _w(
                lambda c: (
                    "ok",
                    len(build_and_persist_conclusions(c, persist=True)),
                    "linked conclusion cards updated",
                )
            ),
        ),
        JobSpec(
            "faa_kicz",
            21600,
            lambda: (
                lambda res: (
                    "ok" if res.get("status") == "OK" else "warn",
                    len(res.get("fir_mentions") or []),
                    f"FAA KICZ status={res.get('status')} firs={res.get('fir_mentions')}",
                )
            )(fetch_faa_kicz_advisories()),
        ),
        JobSpec(
            "verdicts_engine",
            900,
            lambda: _w(
                lambda c: (
                    "ok",
                    len(
                        generate_and_persist_verdicts(
                            c, use_ollama=True, persist=True, max_targets=10
                        )
                    ),
                    "dual-axis verdicts refreshed",
                )
            ),
        ),
        # Neton v4.1 Live Activation Jobs
        JobSpec(
            "adsb_lol_rolling",
            90,
            lambda: (
                lambda r: (
                    "ok" if r.get("status") == "OK" else "warn",
                    int(r.get("rows_written") or 0),
                    f"rolling adsb files={r.get('n_files', 0)} "
                    f"span={r.get('minutes_covered', 0.0):.1f}m "
                    f"disk={r.get('buffer_disk_mb', 0.0):.2f}MB "
                    f"pruned={r.get('pruned_files', 0)} "
                    f"mp={r.get('multipoint_tracks', 0)} "
                    f"ge20m={r.get('n_tracks_ge_20min', 0)} "
                    f"anoms={r.get('anomalies', 0)} "
                    f"(rt={r.get('racetracks', 0)},isr={r.get('isr_loiters', 0)},"
                    f"ab={r.get('airbridge_surges', 0)},sp={r.get('spoofing_rings', 0)})",
                )
            )(run_rolling_adsb_tick(retention_hours=4.0, max_buffer_mb=250.0, max_files=200)),
        ),
        JobSpec(
            "v4_state_inference",
            300,
            lambda: _w(
                lambda c: (
                    lambda r: (
                        "ok",
                        int(r["posteriors_inserted"]),
                        f"v4 posteriors inserted={r['posteriors_inserted']}/"
                        f"{r['targets_evaluated']}",
                    )
                )(run_v4_inference_cycle(c, aois=load_aoi_configs(Path("configs/aois.yaml"))))
            ),
        ),
        JobSpec(
            "v4_redteam_ach",
            900,
            lambda: _w(
                lambda c: (
                    lambda r: (
                        "ok",
                        int(r["dossiers_inserted"]),
                        f"v4 ACH dossiers={r['dossiers_inserted']} "
                        f"eval={r['evaluated']} quiet={r['skipped_quiet']}",
                    )
                )(run_v4_redteam_ach_cycle(c, max_aois=2, use_ollama=True))
            ),
        ),
        JobSpec(
            "v4_source_reliability",
            1800,
            lambda: _w(
                lambda c: (
                    lambda r: (
                        "ok",
                        int(r["rows_inserted"]),
                        f"v4 R_s rows={r['rows_inserted']} resolved={r['n_resolved']}",
                    )
                )(run_v4_source_reliability_cycle(c, dsn=dsn))
            ),
        ),
    ]


def _log_run_db(
    dsn: str,
    source_id: str,
    status: str,
    rows_written: int,
    duration_ms: int,
    error_msg: str | None,
    started_at: datetime,
) -> None:
    if source_id not in SOURCE_BY_ID:
        return
    try:
        with psycopg.connect(dsn, autocommit=True) as conn:
            record_collector_run_tx(
                conn,
                source_id=source_id,
                status=status,
                rows_written=rows_written,
                duration_ms=duration_ms,
                error_msg=error_msg,
                started_at=started_at,
                finished_at=datetime.now(UTC),
            )
    except Exception:
        pass


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s"
    )
    parser = argparse.ArgumentParser(description="Neton fault-isolated multi-domain scheduler")
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--aois", type=Path, default=Path("configs/aois.yaml"))
    parser.add_argument(
        "--bronze-dir", type=Path, default=Path(os.environ.get("NETON_BRONZE_DIR", "data/bronze"))
    )
    parser.add_argument(
        "--silver-dir", type=Path, default=Path(os.environ.get("NETON_SILVER_DIR", "data/silver"))
    )
    parser.add_argument("--once", action="store_true", help="Run selected jobs once and exit")
    parser.add_argument("--only", default="", help="Comma-separated source_ids to run")
    parser.add_argument(
        "--commercial-safe-only", action="store_true", help="Skip non-commercial-only sources"
    )
    args = parser.parse_args(argv)

    with psycopg.connect(args.dsn, autocommit=True) as conn:
        sync_sources_registry_tx(conn)
        from collectors.core.ingest import ensure_aoi_tx

        for aoi_cfg in load_aoi_configs(args.aois):
            ensure_aoi_tx(conn, aoi_cfg)

    aois = {a.aoi_id: a for a in load_aoi_configs(args.aois)}
    gib = aois["gibraltar_wmed"]
    baltic = aois.get("baltic_ais", gib)
    cuba = aois.get("cuba_caribbean_theater") or aois.get("cuba_florida_strait")
    bronze = BronzeStore(args.bronze_dir)
    silver = SilverStore(args.silver_dir)
    jobs = _build_jobs(
        dsn=args.dsn, bronze=bronze, silver=silver, gib=gib, baltic=baltic, cuba=cuba
    )
    reg_check = validate_scheduler_jobs({j.source_id for j in jobs})
    if reg_check["missing_jobs"]:
        _LOG.warning(
            "Signal registry scheduler validation: missing jobs=%s (unscheduled connectors=%s)",
            reg_check["missing_jobs"],
            reg_check["unscheduled_connectors"],
        )
    else:
        _LOG.info(
            "Signal registry scheduler validation OK (%d registered jobs active)",
            len(reg_check["registered_jobs_present"]),
        )

    only_set = {s.strip() for s in args.only.split(",") if s.strip()}
    if only_set:
        jobs = [j for j in jobs if j.source_id in only_set]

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
            meta = SOURCE_BY_ID.get(spec.source_id)
            if args.commercial_safe_only and meta and meta.non_commercial_only:
                spec.last_status = "skipped_commercial"
                spec.last_message = "Skipped (--commercial-safe-only)"
                _log_run_db(
                    args.dsn, spec.source_id, "skipped_commercial", 0, 0, None, datetime.now(UTC)
                )
                continue
            if meta and meta.operational_status == "sunset":
                spec.last_status = "skipped_sunset"
                continue
            if not (
                args.once
                or spec.last_run_mono == 0.0
                or (
                    now_mono >= spec.backoff_until_mono
                    and (now_mono - spec.last_run_mono) >= spec.interval_sec
                )
            ):
                continue

            started = datetime.now(UTC)
            t0 = time.monotonic()
            try:
                status, rows_w, msg = spec.fn()
                spec.last_status = status
                spec.last_message = msg[:300]
                spec.consecutive_errors = 0
                spec.backoff_until_mono = 0.0
                if status == "ok" and rows_w == 0:
                    spec.consecutive_zero_rows += 1
                    if spec.consecutive_zero_rows >= 3:
                        _LOG.warning(
                            "[%s] SILENT_STALL warning: %d consecutive ok runs with 0 rows",
                            spec.source_id,
                            spec.consecutive_zero_rows,
                        )
                elif rows_w > 0:
                    spec.consecutive_zero_rows = 0
                dur = int((time.monotonic() - t0) * 1000)
                _log_run_db(args.dsn, spec.source_id, status, rows_w, dur, None, started)
                _LOG.info("[%s] %s (%dms): %s", spec.source_id, status.upper(), dur, msg[:180])
            except Exception as exc:
                dur = int((time.monotonic() - t0) * 1000)
                err = str(exc)[:300]
                spec.last_status = "error"
                spec.last_message = err
                spec.consecutive_errors += 1
                backoff_s = min(1800.0, 60.0 * (2 ** min(spec.consecutive_errors - 1, 5)))
                spec.backoff_until_mono = time.monotonic() + backoff_s
                _log_run_db(args.dsn, spec.source_id, "error", 0, dur, err, started)
                _LOG.warning(
                    "[%s] ERROR (%dms, backoff %.0fs): %s",
                    spec.source_id,
                    dur,
                    backoff_s,
                    err,
                )

            spec.last_run_mono = time.monotonic() + random.uniform(0.0, 3.0)
            spec.last_utc = datetime.now(UTC).isoformat()
            _write_heartbeat(jobs, HEARTBEAT_PATH)

        if args.once:
            break
        time.sleep(10)

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
