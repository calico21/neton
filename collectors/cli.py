"""CLI entrypoint for Phase 1A collectors (USGS, NASA FIRMS, OSM Overpass + AOI seed)."""

from __future__ import annotations

import argparse
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import psycopg

from collectors.firms import fetch_and_ingest_firms
from collectors.osm_infra import fetch_and_ingest_overpass, seed_aoi_key_nodes
from collectors.usgs import fetch_and_ingest_usgs
from contracts.core import AoiConfig, load_aoi_configs
from lake.bronze import BronzeStore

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
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))

    sub = parser.add_subparsers(dest="command", required=True)

    p_usgs = sub.add_parser("usgs", help="Fetch USGS earthquakes (FDSNWS GeoJSON)")
    p_usgs.add_argument("--start", help="UTC ISO start time (default: 90 days ago)")
    p_usgs.add_argument("--end", help="UTC ISO end time (default: now)")
    p_usgs.add_argument("--days", type=int, default=90)

    p_firms = sub.add_parser("firms", help="Fetch NASA FIRMS active fires (env FIRMS_MAP_KEY)")
    p_firms.add_argument("--product", default="VIIRS_SNPP_NRT")
    p_firms.add_argument("--day-range", type=int, default=2)

    p_infra = sub.add_parser("infra", help="Seed AOI key nodes + Overpass static infrastructure")
    p_infra.add_argument("--skip-overpass", action="store_true")

    args = parser.parse_args(argv)
    aoi = _get_aoi(args.aois, args.aoi_id)
    bronze = BronzeStore(args.bronze_dir)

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
