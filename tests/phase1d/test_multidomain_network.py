"""Comprehensive unit/integration tests for the 8-domain Neton Mega-Phase."""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import psycopg
import pytest

from collectors.aviation.adsb_lol import ingest_adsb_lol_json
from collectors.aviation.gpsjam import compute_gpsjam_score, ingest_gpsjam_csv
from collectors.geopolitics.opensanctions import ingest_opensanctions_csv
from collectors.infra.gie import ingest_gie_json, normalize_gie_country_code
from collectors.macro.fred_alfred import ingest_fred_observations_json
from collectors.macro.gleif import ingest_gleif_json
from collectors.macro.sec_edgar import ingest_sec_submission_json
from collectors.maritime.open_waters import ingest_open_waters_jsonl
from collectors.registry import SOURCE_CATALOG, sync_sources_registry_tx
from collectors.space.noaa_swpc import ingest_swpc_kp_json
from contracts.core import load_aoi_configs
from db.migrate import apply_migrations
from lake.bronze import BronzeStore
from lake.silver import SilverStore
from pipeline.fusion import run_fusion

FIXTURES = Path(__file__).resolve().parent.parent / "fixtures"
TEST_DSN = os.environ.get(
    "NETON_TEST_DSN", "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
)


def test_registry_has_all_53_sources_and_metadata() -> None:
    assert len(SOURCE_CATALOG) == 53
    domains = {s.domain for s in SOURCE_CATALOG}
    assert domains == {
        "maritime",
        "aviation",
        "space",
        "earth",
        "infra",
        "geopolitics",
        "cyber",
        "macro",
    }
    sids = {s.source_id for s in SOURCE_CATALOG}
    assert len(sids) == 53
    for s in SOURCE_CATALOG:
        assert s.license_spdx
        assert s.expected_lag_sec >= 0
        assert isinstance(s.non_commercial_only, bool)


def test_gpsjam_score_and_gie_country_normalization() -> None:
    assert compute_gpsjam_score(10, 0) == 0.0
    assert compute_gpsjam_score(10, 1) == 0.0
    assert pytest.approx(compute_gpsjam_score(8, 2), rel=1e-4) == 0.1
    assert normalize_gie_country_code("GB") == "GB*"
    assert normalize_gie_country_code("de") == "DE"


def test_multidomain_parsers_and_fusion_rules(tmp_path: Path) -> None:
    bronze = BronzeStore(tmp_path / "bronze")
    silver = SilverStore(tmp_path / "silver")
    aois = {a.aoi_id: a for a in load_aoi_configs(Path("configs/aois.yaml"))}
    gib = aois["gibraltar_wmed"]
    now = datetime(2026, 12, 27, 12, 0, tzinfo=UTC)
    schema = f"test_mega_{uuid4().hex[:8]}"

    with psycopg.connect(TEST_DSN, autocommit=True) as admin:
        admin.execute(f"CREATE SCHEMA {schema}")
        try:
            with psycopg.connect(TEST_DSN, autocommit=False) as conn:
                conn.execute(f"SET search_path TO {schema}, public")
                apply_migrations(conn, Path("db/migrations"))
                conn.commit()
                sync_sources_registry_tx(conn)
                from collectors.core.ingest import ensure_aoi_tx

                for a in aois.values():
                    ensure_aoi_tx(conn, a)
                conn.commit()

                # 1) GIE 4-bug guards (fixture + HTTP 200 auth error body)
                gie_stats = ingest_gie_json(
                    raw_bytes=(FIXTURES / "gie_bugs_sample.json").read_bytes(),
                    uri="https://agsi.gie.eu/api",
                    fetched_at=now,
                    ingested_at=now,
                    bronze=bronze,
                    silver=silver,
                    conn=conn,
                )
                assert not gie_stats.auth_error
                assert gie_stats.corrupt_dropped == 1  # 40613% dropped
                assert gie_stats.rows_written == 3  # GB*, FR (None), ES (38.2)
                gie_rows = silver.query_at(
                    conn, dataset="energy_grid", t_k=now + timedelta(seconds=1)
                )
                by_cc = {
                    r["country_code"]: r["value"]
                    for r in gie_rows
                    if r["source_id"] == "gie_agsi_alsi"
                }
                assert "GB*" in by_cc and "GB" not in by_cc
                assert by_cc["FR"] is None
                assert pytest.approx(by_cc["ES"], rel=1e-4) == 38.2

                gie_err = ingest_gie_json(
                    raw_bytes=json.dumps({"error": "Invalid API key"}).encode(),
                    uri="https://agsi.gie.eu/api",
                    fetched_at=now,
                    ingested_at=now,
                    bronze=bronze,
                    silver=silver,
                    conn=conn,
                )
                assert gie_err.auth_error is True

                # 2) OpenSanctions IMO/MMSI/LEI/ISIN extraction
                n_sanc = ingest_opensanctions_csv(
                    raw_bytes=(FIXTURES / "opensanctions_sample.csv").read_bytes(),
                    uri="https://data.opensanctions.org/test",
                    fetched_at=now,
                    ingested_at=now,
                    bronze=bronze,
                    conn=conn,
                    dataset="test_ofac",
                )
                assert n_sanc == 2

                # 3) Open Waters AIS v0 + v1 envelopes
                ow_stats = ingest_open_waters_jsonl(
                    raw_bytes=(FIXTURES / "open_waters_sample.jsonl").read_bytes(),
                    uri="wss://ais.openwaters.io/v1/stream",
                    fetched_at=now,
                    ingested_at=now,
                    aoi=gib,
                    bronze=bronze,
                    silver=silver,
                    conn=conn,
                )
                assert ow_stats.position_rows == 2

                # 4) adsb.lol military + emergency squawk 7700 + NACp=3
                adsb_stats = ingest_adsb_lol_json(
                    raw_bytes=(FIXTURES / "adsb_lol_sample.json").read_bytes(),
                    uri="https://api.adsb.lol/v2/mil",
                    fetched_at=now,
                    ingested_at=now,
                    aoi=gib,
                    bronze=bronze,
                    silver=silver,
                    conn=conn,
                )
                assert adsb_stats.rows_written == 2
                assert adsb_stats.military_count == 2

                # 5) GPSJam + NOAA SWPC Kp >= 5 suppression test
                n_gj = ingest_gpsjam_csv(
                    raw_bytes=b"hex,count_good_aircraft,count_bad_aircraft\n8439041ffffffff,5,6\n",
                    uri="https://gpsjam.org/test",
                    report_date="2026-12-27",
                    fetched_at=now,
                    ingested_at=now,
                    aoi=gib,
                    bronze=bronze,
                    silver=silver,
                    conn=conn,
                )
                assert n_gj == 1
                n_swpc, max_kp = ingest_swpc_kp_json(
                    raw_bytes=json.dumps(
                        [["time_tag", "Kp", "a_running"], ["2026-12-27T11:00:00Z", "6.33", "48"]]
                    ).encode(),
                    uri="https://services.swpc.noaa.gov/test",
                    fetched_at=now,
                    ingested_at=now,
                    aoi=gib,
                    bronze=bronze,
                    silver=silver,
                    conn=conn,
                )
                assert n_swpc >= 1 and max_kp >= 6.0

                # 6) SEC EDGAR, GLEIF, FRED/ALFRED vintage preservation
                sec_raw = json.dumps(
                    {
                        "cik": "1045810",
                        "name": "TEST SEMI CORP",
                        "sic": "3674",
                        "exchanges": ["Nasdaq"],
                        "filings": {
                            "recent": {
                                "form": ["10-K"],
                                "filingDate": ["2026-02-25"],
                                "accessionNumber": ["0001045810-26-000999"],
                                "primaryDocument": ["test.htm"],
                            }
                        },
                    }
                ).encode()
                assert (
                    ingest_sec_submission_json(
                        raw_bytes=sec_raw,
                        uri="https://data.sec.gov/test",
                        ticker="TSTX",
                        fetched_at=now,
                        ingested_at=now,
                        bronze=bronze,
                        conn=conn,
                    )
                    >= 1
                )

                gleif_raw = json.dumps(
                    {
                        "data": [
                            {
                                "id": "549300TESTLEI0000001",
                                "attributes": {
                                    "entity": {
                                        "legalName": {"name": "TEST LEI INC"},
                                        "jurisdiction": "US-DE",
                                        "status": "ACTIVE",
                                    }
                                },
                                "relationships": {
                                    "ultimate-parent": {
                                        "links": {"related": "https://api.gleif.org/parent"}
                                    }
                                },
                            }
                        ]
                    }
                ).encode()
                assert (
                    ingest_gleif_json(
                        raw_bytes=gleif_raw,
                        uri="https://api.gleif.org/test",
                        fetched_at=now,
                        ingested_at=now,
                        bronze=bronze,
                        conn=conn,
                    )
                    == 1
                )

                fred_raw = json.dumps(
                    {
                        "observations": [
                            {
                                "date": "2026-12-26",
                                "realtime_start": "2026-12-27",
                                "realtime_end": "9999-12-31",
                                "value": "74.5",
                            }
                        ]
                    }
                ).encode()
                assert (
                    ingest_fred_observations_json(
                        raw_bytes=fred_raw,
                        uri="https://api.stlouisfed.org/test",
                        series_id="DCOILBRENTEU",
                        fetched_at=now,
                        ingested_at=now,
                        bronze=bronze,
                        silver=silver,
                        conn=conn,
                    )
                    == 1
                )

                # 7) Run cross-domain fusion strictly at `now`
                fres = run_fusion(conn, silver, as_of_tk=now)
                assert fres["emergency_squawk"] >= 1
                assert fres["sanctioned_or_dark_vessel"] >= 1
                assert fres["energy_stress_signal"] >= 1
                assert fres["ew_jamming_candidate"] >= 1

                sup = conn.execute(
                    "SELECT suppressed_reason FROM fusion_alerts WHERE alert_type='ew_jamming_candidate' AND ingested_at=%s LIMIT 1",
                    (now,),
                ).fetchone()
                assert sup is not None and sup[0] == "solar_geomagnetic_storm"
        finally:
            admin.execute(f"DROP SCHEMA IF EXISTS {schema} CASCADE")
