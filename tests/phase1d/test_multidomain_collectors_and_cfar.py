"""Phase 1D tests: CA-CFAR math, IGN/Digitraffic/Open-Meteo/CelesTrak/CISA parsers & vectors."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import numpy as np
import psycopg
import pytest

from collectors.celestrak import ingest_tle_text, propagate_satellites_at
from collectors.cyber import ingest_cisa_kev_bytes
from collectors.digitraffic_ais import ingest_digitraffic_geojson
from collectors.ign_quakes import ingest_ign_rss
from collectors.open_meteo import ingest_open_meteo_bundle
from collectors.osm_dense import ingest_telegeography_cables_bytes
from contracts.core import load_aoi_configs
from db.migrate import apply_migrations
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from sar.sentinel1_cfar import detect_targets_ca_cfar

REPO_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"

pytestmark = pytest.mark.postgres


def test_ca_cfar_detects_bright_ship_and_suppresses_uniform_sea() -> None:
    # Deterministic ocean clutter background + 1 bright metallic target patch.
    sea = np.full((64, 64), 45.0, dtype=np.float64)
    rng = np.random.default_rng(42)
    sea += rng.normal(0.0, 2.0, size=sea.shape)
    assert detect_targets_ca_cfar(sea, alpha=4.5) == []

    sea[30:32, 31:33] = 240.0
    hits = detect_targets_ca_cfar(sea, alpha=4.5)
    assert len(hits) == 1
    assert 29 <= hits[0].row <= 32 and 30 <= hits[0].col <= 33
    assert hits[0].snr_db > 5.0


def test_multidomain_parsers_and_bitemporal_orbits(tmp_path: Path) -> None:
    bronze = BronzeStore(tmp_path / "bronze")
    silver = SilverStore(tmp_path / "silver")
    aoi = next(
        a for a in load_aoi_configs(REPO_ROOT / "configs" / "aois.yaml") if a.aoi_id == "gibraltar_wmed"
    )
    t0 = datetime(2026, 12, 27, 9, 0, tzinfo=UTC)
    t1 = t0 + timedelta(seconds=10)
    schema = f"test_p1d_{uuid4().hex[:8]}"

    with psycopg.connect(DEFAULT_DSN, autocommit=True) as admin:
        admin.execute(f'CREATE SCHEMA "{schema}"')
    try:
        with psycopg.connect(DEFAULT_DSN, autocommit=False) as conn:
            apply_migrations(conn, REPO_ROOT / "db" / "migrations", schema=schema)

            # 1. CelesTrak TLE + sgp4 propagation strictly at ingested_at <= t_k
            tle = (
                b"SENTINEL-1C\n"
                b"1 62261U 24235A   26360.95545738  .00000030  00000+0  16157-4 0  9992\n"
                b"2 62261  98.1823   5.5033 0001248  89.9882 270.1460 14.59200137109524\n"
            )
            ingest_tle_text(
                raw_bytes=tle,
                uri="https://celestrak.org/test",
                fetched_at=t1,
                ingested_at=t1,
                bronze=bronze,
                conn=conn,
                constellation_map={"SENTINEL-1C": "sar"},
            )
            assert propagate_satellites_at(conn, t_v=t1, t_k=t0) == []
            sats = propagate_satellites_at(conn, t_v=t1, t_k=t1)
            assert len(sats) == 1 and 600 < sats[0]["alt_km"] < 800
            assert len(sats[0]["ground_track_segments"]) >= 1

            # 2. IGN RSS XML parser
            ign_xml = (
                b'<?xml version="1.0"?><rss xmlns:geo="http://www.w3.org/2003/01/geo/wgs84_pos#">'
                b"<channel><item><title>-Info.terremoto: 27/12/2026 08:58:29</title>"
                b"<description>Se ha producido un terremoto de magnitud 2.6 en ALBORAN en la fecha 27/12/2026</description>"
                b"<geo:lat>35.95</geo:lat><geo:long>-4.90</geo:long></item></channel></rss>"
            )
            ign_st = ingest_ign_rss(
                raw_bytes=ign_xml,
                uri="https://www.ign.es/test",
                fetched_at=t0,
                ingested_at=t0,
                aoi=aoi,
                bronze=bronze,
                conn=conn,
            )
            assert ign_st.events_inserted == 1

            # 3. Open-Meteo bundle
            om_json = (
                b'{"forecast":[{"latitude":36.0,"longitude":-5.5,"current":'
                b'{"time":"2026-12-27T09:00","wind_speed_10m":7.5,"wind_direction_10m":270,'
                b'"surface_pressure":1018.2,"precipitation":0.0}}],'
                b'"marine":[{"latitude":36.0,"longitude":-5.5,"current":'
                b'{"wave_height":1.4,"sea_surface_temperature":16.5}}],'
                b'"air_quality":[{"latitude":36.0,"longitude":-5.5,"current":{"pm2_5":8.1,"nitrogen_dioxide":12.3}}]}'
            )
            w_st = ingest_open_meteo_bundle(
                raw_bytes=om_json,
                uri="https://api.open-meteo.com/test",
                fetched_at=t0,
                ingested_at=t0,
                aoi=aoi,
                bronze=bronze,
                silver=silver,
                conn=conn,
            )
            assert w_st.grid_points == 1

            # 4. Digitraffic AIS GeoJSON
            dt_json = (
                b'{"type":"FeatureCollection","features":[{"mmsi":230710000,"type":"Feature",'
                b'"geometry":{"type":"Point","coordinates":[22.229,60.433]},'
                b'"properties":{"mmsi":230710000,"sog":11.2,"cog":180.0,"heading":181,'
                b'"navStat":0,"timestampExternal":1798364287998}}]}'
            )
            d_st = ingest_digitraffic_geojson(
                raw_bytes=dt_json,
                uri="https://meri.digitraffic.fi/test",
                fetched_at=t0,
                ingested_at=t0,
                aoi=aoi,
                bronze=bronze,
                silver=silver,
                conn=conn,
            )
            assert d_st.valid_rows == 1

            # 5. CISA KEV + TeleGeography submarine cables
            cisa_json = (
                b'{"vulnerabilities":[{"cveID":"CVE-2026-0001","vendorProject":"Acme",'
                b'"product":"Router","vulnerabilityName":"Test RCE","dateAdded":"2026-12-23"}]}'
            )
            _, adv_n = ingest_cisa_kev_bytes(
                raw_bytes=cisa_json,
                uri="https://www.cisa.gov/test",
                fetched_at=t0,
                ingested_at=t0,
                bronze=bronze,
                conn=conn,
            )
            assert adv_n == 1

            cab_json = (
                b'{"type":"FeatureCollection","features":[{"type":"Feature",'
                b'"properties":{"id":"gib-cab","name":"Gibraltar Link"},'
                b'"geometry":{"type":"LineString","coordinates":[[-5.6,35.9],[-5.2,36.1]]}}]}'
            )
            cab_n = ingest_telegeography_cables_bytes(
                raw_bytes=cab_json,
                uri="https://www.submarinecablemap.com/test",
                fetched_at=t0,
                aoi=aoi,
                bronze=bronze,
                conn=conn,
            )
            assert cab_n == 1
            conn.commit()
    finally:
        with psycopg.connect(DEFAULT_DSN, autocommit=True) as admin:
            admin.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
