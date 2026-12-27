"""CLI entrypoint for Phase 1A collectors (USGS, NASA FIRMS, OSM Overpass + AOI seed)."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg

from collectors.ais import fetch_and_ingest_aisstream, ingest_ais_csv
from collectors.firms import fetch_and_ingest_firms
from collectors.gdelt import fetch_and_ingest_gdelt
from collectors.opensky import fetch_and_ingest_opensky
from collectors.osm_infra import fetch_and_ingest_overpass, seed_aoi_key_nodes
from collectors.sentinel2 import fetch_and_ingest_latest_sentinel2
from collectors.usgs import fetch_and_ingest_usgs
from contracts.core import AoiConfig, load_aoi_configs
from lake.bronze import BronzeStore
from lake.silver import SilverStore

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
DEFAULT_AOIS_PATH = Path("configs/aois.yaml")


def _get_aoi(aois_path: Path, aoi_id: str) -> AoiConfig:
    for aoi in load_aoi_configs(aois_path):
        if aoi.aoi_id == aoi_id:
            return aoi
    raise SystemExit(f"AOI {aoi_id!r} not found in {aois_path}")


def _parse_iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Neton Phase 1A real-data collectors CLI")
    parser.add_argument("--aois", type=Path, default=DEFAULT_AOIS_PATH)
    parser.add_argument("--aoi-id", default="gibraltar_wmed")
    parser.add_argument(
        "--bronze-dir", type=Path, default=Path(os.environ.get("NETON_BRONZE_DIR", "data/bronze"))
    )
    parser.add_argument(
        "--silver-dir", type=Path, default=Path(os.environ.get("NETON_SILVER_DIR", "data/silver"))
    )
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))

    sub = parser.add_subparsers(dest="command", required=True)

    p_usgs = sub.add_parser("usgs", help="Fetch USGS earthquakes (FDSNWS GeoJSON)")
    p_usgs.add_argument("--start", help="UTC ISO start time (default: 90 days ago)")
    p_usgs.add_argument("--end", help="UTC ISO end time (default: now)")
    p_usgs.add_argument("--days", type=int, default=90)

    p_firms = sub.add_parser("firms", help="Fetch NASA FIRMS active fires (env FIRMS_MAP_KEY)")
    p_firms.add_argument("--product", default="VIIRS_SNPP_NRT")
    p_firms.add_argument("--day-range", type=int, default=2)

    p_gdelt = sub.add_parser("gdelt", help="Fetch GDELT 2.0 15-min export slices filtered to AOI")
    p_gdelt.add_argument("--slices", type=int, default=1)
    p_gdelt.add_argument("--start", help="UTC ISO start time (optional)")
    p_gdelt.add_argument("--end", help="UTC ISO end time (optional)")
    p_gdelt.add_argument("--margin-deg", type=float, default=0.0)

    p_infra = sub.add_parser("infra", help="Seed AOI key nodes + Overpass static infrastructure")
    p_infra.add_argument("--skip-overpass", action="store_true")

    p_osky = sub.add_parser("opensky", help="Fetch OpenSky Network ADS-B states -> Silver Parquet")
    p_osky.add_argument("--snapshots", type=int, default=1)
    p_osky.add_argument("--interval-sec", type=float, default=15.0)

    p_ais = sub.add_parser("ais", help="Ingest AISStream.io WS (env key) or open CSV archive")
    p_ais.add_argument("--duration-sec", type=int, default=30)
    p_ais.add_argument("--from-csv", type=Path, default=None)

    p_s2 = sub.add_parser("sentinel2", help="Fetch latest low-cloud Sentinel-2 L2A preview (CDSE)")
    p_s2.add_argument("--max-cloud", type=float, default=25.0)
    p_s2.add_argument("--limit", type=int, default=20)

    args = parser.parse_args(argv)
    aoi = _get_aoi(args.aois, args.aoi_id)
    bronze = BronzeStore(args.bronze_dir)
    silver = SilverStore(args.silver_dir)

    with psycopg.connect(args.dsn, autocommit=False) as conn:
        if args.command == "usgs":
            end = _parse_iso_utc(args.end) if args.end else datetime.now(UTC)
            start = _parse_iso_utc(args.start) if args.start else end - timedelta(days=args.days)
            stats = fetch_and_ingest_usgs(aoi=aoi, start=start, end=end, bronze=bronze, conn=conn)
            print(f"USGS: {stats}")
            return 0

        if args.command == "firms":
            res = fetch_and_ingest_firms(
                aoi=aoi,
                bronze=bronze,
                conn=conn,
                product=args.product,
                day_range=args.day_range,
            )
            if res is None:
                print("FIRMS: SKIPPED (missing FIRMS_MAP_KEY in environment)")
                return 0
            print(f"FIRMS: {res}")
            return 0

        if args.command == "gdelt":
            gdelt_start = _parse_iso_utc(args.start) if args.start else None
            gdelt_end = _parse_iso_utc(args.end) if args.end else None
            slice_stats = fetch_and_ingest_gdelt(
                aoi=aoi,
                bronze=bronze,
                conn=conn,
                slices=args.slices,
                start=gdelt_start,
                end=gdelt_end,
                margin_deg=args.margin_deg,
            )
            tot_parsed = sum(s.total_rows_parsed for s in slice_stats)
            tot_in = sum(s.rows_in_aoi for s in slice_stats)
            tot_out = sum(s.rows_outside_aoi for s in slice_stats)
            tot_ins = sum(s.events_inserted for s in slice_stats)
            tot_unch = sum(s.events_unchanged for s in slice_stats)
            tot_mal = sum(s.malformed_rows for s in slice_stats)
            tot_unk = sum(s.skipped_unknown_geo for s in slice_stats)
            tot_dlq = sum(s.dlq_recorded for s in slice_stats)
            print(
                f"GDELT: slices_fetched={len(slice_stats)} total_rows_parsed={tot_parsed} "
                f"rows_in_aoi={tot_in} rows_outside_aoi={tot_out} "
                f"skipped_unknown_geo={tot_unk} malformed={tot_mal} "
                f"inserted={tot_ins} unchanged={tot_unch} dlq={tot_dlq}"
            )
            return 0

        if args.command == "opensky":
            stats_list = fetch_and_ingest_opensky(
                aoi=aoi,
                bronze=bronze,
                silver=silver,
                conn=conn,
                snapshots=args.snapshots,
                interval_sec=args.interval_sec,
            )
            tot_rows = sum(s.valid_rows for s in stats_list)
            tot_mal = sum(s.malformed_states for s in stats_list)
            last = stats_list[-1] if stats_list else None
            print(
                f"OPENSKY: snapshots={len(stats_list)} valid_rows={tot_rows} malformed={tot_mal} "
                f"last_http={last.http_status if last else None} "
                f"rate_limit_remaining={last.rate_limit_remaining if last else None}"
            )
            return 0

        if args.command == "ais":
            if args.from_csv is not None:
                ais_stats = ingest_ais_csv(
                    csv_path=args.from_csv,
                    aoi=aoi,
                    bronze=bronze,
                    silver=silver,
                    conn=conn,
                )
                print(f"AIS_CSV: {ais_stats}")
                return 0
            ws_stats = fetch_and_ingest_aisstream(
                aoi=aoi,
                bronze=bronze,
                silver=silver,
                conn=conn,
                duration_sec=args.duration_sec,
            )
            if ws_stats is None:
                print("AISSTREAM: SKIPPED (missing AISSTREAM_API_KEY in environment)")
                return 0
            print(f"AISSTREAM: {ws_stats}")
            return 0

        if args.command == "sentinel2":
            s2_res = fetch_and_ingest_latest_sentinel2(
                aoi=aoi,
                bronze=bronze,
                conn=conn,
                max_cloud_pct=args.max_cloud,
                limit=args.limit,
            )
            print(f"SENTINEL2: {s2_res}")
            return 0

        if args.command == "infra":
            seed_stats = seed_aoi_key_nodes(
                aois_yaml_path=args.aois, aoi=aoi, bronze=bronze, conn=conn
            )
            print(f"AOI_SEED: {seed_stats}")
            if not args.skip_overpass:
                try:
                    osm_stats = fetch_and_ingest_overpass(aoi=aoi, bronze=bronze, conn=conn)
                    print(f"OVERPASS: {osm_stats}")
                except Exception as exc:
                    print(f"OVERPASS: FAILED ({exc})", file=sys.stderr)
                    return 2
            return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
