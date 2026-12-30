"""Neton v6 TITAN — 63-ETF Macro/Multi-Asset, Vol Surface, CFTC COT & ALFRED Data Lake.

Builds the strictly causal, bitemporal daily panel ``2010-01-01 .. 2026-12-29``:
- Universe: up to 63 liquid ETFs across 6 asset classes + 6 vol/rate indices from
  Yahoo Finance v8 chart API (polite pacing, resilient skip-on-404 with >= 55 live floor).
- Dynamic investability mask: ``is_investable = (bar_idx >= 60)`` (zero survivorship bias;
  handles late-inception ETFs such as ``BNDX``, ``BKLN``, ``BDRY``, ``BOAT`` cleanly).
- Strictly causal publication lags (``T_k``):
  1. Yahoo daily OHLCV/AdjClose: ALL feature columns use strictly ``prev_bar_date < date``
     (bar ``i - 1`` or earlier). Execution/mark-to-market columns (``adj_close_t``, ``open_t``)
     and realized/forward targets (``ret_close_t``, ``fwd_ret_*``, ``rv_next_5d*``) are
     explicitly separated and right-censored to ``NaN`` when future bars do not exist.
  2. CFTC COT Disaggregated & TFF (2010..2026): reuses ``data/v5_ultra/cache/cftc_cot/``
     (read-only) for 2019..2026 and downloads 2010..2018 into ``data/v6_titan/cache/cftc_cot/``.
     Enforces ``cot_first_tradable_date(report_date) <= date`` (strictly Monday).
  3. ALFRED macro series (``DGS10``, ``DGS2``, ``T10Y2Y``, ``BAMLH0A0HYM2``, ``VIXCLS``,
     ``DCOILBRENTEU``): fetched for ``2010-01-01 .. 2026-12-29`` with strict ``T+1``
     business-day release lag (``obs_date <= d_{i-2}``, i.e. ``obs_date < d_{i-1}``).
     Computes causal ``credit_stress_proxy`` using ``alfred_hy_oas_chg20`` when finite,
     falling back to ``-(HYG ret_20d - IEF ret_20d)`` (strictly ``t-1``).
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
from urllib.parse import quote

import httpx
import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.parquet as pq

from pipeline.v6_titan.contracts import (
    V6_DATA_DIR,
    cot_first_tradable_date,
    cot_publication_t_k_utc,
)

logger = logging.getLogger(__name__)

HEADERS: dict[str, str] = {"User-Agent": "NetonGeoIntel/6.0 (research; contact=local)"}

START_DATE_ISO = "2010-01-01"
END_DATE_ISO = "2026-12-29"
MIN_REQUIRED_ETFS = 55
INVESTABLE_WARMUP_BARS = 60
ANNUALIZATION = 252.0
SQRT_ANNUALIZATION = math.sqrt(ANNUALIZATION)
EPS_VOL = 1e-8
GK_COEFF = 2.0 * math.log(2.0) - 1.0
PARKINSON_DENOM = 4.0 * math.log(2.0)
BIPOWER_CONST = math.pi / 2.0

CACHE_DIR = V6_DATA_DIR / "cache"
YAHOO_CACHE_PATH = CACHE_DIR / "yahoo_macro_etfs.json"
COT_CACHE_DIR = CACHE_DIR / "cftc_cot"
COT_V5_CACHE_DIR = Path("data/v5_ultra/cache/cftc_cot")
ALFRED_CACHE_DIR = CACHE_DIR / "alfred"
OUT_PARQUET_PATH = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
OUT_SUMMARY_PATH = V6_DATA_DIR / "macro_etfs_summary.json"

# 63-ETF Multi-Asset Universe grouped by asset class
RATES_ETFS: tuple[str, ...] = ("SHY", "IEF", "TLT", "TIP", "BNDX", "EMB", "BWX")
CREDIT_ETFS: tuple[str, ...] = ("LQD", "HYG", "JNK", "BKLN")
FX_ETFS: tuple[str, ...] = ("UUP", "FXE", "FXY", "FXF", "FXA", "FXC")
COMMODITIES_ETFS: tuple[str, ...] = (
    "USO",
    "BNO",
    "UNG",
    "UGA",
    "DBE",
    "DBC",
    "DBA",
    "CORN",
    "WEAT",
    "SOYB",
    "CPER",
    "GLD",
    "SLV",
    "PPLT",
    "URA",
)
EQUITIES_BROAD_ETFS: tuple[str, ...] = (
    "SPY",
    "QQQ",
    "IWM",
    "EFA",
    "EEM",
    "EWJ",
    "EWT",
    "EWY",
    "EWG",
    "FXI",
)
EQUITIES_SECTOR_ETFS: tuple[str, ...] = (
    "XLE",
    "XOP",
    "OIH",
    "XLF",
    "XLK",
    "XLI",
    "XLU",
    "XLP",
    "XLV",
    "XLY",
    "XLB",
    "XME",
    "ITA",
    "JETS",
    "SMH",
    "SOXX",
    "IGV",
    "BDRY",
    "BOAT",
    "TAN",
    "ICLN",
)

ETF_UNIVERSE: tuple[str, ...] = (
    *RATES_ETFS,
    *CREDIT_ETFS,
    *FX_ETFS,
    *COMMODITIES_ETFS,
    *EQUITIES_BROAD_ETFS,
    *EQUITIES_SECTOR_ETFS,
)

INDEX_UNIVERSE: tuple[str, ...] = ("^VIX", "^VIX3M", "^VVIX", "^SKEW", "^OVX", "^TNX")

SECTOR_DISPERSION_BASKET: tuple[str, ...] = (
    "XLE",
    "XLF",
    "XLK",
    "XLI",
    "XLU",
    "XLP",
    "XLV",
    "XLY",
    "XLB",
)

ASSET_CLASS_MAP: dict[str, str] = {
    **{s: "rates" for s in RATES_ETFS},
    **{s: "credit" for s in CREDIT_ETFS},
    **{s: "fx" for s in FX_ETFS},
    **{s: "commodities" for s in COMMODITIES_ETFS},
    **{s: "equities_broad" for s in EQUITIES_BROAD_ETFS},
    **{s: "equities_sector" for s in EQUITIES_SECTOR_ETFS},
}

# Map each ETF to its closest CFTC COT contract (or None if no direct contract)
SYMBOL_TO_COT_KEY: dict[str, str | None] = {
    # Rates
    "SHY": "UST2Y",
    "IEF": "UST10Y",
    "TLT": "UST10Y",
    "TIP": "UST10Y",
    "BNDX": None,
    "EMB": None,
    "BWX": None,
    # Credit
    "LQD": None,
    "HYG": None,
    "JNK": None,
    "BKLN": None,
    # FX
    "UUP": "DXY",
    "FXE": "EUR",
    "FXY": "JPY",
    "FXF": None,
    "FXA": None,
    "FXC": None,
    # Commodities
    "USO": "WTI",
    "BNO": "WTI",
    "UNG": "NATGAS",
    "UGA": "RBOB",
    "DBE": "WTI",
    "DBC": "WTI",
    "DBA": "CORN",
    "CORN": "CORN",
    "WEAT": "WHEAT",
    "SOYB": "SOYBEANS",
    "CPER": "COPPER",
    "GLD": "GOLD",
    "SLV": "SILVER",
    "PPLT": None,
    "URA": None,
    # Equities broad
    "SPY": "SP500",
    "QQQ": "NDX",
    "IWM": "SP500",
    "EFA": None,
    "EEM": None,
    "EWJ": None,
    "EWT": None,
    "EWY": None,
    "EWG": None,
    "FXI": None,
    # Equities sector
    "XLE": "WTI",
    "XOP": "WTI",
    "OIH": "WTI",
    "XLF": "SP500",
    "XLK": "NDX",
    "XLI": "SP500",
    "XLU": "SP500",
    "XLP": "SP500",
    "XLV": "SP500",
    "XLY": "SP500",
    "XLB": "COPPER",
    "XME": "COPPER",
    "ITA": "SP500",
    "JETS": "WTI",
    "SMH": "NDX",
    "SOXX": "NDX",
    "IGV": "NDX",
    "BDRY": "HO",
    "BOAT": "HO",
    "TAN": None,
    "ICLN": None,
}


@dataclass(frozen=True)
class CotContractSpec:
    """CFTC COT contract selection specification."""

    key: str
    report_kind: str  # "disagg" or "tff"
    codes_priority: tuple[str, ...]
    label: str


COT_SPECS: tuple[CotContractSpec, ...] = (
    # Disaggregated (10)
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
    CotContractSpec("COPPER", "disagg", ("085692",), "COPPER COMEX"),
    CotContractSpec("CORN", "disagg", ("002602",), "CORN CBOT"),
    CotContractSpec("WHEAT", "disagg", ("001602",), "WHEAT SRW CBOT"),
    CotContractSpec("SOYBEANS", "disagg", ("005602",), "SOYBEANS CBOT"),
    # TFF (7)
    CotContractSpec("SP500", "tff", ("13874A",), "E-MINI S&P 500 CME"),
    CotContractSpec("NDX", "tff", ("209742",), "NASDAQ MINI CME"),
    CotContractSpec("UST10Y", "tff", ("043602",), "UST 10Y NOTE CBOT"),
    CotContractSpec("UST2Y", "tff", ("042601",), "UST 2Y NOTE CBOT"),
    CotContractSpec("DXY", "tff", ("098662",), "USD INDEX ICE"),
    CotContractSpec("EUR", "tff", ("099741",), "EURO FX CME"),
    CotContractSpec("JPY", "tff", ("097741",), "JAPANESE YEN CME"),
)

ALFRED_SERIES: tuple[str, ...] = (
    "DGS10",
    "DGS2",
    "T10Y2Y",
    "BAMLH0A0HYM2",
    "VIXCLS",
    "DCOILBRENTEU",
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
    """ALFRED daily observation series for 2010..2026."""

    series_id: str
    obs: list[tuple[str, float]]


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


def _fetch_single_yahoo(
    client: httpx.Client,
    sym: str,
    p1: int,
    p2: int,
) -> dict[str, Any] | None:
    encoded = quote(sym, safe="")
    url = (
        f"https://query1.finance.yahoo.com/v8/finance/chart/{encoded}"
        f"?period1={p1}&period2={p2}&interval=1d&events=div,splits"
    )
    resp: httpx.Response | None = None
    for attempt in range(3):
        try:
            resp = client.get(url)
            if resp.status_code == 200:
                break
            if resp.status_code == 404:
                logger.warning("Yahoo %s returned HTTP 404; skipping", sym)
                return None
            logger.warning("Yahoo %s HTTP %s (attempt %d)", sym, resp.status_code, attempt + 1)
        except httpx.HTTPError as exc:
            logger.warning("Yahoo %s error (attempt %d): %s", sym, attempt + 1, exc)
        time.sleep(0.8 * (attempt + 1))

    if resp is None or resp.status_code != 200:
        logger.warning("Failed to fetch Yahoo Finance data for %s; skipping", sym)
        return None

    raw = resp.json()
    result_list = raw.get("chart", {}).get("result") or []
    if not result_list:
        logger.warning("Empty Yahoo chart result for %s; skipping", sym)
        return None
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
    if not sorted_dates:
        logger.warning(
            "Yahoo %s had 0 valid bars in [%s, %s]; skipping",
            sym,
            START_DATE_ISO,
            END_DATE_ISO,
        )
        return None

    return {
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


def fetch_or_load_yahoo_macro(
    *,
    cache_path: Path = YAHOO_CACHE_PATH,
    force: bool = False,
) -> tuple[dict[str, dict[str, Any]], list[str]]:
    """Fetch and cache adjusted daily OHLCV for up to 63 ETFs + 6 indices (2010..2026)."""
    if cache_path.exists() and not force:
        loaded = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and "series" in loaded:
            series_map: dict[str, dict[str, Any]] = loaded["series"]
            skipped: list[str] = [str(s) for s in loaded.get("skipped", [])]
            etf_ok = [s for s in ETF_UNIVERSE if s in series_map]
            idx_ok = [s for s in INDEX_UNIVERSE if s in series_map]
            if len(etf_ok) >= MIN_REQUIRED_ETFS and "^VIX" in idx_ok and "SPY" in etf_ok:
                logger.info(
                    "Loaded cached Yahoo macro universe (%d ETFs, %d indices, %d skipped) from %s",
                    len(etf_ok),
                    len(idx_ok),
                    len(skipped),
                    cache_path,
                )
                return series_map, skipped

    p1 = int(datetime(2010, 1, 1, tzinfo=UTC).timestamp())
    p2 = int(datetime(2026, 12, 30, tzinfo=UTC).timestamp())
    series_out: dict[str, dict[str, Any]] = {}
    skipped_out: list[str] = []
    all_symbols = (*ETF_UNIVERSE, *INDEX_UNIVERSE)

    with httpx.Client(headers=HEADERS, timeout=25.0, follow_redirects=True) as client:
        for sym in all_symbols:
            entry = _fetch_single_yahoo(client, sym, p1, p2)
            if entry is None:
                skipped_out.append(sym)
                continue
            series_out[sym] = entry
            d_list = entry["dates"]
            logger.info(
                "Fetched %s: %d bars (%s .. %s)",
                sym,
                len(d_list),
                d_list[0],
                d_list[-1],
            )
            time.sleep(0.08)

    etf_present = [s for s in ETF_UNIVERSE if s in series_out]
    if len(etf_present) < MIN_REQUIRED_ETFS:
        raise RuntimeError(
            f"Only {len(etf_present)} ETFs fetched (< required {MIN_REQUIRED_ETFS}); "
            f"skipped={skipped_out}"
        )
    if "SPY" not in series_out:
        raise RuntimeError("Canonical calendar symbol SPY missing from Yahoo download")

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(
        json.dumps(
            {
                "fetched_at_utc": datetime.now(UTC).isoformat(),
                "start_date": START_DATE_ISO,
                "end_date": END_DATE_ISO,
                "skipped": skipped_out,
                "series": series_out,
            }
        ),
        encoding="utf-8",
    )
    return series_out, skipped_out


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
    reuse_dir: Path = COT_V5_CACHE_DIR,
    start_year: int = 2010,
    end_year: int = 2026,
    force: bool = False,
) -> list[tuple[str, int, Path]]:
    """Download 2010..2018 CFTC zips into v6 cache, reusing v5_ultra 2019..2026 read-only."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    archives: list[tuple[str, int, Path]] = []
    specs = (("disagg", "fut_disagg_txt"), ("tff", "fut_fin_txt"))

    with httpx.Client(headers=HEADERS, timeout=60.0, follow_redirects=True) as client:
        for kind, slug in specs:
            for year in range(start_year, end_year + 1):
                filename = f"{slug}_{year}.zip"
                v5_path = reuse_dir / filename
                local_path = cache_dir / filename

                if not force and v5_path.exists() and v5_path.stat().st_size >= 10_000:
                    archives.append((kind, year, v5_path))
                    continue

                if not force and local_path.exists() and local_path.stat().st_size >= 10_000:
                    archives.append((kind, year, local_path))
                    continue

                url = f"https://www.cftc.gov/files/dea/history/{filename}"
                resp: httpx.Response | None = None
                for attempt in range(3):
                    try:
                        resp = client.get(url)
                        if resp.status_code == 200:
                            break
                        logger.warning(
                            "CFTC %s HTTP %s (attempt %d)", filename, resp.status_code, attempt + 1
                        )
                    except httpx.HTTPError as exc:
                        logger.warning("CFTC %s error (attempt %d): %s", filename, attempt + 1, exc)
                    time.sleep(1.0 * (attempt + 1))

                if resp is None or resp.status_code != 200:
                    raise RuntimeError(f"CFTC download failed for {url}")
                local_path.write_bytes(resp.content)
                logger.info("Downloaded CFTC %s (%d bytes)", filename, len(resp.content))
                time.sleep(0.15)
                archives.append((kind, year, local_path))
    return archives


def _parse_cot_date(row: dict[str, str]) -> date | None:
    for col in (
        "Report_Date_as_YYYY-MM-DD",
        "Report_Date_as_MM_DD_YYYY",
        "As_of_Date_in_Form_YYYY-MM-DD",
    ):
        raw = (row.get(col) or "").strip()
        if raw:
            try:
                return date.fromisoformat(raw[:10])
            except ValueError:
                pass
    for col_yy in ("As_of_Date_In_Form_YYMMDD", "As_of_Date_in_Form_YYMMDD"):
        raw_yy = (row.get(col_yy) or "").strip()
        if len(raw_yy) == 6 and raw_yy.isdigit():
            try:
                yy = int(raw_yy[:2])
                yr = 2000 + yy if yy < 80 else 1900 + yy
                return date(yr, int(raw_yy[2:4]), int(raw_yy[4:6]))
            except ValueError:
                pass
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


def build_cot_series_map(archives: list[tuple[str, int, Path]]) -> dict[str, CotSeries]:
    """Parse CFTC zip archives into causal weekly series keyed by contract name."""
    raw_by_key: dict[tuple[str, str, str], float] = {}

    for kind, _year, zip_path in archives:
        long_col = (
            "M_Money_Positions_Long_All" if kind == "disagg" else "Lev_Money_Positions_Long_All"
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
                    rep_dt = _parse_cot_date(row)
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
                    raw_by_key[(kind, rep_dt.isoformat(), code)] = (long_pos - short_pos) / oi

    out: dict[str, CotSeries] = {}
    for spec in COT_SPECS:
        by_date: dict[str, tuple[float, str]] = {}
        for (_kind, rep_iso, code), net_pct in raw_by_key.items():
            if _kind != spec.report_kind or code not in spec.codes_priority:
                continue
            existing = by_date.get(rep_iso)
            if existing is None or (
                spec.codes_priority.index(code) < spec.codes_priority.index(existing[1])
            ):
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


def _parse_alfred_csv(text: str) -> list[tuple[str, float]]:
    obs: list[tuple[str, float]] = []
    lines = text.splitlines()
    for line in lines[1:]:
        parts = line.split(",")
        if len(parts) < 2:
            continue
        dt_s = parts[0].strip()
        val_s = parts[1].strip()
        if not dt_s or not val_s or val_s == ".":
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
    force: bool = False,
) -> dict[str, AlfredSeriesData]:
    """Fetch full 2010..2026 daily ALFRED series and cache CSV locally."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    out: dict[str, AlfredSeriesData] = {}

    with httpx.Client(headers=HEADERS, timeout=30.0, follow_redirects=True) as client:
        for sid in ALFRED_SERIES:
            csv_path = cache_dir / f"{sid}_2010_2026.csv"
            text: str | None = None
            if csv_path.exists() and csv_path.stat().st_size > 100 and not force:
                text = csv_path.read_text(encoding="utf-8")
            else:
                url = (
                    f"https://alfred.stlouisfed.org/graph/alfredgraph.csv"
                    f"?id={sid}&cosd={START_DATE_ISO}&coed={END_DATE_ISO}"
                )
                resp: httpx.Response | None = None
                for attempt in range(3):
                    try:
                        resp = client.get(url)
                        if resp.status_code == 200:
                            text = resp.text
                            break
                        logger.warning(
                            "ALFRED %s HTTP %s (attempt %d)", sid, resp.status_code, attempt + 1
                        )
                    except httpx.HTTPError as exc:
                        logger.warning("ALFRED %s error (attempt %d): %s", sid, attempt + 1, exc)
                    time.sleep(0.8 * (attempt + 1))

                if text is None:
                    raise RuntimeError(f"Failed to download ALFRED series {sid}")
                csv_path.write_text(text, encoding="utf-8")
                time.sleep(0.1)

            obs = _parse_alfred_csv(text)
            out[sid] = AlfredSeriesData(series_id=sid, obs=obs)
            logger.info(
                "ALFRED %s: %d obs (%s .. %s)",
                sid,
                len(obs),
                obs[0][0] if obs else "none",
                obs[-1][0] if obs else "none",
            )
    return out


def _asof_alfred_t_minus_2(
    data: AlfredSeriesData,
    calendar: list[str],
) -> tuple[npt.NDArray[np.float64], npt.NDArray[np.float64], npt.NDArray[np.float64]]:
    """Align ALFRED observations strictly enforcing ``obs_date <= d_{i-2}``.

    Returns ``(level, chg_20obs, vol_20obs)``.
    """
    n_days = len(calendar)
    val_out = np.full(n_days, np.nan, dtype=np.float64)
    chg20_out = np.full(n_days, np.nan, dtype=np.float64)
    vol20_out = np.full(n_days, np.nan, dtype=np.float64)

    if not data.obs:
        return val_out, chg20_out, vol20_out

    obs_arr = np.asarray([p[0] for p in data.obs], dtype=object)
    obs_vals = np.asarray([p[1] for p in data.obs], dtype=np.float64)
    diffs = np.full(len(obs_vals), np.nan, dtype=np.float64)
    if len(obs_vals) > 1:
        diffs[1:] = obs_vals[1:] - obs_vals[:-1]

    for i, dt_iso in enumerate(calendar):
        # Strictly obs_date <= d_{i-2} (at least T+1 business-day publication lag).
        if i >= 2:
            max_obs_inclusive = calendar[i - 2]
        else:
            max_obs_inclusive = (date.fromisoformat(dt_iso) - timedelta(days=2)).isoformat()
        pos = int(np.searchsorted(obs_arr, max_obs_inclusive, side="right")) - 1
        if pos < 0:
            continue
        val_out[i] = obs_vals[pos]
        if pos >= 20:
            chg20_out[i] = obs_vals[pos] - obs_vals[pos - 20]
            win = diffs[pos - 19 : pos + 1]
            if np.all(np.isfinite(win)):
                vol20_out[i] = float(np.std(win, ddof=1) * SQRT_ANNUALIZATION)
    return val_out, chg20_out, vol20_out


def _causal_index_lookup(
    idx_bars: SymbolBars | None,
    calendar: list[str],
) -> npt.NDArray[np.float64]:
    """Lookup most recent completed index close strictly ``< date``."""
    out = np.full(len(calendar), np.nan, dtype=np.float64)
    if idx_bars is None or not idx_bars.dates:
        return out
    idx_dates_arr = np.asarray(idx_bars.dates, dtype=object)
    for i, d_iso in enumerate(calendar):
        pos = int(np.searchsorted(idx_dates_arr, d_iso, side="left")) - 1
        if pos >= 0:
            v = idx_bars.adj_close[pos]
            out[i] = v if math.isfinite(v) else idx_bars.close[pos]
    return out


def _compute_log_returns(adj: npt.NDArray[np.float64]) -> npt.NDArray[np.float64]:
    n = len(adj)
    rets = np.full(n, np.nan, dtype=np.float64)
    if n > 1:
        with np.errstate(divide="ignore", invalid="ignore"):
            prev = adj[:-1]
            cur = adj[1:]
            valid = np.isfinite(prev) & np.isfinite(cur) & (prev > 0.0) & (cur > 0.0)
            rets[1:] = np.where(valid, np.log(cur / prev), np.nan)
    return rets


def _compute_symbol_rv22_on_calendar(
    sb: SymbolBars | None, calendar: list[str]
) -> npt.NDArray[np.float64]:
    """Causal annualized 22d realized volatility aligned to ``calendar`` (uses ``< d_i``)."""
    out = np.full(len(calendar), np.nan, dtype=np.float64)
    if sb is None or len(sb.dates) < 24:
        return out
    rets = _compute_log_returns(sb.adj_close)
    date_to_idx = {d: i for i, d in enumerate(sb.dates)}
    for ci, d_iso in enumerate(calendar):
        bi = date_to_idx.get(d_iso)
        if bi is None or bi < 23:
            continue
        win = rets[bi - 22 : bi]
        if np.all(np.isfinite(win)):
            out[ci] = float(np.sqrt(np.mean(win * win)) * SQRT_ANNUALIZATION)
    return out


def _compute_symbol_ret20_on_calendar(
    sb: SymbolBars | None, calendar: list[str]
) -> npt.NDArray[np.float64]:
    """Causal 20d log return ending at ``i-1`` aligned to ``calendar``."""
    out = np.full(len(calendar), np.nan, dtype=np.float64)
    if sb is None or len(sb.dates) < 22:
        return out
    date_to_idx = {d: i for i, d in enumerate(sb.dates)}
    adj = sb.adj_close
    for ci, d_iso in enumerate(calendar):
        bi = date_to_idx.get(d_iso)
        if bi is None or bi < 21:
            continue
        p_end = adj[bi - 1]
        p_beg = adj[bi - 21]
        if math.isfinite(p_end) and math.isfinite(p_beg) and p_end > 0.0 and p_beg > 0.0:
            out[ci] = float(math.log(p_end / p_beg))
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


def _rolling_window_mean_strict(
    arr: npt.NDArray[np.float64],
    window: int,
    *,
    end_shift: int = 1,
) -> npt.NDArray[np.float64]:
    """Mean of ``arr[i - end_shift - window + 1 : i - end_shift + 1]``, NaN if any non-finite."""
    n = len(arr)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < window + end_shift:
        return out
    finite = np.isfinite(arr)
    safe = np.where(finite, arr, 0.0)
    cs_val = np.concatenate(([0.0], np.cumsum(safe)))
    cs_cnt = np.concatenate(([0], np.cumsum(finite.astype(np.int64))))
    # For index i, slice [lo, hi) with hi = i - end_shift + 1, lo = hi - window
    idx = np.arange(window + end_shift - 1, n)
    hi = idx - end_shift + 1
    lo = hi - window
    sums = cs_val[hi] - cs_val[lo]
    cnts = cs_cnt[hi] - cs_cnt[lo]
    out[idx] = np.where(cnts == window, sums / float(window), np.nan)
    return out


def _compute_symbol_arrays(
    sb: SymbolBars,
    cal_idx: dict[str, int],
) -> tuple[npt.NDArray[np.int64], dict[str, npt.NDArray[Any]], int, str | None]:
    """Compute vectorized strictly causal features & right-censored targets for one ETF."""
    n_sb = len(sb.dates)
    keep_idx = np.asarray(
        [i for i, d in enumerate(sb.dates) if d in cal_idx],
        dtype=np.int64,
    )
    ci_arr = np.asarray([cal_idx[sb.dates[i]] for i in keep_idx], dtype=np.int64)
    dates_kept = [sb.dates[i] for i in keep_idx]
    n_k = len(keep_idx)

    # Full-bar lag1 arrays
    open_l1 = np.full(n_sb, np.nan, dtype=np.float64)
    high_l1 = np.full(n_sb, np.nan, dtype=np.float64)
    low_l1 = np.full(n_sb, np.nan, dtype=np.float64)
    close_l1 = np.full(n_sb, np.nan, dtype=np.float64)
    adj_l1 = np.full(n_sb, np.nan, dtype=np.float64)
    vol_l1 = np.full(n_sb, np.nan, dtype=np.float64)
    prev_dates: list[str | None] = [None] * n_sb
    if n_sb > 1:
        open_l1[1:] = sb.open_[:-1]
        high_l1[1:] = sb.high[:-1]
        low_l1[1:] = sb.low[:-1]
        close_l1[1:] = sb.close[:-1]
        adj_l1[1:] = sb.adj_close[:-1]
        vol_l1[1:] = sb.volume[:-1]
        for i in range(1, n_sb):
            prev_dates[i] = sb.dates[i - 1]

    rets = _compute_log_returns(sb.adj_close)
    rets_sq = rets * rets
    down_rets = np.where(np.isfinite(rets), np.minimum(rets, 0.0), np.nan)
    down_sq = down_rets * down_rets

    # Strictly causal log returns ending at i-1
    ret_lags: dict[int, npt.NDArray[np.float64]] = {}
    for lag in (1, 5, 10, 20, 60, 120, 252):
        r_arr = np.full(n_sb, np.nan, dtype=np.float64)
        if n_sb > lag + 1:
            p_end = sb.adj_close[lag : n_sb - 1]
            p_beg = sb.adj_close[: n_sb - 1 - lag]
            ok = np.isfinite(p_end) & np.isfinite(p_beg) & (p_end > 0.0) & (p_beg > 0.0)
            with np.errstate(divide="ignore", invalid="ignore"):
                r_arr[lag + 1 :] = np.where(ok, np.log(p_end / p_beg), np.nan)
        ret_lags[lag] = r_arr

    # Realized vol (annualized) strictly from bars <= i-1
    ret_1d = ret_lags[1]
    rv_1d = np.where(np.isfinite(ret_1d), np.abs(ret_1d) * SQRT_ANNUALIZATION, np.nan)
    with np.errstate(divide="ignore", invalid="ignore"):
        log_rv_1d = np.where(np.isfinite(rv_1d), np.log(np.maximum(rv_1d, EPS_VOL)), np.nan)

    rv5_sq_daily = _rolling_window_mean_strict(rets_sq, 5, end_shift=1)
    rv_5d = np.where(
        np.isfinite(rv5_sq_daily),
        np.sqrt(np.maximum(rv5_sq_daily, 0.0)) * SQRT_ANNUALIZATION,
        np.nan,
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        log_rv_5d = np.where(np.isfinite(rv_5d), np.log(np.maximum(rv_5d, EPS_VOL)), np.nan)

    rv22_sq_daily = _rolling_window_mean_strict(rets_sq, 22, end_shift=1)
    rv_22d = np.where(
        np.isfinite(rv22_sq_daily),
        np.sqrt(np.maximum(rv22_sq_daily, 0.0)) * SQRT_ANNUALIZATION,
        np.nan,
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        log_rv_22d = np.where(np.isfinite(rv_22d), np.log(np.maximum(rv_22d, EPS_VOL)), np.nan)

    rv5_rv22_ratio = np.where(
        np.isfinite(rv_5d) & np.isfinite(rv_22d),
        rv_5d / np.maximum(1e-6, rv_22d),
        np.nan,
    )

    downside_r = np.where(np.isfinite(ret_1d), np.minimum(ret_1d, 0.0), np.nan)
    down_sv_5d = _rolling_window_mean_strict(down_sq, 5, end_shift=1) * ANNUALIZATION
    down_sv_22d = _rolling_window_mean_strict(down_sq, 22, end_shift=1) * ANNUALIZATION

    # Bipower variation & jump proxy strictly from bars <= i-1
    abs_r = np.abs(rets)
    bp_prod = np.full(n_sb, np.nan, dtype=np.float64)
    if n_sb > 2:
        bp_prod[2:] = abs_r[2:] * abs_r[1:-1]
    bv_var_5d = BIPOWER_CONST * _rolling_window_mean_strict(bp_prod, 5, end_shift=1)
    jump_proxy_5d = np.where(
        np.isfinite(rv5_sq_daily) & np.isfinite(bv_var_5d),
        np.maximum(0.0, rv5_sq_daily - bv_var_5d),
        np.nan,
    )

    # Garman-Klass & Parkinson range variances strictly on t-1 bar
    gk_var = np.full(n_sb, np.nan, dtype=np.float64)
    park_var = np.full(n_sb, np.nan, dtype=np.float64)
    ok_ohlc = (
        np.isfinite(open_l1)
        & np.isfinite(high_l1)
        & np.isfinite(low_l1)
        & np.isfinite(close_l1)
        & (open_l1 > 0.0)
        & (high_l1 > 0.0)
        & (low_l1 > 0.0)
        & (close_l1 > 0.0)
        & (high_l1 >= low_l1)
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        ln_hl = np.where(ok_ohlc, np.log(high_l1 / low_l1), np.nan)
        ln_co = np.where(ok_ohlc, np.log(close_l1 / open_l1), np.nan)
        gk_var = np.where(
            ok_ohlc,
            np.maximum(0.0, 0.5 * ln_hl * ln_hl - GK_COEFF * ln_co * ln_co),
            np.nan,
        )
        park_var = np.where(ok_ohlc, (ln_hl * ln_hl) / PARKINSON_DENOM, np.nan)

    # Volume shock: volume_lag1 / mean(volume[i-21 : i-1])
    vol_mean_20 = _rolling_window_mean_strict(sb.volume, 20, end_shift=2)
    vol_shock_20d = np.where(
        np.isfinite(vol_l1) & np.isfinite(vol_mean_20) & (vol_mean_20 > 0.0),
        vol_l1 / vol_mean_20,
        np.nan,
    )

    # Execution/mark-to-market columns (NOT features!) & realized/forward targets
    adj_close_t = sb.adj_close.copy()
    open_t = sb.open_.copy()

    ret_close_t = np.full(n_sb, np.nan, dtype=np.float64)
    if n_sb > 1:
        p0 = sb.adj_close[:-1]
        p1 = sb.adj_close[1:]
        ok_rc = np.isfinite(p0) & np.isfinite(p1) & (p0 > 0.0) & (p1 > 0.0)
        with np.errstate(divide="ignore", invalid="ignore"):
            ret_close_t[1:] = np.where(ok_rc, p1 / p0 - 1.0, np.nan)

    def _fwd_ret(h: int) -> npt.NDArray[np.float64]:
        out = np.full(n_sb, np.nan, dtype=np.float64)
        if n_sb > h:
            p0 = sb.adj_close[:-h]
            ph = sb.adj_close[h:]
            ok = np.isfinite(p0) & np.isfinite(ph) & (p0 > 0.0) & (ph > 0.0)
            with np.errstate(divide="ignore", invalid="ignore"):
                out[:-h] = np.where(ok, ph / p0 - 1.0, np.nan)
        return out

    fwd_ret_1d = _fwd_ret(1)
    fwd_ret_5d = _fwd_ret(5)
    fwd_ret_20d = _fwd_ret(20)

    # Forward realized vol over [i .. i+4] (strictly right-censored when i+4 >= n_sb)
    rv_next_5d_sq = np.full(n_sb, np.nan, dtype=np.float64)
    if n_sb >= 5:
        fin_sq = np.isfinite(rets_sq)
        safe_sq = np.where(fin_sq, rets_sq, 0.0)
        cs_sq = np.concatenate(([0.0], np.cumsum(safe_sq)))
        cs_cnt = np.concatenate(([0], np.cumsum(fin_sq.astype(np.int64))))
        valid_len = n_sb - 4
        sums = cs_sq[5 : 5 + valid_len] - cs_sq[:valid_len]
        cnts = cs_cnt[5 : 5 + valid_len] - cs_cnt[:valid_len]
        rv_next_5d_sq[:valid_len] = np.where(cnts == 5, (sums / 5.0) * ANNUALIZATION, np.nan)
    rv_next_5d = np.where(
        np.isfinite(rv_next_5d_sq),
        np.sqrt(np.maximum(rv_next_5d_sq, 0.0)),
        np.nan,
    )
    with np.errstate(divide="ignore", invalid="ignore"):
        log_rv_next_5d = np.where(
            np.isfinite(rv_next_5d),
            np.log(np.maximum(rv_next_5d, EPS_VOL)),
            np.nan,
        )
    rv_next_5d_ratio = np.where(
        np.isfinite(rv_next_5d) & np.isfinite(rv_22d),
        rv_next_5d / np.maximum(1e-6, rv_22d),
        np.nan,
    )

    is_inv = keep_idx >= INVESTABLE_WARMUP_BARS
    inv_count = int(np.sum(is_inv))
    first_inv_pos = np.flatnonzero(is_inv)
    first_inv_date = dates_kept[int(first_inv_pos[0])] if len(first_inv_pos) else None
    first_bar_date = sb.dates[0] if sb.dates else ""

    cols: dict[str, npt.NDArray[Any]] = {
        "date": np.asarray(dates_kept, dtype=object),
        "symbol": np.full(n_k, sb.symbol, dtype=object),
        "asset_class": np.full(n_k, ASSET_CLASS_MAP[sb.symbol], dtype=object),
        "first_bar_date": np.full(n_k, first_bar_date, dtype=object),
        "is_investable": is_inv,
        "days_since_inception": keep_idx.astype(np.int32),
        "prev_bar_date": np.asarray([prev_dates[i] for i in keep_idx], dtype=object),
        "open_lag1": open_l1[keep_idx],
        "high_lag1": high_l1[keep_idx],
        "low_lag1": low_l1[keep_idx],
        "close_lag1": close_l1[keep_idx],
        "adj_close_lag1": adj_l1[keep_idx],
        "volume_lag1": vol_l1[keep_idx],
        "ret_1d": ret_lags[1][keep_idx],
        "ret_5d": ret_lags[5][keep_idx],
        "ret_10d": ret_lags[10][keep_idx],
        "ret_20d": ret_lags[20][keep_idx],
        "ret_60d": ret_lags[60][keep_idx],
        "ret_120d": ret_lags[120][keep_idx],
        "ret_252d": ret_lags[252][keep_idx],
        "gk_var": gk_var[keep_idx],
        "parkinson_var": park_var[keep_idx],
        "rv_1d": rv_1d[keep_idx],
        "rv_5d": rv_5d[keep_idx],
        "rv_22d": rv_22d[keep_idx],
        "log_rv_1d": log_rv_1d[keep_idx],
        "log_rv_5d": log_rv_5d[keep_idx],
        "log_rv_22d": log_rv_22d[keep_idx],
        "downside_r": downside_r[keep_idx],
        "downside_semivar_5d": down_sv_5d[keep_idx],
        "downside_semivar_22d": down_sv_22d[keep_idx],
        "bv_var_5d": bv_var_5d[keep_idx],
        "jump_proxy_5d": jump_proxy_5d[keep_idx],
        "vol_shock_20d": vol_shock_20d[keep_idx],
        "rv5_rv22_ratio": rv5_rv22_ratio[keep_idx],
        "adj_close_t": adj_close_t[keep_idx],
        "open_t": open_t[keep_idx],
        "ret_close_t": ret_close_t[keep_idx],
        "fwd_ret_1d": fwd_ret_1d[keep_idx],
        "fwd_ret_5d": fwd_ret_5d[keep_idx],
        "fwd_ret_20d": fwd_ret_20d[keep_idx],
        "rv_next_5d": rv_next_5d[keep_idx],
        "log_rv_next_5d": log_rv_next_5d[keep_idx],
        "rv_next_5d_sq": rv_next_5d_sq[keep_idx],
        "rv_next_5d_ratio": rv_next_5d_ratio[keep_idx],
    }
    return ci_arr, cols, inv_count, first_inv_date


def _build_schema() -> pa.Schema:
    return pa.schema(
        [
            ("date", pa.string()),
            ("symbol", pa.string()),
            ("asset_class", pa.string()),
            ("first_bar_date", pa.string()),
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
            ("ret_10d", pa.float64()),
            ("ret_20d", pa.float64()),
            ("ret_60d", pa.float64()),
            ("ret_120d", pa.float64()),
            ("ret_252d", pa.float64()),
            ("gk_var", pa.float64()),
            ("parkinson_var", pa.float64()),
            ("rv_1d", pa.float64()),
            ("rv_5d", pa.float64()),
            ("rv_22d", pa.float64()),
            ("log_rv_1d", pa.float64()),
            ("log_rv_5d", pa.float64()),
            ("log_rv_22d", pa.float64()),
            ("downside_r", pa.float64()),
            ("downside_semivar_5d", pa.float64()),
            ("downside_semivar_22d", pa.float64()),
            ("bv_var_5d", pa.float64()),
            ("jump_proxy_5d", pa.float64()),
            ("vol_shock_20d", pa.float64()),
            ("vix_level", pa.float64()),
            ("vix3m_level", pa.float64()),
            ("vvix_level", pa.float64()),
            ("skew_level", pa.float64()),
            ("ovx_level", pa.float64()),
            ("tnx_level", pa.float64()),
            ("vix_term_slope", pa.float64()),
            ("ovx_vix_ratio", pa.float64()),
            ("vrp_vix", pa.float64()),
            ("vrp_ovx", pa.float64()),
            ("rv5_rv22_ratio", pa.float64()),
            ("sector_dispersion", pa.float64()),
            ("cot_contract", pa.string()),
            ("cot_report_date", pa.string()),
            ("cot_first_tradable_date", pa.string()),
            ("cot_net_pct_oi", pa.float64()),
            ("cot_pctl_52w", pa.float64()),
            ("cot_flow_4w", pa.float64()),
            ("alfred_dgs10", pa.float64()),
            ("alfred_dgs10_vol20", pa.float64()),
            ("alfred_dgs2", pa.float64()),
            ("alfred_t10y2y", pa.float64()),
            ("alfred_hy_oas", pa.float64()),
            ("alfred_hy_oas_chg20", pa.float64()),
            ("alfred_vixcls", pa.float64()),
            ("alfred_brent", pa.float64()),
            ("credit_stress_proxy", pa.float64()),
            ("credit_stress_is_fallback", pa.bool_()),
            ("adj_close_t", pa.float64()),
            ("open_t", pa.float64()),
            ("ret_close_t", pa.float64()),
            ("fwd_ret_1d", pa.float64()),
            ("fwd_ret_5d", pa.float64()),
            ("fwd_ret_20d", pa.float64()),
            ("rv_next_5d", pa.float64()),
            ("log_rv_next_5d", pa.float64()),
            ("rv_next_5d_sq", pa.float64()),
            ("rv_next_5d_ratio", pa.float64()),
        ]
    )


def build_panel_table(
    bars_map: dict[str, SymbolBars],
    skipped_symbols: list[str],
    cot_map: dict[str, CotSeries],
    alfred_map: dict[str, AlfredSeriesData],
) -> tuple[pa.Table, dict[str, Any]]:
    """Build the complete causal macro ETF panel Parquet table and audit summary."""
    active_etfs = [s for s in ETF_UNIVERSE if s in bars_map]
    active_indices = [s for s in INDEX_UNIVERSE if s in bars_map]
    calendar = list(bars_map["SPY"].dates)
    cal_idx = {d: i for i, d in enumerate(calendar)}
    n_cal = len(calendar)

    # Volatility surface indices (strictly < date)
    vix_cal = _causal_index_lookup(bars_map.get("^VIX"), calendar)
    vix3m_cal = _causal_index_lookup(bars_map.get("^VIX3M"), calendar)
    vvix_cal = _causal_index_lookup(bars_map.get("^VVIX"), calendar)
    skew_cal = _causal_index_lookup(bars_map.get("^SKEW"), calendar)
    ovx_cal = _causal_index_lookup(bars_map.get("^OVX"), calendar)
    tnx_cal = _causal_index_lookup(bars_map.get("^TNX"), calendar)

    vix_term_slope_cal = np.where(
        np.isfinite(vix3m_cal) & np.isfinite(vix_cal) & (vix_cal > 0.0),
        vix3m_cal / vix_cal,
        np.nan,
    )
    ovx_vix_cal = np.where(
        np.isfinite(ovx_cal) & np.isfinite(vix_cal) & (vix_cal > 0.0),
        ovx_cal / vix_cal,
        np.nan,
    )

    spy_rv22_cal = _compute_symbol_rv22_on_calendar(bars_map.get("SPY"), calendar)
    uso_rv22_cal = _compute_symbol_rv22_on_calendar(bars_map.get("USO"), calendar)
    vrp_vix_cal = np.where(
        np.isfinite(vix_cal) & np.isfinite(spy_rv22_cal),
        (vix_cal / 100.0) ** 2 - spy_rv22_cal**2,
        np.nan,
    )
    vrp_ovx_cal = np.where(
        np.isfinite(ovx_cal) & np.isfinite(uso_rv22_cal),
        (ovx_cal / 100.0) ** 2 - uso_rv22_cal**2,
        np.nan,
    )

    # Sector dispersion: mean(rv_22d of 9 SPDR sectors) - spy_rv22
    sector_mat = np.stack(
        [
            _compute_symbol_rv22_on_calendar(bars_map.get(s), calendar)
            for s in SECTOR_DISPERSION_BASKET
        ],
        axis=1,
    )
    sec_fin_cnt = np.sum(np.isfinite(sector_mat), axis=1)
    sec_sum = np.sum(np.where(np.isfinite(sector_mat), sector_mat, 0.0), axis=1)
    sec_mean = np.where(sec_fin_cnt >= 5, sec_sum / np.maximum(sec_fin_cnt, 1), np.nan)
    sector_dispersion_cal = np.where(
        np.isfinite(sec_mean) & np.isfinite(spy_rv22_cal),
        sec_mean - spy_rv22_cal,
        np.nan,
    )

    # ALFRED series aligned strictly with obs_date <= d_{i-2}
    dgs10_val, _, dgs10_vol20 = _asof_alfred_t_minus_2(alfred_map["DGS10"], calendar)
    dgs2_val, _, _ = _asof_alfred_t_minus_2(alfred_map["DGS2"], calendar)
    t10y2y_val, _, _ = _asof_alfred_t_minus_2(alfred_map["T10Y2Y"], calendar)
    hy_val, hy_chg20, _ = _asof_alfred_t_minus_2(alfred_map["BAMLH0A0HYM2"], calendar)
    vixcls_val, _, _ = _asof_alfred_t_minus_2(alfred_map["VIXCLS"], calendar)
    brent_val, _, _ = _asof_alfred_t_minus_2(alfred_map["DCOILBRENTEU"], calendar)

    # Causal credit_stress_proxy: alfred_hy_oas_chg20 when finite, else -(HYG - IEF) 20d return
    hyg_ret20_cal = _compute_symbol_ret20_on_calendar(bars_map.get("HYG"), calendar)
    ief_ret20_cal = _compute_symbol_ret20_on_calendar(bars_map.get("IEF"), calendar)
    hyg_ief_fallback = np.where(
        np.isfinite(hyg_ret20_cal) & np.isfinite(ief_ret20_cal),
        -(hyg_ret20_cal - ief_ret20_cal),
        np.nan,
    )
    has_hy_chg = np.isfinite(hy_chg20)
    credit_stress_proxy_cal = np.where(has_hy_chg, hy_chg20, hyg_ief_fallback)
    credit_stress_fallback_cal = ~has_hy_chg & np.isfinite(hyg_ief_fallback)

    # Pre-align COT series to calendar
    cot_aligned = {key: _cot_asof_on_calendar(cs, calendar) for key, cs in cot_map.items()}
    null_str_cal: list[str | None] = [None] * n_cal
    null_str_arr = np.asarray(null_str_cal, dtype=object)
    nan_cal = np.full(n_cal, np.nan, dtype=np.float64)

    schema = _build_schema()
    chunks: dict[str, list[npt.NDArray[Any]]] = {field.name: [] for field in schema}
    per_symbol_stats: dict[str, dict[str, Any]] = {}

    cot_violations = 0
    cot_non_monday = 0
    cot_min_lag_days: int | None = None
    prev_date_violations = 0

    for sym in active_etfs:
        sb = bars_map[sym]
        ci_arr, sym_cols, inv_count, first_inv_date = _compute_symbol_arrays(sb, cal_idx)
        n_k = len(ci_arr)
        if n_k == 0:
            continue

        # Assert strict prev_bar_date < date
        d_list = sym_cols["date"]
        p_list = sym_cols["prev_bar_date"]
        for d_s, p_s in zip(d_list, p_list, strict=True):
            if p_s is not None and str(p_s) >= str(d_s):
                prev_date_violations += 1

        # Add volatility surface & ALFRED columns indexed by ci_arr
        sym_cols["vix_level"] = vix_cal[ci_arr]
        sym_cols["vix3m_level"] = vix3m_cal[ci_arr]
        sym_cols["vvix_level"] = vvix_cal[ci_arr]
        sym_cols["skew_level"] = skew_cal[ci_arr]
        sym_cols["ovx_level"] = ovx_cal[ci_arr]
        sym_cols["tnx_level"] = tnx_cal[ci_arr]
        sym_cols["vix_term_slope"] = vix_term_slope_cal[ci_arr]
        sym_cols["ovx_vix_ratio"] = ovx_vix_cal[ci_arr]
        sym_cols["vrp_vix"] = vrp_vix_cal[ci_arr]
        sym_cols["vrp_ovx"] = vrp_ovx_cal[ci_arr]
        sym_cols["sector_dispersion"] = sector_dispersion_cal[ci_arr]

        sym_cols["alfred_dgs10"] = dgs10_val[ci_arr]
        sym_cols["alfred_dgs10_vol20"] = dgs10_vol20[ci_arr]
        sym_cols["alfred_dgs2"] = dgs2_val[ci_arr]
        sym_cols["alfred_t10y2y"] = t10y2y_val[ci_arr]
        sym_cols["alfred_hy_oas"] = hy_val[ci_arr]
        sym_cols["alfred_hy_oas_chg20"] = hy_chg20[ci_arr]
        sym_cols["alfred_vixcls"] = vixcls_val[ci_arr]
        sym_cols["alfred_brent"] = brent_val[ci_arr]
        sym_cols["credit_stress_proxy"] = credit_stress_proxy_cal[ci_arr]
        sym_cols["credit_stress_is_fallback"] = credit_stress_fallback_cal[ci_arr]

        cot_key = SYMBOL_TO_COT_KEY.get(sym)
        if cot_key is not None and cot_key in cot_aligned:
            c_rep, c_trad, c_net, c_pctl, c_flow = cot_aligned[cot_key]
            sym_cols["cot_contract"] = np.full(n_k, cot_key, dtype=object)
            rep_k = np.asarray(c_rep, dtype=object)[ci_arr]
            trad_k = np.asarray(c_trad, dtype=object)[ci_arr]
            sym_cols["cot_report_date"] = rep_k
            sym_cols["cot_first_tradable_date"] = trad_k
            sym_cols["cot_net_pct_oi"] = c_net[ci_arr]
            sym_cols["cot_pctl_52w"] = c_pctl[ci_arr]
            sym_cols["cot_flow_4w"] = c_flow[ci_arr]

            for d_s, rep_s, trad_s in zip(d_list, rep_k, trad_k, strict=True):
                if rep_s is not None and trad_s is not None:
                    rep_d = date.fromisoformat(str(rep_s))
                    trad_d = date.fromisoformat(str(trad_s))
                    cut_d = date.fromisoformat(str(d_s))
                    if trad_d.weekday() != 0:
                        cot_non_monday += 1
                    if trad_d > cut_d:
                        cot_violations += 1
                    lag_days = (cut_d - rep_d).days
                    if cot_min_lag_days is None or lag_days < cot_min_lag_days:
                        cot_min_lag_days = lag_days
        else:
            sym_cols["cot_contract"] = null_str_arr[ci_arr]
            sym_cols["cot_report_date"] = null_str_arr[ci_arr]
            sym_cols["cot_first_tradable_date"] = null_str_arr[ci_arr]
            sym_cols["cot_net_pct_oi"] = nan_cal[ci_arr]
            sym_cols["cot_pctl_52w"] = nan_cal[ci_arr]
            sym_cols["cot_flow_4w"] = nan_cal[ci_arr]

        for col_name in chunks:
            chunks[col_name].append(sym_cols[col_name])

        per_symbol_stats[sym] = {
            "asset_class": ASSET_CLASS_MAP[sym],
            "n_rows": n_k,
            "n_investable": inv_count,
            "first_bar_date": sb.dates[0],
            "first_investable_date": first_inv_date,
            "last_date": sb.dates[-1],
            "cot_contract": cot_key,
        }

    # Concatenate and deterministically sort by (date, symbol)
    merged: dict[str, npt.NDArray[Any]] = {k: np.concatenate(v) for k, v in chunks.items()}
    order = np.lexsort((merged["symbol"].astype(str), merged["date"].astype(str)))

    arrays: list[pa.Array[Any]] = []
    for field in schema:
        col_arr = merged[field.name][order]
        if pa.types.is_string(field.type):
            arrays.append(pa.array(col_arr.tolist(), type=pa.string()))
        elif pa.types.is_boolean(field.type):
            arrays.append(pa.array(col_arr, type=pa.bool_()))
        elif pa.types.is_int32(field.type):
            arrays.append(pa.array(col_arr, type=pa.int32()))
        else:
            arrays.append(pa.array(col_arr, type=pa.float64()))

    table = pa.Table.from_arrays(arrays, schema=schema)

    # Hard causal assertions
    if prev_date_violations > 0:
        raise AssertionError(f"prev_bar_date >= date violations: {prev_date_violations}")
    if cot_violations > 0:
        raise AssertionError(f"COT first_tradable_date > date violations: {cot_violations}")
    if cot_non_monday > 0:
        raise AssertionError(f"COT non-Monday tradable dates: {cot_non_monday}")

    # Audit infinities, null rates, and tail right-censoring
    inf_counts: dict[str, int] = {}
    null_rates: dict[str, float] = {}
    n_rows = table.num_rows
    for field in schema:
        if pa.types.is_floating(field.type):
            arr = table.column(field.name).to_numpy(zero_copy_only=False)
            inf_n = int(np.sum(np.isinf(arr)))
            nan_n = int(np.sum(np.isnan(arr)))
            if inf_n > 0:
                inf_counts[field.name] = inf_n
            null_rates[field.name] = round(nan_n / float(n_rows), 5) if n_rows else 0.0
        elif pa.types.is_string(field.type):
            null_n = int(table.column(field.name).null_count)
            null_rates[field.name] = round(null_n / float(n_rows), 5) if n_rows else 0.0

    # Verify right-censoring on final calendar date
    last_date = calendar[-1]
    dates_sorted = merged["date"][order]
    last_mask = dates_sorted == last_date
    tail_censor_ok: dict[str, bool] = {}
    for tgt in (
        "fwd_ret_1d",
        "fwd_ret_5d",
        "fwd_ret_20d",
        "rv_next_5d",
        "log_rv_next_5d",
        "rv_next_5d_sq",
    ):
        t_arr = table.column(tgt).to_numpy(zero_copy_only=False)
        tail_censor_ok[tgt] = bool(np.all(np.isnan(t_arr[last_mask])))

    inv_col = table.column("is_investable").to_numpy(zero_copy_only=False)
    asset_class_counts: dict[str, int] = {}
    for sym in active_etfs:
        ac = ASSET_CLASS_MAP[sym]
        asset_class_counts[ac] = asset_class_counts.get(ac, 0) + 1

    index_stats = {
        sym: {
            "n_bars": len(bars_map[sym].dates),
            "first_date": bars_map[sym].dates[0],
            "last_date": bars_map[sym].dates[-1],
        }
        for sym in active_indices
    }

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

    alfred_summary = {
        sid: {
            "n_obs": len(ad.obs),
            "first_obs_date": ad.obs[0][0] if ad.obs else None,
            "last_obs_date": ad.obs[-1][0] if ad.obs else None,
            "lag_rule": "obs_date <= d_{i-2} (strict T+1 business-day lag)",
        }
        for sid, ad in alfred_map.items()
    }

    fb_col = table.column("credit_stress_is_fallback").to_numpy(zero_copy_only=False)
    csp_col = table.column("credit_stress_proxy").to_numpy(zero_copy_only=False)
    hy_chg_col = table.column("alfred_hy_oas_chg20").to_numpy(zero_copy_only=False)
    summary: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "output_parquet": str(OUT_PARQUET_PATH),
        "n_rows": n_rows,
        "n_cols": table.num_columns,
        "n_etfs": len(active_etfs),
        "n_etfs_requested": len(ETF_UNIVERSE),
        "n_indices": len(active_indices),
        "skipped_symbols": skipped_symbols,
        "asset_class_counts": asset_class_counts,
        "n_trading_days": n_cal,
        "date_min": calendar[0],
        "date_max": calendar[-1],
        "n_investable_rows": int(np.sum(inv_col)),
        "credit_stress_coverage": {
            "n_finite": int(np.sum(np.isfinite(csp_col))),
            "pct_finite": round(float(np.mean(np.isfinite(csp_col))) * 100.0, 3),
            "n_fallback_hyg_ief": int(np.sum(fb_col)),
            "n_alfred_hy_oas_chg20": int(np.sum(np.isfinite(hy_chg_col))),
        },
        "lag_verification": {
            "prev_bar_date_ge_date_violations": prev_date_violations,
            "cot_violations_tradable_gt_cutoff": cot_violations,
            "cot_non_monday_tradable_dates": cot_non_monday,
            "cot_min_calendar_lag_days": cot_min_lag_days,
            "tail_right_censor_all_nan": tail_censor_ok,
        },
        "quality_checks": {
            "inf_counts": inf_counts,
            "null_rates": null_rates,
        },
        "per_symbol": per_symbol_stats,
        "indices": index_stats,
        "cot": cot_summary,
        "alfred": alfred_summary,
    }
    return table, summary


def run_build(*, force_download: bool = False) -> dict[str, Any]:
    """Execute end-to-end download, caching, causal feature assembly & Parquet write."""
    yahoo_raw, skipped = fetch_or_load_yahoo_macro(force=force_download)
    bars_map: dict[str, SymbolBars] = {sym: _to_symbol_bars(raw) for sym, raw in yahoo_raw.items()}
    cot_archives = fetch_cftc_cot_archives(force=force_download)
    cot_map = build_cot_series_map(cot_archives)
    alfred_map = fetch_or_load_alfred_series(force=force_download)

    table, summary = build_panel_table(bars_map, skipped, cot_map, alfred_map)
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
                "n_etfs": summary["n_etfs"],
                "n_indices": summary["n_indices"],
                "skipped_symbols": summary["skipped_symbols"],
                "n_investable_rows": summary["n_investable_rows"],
                "date_min": summary["date_min"],
                "date_max": summary["date_max"],
                "credit_stress_coverage": summary["credit_stress_coverage"],
                "lag_verification": summary["lag_verification"],
                "inf_counts": summary["quality_checks"]["inf_counts"],
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
