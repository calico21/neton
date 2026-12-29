"""Polite, resumable, disk-cached historical archive fetcher (2020-2026).

All timestamps are strictly timezone-aware UTC and gated so retrospective caches
only retain observations with ``event_time <= t0_utc``. Every cached payload is
tagged ``backfill_mode = "RETROSPECTIVE_WARMUP"``. Secret-bearing URLs (such as
NASA FIRMS ``FIRMS_MAP_KEY`` paths) are NEVER logged, printed, or stored — only
redacted URIs produced by ``pipeline.bronze.sanitize_uri``.
"""

from __future__ import annotations

import csv
import io
import json
import math
import os
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx

from collectors.gdelt import GDELT_EXPECTED_COLS
from pipeline.bronze import sanitize_uri
from pipeline.signals.connectors._common import USER_AGENT, load_dotenv_if_present
from pipeline.verdict import format_gdelt_narrative

DEFAULT_REGISTRY_PATH = Path(__file__).resolve().parent / "events_registry_2020_2026.json"
DEFAULT_CORPUS_DIR = Path("data/corpus_2020_2026")
DEFAULT_CACHE_DIR = DEFAULT_CORPUS_DIR / "cache"
V2026_GDELT_CACHE_DIR = Path("data/backtests/historical_2026/cache")
V2026_V3_CACHE_DIR = Path("data/backtests/historical_2026/cache_v3")

YAHOO_SYMBOLS: tuple[str, ...] = (
    "BZ=F",
    "CL=F",
    "NG=F",
    "TTF=F",
    "GC=F",
    "^VIX",
    "^OVX",
    "SMH",
    "NVDA",
    "TSM",
    "ASML",
    "XLE",
    "ITA",
    "BDRY",
    "JETS",
    "SPY",
    "QQQ",
)

ALFRED_SERIES: tuple[str, ...] = ("DCOILBRENTEU", "DGS10", "VIXCLS")
BACKFILL_TAG = "RETROSPECTIVE_WARMUP"

GDELT_HTTP_BASE = "http://data.gdeltproject.org/gdeltv2"
YAHOO_CHART_BASE = "https://query1.finance.yahoo.com/v8/finance/chart"
ALFRED_CSV_URL = "https://alfred.stlouisfed.org/graph/alfredgraph.csv"
GFZ_KP_URL = "https://kp.gfz-potsdam.de/app/files/Kp_ap_Ap_SN_F107_since_1932.txt"
RIPESTAT_URL = "https://stat.ripe.net/data/country-routing-stats/data.json"
IODA_SIGNALS_URL = "https://api.ioda.inetintel.cc.gatech.edu/v2/signals/raw/country"
USGS_QUERY_URL = "https://earthquake.usgs.gov/fdsnws/event/1/query"
OPEN_METEO_ARCHIVE_URL = "https://archive-api.open-meteo.com/v1/archive"
CDSE_ODATA_URL = "https://catalogue.dataspace.copernicus.eu/odata/v1/Products"
FIRMS_API_BASE = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"

# Representative balanced FIRMS sample (10 pos + 10 neg across all 6 theaters)
DEFAULT_FIRMS_SAMPLE_IDS: tuple[str, ...] = (
    "me_2020_01_al_asad_missile",
    "me_2024_04_iran_salvo_1",
    "me_2024_10_iran_salvo_2",
    "me_2025_06_israel_iran_war",
    "rs_2024_01_prosperity_guardian_strikes",
    "ee_2022_02_ukraine_invasion",
    "ee_2024_08_kursk_incursion",
    "tw_2022_08_pelosi_live_fire",
    "la_2025_12_venezuela_tanker_seizure",
    "ba_2022_09_nord_stream_sabotage",
    "me_2020_01_deescalation_speech",
    "me_2024_04_iran_retaliation_hold",
    "me_2024_08_doha_ceasefire_deadline",
    "me_2025_04_muscat_nuclear_talks",
    "rs_2024_01_red_sea_escort_pause",
    "ee_2022_01_geneva_talks_week",
    "ee_2022_07_grain_deal_signed",
    "tw_2022_07_xi_biden_call",
    "la_2023_12_argyle_declaration",
    "ba_2024_03_sweden_nato_accession",
)

# Compact CDSE Sentinel-1 OData catalogue sample (8 pos + 8 neg across theaters)
DEFAULT_CDSE_SAMPLE_IDS: tuple[str, ...] = (
    "me_2024_04_iran_salvo_1",
    "me_2025_06_israel_iran_war",
    "rs_2021_03_ever_given_suez",
    "rs_2023_12_red_sea_reroute",
    "ee_2022_02_ukraine_invasion",
    "tw_2024_05_joint_sword_2024a",
    "ba_2022_09_nord_stream_sabotage",
    "strike_04_iran_tunb_july15",
    "me_2024_04_iran_retaliation_hold",
    "me_2025_04_muscat_nuclear_talks",
    "rs_2021_03_suez_reopened",
    "rs_2024_01_red_sea_escort_pause",
    "ee_2022_01_geneva_talks_week",
    "tw_2024_01_taiwan_election_calm",
    "ba_2024_03_sweden_nato_accession",
    "false_02_kharg_deadline_apr06",
)


def parse_utc(ts: str) -> datetime:
    """Parse ISO-8601 string into timezone-aware UTC datetime."""
    s = ts.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _now_iso() -> str:
    return datetime.now(UTC).isoformat()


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


def _bbox_center(bbox: list[float]) -> tuple[float, float]:
    lon = 0.5 * (float(bbox[0]) + float(bbox[2]))
    lat = 0.5 * (float(bbox[1]) + float(bbox[3]))
    return lat, lon


def _floor_15m(dt: datetime) -> datetime:
    d = dt.astimezone(UTC)
    return d.replace(minute=(d.minute // 15) * 15, second=0, microsecond=0)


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


def _parse_dateadded(raw: str) -> datetime | None:
    s = raw.strip()
    if len(s) != 14 or not s.isdigit():
        return None
    try:
        return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _parse_sqldate(raw: str) -> datetime | None:
    s = raw.strip()
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        return datetime.strptime(s, "%Y%m%d").replace(tzinfo=UTC)
    except ValueError:
        return None


def _safe_error(exc: Exception) -> str:
    return type(exc).__name__


def _redact_firms_uri(bbox_str: str, days: int, date_str: str, product: str) -> str:
    return sanitize_uri(
        f"{FIRMS_API_BASE}/REDACTED/{product}/{bbox_str}/{days}/{date_str}"
    )


def load_events_registry(path: Path = DEFAULT_REGISTRY_PATH) -> list[dict[str, Any]]:
    """Load and validate the 2020-2026 event registry JSON."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    events_raw = raw.get("events", [])
    if not isinstance(events_raw, list):
        raise ValueError(f"Registry {path} missing 'events' list")
    events: list[dict[str, Any]] = []
    for item in events_raw:
        if not isinstance(item, dict):
            continue
        if "event_id" not in item or "t0_utc" not in item or "label" not in item:
            raise ValueError(f"Registry record missing required fields: {item.get('name')}")
        events.append(item)
    return events


def _http_headers() -> dict[str, str]:
    return {"User-Agent": USER_AGENT}


def fetch_yahoo_bulk(
    symbols: tuple[str, ...] = YAHOO_SYMBOLS,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    start_utc: datetime = datetime(2019, 11, 1, tzinfo=UTC),
    end_utc: datetime = datetime(2026, 12, 29, 23, 59, tzinfo=UTC),
    timeout_s: float = 20.0,
    force: bool = False,
) -> dict[str, Any]:
    """Bulk-fetch Yahoo Finance daily OHLC bars (17 HTTP requests total, cached)."""
    out_path = cache_dir / "market" / "yahoo_daily.json"
    if not force:
        cached = _read_json(out_path)
        if cached and cached.get("status") == "OBSERVED":
            return cached

    p1 = int(start_utc.timestamp())
    p2 = int(end_utc.timestamp())
    series_map: dict[str, list[dict[str, Any]]] = {}
    errors: dict[str, str] = {}

    with httpx.Client(timeout=timeout_s, headers=_http_headers(), follow_redirects=True) as client:
        for sym in symbols:
            url = f"{YAHOO_CHART_BASE}/{sym}"
            try:
                resp = client.get(url, params={"period1": p1, "period2": p2, "interval": "1d"})
                if resp.status_code != 200:
                    errors[sym] = f"http_{resp.status_code}"
                    continue
                payload = resp.json()
                results = payload.get("chart", {}).get("result") or []
                if not results:
                    errors[sym] = "empty_result"
                    continue
                res0 = results[0]
                stamps = res0.get("timestamp") or []
                quote = (res0.get("indicators", {}).get("quote") or [{}])[0]
                closes = quote.get("close") or []
                opens = quote.get("open") or []
                highs = quote.get("high") or []
                lows = quote.get("low") or []
                vols = quote.get("volume") or []
                adj_list = res0.get("indicators", {}).get("adjclose") or []
                adjcloses = adj_list[0].get("adjclose", []) if adj_list else []
                bars: list[dict[str, Any]] = []
                for idx, ts_val in enumerate(stamps):
                    c = closes[idx] if idx < len(closes) else None
                    if c is None or not math.isfinite(float(c)):
                        continue
                    dt = datetime.fromtimestamp(int(ts_val), tz=UTC)
                    ac = (
                        adjcloses[idx]
                        if idx < len(adjcloses) and adjcloses[idx] is not None
                        else c
                    )
                    o_val = (
                        float(opens[idx])
                        if idx < len(opens) and opens[idx] is not None
                        else float(c)
                    )
                    h_val = (
                        float(highs[idx])
                        if idx < len(highs) and highs[idx] is not None
                        else float(c)
                    )
                    l_val = (
                        float(lows[idx])
                        if idx < len(lows) and lows[idx] is not None
                        else float(c)
                    )
                    v_val = (
                        int(vols[idx])
                        if idx < len(vols) and vols[idx] is not None
                        else 0
                    )
                    bars.append(
                        {
                            "date": dt.strftime("%Y-%m-%d"),
                            "ts_utc": dt.isoformat(),
                            "open": o_val,
                            "high": h_val,
                            "low": l_val,
                            "close": float(c),
                            "adjclose": float(ac),
                            "volume": v_val,
                        }
                    )
                if bars:
                    series_map[sym] = bars
                else:
                    errors[sym] = "no_valid_bars"
            except Exception as exc:
                errors[sym] = _safe_error(exc)

    if len(series_map) >= len(symbols) - 2:
        status = "OBSERVED"
    elif series_map:
        status = "DEGRADED"
    else:
        status = "MISSING_HISTORICAL"
    out: dict[str, Any] = {
        "source": "yahoo_finance_chart_1d",
        "backfill_mode": BACKFILL_TAG,
        "fetched_at": _now_iso(),
        "status": status,
        "symbols_ok": len(series_map),
        "symbols_requested": len(symbols),
        "errors": errors,
        "series": series_map,
    }
    _write_json(out_path, out)
    return out


def fetch_gfz_kp(
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    min_year: int = 2019,
    timeout_s: float = 25.0,
    force: bool = False,
) -> dict[str, Any]:
    """Download GFZ Potsdam historical 3-hourly Kp index (cached once)."""
    out_path = cache_dir / "kp" / "gfz_kp_2020_2026.json"
    if not force:
        cached = _read_json(out_path)
        if cached and cached.get("status") == "OBSERVED":
            return cached

    rows: list[list[Any]] = []
    err: str | None = None
    try:
        resp = httpx.get(
            GFZ_KP_URL, timeout=timeout_s, headers=_http_headers(), follow_redirects=True
        )
        if resp.status_code != 200:
            err = f"http_{resp.status_code}"
        else:
            for line in resp.text.splitlines():
                if not line or line.startswith("#") or line.startswith("<"):
                    continue
                parts = line.split()
                if len(parts) < 15:
                    continue
                try:
                    year, month, day = int(parts[0]), int(parts[1]), int(parts[2])
                except ValueError:
                    continue
                if year < min_year:
                    continue
                base_dt = datetime(year, month, day, tzinfo=UTC)
                for slot in range(8):
                    try:
                        kp_val = float(parts[7 + slot])
                    except ValueError:
                        continue
                    if kp_val < 0.0:
                        continue
                    bin_start = base_dt + timedelta(hours=3 * slot)
                    rows.append([bin_start.isoformat(), kp_val])
    except Exception as exc:
        err = _safe_error(exc)

    status = "OBSERVED" if rows else "MISSING_HISTORICAL"
    out: dict[str, Any] = {
        "source": "gfz_potsdam_kp_since_1932",
        "backfill_mode": BACKFILL_TAG,
        "fetched_at": _now_iso(),
        "status": status,
        "error": err,
        "bin_hours": 3,
        "rows": rows,
    }
    _write_json(out_path, out)
    return out


def fetch_alfred_vintage(
    series_id: str,
    vintage_date: str,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    timeout_s: float = 25.0,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch ALFRED archival vintage CSV strictly as known on ``vintage_date``."""
    out_path = cache_dir / "alfred" / f"{series_id}_{vintage_date}.json"
    if not force:
        cached = _read_json(out_path)
        if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
            return cached

    obs: list[list[Any]] = []
    err: str | None = None
    try:
        resp = httpx.get(
            ALFRED_CSV_URL,
            params={"id": series_id, "vintage_date": vintage_date},
            timeout=timeout_s,
            headers=_http_headers(),
            follow_redirects=True,
        )
        if resp.status_code != 200:
            err = f"http_{resp.status_code}"
        else:
            reader = csv.reader(io.StringIO(resp.text))
            header = next(reader, None)
            if not header or len(header) < 2:
                err = "bad_csv_header"
            else:
                # Retain last 60 calendar days up to vintage_date for compact baseline stats
                v_dt = datetime.strptime(vintage_date, "%Y-%m-%d").replace(tzinfo=UTC)
                cutoff = (v_dt - timedelta(days=90)).strftime("%Y-%m-%d")
                for row in reader:
                    if len(row) < 2:
                        continue
                    d_str, val_str = row[0].strip(), row[1].strip()
                    if not d_str or d_str > vintage_date or d_str < cutoff:
                        continue
                    val = _opt_float(val_str)
                    if val is None:
                        continue
                    obs.append([d_str, val])
    except Exception as exc:
        err = _safe_error(exc)

    status = "OBSERVED" if obs else "MISSING_HISTORICAL"
    out: dict[str, Any] = {
        "source": "fred_alfred_vintage",
        "series_id": series_id,
        "vintage_date": vintage_date,
        "backfill_mode": BACKFILL_TAG,
        "fetched_at": _now_iso(),
        "status": status,
        "error": err,
        "observations": obs,
    }
    _write_json(out_path, out)
    return out


def fetch_ripestat_stats(
    cc: str,
    event_id: str,
    t0_utc: datetime,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    timeout_s: float = 20.0,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch RIPEstat country routing stats over ``[T0-14d, T0]`` (reuses v3 cache)."""
    out_path = cache_dir / "ripestat" / f"{event_id}.json"
    if not force:
        cached = _read_json(out_path)
        if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
            return cached

    t0_iso = t0_utc.astimezone(UTC).isoformat()
    v3_path = V2026_V3_CACHE_DIR / f"{event_id}.json"
    v3 = _read_json(v3_path)
    if v3 and isinstance(v3.get("bgp_stats"), list):
        filtered = [
            r
            for r in v3["bgp_stats"]
            if r.get("stats_date") and parse_utc(str(r["stats_date"])) <= t0_utc
        ]
        if filtered:
            out_v3: dict[str, Any] = {
                "source": "ripestat_country_routing_stats",
                "reused_from": str(v3_path),
                "country_code": cc,
                "event_id": event_id,
                "t0_utc": t0_iso,
                "backfill_mode": BACKFILL_TAG,
                "fetched_at": str(v3.get("fetched_at") or _now_iso()),
                "status": "OBSERVED",
                "error": None,
                "stats": filtered,
            }
            _write_json(out_path, out_v3)
            return out_v3

    start_utc = t0_utc - timedelta(days=14)
    stats: list[dict[str, Any]] = []
    err: str | None = None
    try:
        resp = httpx.get(
            RIPESTAT_URL,
            params={
                "resource": cc.upper(),
                "starttime": start_utc.strftime("%Y-%m-%dT%H:%M:%S"),
                "endtime": t0_utc.strftime("%Y-%m-%dT%H:%M:%S"),
            },
            timeout=timeout_s,
            headers=_http_headers(),
            follow_redirects=True,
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
                row_dt = parse_utc(str(sd))
                if row_dt > t0_utc:
                    continue
                stats.append(
                    {
                        "stats_date": row_dt.isoformat(),
                        "v4_prefixes_ris": row.get("v4_prefixes_ris"),
                        "v6_prefixes_ris": row.get("v6_prefixes_ris"),
                        "asns_ris": row.get("asns_ris"),
                    }
                )
    except Exception as exc:
        err = _safe_error(exc)

    status = "OBSERVED" if stats else "MISSING_HISTORICAL"
    out = {
        "source": "ripestat_country_routing_stats",
        "country_code": cc.upper(),
        "event_id": event_id,
        "t0_utc": t0_iso,
        "backfill_mode": BACKFILL_TAG,
        "fetched_at": _now_iso(),
        "status": status,
        "error": err,
        "stats": stats,
    }
    _write_json(out_path, out)
    return out


def fetch_ioda_signals(
    cc: str,
    event_id: str,
    t0_utc: datetime,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    timeout_s: float = 20.0,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch IODA v2 raw outage signals over ``[T0-14d, T0]``."""
    out_path = cache_dir / "ioda" / f"{event_id}.json"
    if not force:
        cached = _read_json(out_path)
        if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
            return cached

    start_utc = t0_utc - timedelta(days=14)
    from_ts = int(start_utc.timestamp())
    until_ts = int(t0_utc.timestamp())
    compact_series: dict[str, dict[str, Any]] = {}
    err: str | None = None
    try:
        resp = httpx.get(
            f"{IODA_SIGNALS_URL}/{cc.upper()}",
            params={"from": from_ts, "until": until_ts},
            timeout=timeout_s,
            headers=_http_headers(),
            follow_redirects=True,
        )
        if resp.status_code != 200:
            err = f"http_{resp.status_code}"
        else:
            data = resp.json().get("data") or []
            if data and isinstance(data[0], list):
                for item in data[0]:
                    if not isinstance(item, dict):
                        continue
                    ds = str(item.get("datasource") or "")
                    if ds not in {"bgp", "ping-slash24", "merit-nt", "gtr-norm"}:
                        continue
                    step = int(item.get("step") or 300)
                    item_from = int(item.get("from") or from_ts)
                    values = item.get("values") or []
                    # Downsample to hourly buckets for compact disk cache, strictly <= t0_utc
                    bucket_sec = 3600
                    buckets: dict[int, list[float]] = {}
                    for i, v in enumerate(values):
                        ts_i = item_from + i * step
                        if ts_i > until_ts or v is None:
                            continue
                        try:
                            fv = float(v)
                        except (TypeError, ValueError):
                            continue
                        if not math.isfinite(fv):
                            continue
                        bk = (ts_i // bucket_sec) * bucket_sec
                        buckets.setdefault(bk, []).append(fv)
                    hourly = [
                        [datetime.fromtimestamp(bk, tz=UTC).isoformat(), sum(vs) / len(vs)]
                        for bk, vs in sorted(buckets.items())
                    ]
                    if hourly:
                        compact_series[ds] = {"step_s": bucket_sec, "hourly": hourly}
    except Exception as exc:
        err = _safe_error(exc)

    status = "OBSERVED" if compact_series else "MISSING_HISTORICAL"
    out: dict[str, Any] = {
        "source": "ioda_v2_signals",
        "country_code": cc.upper(),
        "event_id": event_id,
        "t0_utc": t0_utc.astimezone(UTC).isoformat(),
        "backfill_mode": BACKFILL_TAG,
        "fetched_at": _now_iso(),
        "status": status,
        "error": err,
        "series": compact_series,
    }
    _write_json(out_path, out)
    return out


def fetch_usgs_seismic(
    bbox: list[float],
    event_id: str,
    t0_utc: datetime,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    min_mag: float = 1.5,
    timeout_s: float = 20.0,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch USGS FDSN seismic events over ``[T0-14d, T0]`` (reuses v3 cache)."""
    out_path = cache_dir / "usgs" / f"{event_id}.json"
    if not force:
        cached = _read_json(out_path)
        if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
            return cached

    t0_iso = t0_utc.astimezone(UTC).isoformat()
    v3_path = V2026_V3_CACHE_DIR / f"{event_id}.json"
    v3 = _read_json(v3_path)
    if v3 and isinstance(v3.get("seismic_events"), list):
        kept_v3 = [
            ev
            for ev in v3["seismic_events"]
            if ev.get("event_time") and parse_utc(str(ev["event_time"])) <= t0_utc
        ]
        out_v3: dict[str, Any] = {
            "source": "usgs_fdsn_geojson",
            "reused_from": str(v3_path),
            "event_id": event_id,
            "t0_utc": t0_iso,
            "backfill_mode": BACKFILL_TAG,
            "fetched_at": str(v3.get("fetched_at") or _now_iso()),
            "status": "OBSERVED",
            "error": None,
            "events": kept_v3,
        }
        _write_json(out_path, out_v3)
        return out_v3

    start_utc = t0_utc - timedelta(days=14)
    events: list[dict[str, Any]] = []
    err: str | None = None
    ok = False
    try:
        resp = httpx.get(
            USGS_QUERY_URL,
            params={
                "format": "geojson",
                "starttime": start_utc.strftime("%Y-%m-%dT%H:%M:%S"),
                "endtime": t0_utc.strftime("%Y-%m-%dT%H:%M:%S"),
                "minlongitude": float(bbox[0]),
                "minlatitude": float(bbox[1]),
                "maxlongitude": float(bbox[2]),
                "maxlatitude": float(bbox[3]),
                "minmagnitude": min_mag,
                "limit": 500,
            },
            timeout=timeout_s,
            headers=_http_headers(),
            follow_redirects=True,
        )
        if resp.status_code != 200:
            err = f"http_{resp.status_code}"
        else:
            ok = True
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
                if ev_dt > t0_utc:
                    continue
                events.append(
                    {
                        "id": f"usgs:{ft.get('id')}",
                        "event_time": ev_dt.isoformat(),
                        "mag": props.get("mag"),
                        "depth_km": coords[2] if len(coords) > 2 else None,
                        "lat": coords[1] if len(coords) > 1 else None,
                        "lon": coords[0] if len(coords) > 0 else None,
                        "place": props.get("place"),
                        "event_type": props.get("type") or "earthquake",
                    }
                )
    except Exception as exc:
        err = _safe_error(exc)

    status = "OBSERVED" if ok else "MISSING_HISTORICAL"
    out = {
        "source": "usgs_fdsn_geojson",
        "event_id": event_id,
        "t0_utc": t0_iso,
        "backfill_mode": BACKFILL_TAG,
        "fetched_at": _now_iso(),
        "status": status,
        "error": err,
        "events": events,
    }
    _write_json(out_path, out)
    return out


def fetch_open_meteo_archive(
    bbox: list[float],
    event_id: str,
    t0_utc: datetime,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    timeout_s: float = 20.0,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch Open-Meteo Archive daily wind & precip for AOI center over ``[T0-7d, T0]``."""
    out_path = cache_dir / "weather" / f"{event_id}.json"
    if not force:
        cached = _read_json(out_path)
        if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
            return cached

    lat, lon = _bbox_center(bbox)
    end_dt = min(t0_utc, datetime.now(UTC) - timedelta(days=2))
    start_dt = end_dt - timedelta(days=7)
    daily_rows: list[dict[str, Any]] = []
    err: str | None = None
    try:
        resp = httpx.get(
            OPEN_METEO_ARCHIVE_URL,
            params={
                "latitude": round(lat, 3),
                "longitude": round(lon, 3),
                "start_date": start_dt.strftime("%Y-%m-%d"),
                "end_date": end_dt.strftime("%Y-%m-%d"),
                "daily": "wind_speed_10m_max,precipitation_sum",
                "timezone": "UTC",
            },
            timeout=timeout_s,
            headers=_http_headers(),
            follow_redirects=True,
        )
        if resp.status_code != 200:
            err = f"http_{resp.status_code}"
        else:
            daily = resp.json().get("daily") or {}
            times = daily.get("time") or []
            winds = daily.get("wind_speed_10m_max") or []
            precips = daily.get("precipitation_sum") or []
            t0_date = t0_utc.strftime("%Y-%m-%d")
            for idx, d_str in enumerate(times):
                if str(d_str) > t0_date:
                    continue
                daily_rows.append(
                    {
                        "date": str(d_str),
                        "wind_speed_10m_max": winds[idx] if idx < len(winds) else None,
                        "precipitation_sum": precips[idx] if idx < len(precips) else None,
                    }
                )
    except Exception as exc:
        err = _safe_error(exc)

    status = "OBSERVED" if daily_rows else "MISSING_HISTORICAL"
    out: dict[str, Any] = {
        "source": "open_meteo_archive_daily",
        "event_id": event_id,
        "t0_utc": t0_utc.astimezone(UTC).isoformat(),
        "lat": round(lat, 3),
        "lon": round(lon, 3),
        "backfill_mode": BACKFILL_TAG,
        "fetched_at": _now_iso(),
        "status": status,
        "error": err,
        "daily": daily_rows,
    }
    _write_json(out_path, out)
    return out


def fetch_firms_viirs_sample(
    events: list[dict[str, Any]],
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    sample_ids: tuple[str, ...] = DEFAULT_FIRMS_SAMPLE_IDS,
    max_events: int = 20,
    timeout_s: float = 25.0,
    force: bool = False,
) -> dict[str, int]:
    """Fetch NASA FIRMS VIIRS SP thermal anomalies for a bounded sample (<= 20 episodes).

    Strictly loads ``FIRMS_MAP_KEY`` via ``load_dotenv_if_present()`` and NEVER logs,
    prints, or stores the key or any secret-bearing URL.
    """
    load_dotenv_if_present()
    map_key = os.environ.get("FIRMS_MAP_KEY", "").strip()
    by_id = {str(e["event_id"]): e for e in events}
    selected = [by_id[eid] for eid in sample_ids if eid in by_id][:max_events]
    counts = {"observed": 0, "missing": 0, "skipped_no_key": 0}

    for ev in selected:
        eid = str(ev["event_id"])
        out_path = cache_dir / "firms" / f"{eid}.json"
        if not force:
            cached = _read_json(out_path)
            if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
                if cached.get("status") == "OBSERVED":
                    counts["observed"] += 1
                else:
                    counts["missing"] += 1
                continue

        t0 = parse_utc(str(ev["t0_utc"]))
        if not map_key:
            _write_json(
                out_path,
                {
                    "source": "nasa_firms_viirs_snpp_sp",
                    "event_id": eid,
                    "t0_utc": t0.isoformat(),
                    "backfill_mode": BACKFILL_TAG,
                    "fetched_at": _now_iso(),
                    "status": "MISSING_HISTORICAL",
                    "error": "firms_map_key_unset",
                    "baseline_frps": [],
                    "recent_frps": [],
                },
            )
            counts["skipped_no_key"] += 1
            continue

        # Clamp oversized bounding boxes around center so FIRMS responses stay compact
        raw_bbox = [float(x) for x in ev["bbox"]]
        lat_c, lon_c = _bbox_center(raw_bbox)
        w = min(float(raw_bbox[2]) - float(raw_bbox[0]), 8.0)
        h = min(float(raw_bbox[3]) - float(raw_bbox[1]), 6.0)
        bbox_str = f"{lon_c - w/2:.2f},{lat_c - h/2:.2f},{lon_c + w/2:.2f},{lat_c + h/2:.2f}"

        product = "VIIRS_SNPP_SP"
        start_base = (t0 - timedelta(days=10)).strftime("%Y-%m-%d")
        start_recent = (t0 - timedelta(days=5)).strftime("%Y-%m-%d")
        t0_date_str = t0.strftime("%Y-%m-%d")
        t0_hhmm = t0.hour * 100 + t0.minute

        def _pull_window(
            date_str: str,
            days: int,
            *,
            prod: str = product,
            bb: str = bbox_str,
            cut_d: str = t0_date_str,
            cut_hm: int = t0_hhmm,
        ) -> tuple[bool, list[tuple[str, int, float]], str | None]:
            try:
                url = f"{FIRMS_API_BASE}/{map_key}/{prod}/{bb}/{days}/{date_str}"
                resp = httpx.get(url, timeout=timeout_s, headers=_http_headers())
                if resp.status_code != 200:
                    return False, [], f"http_{resp.status_code}"
                if "Invalid MAP_KEY" in resp.text:
                    return False, [], "invalid_map_key"
                rows: list[tuple[str, int, float]] = []
                reader = csv.DictReader(io.StringIO(resp.text))
                for r in reader:
                    ad = str(r.get("acq_date") or "").strip()
                    at_raw = str(r.get("acq_time") or "0").strip()
                    frp = _opt_float(str(r.get("frp") or ""))
                    if not ad or frp is None:
                        continue
                    try:
                        at_int = int(at_raw)
                    except ValueError:
                        at_int = 0
                    if ad > cut_d or (ad == cut_d and at_int > cut_hm):
                        continue
                    rows.append((ad, at_int, frp))
                return True, rows, None
            except Exception as exc:
                return False, [], _safe_error(exc)

        ok_b, rows_b, err_b = _pull_window(start_base, 5)
        ok_r, rows_r, err_r = _pull_window(start_recent, 5)
        ok = ok_b and ok_r
        err = err_b or err_r
        status = "OBSERVED" if ok else "MISSING_HISTORICAL"
        base_daily: dict[str, list[float]] = {}
        for ad, _, frp in rows_b:
            base_daily.setdefault(ad, []).append(frp)
        recent_daily: dict[str, list[float]] = {}
        for ad, _, frp in rows_r:
            recent_daily.setdefault(ad, []).append(frp)

        _write_json(
            out_path,
            {
                "source": "nasa_firms_viirs_snpp_sp",
                "redacted_uri": _redact_firms_uri(bbox_str, 5, start_recent, product),
                "event_id": eid,
                "t0_utc": t0.isoformat(),
                "backfill_mode": BACKFILL_TAG,
                "fetched_at": _now_iso(),
                "status": status,
                "error": err,
                "baseline_count": len(rows_b),
                "recent_count": len(rows_r),
                "baseline_frp_sum": round(sum(x[2] for x in rows_b), 3),
                "recent_frp_sum": round(sum(x[2] for x in rows_r), 3),
                "baseline_daily_counts": {k: len(v) for k, v in sorted(base_daily.items())},
                "recent_daily_counts": {k: len(v) for k, v in sorted(recent_daily.items())},
                "baseline_daily_frp": {k: round(sum(v), 3) for k, v in sorted(base_daily.items())},
                "recent_daily_frp": {k: round(sum(v), 3) for k, v in sorted(recent_daily.items())},
            },
        )
        if status == "OBSERVED":
            counts["observed"] += 1
        else:
            counts["missing"] += 1
    return counts


def fetch_cdse_s1_sample(
    events: list[dict[str, Any]],
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    sample_ids: tuple[str, ...] = DEFAULT_CDSE_SAMPLE_IDS,
    max_events: int = 16,
    timeout_s: float = 20.0,
    force: bool = False,
) -> dict[str, int]:
    """Query public CDSE OData catalogue for Sentinel-1 GRD scene metadata (no SLC downloads)."""
    by_id = {str(e["event_id"]): e for e in events}
    selected = [by_id[eid] for eid in sample_ids if eid in by_id][:max_events]
    counts = {"observed": 0, "missing": 0}

    with httpx.Client(timeout=timeout_s, headers=_http_headers(), follow_redirects=True) as client:
        for ev in selected:
            eid = str(ev["event_id"])
            out_path = cache_dir / "cdse_s1" / f"{eid}.json"
            if not force:
                cached = _read_json(out_path)
                if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
                    if cached.get("status") == "OBSERVED":
                        counts["observed"] += 1
                    else:
                        counts["missing"] += 1
                    continue

            t0 = parse_utc(str(ev["t0_utc"]))
            start_utc = t0 - timedelta(days=14)
            lat_c, lon_c = _bbox_center([float(x) for x in ev["bbox"]])
            point_wkt = f"SRID=4326;POINT({lon_c:.3f} {lat_c:.3f})"
            odata_filter = (
                "Collection/Name eq 'SENTINEL-1' "
                "and contains(Name,'GRD') "
                f"and ContentDate/Start ge {start_utc.strftime('%Y-%m-%dT%H:%M:%S.000Z')} "
                f"and ContentDate/Start le {t0.strftime('%Y-%m-%dT%H:%M:%S.000Z')} "
                f"and OData.CSC.Intersects(area=geography'{point_wkt}')"
            )
            scenes: list[dict[str, Any]] = []
            err: str | None = None
            ok = False
            try:
                resp = client.get(
                    CDSE_ODATA_URL,
                    params={
                        "$filter": odata_filter,
                        "$top": "25",
                        "$select": "Id,Name,ContentDate",
                    },
                )
                if resp.status_code != 200:
                    err = f"http_{resp.status_code}"
                else:
                    ok = True
                    for item in resp.json().get("value") or []:
                        if not isinstance(item, dict):
                            continue
                        cd = item.get("ContentDate") or {}
                        st = str(cd.get("Start") or "")
                        if st and parse_utc(st) <= t0:
                            scenes.append(
                                {"id": item.get("Id"), "name": item.get("Name"), "start_utc": st}
                            )
            except Exception as exc:
                err = _safe_error(exc)

            status = "OBSERVED" if ok else "MISSING_HISTORICAL"
            _write_json(
                out_path,
                {
                    "source": "cdse_odata_s1_grd_catalogue",
                    "event_id": eid,
                    "t0_utc": t0.isoformat(),
                    "backfill_mode": BACKFILL_TAG,
                    "fetched_at": _now_iso(),
                    "status": status,
                    "error": err,
                    "scene_count": len(scenes),
                    "scenes": scenes,
                },
            )
            if status == "OBSERVED":
                counts["observed"] += 1
            else:
                counts["missing"] += 1
    return counts


def build_gdelt_slice_timestamps(t0_utc: datetime) -> list[datetime]:
    """Build bounded 15-min-aligned UTC slice list strictly ``<= t0_utc``.

    Uses 11 daily baseline slices over ``[T0-14d, T0-4d]`` plus 6-hourly slices over
    ``[T0-3d, T0]`` and exact checkpoints ``T-12h, T-6h, T-3h, T-1h, T0`` (~27 slices).
    """
    t0 = _floor_15m(t0_utc)
    stamps: set[datetime] = set()
    for d in range(14, 3, -1):
        stamps.add(_floor_15m(t0 - timedelta(days=d)))
    for h in range(72, -1, -6):
        stamps.add(_floor_15m(t0 - timedelta(hours=h)))
    for h in (12, 6, 3, 1, 0):
        stamps.add(_floor_15m(t0 - timedelta(hours=h)))
    now_safe = datetime.now(UTC) - timedelta(minutes=30)
    return sorted(ts for ts in stamps if ts <= t0 and ts <= now_safe)


def _row_matches_event(
    cols: list[str],
    bbox: list[float],
    country_codes: set[str],
) -> tuple[bool, float | None, float | None]:
    lat = _opt_float(cols[56])
    lon = _opt_float(cols[57])
    cc = cols[53].strip().upper()
    in_box = (
        lat is not None
        and lon is not None
        and bbox[1] <= lat <= bbox[3]
        and bbox[0] <= lon <= bbox[2]
    )
    if in_box:
        return True, lat, lon
    a1_cc = cols[7].strip().upper()
    a2_cc = cols[17].strip().upper()
    if country_codes and cc in country_codes and (a1_cc in country_codes or a2_cc in country_codes):
        return True, lat, lon
    return False, lat, lon


def _download_gdelt_slice(
    client: httpx.Client,
    ts: datetime,
    bbox: list[float],
    country_codes: set[str],
) -> tuple[bool, list[dict[str, Any]], str | None]:
    stamp = ts.strftime("%Y%m%d%H%M%S")
    url = f"{GDELT_HTTP_BASE}/{stamp}.export.CSV.zip"
    try:
        resp = client.get(url)
        if resp.status_code != 200:
            return False, [], f"http_{resp.status_code}"
        with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
            names = [n for n in zf.namelist() if n.upper().endswith(".CSV")]
            if not names:
                return False, [], "empty_zip"
            text = zf.read(names[0]).decode("utf-8", errors="replace")
    except Exception as exc:
        return False, [], _safe_error(exc)

    kept: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        cols = line.split("\t")
        if len(cols) < GDELT_EXPECTED_COLS:
            continue
        matched, lat, lon = _row_matches_event(cols, bbox, country_codes)
        if not matched:
            continue
        geid = cols[0].strip()
        if not geid.isdigit():
            continue
        ev_dt = _parse_sqldate(cols[1])
        added_dt = _parse_dateadded(cols[59]) or ts
        pub_dt = max(ts, added_dt)
        raw_url = cols[60].strip()
        domain = (urlparse(raw_url).hostname or "").lower().removeprefix("www.")
        payload = {
            "event_code": cols[26].strip() or None,
            "event_root_code": cols[28].strip() or None,
            "actor1_code": cols[5].strip() or None,
            "actor1_name": cols[6].strip() or None,
            "actor2_code": cols[15].strip() or None,
            "actor2_name": cols[16].strip() or None,
            "action_geo_fullname": cols[52].strip() or None,
        }
        plain_label, is_official, cluster_key = format_gdelt_narrative(payload, None)
        kept.append(
            {
                "id": f"gdelt:{geid}",
                "global_event_id": geid,
                "slice_ts": ts.isoformat(),
                "published_at": pub_dt.isoformat(),
                "event_date": (ev_dt or ts).isoformat(),
                "event_code": payload["event_code"],
                "event_root_code": payload["event_root_code"],
                "quad_class": _opt_int(cols[29]),
                "goldstein_scale": _opt_float(cols[30]),
                "num_mentions": _opt_int(cols[31]) or 1,
                "num_sources": _opt_int(cols[32]) or 1,
                "num_articles": _opt_int(cols[33]) or 1,
                "avg_tone": _opt_float(cols[34]),
                "actor1_code": payload["actor1_code"],
                "actor1_name": payload["actor1_name"],
                "actor2_code": payload["actor2_code"],
                "actor2_name": payload["actor2_name"],
                "geo_fullname": payload["action_geo_fullname"],
                "lat": lat,
                "lon": lon,
                "source_domain": domain,
                "plain_label": plain_label,
                "official_or_gov": is_official,
                "cluster_key": cluster_key,
                "data_origin": "gdelt_archive",
            }
        )
    return True, kept, None


def fetch_gdelt_episode(
    event: dict[str, Any],
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    max_workers: int = 6,
    timeout_s: float = 15.0,
    force: bool = False,
) -> dict[str, Any]:
    """Fetch bounded GDELT 2.0 historical slices for one episode (reuses 2026 cache)."""
    eid = str(event["event_id"])
    t0 = parse_utc(str(event["t0_utc"]))
    out_path = cache_dir / "gdelt" / f"{eid}.json"
    if not force:
        cached = _read_json(out_path)
        if cached and cached.get("status") in {"OBSERVED", "MISSING_HISTORICAL"}:
            return cached

    # Reuse locked 2026 GDELT cache verbatim when available (zero redundant downloads)
    v26_path = V2026_GDELT_CACHE_DIR / f"{eid}.json"
    if bool(event.get("is_2026_benchmark")) and v26_path.exists():
        v26 = _read_json(v26_path)
        if v26 and isinstance(v26.get("events"), list):
            kept_rows = [
                r
                for r in v26["events"]
                if r.get("published_at") and parse_utc(str(r["published_at"])) <= t0
            ]
            out_v26: dict[str, Any] = {
                "source": "gdelt_v2_archive",
                "reused_from": str(v26_path),
                "event_id": eid,
                "t0_utc": t0.isoformat(),
                "backfill_mode": BACKFILL_TAG,
                "fetched_at": str(v26.get("fetched_at") or _now_iso()),
                "status": "OBSERVED" if kept_rows else "MISSING_HISTORICAL",
                "slices_requested": int(v26.get("slices_requested") or 0),
                "slices_ok": int(v26.get("slices_ok") or 0),
                "events": kept_rows,
            }
            _write_json(out_path, out_v26)
            return out_v26

    bbox = [float(x) for x in event["bbox"]]
    ccs = {str(x).upper() for x in (event.get("country_codes") or [])}
    stamps = build_gdelt_slice_timestamps(t0)
    dedup: dict[str, dict[str, Any]] = {}
    slices_ok = 0

    with (
        httpx.Client(timeout=timeout_s, headers=_http_headers(), follow_redirects=True) as client,
        ThreadPoolExecutor(max_workers=max_workers) as pool,
    ):
        futs = [pool.submit(_download_gdelt_slice, client, ts, bbox, ccs) for ts in stamps]
        for fut in as_completed(futs):
            ok, rows, _ = fut.result()
            if ok:
                slices_ok += 1
            for r in rows:
                pub = r.get("published_at")
                if pub and parse_utc(str(pub)) > t0:
                    continue
                dedup[str(r["id"])] = r

    events_sorted = sorted(dedup.values(), key=lambda x: str(x.get("published_at") or ""))
    if slices_ok >= 3 and events_sorted:
        status = "OBSERVED"
    elif slices_ok > 0:
        status = "DEGRADED"
    else:
        status = "MISSING_HISTORICAL"
    out: dict[str, Any] = {
        "source": "gdelt_v2_archive",
        "event_id": eid,
        "t0_utc": t0.isoformat(),
        "backfill_mode": BACKFILL_TAG,
        "fetched_at": _now_iso(),
        "status": status,
        "slices_requested": len(stamps),
        "slices_ok": slices_ok,
        "events": events_sorted,
    }
    _write_json(out_path, out)
    return out


def fetch_all_corpus_caches(
    events: list[dict[str, Any]],
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    max_workers: int = 6,
    fetch_gdelt: bool = True,
    fetch_firms: bool = True,
    fetch_cdse: bool = True,
    log_progress: bool = True,
) -> dict[str, Any]:
    """Fetch & cache all modalities politely for the full event registry."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    summary: dict[str, Any] = {"events_total": len(events)}

    # 1. Global bulk caches (Yahoo 17 reqs + GFZ Kp 1 req)
    yahoo = fetch_yahoo_bulk(YAHOO_SYMBOLS, cache_dir)
    summary["yahoo"] = {"status": yahoo["status"], "symbols_ok": yahoo["symbols_ok"]}
    kp = fetch_gfz_kp(cache_dir)
    summary["kp"] = {"status": kp["status"], "rows": len(kp.get("rows") or [])}
    if log_progress:
        print(
            f"[bulk] yahoo={yahoo['status']} ({yahoo['symbols_ok']}/{len(YAHOO_SYMBOLS)}) "
            f"kp={kp['status']} ({len(kp.get('rows') or [])} bins)",
            flush=True,
        )

    # 2. ALFRED archival vintages (unique t0 dates x 3 series)
    unique_dates = sorted({parse_utc(str(e["t0_utc"])).strftime("%Y-%m-%d") for e in events})
    alfred_tasks = [(s, d) for d in unique_dates for s in ALFRED_SERIES]
    alfred_ok = 0
    with ThreadPoolExecutor(max_workers=min(4, max_workers)) as pool:
        futs = [pool.submit(fetch_alfred_vintage, s, d, cache_dir) for s, d in alfred_tasks]
        for fut in as_completed(futs):
            if fut.result().get("status") == "OBSERVED":
                alfred_ok += 1
    summary["alfred"] = {"ok": alfred_ok, "total": len(alfred_tasks)}
    if log_progress:
        print(f"[alfred] {alfred_ok}/{len(alfred_tasks)} series-vintages observed", flush=True)

    # 3. Per-event REST archives (RIPEstat, IODA, USGS, Open-Meteo)
    def _fetch_rest(ev: dict[str, Any]) -> tuple[bool, bool, bool, bool]:
        eid = str(ev["event_id"])
        t0 = parse_utc(str(ev["t0_utc"]))
        ccs = [str(x).upper() for x in (ev.get("country_codes") or [])]
        primary_cc = ccs[0] if ccs else "IR"
        bbox = [float(x) for x in ev["bbox"]]
        r_ripe = fetch_ripestat_stats(primary_cc, eid, t0, cache_dir)
        r_ioda = fetch_ioda_signals(primary_cc, eid, t0, cache_dir)
        r_usgs = fetch_usgs_seismic(bbox, eid, t0, cache_dir)
        r_wx = fetch_open_meteo_archive(bbox, eid, t0, cache_dir)
        return (
            r_ripe.get("status") == "OBSERVED",
            r_ioda.get("status") == "OBSERVED",
            r_usgs.get("status") == "OBSERVED",
            r_wx.get("status") == "OBSERVED",
        )

    ripe_ok = ioda_ok = usgs_ok = wx_ok = 0
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs_r = [pool.submit(_fetch_rest, ev) for ev in events]
        for fut_r in as_completed(futs_r):
            a, b, c, d = fut_r.result()
            ripe_ok += int(a)
            ioda_ok += int(b)
            usgs_ok += int(c)
            wx_ok += int(d)
    summary["ripestat_ok"] = ripe_ok
    summary["ioda_ok"] = ioda_ok
    summary["usgs_ok"] = usgs_ok
    summary["weather_ok"] = wx_ok
    if log_progress:
        print(
            f"[rest] ripestat={ripe_ok}/{len(events)} ioda={ioda_ok}/{len(events)} "
            f"usgs={usgs_ok}/{len(events)} weather={wx_ok}/{len(events)}",
            flush=True,
        )

    # 4. Bounded NASA FIRMS VIIRS SP sample (<= 20 episodes)
    if fetch_firms:
        firms_res = fetch_firms_viirs_sample(events, cache_dir)
        summary["firms"] = firms_res
        if log_progress:
            print(f"[firms] {firms_res}", flush=True)

    # 5. Compact CDSE Sentinel-1 GRD OData catalogue sample (<= 16 episodes)
    if fetch_cdse:
        cdse_res = fetch_cdse_s1_sample(events, cache_dir)
        summary["cdse_s1"] = cdse_res
        if log_progress:
            print(f"[cdse_s1] {cdse_res}", flush=True)

    # 6. GDELT 2.0 historical slices (reuses 14 locked 2026 caches verbatim)
    if fetch_gdelt:
        gdelt_ok = 0
        for idx, ev in enumerate(events, start=1):
            res = fetch_gdelt_episode(ev, cache_dir, max_workers=max_workers)
            if res.get("status") == "OBSERVED":
                gdelt_ok += 1
            if log_progress and (idx % 10 == 0 or idx == len(events)):
                print(
                    f"[gdelt] {idx}/{len(events)} done (observed={gdelt_ok})",
                    flush=True,
                )
        summary["gdelt_ok"] = gdelt_ok

    return summary
