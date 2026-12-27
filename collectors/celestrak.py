"""CelesTrak TLE collector & sgp4 orbital propagator (strictly gated by ingested_at <= T_k)."""

from __future__ import annotations

import itertools
import math
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg
from psycopg.rows import dict_row
from sgp4.api import Satrec, jday

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import ensure_source_tx, upsert_artifact_tx, write_bronze_first
from lake.bronze import BronzeStore

CELESTRAK_SOURCE_ID = "celestrak_tle"
CELESTRAK_GP_URL = "https://celestrak.org/NORAD/elements/gp.php"

TRACKED_SATELLITES: tuple[tuple[str, str], ...] = (
    ("SENTINEL-1C", "sar"),
    ("SENTINEL-1D", "sar"),
    ("SENTINEL-2B", "eo"),
    ("SENTINEL-2C", "eo"),
    ("SENTINEL-5P", "eo"),
    ("ISS (ZARYA)", "station"),
)

EARTH_RADIUS_KM = 6371.0088


@dataclass(frozen=True, slots=True)
class SatelliteIngestStats:
    artifact_id: str
    tles_inserted: int
    satellites_parsed: int


def _parse_tle_epoch(line1: str) -> datetime:
    epoch_str = line1[18:32].strip()
    yy = int(epoch_str[:2])
    year = 2000 + yy if yy < 57 else 1900 + yy
    day_of_year = float(epoch_str[2:])
    return datetime(year, 1, 1, tzinfo=UTC) + timedelta(days=day_of_year - 1.0)


def parse_tle_blocks(text: str, constellation_map: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """Parse 3-line TLE text blocks into structured records."""
    cmap = constellation_map or {}
    lines = [ln.rstrip() for ln in text.splitlines() if ln.strip()]
    out: list[dict[str, Any]] = []
    i = 0
    while i + 2 < len(lines):
        if lines[i + 1].startswith("1 ") and lines[i + 2].startswith("2 "):
            name = lines[i].strip()
            l1 = lines[i + 1].strip()
            l2 = lines[i + 2].strip()
            try:
                norad_id = int(l1[2:7].strip())
                epoch = _parse_tle_epoch(l1)
            except ValueError:
                i += 1
                continue
            out.append(
                {
                    "norad_id": norad_id,
                    "name": name,
                    "constellation": cmap.get(name.upper(), "eo"),
                    "line1": l1,
                    "line2": l2,
                    "epoch": epoch,
                }
            )
            i += 3
        else:
            i += 1
    return out


def ingest_tle_text(
    *,
    raw_bytes: bytes,
    uri: str,
    fetched_at: datetime,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    constellation_map: dict[str, str] | None = None,
    ingested_at: datetime | None = None,
) -> SatelliteIngestStats:
    effective_ingested = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=CELESTRAK_SOURCE_ID,
        uri=uri,
        content_type="text/plain",
        fetched_at=fetched_at,
        knowledge_mode="live",
    )
    records = parse_tle_blocks(raw_bytes.decode("utf-8", errors="replace"), constellation_map)
    inserted = 0
    with conn.transaction():
        ensure_source_tx(
            conn,
            source_id=CELESTRAK_SOURCE_ID,
            display_name="CelesTrak NORAD GP/TLE Elements",
            domain="transponder",
            license_tier="free_public",
            base_url=CELESTRAK_GP_URL,
            rate_limit_rpm=6,
        )
        upsert_artifact_tx(conn, ref, ingested_at=effective_ingested)
        for rec in records:
            row = conn.execute(
                """
                INSERT INTO satellite_tles (
                    norad_id, name, constellation, line1, line2, epoch,
                    artifact_id, ingested_at
                )
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s)
                ON CONFLICT (norad_id, epoch) DO NOTHING
                RETURNING id
                """,
                (
                    rec["norad_id"],
                    rec["name"],
                    rec["constellation"],
                    rec["line1"],
                    rec["line2"],
                    rec["epoch"],
                    ref.artifact_id,
                    effective_ingested,
                ),
            ).fetchone()
            if row is not None:
                inserted += 1
    return SatelliteIngestStats(
        artifact_id=ref.artifact_id,
        tles_inserted=inserted,
        satellites_parsed=len(records),
    )


def fetch_and_ingest_celestrak(
    *,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    client: SafeHttpClient | None = None,
) -> SatelliteIngestStats:
    own = client is None
    http = client or SafeHttpClient(rate_per_sec=0.5, burst=1.0, timeout_s=20.0)
    chunks: list[str] = []
    cmap = {name.upper(): grp for name, grp in TRACKED_SATELLITES}
    try:
        fetched_at = datetime.now(UTC)
        for name, _grp in TRACKED_SATELLITES:
            resp = http.request("GET", CELESTRAK_GP_URL, params={"NAME": name, "FORMAT": "tle"})
            txt = resp.content.decode("utf-8", errors="replace").strip()
            if txt and "No GP data" not in txt:
                chunks.append(txt)
    finally:
        if own:
            http.close()

    combined = ("\n".join(chunks) + ("\n" if chunks else "")).encode("utf-8")
    return ingest_tle_text(
        raw_bytes=combined,
        uri=CELESTRAK_GP_URL,
        fetched_at=fetched_at,
        ingested_at=fetched_at,
        bronze=bronze,
        conn=conn,
        constellation_map=cmap,
    )


def _gmst_rad(jd: float, fr: float) -> float:
    jd_full = jd + fr
    t_ut1 = (jd_full - 2451545.0) / 36525.0
    sec = (
        67310.54841
        + (876600.0 * 3600.0 + 8640184.812866) * t_ut1
        + 0.093104 * t_ut1 * t_ut1
        - 6.2e-6 * t_ut1 * t_ut1 * t_ut1
    )
    return (sec % 86400.0) * (2.0 * math.pi / 86400.0)


def _teme_to_geodetic(r_km: tuple[float, float, float], jd: float, fr: float) -> tuple[float, float, float]:
    x, y, z = r_km
    gmst = _gmst_rad(jd, fr)
    cos_g = math.cos(gmst)
    sin_g = math.sin(gmst)
    x_ecef = x * cos_g + y * sin_g
    y_ecef = -x * sin_g + y * cos_g
    lon = math.degrees(math.atan2(y_ecef, x_ecef))
    hyp = math.hypot(x_ecef, y_ecef)
    lat = math.degrees(math.atan2(z, hyp))
    alt_km = math.sqrt(x_ecef * x_ecef + y_ecef * y_ecef + z * z) - EARTH_RADIUS_KM
    return lat, lon, alt_km


def _split_antimeridian(pts: list[list[float]]) -> list[list[list[float]]]:
    if not pts:
        return []
    segs: list[list[list[float]]] = [[pts[0]]]
    for prev, cur in itertools.pairwise(pts):
        if abs(cur[0] - prev[0]) > 180.0:
            segs.append([cur])
        else:
            segs[-1].append(cur)
    return [s for s in segs if len(s) >= 2]


def propagate_satellites_at(
    conn: psycopg.Connection[Any],
    *,
    t_v: datetime,
    t_k: datetime,
    track_half_min: int = 45,
    step_sec: int = 60,
) -> list[dict[str, Any]]:
    """Propagate latest TLEs known at ingested_at <= t_k to exact UTC time t_v."""
    tv_utc = t_v.astimezone(UTC)
    tk_utc = t_k.astimezone(UTC)
    with conn.cursor(row_factory=dict_row) as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (norad_id)
                norad_id, name, constellation, line1, line2, epoch, artifact_id, ingested_at
            FROM satellite_tles
            WHERE ingested_at <= %s
            ORDER BY norad_id, epoch DESC, ingested_at DESC
            """,
            (tk_utc,),
        )
        tles = cur.fetchall()

    results: list[dict[str, Any]] = []
    for row in tles:
        sat = Satrec.twoline2rv(str(row["line1"]), str(row["line2"]))
        jd, fr = jday(
            tv_utc.year, tv_utc.month, tv_utc.day, tv_utc.hour, tv_utc.minute, tv_utc.second + tv_utc.microsecond / 1e6
        )
        err, r_km, v_kms = sat.sgp4(jd, fr)
        if err != 0:
            continue
        lat, lon, alt_km = _teme_to_geodetic((r_km[0], r_km[1], r_km[2]), jd, fr)
        vel_kms = math.sqrt(v_kms[0] ** 2 + v_kms[1] ** 2 + v_kms[2] ** 2)

        raw_track: list[list[float]] = []
        for offset in range(-track_half_min * 60, track_half_min * 60 + 1, step_sec):
            t_pt = tv_utc + timedelta(seconds=offset)
            jd_p, fr_p = jday(
                t_pt.year, t_pt.month, t_pt.day, t_pt.hour, t_pt.minute, t_pt.second
            )
            e_p, r_p, _ = sat.sgp4(jd_p, fr_p)
            if e_p == 0:
                la, lo, _ = _teme_to_geodetic((r_p[0], r_p[1], r_p[2]), jd_p, fr_p)
                raw_track.append([round(lo, 3), round(la, 3)])

        # Typical EO/SAR swath radius approximation (km) for display only.
        swath_km = 125.0 if row["constellation"] == "sar" else (145.0 if row["constellation"] == "eo" else 220.0)
        results.append(
            {
                "norad_id": int(row["norad_id"]),
                "name": row["name"],
                "constellation": row["constellation"],
                "lat": round(lat, 4),
                "lon": round(lon, 4),
                "alt_km": round(alt_km, 1),
                "vel_kms": round(vel_kms, 2),
                "footprint_radius_m": swath_km * 1000.0,
                "ground_track_segments": _split_antimeridian(raw_track),
                "epoch": row["epoch"].astimezone(UTC).isoformat(),
                "ingested_at": row["ingested_at"].astimezone(UTC).isoformat(),
                "artifact_id": str(row["artifact_id"]).strip(),
            }
        )
    return results
