"""IMF PortWatch physical maritime chokepoint & port traffic lake builder.

Builds the Neton v5 ULTRA OMNISCIENCE maritime dataset under ``data/v5_ultra/``:
1. ``portwatch_chokepoints_2019_2026.parquet`` — daily vessel transits & capacity
   for all 28 IMF PortWatch chokepoints with exact Tuesday 14:00 UTC publication
   lags (``published_t_k`` / ``first_tradable_date``) and strictly causal ``t - 1``
   Open-Meteo weather/marine features.
2. ``portwatch_ports_2019_2026.parquet`` — daily port calls & import/export flows
   for strategic global energy, semiconductor, and container ports (degrades
   gracefully to an empty typed Parquet if ArcGIS org quota throttles).
3. ``portwatch_disruptions.parquet`` — curated IMF PortWatch maritime disruption
   events with geometry coordinates and affected ports.
4. ``portwatch_spillover_edges.json`` — directed maritime voyage-time lag graph
   connecting chokepoints and strategic ports.
5. Optional idempotent upsert (``ON CONFLICT DO NOTHING``) of the latest
   vintage batch into PostgreSQL ``v5_portwatch_vintages``.

Every raw ArcGIS JSON page and Open-Meteo JSON response is cached permanently
under ``data/v5_ultra/cache/`` so reruns are instant and zero-quota.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import logging
import math
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

from pipeline.v5_ultra.contracts import (
    HOLDOUT_END_DATE,
    V5_DATA_DIR,
    portwatch_first_tradable_date,
    portwatch_publication_t_k_utc,
)

logger = logging.getLogger(__name__)

ARCGIS_BASE_URL = (
    "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services"
)
OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
OPEN_METEO_MARINE_URL = "https://marine-api.open-meteo.com/v1/marine"

DEFAULT_PG_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"

PORTWATCH_CACHE_DIR = V5_DATA_DIR / "cache" / "portwatch"
WEATHER_CACHE_DIR = V5_DATA_DIR / "cache" / "portwatch_weather"

CHOKEPOINTS_PARQUET = V5_DATA_DIR / "portwatch_chokepoints_2019_2026.parquet"
PORTS_PARQUET = V5_DATA_DIR / "portwatch_ports_2019_2026.parquet"
DISRUPTIONS_PARQUET = V5_DATA_DIR / "portwatch_disruptions.parquet"
SPILLOVER_EDGES_JSON = V5_DATA_DIR / "portwatch_spillover_edges.json"

DATA_START_DATE = date(2019, 1, 1)
WEATHER_START_DATE = DATA_START_DATE - timedelta(days=1)  # t-1 causal for 2019-01-01
DATA_END_DATE = HOLDOUT_END_DATE  # 2026-12-29

ARCGIS_PACE_SECONDS = 1.8
ARCGIS_429_SLEEP_SECONDS = 65.0
WEATHER_PACE_SECONDS = 0.25

# Priority-ordered strategic global energy, semiconductor, and container ports.
STRATEGIC_PORTS: tuple[str, ...] = (
    "Singapore",
    "Rotterdam",
    "Shanghai",
    "Fujairah",
    "Port Said",
    "Houston",
    "Kaohsiung",
    "Busan",
    "Antwerp",
    "Los Angeles",
    "Long Beach",
    "Algeciras",
    "Ras Tanura",
    "Jebel Ali",
    "Gibraltar",
    "Suez",
    "Ningbo",
    "Yokohama",
    "Hamburg",
    "Tanjung Pelepas",
    "Qingdao",
    "Hong Kong",
    "Santos",
    "Tianjin",
    "Valencia",
)

CHOKEPOINTS_SCHEMA = pa.schema(
    [
        ("obs_date", pa.date32()),
        ("portid", pa.string()),
        ("portname", pa.string()),
        ("country", pa.string()),
        ("iso3", pa.string()),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("n_total", pa.float64()),
        ("n_tanker", pa.float64()),
        ("n_container", pa.float64()),
        ("n_dry_bulk", pa.float64()),
        ("n_general_cargo", pa.float64()),
        ("n_roro", pa.float64()),
        ("n_cargo", pa.float64()),
        ("capacity", pa.float64()),
        ("capacity_tanker", pa.float64()),
        ("capacity_container", pa.float64()),
        ("capacity_dry_bulk", pa.float64()),
        ("capacity_general_cargo", pa.float64()),
        ("capacity_roro", pa.float64()),
        ("capacity_cargo", pa.float64()),
        ("published_t_k", pa.timestamp("us", tz="UTC")),
        ("first_tradable_date", pa.date32()),
        ("weather_obs_date", pa.date32()),
        ("wind_speed_10m_max", pa.float64()),
        ("wind_gusts_10m_max", pa.float64()),
        ("surface_pressure_min", pa.float64()),
        ("wave_height_max", pa.float64()),
        ("source_sha256", pa.string()),
    ]
)

PORTS_SCHEMA = pa.schema(
    [
        ("obs_date", pa.date32()),
        ("portid", pa.string()),
        ("portname", pa.string()),
        ("country", pa.string()),
        ("iso3", pa.string()),
        ("portcalls", pa.float64()),
        ("portcalls_container", pa.float64()),
        ("portcalls_dry_bulk", pa.float64()),
        ("portcalls_general_cargo", pa.float64()),
        ("portcalls_roro", pa.float64()),
        ("portcalls_tanker", pa.float64()),
        ("portcalls_cargo", pa.float64()),
        ("import_total", pa.float64()),
        ("import_container", pa.float64()),
        ("import_dry_bulk", pa.float64()),
        ("import_tanker", pa.float64()),
        ("export_total", pa.float64()),
        ("export_container", pa.float64()),
        ("export_dry_bulk", pa.float64()),
        ("export_tanker", pa.float64()),
        ("published_t_k", pa.timestamp("us", tz="UTC")),
        ("first_tradable_date", pa.date32()),
        ("source_sha256", pa.string()),
    ]
)

DISRUPTIONS_SCHEMA = pa.schema(
    [
        ("eventid", pa.string()),
        ("eventtype", pa.string()),
        ("eventname", pa.string()),
        ("alertlevel", pa.string()),
        ("country", pa.string()),
        ("from_date", pa.date32()),
        ("to_date", pa.date32()),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("affectedports", pa.string()),
        ("n_affectedports", pa.int64()),
        ("severitytext", pa.string()),
        ("edit_date", pa.string()),
        ("source_sha256", pa.string()),
    ]
)


def _sha256_bytes(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _atomic_write_bytes(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_bytes(data)
    tmp.replace(path)


def _to_float(val: Any) -> float | None:
    if val is None or val == "":
        return None
    try:
        out = float(val)
    except (TypeError, ValueError):
        return None
    return out if math.isfinite(out) else None


def _to_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    try:
        return int(val)
    except (TypeError, ValueError):
        return None


def _to_str(val: Any) -> str | None:
    if val is None:
        return None
    s = str(val).strip()
    return s if s else None


def _parse_arcgis_date(
    val: Any,
    year: Any = None,
    month: Any = None,
    day: Any = None,
) -> date | None:
    """Parse ArcGIS date safely without local-timezone drift."""
    yi, mi, di = _to_int(year), _to_int(month), _to_int(day)
    if yi is not None and mi is not None and di is not None:
        try:
            return date(yi, mi, di)
        except ValueError:
            pass
    if val is None or val == "":
        return None
    if isinstance(val, (int, float)) and math.isfinite(float(val)):
        try:
            return datetime.fromtimestamp(float(val) / 1000.0, tz=UTC).date()
        except (OSError, OverflowError, ValueError):
            return None
    if isinstance(val, str):
        text = val.strip()
        if not text:
            return None
        try:
            return date.fromisoformat(text[:10])
        except ValueError:
            pass
        try:
            return datetime.fromisoformat(text.replace("Z", "+00:00")).astimezone(UTC).date()
        except ValueError:
            return None
    return None


def _safe_slug(name: str) -> str:
    chars = [ch.lower() if ch.isalnum() else "_" for ch in name.strip()]
    return "".join(chars).strip("_")


def _is_arcgis_429(payload: dict[str, Any]) -> bool:
    err = payload.get("error")
    if not isinstance(err, dict):
        return False
    if err.get("code") == 429:
        return True
    msg = f"{err.get('message', '')} {' '.join(str(d) for d in err.get('details', []))}"
    lowered = msg.lower()
    return "too many requests" in lowered or "quota exceeded" in lowered


class ArcGISQuotaExhaustedError(RuntimeError):
    """Raised when ArcGIS keeps returning quota error 429 across all retries."""


def fetch_arcgis_cached(
    client: httpx.Client,
    *,
    layer: str,
    params: dict[str, Any],
    cache_path: Path,
    max_429_retries: int = 4,
    sleep_429_seconds: float = ARCGIS_429_SLEEP_SECONDS,
    pace_seconds: float = ARCGIS_PACE_SECONDS,
) -> tuple[dict[str, Any], str]:
    """Fetch an ArcGIS query response with permanent cache and 429 quota guard."""
    if cache_path.exists():
        raw = cache_path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict) and not data.get("error"):
            return data, _sha256_bytes(raw)
        logger.warning("Ignoring corrupt/error cache file %s; refetching", cache_path)

    url = f"{ARCGIS_BASE_URL}/{layer}/FeatureServer/0/query"
    last_err: str = ""
    for attempt in range(max_429_retries + 1):
        try:
            resp = client.get(url, params=params)
        except httpx.HTTPError as exc:
            last_err = f"HTTP transport error: {exc}"
            if attempt < max_429_retries:
                wait = min(sleep_429_seconds, 5.0 * (attempt + 1))
                logger.warning("ArcGIS %s error (%s); retrying in %.1fs", layer, exc, wait)
                time.sleep(wait)
                continue
            raise RuntimeError(last_err) from exc

        if resp.status_code == 429:
            last_err = f"HTTP 429 on {layer}"
            if attempt < max_429_retries:
                logger.warning(
                    "ArcGIS HTTP 429 on %s (attempt %d/%d); sleeping %.0fs",
                    layer,
                    attempt + 1,
                    max_429_retries + 1,
                    sleep_429_seconds,
                )
                time.sleep(sleep_429_seconds)
                continue
            raise ArcGISQuotaExhaustedError(last_err)

        if resp.status_code >= 500:
            last_err = f"HTTP {resp.status_code} on {layer}"
            if attempt < max_429_retries:
                wait = 5.0 * (attempt + 1)
                logger.warning("ArcGIS %s HTTP %d; sleeping %.1fs", layer, resp.status_code, wait)
                time.sleep(wait)
                continue
            raise RuntimeError(last_err)

        raw = resp.content
        try:
            payload = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            last_err = f"Invalid JSON on {layer}: {exc}"
            if attempt < max_429_retries:
                time.sleep(5.0)
                continue
            raise RuntimeError(last_err) from exc

        if not isinstance(payload, dict):
            raise RuntimeError(f"Unexpected non-object JSON payload on {layer}")

        if _is_arcgis_429(payload):
            last_err = f"ArcGIS error 429 on {layer}: {payload.get('error')}"
            if attempt < max_429_retries:
                logger.warning(
                    "ArcGIS quota 429 on %s (attempt %d/%d); sleeping %.0fs",
                    layer,
                    attempt + 1,
                    max_429_retries + 1,
                    sleep_429_seconds,
                )
                time.sleep(sleep_429_seconds)
                continue
            raise ArcGISQuotaExhaustedError(last_err)

        if payload.get("error"):
            raise RuntimeError(f"ArcGIS error on {layer}: {payload['error']}")

        _atomic_write_bytes(cache_path, raw)
        if pace_seconds > 0:
            time.sleep(pace_seconds)
        return payload, _sha256_bytes(raw)

    raise ArcGISQuotaExhaustedError(last_err or f"ArcGIS failed on {layer}")


def fetch_chokepoint_metadata(
    client: httpx.Client,
    *,
    cache_dir: Path = PORTWATCH_CACHE_DIR,
) -> dict[str, dict[str, Any]]:
    """Fetch all 28 PortWatch chokepoint metadata rows keyed by ``portid``."""
    cache_path = cache_dir / "chokepoints_metadata.json"
    params: dict[str, Any] = {
        "where": "1=1",
        "outFields": (
            "portid,portname,country,ISO3,lat,lon,"
            "vessel_count_total,vessel_count_container,vessel_count_dry_bulk,"
            "vessel_count_general_cargo,vessel_count_RoRo,vessel_count_tanker"
        ),
        "returnGeometry": "false",
        "orderByFields": "portid ASC",
        "f": "json",
    }
    payload, _sha = fetch_arcgis_cached(
        client,
        layer="PortWatch_chokepoints_database",
        params=params,
        cache_path=cache_path,
        max_429_retries=6,
    )
    meta: dict[str, dict[str, Any]] = {}
    for feat in payload.get("features", []):
        attrs = feat.get("attributes") or {}
        pid = _to_str(attrs.get("portid"))
        if pid is None:
            continue
        meta[pid] = {
            "portid": pid,
            "portname": _to_str(attrs.get("portname")) or pid,
            "country": _to_str(attrs.get("country")),
            "iso3": _to_str(attrs.get("ISO3")),
            "lat": _to_float(attrs.get("lat")),
            "lon": _to_float(attrs.get("lon")),
            "vessel_count_total": _to_float(attrs.get("vessel_count_total")),
            "vessel_count_tanker": _to_float(attrs.get("vessel_count_tanker")),
            "vessel_count_container": _to_float(attrs.get("vessel_count_container")),
        }
    logger.info("Loaded %d chokepoint metadata records", len(meta))
    return meta


def fetch_daily_chokepoints_pages(
    client: httpx.Client,
    *,
    cache_dir: Path = PORTWATCH_CACHE_DIR,
    page_size: int = 10000,
) -> list[tuple[list[dict[str, Any]], str]]:
    """Paginate ``Daily_Chokepoints_Data`` using ``ObjectId ASC`` and cache every page."""
    pages: list[tuple[list[dict[str, Any]], str]] = []
    offset = 0
    max_pages = 25
    for page_idx in range(max_pages):
        cache_path = cache_dir / f"daily_chokepoints_offset_{offset:06d}.json"
        params: dict[str, Any] = {
            "where": "1=1",
            "outFields": (
                "date,year,month,day,portid,portname,"
                "n_container,n_dry_bulk,n_general_cargo,n_roro,n_tanker,n_cargo,n_total,"
                "capacity_container,capacity_dry_bulk,capacity_general_cargo,"
                "capacity_roro,capacity_tanker,capacity_cargo,capacity,ObjectId"
            ),
            "orderByFields": "ObjectId ASC",
            "resultOffset": offset,
            "resultRecordCount": page_size,
            "returnGeometry": "false",
            "f": "json",
        }
        payload, sha = fetch_arcgis_cached(
            client,
            layer="Daily_Chokepoints_Data",
            params=params,
            cache_path=cache_path,
            max_429_retries=6,
        )
        feats = payload.get("features") or []
        attrs_list = [f.get("attributes") or {} for f in feats if isinstance(f, dict)]
        pages.append((attrs_list, sha))
        logger.info(
            "Daily_Chokepoints_Data page %d offset=%d rows=%d exceeded=%s",
            page_idx,
            offset,
            len(attrs_list),
            bool(payload.get("exceededTransferLimit")),
        )
        if not attrs_list:
            break
        if len(attrs_list) < page_size and not payload.get("exceededTransferLimit"):
            break
        offset += len(attrs_list)
    return pages


def fetch_disruptions(
    client: httpx.Client,
    *,
    cache_dir: Path = PORTWATCH_CACHE_DIR,
) -> tuple[list[dict[str, Any]], str]:
    """Fetch all curated rows from ``portwatch_disruptions_database``."""
    cache_path = cache_dir / "disruptions_all.json"
    params: dict[str, Any] = {
        "where": "1=1",
        "outFields": (
            "eventid,eventtype,eventname,alertlevel,country,fromdate,todate,"
            "lat,long,affectedports,n_affectedports,severitytext,editdate"
        ),
        "orderByFields": "fromdate ASC",
        "resultRecordCount": 2000,
        "returnGeometry": "false",
        "f": "json",
    }
    payload, sha = fetch_arcgis_cached(
        client,
        layer="portwatch_disruptions_database",
        params=params,
        cache_path=cache_path,
        max_429_retries=6,
    )
    rows: list[dict[str, Any]] = []
    for feat in payload.get("features") or []:
        attrs = feat.get("attributes") or {}
        eventid = _to_str(attrs.get("eventid"))
        if eventid is None:
            continue
        rows.append(
            {
                "eventid": eventid,
                "eventtype": _to_str(attrs.get("eventtype")),
                "eventname": _to_str(attrs.get("eventname")),
                "alertlevel": _to_str(attrs.get("alertlevel")),
                "country": _to_str(attrs.get("country")),
                "from_date": _parse_arcgis_date(attrs.get("fromdate")),
                "to_date": _parse_arcgis_date(attrs.get("todate")),
                "lat": _to_float(attrs.get("lat")),
                "lon": _to_float(attrs.get("long")),
                "affectedports": _to_str(attrs.get("affectedports")),
                "n_affectedports": _to_int(attrs.get("n_affectedports")),
                "severitytext": _to_str(attrs.get("severitytext")),
                "edit_date": (
                    d.isoformat()
                    if (d := _parse_arcgis_date(attrs.get("editdate"))) is not None
                    else None
                ),
                "source_sha256": sha,
            }
        )
    logger.info("Loaded %d disruption events", len(rows))
    return rows, sha


def fetch_open_meteo_cached(
    client: httpx.Client,
    *,
    url: str,
    params: dict[str, Any],
    cache_path: Path,
    max_retries: int = 3,
    pace_seconds: float = WEATHER_PACE_SECONDS,
) -> dict[str, Any] | None:
    """Fetch an Open-Meteo daily JSON time series with permanent caching."""
    if cache_path.exists():
        raw = cache_path.read_bytes()
        data = json.loads(raw.decode("utf-8"))
        if isinstance(data, dict) and "daily" in data:
            return data

    for attempt in range(max_retries + 1):
        try:
            resp = client.get(url, params=params)
        except httpx.HTTPError as exc:
            if attempt < max_retries:
                time.sleep(2.0 * (attempt + 1))
                continue
            logger.warning("Open-Meteo transport error for %s: %s", cache_path.name, exc)
            return None

        if resp.status_code == 429 or resp.status_code >= 500:
            if attempt < max_retries:
                time.sleep(10.0 * (attempt + 1) if resp.status_code == 429 else 3.0 * (attempt + 1))
                continue
            logger.warning(
                "Open-Meteo HTTP %d for %s after retries", resp.status_code, cache_path.name
            )
            return None

        if resp.status_code != 200:
            logger.warning(
                "Open-Meteo HTTP %d for %s: %s", resp.status_code, cache_path.name, resp.text[:200]
            )
            return None

        raw = resp.content
        payload = json.loads(raw.decode("utf-8"))
        if isinstance(payload, dict) and "daily" in payload:
            _atomic_write_bytes(cache_path, raw)
            if pace_seconds > 0:
                time.sleep(pace_seconds)
            return payload
        return None
    return None


def fetch_chokepoint_weather_map(
    client: httpx.Client,
    metadata: dict[str, dict[str, Any]],
    *,
    start_date: date = WEATHER_START_DATE,
    end_date: date = DATA_END_DATE,
    cache_dir: Path = WEATHER_CACHE_DIR,
) -> dict[tuple[str, date], dict[str, float | None]]:
    """Fetch archive weather + marine wave height for every chokepoint coordinate.

    Returns ``{(portid, weather_obs_date): {metric: value}}``. Callers MUST look
    up ``obs_date - timedelta(days=1)`` to enforce strict causality ``t - 1``.
    """
    weather_map: dict[tuple[str, date], dict[str, float | None]] = {}
    for portid in sorted(metadata):
        info = metadata[portid]
        lat = info.get("lat")
        lon = info.get("lon")
        if lat is None or lon is None:
            logger.warning("Skipping weather for %s: missing lat/lon", portid)
            continue

        slug = _safe_slug(portid)
        tag = f"{start_date.isoformat()}_{end_date.isoformat()}"

        archive_payload = fetch_open_meteo_cached(
            client,
            url=OPEN_METEO_ARCHIVE_URL,
            params={
                "latitude": round(float(lat), 4),
                "longitude": round(float(lon), 4),
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "daily": "wind_speed_10m_max,wind_gusts_10m_max,surface_pressure_min",
                "timezone": "UTC",
            },
            cache_path=cache_dir / f"{slug}_archive_{tag}.json",
        )
        if archive_payload:
            daily = archive_payload.get("daily") or {}
            times = daily.get("time") or []
            ws = daily.get("wind_speed_10m_max") or []
            wg = daily.get("wind_gusts_10m_max") or []
            sp = daily.get("surface_pressure_min") or []
            for idx, dstr in enumerate(times):
                d = _parse_arcgis_date(dstr)
                if d is None:
                    continue
                entry = weather_map.setdefault((portid, d), {})
                entry["wind_speed_10m_max"] = _to_float(ws[idx]) if idx < len(ws) else None
                entry["wind_gusts_10m_max"] = _to_float(wg[idx]) if idx < len(wg) else None
                entry["surface_pressure_min"] = _to_float(sp[idx]) if idx < len(sp) else None

        marine_payload = fetch_open_meteo_cached(
            client,
            url=OPEN_METEO_MARINE_URL,
            params={
                "latitude": round(float(lat), 4),
                "longitude": round(float(lon), 4),
                "start_date": start_date.isoformat(),
                "end_date": end_date.isoformat(),
                "daily": "wave_height_max",
                "timezone": "UTC",
            },
            cache_path=cache_dir / f"{slug}_marine_{tag}.json",
        )
        if marine_payload:
            daily = marine_payload.get("daily") or {}
            times = daily.get("time") or []
            wh = daily.get("wave_height_max") or []
            for idx, dstr in enumerate(times):
                d = _parse_arcgis_date(dstr)
                if d is None:
                    continue
                entry = weather_map.setdefault((portid, d), {})
                entry["wave_height_max"] = _to_float(wh[idx]) if idx < len(wh) else None

    logger.info("Weather map populated with %d (portid, date) entries", len(weather_map))
    return weather_map


def build_chokepoint_rows(
    pages: list[tuple[list[dict[str, Any]], str]],
    metadata: dict[str, dict[str, Any]],
    weather_map: dict[tuple[str, date], dict[str, float | None]],
) -> list[dict[str, Any]]:
    """Transform raw paginated chokepoint records into causally aligned rows."""
    dedup: dict[tuple[str, date], dict[str, Any]] = {}
    for attrs_list, sha in pages:
        for attrs in attrs_list:
            pid = _to_str(attrs.get("portid"))
            obs_d = _parse_arcgis_date(
                attrs.get("date"),
                attrs.get("year"),
                attrs.get("month"),
                attrs.get("day"),
            )
            if pid is None or obs_d is None:
                continue
            if obs_d < DATA_START_DATE or obs_d > DATA_END_DATE:
                continue

            meta = metadata.get(pid, {})
            # Strictly causal t - 1 weather observation: weather_date < obs_date
            weather_d = obs_d - timedelta(days=1)
            wx = weather_map.get((pid, weather_d))
            has_wx = wx is not None and any(v is not None for v in wx.values())
            if has_wx and weather_d >= obs_d:
                raise AssertionError(
                    f"Non-causal weather leak for {pid}: weather={weather_d} >= obs={obs_d}"
                )

            row: dict[str, Any] = {
                "obs_date": obs_d,
                "portid": pid,
                "portname": _to_str(attrs.get("portname")) or meta.get("portname") or pid,
                "country": meta.get("country"),
                "iso3": meta.get("iso3"),
                "lat": meta.get("lat"),
                "lon": meta.get("lon"),
                "n_total": _to_float(attrs.get("n_total")),
                "n_tanker": _to_float(attrs.get("n_tanker")),
                "n_container": _to_float(attrs.get("n_container")),
                "n_dry_bulk": _to_float(attrs.get("n_dry_bulk")),
                "n_general_cargo": _to_float(attrs.get("n_general_cargo")),
                "n_roro": _to_float(attrs.get("n_roro")),
                "n_cargo": _to_float(attrs.get("n_cargo")),
                "capacity": _to_float(attrs.get("capacity")),
                "capacity_tanker": _to_float(attrs.get("capacity_tanker")),
                "capacity_container": _to_float(attrs.get("capacity_container")),
                "capacity_dry_bulk": _to_float(attrs.get("capacity_dry_bulk")),
                "capacity_general_cargo": _to_float(attrs.get("capacity_general_cargo")),
                "capacity_roro": _to_float(attrs.get("capacity_roro")),
                "capacity_cargo": _to_float(attrs.get("capacity_cargo")),
                "published_t_k": portwatch_publication_t_k_utc(obs_d),
                "first_tradable_date": portwatch_first_tradable_date(obs_d),
                "weather_obs_date": weather_d if has_wx else None,
                "wind_speed_10m_max": wx.get("wind_speed_10m_max") if wx else None,
                "wind_gusts_10m_max": wx.get("wind_gusts_10m_max") if wx else None,
                "surface_pressure_min": wx.get("surface_pressure_min") if wx else None,
                "wave_height_max": wx.get("wave_height_max") if wx else None,
                "source_sha256": sha,
            }
            dedup[(pid, obs_d)] = row

    rows = sorted(dedup.values(), key=lambda r: (r["obs_date"], r["portid"]))
    return rows


def fetch_strategic_ports(
    client: httpx.Client,
    *,
    ports: tuple[str, ...] = STRATEGIC_PORTS,
    cache_dir: Path = PORTWATCH_CACHE_DIR,
    max_429_retries_per_port: int = 2,
    page_size: int = 1000,
    max_ports_on_quota_stop: int = 2,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Fetch daily traffic for strategic ports with graceful quota degradation.

    Queries port-by-port (``year >= 2019 AND portname = '...'``) so we never scan
    the 6M-row ``Daily_Ports_Data`` layer. Returns ``(rows, completed_ports)``.
    """
    dedup: dict[tuple[str, date], dict[str, Any]] = {}
    completed_ports: list[str] = []
    consecutive_quota_failures = 0

    for port_name in ports:
        slug = _safe_slug(port_name)
        sql_name = port_name.replace("'", "''")
        offset = 0
        port_rows = 0
        port_failed = False

        for page_idx in range(10):  # 2019-2026 is <= 3 pages per port (max 1000/page)
            cache_path = cache_dir / "ports" / f"{slug}_offset_{offset:05d}.json"
            params: dict[str, Any] = {
                "where": f"year >= 2019 AND portname = '{sql_name}'",
                "outFields": (
                    "date,year,month,day,portid,portname,country,ISO3,"
                    "portcalls_container,portcalls_dry_bulk,portcalls_general_cargo,"
                    "portcalls_roro,portcalls_tanker,portcalls_cargo,portcalls,"
                    "import_container,import_dry_bulk,import_tanker,import,"
                    "export_container,export_dry_bulk,export_tanker,export,ObjectId"
                ),
                "orderByFields": "ObjectId ASC",
                "resultOffset": offset,
                "resultRecordCount": page_size,
                "returnGeometry": "false",
                "f": "json",
            }
            try:
                payload, sha = fetch_arcgis_cached(
                    client,
                    layer="Daily_Ports_Data",
                    params=params,
                    cache_path=cache_path,
                    max_429_retries=max_429_retries_per_port,
                    sleep_429_seconds=65.0,
                )
            except ArcGISQuotaExhaustedError as exc:
                logger.warning(
                    "ArcGIS quota throttled on port %s page %d: %s", port_name, page_idx, exc
                )
                port_failed = True
                break
            except Exception as exc:
                logger.warning("Port %s page %d failed: %s", port_name, page_idx, exc)
                port_failed = True
                break

            feats = payload.get("features") or []
            if not feats:
                break

            for feat in feats:
                attrs = feat.get("attributes") or {}
                pid = _to_str(attrs.get("portid"))
                obs_d = _parse_arcgis_date(
                    attrs.get("date"),
                    attrs.get("year"),
                    attrs.get("month"),
                    attrs.get("day"),
                )
                if pid is None or obs_d is None:
                    continue
                if obs_d < DATA_START_DATE or obs_d > DATA_END_DATE:
                    continue
                dedup[(pid, obs_d)] = {
                    "obs_date": obs_d,
                    "portid": pid,
                    "portname": _to_str(attrs.get("portname")) or port_name,
                    "country": _to_str(attrs.get("country")),
                    "iso3": _to_str(attrs.get("ISO3")),
                    "portcalls": _to_float(attrs.get("portcalls")),
                    "portcalls_container": _to_float(attrs.get("portcalls_container")),
                    "portcalls_dry_bulk": _to_float(attrs.get("portcalls_dry_bulk")),
                    "portcalls_general_cargo": _to_float(attrs.get("portcalls_general_cargo")),
                    "portcalls_roro": _to_float(attrs.get("portcalls_roro")),
                    "portcalls_tanker": _to_float(attrs.get("portcalls_tanker")),
                    "portcalls_cargo": _to_float(attrs.get("portcalls_cargo")),
                    "import_total": _to_float(attrs.get("import")),
                    "import_container": _to_float(attrs.get("import_container")),
                    "import_dry_bulk": _to_float(attrs.get("import_dry_bulk")),
                    "import_tanker": _to_float(attrs.get("import_tanker")),
                    "export_total": _to_float(attrs.get("export")),
                    "export_container": _to_float(attrs.get("export_container")),
                    "export_dry_bulk": _to_float(attrs.get("export_dry_bulk")),
                    "export_tanker": _to_float(attrs.get("export_tanker")),
                    "published_t_k": portwatch_publication_t_k_utc(obs_d),
                    "first_tradable_date": portwatch_first_tradable_date(obs_d),
                    "source_sha256": sha,
                }
                port_rows += 1

            if len(feats) < page_size and not payload.get("exceededTransferLimit"):
                break
            offset += len(feats)

        if port_failed:
            consecutive_quota_failures += 1
            if consecutive_quota_failures >= max_ports_on_quota_stop:
                logger.warning(
                    "Stopping strategic port fetch early after %d consecutive quota failures "
                    "(fetched %d ports so far)",
                    consecutive_quota_failures,
                    len(completed_ports),
                )
                break
        else:
            consecutive_quota_failures = 0
            if port_rows > 0:
                completed_ports.append(port_name)
                logger.info("Fetched strategic port %s: %d rows", port_name, port_rows)
            else:
                logger.info("Strategic port %s returned 0 rows (exact portname check)", port_name)

    rows = sorted(dedup.values(), key=lambda r: (r["obs_date"], r["portid"]))
    return rows, completed_ports


def _match_portid(
    name: str,
    kind: str,
    chokepoint_meta: dict[str, dict[str, Any]],
    port_id_by_name: dict[str, str],
) -> str | None:
    target = name.lower()
    if kind == "chokepoint":
        for pid, info in chokepoint_meta.items():
            pname = str(info.get("portname") or "").lower()
            if pname == target or target in pname or pname in target:
                return pid
        return None
    for pname, pid in port_id_by_name.items():
        if pname.lower() == target or target in pname.lower():
            return pid
    return None


def build_spillover_graph(
    chokepoint_meta: dict[str, dict[str, Any]],
    port_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Construct the directed maritime voyage-time lag spillover graph."""
    port_id_by_name: dict[str, str] = {}
    for row in port_rows:
        pname = row.get("portname")
        pid = row.get("portid")
        if isinstance(pname, str) and isinstance(pid, str):
            port_id_by_name.setdefault(pname, pid)

    # (source, source_kind, target, target_kind, lag_min, lag_max, role, vessels, rationale)
    edge_specs: list[tuple[str, str, str, str, int, int, str, list[str], str]] = [
        # Red Sea <-> Suez <-> Mediterranean <-> NW Europe corridor
        (
            "Bab el-Mandeb Strait",
            "chokepoint",
            "Suez Canal",
            "chokepoint",
            4,
            7,
            "red_sea_northbound",
            ["container", "tanker", "dry_bulk"],
            "Typical 14-18 kt transit from Bab el-Mandeb to Suez (~1,350 nm).",
        ),
        (
            "Suez Canal",
            "chokepoint",
            "Bab el-Mandeb Strait",
            "chokepoint",
            4,
            7,
            "red_sea_southbound",
            ["container", "tanker", "dry_bulk"],
            "Southbound Red Sea transit from Suez to Bab el-Mandeb.",
        ),
        (
            "Suez Canal",
            "chokepoint",
            "Port Said",
            "port",
            1,
            2,
            "suez_med_exit",
            ["container", "tanker", "dry_bulk"],
            "Immediate northern Suez Canal gateway port.",
        ),
        (
            "Suez Canal",
            "chokepoint",
            "Strait of Gibraltar",
            "chokepoint",
            6,
            9,
            "med_westbound",
            ["container", "tanker", "dry_bulk"],
            "East-to-west Mediterranean transit (~1,920 nm).",
        ),
        (
            "Strait of Gibraltar",
            "chokepoint",
            "Suez Canal",
            "chokepoint",
            6,
            9,
            "med_eastbound",
            ["container", "tanker", "dry_bulk"],
            "West-to-east Mediterranean transit toward Suez.",
        ),
        (
            "Suez Canal",
            "chokepoint",
            "Rotterdam",
            "port",
            10,
            14,
            "asia_europe_westbound",
            ["container", "tanker"],
            "Suez-to-NW-Europe mainline sailing (~3,300 nm).",
        ),
        (
            "Suez Canal",
            "chokepoint",
            "Algeciras",
            "port",
            6,
            9,
            "med_transshipment",
            ["container"],
            "Western Med transshipment hub downstream of Suez.",
        ),
        (
            "Suez Canal",
            "chokepoint",
            "Valencia",
            "port",
            5,
            8,
            "med_container_westbound",
            ["container"],
            "Iberian Med container discharge after Suez transit.",
        ),
        (
            "Strait of Gibraltar",
            "chokepoint",
            "Rotterdam",
            "port",
            4,
            6,
            "atlantic_europe_northbound",
            ["container", "tanker", "dry_bulk"],
            "Gibraltar to Rhine-Scheldt port range (~1,350 nm).",
        ),
        (
            "Strait of Gibraltar",
            "chokepoint",
            "Antwerp",
            "port",
            4,
            6,
            "atlantic_europe_northbound",
            ["container", "tanker"],
            "Gibraltar to Antwerp petrochemical/container hub.",
        ),
        (
            "Strait of Gibraltar",
            "chokepoint",
            "Hamburg",
            "port",
            5,
            7,
            "north_sea_container",
            ["container"],
            "Gibraltar to Elbe gateway (~1,650 nm).",
        ),
        # Cape of Good Hope diversion spillover
        (
            "Bab el-Mandeb Strait",
            "chokepoint",
            "Cape of Good Hope",
            "chokepoint",
            10,
            14,
            "red_sea_diversion",
            ["container", "tanker", "dry_bulk"],
            "Rerouting lag when vessels divert from Red Sea around southern Africa.",
        ),
        (
            "Cape of Good Hope",
            "chokepoint",
            "Strait of Gibraltar",
            "chokepoint",
            14,
            18,
            "cape_europe_northbound",
            ["container", "tanker"],
            "Extended Atlantic passage following Cape diversion.",
        ),
        (
            "Cape of Good Hope",
            "chokepoint",
            "Rotterdam",
            "port",
            17,
            22,
            "cape_europe_northbound",
            ["container", "tanker"],
            "Full Cape-to-NW-Europe arrival delay relative to Suez routing.",
        ),
        (
            "Cape of Good Hope",
            "chokepoint",
            "Malacca Strait",
            "chokepoint",
            14,
            19,
            "cape_asia_eastbound",
            ["container", "tanker", "dry_bulk"],
            "Indian Ocean eastbound sailing from Cape to Malacca.",
        ),
        # Persian Gulf / Hormuz energy artery
        (
            "Strait of Hormuz",
            "chokepoint",
            "Fujairah",
            "port",
            1,
            2,
            "gulf_bunker_bypass",
            ["tanker"],
            "Adjacent Gulf of Oman crude storage & bunkering terminal.",
        ),
        (
            "Strait of Hormuz",
            "chokepoint",
            "Ras Tanura",
            "port",
            1,
            2,
            "gulf_crude_loading",
            ["tanker"],
            "Primary Saudi crude export terminal inside the Gulf.",
        ),
        (
            "Strait of Hormuz",
            "chokepoint",
            "Jebel Ali",
            "port",
            1,
            2,
            "gulf_container_hub",
            ["container", "general_cargo"],
            "Premier Middle East container hub inside Hormuz.",
        ),
        (
            "Strait of Hormuz",
            "chokepoint",
            "Malacca Strait",
            "chokepoint",
            10,
            14,
            "gulf_asia_crude",
            ["tanker", "lng"],
            "VLCC voyage across Arabian Sea and Bay of Bengal (~3,400 nm).",
        ),
        (
            "Strait of Hormuz",
            "chokepoint",
            "Singapore",
            "port",
            10,
            14,
            "gulf_singapore_crude",
            ["tanker"],
            "Crude/refined products feed to Jurong refining hub.",
        ),
        (
            "Strait of Hormuz",
            "chokepoint",
            "Bab el-Mandeb Strait",
            "chokepoint",
            4,
            6,
            "gulf_red_sea_westbound",
            ["tanker", "container"],
            "Westbound Arabian Sea corridor toward Red Sea/Europe.",
        ),
        (
            "Malacca Strait",
            "chokepoint",
            "Strait of Hormuz",
            "chokepoint",
            10,
            14,
            "ballast_return_cycle",
            ["tanker"],
            "East Asia ballast tanker return cycle to Persian Gulf.",
        ),
        # Malacca <-> East Asia semi/container/energy corridor
        (
            "Malacca Strait",
            "chokepoint",
            "Singapore",
            "port",
            1,
            2,
            "malacca_hub",
            ["container", "tanker", "dry_bulk"],
            "Direct choke-to-hub anchorage flow at Singapore Strait.",
        ),
        (
            "Malacca Strait",
            "chokepoint",
            "Tanjung Pelepas",
            "port",
            1,
            2,
            "malacca_transshipment",
            ["container"],
            "Johor side transshipment complement to Singapore.",
        ),
        (
            "Malacca Strait",
            "chokepoint",
            "Hong Kong",
            "port",
            4,
            6,
            "south_china_sea_northbound",
            ["container", "tanker"],
            "South China Sea trunk route (~1,450 nm).",
        ),
        (
            "Malacca Strait",
            "chokepoint",
            "Kaohsiung",
            "port",
            4,
            7,
            "east_asia_semi_supply",
            ["container", "tanker"],
            "Taiwan Strait semiconductor/energy supply lag (~1,600 nm).",
        ),
        (
            "Malacca Strait",
            "chokepoint",
            "Shanghai",
            "port",
            6,
            9,
            "east_asia_container",
            ["container", "dry_bulk", "tanker"],
            "Malacca to Yangtze Delta (~2,200 nm).",
        ),
        (
            "Malacca Strait",
            "chokepoint",
            "Ningbo",
            "port",
            6,
            9,
            "east_asia_bulk_container",
            ["container", "dry_bulk", "tanker"],
            "Malacca to Ningbo-Zhoushan (~2,150 nm).",
        ),
        (
            "Malacca Strait",
            "chokepoint",
            "Qingdao",
            "port",
            7,
            10,
            "bohai_crude_iron_ore",
            ["tanker", "dry_bulk", "container"],
            "Yellow Sea crude & dry bulk discharge.",
        ),
        (
            "Malacca Strait",
            "chokepoint",
            "Busan",
            "port",
            6,
            9,
            "northeast_asia_hub",
            ["container", "tanker"],
            "Malacca to Korean peninsula hub (~2,500 nm).",
        ),
        (
            "Malacca Strait",
            "chokepoint",
            "Yokohama",
            "port",
            7,
            10,
            "japan_energy_container",
            ["container", "tanker"],
            "Malacca to Tokyo Bay energy/manufacturing gateway.",
        ),
        (
            "Taiwan Strait",
            "chokepoint",
            "Kaohsiung",
            "port",
            1,
            2,
            "taiwan_strait_direct",
            ["container", "tanker"],
            "Direct passage serving Taiwan's largest container port.",
        ),
        (
            "Taiwan Strait",
            "chokepoint",
            "Shanghai",
            "port",
            2,
            4,
            "east_china_sea_northbound",
            ["container", "general_cargo"],
            "Northbound coastal feeder & mainline transit.",
        ),
        (
            "Taiwan Strait",
            "chokepoint",
            "Ningbo",
            "port",
            2,
            3,
            "east_china_sea_northbound",
            ["container", "dry_bulk"],
            "Short East China Sea leg to Ningbo-Zhoushan.",
        ),
        (
            "Taiwan Strait",
            "chokepoint",
            "Busan",
            "port",
            3,
            5,
            "korea_strait_connector",
            ["container"],
            "Taiwan Strait to Busan transshipment leg.",
        ),
        (
            "Korea Strait",
            "chokepoint",
            "Busan",
            "port",
            1,
            2,
            "korea_strait_direct",
            ["container", "tanker"],
            "Immediate maritime corridor into Busan.",
        ),
        (
            "Korea Strait",
            "chokepoint",
            "Yokohama",
            "port",
            2,
            4,
            "east_asia_industrial",
            ["container", "roro"],
            "Korea-Japan automotive/industrial loop.",
        ),
        # Panama Canal <-> Americas corridor
        (
            "Panama Canal",
            "chokepoint",
            "Houston",
            "port",
            5,
            8,
            "gulf_coast_energy_chem",
            ["tanker", "container", "dry_bulk"],
            "Caribbean/Gulf transit to Houston Ship Channel (~1,550 nm).",
        ),
        (
            "Houston",
            "port",
            "Panama Canal",
            "chokepoint",
            5,
            8,
            "us_gulf_exports_pacific",
            ["tanker", "dry_bulk"],
            "US Gulf LNG/LPG/grain exports destined for Pacific.",
        ),
        (
            "Panama Canal",
            "chokepoint",
            "Los Angeles",
            "port",
            7,
            10,
            "pacific_americas_northbound",
            ["container", "roro"],
            "Pacific coast sailing from Balboa to San Pedro Bay (~2,900 nm).",
        ),
        (
            "Panama Canal",
            "chokepoint",
            "Long Beach",
            "port",
            7,
            10,
            "pacific_americas_northbound",
            ["container"],
            "Twin San Pedro Bay container gateway lag.",
        ),
        (
            "Panama Canal",
            "chokepoint",
            "Santos",
            "port",
            12,
            16,
            "americas_southbound",
            ["dry_bulk", "container"],
            "Atlantic South America ag-bulk/container link.",
        ),
        # Black Sea / Bosporus corridor
        (
            "Bosporus Strait",
            "chokepoint",
            "Suez Canal",
            "chokepoint",
            3,
            5,
            "black_sea_suez_grain_oil",
            ["dry_bulk", "tanker"],
            "Aegean/Eastern Med transit from Istanbul to Suez (~800 nm).",
        ),
        (
            "Bosporus Strait",
            "chokepoint",
            "Port Said",
            "port",
            3,
            5,
            "black_sea_med_grain",
            ["dry_bulk", "tanker"],
            "Black Sea grain/crude arrivals into Egypt/Eastern Med.",
        ),
        (
            "Bosporus Strait",
            "chokepoint",
            "Strait of Gibraltar",
            "chokepoint",
            6,
            9,
            "black_sea_atlantic",
            ["tanker", "dry_bulk"],
            "Full Mediterranean westbound leg from Bosporus.",
        ),
        (
            "Bosporus Strait",
            "chokepoint",
            "Rotterdam",
            "port",
            10,
            14,
            "black_sea_europe_products",
            ["tanker", "dry_bulk"],
            "Black Sea refined products & grain to NW Europe.",
        ),
        # NW Europe / English Channel loop
        (
            "Dover Strait",
            "chokepoint",
            "Rotterdam",
            "port",
            1,
            2,
            "english_channel_entry",
            ["container", "tanker", "roro"],
            "Immediate North Sea approach to Rotterdam.",
        ),
        (
            "Dover Strait",
            "chokepoint",
            "Antwerp",
            "port",
            1,
            2,
            "english_channel_entry",
            ["container", "tanker"],
            "Immediate Scheldt approach to Antwerp.",
        ),
        (
            "Dover Strait",
            "chokepoint",
            "Hamburg",
            "port",
            2,
            3,
            "north_sea_eastbound",
            ["container"],
            "Channel transit east to Elbe.",
        ),
        # Global trans-Pacific & shipping cycle lags
        (
            "Shanghai",
            "port",
            "Los Angeles",
            "port",
            12,
            18,
            "transpacific_eastbound",
            ["container"],
            "Mainline Asia-USWC container cycle (~5,700 nm).",
        ),
        (
            "Busan",
            "port",
            "Long Beach",
            "port",
            11,
            16,
            "transpacific_eastbound",
            ["container"],
            "Northeast Asia express container sailing to USWC.",
        ),
        (
            "Shanghai",
            "port",
            "Panama Canal",
            "chokepoint",
            21,
            27,
            "transpacific_all_water",
            ["container"],
            "All-water Asia-USEC transit reaching Panama Canal.",
        ),
        (
            "Tianjin",
            "port",
            "Shanghai",
            "port",
            2,
            4,
            "china_coastal_cycle",
            ["container", "dry_bulk"],
            "Bohai Bay to Yangtze feeder & industrial flow.",
        ),
        (
            "Santos",
            "port",
            "Malacca Strait",
            "chokepoint",
            28,
            35,
            "global_ag_bulk_cycle",
            ["dry_bulk"],
            "South Atlantic soybean/iron-ore voyage to East Asia via Cape.",
        ),
    ]

    edges: list[dict[str, Any]] = []
    for src, src_kind, dst, dst_kind, lmin, lmax, role, vessels, rationale in edge_specs:
        edges.append(
            {
                "source": src,
                "source_kind": src_kind,
                "source_portid": _match_portid(src, src_kind, chokepoint_meta, port_id_by_name),
                "target": dst,
                "target_kind": dst_kind,
                "target_portid": _match_portid(dst, dst_kind, chokepoint_meta, port_id_by_name),
                "lag_days_min": lmin,
                "lag_days_max": lmax,
                "lag_days_mid": round((lmin + lmax) / 2.0, 1),
                "corridor_role": role,
                "vessel_classes": vessels,
                "rationale": rationale,
            }
        )

    return {
        "schema_version": "v5_ultra.portwatch_spillover.v1",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "n_edges": len(edges),
        "n_chokepoint_nodes": len(chokepoint_meta),
        "n_resolved_ports": len(port_id_by_name),
        "edges": edges,
    }


def insert_latest_pg_vintages(
    chokepoint_rows: list[dict[str, Any]],
    port_rows: list[dict[str, Any]],
    *,
    dsn: str = DEFAULT_PG_DSN,
    since_date: date = date(2026, 12, 1),
) -> int:
    """Idempotently persist latest PortWatch rows into ``v5_portwatch_vintages``."""
    try:
        import psycopg
    except ImportError:
        logger.warning("psycopg unavailable; skipping PostgreSQL vintage insert")
        return 0

    batch: list[tuple[Any, ...]] = []
    for row in chokepoint_rows:
        obs_d = row["obs_date"]
        if obs_d < since_date:
            continue
        payload = {
            "n_general_cargo": row.get("n_general_cargo"),
            "n_roro": row.get("n_roro"),
            "n_cargo": row.get("n_cargo"),
            "first_tradable_date": row["first_tradable_date"].isoformat(),
            "weather_obs_date": (
                row["weather_obs_date"].isoformat() if row.get("weather_obs_date") else None
            ),
            "wind_speed_10m_max": row.get("wind_speed_10m_max"),
            "wind_gusts_10m_max": row.get("wind_gusts_10m_max"),
            "surface_pressure_min": row.get("surface_pressure_min"),
            "wave_height_max": row.get("wave_height_max"),
        }
        batch.append(
            (
                "chokepoint",
                row["portid"],
                row["portname"],
                obs_d,
                row["published_t_k"],
                row.get("n_total"),
                row.get("n_tanker"),
                row.get("n_container"),
                row.get("n_dry_bulk"),
                row.get("capacity"),
                json.dumps(payload),
                row["source_sha256"],
            )
        )

    for row in port_rows:
        obs_d = row["obs_date"]
        if obs_d < since_date:
            continue
        payload = {
            "import_total": row.get("import_total"),
            "export_total": row.get("export_total"),
            "first_tradable_date": row["first_tradable_date"].isoformat(),
        }
        batch.append(
            (
                "port",
                row["portid"],
                row["portname"],
                obs_d,
                row["published_t_k"],
                row.get("portcalls"),
                row.get("portcalls_tanker"),
                row.get("portcalls_container"),
                row.get("portcalls_dry_bulk"),
                None,
                json.dumps(payload),
                row["source_sha256"],
            )
        )

    if not batch:
        logger.info("No PortWatch rows >= %s to insert into PostgreSQL", since_date)
        return 0

    inserted = 0
    try:
        with psycopg.connect(dsn, connect_timeout=5) as conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """
                    INSERT INTO v5_portwatch_vintages (
                        entity_kind, entity_id, entity_name, obs_date, published_t_k,
                        n_total, n_tanker, n_container, n_dry_bulk, capacity_total,
                        payload_json, source_sha256
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s,
                        %s::jsonb, %s
                    )
                    ON CONFLICT (entity_kind, entity_id, obs_date, published_t_k, source_sha256)
                    DO NOTHING
                    """,
                    batch,
                )
                inserted = max(cur.rowcount, 0)
            conn.commit()
    except Exception as exc:
        logger.warning("Could not insert latest PortWatch vintages into PG: %s", exc)
        return 0

    logger.info("PG v5_portwatch_vintages batch=%d attempted, %d inserted", len(batch), inserted)
    return inserted


def write_parquet(rows: list[dict[str, Any]], schema: pa.Schema, path: Path) -> None:
    """Write rows atomically to Parquet with an explicit PyArrow schema."""
    path.parent.mkdir(parents=True, exist_ok=True)
    table = pa.Table.from_pylist(rows, schema=schema) if rows else schema.empty_table()
    tmp = path.with_suffix(path.suffix + ".tmp")
    pq.write_table(table, tmp, compression="zstd")
    tmp.replace(path)


def verify_outputs(
    chokepoint_rows: list[dict[str, Any]],
    port_rows: list[dict[str, Any]],
    disruption_rows: list[dict[str, Any]],
) -> dict[str, Any]:
    """Validate zero lookahead invariants and summarize lake coverage."""
    cp_ids = sorted({r["portid"] for r in chokepoint_rows})
    cp_dates = [r["obs_date"] for r in chokepoint_rows]
    wx_non_null = sum(1 for r in chokepoint_rows if r.get("wind_speed_10m_max") is not None)
    wave_non_null = sum(1 for r in chokepoint_rows if r.get("wave_height_max") is not None)

    for r in chokepoint_rows:
        obs_d: date = r["obs_date"]
        pub_dt: datetime = r["published_t_k"]
        trad_d: date = r["first_tradable_date"]
        wx_d: date | None = r.get("weather_obs_date")
        if pub_dt.date() <= obs_d:
            raise AssertionError(f"PortWatch pub lag violation: {pub_dt} <= {obs_d}")
        if trad_d <= pub_dt.date():
            raise AssertionError(f"PortWatch tradable lag violation: {trad_d} <= {pub_dt.date()}")
        if wx_d is not None and wx_d >= obs_d:
            raise AssertionError(f"Weather lookahead violation: {wx_d} >= {obs_d}")

    port_names = sorted({r["portname"] for r in port_rows})
    port_dates = [r["obs_date"] for r in port_rows]
    dis_from = [r["from_date"] for r in disruption_rows if r.get("from_date") is not None]

    return {
        "chokepoints_rows": len(chokepoint_rows),
        "chokepoints_entities": len(cp_ids),
        "chokepoints_min_date": min(cp_dates).isoformat() if cp_dates else None,
        "chokepoints_max_date": max(cp_dates).isoformat() if cp_dates else None,
        "chokepoints_weather_non_null": wx_non_null,
        "chokepoints_wave_non_null": wave_non_null,
        "ports_rows": len(port_rows),
        "ports_entities": len(port_names),
        "ports_completed_names": port_names,
        "ports_min_date": min(port_dates).isoformat() if port_dates else None,
        "ports_max_date": max(port_dates).isoformat() if port_dates else None,
        "disruptions_rows": len(disruption_rows),
        "disruptions_min_from_date": min(dis_from).isoformat() if dis_from else None,
        "disruptions_max_from_date": max(dis_from).isoformat() if dis_from else None,
    }


def run_build(
    *,
    skip_ports: bool = False,
    skip_weather: bool = False,
    skip_pg: bool = False,
    pg_dsn: str = DEFAULT_PG_DSN,
    pg_since: date = date(2026, 12, 1),
) -> dict[str, Any]:
    """Execute the full IMF PortWatch lake build end-to-end."""
    V5_DATA_DIR.mkdir(parents=True, exist_ok=True)
    PORTWATCH_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    WEATHER_CACHE_DIR.mkdir(parents=True, exist_ok=True)

    headers = {"User-Agent": "Neton-v5-Ultra-Research/1.0 (+open-source geospatial monitor)"}
    with httpx.Client(timeout=45.0, headers=headers, follow_redirects=True) as client:
        metadata = fetch_chokepoint_metadata(client)
        cp_pages = fetch_daily_chokepoints_pages(client)
        disruption_rows, _dis_sha = fetch_disruptions(client)

        weather_map: dict[tuple[str, date], dict[str, float | None]] = {}
        if not skip_weather:
            weather_map = fetch_chokepoint_weather_map(client, metadata)

        chokepoint_rows = build_chokepoint_rows(cp_pages, metadata, weather_map)
        write_parquet(chokepoint_rows, CHOKEPOINTS_SCHEMA, CHOKEPOINTS_PARQUET)
        write_parquet(disruption_rows, DISRUPTIONS_SCHEMA, DISRUPTIONS_PARQUET)

        port_rows: list[dict[str, Any]] = []
        completed_ports: list[str] = []
        if not skip_ports:
            port_rows, completed_ports = fetch_strategic_ports(client)
        write_parquet(port_rows, PORTS_SCHEMA, PORTS_PARQUET)

    spillover_graph = build_spillover_graph(metadata, port_rows)
    _atomic_write_bytes(
        SPILLOVER_EDGES_JSON,
        json.dumps(spillover_graph, indent=2).encode("utf-8"),
    )

    pg_inserted = 0
    if not skip_pg:
        pg_inserted = insert_latest_pg_vintages(
            chokepoint_rows,
            port_rows,
            dsn=pg_dsn,
            since_date=pg_since,
        )

    summary = verify_outputs(chokepoint_rows, port_rows, disruption_rows)
    summary["spillover_edges"] = spillover_graph["n_edges"]
    summary["ports_completed_count"] = len(completed_ports)
    summary["pg_vintages_inserted"] = pg_inserted
    summary["outputs"] = {
        "chokepoints": str(CHOKEPOINTS_PARQUET),
        "ports": str(PORTS_PARQUET),
        "disruptions": str(DISRUPTIONS_PARQUET),
        "spillover_edges": str(SPILLOVER_EDGES_JSON),
    }
    return summary


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build Neton v5 IMF PortWatch lake.")
    parser.add_argument("--skip-ports", action="store_true", help="Skip Daily_Ports_Data fetch.")
    parser.add_argument("--skip-weather", action="store_true", help="Skip Open-Meteo fetch.")
    parser.add_argument("--skip-pg", action="store_true", help="Skip PostgreSQL vintage insert.")
    parser.add_argument("--pg-dsn", default=DEFAULT_PG_DSN, help="PostgreSQL DSN.")
    parser.add_argument(
        "--pg-since",
        default="2026-12-01",
        help="Insert PG vintages with obs_date >= YYYY-MM-DD.",
    )
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, str(args.log_level).upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    summary = run_build(
        skip_ports=bool(args.skip_ports),
        skip_weather=bool(args.skip_weather),
        skip_pg=bool(args.skip_pg),
        pg_dsn=str(args.pg_dsn),
        pg_since=date.fromisoformat(str(args.pg_since)),
    )
    print(json.dumps(summary, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
