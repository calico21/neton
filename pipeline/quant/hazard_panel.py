"""Continuous daily theater-day hazard panel (2020-2026) for Neton v4.2.

Builds a strictly causal ``6 theaters x ~2,555 days`` panel anchored at
``t_cutoff_utc = YYYY-MM-DDT00:00:00Z``. EVERY feature enforces
``obs_date < t_cutoff_date`` (strictly completed ``t - 1`` data), while ALL
forward market targets start strictly at ``entry = first trading day >= date``
and exit at ``entry + 5`` trading days (zero overlap with features).

Open-Meteo daily summaries are cached and attached ONLY with ``_diag`` suffixes
for diagnostic auditing and are strictly EXCLUDED from model feature whitelists
per ``docs/PREREGISTRATION_V4_2.md`` Section 1.1.
"""

from __future__ import annotations

import bisect
import csv
import io
import json
import math
import zipfile
from collections.abc import Sequence
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from collectors.gdelt import GDELT_EXPECTED_COLS
from pipeline.quant.corpus.archive_fetcher import (
    ALFRED_CSV_URL,
    ALFRED_SERIES,
    BACKFILL_TAG,
    DEFAULT_CACHE_DIR,
    DEFAULT_REGISTRY_PATH,
    OPEN_METEO_ARCHIVE_URL,
    RIPESTAT_URL,
    USGS_QUERY_URL,
    load_events_registry,
    parse_utc,
)
from pipeline.signals.connectors._common import USER_AGENT

DEFAULT_HAZARD_CACHE_DIR = Path("data/corpus_2020_2026/hazard_cache")
DEFAULT_OUT_PARQUET = Path("data/corpus_2020_2026/hazard_panel_v4_2.parquet")
DEFAULT_OUT_SUMMARY = Path("data/corpus_2020_2026/hazard_panel_summary.json")
DEFAULT_PANEL_V4_PARQUET = Path("data/corpus_2020_2026/panel_v4.parquet")

GDELT_HTTPS_BASE = "https://data.gdeltproject.org/gdeltv2"
DEV_END_DATE = "2025-12-31"
HOLDOUT_START_DATE = "2026-01-01"

THEATERS_6: dict[str, dict[str, Any]] = {
    "middle_east_hormuz": {
        "primary_cc": "IR",
        "secondary_ccs": ("IL", "IQ", "SY", "LB", "OM"),
        "bbox": [34.0, 22.0, 63.5, 39.8],
        "center_lat": 30.9,
        "center_lon": 48.75,
        "proxy_symbols": ("BZ=F", "CL=F", "^OVX", "XLE", "ITA"),
        "primary_chokepoint": "strait_of_hormuz",
    },
    "red_sea_suez": {
        "primary_cc": "YE",
        "secondary_ccs": ("EG", "SA", "OM"),
        "bbox": [31.8, 11.5, 48.0, 31.6],
        "center_lat": 21.55,
        "center_lon": 39.9,
        "proxy_symbols": ("BDRY", "BZ=F", "TTF=F", "XLE"),
        "primary_chokepoint": "bab_el_mandeb_suez",
    },
    "eastern_europe_black_sea": {
        "primary_cc": "UA",
        "secondary_ccs": ("RU", "TR"),
        "bbox": [24.0, 41.0, 45.0, 69.0],
        "center_lat": 47.5,
        "center_lon": 34.5,
        "proxy_symbols": ("TTF=F", "NG=F", "BZ=F", "ITA", "BDRY"),
        "primary_chokepoint": "black_sea_kerch",
    },
    "taiwan_strait_east_asia": {
        "primary_cc": "TW",
        "secondary_ccs": ("CN",),
        "bbox": [114.0, 21.0, 124.5, 32.5],
        "center_lat": 24.5,
        "center_lon": 119.5,
        "proxy_symbols": ("TSM", "SMH", "NVDA", "ASML", "QQQ"),
        "primary_chokepoint": "taiwan_strait",
    },
    "latam_caribbean": {
        "primary_cc": "VE",
        "secondary_ccs": ("CU", "GY"),
        "bbox": [-85.5, 4.0, -57.0, 24.5],
        "center_lat": 12.0,
        "center_lon": -68.0,
        "proxy_symbols": ("BZ=F", "CL=F", "XLE", "JETS"),
        "primary_chokepoint": "caribbean_energy_corridor",
    },
    "baltic": {
        "primary_cc": "FI",
        "secondary_ccs": ("SE", "EE", "LT", "DK", "DE"),
        "bbox": [11.5, 54.0, 31.5, 66.0],
        "center_lat": 58.0,
        "center_lon": 20.5,
        "proxy_symbols": ("TTF=F", "NG=F", "BZ=F", "ITA"),
        "primary_chokepoint": "baltic_sea_cables",
    },
}

THEATER_ORDER: tuple[str, ...] = tuple(THEATERS_6.keys())


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


def _http_headers() -> dict[str, str]:
    return {"User-Agent": USER_AGENT}


def _read_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _write_json(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":"), default=str), encoding="utf-8")
    tmp.replace(path)


def _iter_dates(start_date: str, end_date: str) -> list[str]:
    d0 = date.fromisoformat(start_date)
    d1 = date.fromisoformat(end_date)
    out: list[str] = []
    cur = d0
    while cur <= d1:
        out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _opt_float(val: str) -> float | None:
    s = val.strip()
    if not s:
        return None
    try:
        out = float(s)
        return out if math.isfinite(out) else None
    except ValueError:
        return None


def _opt_int(val: str) -> int | None:
    s = val.strip()
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _safe_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        fv = float(val)
        return fv if math.isfinite(fv) else None
    except (TypeError, ValueError):
        return None


def _zscore_trailing(
    values: list[float | None],
    idx: int,
    window: int,
    min_obs: int = 10,
) -> float | None:
    """Strictly causal trailing z-score on ``values[max(0, idx-window+1):idx+1]``."""
    cur = values[idx]
    if cur is None or not math.isfinite(cur):
        return None
    start = max(0, idx - window + 1)
    hist = [v for v in values[start : idx + 1] if v is not None and math.isfinite(v)]
    if len(hist) < min_obs:
        return None
    arr = np.asarray(hist, dtype=np.float64)
    sd = float(arr.std(ddof=1))
    if sd < 1e-12:
        return None
    return float((cur - float(arr.mean())) / sd)


def _mean_std_history(
    values: list[float | None],
    start: int,
    end_excl: int,
) -> tuple[float, float] | None:
    hist = [
        v for v in values[max(0, start) : max(0, end_excl)] if v is not None and math.isfinite(v)
    ]
    if len(hist) < 20:
        return None
    arr = np.asarray(hist, dtype=np.float64)
    sd = float(arr.std(ddof=1))
    if sd < 1e-12:
        return None
    return float(arr.mean()), sd


# ---------------------------------------------------------------------------
# 1. Permanent Polite 7-Year Disk Cache Fetchers
# ---------------------------------------------------------------------------


def fetch_ripestat_daily_7y(
    cache_dir: Path = DEFAULT_HAZARD_CACHE_DIR,
    *,
    start_date: str = "2020-01-01",
    end_date: str = "2026-12-29",
    timeout_s: float = 45.0,
    force: bool = False,
) -> dict[str, dict[str, Any]]:
    """Fetch 7-year daily RIPEstat country-routing-stats (6 HTTP requests total)."""
    out_dir = cache_dir / "ripestat_daily"
    results: dict[str, dict[str, Any]] = {}
    with httpx.Client(timeout=timeout_s, headers=_http_headers(), follow_redirects=True) as client:
        for theater, meta in THEATERS_6.items():
            cc = str(meta["primary_cc"])
            out_path = out_dir / f"{theater}_{cc}.json"
            if not force:
                cached = _read_json(out_path)
                if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
                    results[theater] = cached
                    continue
            stats_rows: list[dict[str, Any]] = []
            err: str | None = None
            try:
                resp = client.get(
                    RIPESTAT_URL,
                    params={
                        "resource": cc,
                        "starttime": f"{start_date}T00:00:00",
                        "endtime": f"{end_date}T00:00:00",
                        "resolution": "1d",
                    },
                )
                if resp.status_code != 200:
                    err = f"http_{resp.status_code}"
                else:
                    raw_stats = resp.json().get("data", {}).get("stats") or []
                    for row in raw_stats:
                        if not isinstance(row, dict):
                            continue
                        sd = row.get("stats_date")
                        if not sd:
                            continue
                        sd_date = str(sd)[:10]
                        stats_rows.append(
                            {
                                "date": sd_date,
                                "v4_prefixes_ris": row.get("v4_prefixes_ris"),
                                "v6_prefixes_ris": row.get("v6_prefixes_ris"),
                                "asns_ris": row.get("asns_ris"),
                            }
                        )
            except Exception as exc:
                err = type(exc).__name__

            # Deduplicate by date preserving latest entry, sorted strictly ascending
            by_date: dict[str, dict[str, Any]] = {r["date"]: r for r in stats_rows}
            sorted_rows = [by_date[k] for k in sorted(by_date)]
            payload: dict[str, Any] = {
                "source": "ripestat_country_routing_stats_1d",
                "theater": theater,
                "country_code": cc,
                "backfill_mode": BACKFILL_TAG,
                "fetched_at": _now_iso(),
                "status": "OBSERVED" if sorted_rows else "MISSING_HISTORICAL",
                "error": err,
                "days": len(sorted_rows),
                "stats": sorted_rows,
            }
            _write_json(out_path, payload)
            results[theater] = payload
    return results


def fetch_open_meteo_daily_7y(
    cache_dir: Path = DEFAULT_HAZARD_CACHE_DIR,
    *,
    start_date: str = "2020-01-01",
    end_date: str = "2026-12-27",
    timeout_s: float = 45.0,
    force: bool = False,
) -> dict[str, dict[str, Any]]:
    """Fetch 7-year daily Open-Meteo Archive for DIAGNOSTICS ONLY (6 HTTP requests)."""
    out_dir = cache_dir / "open_meteo_diag"
    results: dict[str, dict[str, Any]] = {}
    with httpx.Client(timeout=timeout_s, headers=_http_headers(), follow_redirects=True) as client:
        for theater, meta in THEATERS_6.items():
            out_path = out_dir / f"{theater}.json"
            if not force:
                cached = _read_json(out_path)
                if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
                    results[theater] = cached
                    continue
            lat = float(meta["center_lat"])
            lon = float(meta["center_lon"])
            rows: list[dict[str, Any]] = []
            err: str | None = None
            try:
                resp = client.get(
                    OPEN_METEO_ARCHIVE_URL,
                    params={
                        "latitude": round(lat, 3),
                        "longitude": round(lon, 3),
                        "start_date": start_date,
                        "end_date": end_date,
                        "daily": "wind_speed_10m_max,precipitation_sum",
                        "timezone": "UTC",
                    },
                )
                if resp.status_code != 200:
                    err = f"http_{resp.status_code}"
                else:
                    daily = resp.json().get("daily") or {}
                    times = daily.get("time") or []
                    winds = daily.get("wind_speed_10m_max") or []
                    precips = daily.get("precipitation_sum") or []
                    for i, d_str in enumerate(times):
                        rows.append(
                            {
                                "date": str(d_str)[:10],
                                "wind_speed_10m_max": (
                                    _safe_float(winds[i]) if i < len(winds) else None
                                ),
                                "precipitation_sum": (
                                    _safe_float(precips[i]) if i < len(precips) else None
                                ),
                            }
                        )
            except Exception as exc:
                err = type(exc).__name__

            payload: dict[str, Any] = {
                "source": "open_meteo_archive_daily_diagnostics_only",
                "theater": theater,
                "latitude": lat,
                "longitude": lon,
                "diagnostics_only": True,
                "backfill_mode": BACKFILL_TAG,
                "fetched_at": _now_iso(),
                "status": "OBSERVED" if rows else "MISSING_HISTORICAL",
                "error": err,
                "days": len(rows),
                "rows": rows,
            }
            _write_json(out_path, payload)
            results[theater] = payload
    return results


def fetch_usgs_seismic_7y(
    cache_dir: Path = DEFAULT_HAZARD_CACHE_DIR,
    *,
    start_year: int = 2020,
    end_year: int = 2026,
    min_mag: float = 3.5,
    timeout_s: float = 30.0,
    force: bool = False,
) -> dict[str, dict[str, Any]]:
    """Fetch 7-year USGS FDSN seismic (M>=3.5) per theater in yearly chunks."""
    out_dir = cache_dir / "usgs_daily"
    results: dict[str, dict[str, Any]] = {}
    with httpx.Client(timeout=timeout_s, headers=_http_headers(), follow_redirects=True) as client:
        for theater, meta in THEATERS_6.items():
            out_path = out_dir / f"{theater}.json"
            if not force:
                cached = _read_json(out_path)
                if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
                    results[theater] = cached
                    continue
            bbox = meta["bbox"]
            all_events: list[dict[str, Any]] = []
            errors: list[str] = []
            ok_chunks = 0
            for year in range(start_year, end_year + 1):
                st = f"{year}-01-01T00:00:00"
                en = f"{year}-12-31T23:59:59" if year < 2026 else "2026-12-29T23:59:59"
                try:
                    resp = client.get(
                        USGS_QUERY_URL,
                        params={
                            "format": "geojson",
                            "starttime": st,
                            "endtime": en,
                            "minlongitude": float(bbox[0]),
                            "minlatitude": float(bbox[1]),
                            "maxlongitude": float(bbox[2]),
                            "maxlatitude": float(bbox[3]),
                            "minmagnitude": min_mag,
                            "limit": 5000,
                        },
                    )
                    if resp.status_code != 200:
                        errors.append(f"{year}:http_{resp.status_code}")
                        continue
                    ok_chunks += 1
                    feats = resp.json().get("features") or []
                    for ft in feats:
                        if not isinstance(ft, dict):
                            continue
                        props = ft.get("properties") or {}
                        geom = ft.get("geometry") or {}
                        coords = geom.get("coordinates") or [None, None, None]
                        t_ms = props.get("time")
                        if t_ms is None:
                            continue
                        ev_dt = datetime.fromtimestamp(float(t_ms) / 1000.0, tz=UTC)
                        all_events.append(
                            {
                                "id": f"usgs:{ft.get('id')}",
                                "date": ev_dt.strftime("%Y-%m-%d"),
                                "event_time": ev_dt.isoformat(),
                                "mag": _safe_float(props.get("mag")),
                                "depth_km": _safe_float(coords[2]) if len(coords) > 2 else None,
                                "event_type": str(props.get("type") or "earthquake"),
                            }
                        )
                except Exception as exc:
                    errors.append(f"{year}:{type(exc).__name__}")

            # Deduplicate by event id and sort chronologically
            by_id = {ev["id"]: ev for ev in all_events}
            kept = sorted(by_id.values(), key=lambda r: str(r["event_time"]))
            payload: dict[str, Any] = {
                "source": "usgs_fdsn_geojson_yearly",
                "theater": theater,
                "min_mag": min_mag,
                "backfill_mode": BACKFILL_TAG,
                "fetched_at": _now_iso(),
                "status": "OBSERVED" if ok_chunks > 0 else "MISSING_HISTORICAL",
                "chunks_ok": ok_chunks,
                "chunks_total": end_year - start_year + 1,
                "errors": errors,
                "event_count": len(kept),
                "events": kept,
            }
            _write_json(out_path, payload)
            results[theater] = payload
    return results


def _quarterly_vintage_dates(start_year: int = 2020, end_date: str = "2026-12-29") -> list[str]:
    vintages: list[str] = []
    end_d = date.fromisoformat(end_date)
    for yr in range(start_year, end_d.year + 1):
        for mo in (1, 4, 7, 10):
            d = date(yr, mo, 1)
            if d <= end_d:
                vintages.append(d.isoformat())
    if end_date >= "2026-12-28" and "2026-12-28" not in vintages:
        vintages.append("2026-12-28")
    return sorted(set(vintages))


def fetch_alfred_quarterly_7y(
    cache_dir: Path = DEFAULT_HAZARD_CACHE_DIR,
    *,
    series_ids: tuple[str, ...] = ALFRED_SERIES,
    start_year: int = 2020,
    end_date: str = "2026-12-29",
    min_obs_date: str = "2019-09-01",
    timeout_s: float = 30.0,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch ALFRED quarterly vintages (2020-2026) with full lookback from 2019-09-01."""
    out_dir = cache_dir / "alfred_quarterly"
    vintages = _quarterly_vintage_dates(start_year=start_year, end_date=end_date)
    fetched = 0
    reused = 0
    failed = 0
    with httpx.Client(timeout=timeout_s, headers=_http_headers(), follow_redirects=True) as client:
        for sid in series_ids:
            for v_date in vintages:
                out_path = out_dir / f"{sid}_{v_date}.json"
                if not force:
                    cached = _read_json(out_path)
                    if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
                        reused += 1
                        continue
                obs: list[list[Any]] = []
                err: str | None = None
                try:
                    resp = client.get(
                        ALFRED_CSV_URL,
                        params={"id": sid, "vintage_date": v_date},
                    )
                    if resp.status_code != 200:
                        err = f"http_{resp.status_code}"
                    else:
                        reader = csv.reader(io.StringIO(resp.text))
                        header = next(reader, None)
                        if not header or len(header) < 2:
                            err = "bad_csv_header"
                        else:
                            for row in reader:
                                if len(row) < 2:
                                    continue
                                d_str, val_str = row[0].strip(), row[1].strip()
                                if not d_str or d_str > v_date or d_str < min_obs_date:
                                    continue
                                val = _opt_float(val_str)
                                if val is not None:
                                    obs.append([d_str, val])
                except Exception as exc:
                    err = type(exc).__name__

                status = "OBSERVED" if obs else "MISSING_HISTORICAL"
                if status == "OBSERVED":
                    fetched += 1
                else:
                    failed += 1
                _write_json(
                    out_path,
                    {
                        "source": "fred_alfred_quarterly_vintage",
                        "series_id": sid,
                        "vintage_date": v_date,
                        "backfill_mode": BACKFILL_TAG,
                        "fetched_at": _now_iso(),
                        "status": status,
                        "error": err,
                        "observations": obs,
                    },
                )
    return {
        "series": list(series_ids),
        "vintages": len(vintages),
        "fetched": fetched,
        "reused": reused,
        "failed": failed,
    }


def _empty_gdelt_day_theater(zip_ok: bool) -> dict[str, Any]:
    return {
        "zip_ok": zip_ok,
        "event_count": 0,
        "qc1": 0,
        "qc2": 0,
        "qc3": 0,
        "qc4": 0,
        "goldstein_sum": 0.0,
        "goldstein_count": 0,
        "goldstein_min": None,
        "goldstein_p10": None,
        "goldstein_mean": None,
        "tone_sum": 0.0,
        "tone_count": 0,
        "unique_domains": 0,
        "mentions_sum": 0,
        "root_counts": {},
    }


def _parse_gdelt_12z_zip_for_theaters(raw_bytes: bytes) -> dict[str, dict[str, Any]]:
    """Aggregate one GDELT 2.0 12Z export zip across all 6 theaters."""
    with zipfile.ZipFile(io.BytesIO(raw_bytes)) as zf:
        names = [n for n in zf.namelist() if n.upper().endswith(".CSV")]
        if not names:
            raise ValueError("no_csv_member")
        text = zf.read(names[0]).decode("utf-8", errors="replace")

    acc: dict[str, dict[str, Any]] = {t: _empty_gdelt_day_theater(True) for t in THEATER_ORDER}
    gs_lists: dict[str, list[float]] = {t: [] for t in THEATER_ORDER}
    domains: dict[str, set[str]] = {t: set() for t in THEATER_ORDER}

    bboxes: list[tuple[str, float, float, float, float]] = [
        (t, float(m["bbox"][0]), float(m["bbox"][1]), float(m["bbox"][2]), float(m["bbox"][3]))
        for t, m in THEATERS_6.items()
    ]

    for line in text.splitlines():
        if not line:
            continue
        cols = line.split("\t")
        if len(cols) < GDELT_EXPECTED_COLS:
            continue
        lat = _opt_float(cols[56])
        lon = _opt_float(cols[57])
        if lat is None or lon is None or not (-90.0 <= lat <= 90.0) or not (-180.0 <= lon <= 180.0):
            continue

        matched_theaters = [
            t for t, min_lon, min_lat, max_lon, max_lat in bboxes
            if min_lat <= lat <= max_lat and min_lon <= lon <= max_lon
        ]
        if not matched_theaters:
            continue

        qc = _opt_int(cols[29])
        gs = _opt_float(cols[30])
        mentions = _opt_int(cols[31]) or 0
        tone = _opt_float(cols[34])
        root = cols[28].strip()
        raw_url = cols[60].strip()
        domain = ""
        if raw_url:
            parts = raw_url.split("/")
            if len(parts) >= 3:
                domain = parts[2].lower().removeprefix("www.")

        for t in matched_theaters:
            row = acc[t]
            row["event_count"] += 1
            if qc == 1:
                row["qc1"] += 1
            elif qc == 2:
                row["qc2"] += 1
            elif qc == 3:
                row["qc3"] += 1
            elif qc == 4:
                row["qc4"] += 1
            if gs is not None:
                row["goldstein_sum"] += gs
                row["goldstein_count"] += 1
                gs_lists[t].append(gs)
            if tone is not None:
                row["tone_sum"] += tone
                row["tone_count"] += 1
            row["mentions_sum"] += mentions
            if root:
                rc = row["root_counts"]
                rc[root] = int(rc.get(root, 0)) + 1
            if domain:
                domains[t].add(domain)

    for t in THEATER_ORDER:
        row = acc[t]
        g_vals = gs_lists[t]
        if g_vals:
            g_arr = np.asarray(g_vals, dtype=np.float64)
            row["goldstein_min"] = float(np.min(g_arr))
            row["goldstein_p10"] = float(np.percentile(g_arr, 10))
            row["goldstein_mean"] = float(np.mean(g_arr))
        row["unique_domains"] = len(domains[t])
    return acc


def _fetch_one_gdelt_day(
    d_str: str,
    timeout_s: float,
) -> tuple[str, dict[str, dict[str, Any]], str | None]:
    compact = d_str.replace("-", "")
    url = f"{GDELT_HTTPS_BASE}/{compact}120000.export.CSV.zip"
    try:
        resp = httpx.get(url, timeout=timeout_s, headers=_http_headers(), follow_redirects=True)
        if resp.status_code != 200:
            return (
                d_str,
                {t: _empty_gdelt_day_theater(False) for t in THEATER_ORDER},
                f"http_{resp.status_code}",
            )
        parsed = _parse_gdelt_12z_zip_for_theaters(resp.content)
        return d_str, parsed, None
    except Exception as exc:
        return (
            d_str,
            {t: _empty_gdelt_day_theater(False) for t in THEATER_ORDER},
            type(exc).__name__,
        )


def fetch_gdelt_daily_7y(
    cache_dir: Path = DEFAULT_HAZARD_CACHE_DIR,
    *,
    start_date: str = "2020-01-01",
    end_date: str = "2026-12-29",
    max_workers: int = 10,
    timeout_s: float = 20.0,
    force: bool = False,
) -> dict[str, Any]:
    """Stream 7-year daily GDELT 2.0 120000 UTC zips into compact yearly JSON caches."""
    out_dir = cache_dir / "gdelt_daily"
    out_dir.mkdir(parents=True, exist_ok=True)
    all_dates = _iter_dates(start_date, end_date)
    by_year: dict[str, list[str]] = {}
    for d_str in all_dates:
        by_year.setdefault(d_str[:4], []).append(d_str)

    total_ok = 0
    total_missing = 0
    missing_dates: list[str] = []
    year_stats: dict[str, dict[str, Any]] = {}

    for yr in sorted(by_year):
        yr_path = out_dir / f"daily_{yr}.json"
        yr_dates = by_year[yr]
        existing_days: dict[str, dict[str, dict[str, Any]]] = {}
        if not force:
            cached = _read_json(yr_path)
            if cached and isinstance(cached.get("days"), dict):
                existing_days = cached["days"]

        todo = [
            d for d in yr_dates
            if force or d not in existing_days
        ]
        # Note: only re-fetch missing dates if force=True so failed historic 404s stay cached
        fetched_now = 0
        failed_now = 0
        if todo:
            with ThreadPoolExecutor(max_workers=max(1, min(max_workers, 12))) as pool:
                futs = {pool.submit(_fetch_one_gdelt_day, d, timeout_s): d for d in todo}
                for fut in as_completed(futs):
                    d_str, theater_map, _err = fut.result()
                    existing_days[d_str] = theater_map
                    if all(bool(theater_map[t]["zip_ok"]) for t in THEATER_ORDER):
                        fetched_now += 1
                    else:
                        failed_now += 1

        yr_ok = 0
        yr_miss = 0
        for d in yr_dates:
            rec = existing_days.get(d)
            if rec and all(bool(rec[t]["zip_ok"]) for t in THEATER_ORDER):
                yr_ok += 1
            else:
                yr_miss += 1
                missing_dates.append(d)

        ordered_days = {d: existing_days[d] for d in sorted(existing_days) if d in yr_dates}
        _write_json(
            yr_path,
            {
                "source": "gdelt_v2_120000_export_daily",
                "year": yr,
                "backfill_mode": BACKFILL_TAG,
                "fetched_at": _now_iso(),
                "days_total": len(yr_dates),
                "days_ok": yr_ok,
                "days_missing": yr_miss,
                "days": ordered_days,
            },
        )
        total_ok += yr_ok
        total_missing += yr_miss
        year_stats[yr] = {
            "days_total": len(yr_dates),
            "days_ok": yr_ok,
            "days_missing": yr_miss,
            "fetched_now": fetched_now,
            "failed_now": failed_now,
        }

    return {
        "total_days": len(all_dates),
        "days_ok": total_ok,
        "days_missing": total_missing,
        "missing_dates_sample": missing_dates[:25],
        "missing_dates_count": len(missing_dates),
        "by_year": year_stats,
    }


def fetch_all_hazard_caches(
    *,
    start_date: str = "2020-01-01",
    end_date: str = "2026-12-29",
    cache_dir: Path = DEFAULT_HAZARD_CACHE_DIR,
    skip_gdelt_download: bool = False,
    gdelt_workers: int = 10,
    force: bool = False,
) -> dict[str, Any]:
    """Populate all 7-year continuous daily hazard caches politely on disk."""
    ripe = fetch_ripestat_daily_7y(
        cache_dir=cache_dir, start_date=start_date, end_date=end_date, force=force
    )
    meteo = fetch_open_meteo_daily_7y(
        cache_dir=cache_dir,
        start_date=start_date,
        end_date=min(end_date, "2026-12-27"),
        force=force,
    )
    usgs = fetch_usgs_seismic_7y(
        cache_dir=cache_dir,
        start_year=int(start_date[:4]),
        end_year=int(end_date[:4]),
        force=force,
    )
    alfred = fetch_alfred_quarterly_7y(
        cache_dir=cache_dir,
        start_year=int(start_date[:4]),
        end_date=end_date,
        force=force,
    )
    gdelt: dict[str, Any] = {"skipped": True}
    if not skip_gdelt_download:
        gdelt = fetch_gdelt_daily_7y(
            cache_dir=cache_dir,
            start_date=start_date,
            end_date=end_date,
            max_workers=gdelt_workers,
            force=force,
        )
    summary = {
        "fetched_at": _now_iso(),
        "ripestat_days_by_theater": {t: int(p.get("days", 0)) for t, p in ripe.items()},
        "open_meteo_days_by_theater": {t: int(p.get("days", 0)) for t, p in meteo.items()},
        "usgs_events_by_theater": {t: int(p.get("event_count", 0)) for t, p in usgs.items()},
        "alfred_quarterly": alfred,
        "gdelt_daily": gdelt,
    }
    _write_json(cache_dir / "fetch_summary.json", summary)
    return summary


# ---------------------------------------------------------------------------
# 2. Strictly Forward Market Targets (ZERO overlap with t - 1 features)
# ---------------------------------------------------------------------------


def _build_symbol_closes(
    yahoo_series: dict[str, list[dict[str, Any]]],
    symbol: str,
) -> tuple[list[str], list[float]]:
    bars = yahoo_series.get(symbol) or []
    by_date: dict[str, float] = {}
    for b in bars:
        d = b.get("date")
        c = _safe_float(b.get("adjclose"))
        if c is None or c <= 0.0:
            c = _safe_float(b.get("close"))
        if d and c is not None and c > 0.0:
            by_date[str(d)[:10]] = c
    dates = sorted(by_date)
    return dates, [by_date[d] for d in dates]


def _build_symbol_raw_closes(
    yahoo_series: dict[str, list[dict[str, Any]]],
    symbol: str,
) -> tuple[list[str], list[float]]:
    bars = yahoo_series.get(symbol) or []
    by_date: dict[str, float] = {}
    for b in bars:
        d = b.get("date")
        c = _safe_float(b.get("close"))
        if d and c is not None and c > 0.0:
            by_date[str(d)[:10]] = c
    dates = sorted(by_date)
    return dates, [by_date[d] for d in dates]


def _compute_log_returns(closes: list[float]) -> list[float | None]:
    rets: list[float | None] = [None]
    for i in range(1, len(closes)):
        if closes[i] > 0.0 and closes[i - 1] > 0.0:
            rets.append(math.log(closes[i] / closes[i - 1]))
        else:
            rets.append(None)
    return rets


def _rms_vol(rets: list[float | None], start: int, end_excl: int, min_obs: int) -> float | None:
    if start < 0 or end_excl > len(rets) or end_excl <= start:
        return None
    vals = [r for r in rets[start:end_excl] if r is not None and math.isfinite(r)]
    if len(vals) < min_obs:
        return None
    arr = np.asarray(vals, dtype=np.float64)
    return float(math.sqrt(float(np.mean(arr * arr))))


def _forward_5d_log_ret(
    dates: list[str],
    closes: list[float],
    ref_date: str,
) -> float | None:
    idx = bisect.bisect_left(dates, ref_date)
    if idx >= len(dates) or idx + 5 >= len(dates):
        return None
    if closes[idx] <= 0.0 or closes[idx + 5] <= 0.0:
        return None
    return math.log(closes[idx + 5] / closes[idx])


def _forward_5d_z60_ret(
    dates: list[str],
    closes: list[float],
    ret5_hist: list[float | None],
    ref_date: str,
) -> float | None:
    idx = bisect.bisect_left(dates, ref_date)
    if idx >= len(dates) or idx + 5 >= len(dates):
        return None
    fwd = math.log(closes[idx + 5] / closes[idx])
    # Strictly causal z-scale: completed 5d returns ending strictly at idx - 1
    ms = _mean_std_history(ret5_hist, idx - 60, idx)
    if ms is None:
        return None
    mu, sd = ms
    return float((fwd - mu) / sd)


def _forward_vol_ratio_and_log(
    dates: list[str],
    rets: list[float | None],
    ref_date: str,
) -> tuple[float | None, float | None]:
    idx = bisect.bisect_left(dates, ref_date)
    if idx < 20 or idx + 5 > len(rets):
        return None, None
    rv_prev20 = _rms_vol(rets, idx - 20, idx, min_obs=15)
    rv_next5 = _rms_vol(rets, idx, idx + 5, min_obs=4)
    if rv_prev20 is None or rv_next5 is None or rv_prev20 <= 1e-12 or rv_next5 <= 1e-12:
        return None, None
    ratio = rv_next5 / rv_prev20
    return ratio, math.log(ratio)


def compute_forward_market_targets(
    yahoo_series: dict[str, list[dict[str, Any]]],
    dates_sorted: list[str],
) -> dict[str, dict[str, float | None]]:
    """Compute strictly forward 5-trading-day market targets per calendar date.

    For each calendar date ``d`` (cutoff ``d T00:00:00Z``):
    - ``entry = first trading day >= d``
    - ``exit = entry + 5`` trading days
    - Zero overlap with ``t - 1`` features (which end strictly at ``< d``).
    """
    adj_data: dict[str, tuple[list[str], list[float], list[float | None], list[float | None]]] = {}
    for sym in ("BZ=F", "CL=F", "TTF=F", "NG=F", "BDRY", "SPY", "ITA", "JETS", "SMH", "QQQ"):
        ds, cs = _build_symbol_closes(yahoo_series, sym)
        r1 = _compute_log_returns(cs)
        r5: list[float | None] = [None] * len(cs)
        for i in range(5, len(cs)):
            if cs[i] > 0.0 and cs[i - 5] > 0.0:
                r5[i] = math.log(cs[i] / cs[i - 5])
        adj_data[sym] = (ds, cs, r1, r5)

    # Aligned raw Brent-WTI spread (dollars/bbl)
    bz_raw_d, bz_raw_c = _build_symbol_raw_closes(yahoo_series, "BZ=F")
    cl_raw_d, cl_raw_c = _build_symbol_raw_closes(yahoo_series, "CL=F")
    bz_map = dict(zip(bz_raw_d, bz_raw_c, strict=True))
    cl_map = dict(zip(cl_raw_d, cl_raw_c, strict=True))
    spread_dates = sorted(set(bz_map) & set(cl_map))
    spread_vals = [bz_map[d] - cl_map[d] for d in spread_dates]

    out: dict[str, dict[str, float | None]] = {}
    for d in dates_sorted:
        _, ovx_exp = _forward_vol_ratio_and_log(adj_data["BZ=F"][0], adj_data["BZ=F"][2], d)
        _, ttf_exp = _forward_vol_ratio_and_log(adj_data["TTF=F"][0], adj_data["TTF=F"][2], d)
        if ttf_exp is None:
            _, ttf_exp = _forward_vol_ratio_and_log(adj_data["NG=F"][0], adj_data["NG=F"][2], d)

        bdry_r5 = _forward_5d_log_ret(adj_data["BDRY"][0], adj_data["BDRY"][1], d)
        spy_r5 = _forward_5d_log_ret(adj_data["SPY"][0], adj_data["SPY"][1], d)
        bdry_stress = (bdry_r5 - spy_r5) if (bdry_r5 is not None and spy_r5 is not None) else None
        bdry_vol_ratio, _ = _forward_vol_ratio_and_log(
            adj_data["BDRY"][0], adj_data["BDRY"][2], d
        )

        z_bz = _forward_5d_z60_ret(*adj_data["BZ=F"][:2], adj_data["BZ=F"][3], d)
        z_ita = _forward_5d_z60_ret(*adj_data["ITA"][:2], adj_data["ITA"][3], d)
        z_jets = _forward_5d_z60_ret(*adj_data["JETS"][:2], adj_data["JETS"][3], d)
        z_spy = _forward_5d_z60_ret(*adj_data["SPY"][:2], adj_data["SPY"][3], d)
        if z_bz is not None and z_ita is not None and z_jets is not None and z_spy is not None:
            choke_spread: float | None = 0.5 * (z_bz + z_ita) - 0.5 * (z_jets + z_spy)
        else:
            choke_spread = None

        sp_idx = bisect.bisect_left(spread_dates, d)
        if sp_idx < len(spread_dates) and sp_idx + 5 < len(spread_dates):
            bw_chg: float | None = spread_vals[sp_idx + 5] - spread_vals[sp_idx]
        else:
            bw_chg = None

        smh_r5 = _forward_5d_log_ret(adj_data["SMH"][0], adj_data["SMH"][1], d)
        qqq_r5 = _forward_5d_log_ret(adj_data["QQQ"][0], adj_data["QQQ"][1], d)
        semis_excess = (smh_r5 - qqq_r5) if (smh_r5 is not None and qqq_r5 is not None) else None

        out[d] = {
            "ovx_expansion_5d": ovx_exp,
            "ttf_ng_vol_expansion_5d": ttf_exp,
            "bdry_stress_5d": bdry_stress,
            "bdry_vol_ratio_5d": bdry_vol_ratio,
            "chokepoint_spread_5d": choke_spread,
            "brent_wti_spread_chg_5d": bw_chg,
            "semis_capex_excess_5d": semis_excess,
        }
    return out


# ---------------------------------------------------------------------------
# 3. Causal Daily Feature Assembly (strictly obs_date < t_cutoff_date)
# ---------------------------------------------------------------------------


def _load_alfred_vintages(
    cache_dir: Path,
    corpus_cache_dir: Path,
    series_id: str,
) -> list[tuple[str, list[str], list[float]]]:
    """Load sorted (vintage_date, dates, values) from quarterly + corpus ALFRED caches."""
    by_vintage: dict[str, dict[str, float]] = {}
    for folder in (corpus_cache_dir / "alfred", cache_dir / "alfred_quarterly"):
        if not folder.exists():
            continue
        for p in sorted(folder.glob(f"{series_id}_*.json")):
            payload = _read_json(p)
            if not payload or payload.get("status") != "OBSERVED":
                continue
            v_date = str(payload.get("vintage_date") or "")
            obs = payload.get("observations") or []
            if not v_date or not isinstance(obs, list):
                continue
            m = by_vintage.setdefault(v_date, {})
            for pair in obs:
                if not isinstance(pair, list) or len(pair) < 2:
                    continue
                dv = str(pair[0])[:10]
                fv = _safe_float(pair[1])
                if dv <= v_date and fv is not None:
                    m[dv] = fv
    out: list[tuple[str, list[str], list[float]]] = []
    for v_date in sorted(by_vintage):
        ds = sorted(by_vintage[v_date])
        vs = [by_vintage[v_date][d] for d in ds]
        if ds:
            out.append((v_date, ds, vs))
    return out


def _alfred_as_of(
    vintages: list[tuple[str, list[str], list[float]]],
    v_dates: list[str],
    cutoff_date: str,
) -> tuple[list[str], list[float]]:
    """Return latest archival vintage with ``vintage_date <= cutoff_date`` & ``obs < cutoff``."""
    if not vintages:
        return [], []
    vi = bisect.bisect_right(v_dates, cutoff_date) - 1
    if vi < 0:
        return [], []
    _, ds, vs = vintages[vi]
    end = bisect.bisect_left(ds, cutoff_date)
    return ds[:end], vs[:end]


def _compute_builtin_cross_asset_daily(
    yahoo_series: dict[str, list[dict[str, Any]]],
    alfred_dgs10_vintages: list[tuple[str, list[str], list[float]]],
    alfred_brent_vintages: list[tuple[str, list[str], list[float]]],
    alfred_vix_vintages: list[tuple[str, list[str], list[float]]],
    dates_sorted: list[str],
) -> dict[str, dict[str, float | None]]:
    """Strictly causal t-1 cross-asset features matching PREREGISTRATION_V4_2.md §3.1."""
    raw_c: dict[str, tuple[list[str], list[float]]] = {}
    adj_c: dict[str, tuple[list[str], list[float]]] = {}
    syms = (
        "BZ=F", "CL=F", "^OVX", "^VIX", "ITA", "JETS",
        "XLE", "SPY", "GC=F", "BDRY", "SMH", "QQQ",
    )
    for sym in syms:
        raw_c[sym] = _build_symbol_raw_closes(yahoo_series, sym)
        adj_c[sym] = _build_symbol_closes(yahoo_series, sym)

    # Precompute daily ratios & spreads on common trading days
    def _aligned_ratio(s1: str, s2: str) -> tuple[list[str], list[float]]:
        d1, c1 = raw_c[s1]
        d2, c2 = raw_c[s2]
        m1, m2 = dict(zip(d1, c1, strict=True)), dict(zip(d2, c2, strict=True))
        ds = sorted(set(m1) & set(m2))
        return ds, [m1[d] / m2[d] for d in ds if m2[d] > 0.0]

    def _aligned_diff(s1: str, s2: str) -> tuple[list[str], list[float]]:
        d1, c1 = raw_c[s1]
        d2, c2 = raw_c[s2]
        m1, m2 = dict(zip(d1, c1, strict=True)), dict(zip(d2, c2, strict=True))
        ds = sorted(set(m1) & set(m2))
        return ds, [m1[d] - m2[d] for d in ds]

    def _aligned_log_ratio_adj(s1: str, s2: str) -> tuple[list[str], list[float]]:
        d1, c1 = adj_c[s1]
        d2, c2 = adj_c[s2]
        m1, m2 = dict(zip(d1, c1, strict=True)), dict(zip(d2, c2, strict=True))
        ds = sorted(set(m1) & set(m2))
        return ds, [math.log(m1[d] / m2[d]) for d in ds if m1[d] > 0.0 and m2[d] > 0.0]

    ovx_vix_d, ovx_vix_v = _aligned_ratio("^OVX", "^VIX")
    ovx_vix_opt: list[float | None] = [float(x) for x in ovx_vix_v]
    bw_d, bw_v = _aligned_diff("BZ=F", "CL=F")
    bw_opt: list[float | None] = [float(x) for x in bw_v]
    ita_jets_d, ita_jets_v = _aligned_log_ratio_adj("ITA", "JETS")
    xle_spy_d, xle_spy_v = _aligned_log_ratio_adj("XLE", "SPY")
    smh_qqq_d, smh_qqq_v = _aligned_log_ratio_adj("SMH", "QQQ")
    gc_d, gc_c = adj_c["GC=F"]
    gc_r5_map: dict[str, float] = {}
    for i in range(5, len(gc_d)):
        if gc_c[i] > 0.0 and gc_c[i - 5] > 0.0:
            gc_r5_map[gc_d[i]] = math.log(gc_c[i] / gc_c[i - 5])
    bdry_d, bdry_c = adj_c["BDRY"]
    bdry_r1 = _compute_log_returns(bdry_c)

    dgs_vdates = [x[0] for x in alfred_dgs10_vintages]
    br_vdates = [x[0] for x in alfred_brent_vintages]
    vx_vdates = [x[0] for x in alfred_vix_vintages]

    out: dict[str, dict[str, float | None]] = {}
    for d in dates_sorted:
        # Strict obs_date < d => bisect_left(dates, d) - 1
        i_ov = bisect.bisect_left(ovx_vix_d, d) - 1
        ovx_vix_ratio = ovx_vix_v[i_ov] if i_ov >= 0 else None
        ovx_vix_z60 = _zscore_trailing(ovx_vix_opt, i_ov, 60, min_obs=20) if i_ov >= 0 else None

        i_bw = bisect.bisect_left(bw_d, d) - 1
        bw_spread = bw_v[i_bw] if i_bw >= 0 else None
        bw_z60 = _zscore_trailing(bw_opt, i_bw, 60, min_obs=20) if i_bw >= 0 else None

        i_ij = bisect.bisect_left(ita_jets_d, d) - 1
        def_air_m5 = (ita_jets_v[i_ij] - ita_jets_v[i_ij - 5]) if i_ij >= 5 else None

        i_xs = bisect.bisect_left(xle_spy_d, d) - 1
        eng_spy_m5 = (xle_spy_v[i_xs] - xle_spy_v[i_xs - 5]) if i_xs >= 5 else None

        i_sq = bisect.bisect_left(smh_qqq_d, d) - 1
        semis_m5 = (smh_qqq_v[i_sq] - smh_qqq_v[i_sq - 5]) if i_sq >= 5 else None

        i_bd = bisect.bisect_left(bdry_d, d) - 1
        rv5 = _rms_vol(bdry_r1, i_bd - 4, i_bd + 1, min_obs=4) if i_bd >= 4 else None
        rv20 = _rms_vol(bdry_r1, i_bd - 19, i_bd + 1, min_obs=15) if i_bd >= 19 else None
        freight_vol_ratio = (
            (rv5 / rv20) if (rv5 is not None and rv20 is not None and rv20 > 1e-12) else None
        )

        # ALFRED archival features strictly vintage <= d & obs < d
        dgs_ds, dgs_vs = _alfred_as_of(alfred_dgs10_vintages, dgs_vdates, d)
        alfred_dgs10_level = dgs_vs[-1] if dgs_vs else None
        alfred_dgs10_chg20 = (dgs_vs[-1] - dgs_vs[-21]) if len(dgs_vs) >= 21 else None

        br_ds, br_vs = _alfred_as_of(alfred_brent_vintages, br_vdates, d)
        alfred_brent_ret_5d = (
            math.log(br_vs[-1] / br_vs[-6])
            if len(br_vs) >= 6 and br_vs[-1] > 0.0 and br_vs[-6] > 0.0
            else None
        )
        _ = br_ds

        _, vx_vs = _alfred_as_of(alfred_vix_vintages, vx_vdates, d)
        alfred_vix_level = vx_vs[-1] if vx_vs else None

        # Causal 60d OLS residual of GC=F 5d return vs ALFRED DGS10 5d change
        gold_resid: float | None = None
        if len(dgs_vs) >= 26:
            xs: list[float] = []
            ys: list[float] = []
            start_j = max(5, len(dgs_ds) - 60)
            for j in range(start_j, len(dgs_ds)):
                gc_r = gc_r5_map.get(dgs_ds[j])
                if gc_r is None:
                    continue
                xs.append(dgs_vs[j] - dgs_vs[j - 5])
                ys.append(gc_r)
            if len(xs) >= 20:
                x_arr = np.asarray(xs, dtype=np.float64)
                y_arr = np.asarray(ys, dtype=np.float64)
                x_var = float(np.var(x_arr))
                if x_var > 1e-12:
                    beta = float(np.cov(x_arr, y_arr, ddof=0)[0, 1] / x_var)
                    alpha = float(np.mean(y_arr) - beta * np.mean(x_arr))
                    gold_resid = float(y_arr[-1] - (alpha + beta * x_arr[-1]))
                else:
                    gold_resid = float(y_arr[-1] - float(np.mean(y_arr)))

        out[d] = {
            "ovx_vix_ratio": ovx_vix_ratio,
            "ovx_vix_z60": ovx_vix_z60,
            "brent_wti_spread": bw_spread,
            "brent_wti_z60": bw_z60,
            "defense_vs_airlines_mom5": def_air_m5,
            "energy_vs_spy_mom5": eng_spy_m5,
            "gold_vs_dgs10_resid": gold_resid,
            "freight_vol_ratio": freight_vol_ratio,
            "semis_rel_mom5": semis_m5,
            "alfred_dgs10_chg20": alfred_dgs10_chg20,
            "alfred_dgs10_level": alfred_dgs10_level,
            "alfred_brent_ret_5d": alfred_brent_ret_5d,
            "alfred_vix_level": alfred_vix_level,
        }
    return out


def _compute_causal_bocpd_cp(
    values: list[float | None],
    hazard_lambda: float = 60.0,
) -> list[float | None]:
    """Strictly causal forward-only Gaussian-conjugate BOCPD changepoint prob (run<=2)."""
    n = len(values)
    out: list[float | None] = [None] * n
    # Prior hyperparameters (standardized z-scale stream)
    mu0, kappa0, alpha0, beta0 = 0.0, 0.1, 2.0, 1.0
    max_r = 90
    h = 1.0 / hazard_lambda

    run_probs = np.array([1.0], dtype=np.float64)
    mu = np.array([mu0], dtype=np.float64)
    kappa = np.array([kappa0], dtype=np.float64)
    alpha = np.array([alpha0], dtype=np.float64)
    beta = np.array([beta0], dtype=np.float64)

    for i, x in enumerate(values):
        if x is None or not math.isfinite(x):
            continue
        # Student-t predictive density (log-space for stability)
        df = 2.0 * alpha
        scale2 = beta * (kappa + 1.0) / (alpha * kappa)
        z2 = ((x - mu) ** 2) / np.maximum(scale2, 1e-12)
        log_scale = 0.5 * np.log(np.maximum(scale2, 1e-12))
        pred = np.exp(-0.5 * (df + 1.0) * np.log1p(z2 / df) - log_scale)
        pred = np.where(np.isfinite(pred), pred, 1e-12)

        growth = run_probs * pred * (1.0 - h)
        cp = float(np.sum(run_probs * pred * h))
        new_probs = np.empty(min(len(growth) + 1, max_r), dtype=np.float64)
        new_probs[0] = cp
        keep = len(new_probs) - 1
        new_probs[1:] = growth[:keep]
        s = float(np.sum(new_probs))
        if s <= 0.0 or not math.isfinite(s):
            new_probs = np.array([1.0], dtype=np.float64)
            mu = np.array([mu0], dtype=np.float64)
            kappa = np.array([kappa0], dtype=np.float64)
            alpha = np.array([alpha0], dtype=np.float64)
            beta = np.array([beta0], dtype=np.float64)
        else:
            new_probs /= s
            mu_n = np.empty(len(new_probs), dtype=np.float64)
            kappa_n = np.empty(len(new_probs), dtype=np.float64)
            alpha_n = np.empty(len(new_probs), dtype=np.float64)
            beta_n = np.empty(len(new_probs), dtype=np.float64)
            mu_n[0], kappa_n[0], alpha_n[0], beta_n[0] = mu0, kappa0, alpha0, beta0
            k_old = kappa[:keep]
            m_old = mu[:keep]
            kappa_n[1:] = k_old + 1.0
            mu_n[1:] = (k_old * m_old + x) / (k_old + 1.0)
            alpha_n[1:] = alpha[:keep] + 0.5
            beta_n[1:] = beta[:keep] + (k_old * (x - m_old) ** 2) / (2.0 * (k_old + 1.0))
            mu, kappa, alpha, beta = mu_n, kappa_n, alpha_n, beta_n

        run_probs = new_probs
        cp_window = float(np.sum(run_probs[: min(3, len(run_probs))]))
        out[i] = max(0.0, min(1.0, cp_window))
    return out


def _compute_causal_hmm_p_escalated(values: list[float | None]) -> list[float | None]:
    """Strictly causal forward-only 4-state Gaussian HMM filter returning P(S2)+P(S3)."""
    # Fixed prior emission means/stds on standardized stress z-scores (zero label leakage!)
    means = np.array([-0.8, 0.0, 1.2, 2.6], dtype=np.float64)
    stds = np.array([0.8, 0.9, 1.0, 1.2], dtype=np.float64)
    trans = np.array(
        [
            [0.92, 0.06, 0.015, 0.005],
            [0.06, 0.86, 0.065, 0.015],
            [0.015, 0.12, 0.78, 0.085],
            [0.005, 0.03, 0.165, 0.80],
        ],
        dtype=np.float64,
    )
    post = np.array([0.20, 0.60, 0.15, 0.05], dtype=np.float64)
    out: list[float | None] = [None] * len(values)
    for i, x in enumerate(values):
        pred = post @ trans
        if x is None or not math.isfinite(x):
            post = pred / np.sum(pred)
            continue
        log_lik = -0.5 * (((x - means) / stds) ** 2) - np.log(stds)
        log_lik -= float(np.max(log_lik))
        lik = np.exp(log_lik)
        upd = pred * lik
        s = float(np.sum(upd))
        post = (upd / s) if s > 0.0 else np.array([0.20, 0.60, 0.15, 0.05], dtype=np.float64)
        out[i] = float(post[2] + post[3])
    return out


def _compute_causal_hawkes_proxy(
    neg_gs_z: list[float | None],
    mat_ratio: list[float | None],
    *,
    decay: float = math.exp(-1.0 / 7.0),
) -> list[float | None]:
    """Strictly causal exponential-decay Hawkes intensity proxy on t-1 shocks."""
    lam = 0.0
    out: list[float | None] = [None] * len(neg_gs_z)
    seen = False
    for i, z in enumerate(neg_gs_z):
        lam *= decay
        if z is not None and math.isfinite(z):
            seen = True
            mr_raw = mat_ratio[i]
            mr = float(mr_raw) if (mr_raw is not None and math.isfinite(mr_raw)) else 0.5
            shock = max(0.0, z) * (0.5 + 0.5 * mr)
            lam += shock
        if seen:
            out[i] = float(lam)
    return out


def _load_gdelt_daily_cache(cache_dir: Path) -> dict[str, dict[str, dict[str, Any]]]:
    gdir = cache_dir / "gdelt_daily"
    days: dict[str, dict[str, dict[str, Any]]] = {}
    if not gdir.exists():
        return days
    for p in sorted(gdir.glob("daily_*.json")):
        payload = _read_json(p)
        if not payload or not isinstance(payload.get("days"), dict):
            continue
        for d_str, tmap in payload["days"].items():
            if isinstance(tmap, dict):
                days[str(d_str)] = tmap
    return days


def _load_kp_daily_prev24h(
    corpus_cache_dir: Path,
    dates_sorted: list[str],
) -> dict[str, float | None]:
    """Max Kp strictly over ``[date - 24h, date T00:00Z)`` from cached GFZ 3h bins."""
    kp_path = corpus_cache_dir / "kp" / "gfz_kp_2020_2026.json"
    kp_data = _read_json(kp_path)
    if not kp_data or kp_data.get("status") != "OBSERVED":
        return {d: None for d in dates_sorted}
    by_day: dict[str, list[float]] = {}
    for row in kp_data.get("rows") or []:
        if isinstance(row, list) and len(row) >= 2:
            ts = str(row[0])[:10]
            kv = _safe_float(row[1])
            if kv is not None:
                by_day.setdefault(ts, []).append(kv)
    out: dict[str, float | None] = {}
    for d in dates_sorted:
        prev_d = (date.fromisoformat(d) - timedelta(days=1)).isoformat()
        vals = by_day.get(prev_d)
        out[d] = max(vals) if vals else None
    return out


def _load_wiki_burst_cache(cache_dir: Path) -> dict[str, dict[str, float | None]]:
    """Load cached Wikimedia daily pageviews and compute strict ``t - 1`` ``wiki_burst_z30``."""
    out: dict[str, dict[str, float | None]] = {t: {} for t in THEATER_ORDER}
    wiki_dir = cache_dir / "wikimedia"
    if not wiki_dir.exists():
        return out
    try:
        from pipeline.telemetry.highsnr_v4_2 import CURATED_WIKI_ARTICLES
    except ImportError:
        return out

    for theater in THEATER_ORDER:
        articles = CURATED_WIKI_ARTICLES.get(theater, ())
        views_by_date: dict[str, float] = {}
        n_loaded = 0
        for art in articles:
            fpath = wiki_dir / f"{art}.json"
            payload = _read_json(fpath)
            if not payload:
                continue
            items = payload.get("items") or payload.get("daily") or []
            if not isinstance(items, list):
                continue
            n_loaded += 1
            for it in items:
                if not isinstance(it, dict):
                    continue
                ts_raw = str(it.get("timestamp") or it.get("date") or "")
                if len(ts_raw) >= 8 and ts_raw[:8].isdigit():
                    d_iso = f"{ts_raw[:4]}-{ts_raw[4:6]}-{ts_raw[6:8]}"
                elif len(ts_raw) >= 10:
                    d_iso = ts_raw[:10]
                else:
                    continue
                v = _safe_float(it.get("views"))
                if v is not None and v >= 0.0:
                    views_by_date[d_iso] = views_by_date.get(d_iso, 0.0) + v
        if n_loaded == 0 or not views_by_date:
            continue
        sorted_d = sorted(views_by_date)
        log_vals = [math.log1p(views_by_date[d]) for d in sorted_d]
        # Store each day's trailing-30d z-score under its own observation date so the
        # caller's strict `.get(prev_d)` lookup aligns cleanly at t - 1 (no t - 2 double-lag).
        for obs_idx in range(5, len(sorted_d)):
            hist = log_vals[max(0, obs_idx - 30) : obs_idx]
            if len(hist) < 5:
                continue
            mu = float(np.mean(hist))
            sd = float(np.std(hist, ddof=1))
            out[theater][sorted_d[obs_idx]] = float((log_vals[obs_idx] - mu) / max(1e-6, sd))
    return out


def _load_event_linked_firms_and_s1(
    panel_v4_path: Path = DEFAULT_PANEL_V4_PARQUET,
    *,
    corpus_cache_dir: Path = Path("data/corpus_2020_2026/cache"),
    hazard_cache_dir: Path = DEFAULT_CACHE_DIR,
) -> tuple[dict[tuple[str, str], float | None], dict[tuple[str, str], float | None]]:
    """Load event-linked FIRMS novelty (88/88 cache) & Sentinel-1 tail contrast."""
    firms_map: dict[tuple[str, str], float | None] = {}
    s1_map: dict[tuple[str, str], float | None] = {}
    if panel_v4_path.exists():
        tbl = pq.read_table(panel_v4_path)
        cols = set(tbl.column_names)
        theaters = tbl["theater"].to_pylist()
        t0s = tbl["t0_utc"].to_pylist()
        novel_col = (
            tbl["novel_hotspot_h3_count"].to_pylist()
            if "novel_hotspot_h3_count" in cols
            else [None] * len(theaters)
        )
        s1_col = (
            tbl["s1_tail_contrast_db"].to_pylist()
            if "s1_tail_contrast_db" in cols
            else [None] * len(theaters)
        )
        for t, t0, nv, s1 in zip(theaters, t0s, novel_col, s1_col, strict=True):
            key = (str(t), str(t0)[:10])
            nvf = _safe_float(nv)
            if nvf is not None and nvf >= 0.0:
                firms_map[key] = math.log1p(nvf)
            s1f = _safe_float(s1)
            if s1f is not None:
                s1_map[key] = s1f

    firms_dir = corpus_cache_dir / "firms"
    if firms_dir.exists():
        reg = load_events_registry()
        ev_map = {str(e["event_id"]): (str(e["theater"]), str(e["t0_utc"])[:10]) for e in reg}
        for fp in firms_dir.glob("*.json"):
            eid = fp.stem
            if eid not in ev_map:
                continue
            doc = _read_json(fp)
            if (
                doc
                and doc.get("status") == "OBSERVED"
                and doc.get("novel_hotspot_h3_count") is not None
            ):
                nvf = _safe_float(doc["novel_hotspot_h3_count"])
                if nvf is not None and nvf >= 0.0:
                    firms_map[ev_map[eid]] = math.log1p(nvf)

    s1_probe = _read_json(hazard_cache_dir / "s1_tail_probe.json")
    if s1_probe:
        # Primary schema written by highsnr_v4_2.probe_s1_tail_theater_centers: top-level "rows".
        top_rows = s1_probe.get("rows")
        if isinstance(top_rows, list):
            for row in top_rows:
                if not isinstance(row, dict):
                    continue
                th = str(row.get("aoi_id") or row.get("theater") or "")
                et = str(row.get("event_time") or "")[:10]
                tc = _safe_float(row.get("vv_tail_contrast_db"))
                if th and et and tc is not None:
                    s1_map[(th, et)] = tc
        # Secondary fallback schema if a fixture nests rows under "by_theater".
        if isinstance(s1_probe.get("by_theater"), dict):
            for th, info in s1_probe["by_theater"].items():
                if not isinstance(info, dict):
                    continue
                for row in info.get("rows") or []:
                    if not isinstance(row, dict):
                        continue
                    et = str(row.get("event_time") or "")[:10]
                    tc = _safe_float(row.get("vv_tail_contrast_db"))
                    if et and tc is not None:
                        s1_map.setdefault((str(th), et), tc)
    return firms_map, s1_map


def _vintages_to_mapping(
    vintages: list[tuple[str, list[str], list[float]]],
) -> dict[str, list[tuple[str, float]]]:
    """Convert ``[(vintage_date, dates, vals)]`` to ``{vintage_date: [(obs_date, val)]}``."""
    return {
        vd: list(zip(ds, vs, strict=True))
        for vd, ds, vs in vintages
    }


def _try_highsnr_cross_asset(
    yahoo_series: dict[str, list[dict[str, Any]]],
    alfred_dgs10_vintages: list[tuple[str, list[str], list[float]]],
    dates_sorted: list[str],
    *,
    alfred_brent_vintages: list[tuple[str, list[str], list[float]]] | None = None,
    alfred_vix_vintages: list[tuple[str, list[str], list[float]]] | None = None,
) -> tuple[dict[str, dict[str, float | None]] | None, str]:
    """Lazily invoke highsnr_v4_2.compute_daily_cross_asset_features with exact kwarg schema."""
    try:
        from pipeline.telemetry import highsnr_v4_2
    except ImportError:
        return None, "missing_module_used_builtin"
    fn = getattr(highsnr_v4_2, "compute_daily_cross_asset_features", None)
    if not callable(fn):
        return None, "missing_symbol_used_builtin"
    alfred_obs_by_series: dict[str, dict[str, list[tuple[str, float]]]] = {
        "DGS10": _vintages_to_mapping(alfred_dgs10_vintages),
    }
    if alfred_brent_vintages:
        alfred_obs_by_series["DCOILBRENTEU"] = _vintages_to_mapping(alfred_brent_vintages)
    if alfred_vix_vintages:
        alfred_obs_by_series["VIXCLS"] = _vintages_to_mapping(alfred_vix_vintages)
    try:
        res = fn(
            yahoo_series=yahoo_series,
            alfred_obs_by_series=alfred_obs_by_series,
            dates_sorted=dates_sorted,
            strict_lag_days=1,
        )
        if isinstance(res, dict) and res:
            return res, "highsnr_v4_2"
    except Exception:
        return None, "signature_mismatch_used_builtin"
    return None, "empty_result_used_builtin"


# ---------------------------------------------------------------------------
# 4. Main Panel Builder
# ---------------------------------------------------------------------------


def censor_labels(
    dates: Sequence[str | date],
    raw_labels: Sequence[int | float | None],
    *,
    horizon_days: int,
    observed_through: date,
) -> list[int | None]:
    """Right-censor binary forward-horizon labels strictly past ``observed_through``.

    Any row with ``d + timedelta(days=horizon_days) > observed_through`` becomes
    ``None`` (``NaN`` in Arrow/Parquet) — explicitly censoring incomplete ``1``s as well
    as incomplete ``0``s to avoid positive-selection right-censoring bias.
    """
    h = max(0, int(horizon_days))
    out: list[int | None] = []
    for d_raw, lbl in zip(dates, raw_labels, strict=True):
        d_obj = d_raw if isinstance(d_raw, date) else date.fromisoformat(str(d_raw)[:10])
        if (
            d_obj + timedelta(days=h) > observed_through
            or lbl is None
            or (isinstance(lbl, float) and math.isnan(lbl))
        ):
            out.append(None)
        else:
            out.append(int(lbl))
    return out


def build_hazard_panel_v4_2(
    *,
    start_date: str = "2020-01-01",
    end_date: str = "2026-12-29",
    cache_dir: Path = DEFAULT_HAZARD_CACHE_DIR,
    corpus_cache_dir: Path = DEFAULT_CACHE_DIR,
    registry_path: Path = DEFAULT_REGISTRY_PATH,
    panel_v4_path: Path = DEFAULT_PANEL_V4_PARQUET,
    out_parquet: Path = DEFAULT_OUT_PARQUET,
    out_summary: Path = DEFAULT_OUT_SUMMARY,
    skip_gdelt_download: bool = False,
) -> pa.Table:
    """Build the continuous daily theater-day hazard panel (2020-2026) and save Parquet."""
    dates_sorted = _iter_dates(start_date, end_date)
    n_days = len(dates_sorted)

    # Load permanent cached Yahoo + Kp + ALFRED
    yahoo_payload = _read_json(corpus_cache_dir / "market" / "yahoo_daily.json")
    yahoo_series: dict[str, list[dict[str, Any]]] = (
        yahoo_payload.get("series", {}) if yahoo_payload else {}
    )
    alfred_dgs10 = _load_alfred_vintages(cache_dir, corpus_cache_dir, "DGS10")
    alfred_brent = _load_alfred_vintages(cache_dir, corpus_cache_dir, "DCOILBRENTEU")
    alfred_vix = _load_alfred_vintages(cache_dir, corpus_cache_dir, "VIXCLS")

    # Hook into highsnr_v4_2 with exact alfred_obs_by_series schema and merge builtin-only
    # ALFRED level/ret columns so zero downstream panel columns go null.
    highsnr_status: dict[str, str] = {}
    builtin_ca = _compute_builtin_cross_asset_daily(
        yahoo_series, alfred_dgs10, alfred_brent, alfred_vix, dates_sorted
    )
    ca_ext, ca_src = _try_highsnr_cross_asset(
        yahoo_series,
        alfred_dgs10,
        dates_sorted,
        alfred_brent_vintages=alfred_brent,
        alfred_vix_vintages=alfred_vix,
    )
    highsnr_status["cross_asset"] = ca_src
    if ca_ext is not None:
        cross_asset: dict[str, dict[str, float | None]] = {}
        for d_str in dates_sorted:
            merged = dict(builtin_ca.get(d_str, {}))
            ext_row = ca_ext.get(d_str, {})
            for k, v in ext_row.items():
                if v is not None:
                    merged[k] = v
                else:
                    merged.setdefault(k, None)
            cross_asset[d_str] = merged
    else:
        cross_asset = builtin_ca

    fwd_targets = compute_forward_market_targets(yahoo_series, dates_sorted)
    kp_prev24h = _load_kp_daily_prev24h(corpus_cache_dir, dates_sorted)

    # GDELT daily cache (optionally download if missing)
    gdelt_days = _load_gdelt_daily_cache(cache_dir)
    if not gdelt_days and not skip_gdelt_download:
        fetch_gdelt_daily_7y(cache_dir=cache_dir, start_date=start_date, end_date=end_date)
        gdelt_days = _load_gdelt_daily_cache(cache_dir)
    highsnr_status["gdelt_daily"] = "cached_12z_builtin_agg"

    wiki_cache = _load_wiki_burst_cache(cache_dir)
    highsnr_status["wikimedia"] = (
        "cached_json" if any(wiki_cache[t] for t in THEATER_ORDER) else "not_cached_honest_nan"
    )

    firms_event_map, s1_event_map = _load_event_linked_firms_and_s1(
        panel_v4_path,
        corpus_cache_dir=corpus_cache_dir,
        hazard_cache_dir=cache_dir,
    )
    highsnr_status["firms_novelty"] = f"panel_v4_linked_{len(firms_event_map)}_events"
    highsnr_status["s1_tail_contrast"] = f"panel_v4_linked_{len(s1_event_map)}_events"

    # Load exact 44 real onsets and 44 matched bluff/de-escalation days
    events = load_events_registry(registry_path)
    onset_dates_by_theater: dict[str, set[date]] = {t: set() for t in THEATER_ORDER}
    bluff_dates_by_theater: dict[str, set[date]] = {t: set() for t in THEATER_ORDER}
    for ev in events:
        t = str(ev["theater"])
        if t not in onset_dates_by_theater:
            continue
        ev_d = parse_utc(str(ev["t0_utc"])).date()
        if int(ev["label"]) == 1:
            onset_dates_by_theater[t].add(ev_d)
        else:
            bluff_dates_by_theater[t].add(ev_d)

    # Assemble per-theater rows strictly causally
    date_objs = [date.fromisoformat(d) for d in dates_sorted]
    rows: list[dict[str, Any]] = []

    for theater in THEATER_ORDER:
        # RIPEstat daily (strict obs_date < d)
        ripe_cc = THEATERS_6[theater]["primary_cc"]
        ripe_payload = _read_json(cache_dir / "ripestat_daily" / f"{theater}_{ripe_cc}.json")
        ripe_by_date: dict[str, float] = {}
        if ripe_payload and ripe_payload.get("status") == "OBSERVED":
            for r in ripe_payload.get("stats") or []:
                v4 = _safe_float(r.get("v4_prefixes_ris"))
                if v4 is not None and v4 > 0.0:
                    ripe_by_date[str(r["date"])[:10]] = v4
        ripe_dates = sorted(ripe_by_date)
        ripe_vals = [ripe_by_date[k] for k in ripe_dates]
        # Compute daily % drop relative to trailing 30d median strictly prior
        ripe_drop_pct_list: list[float | None] = [None] * len(ripe_dates)
        for i in range(1, len(ripe_dates)):
            base_slice = ripe_vals[max(0, i - 30) : i]
            if len(base_slice) >= 5:
                med = float(np.median(np.asarray(base_slice, dtype=np.float64)))
                if med > 0.0:
                    ripe_drop_pct_list[i] = ((med - ripe_vals[i]) / med) * 100.0

        # Open-Meteo daily (DIAGNOSTICS ONLY — strictly obs_date < d)
        meteo_payload = _read_json(cache_dir / "open_meteo_diag" / f"{theater}.json")
        meteo_by_date: dict[str, tuple[float | None, float | None]] = {}
        if meteo_payload and meteo_payload.get("status") == "OBSERVED":
            for r in meteo_payload.get("rows") or []:
                meteo_by_date[str(r["date"])[:10]] = (
                    _safe_float(r.get("wind_speed_10m_max")),
                    _safe_float(r.get("precipitation_sum")),
                )

        # USGS seismic daily aggregates (shallow <= 10km)
        usgs_payload = _read_json(cache_dir / "usgs_daily" / f"{theater}.json")
        usgs_shallow_by_date: dict[str, int] = {}
        usgs_max_mag_by_date: dict[str, float] = {}
        usgs_ok = bool(usgs_payload and usgs_payload.get("status") == "OBSERVED")
        if usgs_ok and usgs_payload:
            for ev in usgs_payload.get("events") or []:
                ed = str(ev.get("date") or "")[:10]
                depth = _safe_float(ev.get("depth_km"))
                mag = _safe_float(ev.get("mag"))
                if depth is not None and depth <= 10.0:
                    usgs_shallow_by_date[ed] = usgs_shallow_by_date.get(ed, 0) + 1
                if mag is not None:
                    prev_m = usgs_max_mag_by_date.get(ed)
                    if prev_m is None or mag > prev_m:
                        usgs_max_mag_by_date[ed] = mag

        # Precompute strictly t - 1 GDELT daily stream aligned to dates_sorted
        g_ev_cnt: list[float | None] = [None] * n_days
        g_ev_log: list[float | None] = [None] * n_days
        g_qc3: list[float | None] = [None] * n_days
        g_qc4: list[float | None] = [None] * n_days
        g_neg_gs_mean: list[float | None] = [None] * n_days
        g_neg_gs_p10: list[float | None] = [None] * n_days
        g_mat_ratio: list[float | None] = [None] * n_days
        g_missing: list[float] = [1.0] * n_days
        g_tone: list[float | None] = [None] * n_days
        g_uniq_dom: list[float | None] = [None] * n_days

        for i, d_obj in enumerate(date_objs):
            prev_d = (d_obj - timedelta(days=1)).isoformat()
            rec = gdelt_days.get(prev_d, {}).get(theater)
            if not rec or not bool(rec.get("zip_ok")):
                g_missing[i] = 1.0
                continue
            ec = int(rec.get("event_count", 0))
            qc3 = int(rec.get("qc3", 0))
            qc4 = int(rec.get("qc4", 0))
            g_missing[i] = 0.0
            g_ev_cnt[i] = float(ec)
            g_ev_log[i] = math.log1p(ec)
            g_qc3[i] = float(qc3)
            g_qc4[i] = float(qc4)
            gs_m = _safe_float(rec.get("goldstein_mean"))
            gs_p10 = _safe_float(rec.get("goldstein_p10"))
            g_neg_gs_mean[i] = (-gs_m) if gs_m is not None else None
            g_neg_gs_p10[i] = (-gs_p10) if gs_p10 is not None else None
            g_mat_ratio[i] = float(qc4 / max(1, qc3 + qc4))
            tc = int(rec.get("tone_count", 0))
            g_tone[i] = (float(rec.get("tone_sum", 0.0)) / tc) if tc > 0 else None
            g_uniq_dom[i] = float(int(rec.get("unique_domains", 0)))

        # Strictly causal trailing 30d z-scores (shifted already to t - 1!)
        g_neg_gs_z30 = [_zscore_trailing(g_neg_gs_mean, i, 30, min_obs=10) for i in range(n_days)]
        g_burst_z30 = [_zscore_trailing(g_ev_log, i, 30, min_obs=10) for i in range(n_days)]

        # Strictly causal forward-only stochastics (zero label leakage)
        bocpd_cp = _compute_causal_bocpd_cp(g_neg_gs_z30)
        bocpd_burst = _compute_causal_bocpd_cp(g_burst_z30)
        bocpd_max = [
            max(a, b) if (a is not None and b is not None) else (a if a is not None else b)
            for a, b in zip(bocpd_cp, bocpd_burst, strict=True)
        ]
        hmm_p_esc = _compute_causal_hmm_p_escalated(g_neg_gs_z30)
        hawkes_proxy = _compute_causal_hawkes_proxy(g_neg_gs_z30, g_mat_ratio)

        # RIPEstat t - 1 aligned series
        bgp_pct_series: list[float | None] = [None] * n_days
        for i, d_str in enumerate(dates_sorted):
            ri = bisect.bisect_left(ripe_dates, d_str) - 1
            if ri >= 0:
                bgp_pct_series[i] = ripe_drop_pct_list[ri]
        bgp_z30_series = [
            _zscore_trailing(bgp_pct_series, i, 30, min_obs=10) for i in range(n_days)
        ]

        onsets = onset_dates_by_theater[theater]
        bluffs = bluff_dates_by_theater[theater]

        # Right-censor binary onset targets past the last elapsed 00:00:00Z boundary.
        # Censors incomplete 1s as well as 0s to eliminate positive-selection bias.
        observed_through = date.fromisoformat(end_date)
        raw_24h = [
            1 if any(0 <= (o - d_obj).days < 1 for o in onsets) else 0 for d_obj in date_objs
        ]
        raw_72h = [
            1 if any(0 <= (o - d_obj).days < 3 for o in onsets) else 0 for d_obj in date_objs
        ]
        raw_7d = [
            1 if any(0 <= (o - d_obj).days < 7 for o in onsets) else 0 for d_obj in date_objs
        ]
        cens_24h = censor_labels(
            date_objs, raw_24h, horizon_days=1, observed_through=observed_through
        )
        cens_72h = censor_labels(
            date_objs, raw_72h, horizon_days=3, observed_through=observed_through
        )
        cens_7d = censor_labels(
            date_objs, raw_7d, horizon_days=7, observed_through=observed_through
        )

        for i, (d_str, d_obj) in enumerate(zip(dates_sorted, date_objs, strict=True)):
            prev_d = (d_obj - timedelta(days=1)).isoformat()
            # Labels (exact registry dates, zero synthetic events, right-censored past horizon)
            primary_onset = 1 if d_obj in onsets else 0
            onset_24h = cens_24h[i]
            onset_72h = cens_72h[i]
            onset_7d = cens_7d[i]
            in_refractory = any(1 <= (d_obj - o).days <= 7 for o in onsets)
            bluff_day = 1 if d_obj in bluffs else 0

            # USGS strictly t - 1 (prev 24h & prev 7d)
            if usgs_ok:
                usgs_24h: float | None = float(usgs_shallow_by_date.get(prev_d, 0))
                usgs_7d: float | None = float(
                    sum(
                        usgs_shallow_by_date.get((d_obj - timedelta(days=k)).isoformat(), 0)
                        for k in range(1, 8)
                    )
                )
                usgs_mag: float | None = usgs_max_mag_by_date.get(prev_d)
            else:
                usgs_24h = None
                usgs_7d = None
                usgs_mag = None

            m_wind, m_precip = meteo_by_date.get(prev_d, (None, None))
            ca = cross_asset.get(d_str, {})
            ft = fwd_targets.get(d_str, {})

            rows.append(
                {
                    "theater": theater,
                    "date": d_str,
                    "t_cutoff_utc": f"{d_str}T00:00:00Z",
                    "split": "DEV_WALKFORWARD" if d_str <= DEV_END_DATE else "SEALED_HOLDOUT_2026",
                    # Labels
                    "primary_registry_onset": primary_onset,
                    "onset_next_24h": onset_24h,
                    "onset_next_72h": onset_72h,
                    "onset_next_7d": onset_7d,
                    "in_refractory_7d": in_refractory,
                    "bluff_deescalation_day": bluff_day,
                    # Cross-asset features (10 locked + 3 ALFRED levels/rets)
                    "ovx_vix_ratio": ca.get("ovx_vix_ratio"),
                    "ovx_vix_z60": ca.get("ovx_vix_z60"),
                    "brent_wti_spread": ca.get("brent_wti_spread"),
                    "brent_wti_z60": ca.get("brent_wti_z60"),
                    "defense_vs_airlines_mom5": ca.get("defense_vs_airlines_mom5"),
                    "energy_vs_spy_mom5": ca.get("energy_vs_spy_mom5"),
                    "gold_vs_dgs10_resid": ca.get("gold_vs_dgs10_resid"),
                    "freight_vol_ratio": ca.get("freight_vol_ratio"),
                    "semis_rel_mom5": ca.get("semis_rel_mom5"),
                    "alfred_dgs10_chg20": ca.get("alfred_dgs10_chg20"),
                    "alfred_dgs10_level": ca.get("alfred_dgs10_level"),
                    "alfred_brent_ret_5d": ca.get("alfred_brent_ret_5d"),
                    "alfred_vix_level": ca.get("alfred_vix_level"),
                    # GDELT CAMEO daily features (strictly t - 1 12Z)
                    "gdelt_event_count": g_ev_cnt[i],
                    "gdelt_qc3_count": g_qc3[i],
                    "gdelt_qc4_count": g_qc4[i],
                    "gdelt_event_burst_z30": g_burst_z30[i],
                    "neg_goldstein_mean": g_neg_gs_mean[i],
                    "neg_goldstein_z30": g_neg_gs_z30[i],
                    "neg_goldstein_p10_tail": g_neg_gs_p10[i],
                    "material_conflict_ratio": g_mat_ratio[i],
                    "gdelt_missing_flag": g_missing[i],
                    "gdelt_tone_mean": g_tone[i],
                    "gdelt_unique_domains": g_uniq_dom[i],
                    # Multi-domain physical residuals (strictly t - 1)
                    "wiki_burst_z30": wiki_cache[theater].get(prev_d),
                    "bgp_pfx_pct": bgp_pct_series[i],
                    "bgp_pfx_drop_z30": bgp_z30_series[i],
                    "usgs_shallow_count_prev24h": usgs_24h,
                    "usgs_shallow_count_prev7d": usgs_7d,
                    "usgs_max_mag_prev24h": usgs_mag,
                    "kp_max_prev24h": kp_prev24h.get(d_str),
                    "novel_hotspot_h3_log": firms_event_map.get((theater, d_str)),
                    "s1_tail_contrast_db": s1_event_map.get((theater, d_str)),
                    # Causal forward-only stochastics
                    "bocpd_cp_prob": bocpd_max[i],
                    "hawkes_intensity_proxy": hawkes_proxy[i],
                    "hmm_p_escalated": hmm_p_esc[i],
                    # Diagnostics ONLY (EXCLUDED from model whitelists!)
                    "open_meteo_wind_max_diag": m_wind,
                    "open_meteo_precip_sum_diag": m_precip,
                    # Strictly forward 5d market targets
                    "ovx_expansion_5d": ft.get("ovx_expansion_5d"),
                    "ttf_ng_vol_expansion_5d": ft.get("ttf_ng_vol_expansion_5d"),
                    "bdry_stress_5d": ft.get("bdry_stress_5d"),
                    "bdry_vol_ratio_5d": ft.get("bdry_vol_ratio_5d"),
                    "chokepoint_spread_5d": ft.get("chokepoint_spread_5d"),
                    "brent_wti_spread_chg_5d": ft.get("brent_wti_spread_chg_5d"),
                    "semis_capex_excess_5d": ft.get("semis_capex_excess_5d"),
                }
            )

    # Write Parquet with explicit clean Arrow schema
    table = pa.Table.from_pylist(rows)
    out_parquet.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, out_parquet, compression="zstd")

    # Compute honest summary statistics
    dev_rows = [r for r in rows if r["split"] == "DEV_WALKFORWARD"]
    holdout_rows = [r for r in rows if r["split"] == "SEALED_HOLDOUT_2026"]
    non_ref_rows = [r for r in rows if not r["in_refractory_7d"]]

    prevalence_by_theater: dict[str, dict[str, Any]] = {}
    for theater in THEATER_ORDER:
        t_rows = [r for r in non_ref_rows if r["theater"] == theater]
        t_all = [r for r in rows if r["theater"] == theater]
        prevalence_by_theater[theater] = {
            "n_rows": len(t_all),
            "n_non_refractory": len(t_rows),
            "n_primary_onsets": sum(int(r["primary_registry_onset"]) for r in t_all),
            "n_bluff_days": sum(int(r["bluff_deescalation_day"]) for r in t_all),
            "pi_24h": round(
                sum(int(r["onset_next_24h"]) for r in t_rows if r["onset_next_24h"] is not None)
                / max(1, sum(1 for r in t_rows if r["onset_next_24h"] is not None)),
                6,
            ),
            "pi_72h": round(
                sum(int(r["onset_next_72h"]) for r in t_rows if r["onset_next_72h"] is not None)
                / max(1, sum(1 for r in t_rows if r["onset_next_72h"] is not None)),
                6,
            ),
            "pi_7d": round(
                sum(int(r["onset_next_7d"]) for r in t_rows if r["onset_next_7d"] is not None)
                / max(1, sum(1 for r in t_rows if r["onset_next_7d"] is not None)),
                6,
            ),
        }

    meta_cols = {
        "theater", "date", "t_cutoff_utc", "split",
        "primary_registry_onset", "onset_next_24h", "onset_next_72h",
        "onset_next_7d", "in_refractory_7d", "bluff_deescalation_day",
    }
    feature_coverage_pct: dict[str, float] = {}
    for col in table.column_names:
        if col in meta_cols:
            continue
        vals = table[col].to_pylist()
        non_null = sum(v is not None for v in vals)
        feature_coverage_pct[col] = round(100.0 * non_null / max(1, len(vals)), 2)

    summary: dict[str, Any] = {
        "built_at": _now_iso(),
        "start_date": start_date,
        "end_date": end_date,
        "n_theaters": len(THEATER_ORDER),
        "n_days": n_days,
        "n_rows": len(rows),
        "n_dev_walkforward_rows": len(dev_rows),
        "n_sealed_holdout_2026_rows": len(holdout_rows),
        "n_primary_onsets": sum(int(r["primary_registry_onset"]) for r in rows),
        "n_bluff_deescalation_days": sum(int(r["bluff_deescalation_day"]) for r in rows),
        "n_refractory_7d_rows": sum(1 for r in rows if r["in_refractory_7d"]),
        "highsnr_module_status": highsnr_status,
        "asymmetric_event_only_features": ["novel_hotspot_h3_log"],
        "asymmetric_feature_note": (
            "novel_hotspot_h3_log is populated strictly on registry event dates (0.57% "
            "coverage) and MUST be excluded from continuous-panel AUC claims until "
            "background non-event days are populated symmetrically."
        ),
        "prevalence_by_theater": prevalence_by_theater,
        "feature_coverage_pct": feature_coverage_pct,
        "out_parquet": str(out_parquet),
    }
    _write_json(out_summary, summary)
    return table
