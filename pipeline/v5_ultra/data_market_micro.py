"""Neton v5 ULTRA OMNISCIENCE — 20-ETF + 3-index microstructure, volatility, COT & ALFRED panel.

Builds the strictly causal, bitemporal daily panel ``2019-01-01 .. 2026-12-29``:
- Universe: 20 ETFs + 3 implied-vol/rate indices from Yahoo Finance v8 chart API.
- Dynamic investability mask: ``is_investable = (bar_idx >= 60)`` (zero survivorship bias;
  handles late-inception ETFs such as ``BOAT`` starting ``2021-08-04``).
- Exact publication lags (``T_k``):
  1. Yahoo daily OHLCV/AdjClose: strictly ``bar_date < t_cutoff_date`` for all features;
     forward targets start strictly at ``entry = first trading day >= t_cutoff_date`` and
     are right-censored to ``NaN`` whenever incomplete.
  2. CFTC COT (Disaggregated & TFF, 2019..2026): Tuesday report ``T_v`` mapped via
     ``pipeline.v5_ultra.contracts.cot_first_tradable_date`` (Friday 20:30 UTC -> Monday).
  3. ALFRED archival vintages (``BAMLH0A0HYM2``, ``T10Y2Y``, ``DGS2``, ``DGS10``,
     ``DCOILBRENTEU``, ``VIXCLS``): reuses cached quarterly JSONs from
     ``data/corpus_2020_2026/hazard_cache/alfred_quarterly/`` and caches additional
     vintages under ``data/v5_ultra/cache/alfred/``. Series with historical revisions
     (e.g. ``DCOILBRENTEU``) are gated strictly by ``vintage_date <= t_cutoff``; verified
     zero-revision daily market quotes (e.g. H.15 Treasury yields, ``VIXCLS``, ICE HY OAS)
     additionally enforce a conservative ``T+1`` business-day release lag
     (``obs_date <= d_{i-2}``). Note: FRED/ALFRED ICE licensing restricts ``BAMLH0A0HYM2``
     to a trailing ~3-year window (starts ``2023-12-31``); earlier dates remain ``NaN``.
"""

from __future__ import annotations

import csv
import io
import json
import logging
import math
import time
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.parquet as pq

from pipeline.v5_ultra.contracts import (
    V5_DATA_DIR,
    cot_first_tradable_date,
    cot_publication_t_k_utc,
)

logger = logging.getLogger(__name__)

HEADERS: dict[str, str] = {"User-Agent": "NetonGeoIntel/5.0 (research; contact=local)"}

ETF_UNIVERSE: tuple[str, ...] = (
    "USO",
    "BNO",
    "UNG",
    "UGA",
    "XLE",
    "XOP",
    "OIH",
    "ITA",
    "JETS",
    "BDRY",
    "BOAT",
    "SMH",
    "SOXX",
    "GLD",
    "SLV",
    "TLT",
    "IEF",
    "UUP",
    "SPY",
    "QQQ",
)
INDEX_UNIVERSE: tuple[str, ...] = ("^VIX", "^OVX", "^TNX")
ALL_SYMBOLS: tuple[str, ...] = (*ETF_UNIVERSE, *INDEX_UNIVERSE)

DY_CORE_BASKET: tuple[str, ...] = (
    "USO",
    "UNG",
    "XLE",
    "BDRY",
    "ITA",
    "JETS",
    "SMH",
    "TLT",
    "UUP",
    "GLD",
    "SPY",
)

START_DATE_ISO = "2019-01-01"
END_DATE_ISO = "2026-12-29"
INVESTABLE_WARMUP_BARS = 60
ANNUALIZATION = 252.0
SQRT_ANNUALIZATION = math.sqrt(ANNUALIZATION)
EPS_VOL = 1e-8
GK_COEFF = 2.0 * math.log(2.0) - 1.0
PARKINSON_DENOM = 4.0 * math.log(2.0)
BIPOWER_CONST = math.pi / 2.0

CACHE_DIR = V5_DATA_DIR / "cache"
YAHOO_CACHE_PATH = CACHE_DIR / "yahoo_23.json"
COT_CACHE_DIR = CACHE_DIR / "cftc_cot"
ALFRED_CACHE_DIR = CACHE_DIR / "alfred"
ALFRED_LEGACY_DIR = Path("data/corpus_2020_2026/hazard_cache/alfred_quarterly")
OUT_PARQUET_PATH = V5_DATA_DIR / "market_micro_2019_2026.parquet"
OUT_SUMMARY_PATH = V5_DATA_DIR / "market_micro_summary.json"

ASSET_CLASS_MAP: dict[str, str] = {
    "USO": "ENERGY_FUTURES",
    "BNO": "ENERGY_FUTURES",
    "UNG": "ENERGY_FUTURES",
    "UGA": "ENERGY_FUTURES",
    "XLE": "ENERGY_EQUITY",
    "XOP": "ENERGY_EQUITY",
    "OIH": "ENERGY_EQUITY",
    "ITA": "DEFENSE_EQUITY",
    "JETS": "AVIATION_EQUITY",
    "BDRY": "FREIGHT",
    "BOAT": "FREIGHT",
    "SMH": "SEMI_EQUITY",
    "SOXX": "SEMI_EQUITY",
    "GLD": "PRECIOUS_METALS",
    "SLV": "PRECIOUS_METALS",
    "TLT": "RATES",
    "IEF": "RATES",
    "UUP": "FX",
    "SPY": "BROAD_EQUITY",
    "QQQ": "TECH_EQUITY",
}

SYMBOL_TO_COT_KEY: dict[str, str] = {
    "USO": "WTI",
    "BNO": "WTI",
    "XLE": "WTI",
    "XOP": "WTI",
    "OIH": "WTI",
    "JETS": "WTI",
    "UGA": "RBOB",
    "BDRY": "HO",
    "BOAT": "HO",
    "UNG": "NATGAS",
    "GLD": "GOLD",
    "SLV": "SILVER",
    "SPY": "SP500",
    "ITA": "SP500",
    "QQQ": "NDX",
    "SMH": "NDX",
    "SOXX": "NDX",
    "TLT": "UST10Y",
    "IEF": "UST10Y",
    "UUP": "DXY",
}


@dataclass(frozen=True)
class CotContractSpec:
    """CFTC COT contract selection specification."""

    key: str
    report_kind: str  # "disagg" or "tff"
    codes_priority: tuple[str, ...]
    label: str


COT_SPECS: tuple[CotContractSpec, ...] = (
    CotContractSpec("WTI", "disagg", ("067651",), "WTI-PHYSICAL NYMEX"),
    CotContractSpec("RBOB", "disagg", ("111659",), "GASOLINE RBOB NYMEX"),
    CotContractSpec("HO", "disagg", ("022651",), "NY HARBOR ULSD / HEATING OIL NYMEX"),
    CotContractSpec(
        "NATGAS",
        "disagg",
        ("023651", "03565B", "023A55"),
        "HENRY HUB NATURAL GAS NYMEX",
    ),
    CotContractSpec("GOLD", "disagg", ("088691",), "GOLD COMEX"),
    CotContractSpec("SILVER", "disagg", ("084691",), "SILVER COMEX"),
    CotContractSpec("SP500", "tff", ("13874A",), "E-MINI S&P 500 CME"),
    CotContractSpec("NDX", "tff", ("209742",), "NASDAQ MINI CME"),
    CotContractSpec("UST10Y", "tff", ("043602",), "UST 10Y NOTE CBOT"),
    CotContractSpec("DXY", "tff", ("098662",), "USD INDEX ICE"),
)

ALFRED_SERIES: tuple[str, ...] = (
    "BAMLH0A0HYM2",
    "T10Y2Y",
    "DGS2",
    "DGS10",
    "DCOILBRENTEU",
    "VIXCLS",
)


@dataclass(frozen=True)
class SymbolBars:
    """Validated daily OHLCV/AdjClose bars for a single Yahoo Finance symbol."""

    symbol: str
    dates: list[str]
    open_: npt.NDArray[np.float64]
    high: npt.NDArray[np.float64]
    low: npt.NDArray[np.float64]
    close: npt.NDArray[np.float64]
    adj_close: npt.NDArray[np.float64]
    volume: npt.NDArray[np.float64]


@dataclass(frozen=True)
class CotSeries:
    """Weekly CFTC COT positioning series with exact Monday visibility dates."""

    key: str
    report_dates: list[str]
    first_tradable_dates: list[str]
    net_pct_oi: npt.NDArray[np.float64]
    pctl_52w: npt.NDArray[np.float64]
    flow_4w: npt.NDArray[np.float64]
    codes_used: tuple[str, ...]


@dataclass(frozen=True)
class AlfredSeriesData:
    """ALFRED archival vintage collection for one macro series."""

    series_id: str
    vintages: list[tuple[str, list[tuple[str, float]]]]
    revision_count: int
    merged_obs: list[tuple[str, float]]
    mode: str


def _safe_float(val: Any) -> float:
    if val is None:
        return float("nan")
    try:
        f = float(val)
    except (TypeError, ValueError):
        return float("nan")
    return f if math.isfinite(f) else float("nan")


def _clean_json_float(val: float) -> float | None:
    return float(val) if math.isfinite(val) else None


def fetch_or_load_yahoo_23(
    *,
    cache_path: Path = YAHOO_CACHE_PATH,
    force: bool = False,
) -> dict[str, dict[str, Any]]:
    """Fetch and cache adjusted daily OHLCV for all 20 ETFs + 3 indices (2019..2026)."""
    if cache_path.exists() and not force:
        loaded = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and all(sym in loaded for sym in ALL_SYMBOLS):
            logger.info("Loaded cached Yahoo 23 series from %s", cache_path)
            return loaded

    p1 = int(datetime(2019, 1, 1, tzinfo=UTC).timestamp())
    p2 = int(datetime(2026, 12, 30, tzinfo=UTC).timestamp())
    payload: dict[str, dict[str, Any]] = {}

    with httpx.Client(headers=HEADERS, timeout=25.0, follow_redirects=True) as client:
        for sym in ALL_SYMBOLS:
            url = (
                f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
                f"?period1={p1}&period2={p2}&interval=1d&events=div,splits"
            )
            resp: httpx.Response | None = None
            for attempt in range(3):
                try:
                    resp = client.get(url)
                    if resp.status_code == 200:
                        break
                    logger.warning(
                        "Yahoo %s HTTP %s (attempt %d)", sym, resp.status_code, attempt + 1
                    )
                except httpx.HTTPError as exc:
                    logger.warning("Yahoo %s error (attempt %d): %s", sym, attempt + 1, exc)
                time.sleep(1.0 * (attempt + 1))

            if resp is None or resp.status_code != 200:
                raise RuntimeError(f"Failed to fetch Yahoo Finance data for {sym}")

            raw = resp.json()
            result_list = raw.get("chart", {}).get("result") or []
            if not result_list:
                raise RuntimeError(f"Empty Yahoo chart result for {sym}")
            res0 = result_list[0]
            timestamps = res0.get("timestamp") or []
            indicators = res0.get("indicators") or {}
            quote0 = (indicators.get("quote") or [{}])[0]
            adj_list = (indicators.get("adjclose") or [{}])[0].get("adjclose") or []

            opens = quote0.get("open") or []
            highs = quote0.get("high") or []
            lows = quote0.get("low") or []
            closes = quote0.get("close") or []
            volumes = quote0.get("volume") or []

            # Deduplicate by ISO date keeping the latest valid bar for that date.
            by_date: dict[str, dict[str, float | None]] = {}
            for idx, ts in enumerate(timestamps):
                if ts is None:
                    continue
                dt_iso = datetime.fromtimestamp(int(ts), tz=UTC).strftime("%Y-%m-%d")
                if dt_iso < START_DATE_ISO or dt_iso > END_DATE_ISO:
                    continue
                c_val = _safe_float(closes[idx] if idx < len(closes) else None)
                adj_raw = adj_list[idx] if idx < len(adj_list) else None
                adj_val = _safe_float(adj_raw) if adj_raw is not None else c_val
                if not math.isfinite(c_val) or not math.isfinite(adj_val) or adj_val <= 0.0:
                    continue
                o_val = _safe_float(opens[idx] if idx < len(opens) else None)
                h_val = _safe_float(highs[idx] if idx < len(highs) else None)
                l_val = _safe_float(lows[idx] if idx < len(lows) else None)
                v_val = _safe_float(volumes[idx] if idx < len(volumes) else None)
                by_date[dt_iso] = {
                    "open": _clean_json_float(o_val),
                    "high": _clean_json_float(h_val),
                    "low": _clean_json_float(l_val),
                    "close": _clean_json_float(c_val),
                    "adj_close": _clean_json_float(adj_val),
                    "volume": _clean_json_float(v_val),
                }

            sorted_dates = sorted(by_date)
            payload[sym] = {
                "symbol": sym,
                "fetched_at_utc": datetime.now(UTC).isoformat(),
                "dates": sorted_dates,
                "open": [by_date[d]["open"] for d in sorted_dates],
                "high": [by_date[d]["high"] for d in sorted_dates],
                "low": [by_date[d]["low"] for d in sorted_dates],
                "close": [by_date[d]["close"] for d in sorted_dates],
                "adj_close": [by_date[d]["adj_close"] for d in sorted_dates],
                "volume": [by_date[d]["volume"] for d in sorted_dates],
            }
            logger.info(
                "Fetched %s: %d bars (%s .. %s)",
                sym,
                len(sorted_dates),
                sorted_dates[0] if sorted_dates else "none",
                sorted_dates[-1] if sorted_dates else "none",
            )
            time.sleep(0.08)

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(payload), encoding="utf-8")
    return payload


def _to_symbol_bars(raw: dict[str, Any]) -> SymbolBars:
    dates = [str(d) for d in raw["dates"]]
    return SymbolBars(
        symbol=str(raw["symbol"]),
        dates=dates,
        open_=np.asarray([_safe_float(x) for x in raw["open"]], dtype=np.float64),
        high=np.asarray([_safe_float(x) for x in raw["high"]], dtype=np.float64),
        low=np.asarray([_safe_float(x) for x in raw["low"]], dtype=np.float64),
        close=np.asarray([_safe_float(x) for x in raw["close"]], dtype=np.float64),
        adj_close=np.asarray([_safe_float(x) for x in raw["adj_close"]], dtype=np.float64),
        volume=np.asarray([_safe_float(x) for x in raw["volume"]], dtype=np.float64),
    )


def fetch_cftc_cot_archives(
    *,
    cache_dir: Path = COT_CACHE_DIR,
    start_year: int = 2019,
    end_year: int = 2026,
    force: bool = False,
) -> list[tuple[str, int, Path]]:
    """Download and cache CFTC Disaggregated & TFF annual zip archives."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    archives: list[tuple[str, int, Path]] = []
    specs = (("disagg", "fut_disagg_txt"), ("tff", "fut_fin_txt"))

    with httpx.Client(headers=HEADERS, timeout=60.0, follow_redirects=True) as client:
        for kind, slug in specs:
            for year in range(start_year, end_year + 1):
                path = cache_dir / f"{slug}_{year}.zip"
                if not path.exists() or path.stat().st_size < 10_000 or force:
                    url = f"https://www.cftc.gov/files/dea/history/{slug}_{year}.zip"
                    resp = client.get(url)
                    if resp.status_code != 200:
                        raise RuntimeError(f"CFTC download failed HTTP {resp.status_code}: {url}")
                    path.write_bytes(resp.content)
                    logger.info("Downloaded CFTC %s (%d bytes)", path.name, len(resp.content))
                    time.sleep(0.15)
                archives.append((kind, year, path))
    return archives


def _parse_cot_date(raw: str) -> date | None:
    s = raw.strip()
    if not s:
        return None
    try:
        return date.fromisoformat(s[:10])
    except ValueError:
        return None


def _compute_causal_pctl_52w(
    vals: npt.NDArray[np.float64], min_obs: int = 12
) -> npt.NDArray[np.float64]:
    """Strictly causal trailing 52-week mid-rank percentile in [0, 1]."""
    n = len(vals)
    out = np.full(n, np.nan, dtype=np.float64)
    for i in range(n):
        cur = vals[i]
        if not math.isfinite(cur):
            continue
        start = max(0, i - 51)
        win = vals[start : i + 1]
        finite_win = win[np.isfinite(win)]
        if len(finite_win) < min_obs:
            continue
        lt = float(np.sum(finite_win < cur))
        eq = float(np.sum(finite_win == cur))
        out[i] = (lt + 0.5 * eq) / float(len(finite_win))
    return out


def build_cot_series_map(
    archives: list[tuple[str, int, Path]],
) -> dict[str, CotSeries]:
    """Parse CFTC zip archives into causal weekly series keyed by contract name."""
    # (kind, report_date_iso, contract_code) -> (net_pct_oi, open_interest)
    raw_by_key: dict[tuple[str, str, str], tuple[float, float]] = {}

    for kind, _year, zip_path in archives:
        long_col = (
            "M_Money_Positions_Long_All"
            if kind == "disagg"
            else "Lev_Money_Positions_Long_All"
        )
        short_col = (
            "M_Money_Positions_Short_All" if kind == "disagg" else "Lev_Money_Positions_Short_All"
        )
        wanted_codes: set[str] = set()
        for spec in COT_SPECS:
            if spec.report_kind == kind:
                wanted_codes.update(spec.codes_priority)

        with zipfile.ZipFile(zip_path) as zf:
            txt_names = [n for n in zf.namelist() if n.lower().endswith(".txt")]
            if not txt_names:
                raise RuntimeError(f"No .txt member inside {zip_path}")
            with zf.open(txt_names[0]) as fh:
                reader = csv.DictReader(io.TextIOWrapper(fh, encoding="utf-8", errors="replace"))
                for row in reader:
                    code = (row.get("CFTC_Contract_Market_Code") or "").strip()
                    if code not in wanted_codes:
                        continue
                    rep_dt = _parse_cot_date(row.get("Report_Date_as_YYYY-MM-DD") or "")
                    if rep_dt is None:
                        continue
                    oi = _safe_float(row.get("Open_Interest_All"))
                    long_pos = _safe_float(row.get(long_col))
                    short_pos = _safe_float(row.get(short_col))
                    if not (
                        math.isfinite(oi)
                        and oi > 0.0
                        and math.isfinite(long_pos)
                        and math.isfinite(short_pos)
                    ):
                        continue
                    net_pct = (long_pos - short_pos) / oi
                    raw_by_key[(kind, rep_dt.isoformat(), code)] = (net_pct, oi)

    out: dict[str, CotSeries] = {}
    for spec in COT_SPECS:
        by_date: dict[str, tuple[float, str]] = {}
        for (_kind, rep_iso, code), (net_pct, _oi) in raw_by_key.items():
            if _kind != spec.report_kind or code not in spec.codes_priority:
                continue
            existing = by_date.get(rep_iso)
            if existing is None:
                by_date[rep_iso] = (net_pct, code)
            else:
                # Prefer higher-priority contract code for consistent series continuity.
                if spec.codes_priority.index(code) < spec.codes_priority.index(existing[1]):
                    by_date[rep_iso] = (net_pct, code)

        rep_dates = sorted(by_date)
        if not rep_dates:
            raise RuntimeError(f"No CFTC COT rows found for {spec.key} ({spec.codes_priority})")

        net_arr = np.asarray([by_date[d][0] for d in rep_dates], dtype=np.float64)
        codes_used = tuple(sorted({by_date[d][1] for d in rep_dates}))
        pctl_arr = _compute_causal_pctl_52w(net_arr, min_obs=12)
        flow_4w = np.full(len(net_arr), np.nan, dtype=np.float64)
        if len(net_arr) > 4:
            flow_4w[4:] = net_arr[4:] - net_arr[:-4]

        tradable_dates: list[str] = []
        for rep_iso in rep_dates:
            rep_d = date.fromisoformat(rep_iso)
            pub_utc = cot_publication_t_k_utc(rep_d)
            first_d = cot_first_tradable_date(rep_d)
            if first_d.weekday() != 0:
                raise AssertionError(f"COT first_tradable_date {first_d} is not Monday")
            if datetime.combine(first_d, datetime.min.time(), tzinfo=UTC) <= pub_utc:
                raise AssertionError(
                    f"COT visibility violation for {rep_d}: {first_d} <= {pub_utc}"
                )
            tradable_dates.append(first_d.isoformat())

        out[spec.key] = CotSeries(
            key=spec.key,
            report_dates=rep_dates,
            first_tradable_dates=tradable_dates,
            net_pct_oi=net_arr,
            pctl_52w=pctl_arr,
            flow_4w=flow_4w,
            codes_used=codes_used,
        )
        logger.info(
            "Parsed COT %s (%s): %d weekly reports (%s .. %s)",
            spec.key,
            ",".join(codes_used),
            len(rep_dates),
            rep_dates[0],
            rep_dates[-1],
        )
    return out


def _quarterly_vintage_dates(start_year: int = 2019, end_date: str = END_DATE_ISO) -> list[str]:
    end_d = date.fromisoformat(end_date)
    vintages: list[str] = []
    for yr in range(start_year, end_d.year + 1):
        for mo in (1, 4, 7, 10):
            d = date(yr, mo, 1)
            if d <= end_d:
                vintages.append(d.isoformat())
    if "2026-12-28" not in vintages and date(2026, 12, 28) <= end_d:
        vintages.append("2026-12-28")
    return sorted(set(vintages))


def _parse_alfred_csv(text: str, min_obs_date: str = "2018-09-01") -> list[tuple[str, float]]:
    obs: list[tuple[str, float]] = []
    lines = text.splitlines()
    for line in lines[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        dt_s = parts[0].strip()
        val_s = parts[1].strip()
        if not dt_s or not val_s or val_s == "." or dt_s < min_obs_date:
            continue
        try:
            v = float(val_s)
        except ValueError:
            continue
        if math.isfinite(v):
            obs.append((dt_s, v))
    obs.sort(key=lambda pair: pair[0])
    return obs


def fetch_or_load_alfred_series(
    *,
    cache_dir: Path = ALFRED_CACHE_DIR,
    legacy_dir: Path = ALFRED_LEGACY_DIR,
    force: bool = False,
) -> dict[str, AlfredSeriesData]:
    """Load/fetch quarterly ALFRED archival vintages and verify revision status."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    vintages_all = _quarterly_vintage_dates(start_year=2019, end_date=END_DATE_ISO)
    out: dict[str, AlfredSeriesData] = {}

    with httpx.Client(headers=HEADERS, timeout=25.0, follow_redirects=True) as client:
        for sid in ALFRED_SERIES:
            loaded_vintages: list[tuple[str, list[tuple[str, float]]]] = []
            for vd in vintages_all:
                # ICE license restricts BAMLH0A0HYM2 to trailing 3y window (starts 2023-12-31).
                if sid == "BAMLH0A0HYM2" and vd < "2024-04-01":
                    continue

                legacy_path = legacy_dir / f"{sid}_{vd}.json"
                local_path = cache_dir / f"{sid}_{vd}.json"
                obs: list[tuple[str, float]] | None = None

                if legacy_path.exists() and not force:
                    try:
                        js = json.loads(legacy_path.read_text(encoding="utf-8"))
                        raw_obs = js.get("observations") or []
                        if raw_obs:
                            obs = [(str(p[0]), float(p[1])) for p in raw_obs if len(p) == 2]
                    except Exception:
                        obs = None

                if obs is None and local_path.exists() and not force:
                    try:
                        js = json.loads(local_path.read_text(encoding="utf-8"))
                        raw_obs = js.get("observations") or []
                        obs = [(str(p[0]), float(p[1])) for p in raw_obs if len(p) == 2]
                    except Exception:
                        obs = None

                if obs is None:
                    url = f"https://alfred.stlouisfed.org/graph/alfredgraph.csv?id={sid}&vintage_date={vd}"
                    obs = []
                    status = "MISSING"
                    for attempt in range(3):
                        try:
                            resp = client.get(url)
                            if resp.status_code == 200:
                                obs = _parse_alfred_csv(resp.text, min_obs_date="2018-09-01")
                                status = "OBSERVED" if obs else "EMPTY"
                                break
                            if resp.status_code == 404:
                                status = "HTTP_404"
                                break
                        except httpx.HTTPError as exc:
                            logger.warning(
                                "ALFRED %s@%s error (attempt %d): %s", sid, vd, attempt + 1, exc
                            )
                        time.sleep(0.5 * (attempt + 1))

                    local_path.write_text(
                        json.dumps(
                            {
                                "series_id": sid,
                                "vintage_date": vd,
                                "status": status,
                                "fetched_at_utc": datetime.now(UTC).isoformat(),
                                "observations": [[d, v] for d, v in obs],
                            }
                        ),
                        encoding="utf-8",
                    )
                    time.sleep(0.05)

                if obs:
                    obs.sort(key=lambda pair: pair[0])
                    loaded_vintages.append((vd, obs))

            loaded_vintages.sort(key=lambda item: item[0])
            seen: dict[str, float] = {}
            rev_count = 0
            for _vd, obs_list in loaded_vintages:
                for dt_s, val in obs_list:
                    if dt_s in seen and abs(seen[dt_s] - val) > 1e-9:
                        rev_count += 1
                    seen[dt_s] = val
            merged_obs = sorted(seen.items(), key=lambda pair: pair[0])
            # Zero-revision daily market series use conservative T+1 business-day release lag.
            # Series with historical revisions strictly honor quarterly vintage_date <= t_cutoff.
            mode = (
                "STRICT_QUARTERLY_VINTAGE"
                if rev_count > 0
                else "VERIFIED_ZERO_REVISION_DAILY_T_MINUS_2"
            )
            out[sid] = AlfredSeriesData(
                series_id=sid,
                vintages=loaded_vintages,
                revision_count=rev_count,
                merged_obs=merged_obs,
                mode=mode,
            )
            logger.info(
                "ALFRED %s: %d vintages, %d obs (%s .. %s), revisions=%d, mode=%s",
                sid,
                len(loaded_vintages),
                len(merged_obs),
                merged_obs[0][0] if merged_obs else "none",
                merged_obs[-1][0] if merged_obs else "none",
                rev_count,
                mode,
            )
    return out


def _asof_alfred_arrays(
    data: AlfredSeriesData,
    trading_dates: list[str],
) -> tuple[npt.NDArray[np.float64], npt.NDArray[np.float64], npt.NDArray[np.float64]]:
    """Compute causal (value, chg_20obs, vol_20obs) aligned to ``trading_dates``.

    - If ``revision_count > 0``: strictly selects latest archival vintage with
      ``vintage_date <= t_cutoff`` and latest ``obs_date < t_cutoff`` within that vintage.
    - If ``revision_count == 0`` (verified across every quarterly archival vintage):
      applies a conservative daily release lag requiring ``obs_date <= d_{i-2}`` (at least
      2 trading days / >= 1 full calendar day prior to ``t_cutoff``).
    """
    n_days = len(trading_dates)
    val_out = np.full(n_days, np.nan, dtype=np.float64)
    chg20_out = np.full(n_days, np.nan, dtype=np.float64)
    vol20_out = np.full(n_days, np.nan, dtype=np.float64)

    if data.revision_count == 0:
        if not data.merged_obs:
            return val_out, chg20_out, vol20_out
        obs_dates = [p[0] for p in data.merged_obs]
        obs_vals = np.asarray([p[1] for p in data.merged_obs], dtype=np.float64)
        obs_arr = np.asarray(obs_dates, dtype=object)
        diffs = np.full(len(obs_vals), np.nan, dtype=np.float64)
        if len(obs_vals) > 1:
            diffs[1:] = obs_vals[1:] - obs_vals[:-1]
        for i, dt_iso in enumerate(trading_dates):
            # Conservative H.15/CBOE/ICE release lag: require obs_date strictly < d_{i-1}.
            # For i == 0, require obs_date <= dt_iso - 2 calendar days.
            if i >= 1:
                max_obs_exclusive = trading_dates[i - 1]
            else:
                max_obs_exclusive = (date.fromisoformat(dt_iso) - timedelta(days=1)).isoformat()
            pos = int(np.searchsorted(obs_arr, max_obs_exclusive, side="left")) - 1
            if pos < 0:
                continue
            val_out[i] = obs_vals[pos]
            if pos >= 20:
                chg20_out[i] = obs_vals[pos] - obs_vals[pos - 20]
                win = diffs[pos - 19 : pos + 1]
                if np.all(np.isfinite(win)):
                    vol20_out[i] = float(np.std(win, ddof=1) * SQRT_ANNUALIZATION)
        return val_out, chg20_out, vol20_out

    # Strictly archival vintage path for revised series (e.g., DCOILBRENTEU).
    if not data.vintages:
        return val_out, chg20_out, vol20_out
    v_dates = [v[0] for v in data.vintages]
    v_dates_arr = np.asarray(v_dates, dtype=object)
    v_obs_dates = [np.asarray([p[0] for p in v[1]], dtype=object) for v in data.vintages]
    v_obs_vals = [np.asarray([p[1] for p in v[1]], dtype=np.float64) for v in data.vintages]
    v_obs_diffs: list[npt.NDArray[np.float64]] = []
    for vals in v_obs_vals:
        d = np.full(len(vals), np.nan, dtype=np.float64)
        if len(vals) > 1:
            d[1:] = vals[1:] - vals[:-1]
        v_obs_diffs.append(d)

    for i, dt_iso in enumerate(trading_dates):
        v_idx = int(np.searchsorted(v_dates_arr, dt_iso, side="right")) - 1
        if v_idx < 0:
            continue
        obs_arr = v_obs_dates[v_idx]
        obs_vals = v_obs_vals[v_idx]
        pos = int(np.searchsorted(obs_arr, dt_iso, side="left")) - 1
        if pos < 0:
            continue
        val_out[i] = obs_vals[pos]
        if pos >= 20:
            chg20_out[i] = obs_vals[pos] - obs_vals[pos - 20]
            win = v_obs_diffs[v_idx][pos - 19 : pos + 1]
            if np.all(np.isfinite(win)):
                vol20_out[i] = float(np.std(win, ddof=1) * SQRT_ANNUALIZATION)
    return val_out, chg20_out, vol20_out


def _diebold_yilmaz_tci_var1(
    window_rets: npt.NDArray[np.float64],
    *,
    horizon: int = 10,
    ridge_lambda: float = 1e-2,
) -> float:
    """Exact Diebold-Yilmaz (2012) generalized FEVD total connectedness index in [0, 100]."""
    w, k = window_rets.shape
    if w < 20 or k < 2 or not np.all(np.isfinite(window_rets)):
        return float("nan")

    stds = np.std(window_rets, axis=0, ddof=1)
    if np.any(stds <= 1e-12) or not np.all(np.isfinite(stds)):
        return float("nan")
    z = (window_rets - np.mean(window_rets, axis=0)) / stds

    y = z[1:]  # (w-1, k)
    x = z[:-1]  # (w-1, k)
    xtx = x.T @ x + ridge_lambda * np.eye(k, dtype=np.float64)
    coef_t = np.linalg.solve(xtx, x.T @ y)  # (k, k), y ≈ x @ coef_t
    a_mat = coef_t.T  # y_t = A y_{t-1} + u_t

    # Enforce VAR(1) stationarity strictly if sample eigenvalue hits unit circle.
    eig_vals = np.linalg.eigvals(a_mat)
    max_eig = float(np.max(np.abs(eig_vals)))
    if not math.isfinite(max_eig):
        return float("nan")
    if max_eig >= 0.98:
        a_mat = a_mat * (0.95 / max_eig)

    resid = y - (x @ a_mat.T)
    sigma = (resid.T @ resid) / float(max(1, len(resid) - k))
    sigma = sigma + 1e-6 * np.eye(k, dtype=np.float64)
    sigma_diag = np.diag(sigma)
    if np.any(sigma_diag <= 0.0):
        return float("nan")

    num = np.zeros((k, k), dtype=np.float64)
    phi = np.eye(k, dtype=np.float64)
    for _h in range(horizon):
        ps = phi @ sigma
        num += (ps * ps) / sigma_diag[None, :]
        phi = a_mat @ phi

    row_sums = np.sum(num, axis=1, keepdims=True)
    if np.any(row_sums <= 0.0) or not np.all(np.isfinite(row_sums)):
        return float("nan")
    theta = num / row_sums
    off_diag_sum = float(np.sum(theta) - np.trace(theta))
    tci = 100.0 * off_diag_sum / float(k)
    return float(max(0.0, min(100.0, tci)))


def _compute_dy_spillover_series(
    bars_map: dict[str, SymbolBars],
    calendar: list[str],
    *,
    window: int = 60,
    horizon: int = 10,
) -> npt.NDArray[np.float64]:
    """Strictly causal rolling 60d Diebold-Yilmaz TCI using returns strictly ``< t_cutoff``."""
    n = len(calendar)
    k = len(DY_CORE_BASKET)
    ret_mat = np.full((n, k), np.nan, dtype=np.float64)

    for col_idx, sym in enumerate(DY_CORE_BASKET):
        sb = bars_map[sym]
        date_to_idx = {d: i for i, d in enumerate(sb.dates)}
        for row_idx, d in enumerate(calendar):
            bi = date_to_idx.get(d)
            if bi is None or bi == 0:
                continue
            prev_p = sb.adj_close[bi - 1]
            cur_p = sb.adj_close[bi]
            if math.isfinite(prev_p) and math.isfinite(cur_p) and prev_p > 0.0 and cur_p > 0.0:
                ret_mat[row_idx, col_idx] = math.log(cur_p / prev_p)

    tci_out = np.full(n, np.nan, dtype=np.float64)
    # Row i corresponds to t_cutoff = calendar[i]; uses completed returns [i-window .. i-1].
    for i in range(window + 1, n):
        win = ret_mat[i - window : i, :]
        tci_out[i] = _diebold_yilmaz_tci_var1(win, horizon=horizon)
    return tci_out


def _causal_index_lookup(idx_bars: SymbolBars, calendar: list[str]) -> npt.NDArray[np.float64]:
    """Lookup most recent completed index close strictly ``< t_cutoff_date``."""
    idx_dates_arr = np.asarray(idx_bars.dates, dtype=object)
    out = np.full(len(calendar), np.nan, dtype=np.float64)
    for i, d_iso in enumerate(calendar):
        pos = int(np.searchsorted(idx_dates_arr, d_iso, side="left")) - 1
        if pos >= 0:
            v = idx_bars.adj_close[pos]
            out[i] = v if math.isfinite(v) else idx_bars.close[pos]
    return out


def _compute_symbol_rv22_on_calendar(
    sb: SymbolBars, calendar: list[str]
) -> npt.NDArray[np.float64]:
    """Causal annualized 22d realized volatility aligned to ``calendar`` (uses ``< d_i``)."""
    n_sb = len(sb.dates)
    rets = np.full(n_sb, np.nan, dtype=np.float64)
    if n_sb > 1:
        with np.errstate(divide="ignore", invalid="ignore"):
            rets[1:] = np.log(sb.adj_close[1:] / sb.adj_close[:-1])
    date_to_idx = {d: i for i, d in enumerate(sb.dates)}
    out = np.full(len(calendar), np.nan, dtype=np.float64)
    for ci, d_iso in enumerate(calendar):
        bi = date_to_idx.get(d_iso)
        if bi is None or bi < 23:
            continue
        win = rets[bi - 22 : bi]
        if np.all(np.isfinite(win)):
            out[ci] = float(np.sqrt(np.mean(win * win)) * SQRT_ANNUALIZATION)
    return out


def _cot_asof_on_calendar(
    cot: CotSeries,
    calendar: list[str],
) -> tuple[
    list[str | None],
    list[str | None],
    npt.NDArray[np.float64],
    npt.NDArray[np.float64],
    npt.NDArray[np.float64],
]:
    n = len(calendar)
    rep_out: list[str | None] = [None] * n
    trad_out: list[str | None] = [None] * n
    net_out = np.full(n, np.nan, dtype=np.float64)
    pctl_out = np.full(n, np.nan, dtype=np.float64)
    flow_out = np.full(n, np.nan, dtype=np.float64)

    trad_arr = np.asarray(cot.first_tradable_dates, dtype=object)
    for i, d_iso in enumerate(calendar):
        pos = int(np.searchsorted(trad_arr, d_iso, side="right")) - 1
        if pos < 0:
            continue
        rep_iso = cot.report_dates[pos]
        trad_iso = cot.first_tradable_dates[pos]
        if trad_iso > d_iso:
            raise AssertionError(f"COT lookahead leak: tradable {trad_iso} > cutoff {d_iso}")
        rep_out[i] = rep_iso
        trad_out[i] = trad_iso
        net_out[i] = cot.net_pct_oi[pos]
        pctl_out[i] = cot.pctl_52w[pos]
        flow_out[i] = cot.flow_4w[pos]
    return rep_out, trad_out, net_out, pctl_out, flow_out


def build_panel_table(
    bars_map: dict[str, SymbolBars],
    cot_map: dict[str, CotSeries],
    alfred_map: dict[str, AlfredSeriesData],
) -> tuple[pa.Table, dict[str, Any]]:
    """Build the complete causal 20-ETF panel Parquet table and audit summary."""
    # Canonical trading calendar from SPY (matches all 19 full-history US ETFs).
    calendar = list(bars_map["SPY"].dates)
    cal_idx = {d: i for i, d in enumerate(calendar)}

    vix_cal = _causal_index_lookup(bars_map["^VIX"], calendar)
    ovx_cal = _causal_index_lookup(bars_map["^OVX"], calendar)
    tnx_cal = _causal_index_lookup(bars_map["^TNX"], calendar)
    ovx_vix_cal = np.where(
        np.isfinite(ovx_cal) & np.isfinite(vix_cal) & (vix_cal > 0.0),
        ovx_cal / vix_cal,
        np.nan,
    )

    spy_rv22_cal = _compute_symbol_rv22_on_calendar(bars_map["SPY"], calendar)
    uso_rv22_cal = _compute_symbol_rv22_on_calendar(bars_map["USO"], calendar)
    vix_vrp_cal = np.where(
        np.isfinite(vix_cal) & np.isfinite(spy_rv22_cal),
        (vix_cal / 100.0) ** 2 - spy_rv22_cal**2,
        np.nan,
    )
    ovx_vrp_cal = np.where(
        np.isfinite(ovx_cal) & np.isfinite(uso_rv22_cal),
        (ovx_cal / 100.0) ** 2 - uso_rv22_cal**2,
        np.nan,
    )
    dy_cal = _compute_dy_spillover_series(bars_map, calendar, window=60, horizon=10)

    # Pre-align COT series to calendar.
    cot_aligned: dict[
        str,
        tuple[
            list[str | None],
            list[str | None],
            npt.NDArray[np.float64],
            npt.NDArray[np.float64],
            npt.NDArray[np.float64],
        ],
    ] = {key: _cot_asof_on_calendar(cs, calendar) for key, cs in cot_map.items()}

    # Pre-align ALFRED series to calendar.
    hy_val, hy_chg20, _ = _asof_alfred_arrays(alfred_map["BAMLH0A0HYM2"], calendar)
    t10y2y_val, _, _ = _asof_alfred_arrays(alfred_map["T10Y2Y"], calendar)
    dgs2_val, _, _ = _asof_alfred_arrays(alfred_map["DGS2"], calendar)
    dgs10_val, _, dgs10_vol20 = _asof_alfred_arrays(alfred_map["DGS10"], calendar)
    brent_val, _, _ = _asof_alfred_arrays(alfred_map["DCOILBRENTEU"], calendar)
    vixcls_val, _, _ = _asof_alfred_arrays(alfred_map["VIXCLS"], calendar)

    rows: list[dict[str, Any]] = []
    per_symbol_stats: dict[str, dict[str, Any]] = {}
    cot_violations = 0
    cot_min_lag_days: int | None = None
    cot_non_monday = 0

    for sym in ETF_UNIVERSE:
        sb = bars_map[sym]
        n_sb = len(sb.dates)
        cot_key = SYMBOL_TO_COT_KEY[sym]
        cot_rep, cot_trad, cot_net, cot_pctl, cot_flow = cot_aligned[cot_key]

        rets = np.full(n_sb, np.nan, dtype=np.float64)
        if n_sb > 1:
            with np.errstate(divide="ignore", invalid="ignore"):
                rets[1:] = np.log(sb.adj_close[1:] / sb.adj_close[:-1])

        inv_count = 0
        first_inv_date: str | None = None

        for i in range(n_sb):
            dt_iso = sb.dates[i]
            ci = cal_idx.get(dt_iso)
            if ci is None:
                continue

            is_inv = i >= INVESTABLE_WARMUP_BARS
            if is_inv:
                inv_count += 1
                if first_inv_date is None:
                    first_inv_date = dt_iso

            prev_bar_date: str | None = sb.dates[i - 1] if i >= 1 else None
            o1 = float(sb.open_[i - 1]) if i >= 1 else float("nan")
            h1 = float(sb.high[i - 1]) if i >= 1 else float("nan")
            l1 = float(sb.low[i - 1]) if i >= 1 else float("nan")
            c1 = float(sb.close[i - 1]) if i >= 1 else float("nan")
            a1 = float(sb.adj_close[i - 1]) if i >= 1 else float("nan")
            v1 = float(sb.volume[i - 1]) if i >= 1 else float("nan")

            # Strictly causal log returns ending at completed close i-1.
            def _log_ret(
                lag: int,
                idx: int = i,
                adj: npt.NDArray[np.float64] = sb.adj_close,
            ) -> float:
                if idx < lag + 1:
                    return float("nan")
                p_end = adj[idx - 1]
                p_beg = adj[idx - 1 - lag]
                if math.isfinite(p_end) and math.isfinite(p_beg) and p_end > 0.0 and p_beg > 0.0:
                    return float(math.log(p_end / p_beg))
                return float("nan")

            ret_1d = _log_ret(1)
            ret_5d = _log_ret(5)
            ret_20d = _log_ret(20)
            ret_60d = _log_ret(60)
            ret_120d = _log_ret(120)

            rv_1d = abs(ret_1d) * SQRT_ANNUALIZATION if math.isfinite(ret_1d) else float("nan")
            log_rv_1d = math.log(max(rv_1d, EPS_VOL)) if math.isfinite(rv_1d) else float("nan")

            rv_5d = float("nan")
            log_rv_5d = float("nan")
            down_sv_5d = float("nan")
            bv_5d = float("nan")
            jump_5d = float("nan")
            if i >= 6:
                w5 = rets[i - 5 : i]
                if np.all(np.isfinite(w5)):
                    rv5_sq_daily = float(np.mean(w5 * w5))
                    rv_5d = math.sqrt(rv5_sq_daily) * SQRT_ANNUALIZATION
                    log_rv_5d = math.log(max(rv_5d, EPS_VOL))
                    d5 = np.minimum(w5, 0.0)
                    down_sv_5d = float(np.mean(d5 * d5) * ANNUALIZATION)
                    # Bipower variation requires pairs (|r_k| |r_{k-1}|) for k in [i-5 .. i-1].
                    if i >= 7:
                        prev_w5 = rets[i - 6 : i - 1]
                        if np.all(np.isfinite(prev_w5)):
                            bv_5d = float(BIPOWER_CONST * np.mean(np.abs(w5) * np.abs(prev_w5)))
                            jump_5d = max(0.0, rv5_sq_daily - bv_5d)

            rv_22d = float("nan")
            log_rv_22d = float("nan")
            down_sv_22d = float("nan")
            if i >= 23:
                w22 = rets[i - 22 : i]
                if np.all(np.isfinite(w22)):
                    rv_22d = float(np.sqrt(np.mean(w22 * w22)) * SQRT_ANNUALIZATION)
                    log_rv_22d = math.log(max(rv_22d, EPS_VOL))
                    d22 = np.minimum(w22, 0.0)
                    down_sv_22d = float(np.mean(d22 * d22) * ANNUALIZATION)

            rv5_rv22 = (
                rv_5d / max(1e-6, rv_22d)
                if math.isfinite(rv_5d) and math.isfinite(rv_22d)
                else float("nan")
            )

            gk_var = float("nan")
            park_var = float("nan")
            if (
                i >= 1
                and math.isfinite(o1)
                and math.isfinite(h1)
                and math.isfinite(l1)
                and math.isfinite(c1)
                and o1 > 0.0
                and h1 > 0.0
                and l1 > 0.0
                and c1 > 0.0
                and h1 >= l1
            ):
                ln_hl = math.log(h1 / l1)
                ln_co = math.log(c1 / o1)
                gk_var = max(0.0, 0.5 * ln_hl * ln_hl - GK_COEFF * ln_co * ln_co)
                park_var = (ln_hl * ln_hl) / PARKINSON_DENOM

            downside_r = min(ret_1d, 0.0) if math.isfinite(ret_1d) else float("nan")

            vol_shock_20d = float("nan")
            if i >= 21 and math.isfinite(v1):
                vw = sb.volume[i - 21 : i - 1]
                if np.all(np.isfinite(vw)):
                    v_mean = float(np.mean(vw))
                    if v_mean > 0.0:
                        vol_shock_20d = v1 / v_mean

            # Audit COT publication lag strictly.
            rep_s = cot_rep[ci]
            trad_s = cot_trad[ci]
            if rep_s is not None and trad_s is not None:
                rep_d = date.fromisoformat(rep_s)
                trad_d = date.fromisoformat(trad_s)
                cut_d = date.fromisoformat(dt_iso)
                if trad_d.weekday() != 0:
                    cot_non_monday += 1
                if trad_d > cut_d:
                    cot_violations += 1
                lag_days = (cut_d - rep_d).days
                if cot_min_lag_days is None or lag_days < cot_min_lag_days:
                    cot_min_lag_days = lag_days

            # Right-censored forward targets starting strictly at entry bar i (date == t_cutoff).
            rv_next_5d = float("nan")
            log_rv_next_5d = float("nan")
            rv_next_5d_sq = float("nan")
            rv_next_5d_ratio = float("nan")
            if i + 4 < n_sb:
                fwd_r5 = rets[i : i + 5]
                if np.all(np.isfinite(fwd_r5)):
                    rv_next_5d_sq = float(np.mean(fwd_r5 * fwd_r5) * ANNUALIZATION)
                    rv_next_5d = math.sqrt(rv_next_5d_sq)
                    log_rv_next_5d = math.log(max(rv_next_5d, EPS_VOL))
                    if math.isfinite(rv_22d):
                        rv_next_5d_ratio = rv_next_5d / max(1e-6, rv_22d)

            def _fwd_ret(
                h: int,
                idx: int = i,
                limit: int = n_sb,
                adj: npt.NDArray[np.float64] = sb.adj_close,
            ) -> float:
                if idx + h >= limit:
                    return float("nan")
                p0 = adj[idx]
                ph = adj[idx + h]
                if math.isfinite(p0) and math.isfinite(ph) and p0 > 0.0 and ph > 0.0:
                    return float(ph / p0 - 1.0)
                return float("nan")

            rows.append(
                {
                    "date": dt_iso,
                    "symbol": sym,
                    "asset_class": ASSET_CLASS_MAP[sym],
                    "is_investable": is_inv,
                    "days_since_inception": i,
                    "prev_bar_date": prev_bar_date,
                    "open_lag1": o1,
                    "high_lag1": h1,
                    "low_lag1": l1,
                    "close_lag1": c1,
                    "adj_close_lag1": a1,
                    "volume_lag1": v1,
                    "ret_1d": ret_1d,
                    "ret_5d": ret_5d,
                    "ret_20d": ret_20d,
                    "ret_60d": ret_60d,
                    "ret_120d": ret_120d,
                    "rv_1d": rv_1d,
                    "rv_5d": rv_5d,
                    "rv_22d": rv_22d,
                    "log_rv_1d": log_rv_1d,
                    "log_rv_5d": log_rv_5d,
                    "log_rv_22d": log_rv_22d,
                    "gk_var": gk_var,
                    "parkinson_var": park_var,
                    "downside_r": downside_r,
                    "downside_semivar_5d": down_sv_5d,
                    "downside_semivar_22d": down_sv_22d,
                    "bv_var_5d": bv_5d,
                    "jump_proxy_5d": jump_5d,
                    "vol_shock_20d": vol_shock_20d,
                    "vix_level": float(vix_cal[ci]),
                    "ovx_level": float(ovx_cal[ci]),
                    "tnx_level": float(tnx_cal[ci]),
                    "ovx_vix_ratio": float(ovx_vix_cal[ci]),
                    "rv5_rv22_ratio": rv5_rv22,
                    "vix_vrp": float(vix_vrp_cal[ci]),
                    "ovx_vrp": float(ovx_vrp_cal[ci]),
                    "dy_spillover_index": float(dy_cal[ci]),
                    "cot_contract": cot_key,
                    "cot_report_date": rep_s,
                    "cot_first_tradable_date": trad_s,
                    "cot_net_pct_oi": float(cot_net[ci]),
                    "cot_pctl_52w": float(cot_pctl[ci]),
                    "cot_flow_4w": float(cot_flow[ci]),
                    "alfred_hy_oas": float(hy_val[ci]),
                    "alfred_hy_oas_chg20": float(hy_chg20[ci]),
                    "alfred_t10y2y": float(t10y2y_val[ci]),
                    "alfred_dgs2": float(dgs2_val[ci]),
                    "alfred_dgs10": float(dgs10_val[ci]),
                    "alfred_dgs10_vol20": float(dgs10_vol20[ci]),
                    "alfred_brent": float(brent_val[ci]),
                    "alfred_vixcls": float(vixcls_val[ci]),
                    "rv_next_5d": rv_next_5d,
                    "log_rv_next_5d": log_rv_next_5d,
                    "rv_next_5d_sq": rv_next_5d_sq,
                    "rv_next_5d_ratio": rv_next_5d_ratio,
                    "fwd_ret_1d": _fwd_ret(1),
                    "fwd_ret_5d": _fwd_ret(5),
                    "fwd_ret_20d": _fwd_ret(20),
                }
            )

        per_symbol_stats[sym] = {
            "n_rows": n_sb,
            "n_investable": inv_count,
            "first_date": sb.dates[0] if sb.dates else None,
            "first_investable_date": first_inv_date,
            "last_date": sb.dates[-1] if sb.dates else None,
            "cot_contract": cot_key,
        }

    schema = pa.schema(
        [
            ("date", pa.string()),
            ("symbol", pa.string()),
            ("asset_class", pa.string()),
            ("is_investable", pa.bool_()),
            ("days_since_inception", pa.int32()),
            ("prev_bar_date", pa.string()),
            ("open_lag1", pa.float64()),
            ("high_lag1", pa.float64()),
            ("low_lag1", pa.float64()),
            ("close_lag1", pa.float64()),
            ("adj_close_lag1", pa.float64()),
            ("volume_lag1", pa.float64()),
            ("ret_1d", pa.float64()),
            ("ret_5d", pa.float64()),
            ("ret_20d", pa.float64()),
            ("ret_60d", pa.float64()),
            ("ret_120d", pa.float64()),
            ("rv_1d", pa.float64()),
            ("rv_5d", pa.float64()),
            ("rv_22d", pa.float64()),
            ("log_rv_1d", pa.float64()),
            ("log_rv_5d", pa.float64()),
            ("log_rv_22d", pa.float64()),
            ("gk_var", pa.float64()),
            ("parkinson_var", pa.float64()),
            ("downside_r", pa.float64()),
            ("downside_semivar_5d", pa.float64()),
            ("downside_semivar_22d", pa.float64()),
            ("bv_var_5d", pa.float64()),
            ("jump_proxy_5d", pa.float64()),
            ("vol_shock_20d", pa.float64()),
            ("vix_level", pa.float64()),
            ("ovx_level", pa.float64()),
            ("tnx_level", pa.float64()),
            ("ovx_vix_ratio", pa.float64()),
            ("rv5_rv22_ratio", pa.float64()),
            ("vix_vrp", pa.float64()),
            ("ovx_vrp", pa.float64()),
            ("dy_spillover_index", pa.float64()),
            ("cot_contract", pa.string()),
            ("cot_report_date", pa.string()),
            ("cot_first_tradable_date", pa.string()),
            ("cot_net_pct_oi", pa.float64()),
            ("cot_pctl_52w", pa.float64()),
            ("cot_flow_4w", pa.float64()),
            ("alfred_hy_oas", pa.float64()),
            ("alfred_hy_oas_chg20", pa.float64()),
            ("alfred_t10y2y", pa.float64()),
            ("alfred_dgs2", pa.float64()),
            ("alfred_dgs10", pa.float64()),
            ("alfred_dgs10_vol20", pa.float64()),
            ("alfred_brent", pa.float64()),
            ("alfred_vixcls", pa.float64()),
            ("rv_next_5d", pa.float64()),
            ("log_rv_next_5d", pa.float64()),
            ("rv_next_5d_sq", pa.float64()),
            ("rv_next_5d_ratio", pa.float64()),
            ("fwd_ret_1d", pa.float64()),
            ("fwd_ret_5d", pa.float64()),
            ("fwd_ret_20d", pa.float64()),
        ]
    )

    # Sort deterministically by (date, symbol).
    rows.sort(key=lambda r: (str(r["date"]), str(r["symbol"])))
    table = pa.Table.from_pylist(rows, schema=schema)

    # Audit infinities, tail right-censoring, and NaN counts across numeric columns.
    inf_counts: dict[str, int] = {}
    nan_counts: dict[str, int] = {}
    for field in schema:
        if pa.types.is_floating(field.type):
            arr = table.column(field.name).to_numpy(zero_copy_only=False)
            inf_n = int(np.sum(np.isinf(arr)))
            nan_n = int(np.sum(np.isnan(arr)))
            if inf_n > 0:
                inf_counts[field.name] = inf_n
            nan_counts[field.name] = nan_n

    # Verify right-censoring on the final trading date.
    last_date = calendar[-1]
    dates_col = table.column("date").to_pylist()
    last_mask = np.asarray([d == last_date for d in dates_col], dtype=bool)
    tail_censor_ok: dict[str, bool] = {}
    for tgt in (
        "rv_next_5d",
        "log_rv_next_5d",
        "rv_next_5d_sq",
        "fwd_ret_1d",
        "fwd_ret_5d",
        "fwd_ret_20d",
    ):
        t_arr = table.column(tgt).to_numpy(zero_copy_only=False)
        tail_censor_ok[tgt] = bool(np.all(np.isnan(t_arr[last_mask])))

    # Verify zero NaN in core completed investable rows (>= 121 bars & strictly before tail 20d).
    inv_col = table.column("is_investable").to_numpy(zero_copy_only=False)
    dsi_col = table.column("days_since_inception").to_numpy(zero_copy_only=False)
    cutoff_tail = calendar[-21]
    interior_mask = (
        inv_col
        & (dsi_col >= 121)
        & np.asarray([d < cutoff_tail for d in dates_col], dtype=bool)
    )
    interior_n = int(np.sum(interior_mask))
    interior_nans: dict[str, int] = {}
    core_check_cols = (
        "ret_1d",
        "ret_5d",
        "ret_20d",
        "ret_60d",
        "ret_120d",
        "rv_1d",
        "rv_5d",
        "rv_22d",
        "log_rv_1d",
        "log_rv_5d",
        "log_rv_22d",
        "gk_var",
        "parkinson_var",
        "downside_r",
        "downside_semivar_5d",
        "downside_semivar_22d",
        "bv_var_5d",
        "jump_proxy_5d",
        "vol_shock_20d",
        "vix_level",
        "ovx_level",
        "tnx_level",
        "ovx_vix_ratio",
        "rv5_rv22_ratio",
        "vix_vrp",
        "ovx_vrp",
        "dy_spillover_index",
        "cot_net_pct_oi",
        "cot_pctl_52w",
        "cot_flow_4w",
        "log_rv_next_5d",
        "rv_next_5d_sq",
        "fwd_ret_1d",
        "fwd_ret_5d",
        "fwd_ret_20d",
    )
    for col_name in core_check_cols:
        arr = table.column(col_name).to_numpy(zero_copy_only=False)
        n_bad = int(np.sum(~np.isfinite(arr[interior_mask])))
        if n_bad > 0:
            interior_nans[col_name] = n_bad

    # Index coverage info.
    index_stats = {
        sym: {
            "n_bars": len(bars_map[sym].dates),
            "first_date": bars_map[sym].dates[0],
            "last_date": bars_map[sym].dates[-1],
        }
        for sym in INDEX_UNIVERSE
    }

    # COT summary.
    cot_summary = {
        key: {
            "codes_used": list(cs.codes_used),
            "n_reports": len(cs.report_dates),
            "first_report_date": cs.report_dates[0],
            "last_report_date": cs.report_dates[-1],
            "first_tradable_date": cs.first_tradable_dates[0],
            "last_tradable_date": cs.first_tradable_dates[-1],
        }
        for key, cs in cot_map.items()
    }

    # ALFRED summary.
    alfred_summary = {
        sid: {
            "n_vintages": len(ad.vintages),
            "n_obs": len(ad.merged_obs),
            "first_obs_date": ad.merged_obs[0][0] if ad.merged_obs else None,
            "last_obs_date": ad.merged_obs[-1][0] if ad.merged_obs else None,
            "revision_count": ad.revision_count,
            "lag_mode": ad.mode,
            "note": (
                "FRED/ALFRED ICE license restricts BAMLH0A0HYM2 to trailing 3y window "
                "(~2023-12-31+); prior dates remain NaN."
                if sid == "BAMLH0A0HYM2"
                else None
            ),
        }
        for sid, ad in alfred_map.items()
    }

    dy_finite = dy_cal[np.isfinite(dy_cal)]
    summary: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "output_parquet": str(OUT_PARQUET_PATH),
        "n_rows": table.num_rows,
        "n_cols": table.num_columns,
        "n_etfs": len(ETF_UNIVERSE),
        "n_indices": len(INDEX_UNIVERSE),
        "n_trading_days": len(calendar),
        "date_min": calendar[0],
        "date_max": calendar[-1],
        "n_investable_rows": int(np.sum(inv_col)),
        "dy_spillover_stats": {
            "n_finite_days": len(dy_finite),
            "mean": round(float(np.mean(dy_finite)), 3) if len(dy_finite) else None,
            "min": round(float(np.min(dy_finite)), 3) if len(dy_finite) else None,
            "max": round(float(np.max(dy_finite)), 3) if len(dy_finite) else None,
        },
        "lag_verification": {
            "cot_violations_tradable_gt_cutoff": cot_violations,
            "cot_non_monday_tradable_dates": cot_non_monday,
            "cot_min_calendar_lag_days": cot_min_lag_days,
            "tail_right_censor_all_nan": tail_censor_ok,
        },
        "quality_checks": {
            "inf_counts": inf_counts,
            "interior_sample_rows": interior_n,
            "interior_non_finite_core_cols": interior_nans,
            "nan_counts": nan_counts,
        },
        "per_symbol": per_symbol_stats,
        "indices": index_stats,
        "cot": cot_summary,
        "alfred": alfred_summary,
    }
    return table, summary


def run_build(*, force_download: bool = False) -> dict[str, Any]:
    """Execute end-to-end download, caching, causal feature assembly & Parquet write."""
    yahoo_raw = fetch_or_load_yahoo_23(force=force_download)
    bars_map: dict[str, SymbolBars] = {
        sym: _to_symbol_bars(yahoo_raw[sym]) for sym in ALL_SYMBOLS
    }
    cot_archives = fetch_cftc_cot_archives(force=force_download)
    cot_map = build_cot_series_map(cot_archives)
    alfred_map = fetch_or_load_alfred_series(force=force_download)

    table, summary = build_panel_table(bars_map, cot_map, alfred_map)
    OUT_PARQUET_PATH.parent.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, OUT_PARQUET_PATH, compression="zstd")
    OUT_SUMMARY_PATH.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    logger.info(
        "Wrote %s (%d rows x %d cols) and %s",
        OUT_PARQUET_PATH,
        table.num_rows,
        table.num_columns,
        OUT_SUMMARY_PATH,
    )
    return summary


def main() -> int:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    summary = run_build(force_download=False)
    print(
        json.dumps(
            {
                "n_rows": summary["n_rows"],
                "n_cols": summary["n_cols"],
                "n_investable_rows": summary["n_investable_rows"],
                "date_min": summary["date_min"],
                "date_max": summary["date_max"],
                "dy_spillover_stats": summary["dy_spillover_stats"],
                "lag_verification": summary["lag_verification"],
                "inf_counts": summary["quality_checks"]["inf_counts"],
                "interior_non_finite_core_cols": summary["quality_checks"][
                    "interior_non_finite_core_cols"
                ],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
