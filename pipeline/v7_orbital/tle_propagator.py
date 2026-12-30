"""Live CelesTrak TLE fetcher and SGP4 WGS-84 ground-track propagator.

Dynamically discovers active Earth Observation spacecraft from CelesTrak GP
feeds (no hardcoded NORAD IDs), archives raw Bronze 3LE feeds with SHA-256
sidecars, maintains a real-data fallback cache for temporary rate limits,
and converts SGP4 TEME states to WGS-84 geodetic coordinates using GMST
rotation and iterative Bowring-style ellipsoid inversion.
"""

from __future__ import annotations

import hashlib
import math
import os
import re
import tempfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
from sgp4.api import Satrec, jday

from pipeline.v7_orbital.contracts import FeedStatus, PassDirection, TleRecord, TlesPayload

SensorClass = str

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_BRONZE_DIR = PROJECT_ROOT / "data" / "v7_orbital" / "bronze"
DEFAULT_CACHE_PATH = PROJECT_ROOT / "data" / "v7_orbital" / "cache" / "tles_latest.json"

CELESTRAK_PRIMARY_FEEDS: tuple[str, ...] = (
    "https://celestrak.org/NORAD/elements/gp.php?GROUP=resource&FORMAT=tle",
    "https://celestrak.org/NORAD/elements/gp.php?GROUP=weather&FORMAT=tle",
)
CELESTRAK_FALLBACK_FEED = (
    "https://celestrak.org/NORAD/elements/gp.php?GROUP=active&FORMAT=tle"
)

USER_AGENT = "Neton-v7-Orbital/1.0 (open-source research terminal; polite polling)"

# WGS-84 ellipsoid constants (km)
WGS84_A_KM = 6378.137
WGS84_F = 1.0 / 298.257223563
WGS84_E2 = 2.0 * WGS84_F - WGS84_F * WGS84_F


@dataclass(frozen=True)
class _SpacecraftSpec:
    canonical_name: str
    constellation: str
    sensor_class: str
    nominal_resolution_m: float
    swath_km: float


_SPACECRAFT_SPECS: dict[str, _SpacecraftSpec] = {
    # Sentinel-1 (SAR C-band)
    "SENTINEL-1A": _SpacecraftSpec("SENTINEL-1A", "Sentinel-1", "SAR_C", 10.0, 250.0),
    "SENTINEL-1B": _SpacecraftSpec("SENTINEL-1B", "Sentinel-1", "SAR_C", 10.0, 250.0),
    "SENTINEL-1C": _SpacecraftSpec("SENTINEL-1C", "Sentinel-1", "SAR_C", 10.0, 250.0),
    "SENTINEL-1D": _SpacecraftSpec("SENTINEL-1D", "Sentinel-1", "SAR_C", 10.0, 250.0),
    # Sentinel-2 (Optical MSI)
    "SENTINEL-2A": _SpacecraftSpec("SENTINEL-2A", "Sentinel-2", "OPTICAL_MSI", 10.0, 290.0),
    "SENTINEL-2B": _SpacecraftSpec("SENTINEL-2B", "Sentinel-2", "OPTICAL_MSI", 10.0, 290.0),
    "SENTINEL-2C": _SpacecraftSpec("SENTINEL-2C", "Sentinel-2", "OPTICAL_MSI", 10.0, 290.0),
    # Sentinel-5P (Atmospheric TROPOMI)
    "SENTINEL-5P": _SpacecraftSpec("SENTINEL-5P", "Sentinel-5P", "ATMOS_TROPOMI", 3500.0, 2600.0),
    # Landsat 8 & 9 (Thermal TIRS / OLI)
    "LANDSAT 8": _SpacecraftSpec("LANDSAT 8", "Landsat", "THERMAL_TIRS", 30.0, 185.0),
    "LANDSAT 9": _SpacecraftSpec("LANDSAT 9", "Landsat", "THERMAL_TIRS", 30.0, 185.0),
    # JPSS / VIIRS thermal constellations
    "SUOMI NPP": _SpacecraftSpec("SUOMI NPP", "JPSS", "VIIRS_THERMAL", 375.0, 3040.0),
    "NOAA 20": _SpacecraftSpec("NOAA-20", "JPSS", "VIIRS_THERMAL", 375.0, 3040.0),
    "NOAA-20": _SpacecraftSpec("NOAA-20", "JPSS", "VIIRS_THERMAL", 375.0, 3040.0),
    "NOAA 21": _SpacecraftSpec("NOAA-21", "JPSS", "VIIRS_THERMAL", 375.0, 3040.0),
    "NOAA-21": _SpacecraftSpec("NOAA-21", "JPSS", "VIIRS_THERMAL", 375.0, 3040.0),
}

_REQUIRED_CONSTELLATIONS: frozenset[str] = frozenset(
    {"Sentinel-1", "Sentinel-2", "Sentinel-5P", "Landsat", "JPSS"}
)

_PARENS_RE = re.compile(r"\s*\([^)]*\)\s*$")
_SPACES_RE = re.compile(r"\s+")


@dataclass(frozen=True)
class RawTleEntry:
    name: str
    line1: str
    line2: str
    norad_id: int
    epoch_utc: datetime
    source_url: str
    sha256: str
    spec: _SpacecraftSpec


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _normalize_spacecraft_name(raw_name: str) -> str:
    cleaned = raw_name.strip().upper()
    cleaned = _PARENS_RE.sub("", cleaned)
    cleaned = _SPACES_RE.sub(" ", cleaned).strip()
    return cleaned


def _match_spec(raw_name: str) -> _SpacecraftSpec | None:
    norm = _normalize_spacecraft_name(raw_name)
    return _SPACECRAFT_SPECS.get(norm)


def parse_tle_epoch_utc(line1: str) -> datetime:
    """Parse exact UTC epoch from TLE line1 columns [18:32] (pivot <57 -> 2000+yy)."""
    epoch_field = line1[18:32].strip()
    if len(epoch_field) < 5:
        raise ValueError(f"Malformed TLE epoch field: {epoch_field!r}")
    year_2d = int(epoch_field[:2])
    year = 2000 + year_2d if year_2d < 57 else 1900 + year_2d
    day_of_year = float(epoch_field[2:])
    return datetime(year, 1, 1, tzinfo=UTC) + timedelta(days=day_of_year - 1.0)


def parse_3le_feed(raw_text: str, source_url: str) -> list[RawTleEntry]:
    """Parse a 3LE text feed and return matching active EO spacecraft entries."""
    lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip()]
    entries: list[RawTleEntry] = []
    idx = 0
    total = len(lines)
    while idx + 2 < total:
        name = lines[idx]
        line1 = lines[idx + 1]
        line2 = lines[idx + 2]
        if (
            not name.startswith(("1 ", "2 "))
            and line1.startswith("1 ")
            and line2.startswith("2 ")
            and len(line1) >= 69
            and len(line2) >= 69
        ):
            spec = _match_spec(name)
            if spec is not None:
                try:
                    norad_id = int(line1[2:7].strip())
                    epoch_utc = parse_tle_epoch_utc(line1)
                except ValueError:
                    idx += 3
                    continue
                record_text = f"{name}\n{line1}\n{line2}"
                entries.append(
                    RawTleEntry(
                        name=name.strip(),
                        line1=line1,
                        line2=line2,
                        norad_id=norad_id,
                        epoch_utc=epoch_utc,
                        source_url=source_url,
                        sha256=_sha256_text(record_text),
                        spec=spec,
                    )
                )
            idx += 3
        else:
            idx += 1
    return entries


def datetime_to_jd(dt_utc: datetime) -> tuple[float, float]:
    """Convert timezone-aware datetime to Julian date pair (jd, fr) for SGP4."""
    utc = dt_utc.astimezone(UTC)
    second = utc.second + utc.microsecond / 1_000_000.0
    jd, fr = jday(utc.year, utc.month, utc.day, utc.hour, utc.minute, second)
    return float(jd), float(fr)


def gmst_radians(jd: float, fr: float) -> float:
    """Compute Greenwich Mean Sidereal Time (radians) from UT1/UTC Julian Date."""
    t_ut1 = ((jd - 2451545.0) + fr) / 36525.0
    theta_sec = (
        67310.54841
        + (876600.0 * 3600.0 + 8640184.812866) * t_ut1
        + 0.093104 * (t_ut1 * t_ut1)
        - 6.2e-6 * (t_ut1 * t_ut1 * t_ut1)
    )
    theta_sec = theta_sec % 86400.0
    return (theta_sec / 86400.0) * (2.0 * math.pi)


def teme_to_ecef_km(
    x_teme: float,
    y_teme: float,
    z_teme: float,
    gmst_rad: float,
) -> tuple[float, float, float]:
    """Rotate TEME position vector (km) into ITRF/ECEF frame via Z-axis GMST rotation."""
    cos_g = math.cos(gmst_rad)
    sin_g = math.sin(gmst_rad)
    x_ecef = cos_g * x_teme + sin_g * y_teme
    y_ecef = -sin_g * x_teme + cos_g * y_teme
    return x_ecef, y_ecef, z_teme


def ecef_to_geodetic_wgs84(
    x_ecef: float,
    y_ecef: float,
    z_ecef: float,
) -> tuple[float, float, float]:
    """Convert ECEF (km) to WGS-84 geodetic (lat_deg, lon_deg, alt_km)."""
    lon_rad = math.atan2(y_ecef, x_ecef)
    r_xy = math.hypot(x_ecef, y_ecef)

    if r_xy < 1e-9:
        lat_deg = 90.0 if z_ecef >= 0.0 else -90.0
        b_km = WGS84_A_KM * (1.0 - WGS84_F)
        alt_km = abs(z_ecef) - b_km
        return lat_deg, math.degrees(lon_rad), alt_km

    # Bowring-style initial latitude estimate
    lat = math.atan2(z_ecef, r_xy * (1.0 - WGS84_E2))
    alt_km = 0.0
    for _ in range(8):
        sin_lat = math.sin(lat)
        cos_lat = math.cos(lat)
        n = WGS84_A_KM / math.sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
        if abs(cos_lat) > 1e-6:
            alt_km = r_xy / cos_lat - n
        else:
            alt_km = abs(z_ecef) / max(abs(sin_lat), 1e-12) - n * (1.0 - WGS84_E2)
        lat_next = math.atan2(z_ecef, r_xy * (1.0 - WGS84_E2 * n / (n + alt_km)))
        if abs(lat_next - lat) < 1e-12:
            lat = lat_next
            break
        lat = lat_next

    sin_lat = math.sin(lat)
    cos_lat = math.cos(lat)
    n = WGS84_A_KM / math.sqrt(1.0 - WGS84_E2 * sin_lat * sin_lat)
    if abs(cos_lat) > 1e-6:
        alt_km = r_xy / cos_lat - n
    else:
        alt_km = abs(z_ecef) / max(abs(sin_lat), 1e-12) - n * (1.0 - WGS84_E2)

    return math.degrees(lat), math.degrees(lon_rad), alt_km


def build_satrec(line1: str, line2: str) -> Satrec:
    """Create an SGP4 Satrec propagator instance from TLE lines 1 and 2."""
    sat: Satrec = Satrec.twoline2rv(line1, line2)
    return sat


def propagate_ecef_km(sat: Satrec, dt_utc: datetime) -> tuple[float, float, float]:
    """Propagate satellite to `dt_utc` and return ECEF coordinates in km."""
    jd, fr = datetime_to_jd(dt_utc)
    err, r_teme, _ = sat.sgp4(jd, fr)
    if err != 0:
        raise RuntimeError(f"SGP4 propagation error code={err} at {dt_utc.isoformat()}")
    gmst = gmst_radians(jd, fr)
    return teme_to_ecef_km(float(r_teme[0]), float(r_teme[1]), float(r_teme[2]), gmst)


def propagate_geodetic(sat: Satrec, dt_utc: datetime) -> tuple[float, float, float]:
    """Propagate satellite to `dt_utc` and return (lat_deg, lon_deg, alt_km)."""
    x_ecef, y_ecef, z_ecef = propagate_ecef_km(sat, dt_utc)
    return ecef_to_geodetic_wgs84(x_ecef, y_ecef, z_ecef)


def compute_pass_direction(sat: Satrec, dt_utc: datetime) -> PassDirection:
    """Determine ASC/DESC pass direction using latitude derivative over +30s."""
    lat_now, _, _ = propagate_geodetic(sat, dt_utc)
    lat_next, _, _ = propagate_geodetic(sat, dt_utc + timedelta(seconds=30))
    return "ASC" if lat_next > lat_now else "DESC"


def compute_ground_track_preview(
    sat: Satrec,
    now_utc: datetime,
) -> list[tuple[float, float, float]]:
    """Compute ground track from -45 min to +90 min at 2-minute steps [lon, lat, alt_km]."""
    points: list[tuple[float, float, float]] = []
    for offset_min in range(-45, 91, 2):
        t = now_utc + timedelta(minutes=offset_min)
        lat_deg, lon_deg, alt_km = propagate_geodetic(sat, t)
        points.append((round(lon_deg, 4), round(lat_deg, 4), round(alt_km, 2)))
    return points


def _atomic_write_text(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", dir=str(path.parent))
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _save_bronze_tle_archive(
    bronze_dir: Path, raw_chunks: list[tuple[str, str]], ts: datetime
) -> Path:
    stamp = ts.strftime("%Y%m%dT%H%M%SZ")
    combined_parts = [f"# SOURCE: {url}\n{text.rstrip()}\n" for url, text in raw_chunks]
    payload = "\n".join(combined_parts)
    bronze_path = bronze_dir / f"tles_{stamp}.tle"
    _atomic_write_text(bronze_path, payload)
    digest = _sha256_text(payload)
    _atomic_write_text(bronze_dir / f"tles_{stamp}.tle.sha256", f"{digest}  {bronze_path.name}\n")
    return bronze_path


def _build_tle_record(entry: RawTleEntry, now_utc: datetime) -> TleRecord:
    sat = build_satrec(entry.line1, entry.line2)
    age_hours = (now_utc - entry.epoch_utc).total_seconds() / 3600.0
    track = compute_ground_track_preview(sat, now_utc)
    direction = compute_pass_direction(sat, now_utc)
    return TleRecord(
        norad_id=entry.norad_id,
        name=entry.spec.canonical_name,
        constellation=entry.spec.constellation,
        sensor_class=entry.spec.sensor_class,  # type: ignore[arg-type]
        nominal_resolution_m=entry.spec.nominal_resolution_m,
        swath_km=entry.spec.swath_km,
        line1=entry.line1,
        line2=entry.line2,
        tle_epoch_utc=entry.epoch_utc.isoformat(),
        tle_age_hours=round(age_hours, 3),
        is_stale=age_hours > 48.0,
        source_url=entry.source_url,
        sha256=entry.sha256,
        ground_track_preview=track,
        pass_direction_now=direction,
    )


def _refresh_cached_payload(
    cache_path: Path,
    now_utc: datetime,
    warnings: list[str],
) -> TlesPayload | None:
    if not cache_path.exists():
        return None
    try:
        cached = TlesPayload.model_validate_json(cache_path.read_text(encoding="utf-8"))
    except Exception as exc:
        warnings.append(f"Failed to read fallback cache {cache_path}: {exc}")
        return None
    if not cached.satellites:
        return None

    refreshed: list[TleRecord] = []
    for rec in cached.satellites:
        try:
            epoch_utc = parse_tle_epoch_utc(rec.line1)
            sat = build_satrec(rec.line1, rec.line2)
            age_hours = (now_utc - epoch_utc).total_seconds() / 3600.0
            track = compute_ground_track_preview(sat, now_utc)
            direction = compute_pass_direction(sat, now_utc)
            refreshed.append(
                rec.model_copy(
                    update={
                        "tle_age_hours": round(age_hours, 3),
                        "is_stale": age_hours > 48.0,
                        "ground_track_preview": track,
                        "pass_direction_now": direction,
                    }
                )
            )
        except Exception as exc:
            warnings.append(f"Skipped cached TLE {rec.name} ({rec.norad_id}): {exc}")

    if not refreshed:
        return None

    warnings.append(f"Serving {len(refreshed)} cached real TLEs from {cache_path.name}.")
    return TlesPayload(
        fetched_at_utc=cached.fetched_at_utc,
        ingested_at_utc=now_utc.isoformat(),
        status="DEGRADED",
        source=f"cache:{cache_path.name}",
        satellites=refreshed,
        warnings=warnings,
    )


def _fetch_feed(client: httpx.Client, url: str) -> tuple[str | None, int | None, str | None]:
    try:
        resp = client.get(url)
    except httpx.HTTPError as exc:
        return None, None, f"HTTP error fetching {url}: {exc}"
    if resp.status_code != 200:
        return None, resp.status_code, f"Non-200 ({resp.status_code}) fetching {url}"
    return resp.text, resp.status_code, None


def fetch_and_build_tles(
    now_utc: datetime | None = None,
    cache_path: Path | None = None,
    *,
    bronze_dir: Path | None = None,
    timeout_s: float = 20.0,
) -> TlesPayload:
    """Fetch active EO spacecraft TLEs from CelesTrak and propagate ground tracks.

    Falls back to `cache_path` (real cached TLEs only, never synthetic) with
    `status="DEGRADED"` when CelesTrak is unreachable or rate-limited.
    """
    now = now_utc.astimezone(UTC) if now_utc is not None else datetime.now(UTC)
    resolved_cache = cache_path if cache_path is not None else DEFAULT_CACHE_PATH
    resolved_bronze = bronze_dir if bronze_dir is not None else DEFAULT_BRONZE_DIR

    warnings: list[str] = []
    raw_chunks: list[tuple[str, str]] = []
    by_norad: dict[int, RawTleEntry] = {}
    saw_rate_limit = False

    timeout = httpx.Timeout(timeout_s, connect=min(10.0, timeout_s))
    with httpx.Client(
        headers={"User-Agent": USER_AGENT},
        timeout=timeout,
        follow_redirects=True,
    ) as client:
        for url in CELESTRAK_PRIMARY_FEEDS:
            text, code, err = _fetch_feed(client, url)
            if code == 429:
                saw_rate_limit = True
            if err is not None or text is None:
                if err is not None:
                    warnings.append(err)
                continue
            raw_chunks.append((url, text))
            for entry in parse_3le_feed(text, url):
                prev = by_norad.get(entry.norad_id)
                if prev is None or entry.epoch_utc > prev.epoch_utc:
                    by_norad[entry.norad_id] = entry

        found_constellations = {e.spec.constellation for e in by_norad.values()}
        missing = _REQUIRED_CONSTELLATIONS - found_constellations
        if missing:
            text, code, err = _fetch_feed(client, CELESTRAK_FALLBACK_FEED)
            if code == 429:
                saw_rate_limit = True
            if err is not None or text is None:
                if err is not None:
                    warnings.append(err)
            else:
                raw_chunks.append((CELESTRAK_FALLBACK_FEED, text))
                for entry in parse_3le_feed(text, CELESTRAK_FALLBACK_FEED):
                    prev = by_norad.get(entry.norad_id)
                    if prev is None or entry.epoch_utc > prev.epoch_utc:
                        by_norad[entry.norad_id] = entry

    if not by_norad:
        cached_payload = _refresh_cached_payload(resolved_cache, now, warnings)
        if cached_payload is not None:
            return cached_payload
        status: FeedStatus = "RATE_LIMITED" if saw_rate_limit else "DEGRADED"
        return TlesPayload(
            fetched_at_utc=now.isoformat(),
            ingested_at_utc=now.isoformat(),
            status=status,
            source="celestrak",
            satellites=[],
            warnings=warnings or ["No matching active EO satellites returned from CelesTrak."],
        )

    if raw_chunks:
        try:
            _save_bronze_tle_archive(resolved_bronze, raw_chunks, now)
        except OSError as exc:
            warnings.append(f"Failed to persist Bronze TLE archive: {exc}")

    records: list[TleRecord] = []
    sorted_entries = sorted(
        by_norad.values(),
        key=lambda e: (e.spec.constellation, e.spec.canonical_name, e.norad_id),
    )
    for entry in sorted_entries:
        try:
            records.append(_build_tle_record(entry, now))
        except Exception as exc:
            warnings.append(
                f"Failed propagating {entry.spec.canonical_name} ({entry.norad_id}): {exc}"
            )

    final_constellations = {r.constellation for r in records}
    still_missing = sorted(_REQUIRED_CONSTELLATIONS - final_constellations)
    if still_missing:
        warnings.append(f"Missing constellations from live feed: {', '.join(still_missing)}")

    payload_status: FeedStatus = "OK" if not warnings else "DEGRADED"
    sources = sorted({url for url, _ in raw_chunks})
    payload = TlesPayload(
        fetched_at_utc=now.isoformat(),
        ingested_at_utc=now.isoformat(),
        status=payload_status,
        source=";".join(sources) if sources else "celestrak",
        satellites=records,
        warnings=warnings,
    )

    if records:
        try:
            _atomic_write_text(resolved_cache, payload.model_dump_json(indent=2))
        except OSError as exc:
            payload = payload.model_copy(
                update={
                    "status": "DEGRADED",
                    "warnings": [*payload.warnings, f"Failed writing cache: {exc}"],
                }
            )

    return payload
