"""Non-destructive incremental 2027+ live-bar overlay for Neton v6.1 TITAN SURGICAL.

Guarantees:
1. NEVER writes to any of the 8 sealed ``*_2010_2026.parquet`` lakes. Verifies exact
   SHA-256 digests against ``docs/PROSPECTIVE_2027_V6_1_FILE_HASHES.json`` BEFORE and
   AFTER every run (fail-closed on any mismatch).
2. Fetches strictly incremental post-``2026-12-29`` public data politely (timeouts,
   clean degradation on 403/404/429/503, zero WAF bypass, zero Ollama, zero secrets):
   - Yahoo Finance v8 chart API: 63 macro ETFs + ``DBO`` + 6 vol indices + 146 equities
   - ALFRED archival CSV vintages: ``DGS10``, ``DGS2``, ``T10Y2Y``, ``BAMLH0A0HYM2``,
     ``VIXCLS``, ``DCOILBRENTEU``
   - CFTC COT weekly archives (graceful skip if 2027 archive not yet posted)
   - IMF PortWatch ArcGIS daily chokepoints & ports (graceful skip on HTTP error or
     early-2027 AIS vendor transition suspension)
3. Stores all incremental data under ``data/v6_titan/prospective_2027/live_bars/``
   append-only / idempotently by key (never overwrites past committed rows).
4. Skips US market holidays (and weekends) gracefully with exit code ``0``.
"""

from __future__ import annotations

import argparse
import csv
import hashlib
import io
import json
import os
import tempfile
import time
import urllib.parse
import zipfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq

from pipeline.v6_titan.contracts import (
    V6_DATA_DIR,
    cot_first_tradable_date,
    portwatch_first_tradable_date,
    portwatch_last_published_obs_date,
)
from pipeline.v6_titan.data_macro_etfs import ETF_UNIVERSE, INDEX_UNIVERSE

SEALED_CUTOFF_DATE = "2026-12-29"
FILE_HASHES_PATH = Path("docs/PROSPECTIVE_2027_V6_1_FILE_HASHES.json")
DEFAULT_LIVE_DIR = V6_DATA_DIR / "prospective_2027" / "live_bars"
MACRO_SEALED_PATH = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
EQUITIES_SEALED_PATH = V6_DATA_DIR / "supplychain_equities_2010_2026.parquet"
PORTWATCH_SEALED_PATH = V6_DATA_DIR / "portwatch_unified_mf.parquet"

ALFRED_SERIES: tuple[str, ...] = (
    "DGS10",
    "DGS2",
    "T10Y2Y",
    "BAMLH0A0HYM2",
    "VIXCLS",
    "DCOILBRENTEU",
)
PW_CHOKEPOINTS_URL = (
    "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/"
    "Daily_Chokepoints_Data/FeatureServer/0/query"
)
PW_PORTS_URL = (
    "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/"
    "PortWatch_ports_database/FeatureServer/0/query"
)
HTTP_UA = "NetonGeoResearch/1.0 (+read-only prospective shadow logger)"

YAHOO_BAR_SCHEMA = pa.schema(
    [
        ("date", pa.string()),
        ("symbol", pa.string()),
        ("open", pa.float64()),
        ("high", pa.float64()),
        ("low", pa.float64()),
        ("close", pa.float64()),
        ("adj_close", pa.float64()),
        ("volume", pa.float64()),
        ("fetched_at_utc", pa.string()),
    ]
)

ALFRED_SCHEMA = pa.schema(
    [
        ("series_id", pa.string()),
        ("obs_date", pa.string()),
        ("value", pa.float64()),
        ("vintage_date", pa.string()),
        ("fetched_at_utc", pa.string()),
    ]
)

COT_SCHEMA = pa.schema(
    [
        ("archive_kind", pa.string()),
        ("contract_name", pa.string()),
        ("report_date", pa.string()),
        ("first_tradable_date", pa.string()),
        ("open_interest", pa.float64()),
        ("net_noncomm_or_lev", pa.float64()),
        ("net_pct_oi", pa.float64()),
        ("fetched_at_utc", pa.string()),
    ]
)

PORTWATCH_OVERLAY_SCHEMA = pa.schema(
    [
        ("obs_date", pa.string()),
        ("entity_kind", pa.string()),
        ("entity_id", pa.string()),
        ("entity_name", pa.string()),
        ("volume_count", pa.float64()),
        ("first_tradable_date", pa.string()),
        ("fetched_at_utc", pa.string()),
    ]
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def verify_sealed_parquet_hashes(hashes_path: Path = FILE_HASHES_PATH) -> dict[str, str]:
    """Fail-closed SHA-256 verification of all sealed ``*_2010_2026.parquet`` lakes."""
    doc = json.loads(hashes_path.read_text(encoding="utf-8"))
    verified: dict[str, str] = {}
    for entry in doc["frozen_artifact_parquet"]:
        fp = Path(str(entry["path"]))
        if not fp.exists():
            raise FileNotFoundError(f"Sealed parquet missing: {fp}")
        actual = _sha256_file(fp)
        expected = str(entry["sha256"])
        if actual != expected:
            raise RuntimeError(
                f"SEALED PARQUET TAMPER DETECTED for {fp}: got {actual}, expected {expected}"
            )
        verified[str(fp)] = actual
    return verified


def _easter_sunday(year: int) -> date:
    """Computus (Anonymous Gregorian algorithm) for Good Friday."""
    a = year % 19
    b = year // 100
    c = year % 100
    d = b // 4
    e = b % 4
    f = (b + 8) // 25
    g = (b - f + 1) // 3
    h = (19 * a + b - d - g + 15) % 30
    i = c // 4
    k = c % 4
    ell = (32 + 2 * e + 2 * i - h - k) % 7
    m = (a + 11 * h + 22 * ell) // 451
    month = (h + ell - 7 * m + 114) // 31
    day = ((h + ell - 7 * m + 114) % 31) + 1
    return date(year, month, day)


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> date:
    d = date(year, month, 1)
    shift = (weekday - d.weekday()) % 7
    return d + timedelta(days=shift + 7 * (n - 1))


def _last_weekday(year: int, month: int, weekday: int) -> date:
    nxt = date(year + 1, 1, 1) if month == 12 else date(year, month + 1, 1)
    d = nxt - timedelta(days=1)
    while d.weekday() != weekday:
        d -= timedelta(days=1)
    return d


def _nyse_observed(d: date) -> date:
    if d.weekday() == 5:
        return d - timedelta(days=1)
    if d.weekday() == 6:
        return d + timedelta(days=1)
    return d


def nyse_holidays(year: int) -> set[date]:
    """Return observed NYSE full-day market holidays for ``year``."""
    hols = {
        _nyse_observed(date(year, 1, 1)),  # New Year's Day
        _nth_weekday(year, 1, 0, 3),  # MLK Day
        _nth_weekday(year, 2, 0, 3),  # Presidents' Day
        _easter_sunday(year) - timedelta(days=2),  # Good Friday
        _last_weekday(year, 5, 0),  # Memorial Day
        _nyse_observed(date(year, 6, 19)),  # Juneteenth
        _nyse_observed(date(year, 7, 4)),  # Independence Day
        _nth_weekday(year, 9, 0, 1),  # Labor Day
        _nth_weekday(year, 11, 3, 4),  # Thanksgiving
        _nyse_observed(date(year, 12, 25)),  # Christmas
    }
    return hols


def is_us_market_holiday(d: date) -> bool:
    """True on weekends and observed NYSE full-day holidays."""
    return d.weekday() >= 5 or d in nyse_holidays(d.year)


def _atomic_write_parquet(path: Path, table: pa.Table) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    os.close(fd)
    try:
        pq.write_table(table, tmp_name)
        os.replace(tmp_name, path)
    except Exception:
        if Path(tmp_name).exists():
            Path(tmp_name).unlink()
        raise


def append_new_rows_parquet(
    path: Path,
    rows: list[dict[str, Any]],
    *,
    schema: pa.Schema,
    key_cols: tuple[str, ...],
) -> int:
    """Append strictly unseen keys to ``path`` (idempotent, never overwrites past rows)."""
    if not rows:
        return 0
    existing_keys: set[tuple[str, ...]] = set()
    old_tbl: pa.Table | None = None
    if path.exists():
        old_tbl = pq.read_table(path).cast(schema)
        cols = [old_tbl[k].to_pylist() for k in key_cols]
        for tup in zip(*cols, strict=True):
            existing_keys.add(tuple(str(v) for v in tup))

    to_add: list[dict[str, Any]] = []
    seen_batch: set[tuple[str, ...]] = set()
    for r in rows:
        key = tuple(str(r.get(k, "")) for k in key_cols)
        if key in existing_keys or key in seen_batch:
            continue
        seen_batch.add(key)
        to_add.append(r)

    if not to_add:
        return 0
    new_data = {f.name: [r.get(f.name) for r in to_add] for f in schema}
    new_tbl = pa.table(new_data, schema=schema)
    merged = pa.concat_tables([old_tbl, new_tbl]) if old_tbl is not None else new_tbl
    _atomic_write_parquet(path, merged)
    return len(to_add)


def _fetch_yahoo_incremental(
    client: httpx.Client,
    symbol: str,
    *,
    start_after_date: str,
    max_completed_date: str,
    fetched_at_utc: str,
) -> tuple[list[dict[str, Any]], str]:
    start_dt = date.fromisoformat(start_after_date) - timedelta(days=2)
    end_dt = date.fromisoformat(max_completed_date) + timedelta(days=2)
    p1 = int(datetime(start_dt.year, start_dt.month, start_dt.day, tzinfo=UTC).timestamp())
    p2 = int(datetime(end_dt.year, end_dt.month, end_dt.day, tzinfo=UTC).timestamp())
    encoded = urllib.parse.quote(symbol, safe="")
    url = f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}"
    try:
        resp = client.get(url, params={"period1": p1, "period2": p2, "interval": "1d"})
    except httpx.HTTPError as exc:
        return [], f"error:{type(exc).__name__}"
    if resp.status_code in (403, 404, 429, 500, 502, 503):
        return [], f"http_{resp.status_code}"
    if resp.status_code != 200:
        return [], f"http_{resp.status_code}"
    try:
        payload = resp.json()
        result = payload["chart"]["result"][0]
        timestamps = result.get("timestamp") or []
        quote = result["indicators"]["quote"][0]
        adj_list = (result["indicators"].get("adjclose") or [{}])[0].get("adjclose")
    except (KeyError, IndexError, TypeError, ValueError):
        return [], "parse_error"

    opens = quote.get("open") or []
    highs = quote.get("high") or []
    lows = quote.get("low") or []
    closes = quote.get("close") or []
    vols = quote.get("volume") or []

    rows: list[dict[str, Any]] = []
    for i, ts in enumerate(timestamps):
        if ts is None:
            continue
        bar_d = datetime.fromtimestamp(int(ts), tz=UTC).date().isoformat()
        if bar_d <= start_after_date or bar_d > max_completed_date:
            continue
        c_val = closes[i] if i < len(closes) else None
        if c_val is None or not np.isfinite(float(c_val)) or float(c_val) <= 0.0:
            continue
        adj_val = adj_list[i] if adj_list and i < len(adj_list) else c_val
        if adj_val is None or not np.isfinite(float(adj_val)) or float(adj_val) <= 0.0:
            adj_val = c_val
        o_val = opens[i] if i < len(opens) and opens[i] is not None else c_val
        h_val = highs[i] if i < len(highs) and highs[i] is not None else c_val
        l_val = lows[i] if i < len(lows) and lows[i] is not None else c_val
        v_val = vols[i] if i < len(vols) and vols[i] is not None else 0.0
        rows.append(
            {
                "date": bar_d,
                "symbol": symbol,
                "open": float(o_val),
                "high": float(h_val),
                "low": float(l_val),
                "close": float(c_val),
                "adj_close": float(adj_val),
                "volume": float(v_val),
                "fetched_at_utc": fetched_at_utc,
            }
        )
    return rows, "ok"


def _fetch_alfred_incremental(
    client: httpx.Client,
    series_id: str,
    *,
    vintage_date: str,
    start_after_date: str,
    fetched_at_utc: str,
) -> tuple[list[dict[str, Any]], str]:
    url = "https://alfred.stlouisfed.org/graph/alfredgraph.csv"
    try:
        resp = client.get(
            url,
            params={"id": series_id, "cosd": "2026-12-01", "vintage_date": vintage_date},
        )
    except httpx.HTTPError as exc:
        return [], f"error:{type(exc).__name__}"
    if resp.status_code != 200:
        return [], f"http_{resp.status_code}"
    rows: list[dict[str, Any]] = []
    reader = csv.reader(io.StringIO(resp.text))
    next(reader, None)  # Header
    for line in reader:
        if len(line) < 2:
            continue
        obs_d, raw_v = line[0].strip(), line[1].strip()
        if not obs_d or obs_d <= start_after_date or not raw_v or raw_v == ".":
            continue
        try:
            fv = float(raw_v)
        except ValueError:
            continue
        if not np.isfinite(fv):
            continue
        rows.append(
            {
                "series_id": series_id,
                "obs_date": obs_d,
                "value": fv,
                "vintage_date": vintage_date,
                "fetched_at_utc": fetched_at_utc,
            }
        )
    return rows, "ok"


def _fetch_cftc_cot_2027(
    client: httpx.Client,
    *,
    year: int,
    cot_dir: Path,
    fetched_at_utc: str,
) -> tuple[list[dict[str, Any]], str]:
    rows: list[dict[str, Any]] = []
    statuses: list[str] = []
    archives = (
        ("disagg", f"com_disagg_txt_{year}.zip"),
        ("tff", f"fut_fin_txt_{year}.zip"),
    )
    cot_dir.mkdir(parents=True, exist_ok=True)
    for kind, fname in archives:
        url = f"https://www.cftc.gov/files/dea/history/{fname}"
        try:
            resp = client.get(url)
        except httpx.HTTPError as exc:
            statuses.append(f"{kind}:error:{type(exc).__name__}")
            continue
        if resp.status_code != 200:
            statuses.append(f"{kind}:http_{resp.status_code}")
            continue
        zpath = cot_dir / fname
        zpath.write_bytes(resp.content)
        try:
            with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
                txt_names = [n for n in zf.namelist() if n.lower().endswith(".txt")]
                if not txt_names:
                    statuses.append(f"{kind}:empty_zip")
                    continue
                raw_txt = zf.read(txt_names[0]).decode("utf-8", errors="replace")
        except zipfile.BadZipFile:
            statuses.append(f"{kind}:bad_zip")
            continue
        reader = csv.DictReader(io.StringIO(raw_txt))
        cnt = 0
        for rec in reader:
            d_raw = (rec.get("Report_Date_as_YYYY-MM-DD") or "").strip()
            if not d_raw or d_raw <= SEALED_CUTOFF_DATE:
                continue
            try:
                rep_d = date.fromisoformat(d_raw)
                oi = float(str(rec.get("Open_Interest_All") or "0").replace(",", ""))
                if kind == "disagg":
                    long_v = float(
                        str(rec.get("M_Money_Positions_Long_All") or "0").replace(",", "")
                    )
                    short_v = float(
                        str(rec.get("M_Money_Positions_Short_All") or "0").replace(",", "")
                    )
                else:
                    long_v = float(
                        str(rec.get("Lev_Money_Positions_Long_All") or "0").replace(",", "")
                    )
                    short_v = float(
                        str(rec.get("Lev_Money_Positions_Short_All") or "0").replace(",", "")
                    )
            except ValueError:
                continue
            net = long_v - short_v
            pct = (net / oi) if oi > 0.0 else 0.0
            rows.append(
                {
                    "archive_kind": kind,
                    "contract_name": (rec.get("Market_and_Exchange_Names") or "").strip(),
                    "report_date": d_raw,
                    "first_tradable_date": cot_first_tradable_date(rep_d).isoformat(),
                    "open_interest": oi,
                    "net_noncomm_or_lev": net,
                    "net_pct_oi": pct,
                    "fetched_at_utc": fetched_at_utc,
                }
            )
            cnt += 1
        statuses.append(f"{kind}:ok({cnt})")
    return rows, ";".join(statuses)


def _fetch_portwatch_incremental(
    client: httpx.Client,
    *,
    as_of_d: date,
    start_after_date: str,
    fetched_at_utc: str,
) -> tuple[list[dict[str, Any]], str]:
    rows: list[dict[str, Any]] = []
    statuses: list[str] = []
    # Load exact 28 chokepoint IDs + 19 port IDs from sealed parquet (read-only)
    pw_meta = pq.read_table(PORTWATCH_SEALED_PATH, columns=["entity_kind", "entity_id"])
    ks = pw_meta["entity_kind"].to_pylist()
    ids = pw_meta["entity_id"].to_pylist()
    cp_ids = {str(i) for k, i in zip(ks, ids, strict=True) if str(k) == "chokepoint"}
    pt_ids = {str(i) for k, i in zip(ks, ids, strict=True) if str(k) == "port"}
    last_allowed_obs = portwatch_last_published_obs_date(as_of_d).isoformat()

    for kind, url, allowed_ids, val_col in (
        ("chokepoint", PW_CHOKEPOINTS_URL, cp_ids, "n_total"),
        ("port", PW_PORTS_URL, pt_ids, "portcalls"),
    ):
        try:
            resp = client.get(
                url,
                params={
                    "where": f"date > DATE '{start_after_date}'",
                    "outFields": "*",
                    "f": "json",
                    "resultRecordCount": 2000,
                },
            )
        except httpx.HTTPError as exc:
            statuses.append(f"{kind}:error:{type(exc).__name__}")
            continue
        if resp.status_code != 200:
            statuses.append(f"{kind}:http_{resp.status_code}")
            continue
        try:
            feats = resp.json().get("features") or []
        except (ValueError, AttributeError):
            statuses.append(f"{kind}:parse_error")
            continue
        cnt = 0
        for ft in feats:
            attrs = ft.get("attributes") if isinstance(ft, dict) else None
            if not isinstance(attrs, dict):
                continue
            eid = str(attrs.get("portid") or attrs.get("chokepoint_id") or "")
            if eid not in allowed_ids:
                continue
            raw_ms = attrs.get("date")
            if raw_ms is None:
                continue
            try:
                obs_d = datetime.fromtimestamp(float(raw_ms) / 1000.0, tz=UTC).date()
            except (TypeError, ValueError, OSError):
                continue
            obs_iso = obs_d.isoformat()
            # Strict Tuesday T_k gate: only accept obs_date already published as of as_of_d
            if obs_iso <= start_after_date or obs_iso > last_allowed_obs:
                continue
            raw_v = attrs.get(val_col)
            if raw_v is None:
                continue
            try:
                fv = float(raw_v)
            except (TypeError, ValueError):
                continue
            if not np.isfinite(fv):
                continue
            rows.append(
                {
                    "obs_date": obs_iso,
                    "entity_kind": kind,
                    "entity_id": eid,
                    "entity_name": str(attrs.get("portname") or attrs.get("name") or eid),
                    "volume_count": fv,
                    "first_tradable_date": portwatch_first_tradable_date(obs_d).isoformat(),
                    "fetched_at_utc": fetched_at_utc,
                }
            )
            cnt += 1
        statuses.append(f"{kind}:ok({cnt})")
    return rows, ";".join(statuses)


def merge_yahoo_bars_with_sealed(
    sealed_dates: list[str],
    sealed_symbols: list[str],
    sealed_adj_close: np.ndarray[Any, np.dtype[np.float64]],
    overlay_path: Path,
    *,
    max_date: str | None = None,
) -> tuple[list[str], np.ndarray[Any, np.dtype[np.float64]], int]:
    """Merge strictly newer overlay bars (``date > max(sealed_dates)``) in memory.

    Returns ``(merged_dates, merged_adj_close_2d, n_added_dates)``. Never mutates sealed files.
    """
    max_sealed = max(sealed_dates) if sealed_dates else SEALED_CUTOFF_DATE
    if not overlay_path.exists():
        return list(sealed_dates), sealed_adj_close.copy(), 0
    tbl = pq.read_table(overlay_path, columns=["date", "symbol", "adj_close"])
    if tbl.num_rows == 0:
        return list(sealed_dates), sealed_adj_close.copy(), 0
    sym_idx = {s: j for j, s in enumerate(sealed_symbols)}
    new_by_date: dict[str, dict[int, float]] = {}
    for d_raw, s_raw, v_raw in zip(
        tbl["date"].to_pylist(),
        tbl["symbol"].to_pylist(),
        tbl["adj_close"].to_pylist(),
        strict=True,
    ):
        d_s = str(d_raw)
        if d_s <= max_sealed:
            continue
        if max_date is not None and d_s > max_date:
            continue
        j = sym_idx.get(str(s_raw))
        if j is None or v_raw is None:
            continue
        fv = float(v_raw)
        if np.isfinite(fv) and fv > 0.0:
            new_by_date.setdefault(d_s, {})[j] = fv

    if not new_by_date:
        return list(sealed_dates), sealed_adj_close.copy(), 0
    added_dates = sorted(new_by_date.keys())
    n_s = len(sealed_symbols)
    ext = np.empty((len(added_dates), n_s), dtype=np.float64)
    prev = sealed_adj_close[-1].copy()
    for i, d_s in enumerate(added_dates):
        cur = prev.copy()
        for j, fv in new_by_date[d_s].items():
            cur[j] = fv
        ext[i] = cur
        prev = cur
    return [*sealed_dates, *added_dates], np.vstack([sealed_adj_close, ext]), len(added_dates)


def _read_equity_universe_tickers() -> tuple[str, ...]:
    tbl = pq.read_table(EQUITIES_SEALED_PATH, columns=["ticker"])
    return tuple(sorted({str(v) for v in tbl["ticker"].to_pylist()}))


def refresh_overlay(
    *,
    as_of_date: date | None = None,
    live_dir: Path = DEFAULT_LIVE_DIR,
    hashes_path: Path = FILE_HASHES_PATH,
    rate_limit_s: float = 0.08,
) -> dict[str, Any]:
    """Run one non-destructive incremental overlay refresh."""
    now_utc = datetime.now(UTC)
    target_d = as_of_date or now_utc.date()
    fetched_at_utc = now_utc.isoformat()
    live_dir.mkdir(parents=True, exist_ok=True)

    # 1. Fail-closed SHA-256 verification BEFORE refresh
    before_hashes = verify_sealed_parquet_hashes(hashes_path)

    # 2. Graceful US market holiday / weekend skip (exit 0)
    if is_us_market_holiday(target_d):
        result: dict[str, Any] = {
            "t_k_utc": fetched_at_utc,
            "target_date": target_d.isoformat(),
            "status": "SKIPPED_HOLIDAY_OR_WEEKEND",
            "is_us_market_holiday": True,
            "sealed_verified_before": len(before_hashes),
            "sealed_verified_after": len(before_hashes),
            "added_rows": {
                "yahoo_etfs": 0,
                "yahoo_dbo": 0,
                "yahoo_indices": 0,
                "yahoo_equities": 0,
                "alfred": 0,
                "cftc_cot": 0,
                "portwatch": 0,
            },
        }
        with (live_dir / "refresh_log.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(result, sort_keys=True) + "\n")
        return result

    # Only pull completed bars strictly <= target_d (and < today if pre-21:15 UTC)
    if target_d == now_utc.date() and (now_utc.hour, now_utc.minute) < (21, 15):
        max_completed_d = (target_d - timedelta(days=1)).isoformat()
    else:
        max_completed_d = target_d.isoformat()

    added_counts: dict[str, int] = {}
    feed_errors: dict[str, int] = {}

    if max_completed_d <= SEALED_CUTOFF_DATE:
        status = "NO_POST_2026_COMPLETED_BARS_YET"
        added_counts = {
            "yahoo_etfs": 0,
            "yahoo_dbo": 0,
            "yahoo_indices": 0,
            "yahoo_equities": 0,
            "alfred": 0,
            "cftc_cot": 0,
            "portwatch": 0,
        }
    else:
        eq_tickers = _read_equity_universe_tickers()
        with httpx.Client(headers={"User-Agent": HTTP_UA}, timeout=15.0) as client:
            for group_name, syms, fname in (
                ("yahoo_etfs", ETF_UNIVERSE, "yahoo_etfs_2027.parquet"),
                ("yahoo_dbo", ("DBO",), "yahoo_dbo_2027.parquet"),
                ("yahoo_indices", INDEX_UNIVERSE, "yahoo_indices_2027.parquet"),
                ("yahoo_equities", eq_tickers, "yahoo_equities_2027.parquet"),
            ):
                g_rows: list[dict[str, Any]] = []
                g_err = 0
                for sym in syms:
                    rows, st = _fetch_yahoo_incremental(
                        client,
                        sym,
                        start_after_date=SEALED_CUTOFF_DATE,
                        max_completed_date=max_completed_d,
                        fetched_at_utc=fetched_at_utc,
                    )
                    if st != "ok":
                        g_err += 1
                    g_rows.extend(rows)
                    if rate_limit_s > 0.0:
                        time.sleep(rate_limit_s)
                added_counts[group_name] = append_new_rows_parquet(
                    live_dir / fname,
                    g_rows,
                    schema=YAHOO_BAR_SCHEMA,
                    key_cols=("date", "symbol"),
                )
                feed_errors[group_name] = g_err

            alf_rows: list[dict[str, Any]] = []
            alf_err = 0
            for sid in ALFRED_SERIES:
                rows, st = _fetch_alfred_incremental(
                    client,
                    sid,
                    vintage_date=target_d.isoformat(),
                    start_after_date=SEALED_CUTOFF_DATE,
                    fetched_at_utc=fetched_at_utc,
                )
                if st != "ok":
                    alf_err += 1
                alf_rows.extend(rows)
                if rate_limit_s > 0.0:
                    time.sleep(rate_limit_s)
            added_counts["alfred"] = append_new_rows_parquet(
                live_dir / "alfred_2027.parquet",
                alf_rows,
                schema=ALFRED_SCHEMA,
                key_cols=("series_id", "obs_date", "vintage_date"),
            )
            feed_errors["alfred"] = alf_err

            cot_rows, cot_st = _fetch_cftc_cot_2027(
                client,
                year=target_d.year,
                cot_dir=live_dir / "cftc_cot",
                fetched_at_utc=fetched_at_utc,
            )
            added_counts["cftc_cot"] = append_new_rows_parquet(
                live_dir / "cftc_cot_2027.parquet",
                cot_rows,
                schema=COT_SCHEMA,
                key_cols=("archive_kind", "contract_name", "report_date"),
            )

            pw_rows, pw_st = _fetch_portwatch_incremental(
                client,
                as_of_d=target_d,
                start_after_date=SEALED_CUTOFF_DATE,
                fetched_at_utc=fetched_at_utc,
            )
            added_counts["portwatch"] = append_new_rows_parquet(
                live_dir / "portwatch_2027.parquet",
                pw_rows,
                schema=PORTWATCH_OVERLAY_SCHEMA,
                key_cols=("obs_date", "entity_kind", "entity_id"),
            )
            feed_errors["cot_status"] = 0 if "ok" in cot_st else 1
            feed_errors["portwatch_status"] = 0 if "ok" in pw_st else 1
        status = "REFRESHED"

    # 3. Fail-closed SHA-256 verification AFTER refresh
    after_hashes = verify_sealed_parquet_hashes(hashes_path)
    if before_hashes != after_hashes:
        raise RuntimeError("Sealed parquet hashes changed during overlay refresh!")

    result = {
        "t_k_utc": fetched_at_utc,
        "target_date": target_d.isoformat(),
        "max_completed_date": max_completed_d,
        "status": status,
        "is_us_market_holiday": False,
        "sealed_verified_before": len(before_hashes),
        "sealed_verified_after": len(after_hashes),
        "added_rows": added_counts,
        "feed_errors": feed_errors,
    }
    with (live_dir / "refresh_log.jsonl").open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(result, sort_keys=True) + "\n")
    return result


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Non-destructive incremental 2027+ live-bar overlay refresher for Neton v6.1."
    )
    parser.add_argument(
        "--as-of-date",
        default=None,
        help="Optional target date YYYY-MM-DD (defaults to today UTC).",
    )
    parser.add_argument(
        "--live-dir",
        type=Path,
        default=DEFAULT_LIVE_DIR,
        help=f"Additive live overlay directory (default: {DEFAULT_LIVE_DIR}).",
    )
    args = parser.parse_args()
    target_d = date.fromisoformat(args.as_of_date) if args.as_of_date else None
    res = refresh_overlay(as_of_date=target_d, live_dir=args.live_dir)
    print(
        f"[overlay] status={res['status']} target={res['target_date']} "
        f"sealed_ok={res['sealed_verified_after']}/8 added={res['added_rows']}"
    )


if __name__ == "__main__":
    main()
