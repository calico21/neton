"""Immutable Silver Parquet writer & dual-time DuckDB reader (ADR-0002).

Guarantees:
- Explicit UTC Arrow schemas (timestamp[us, tz=UTC]) and signed int64 H3 indices.
- Atomic temp -> fsync -> immutable rename/link -> PostgreSQL `silver_partitions` registration.
- Dual-time DuckDB queries ALWAYS set `TimeZone = 'UTC'` and ALWAYS read explicit
  manifest relpaths fetched from PostgreSQL `neton_silver_partitions_at(...)`
  (never blind filesystem globs).
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Literal

import duckdb
import psycopg
import pyarrow as pa
import pyarrow.parquet as pq
from psycopg.types.json import Jsonb

SilverDataset = Literal[
    "opensky_states",
    "ais_positions",
    "ais_static",
    "digitraffic_ais",
    "adsb_states",
    "adsb_datalink",
    "gpsjam_h3",
    "space_weather",
    "weather_grid",
    "air_quality_grid",
    "energy_grid",
    "macro_vintages",
    "market_ohlcv",
    "cftc_cot",
    "cyber_outages",
    "sar_detections_silver",
]

_TS_UTC = pa.timestamp("us", tz="UTC")

OPENSKY_SCHEMA = pa.schema(
    [
        ("icao24", pa.string()),
        ("callsign", pa.string()),
        ("origin_country", pa.string()),
        ("event_time", _TS_UTC),
        ("time_source", pa.string()),
        ("last_contact", _TS_UTC),
        ("snapshot_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("baro_altitude_m", pa.float64()),
        ("geo_altitude_m", pa.float64()),
        ("velocity_ms", pa.float64()),
        ("true_track_deg", pa.float64()),
        ("vertical_rate_ms", pa.float64()),
        ("on_ground", pa.bool_()),
        ("squawk", pa.string()),
        ("spi", pa.bool_()),
        ("position_source", pa.int32()),
        ("h3_r3", pa.int64()),
        ("h3_r4", pa.int64()),
        ("h3_r5", pa.int64()),
        ("h3_r6", pa.int64()),
        ("h3_r7", pa.int64()),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

ADSB_STATES_SCHEMA = pa.schema(
    [
        ("icao24", pa.string()),
        ("callsign", pa.string()),
        ("registration", pa.string()),
        ("aircraft_type", pa.string()),
        ("category", pa.string()),
        ("is_military", pa.bool_()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("alt_baro_ft", pa.float64()),
        ("alt_geom_ft", pa.float64()),
        ("gs_kn", pa.float64()),
        ("track_deg", pa.float64()),
        ("squawk", pa.string()),
        ("nic", pa.int32()),
        ("nac_p", pa.int32()),
        ("h3_r3", pa.int64()),
        ("h3_r4", pa.int64()),
        ("h3_r5", pa.int64()),
        ("h3_r6", pa.int64()),
        ("h3_r7", pa.int64()),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

ADSB_DATALINK_SCHEMA = pa.schema(
    [
        ("msg_type", pa.string()),
        ("icao24", pa.string()),
        ("callsign", pa.string()),
        ("registration", pa.string()),
        ("label", pa.string()),
        ("text", pa.string()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

AIS_POSITIONS_SCHEMA = pa.schema(
    [
        ("mmsi", pa.string()),
        ("ship_name", pa.string()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("sog_kn", pa.float64()),
        ("cog_deg", pa.float64()),
        ("true_heading_deg", pa.float64()),
        ("nav_status", pa.int32()),
        ("h3_r3", pa.int64()),
        ("h3_r4", pa.int64()),
        ("h3_r5", pa.int64()),
        ("h3_r6", pa.int64()),
        ("h3_r7", pa.int64()),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

AIS_STATIC_SCHEMA = pa.schema(
    [
        ("mmsi", pa.string()),
        ("imo", pa.string()),
        ("callsign", pa.string()),
        ("ship_name", pa.string()),
        ("ship_type", pa.int32()),
        ("destination", pa.string()),
        ("dim_a_m", pa.int32()),
        ("dim_b_m", pa.int32()),
        ("dim_c_m", pa.int32()),
        ("dim_d_m", pa.int32()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

GPSJAM_SCHEMA = pa.schema(
    [
        ("h3_r4", pa.int64()),
        ("h3_hex", pa.string()),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("good_count", pa.int32()),
        ("bad_count", pa.int32()),
        ("interference_score", pa.float64()),
        ("time_precision", pa.string()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

SPACE_WEATHER_SCHEMA = pa.schema(
    [
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("kp_index", pa.float64()),
        ("a_running", pa.float64()),
        ("solar_flux_f107", pa.float64()),
        ("storm_level", pa.string()),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

WEATHER_GRID_SCHEMA = pa.schema(
    [
        ("grid_id", pa.string()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("wind_speed_10m_ms", pa.float64()),
        ("wind_direction_10m_deg", pa.float64()),
        ("wind_gusts_10m_ms", pa.float64()),
        ("surface_pressure_hpa", pa.float64()),
        ("visibility_m", pa.float64()),
        ("precipitation_mm", pa.float64()),
        ("wave_height_m", pa.float64()),
        ("wave_direction_deg", pa.float64()),
        ("wave_period_s", pa.float64()),
        ("sea_surface_temp_c", pa.float64()),
        ("pm2_5", pa.float64()),
        ("no2", pa.float64()),
        ("so2", pa.float64()),
        ("h3_r3", pa.int64()),
        ("h3_r4", pa.int64()),
        ("h3_r5", pa.int64()),
        ("h3_r6", pa.int64()),
        ("h3_r7", pa.int64()),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

ENERGY_GRID_SCHEMA = pa.schema(
    [
        ("country_code", pa.string()),
        ("metric", pa.string()),
        ("fuel_or_zone", pa.string()),
        ("value", pa.float64()),
        ("unit", pa.string()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

MACRO_VINTAGES_SCHEMA = pa.schema(
    [
        ("series_id", pa.string()),
        ("observation_date", pa.string()),
        ("realtime_start", pa.string()),
        ("realtime_end", pa.string()),
        ("value", pa.float64()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

MARKET_OHLCV_SCHEMA = pa.schema(
    [
        ("symbol", pa.string()),
        ("trading_date", pa.string()),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("volume", pa.float64()),
        ("data_tier", pa.string()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

CFTC_COT_SCHEMA = pa.schema(
    [
        ("market_name", pa.string()),
        ("cftc_contract_code", pa.string()),
        ("report_date", pa.string()),
        ("open_interest", pa.float64()),
        ("noncomm_long", pa.float64()),
        ("noncomm_short", pa.float64()),
        ("comm_long", pa.float64()),
        ("comm_short", pa.float64()),
        ("net_noncomm", pa.float64()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

CYBER_OUTAGES_SCHEMA = pa.schema(
    [
        ("country_code", pa.string()),
        ("asn", pa.string()),
        ("datasource", pa.string()),
        ("metric", pa.string()),
        ("value", pa.float64()),
        ("severity", pa.string()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

SAR_DETECTIONS_SILVER_SCHEMA = pa.schema(
    [
        ("scene_id", pa.string()),
        ("detection_id", pa.string()),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("snr_db", pa.float64()),
        ("area_px", pa.int32()),
        ("event_time", _TS_UTC),
        ("ingested_at", _TS_UTC),
        ("h3_r5", pa.int64()),
        ("source_id", pa.string()),
        ("artifact_id", pa.string()),
    ]
)

DATASET_SCHEMAS: dict[SilverDataset, pa.Schema] = {
    "opensky_states": OPENSKY_SCHEMA,
    "ais_positions": AIS_POSITIONS_SCHEMA,
    "ais_static": AIS_STATIC_SCHEMA,
    "digitraffic_ais": AIS_POSITIONS_SCHEMA,
    "adsb_states": ADSB_STATES_SCHEMA,
    "adsb_datalink": ADSB_DATALINK_SCHEMA,
    "gpsjam_h3": GPSJAM_SCHEMA,
    "space_weather": SPACE_WEATHER_SCHEMA,
    "weather_grid": WEATHER_GRID_SCHEMA,
    "air_quality_grid": WEATHER_GRID_SCHEMA,
    "energy_grid": ENERGY_GRID_SCHEMA,
    "macro_vintages": MACRO_VINTAGES_SCHEMA,
    "market_ohlcv": MARKET_OHLCV_SCHEMA,
    "cftc_cot": CFTC_COT_SCHEMA,
    "cyber_outages": CYBER_OUTAGES_SCHEMA,
    "sar_detections_silver": SAR_DETECTIONS_SILVER_SCHEMA,
}


@dataclass(frozen=True, slots=True)
class SilverWriteResult:
    """Outcome of persisting a Silver Parquet partition and registering it in PG16."""

    dataset: SilverDataset
    relpath: str
    sha256: str
    byte_size: int
    row_count: int
    deduplicated: bool


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _fsync_dir(directory: Path) -> None:
    fd = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


class SilverStore:
    """Content-verified immutable Silver Parquet store backed by PostgreSQL manifest."""

    def __init__(self, root: Path) -> None:
        self.root = root.resolve()
        self.root.mkdir(parents=True, exist_ok=True)

    def write_and_register(
        self,
        conn: psycopg.Connection[Any],
        *,
        dataset: SilverDataset,
        source_id: str,
        artifact_id: str,
        aoi_id: str,
        rows: list[dict[str, Any]],
        ingested_at: datetime,
        schema_version: str = "v1",
        metadata: dict[str, Any] | None = None,
    ) -> SilverWriteResult:
        """Write immutable Zstd Parquet and register manifest row in current DB transaction."""
        ingested_utc = ingested_at.astimezone(UTC)
        existing = conn.execute(
            """
            SELECT relpath, sha256, byte_size, row_count
            FROM silver_partitions
            WHERE dataset = %s AND artifact_id = %s AND schema_version = %s
            LIMIT 1
            """,
            (dataset, artifact_id, schema_version),
        ).fetchone()
        if existing is not None:
            return SilverWriteResult(
                dataset=dataset,
                relpath=str(existing[0]),
                sha256=str(existing[1]).strip(),
                byte_size=int(existing[2]),
                row_count=int(existing[3]),
                deduplicated=True,
            )

        schema = DATASET_SCHEMAS[dataset]
        table = pa.Table.from_pylist(rows, schema=schema) if rows else schema.empty_table()

        event_times = [
            r["event_time"].astimezone(UTC)
            for r in rows
            if isinstance(r.get("event_time"), datetime)
        ]
        min_ev = min(event_times) if event_times else None
        max_ev = max(event_times) if event_times else None
        dt_part = (min_ev or ingested_utc).strftime("%Y-%m-%d")

        part_dir = self.root / dataset / f"dt={dt_part}"
        part_dir.mkdir(parents=True, exist_ok=True)

        fd, tmp_name = tempfile.mkstemp(prefix=".tmp-", suffix=".parquet", dir=part_dir)
        os.close(fd)
        tmp_path = Path(tmp_name)
        try:
            pq.write_table(table, tmp_path, compression="zstd", compression_level=3)
            with tmp_path.open("rb") as fh:
                os.fsync(fh.fileno())
            digest = _sha256_file(tmp_path)
            byte_size = tmp_path.stat().st_size
            final_name = f"{dataset}_{digest[:16]}.parquet"
            final_path = part_dir / final_name
            os.chmod(tmp_path, 0o444)
            try:
                os.link(tmp_path, final_path)
                created = True
            except FileExistsError:
                created = False
        finally:
            tmp_path.unlink(missing_ok=True)

        if created:
            _fsync_dir(part_dir)

        relpath = final_path.relative_to(self.root).as_posix()
        conn.execute(
            """
            INSERT INTO silver_partitions (
                dataset, source_id, artifact_id, aoi_id,
                relpath, sha256, byte_size, row_count,
                min_event_time, max_event_time, ingested_at,
                schema_version, metadata
            )
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (dataset, artifact_id, schema_version) DO NOTHING
            """,
            (
                dataset,
                source_id,
                artifact_id,
                aoi_id,
                relpath,
                digest,
                byte_size,
                len(rows),
                min_ev,
                max_ev,
                ingested_utc,
                schema_version,
                Jsonb(metadata or {}),
            ),
        )
        return SilverWriteResult(
            dataset=dataset,
            relpath=relpath,
            sha256=digest,
            byte_size=byte_size,
            row_count=len(rows),
            deduplicated=False,
        )

    def query_at(
        self,
        conn: psycopg.Connection[Any],
        *,
        dataset: SilverDataset,
        t_k: datetime,
        t_v_start: datetime | None = None,
        t_v_end: datetime | None = None,
        aoi_id: str | None = None,
    ) -> list[dict[str, Any]]:
        """Query committed Silver Parquet strictly using PG manifest at ingested_at <= T_k."""
        tk_utc = t_k.astimezone(UTC)
        tv_s = t_v_start.astimezone(UTC) if t_v_start else None
        tv_e = t_v_end.astimezone(UTC) if t_v_end else None

        relpaths = [
            str(r[0])
            for r in conn.execute(
                """
                SELECT relpath
                FROM neton_silver_partitions_at(%s, %s, %s, %s, %s)
                """,
                (dataset, tk_utc, tv_s, tv_e, aoi_id),
            ).fetchall()
        ]
        if not relpaths:
            return []

        abs_paths = [str((self.root / rel).resolve()) for rel in relpaths]
        for p in abs_paths:
            if not Path(p).is_relative_to(self.root):
                raise ValueError(f"Silver partition path escapes root: {p}")

        con = duckdb.connect(":memory:")
        try:
            con.execute("SET TimeZone = 'UTC';")
            clauses = ["ingested_at <= ?"]
            params: list[Any] = [abs_paths, tk_utc]
            if tv_s is not None:
                clauses.append("event_time >= ?")
                params.append(tv_s)
            if tv_e is not None:
                clauses.append("event_time < ?")
                params.append(tv_e)
            sql = (
                f"SELECT * FROM read_parquet(?) "
                f"WHERE {' AND '.join(clauses)} ORDER BY event_time ASC"
            )
            rel = con.execute(sql, params)
            cols = [desc[0] for desc in rel.description]
            return [dict(zip(cols, row, strict=True)) for row in rel.fetchall()]
        finally:
            con.close()
