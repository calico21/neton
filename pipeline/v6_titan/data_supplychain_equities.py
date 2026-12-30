"""Neton v6 TITAN (Wave 1) — Supply-Chain Equities, SEC EDGAR & Federal Register Lake.

Builds strictly causal, bitemporal datasets spanning ``2010-01-01 .. 2026-12-29``:
1. ``data/v6_titan/supplychain_equities_2010_2026.parquet``:
   - 120-160 verified physical supply-chain equities across 5 sub-industries
     (shipping/tankers/LNG, refiners/E&P/oilfield, semis/AI capex,
     defense/aero/airlines, fertilizers/ag/metals/uranium/grid).
   - Strictly causal ``t-1`` features (``prev_bar_date < date``): lagged OHLCV,
     multi-horizon returns, 22d realized vol, and rolling 60d causal OLS betas vs
     ``SPY`` and mapped ``sector_etf`` (with ``XLI`` fallback prior to ``BDRY`` /
     ``JETS`` inception).
   - Realized bar return ``ret_close_t`` and right-censored forward returns
     ``fwd_ret_1d``, ``fwd_ret_5d``, ``fwd_ret_10d``.
2. ``data/v6_titan/edgar_events_2010_2026.parquet``:
   - SEC EDGAR Form 4 verified open-market insider purchase clusters (``transactionCode == 'P'``,
     >= 2 distinct insiders within 10 trading days), anchored on the confirming filing's
     ``acceptanceDateTime`` -> ``edgar_first_tradable_date``.
   - SEC EDGAR 8-K material supply/capex/disruption filings
     (items in ``{"1.01", "1.02", "2.02", "2.06", "7.01", "8.01"}``).
   - Federal Register BIS export-control & OFAC sanctions documents (2010-2026).
   - Grounded directional polarity using local Ollama ``qwen3.5:9b-q4_K_M`` under
     ``fcntl.flock(/tmp/neton_gpu.lock)`` with ``keep_alive=0``, ``think=false``,
     ``num_ctx=4096``, and strict 100% verbatim substring verification, falling back
     deterministically to a supply-chain lexicon when rejected or beyond time budget.
3. ``data/v6_titan/supplychain_summary.json``:
   - Exact build audit, coverage, skipped tickers, LLM grounding/rejection stats, and
     causality verification checks.

Strictly free public endpoints only; polite rate limits (SEC EDGAR <= 7 req/s);
zero synthetic/fake data; zero WAF bypass.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import logging
import math
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import numpy.typing as npt
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from pipeline.v6_titan.contracts import (
    GPU_LOCK_PATH,
    V6_DATA_DIR,
    edgar_first_tradable_date,
)

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Constants & Universe Specification
# ---------------------------------------------------------------------------

START_DATE_ISO = "2010-01-01"
END_DATE_ISO = "2026-12-29"
START_DATE = date(2010, 1, 1)
END_DATE = date(2026, 12, 29)
PERIOD1_TS = int(datetime(2010, 1, 1, tzinfo=UTC).timestamp())
PERIOD2_TS = int(datetime(2026, 12, 30, tzinfo=UTC).timestamp())

MIN_LIVE_EQUITIES = 120
MIN_EQUITY_BARS = 65
INVESTABLE_WARMUP_BARS = 60
BETA_WINDOW = 60
BETA_MIN_OBS = 40
RV_WINDOW = 22
ANNUALIZATION = 252.0
SQRT_ANNUALIZATION = math.sqrt(ANNUALIZATION)

YAHOO_HEADERS: dict[str, str] = {"User-Agent": "NetonGeoIntel/6.0 (research; contact=local)"}
SEC_HEADERS: dict[str, str] = {"User-Agent": "NetonGeoIntel/6.0 research@neton-local.invalid"}
FREDREG_HEADERS: dict[str, str] = {"User-Agent": "NetonGeoIntel/6.0 research@neton-local.invalid"}

CACHE_DIR = V6_DATA_DIR / "cache"
YAHOO_CACHE_PATH = CACHE_DIR / "yahoo_supplychain.json"
SEC_CACHE_DIR = CACHE_DIR / "sec_edgar"
SEC_TICKERS_CACHE = SEC_CACHE_DIR / "company_tickers.json"
SEC_SUBMISSIONS_DIR = SEC_CACHE_DIR / "submissions"
SEC_FORM4_DIR = SEC_CACHE_DIR / "form4"
FEDREG_CACHE_DIR = CACHE_DIR / "federal_register"
LLM_CACHE_PATH = CACHE_DIR / "llm_polarity_cache.json"

OUT_EQUITIES_PARQUET = V6_DATA_DIR / "supplychain_equities_2010_2026.parquet"
OUT_EDGAR_PARQUET = V6_DATA_DIR / "edgar_events_2010_2026.parquet"
OUT_SUMMARY_JSON = V6_DATA_DIR / "supplychain_summary.json"

OLLAMA_CHAT_URL = "http://127.0.0.1:11434/api/chat"
OLLAMA_MODEL = "qwen3.5:9b-q4_K_M"
LLM_MAX_ITEMS = 32
LLM_TIME_BUDGET_SEC = 180.0

SEC_MIN_INTERVAL_SEC = 0.16  # <= 6.25 req/s (strictly <= 7 req/s)
SEC_MAX_ISSUERS = 65
SEC_MAX_ARCHIVE_FILES_PER_ISSUER = 3
FORM4_MAX_XML_DOWNLOADS = 900
FORM4_CLUSTER_TRADING_DAYS = 10
FORM4_CLUSTER_MIN_INSIDERS = 2
FORM4_FALLBACK_CALENDAR_DAYS = 14

EIGHT_K_TARGET_ITEMS: frozenset[str] = frozenset({"1.01", "1.02", "2.02", "2.06", "7.01", "8.01"})
EIGHT_K_ITEM_LABELS: dict[str, str] = {
    "1.01": "Entry into a Material Definitive Agreement",
    "1.02": "Termination of a Material Definitive Agreement",
    "2.02": "Results of Operations and Financial Condition",
    "2.06": "Material Impairments",
    "7.01": "Regulation FD Disclosure",
    "8.01": "Other Events",
}


@dataclass(frozen=True)
class EquitySpec:
    ticker: str
    sub_industry: str
    sector_etf: str
    sector_etf_fallback: str | None = None
    is_us_domestic_priority: bool = True


def _build_universe() -> tuple[EquitySpec, ...]:
    specs: list[EquitySpec] = []

    # 1. shipping_tankers_lng (BDRY / XLI)
    shipping_bdry = (
        "FRO",
        "STNG",
        "TNK",
        "INSW",
        "DHT",
        "NAT",
        "FLNG",
        "GLNG",
        "LNG",
        "GSL",
        "DAC",
        "ZIM",
        "SBLK",
        "GOGL",
        "MATX",
        "NMM",
        "KEX",
    )
    shipping_xli = ("UNP", "CSX", "NSC", "CNI", "CP", "ODFL", "KNX")
    shipping_us_dom = frozenset({"INSW", "LNG", "MATX", "KEX", "UNP", "CSX", "NSC", "ODFL", "KNX"})
    for t in shipping_bdry:
        specs.append(EquitySpec(t, "shipping_tankers_lng", "BDRY", "XLI", t in shipping_us_dom))
    for t in shipping_xli:
        specs.append(EquitySpec(t, "shipping_tankers_lng", "XLI", None, t in shipping_us_dom))

    # 2. refiners_ep_oilfield (XLE / OIH)
    refiners_xle = (
        "VLO",
        "MPC",
        "PSX",
        "PBF",
        "DINO",
        "XOM",
        "CVX",
        "SHEL",
        "TTE",
        "BP",
        "EQNR",
        "COP",
        "EOG",
        "FANG",
        "DVN",
        "OXY",
        "APA",
        "CTRA",
        "WMB",
        "KMI",
        "OKE",
        "TRGP",
        "CNQ",
        "SU",
        "EQT",
    )
    refiners_oih = ("SLB", "HAL", "BKR", "RIG", "VAL", "NOV")
    refiners_foreign = frozenset({"SHEL", "TTE", "BP", "EQNR", "CNQ", "SU", "RIG"})
    for t in refiners_xle:
        specs.append(EquitySpec(t, "refiners_ep_oilfield", "XLE", None, t not in refiners_foreign))
    for t in refiners_oih:
        specs.append(EquitySpec(t, "refiners_ep_oilfield", "OIH", "XLE", t not in refiners_foreign))

    # 3. semis_ai_capex (SMH)
    semis_all = (
        "TSM",
        "ASML",
        "NVDA",
        "AMD",
        "AVGO",
        "MU",
        "KLAC",
        "LRCX",
        "AMAT",
        "TXN",
        "INTC",
        "QCOM",
        "ADI",
        "NXPI",
        "MRVL",
        "UMC",
        "ON",
        "MPWR",
        "SMCI",
        "VRT",
        "ANET",
        "TER",
        "ENTG",
        "SNPS",
        "CDNS",
        "ARM",
        "DELL",
        "HPE",
        "MCHP",
        "SWKS",
        "STM",
        "WDC",
    )
    semis_foreign = frozenset({"TSM", "ASML", "NXPI", "UMC", "ARM", "STM"})
    for t in semis_all:
        specs.append(EquitySpec(t, "semis_ai_capex", "SMH", None, t not in semis_foreign))

    # 4. defense_aero_airlines (ITA / JETS / XLI)
    def_ita = (
        "LMT",
        "RTX",
        "NOC",
        "GD",
        "LHX",
        "HII",
        "BA",
        "GE",
        "TDG",
        "HEI",
        "TXT",
        "LDOS",
        "CW",
    )
    def_jets = ("DAL", "UAL", "AAL", "LUV", "ALK", "JBLU")
    def_xli = ("FDX", "UPS", "CHRW", "EXPD", "JBHT", "R")
    for t in def_ita:
        specs.append(EquitySpec(t, "defense_aero_airlines", "ITA", "XLI", True))
    for t in def_jets:
        specs.append(EquitySpec(t, "defense_aero_airlines", "JETS", "XLI", True))
    for t in def_xli:
        specs.append(EquitySpec(t, "defense_aero_airlines", "XLI", None, True))

    # 5. fert_ag_metals_uranium_grid (XLB / XME / XLU)
    mat_xlb = (
        "NTR",
        "MOS",
        "CF",
        "FMC",
        "CTVA",
        "ADM",
        "BG",
        "DE",
        "CAT",
        "ETN",
        "PWR",
        "HUBB",
        "VMC",
        "MLM",
        "DOW",
        "LYB",
        "LIN",
        "APD",
        "ALB",
    )
    mat_xme = (
        "FCX",
        "SCCO",
        "NEM",
        "BHP",
        "RIO",
        "VALE",
        "AA",
        "NUE",
        "STLD",
        "CLF",
        "CCJ",
        "TECK",
    )
    mat_xlu = ("CEG", "VST", "NEE", "SO", "DUK")
    mat_foreign = frozenset({"NTR", "BHP", "RIO", "VALE", "CCJ", "TECK", "ETN", "LIN"})
    for t in mat_xlb:
        specs.append(
            EquitySpec(t, "fert_ag_metals_uranium_grid", "XLB", None, t not in mat_foreign)
        )
    for t in mat_xme:
        specs.append(
            EquitySpec(t, "fert_ag_metals_uranium_grid", "XME", "XLB", t not in mat_foreign)
        )
    for t in mat_xlu:
        specs.append(EquitySpec(t, "fert_ag_metals_uranium_grid", "XLU", None, True))

    return tuple(specs)


EQUITY_UNIVERSE: tuple[EquitySpec, ...] = _build_universe()
EQUITY_BY_TICKER: dict[str, EquitySpec] = {s.ticker: s for s in EQUITY_UNIVERSE}
BENCHMARK_ETFS: tuple[str, ...] = (
    "SPY",
    "XLI",
    "BDRY",
    "XLE",
    "OIH",
    "SMH",
    "ITA",
    "JETS",
    "XLB",
    "XME",
    "XLU",
)


# ---------------------------------------------------------------------------
# Helpers: Hashing, Rate Limiting, Parsing
# ---------------------------------------------------------------------------


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _parse_iso_utc(raw: str | None, fallback_date: str | None) -> datetime | None:
    if raw:
        s = raw.strip()
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(s)
            return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)
        except ValueError:
            pass
    if fallback_date:
        try:
            d = date.fromisoformat(fallback_date.strip()[:10])
            # Conservative post-close timestamp (21:00 UTC = 16:00 EST / 17:00 EDT)
            return datetime(d.year, d.month, d.day, 21, 0, 0, tzinfo=UTC)
        except ValueError:
            return None
    return None


class PoliteRateLimiter:
    """Thread/single-process monotonic rate limiter."""

    def __init__(self, min_interval_sec: float) -> None:
        self._min_interval = min_interval_sec
        self._last_ts = 0.0

    def wait(self) -> None:
        now = time.monotonic()
        delta = now - self._last_ts
        if delta < self._min_interval:
            time.sleep(self._min_interval - delta)
        self._last_ts = time.monotonic()


def _polite_get(
    client: httpx.Client,
    url: str,
    *,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
    limiter: PoliteRateLimiter | None = None,
    max_attempts: int = 3,
) -> httpx.Response | None:
    for attempt in range(max_attempts):
        if limiter is not None:
            limiter.wait()
        try:
            resp = client.get(url, headers=headers, params=params)
        except httpx.HTTPError as exc:
            logger.warning("HTTP error %s (attempt %d): %s", url, attempt + 1, exc)
            time.sleep(0.8 * (2**attempt))
            continue
        if resp.status_code == 200:
            return resp
        if resp.status_code in (429, 500, 502, 503, 504):
            backoff = min(8.0, 1.0 * (2**attempt))
            logger.warning(
                "HTTP %d for %s (attempt %d); backing off %.1fs",
                resp.status_code,
                url,
                attempt + 1,
                backoff,
            )
            time.sleep(backoff)
            continue
        logger.warning("HTTP %d (non-retryable) for %s", resp.status_code, url)
        return None
    return None


# ---------------------------------------------------------------------------
# Stage 1: Yahoo Finance v8 Chart Lake & Causal Feature Panel
# ---------------------------------------------------------------------------


@dataclass
class ParsedSeries:
    ticker: str
    dates: list[str]
    open_: npt.NDArray[np.float64]
    high: npt.NDArray[np.float64]
    low: npt.NDArray[np.float64]
    close: npt.NDArray[np.float64]
    adj_close: npt.NDArray[np.float64]
    volume: npt.NDArray[np.float64]
    rets: npt.NDArray[np.float64]  # rets[i] = adj_close[i]/adj_close[i-1] - 1, rets[0] = NaN
    date_to_idx: dict[str, int]


def _extract_yahoo_series(ticker: str, payload: dict[str, Any]) -> ParsedSeries | None:
    chart = payload.get("chart")
    if not isinstance(chart, dict):
        return None
    results = chart.get("result")
    if not isinstance(results, list) or not results:
        return None
    r0 = results[0]
    timestamps = r0.get("timestamp")
    indicators = r0.get("indicators") or {}
    quotes = indicators.get("quote") or []
    if not timestamps or not quotes:
        return None
    q0 = quotes[0]
    adj_list = (indicators.get("adjclose") or [{}])[0].get("adjclose") or []

    opens = q0.get("open") or []
    highs = q0.get("high") or []
    lows = q0.get("low") or []
    closes = q0.get("close") or []
    volumes = q0.get("volume") or []

    # Deduplicate by ISO UTC trading date (keep last bar per date).
    by_date: dict[str, tuple[float, float, float, float, float, float]] = {}
    for idx, ts in enumerate(timestamps):
        if ts is None:
            continue
        d_iso = datetime.fromtimestamp(int(ts), tz=UTC).strftime("%Y-%m-%d")
        if d_iso < START_DATE_ISO or d_iso > END_DATE_ISO:
            continue
        c_raw = closes[idx] if idx < len(closes) else None
        a_raw = adj_list[idx] if idx < len(adj_list) else c_raw
        if c_raw is None or a_raw is None:
            continue
        try:
            c_val = float(c_raw)
            a_val = float(a_raw)
        except (TypeError, ValueError):
            continue
        if not (math.isfinite(c_val) and math.isfinite(a_val) and c_val > 0.0 and a_val > 0.0):
            continue

        def _f(arr: list[Any], i: int, default: float) -> float:
            if i >= len(arr) or arr[i] is None:
                return default
            try:
                v = float(arr[i])
                return v if math.isfinite(v) else default
            except (TypeError, ValueError):
                return default

        o_val = _f(opens, idx, c_val)
        h_val = _f(highs, idx, max(o_val, c_val))
        l_val = _f(lows, idx, min(o_val, c_val))
        v_val = _f(volumes, idx, float("nan"))
        by_date[d_iso] = (o_val, h_val, l_val, c_val, a_val, v_val)

    if len(by_date) < MIN_EQUITY_BARS:
        return None

    dates = sorted(by_date.keys())
    n = len(dates)
    open_arr = np.empty(n, dtype=np.float64)
    high_arr = np.empty(n, dtype=np.float64)
    low_arr = np.empty(n, dtype=np.float64)
    close_arr = np.empty(n, dtype=np.float64)
    adj_arr = np.empty(n, dtype=np.float64)
    vol_arr = np.empty(n, dtype=np.float64)
    for i, d_iso in enumerate(dates):
        o_v, h_v, l_v, c_v, a_v, v_v = by_date[d_iso]
        open_arr[i] = o_v
        high_arr[i] = h_v
        low_arr[i] = l_v
        close_arr[i] = c_v
        adj_arr[i] = a_v
        vol_arr[i] = v_v

    rets = np.full(n, np.nan, dtype=np.float64)
    rets[1:] = adj_arr[1:] / adj_arr[:-1] - 1.0
    date_to_idx = {d_iso: i for i, d_iso in enumerate(dates)}
    return ParsedSeries(
        ticker=ticker,
        dates=dates,
        open_=open_arr,
        high=high_arr,
        low=low_arr,
        close=close_arr,
        adj_close=adj_arr,
        volume=vol_arr,
        rets=rets,
        date_to_idx=date_to_idx,
    )


def fetch_yahoo_supplychain() -> tuple[dict[str, ParsedSeries], dict[str, str]]:
    """Fetch & cache Yahoo Finance v8 daily bars for benchmark ETFs and supply-chain equities."""
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    raw_cache: dict[str, dict[str, Any]] = {}
    if YAHOO_CACHE_PATH.exists():
        loaded = json.loads(YAHOO_CACHE_PATH.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            raw_cache = loaded
            logger.info("Loaded %d cached Yahoo tickers from %s", len(raw_cache), YAHOO_CACHE_PATH)

    all_symbols = list(dict.fromkeys([*BENCHMARK_ETFS, *(s.ticker for s in EQUITY_UNIVERSE)]))
    missing = [sym for sym in all_symbols if sym not in raw_cache]
    skipped: dict[str, str] = {}

    if missing:
        logger.info("Fetching %d missing tickers from Yahoo Finance v8 chart API...", len(missing))
        limiter = PoliteRateLimiter(0.08)
        with httpx.Client(timeout=25.0, follow_redirects=True) as client:
            for idx, sym in enumerate(missing, start=1):
                url = (
                    f"https://query1.finance.yahoo.com/v8/finance/chart/{urllib.parse.quote(sym)}"
                    f"?period1={PERIOD1_TS}&period2={PERIOD2_TS}&interval=1d&events=div,splits"
                )
                resp = _polite_get(client, url, headers=YAHOO_HEADERS, limiter=limiter)
                if resp is None:
                    skipped[sym] = "http_failed_or_not_found"
                    continue
                try:
                    data = resp.json()
                except ValueError:
                    skipped[sym] = "invalid_json"
                    continue
                chart = data.get("chart") or {}
                if chart.get("error") or not chart.get("result"):
                    skipped[sym] = f"yahoo_error:{chart.get('error')}"
                    continue
                raw_cache[sym] = data
                if idx % 25 == 0 or idx == len(missing):
                    YAHOO_CACHE_PATH.write_text(
                        json.dumps(raw_cache, separators=(",", ":")),
                        encoding="utf-8",
                    )
                    logger.info(
                        "Yahoo progress: %d/%d fetched (cached %d)",
                        idx,
                        len(missing),
                        len(raw_cache),
                    )

        YAHOO_CACHE_PATH.write_text(
            json.dumps(raw_cache, separators=(",", ":")),
            encoding="utf-8",
        )

    parsed: dict[str, ParsedSeries] = {}
    for sym in all_symbols:
        payload = raw_cache.get(sym)
        if payload is None:
            skipped.setdefault(sym, "missing_from_cache")
            continue
        series = _extract_yahoo_series(sym, payload)
        if series is None:
            skipped[sym] = f"insufficient_valid_bars(<{MIN_EQUITY_BARS})"
            continue
        parsed[sym] = series

    return parsed, skipped


def _rolling_causal_beta(
    ticker_series: ParsedSeries,
    bench_series: ParsedSeries,
    window: int = BETA_WINDOW,
    min_obs: int = BETA_MIN_OBS,
) -> npt.NDArray[np.float64]:
    """Compute strictly causal rolling OLS beta ending at ``t-1`` (``prev_bar_date < date``).

    For row index ``i``, uses aligned daily simple returns on dates ``[t-window .. t-1]``
    where ``t = ticker_series.dates[i]``.
    """
    n = len(ticker_series.dates)
    out = np.full(n, np.nan, dtype=np.float64)
    aligned_b = np.full(n, np.nan, dtype=np.float64)
    b_map = bench_series.date_to_idx
    b_rets = bench_series.rets
    for i, d_iso in enumerate(ticker_series.dates):
        bi = b_map.get(d_iso)
        if bi is not None:
            aligned_b[i] = b_rets[bi]

    t_rets = ticker_series.rets
    valid = np.isfinite(t_rets) & np.isfinite(aligned_b)
    x = np.where(valid, aligned_b, 0.0)
    y = np.where(valid, t_rets, 0.0)
    w = valid.astype(np.float64)

    # Prefix sums for O(n) exact trailing window [i-window .. i-1]
    cw = np.concatenate(([0.0], np.cumsum(w)))
    cx = np.concatenate(([0.0], np.cumsum(x)))
    cy = np.concatenate(([0.0], np.cumsum(y)))
    cxx = np.concatenate(([0.0], np.cumsum(x * x)))
    cxy = np.concatenate(([0.0], np.cumsum(x * y)))

    for i in range(window + 1, n):
        # Strictly ending at i-1 (inclusive), length == window
        lo = i - window
        hi = i
        cnt = cw[hi] - cw[lo]
        if cnt < min_obs:
            continue
        sx = cx[hi] - cx[lo]
        sy = cy[hi] - cy[lo]
        sxx = cxx[hi] - cxx[lo]
        sxy = cxy[hi] - cxy[lo]
        mx = sx / cnt
        my = sy / cnt
        var_x = sxx / cnt - mx * mx
        if var_x <= 1e-12:
            continue
        cov_xy = sxy / cnt - mx * my
        out[i] = cov_xy / var_x
    return out


def build_equities_panel(
    series_map: dict[str, ParsedSeries],
    skipped_fetch: dict[str, str],
) -> dict[str, Any]:
    """Build causal equities Parquet and return audit metadata."""
    spy = series_map.get("SPY")
    if spy is None:
        raise RuntimeError("SPY benchmark series is required and missing!")

    live_specs = [s for s in EQUITY_UNIVERSE if s.ticker in series_map]
    skipped_equities = {
        s.ticker: skipped_fetch.get(s.ticker, "missing")
        for s in EQUITY_UNIVERSE
        if s.ticker not in series_map
    }

    if len(live_specs) < MIN_LIVE_EQUITIES:
        raise RuntimeError(
            f"Only {len(live_specs)} live verified equities (< {MIN_LIVE_EQUITIES} required)! "
            f"Skipped: {skipped_equities}"
        )

    col_date: list[str] = []
    col_ticker: list[str] = []
    col_sub_ind: list[str] = []
    col_sector_etf: list[str] = []
    col_sector_used: list[str] = []
    col_bar_idx: list[npt.NDArray[np.int32]] = []
    col_prev_date: list[str | None] = []

    arr_chunks: dict[str, list[npt.NDArray[np.float64]]] = {
        k: []
        for k in (
            "open_lag1",
            "high_lag1",
            "low_lag1",
            "close_lag1",
            "adj_close_lag1",
            "volume_lag1",
            "ret_1d",
            "ret_5d",
            "ret_20d",
            "ret_60d",
            "rv_22d",
            "beta_spy_60d",
            "beta_sector_60d",
            "ret_close_t",
            "fwd_ret_1d",
            "fwd_ret_5d",
            "fwd_ret_10d",
        )
    }
    col_investable: list[npt.NDArray[np.bool_]] = []

    per_sector_counts: dict[str, int] = {}
    all_dates_min = "9999-99-99"
    all_dates_max = "0000-00-00"

    for spec in live_specs:
        sb = series_map[spec.ticker]
        n = len(sb.dates)
        per_sector_counts[spec.sub_industry] = per_sector_counts.get(spec.sub_industry, 0) + 1
        all_dates_min = min(all_dates_min, sb.dates[0])
        all_dates_max = max(all_dates_max, sb.dates[-1])

        bar_idx = np.arange(n, dtype=np.int32)
        is_inv = bar_idx >= INVESTABLE_WARMUP_BARS

        open_lag1 = np.full(n, np.nan, dtype=np.float64)
        high_lag1 = np.full(n, np.nan, dtype=np.float64)
        low_lag1 = np.full(n, np.nan, dtype=np.float64)
        close_lag1 = np.full(n, np.nan, dtype=np.float64)
        adj_lag1 = np.full(n, np.nan, dtype=np.float64)
        vol_lag1 = np.full(n, np.nan, dtype=np.float64)
        open_lag1[1:] = sb.open_[:-1]
        high_lag1[1:] = sb.high[:-1]
        low_lag1[1:] = sb.low[:-1]
        close_lag1[1:] = sb.close[:-1]
        adj_lag1[1:] = sb.adj_close[:-1]
        vol_lag1[1:] = sb.volume[:-1]

        ret_1d = np.full(n, np.nan, dtype=np.float64)
        ret_5d = np.full(n, np.nan, dtype=np.float64)
        ret_20d = np.full(n, np.nan, dtype=np.float64)
        ret_60d = np.full(n, np.nan, dtype=np.float64)
        ret_1d[1:] = sb.rets[:-1]
        if n > 6:
            ret_5d[6:] = sb.adj_close[5:-1] / sb.adj_close[:-6] - 1.0
        if n > 21:
            ret_20d[21:] = sb.adj_close[20:-1] / sb.adj_close[:-21] - 1.0
        if n > 61:
            ret_60d[61:] = sb.adj_close[60:-1] / sb.adj_close[:-61] - 1.0

        rv_22d = np.full(n, np.nan, dtype=np.float64)
        for i in range(RV_WINDOW + 1, n):
            win = sb.rets[i - RV_WINDOW : i]
            if np.all(np.isfinite(win)):
                rv_22d[i] = float(np.std(win, ddof=1) * SQRT_ANNUALIZATION)

        beta_spy = _rolling_causal_beta(sb, spy)

        primary_bench = series_map.get(spec.sector_etf)
        fallback_bench = (
            series_map.get(spec.sector_etf_fallback) if spec.sector_etf_fallback else None
        )
        if primary_bench is not None:
            beta_sec_pri = _rolling_causal_beta(sb, primary_bench)
        else:
            beta_sec_pri = np.full(n, np.nan, dtype=np.float64)

        if fallback_bench is not None:
            beta_sec_fb = _rolling_causal_beta(sb, fallback_bench)
            use_pri = np.isfinite(beta_sec_pri)
            beta_sec = np.where(use_pri, beta_sec_pri, beta_sec_fb)
            sec_used_list = [
                spec.sector_etf
                if (bool(use_pri[i]) or not math.isfinite(beta_sec_fb[i]))
                else spec.sector_etf_fallback or spec.sector_etf
                for i in range(n)
            ]
        else:
            beta_sec = beta_sec_pri
            sec_used_list = [spec.sector_etf] * n

        # Realized close-to-close return at t and right-censored forward returns.
        ret_close_t = sb.rets.copy()
        fwd_1d = np.full(n, np.nan, dtype=np.float64)
        fwd_5d = np.full(n, np.nan, dtype=np.float64)
        fwd_10d = np.full(n, np.nan, dtype=np.float64)
        if n > 1:
            fwd_1d[:-1] = sb.adj_close[1:] / sb.adj_close[:-1] - 1.0
        if n > 5:
            fwd_5d[:-5] = sb.adj_close[5:] / sb.adj_close[:-5] - 1.0
        if n > 10:
            fwd_10d[:-10] = sb.adj_close[10:] / sb.adj_close[:-10] - 1.0

        col_date.extend(sb.dates)
        col_ticker.extend([spec.ticker] * n)
        col_sub_ind.extend([spec.sub_industry] * n)
        col_sector_etf.extend([spec.sector_etf] * n)
        col_sector_used.extend(sec_used_list)
        col_bar_idx.append(bar_idx)
        col_prev_date.append(None)
        col_prev_date.extend(sb.dates[:-1])
        col_investable.append(is_inv)

        arr_chunks["open_lag1"].append(open_lag1)
        arr_chunks["high_lag1"].append(high_lag1)
        arr_chunks["low_lag1"].append(low_lag1)
        arr_chunks["close_lag1"].append(close_lag1)
        arr_chunks["adj_close_lag1"].append(adj_lag1)
        arr_chunks["volume_lag1"].append(vol_lag1)
        arr_chunks["ret_1d"].append(ret_1d)
        arr_chunks["ret_5d"].append(ret_5d)
        arr_chunks["ret_20d"].append(ret_20d)
        arr_chunks["ret_60d"].append(ret_60d)
        arr_chunks["rv_22d"].append(rv_22d)
        arr_chunks["beta_spy_60d"].append(beta_spy)
        arr_chunks["beta_sector_60d"].append(beta_sec)
        arr_chunks["ret_close_t"].append(ret_close_t)
        arr_chunks["fwd_ret_1d"].append(fwd_1d)
        arr_chunks["fwd_ret_5d"].append(fwd_5d)
        arr_chunks["fwd_ret_10d"].append(fwd_10d)

    # Concatenate and audit causality invariants before writing.
    arrays: dict[str, pa.Array] = {
        "date": pa.array(col_date, type=pa.string()),
        "ticker": pa.array(col_ticker, type=pa.string()),
        "sub_industry": pa.array(col_sub_ind, type=pa.string()),
        "sector_etf": pa.array(col_sector_etf, type=pa.string()),
        "sector_etf_used": pa.array(col_sector_used, type=pa.string()),
        "bar_idx": pa.array(np.concatenate(col_bar_idx), type=pa.int32()),
        "prev_bar_date": pa.array(col_prev_date, type=pa.string()),
        "is_investable": pa.array(np.concatenate(col_investable), type=pa.bool_()),
    }
    inf_count = 0
    for k, chunks in arr_chunks.items():
        merged = np.concatenate(chunks)
        inf_count += int(np.sum(np.isinf(merged)))
        arrays[k] = pa.array(merged, type=pa.float64(), from_pandas=True)

    # Check prev_bar_date < date strictly for all non-null prev_bar_date.
    prev_violations = sum(
        1
        for d_cur, d_prev in zip(col_date, col_prev_date, strict=True)
        if d_prev is not None and d_prev >= d_cur
    )
    if prev_violations > 0:
        raise AssertionError(
            f"Causality violation: {prev_violations} rows with prev_bar_date >= date"
        )
    if inf_count > 0:
        raise AssertionError(f"Numeric violation: {inf_count} infinite values in equities panel")

    table = pa.table(arrays)
    # Sort canonically by (date, ticker)
    sort_indices = pc.sort_indices(
        table, sort_keys=[("date", "ascending"), ("ticker", "ascending")]
    )
    table = table.take(sort_indices)

    # Verify tail right-censoring on last trading date.
    last_mask = pc.equal(table.column("date"), all_dates_max)
    tail_censor_ok: dict[str, bool] = {}
    for col in ("fwd_ret_1d", "fwd_ret_5d", "fwd_ret_10d"):
        sliced = table.filter(last_mask).column(col).to_numpy(zero_copy_only=False)
        tail_censor_ok[col] = bool(np.all(np.isnan(sliced)))

    V6_DATA_DIR.mkdir(parents=True, exist_ok=True)
    pq.write_table(table, OUT_EQUITIES_PARQUET, compression="zstd")
    logger.info(
        "Wrote %s (%d rows, %d live equities, %s..%s)",
        OUT_EQUITIES_PARQUET,
        table.num_rows,
        len(live_specs),
        all_dates_min,
        all_dates_max,
    )

    return {
        "parquet_path": str(OUT_EQUITIES_PARQUET),
        "n_rows": table.num_rows,
        "n_live_equities": len(live_specs),
        "n_candidate_equities": len(EQUITY_UNIVERSE),
        "n_benchmark_etfs_loaded": sum(1 for b in BENCHMARK_ETFS if b in series_map),
        "date_min": all_dates_min,
        "date_max": all_dates_max,
        "sub_industry_counts": dict(sorted(per_sector_counts.items())),
        "skipped_tickers": dict(sorted(skipped_equities.items())),
        "skipped_benchmarks": {
            b: skipped_fetch[b]
            for b in BENCHMARK_ETFS
            if b not in series_map and b in skipped_fetch
        },
        "prev_bar_date_violations": prev_violations,
        "inf_count": inf_count,
        "tail_censor_ok": tail_censor_ok,
        "investable_rows": int(pc.sum(table.column("is_investable")).as_py()),
    }


# ---------------------------------------------------------------------------
# Stage 2: SEC EDGAR (Form 4 Insider Clusters + 8-K Filings)
# ---------------------------------------------------------------------------


def _fetch_sec_ticker_map(client: httpx.Client, limiter: PoliteRateLimiter) -> dict[str, str]:
    SEC_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    if SEC_TICKERS_CACHE.exists():
        raw = SEC_TICKERS_CACHE.read_bytes()
    else:
        resp = _polite_get(
            client,
            "https://www.sec.gov/files/company_tickers.json",
            headers=SEC_HEADERS,
            limiter=limiter,
        )
        if resp is None:
            raise RuntimeError("Failed to fetch SEC company_tickers.json")
        raw = resp.content
        SEC_TICKERS_CACHE.write_bytes(raw)

    data = json.loads(raw.decode("utf-8"))
    mapping: dict[str, str] = {}
    for entry in data.values():
        tkr = str(entry.get("ticker", "")).upper().strip()
        cik_raw = entry.get("cik_str")
        if tkr and cik_raw is not None:
            mapping[tkr] = str(int(cik_raw)).zfill(10)
    return mapping


def _select_sec_issuers(
    live_tickers: list[str],
    cik_map: dict[str, str],
) -> list[tuple[str, str, str]]:
    """Select up to ``SEC_MAX_ISSUERS`` balanced US domestic issuers across all 5 sub-industries."""
    by_sector: dict[str, list[tuple[str, str, str]]] = {}
    for tkr in live_tickers:
        cik = cik_map.get(tkr) or cik_map.get(tkr.replace("-", "."))
        if not cik:
            continue
        spec = EQUITY_BY_TICKER[tkr]
        by_sector.setdefault(spec.sub_industry, []).append((tkr, cik, spec.sub_industry))

    # Prefer US domestic priority issuers first in each sector.
    for sec, items in by_sector.items():
        items.sort(key=lambda x: (0 if EQUITY_BY_TICKER[x[0]].is_us_domestic_priority else 1, x[0]))
        by_sector[sec] = items

    selected: list[tuple[str, str, str]] = []
    sectors = sorted(by_sector.keys())
    idx = 0
    while len(selected) < SEC_MAX_ISSUERS:
        added_any = False
        for sec in sectors:
            items = by_sector[sec]
            if idx < len(items) and len(selected) < SEC_MAX_ISSUERS:
                selected.append(items[idx])
                added_any = True
        if not added_any:
            break
        idx += 1
    return selected


def _fetch_submissions_with_archives(
    client: httpx.Client,
    limiter: PoliteRateLimiter,
    cik: str,
) -> list[tuple[dict[str, Any], str, str]]:
    """Return ``(filings_dict, source_sha256, locator_prefix)`` for recent + archive JSONs."""
    SEC_SUBMISSIONS_DIR.mkdir(parents=True, exist_ok=True)
    main_path = SEC_SUBMISSIONS_DIR / f"CIK{cik}.json"
    if main_path.exists():
        raw = main_path.read_bytes()
    else:
        resp = _polite_get(
            client,
            f"https://data.sec.gov/submissions/CIK{cik}.json",
            headers=SEC_HEADERS,
            limiter=limiter,
        )
        if resp is None:
            return []
        raw = resp.content
        main_path.write_bytes(raw)

    try:
        doc = json.loads(raw.decode("utf-8"))
    except ValueError:
        return []
    filings_root = doc.get("filings") or {}
    recent = filings_root.get("recent") or {}
    results: list[tuple[dict[str, Any], str, str]] = [
        (recent, _sha256_bytes(raw), f"CIK{cik}.json#filings.recent")
    ]

    # Pull up to SEC_MAX_ARCHIVE_FILES_PER_ISSUER archive files overlapping 2010..2026.
    archive_files = filings_root.get("files") or []
    fetched_archives = 0
    for fmeta in archive_files:
        if fetched_archives >= SEC_MAX_ARCHIVE_FILES_PER_ISSUER:
            break
        fname = str(fmeta.get("name") or "")
        filing_to = str(fmeta.get("filingTo") or "")
        if not fname or (filing_to and filing_to < START_DATE_ISO):
            continue
        arch_path = SEC_SUBMISSIONS_DIR / fname
        if arch_path.exists():
            a_raw = arch_path.read_bytes()
        else:
            resp = _polite_get(
                client,
                f"https://data.sec.gov/submissions/{fname}",
                headers=SEC_HEADERS,
                limiter=limiter,
            )
            if resp is None:
                continue
            a_raw = resp.content
            arch_path.write_bytes(a_raw)
        try:
            a_doc = json.loads(a_raw.decode("utf-8"))
        except ValueError:
            continue
        results.append((a_doc, _sha256_bytes(a_raw), f"{fname}#root"))
        fetched_archives += 1
    return results


@dataclass
class Form4Meta:
    ticker: str
    cik: str
    sub_industry: str
    accession: str
    filing_date: str
    filed_at_utc: datetime
    primary_doc: str
    source_sha256: str
    locator: str

    @property
    def raw_xml_name(self) -> str:
        return Path(self.primary_doc).name

    @property
    def archive_url(self) -> str:
        acc_clean = self.accession.replace("-", "")
        return f"https://www.sec.gov/Archives/edgar/data/{int(self.cik)}/{acc_clean}/{self.raw_xml_name}"


@dataclass
class Form4Purchase:
    meta: Form4Meta
    owner_cik: str
    owner_name: str
    total_shares: float
    total_dollar_value: float
    n_tx: int
    xml_sha256: str


def _parse_form4_xml(xml_bytes: bytes) -> tuple[str, str, float, float, int] | None:
    """Strictly parse Form 4 XML for open-market purchases (``transactionCode == 'P'``)."""
    try:
        root = ET.fromstring(xml_bytes)
    except ET.ParseError:
        return None

    owner_cik = ""
    owner_name = ""
    owner_el = root.find(".//reportingOwner/reportingOwnerId")
    if owner_el is not None:
        c_el = owner_el.find("rptOwnerCik")
        n_el = owner_el.find("rptOwnerName")
        owner_cik = (c_el.text or "").strip().zfill(10) if c_el is not None and c_el.text else ""
        owner_name = (n_el.text or "").strip() if n_el is not None and n_el.text else ""
    if not owner_cik:
        return None

    total_shares = 0.0
    total_dollars = 0.0
    n_tx = 0
    for tx in root.findall(".//nonDerivativeTransaction"):
        code_el = tx.find("./transactionCoding/transactionCode")
        if code_el is None or (code_el.text or "").strip().upper() != "P":
            continue
        ad_el = tx.find("./transactionAmounts/transactionAcquiredDisposedCode/value")
        if ad_el is not None and (ad_el.text or "").strip().upper() == "D":
            continue
        sh_el = tx.find("./transactionAmounts/transactionShares/value")
        pr_el = tx.find("./transactionAmounts/transactionPricePerShare/value")
        if sh_el is None or pr_el is None or not sh_el.text or not pr_el.text:
            continue
        try:
            shares = float(sh_el.text.strip())
            price = float(pr_el.text.strip())
        except ValueError:
            continue
        if shares <= 0.0 or price <= 0.0 or not (math.isfinite(shares) and math.isfinite(price)):
            continue
        total_shares += shares
        total_dollars += shares * price
        n_tx += 1

    if n_tx == 0 or total_dollars <= 0.0:
        return None
    return owner_cik, owner_name, total_shares, total_dollars, n_tx


def _normalize_items(raw_items: Any) -> list[str]:
    if isinstance(raw_items, list):
        return [str(x).strip() for x in raw_items if str(x).strip()]
    if isinstance(raw_items, str) and raw_items.strip():
        return [part.strip() for part in raw_items.split(",") if part.strip()]
    return []


def collect_sec_edgar_events(
    live_tickers: list[str],
    spy_series: ParsedSeries,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Collect verified Form 4 open-market purchase clusters and 8-K filings."""
    limiter = PoliteRateLimiter(SEC_MIN_INTERVAL_SEC)
    form4_candidates: list[Form4Meta] = []
    eight_k_events: list[dict[str, Any]] = []
    issuers_fetched = 0

    with httpx.Client(timeout=25.0, follow_redirects=True) as client:
        cik_map = _fetch_sec_ticker_map(client, limiter)
        issuers = _select_sec_issuers(live_tickers, cik_map)
        logger.info("Fetching SEC EDGAR submissions for %d issuers...", len(issuers))

        for idx, (tkr, cik, sub_ind) in enumerate(issuers, start=1):
            blocks = _fetch_submissions_with_archives(client, limiter, cik)
            if not blocks:
                continue
            issuers_fetched += 1
            seen_acc: set[str] = set()

            for block, sha256_hex, loc_prefix in blocks:
                forms = block.get("form") or []
                accessions = block.get("accessionNumber") or []
                f_dates = block.get("filingDate") or []
                acc_dts = block.get("acceptanceDateTime") or []
                prim_docs = block.get("primaryDocument") or []
                prim_descs = block.get("primaryDocDescription") or []
                items_col = block.get("items") or []

                n = len(forms)
                for i in range(n):
                    form = str(forms[i]).strip()
                    if form not in ("4", "8-K"):
                        continue
                    f_date = str(f_dates[i]).strip() if i < len(f_dates) else ""
                    if not (START_DATE_ISO <= f_date <= END_DATE_ISO):
                        continue
                    acc = str(accessions[i]).strip() if i < len(accessions) else ""
                    if not acc or acc in seen_acc:
                        continue
                    acc_dt_raw = str(acc_dts[i]).strip() if i < len(acc_dts) else ""
                    filed_utc = _parse_iso_utc(acc_dt_raw, f_date)
                    if filed_utc is None:
                        continue
                    prim_doc = str(prim_docs[i]).strip() if i < len(prim_docs) else ""
                    seen_acc.add(acc)

                    if form == "4":
                        if not prim_doc.lower().endswith(".xml"):
                            continue
                        form4_candidates.append(
                            Form4Meta(
                                ticker=tkr,
                                cik=cik,
                                sub_industry=sub_ind,
                                accession=acc,
                                filing_date=f_date,
                                filed_at_utc=filed_utc,
                                primary_doc=prim_doc,
                                source_sha256=sha256_hex,
                                locator=f"{loc_prefix}[acc={acc}]",
                            )
                        )
                    elif form == "8-K":
                        item_list = _normalize_items(items_col[i] if i < len(items_col) else [])
                        matched = sorted(it for it in item_list if it in EIGHT_K_TARGET_ITEMS)
                        if not matched:
                            continue
                        desc = str(prim_descs[i]).strip() if i < len(prim_descs) else "8-K"
                        item_text = "; ".join(
                            f"Item {it} ({EIGHT_K_ITEM_LABELS.get(it, 'Material Event')})"
                            for it in matched
                        )
                        src_text = (
                            f"{tkr} Form 8-K filed {f_date}: {item_text}. Description: {desc}."
                        )
                        acc_clean = acc.replace("-", "")
                        url = (
                            f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_clean}/{prim_doc}"
                            if prim_doc
                            else f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_clean}/"
                        )
                        ev_id = _sha256_text(f"SEC_8K|{cik}|{acc}")[:20]
                        eight_k_events.append(
                            {
                                "event_id": ev_id,
                                "event_date": f_date,
                                "filed_at_utc": filed_utc.isoformat(),
                                "first_tradable_date": edgar_first_tradable_date(
                                    filed_utc
                                ).isoformat(),
                                "source": "SEC_8K",
                                "event_type": f"FORM8K_{matched[0]}",
                                "ticker": tkr,
                                "cik": cik,
                                "sub_industry": sub_ind,
                                "accession_or_doc_id": acc,
                                "item_codes": ",".join(matched),
                                "n_insiders": None,
                                "dollar_value": None,
                                "title": f"{tkr} 8-K ({','.join(matched)})",
                                "source_text": src_text,
                                "source_url": url,
                                "source_sha256": sha256_hex,
                                "locator": f"{loc_prefix}[acc={acc}]",
                                "polarity": 0,
                                "polarity_source": "lexicon_fallback",
                                "quote": "",
                                "quote_grounded": False,
                                "llm_attempted": False,
                                "llm_rejected": False,
                            }
                        )
            if idx % 15 == 0 or idx == len(issuers):
                logger.info(
                    "SEC submissions progress: %d/%d issuers (form4=%d, 8k=%d)",
                    idx,
                    len(issuers),
                    len(form4_candidates),
                    len(eight_k_events),
                )

        # Build year-stratified Form 4 cluster bursts (>= 2 Form 4s within 10 trading days).
        trading_dates = spy_series.dates
        date_pos = spy_series.date_to_idx

        def _td_index(d_iso: str) -> int | None:
            pos = date_pos.get(d_iso)
            if pos is not None:
                return pos
            # Binary search for nearest prior/equal trading day
            lo, hi = 0, len(trading_dates) - 1
            best = -1
            while lo <= hi:
                mid = (lo + hi) // 2
                if trading_dates[mid] <= d_iso:
                    best = mid
                    lo = mid + 1
                else:
                    hi = mid - 1
            return best if best >= 0 else None

        by_tkr: dict[str, list[Form4Meta]] = {}
        for m in form4_candidates:
            by_tkr.setdefault(m.ticker, []).append(m)

        cluster_windows: list[tuple[str, list[Form4Meta]]] = []
        for _tkr, items in by_tkr.items():
            items.sort(key=lambda x: x.filing_date)
            # Mark filings that have at least one peer filing within 10 trading days.
            n_it = len(items)
            in_cluster = [False] * n_it
            idxs = [_td_index(x.filing_date) for x in items]
            for i in range(n_it):
                for j in range(i + 1, n_it):
                    if idxs[i] is not None and idxs[j] is not None:
                        td_gap = (idxs[j] or 0) - (idxs[i] or 0)
                        if td_gap <= FORM4_CLUSTER_TRADING_DAYS:
                            in_cluster[i] = True
                            in_cluster[j] = True
                        else:
                            break
                    else:
                        d_gap = (
                            date.fromisoformat(items[j].filing_date)
                            - date.fromisoformat(items[i].filing_date)
                        ).days
                        if d_gap <= FORM4_FALLBACK_CALENDAR_DAYS:
                            in_cluster[i] = True
                            in_cluster[j] = True
                        else:
                            break
            # Group contiguous flagged filings into compact candidate bursts.
            cur: list[Form4Meta] = []
            for i, meta in enumerate(items):
                if not in_cluster[i]:
                    continue
                if cur:
                    d_gap = (
                        date.fromisoformat(meta.filing_date)
                        - date.fromisoformat(cur[-1].filing_date)
                    ).days
                    if d_gap > FORM4_FALLBACK_CALENDAR_DAYS:
                        if len(cur) >= 2:
                            cluster_windows.append((cur[0].filing_date[:4], cur))
                        cur = []
                cur.append(meta)
            if len(cur) >= 2:
                cluster_windows.append((cur[0].filing_date[:4], cur))

        # Stratify candidate bursts across years (2010..2026) and spread across issuers
        # (deterministic hash order, not alphabetical) so DEV, VAL, and SEALED get diverse
        # Form 4 cluster coverage across all 5 sub-industries.
        by_year: dict[str, list[list[Form4Meta]]] = {}
        for yr, burst in cluster_windows:
            by_year.setdefault(yr, []).append(burst)
        for yr in by_year:
            by_year[yr].sort(
                key=lambda b: (
                    len(b),
                    hashlib.sha256(f"{b[0].ticker}|{b[0].filing_date}".encode()).hexdigest()[:8],
                )
            )

        # Ensure VAL (2023-2024) and SEALED (2025-2026) years get balanced first picks.
        selected_metas: list[Form4Meta] = []
        seen_xml_acc: set[str] = set()
        val_sealed_years = [y for y in sorted(by_year.keys(), reverse=True) if y >= "2023"]
        dev_years = [y for y in sorted(by_year.keys(), reverse=True) if y < "2023"]
        years_sorted = sorted(by_year.keys(), reverse=True)
        year_order = [*val_sealed_years, *dev_years]

        # First pass: keep already-cached XMLs in selection so cached hits cost zero HTTP calls.
        cached_acc_set = (
            {p.stem for p in SEC_FORM4_DIR.glob("*.xml")} if SEC_FORM4_DIR.exists() else set()
        )
        for yr in years_sorted:
            for burst in by_year[yr]:
                for m in burst[:5]:
                    acc_clean = m.accession.replace("-", "")
                    if acc_clean in cached_acc_set and m.accession not in seen_xml_acc:
                        selected_metas.append(m)
                        seen_xml_acc.add(m.accession)

        # Second pass: fill remaining budget round-robin across years (VAL/SEALED weighted 2x).
        burst_idx = 0
        while len(selected_metas) < FORM4_MAX_XML_DOWNLOADS:
            progressed = False
            for yr in [*val_sealed_years, *year_order]:
                bursts = by_year[yr]
                if burst_idx < len(bursts):
                    sample = bursts[burst_idx][:4]
                    added = False
                    for m in sample:
                        if (
                            m.accession not in seen_xml_acc
                            and len(selected_metas) < FORM4_MAX_XML_DOWNLOADS
                        ):
                            selected_metas.append(m)
                            seen_xml_acc.add(m.accession)
                            added = True
                    if added:
                        progressed = True
            if not progressed:
                break
            burst_idx += 1

        logger.info(
            "Downloading/parsing %d stratified Form 4 XMLs (%d years, %d candidate bursts)...",
            len(selected_metas),
            len(years_sorted),
            len(cluster_windows),
        )

        SEC_FORM4_DIR.mkdir(parents=True, exist_ok=True)
        verified_purchases: list[Form4Purchase] = []
        xml_fetched = 0
        xml_cache_hits = 0
        for idx, meta in enumerate(selected_metas, start=1):
            acc_clean = meta.accession.replace("-", "")
            xml_path = SEC_FORM4_DIR / f"{acc_clean}.xml"
            if xml_path.exists():
                xml_bytes = xml_path.read_bytes()
                xml_cache_hits += 1
            else:
                resp = _polite_get(client, meta.archive_url, headers=SEC_HEADERS, limiter=limiter)
                if resp is None:
                    continue
                xml_bytes = resp.content
                xml_path.write_bytes(xml_bytes)
                xml_fetched += 1

            parsed = _parse_form4_xml(xml_bytes)
            if parsed is not None:
                o_cik, o_name, shares, dollars, n_tx = parsed
                verified_purchases.append(
                    Form4Purchase(
                        meta=meta,
                        owner_cik=o_cik,
                        owner_name=o_name,
                        total_shares=shares,
                        total_dollar_value=dollars,
                        n_tx=n_tx,
                        xml_sha256=_sha256_bytes(xml_bytes),
                    )
                )
            if idx % 100 == 0 or idx == len(selected_metas):
                logger.info(
                    "Form 4 XML progress: %d/%d (verified code=P purchases=%d)",
                    idx,
                    len(selected_metas),
                    len(verified_purchases),
                )

    # Cluster verified code=='P' buys (>= 2 distinct insiders within 10 trading days).
    purch_by_tkr: dict[str, list[Form4Purchase]] = {}
    for p in verified_purchases:
        purch_by_tkr.setdefault(p.meta.ticker, []).append(p)

    cluster_events: list[dict[str, Any]] = []
    for tkr, p_list in sorted(purch_by_tkr.items()):
        p_list.sort(key=lambda x: x.meta.filed_at_utc)
        used_end = -1
        for i, anchor in enumerate(p_list):
            if i <= used_end:
                continue
            window: list[Form4Purchase] = [anchor]
            a_td = _td_index(anchor.meta.filing_date)
            for j in range(i + 1, len(p_list)):
                cand = p_list[j]
                c_td = _td_index(cand.meta.filing_date)
                within = False
                if a_td is not None and c_td is not None:
                    within = (c_td - a_td) <= FORM4_CLUSTER_TRADING_DAYS
                else:
                    within = (
                        date.fromisoformat(cand.meta.filing_date)
                        - date.fromisoformat(anchor.meta.filing_date)
                    ).days <= FORM4_FALLBACK_CALENDAR_DAYS
                if within:
                    window.append(cand)
                else:
                    break
            distinct_insiders = {w.owner_cik for w in window}
            if len(distinct_insiders) >= FORM4_CLUSTER_MIN_INSIDERS:
                confirming = window[-1]
                used_end = i + len(window) - 1
                total_usd = sum(w.total_dollar_value for w in window)
                total_sh = sum(w.total_shares for w in window)
                owner_names = ", ".join(sorted({w.owner_name or w.owner_cik for w in window})[:4])
                acc_list = ",".join(w.meta.accession for w in window)
                ev_id = _sha256_text(f"SEC_FORM4_CLUSTER|{tkr}|{acc_list}")[:20]
                src_text = (
                    f"{tkr} Form 4 open-market purchase cluster (transactionCode=P): "
                    f"{len(distinct_insiders)} distinct insiders ({owner_names}) bought "
                    f"{total_sh:,.0f} shares totaling ${total_usd:,.0f} between "
                    f"{window[0].meta.filing_date} and {confirming.meta.filing_date}."
                )
                quote_str = f"transactionCode=P: {len(distinct_insiders)} distinct insiders"
                cluster_events.append(
                    {
                        "event_id": ev_id,
                        "event_date": confirming.meta.filing_date,
                        "filed_at_utc": confirming.meta.filed_at_utc.isoformat(),
                        "first_tradable_date": edgar_first_tradable_date(
                            confirming.meta.filed_at_utc
                        ).isoformat(),
                        "source": "SEC_FORM4",
                        "event_type": "FORM4_CLUSTER_BUY",
                        "ticker": tkr,
                        "cik": confirming.meta.cik,
                        "sub_industry": confirming.meta.sub_industry,
                        "accession_or_doc_id": confirming.meta.accession,
                        "item_codes": "P",
                        "n_insiders": len(distinct_insiders),
                        "dollar_value": round(total_usd, 2),
                        "title": (
                            f"{tkr} Form 4 Insider Cluster Buy "
                            f"({len(distinct_insiders)} insiders, ${total_usd:,.0f})"
                        ),
                        "source_text": src_text,
                        "source_url": confirming.meta.archive_url,
                        "source_sha256": confirming.xml_sha256,
                        "locator": (
                            f"form4/{confirming.meta.accession.replace('-', '')}.xml"
                            "#nonDerivativeTransaction[code=P]"
                        ),
                        "polarity": 1,
                        "polarity_source": "form4_tx_code_P",
                        "quote": quote_str,
                        "quote_grounded": quote_str in src_text,
                        "llm_attempted": False,
                        "llm_rejected": False,
                    }
                )

    stats = {
        "issuers_selected": issuers_fetched,
        "form4_metadata_candidates": len(form4_candidates),
        "form4_candidate_bursts": len(cluster_windows),
        "form4_xmls_inspected": len(selected_metas),
        "form4_xmls_fetched_live": xml_fetched,
        "form4_xmls_cache_hits": xml_cache_hits,
        "form4_verified_code_p_filings": len(verified_purchases),
        "form4_cluster_events": len(cluster_events),
        "eight_k_events": len(eight_k_events),
    }
    return [*cluster_events, *eight_k_events], stats


# ---------------------------------------------------------------------------
# Stage 3: Federal Register BIS / OFAC Documents (2010..2026)
# ---------------------------------------------------------------------------

FEDREG_QUERIES: tuple[tuple[str, str, str, str], ...] = (
    ("FEDREG_BIS", "industry-and-security-bureau", "export control", "semis_ai_capex"),
    ("FEDREG_BIS", "industry-and-security-bureau", "entity list", "semis_ai_capex"),
    ("FEDREG_BIS", "industry-and-security-bureau", "semiconductor", "semis_ai_capex"),
    ("FEDREG_OFAC", "foreign-assets-control-office", "sanctions", "refiners_ep_oilfield"),
    ("FEDREG_OFAC", "foreign-assets-control-office", "petroleum", "refiners_ep_oilfield"),
    ("FEDREG_OFAC", "foreign-assets-control-office", "tanker", "shipping_tankers_lng"),
    ("FEDREG_OFAC", "foreign-assets-control-office", "maritime", "shipping_tankers_lng"),
)

FEDREG_WINDOWS: tuple[tuple[str, str], ...] = (
    ("2010-01-01", "2015-12-31"),
    ("2016-01-01", "2020-12-31"),
    ("2021-01-01", "2023-12-31"),
    ("2024-01-01", "2026-12-29"),
)


def collect_federal_register_events() -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch and Bronze-cache Federal Register BIS export-control & OFAC sanctions documents."""
    FEDREG_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    limiter = PoliteRateLimiter(0.25)
    seen_docs: set[str] = set()
    events: list[dict[str, Any]] = []
    bis_count = 0
    ofac_count = 0

    with httpx.Client(timeout=25.0, follow_redirects=True) as client:
        for source, agency, term, sector in FEDREG_QUERIES:
            for d_start, d_end in FEDREG_WINDOWS:
                slug = re.sub(r"[^a-z0-9]+", "_", f"{agency}_{term}_{d_start}_{d_end}".lower())
                cache_path = FEDREG_CACHE_DIR / f"{slug}.json"
                if cache_path.exists():
                    raw = cache_path.read_bytes()
                else:
                    params: dict[str, Any] = {
                        "per_page": 25,
                        "order": "newest",
                        "conditions[agencies][]": agency,
                        "conditions[term]": term,
                        "conditions[publication_date][gte]": d_start,
                        "conditions[publication_date][lte]": d_end,
                    }
                    resp = _polite_get(
                        client,
                        "https://www.federalregister.gov/api/v1/documents.json",
                        headers=FREDREG_HEADERS,
                        params=params,
                        limiter=limiter,
                    )
                    if resp is None:
                        continue
                    raw = resp.content
                    cache_path.write_bytes(raw)

                sha256_hex = _sha256_bytes(raw)
                try:
                    data = json.loads(raw.decode("utf-8"))
                except ValueError:
                    continue
                results = data.get("results") or []
                for idx, doc in enumerate(results):
                    doc_num = str(doc.get("document_number") or "").strip()
                    pub_date = str(doc.get("publication_date") or "").strip()[:10]
                    if not doc_num or doc_num in seen_docs:
                        continue
                    if not (START_DATE_ISO <= pub_date <= END_DATE_ISO):
                        continue
                    seen_docs.add(doc_num)
                    title = str(doc.get("title") or "").strip()
                    abstract = str(doc.get("abstract") or "").strip()
                    src_text = f"{title}. {abstract}".strip() if abstract else title
                    if not src_text:
                        continue
                    # Federal Register publishes daily morning ~08:45 ET (use 13:45 UTC).
                    pd_obj = date.fromisoformat(pub_date)
                    pub_utc = datetime(pd_obj.year, pd_obj.month, pd_obj.day, 13, 45, 0, tzinfo=UTC)
                    html_url = str(doc.get("html_url") or "")
                    ev_id = _sha256_text(f"{source}|{doc_num}")[:20]
                    ev_type = "BIS_EXPORT_CONTROL" if source == "FEDREG_BIS" else "OFAC_SANCTIONS"
                    if source == "FEDREG_BIS":
                        bis_count += 1
                    else:
                        ofac_count += 1

                    events.append(
                        {
                            "event_id": ev_id,
                            "event_date": pub_date,
                            "filed_at_utc": pub_utc.isoformat(),
                            "first_tradable_date": edgar_first_tradable_date(pub_utc).isoformat(),
                            "source": source,
                            "event_type": ev_type,
                            "ticker": None,
                            "cik": None,
                            "sub_industry": sector,
                            "accession_or_doc_id": doc_num,
                            "item_codes": term,
                            "n_insiders": None,
                            "dollar_value": None,
                            "title": title[:200],
                            "source_text": src_text,
                            "source_url": html_url,
                            "source_sha256": sha256_hex,
                            "locator": (
                                f"{cache_path.name}#results[{idx}].document_number={doc_num}"
                            ),
                            "polarity": 0,
                            "polarity_source": "lexicon_fallback",
                            "quote": "",
                            "quote_grounded": False,
                            "llm_attempted": False,
                            "llm_rejected": False,
                        }
                    )

    logger.info(
        "Federal Register collected: BIS=%d, OFAC=%d (unique=%d)",
        bis_count,
        ofac_count,
        len(events),
    )
    return events, {
        "bis_events": bis_count,
        "ofac_events": ofac_count,
        "total_fedreg_events": len(events),
    }


# ---------------------------------------------------------------------------
# Stage 4: Grounded Polarity (Ollama qwen3.5:9b-q4_K_M + Lexicon Fallback)
# ---------------------------------------------------------------------------

_POS_LEXICON: tuple[str, ...] = (
    "lift",
    "waiver",
    "general license",
    "remove",
    "removed",
    "delist",
    "delisted",
    "authorization",
    "relief",
    "suspend",
    "entry into a material definitive agreement",
    "expansion",
    "award",
    "contract",
    "record",
    "dividend",
    "buyback",
    "repurchase",
    "agreement",
)
_NEG_LEXICON: tuple[str, ...] = (
    "impairment",
    "material impairments",
    "termination of a material definitive agreement",
    "terminate",
    "sanction",
    "sanctions",
    "blocked",
    "blocking",
    "entity list",
    "restriction",
    "restrictions",
    "prohibition",
    "prohibit",
    "export control",
    "penalty",
    "violation",
    "revocation",
    "disruption",
    "embargo",
    "restrict",
    "denied",
    "ban",
    "shortage",
)


def _lexicon_polarity(text: str) -> tuple[int, str]:
    low = text.lower()
    pos_hit: str | None = None
    neg_hit: str | None = None
    pos_score = 0
    neg_score = 0
    for kw in _POS_LEXICON:
        idx = low.find(kw)
        if idx >= 0:
            pos_score += 1
            if pos_hit is None:
                pos_hit = text[idx : idx + len(kw)]
    for kw in _NEG_LEXICON:
        idx = low.find(kw)
        if idx >= 0:
            neg_score += 1
            if neg_hit is None:
                neg_hit = text[idx : idx + len(kw)]
    if neg_score > pos_score:
        return -1, neg_hit or ""
    if pos_score > neg_score:
        return 1, pos_hit or ""
    return 0, neg_hit or pos_hit or ""


def _unload_ollama() -> None:
    try:
        with httpx.Client(timeout=15.0) as client:
            client.post(
                OLLAMA_CHAT_URL,
                json={"model": OLLAMA_MODEL, "messages": [], "keep_alive": 0},
            )
    except httpx.HTTPError:
        pass


def apply_polarity_and_llm_grounding(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Run grounded Ollama polarity on a capped stratified sample; lexicon fallback elsewhere."""
    # First assign deterministic lexicon polarity to every non-Form-4 row.
    for ev in events:
        if ev["source"] == "SEC_FORM4":
            continue
        pol, span = _lexicon_polarity(str(ev["source_text"]))
        ev["polarity"] = pol
        ev["polarity_source"] = "lexicon_fallback"
        ev["quote"] = span
        ev["quote_grounded"] = bool(span and span in str(ev["source_text"]))

    # Select up to LLM_MAX_ITEMS BIS/OFAC & 8-K (1.01, 1.02, 2.06) stratified across time.
    fed_cands = [
        ev
        for ev in events
        if ev["source"] in ("FEDREG_BIS", "FEDREG_OFAC") and len(str(ev["source_text"])) >= 80
    ]
    k8_cands = [
        ev
        for ev in events
        if ev["source"] == "SEC_8K"
        and ev["event_type"] in ("FORM8K_1.01", "FORM8K_1.02", "FORM8K_2.06")
    ]
    fed_cands.sort(key=lambda e: (e["event_date"][:4], e["event_id"]))
    k8_cands.sort(key=lambda e: (e["event_date"][:4], e["event_id"]))

    def _spread(items: list[dict[str, Any]], k: int) -> list[dict[str, Any]]:
        if len(items) <= k or k <= 0:
            return items[:k]
        step = len(items) / float(k)
        return [items[min(len(items) - 1, int(i * step))] for i in range(k)]

    llm_targets = _spread(fed_cands, 20) + _spread(
        k8_cands, max(0, LLM_MAX_ITEMS - min(20, len(fed_cands)))
    )

    llm_attempted = 0
    llm_grounded = 0
    llm_rejected = 0
    llm_errors = 0
    llm_elapsed = 0.0
    ollama_available = False

    llm_cache: dict[str, dict[str, Any]] = {}
    if LLM_CACHE_PATH.exists():
        try:
            loaded_c = json.loads(LLM_CACHE_PATH.read_text(encoding="utf-8"))
            if isinstance(loaded_c, dict):
                llm_cache = loaded_c
        except ValueError:
            llm_cache = {}

    pending_llm: list[dict[str, Any]] = []
    for ev in llm_targets:
        eid = str(ev["event_id"])
        cached = llm_cache.get(eid)
        if isinstance(cached, dict):
            ev["llm_attempted"] = True
            llm_attempted += 1
            pol_c = cached.get("polarity")
            quote_c = cached.get("quote")
            src_text = str(ev["source_text"])[:1800]
            if (
                isinstance(pol_c, int)
                and not isinstance(pol_c, bool)
                and pol_c in (-1, 0, 1)
                and isinstance(quote_c, str)
                and len(quote_c.strip()) >= 8
                and (quote_c in src_text)
            ):
                ev["polarity"] = pol_c
                ev["polarity_source"] = "llm_grounded"
                ev["quote"] = quote_c
                ev["quote_grounded"] = True
                ev["llm_rejected"] = False
                llm_grounded += 1
            else:
                ev["llm_rejected"] = True
                llm_rejected += 1
        else:
            pending_llm.append(ev)

    try:
        with httpx.Client(timeout=5.0) as ping_client:
            r = ping_client.get("http://127.0.0.1:11434/api/tags")
            ollama_available = r.status_code == 200
    except httpx.HTTPError:
        ollama_available = False

    if ollama_available and pending_llm:
        GPU_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.monotonic()
        with GPU_LOCK_PATH.open("w", encoding="utf-8") as lock_f:
            fcntl.flock(lock_f.fileno(), fcntl.LOCK_EX)
            try:
                with httpx.Client(timeout=45.0) as client:
                    for ev in pending_llm:
                        if (time.monotonic() - t0) >= LLM_TIME_BUDGET_SEC:
                            logger.warning(
                                "LLM time budget (%.0fs) reached; stopping LLM batch.",
                                LLM_TIME_BUDGET_SEC,
                            )
                            break
                        src_text = str(ev["source_text"])[:1800]
                        prompt = (
                            "Classify the supply-chain/equity polarity of the following "
                            "regulatory or corporate filing excerpt. "
                            "Respond ONLY with a JSON object matching exactly: "
                            '{"polarity": -1 | 0 | 1, '
                            '"quote": "<exact verbatim substring copied verbatim from excerpt>"}'
                            ".\n"
                            "-1 = restrictive/adverse/sanctions/impairment/disruption; "
                            "0 = neutral/routine; "
                            "+1 = easing/waiver/expansion/material contract.\n\n"
                            f"EXCERPT:\n{src_text}"
                        )
                        payload = {
                            "model": OLLAMA_MODEL,
                            "messages": [{"role": "user", "content": prompt}],
                            "stream": False,
                            "think": False,
                            "keep_alive": 0,
                            "format": "json",
                            "options": {"num_ctx": 4096, "temperature": 0.0},
                        }
                        ev["llm_attempted"] = True
                        llm_attempted += 1
                        try:
                            resp = client.post(OLLAMA_CHAT_URL, json=payload)
                            if resp.status_code != 200:
                                llm_errors += 1
                                llm_rejected += 1
                                ev["llm_rejected"] = True
                                continue
                            content = str(
                                ((resp.json().get("message") or {}).get("content")) or ""
                            ).strip()
                            parsed = json.loads(content)
                            pol = parsed.get("polarity")
                            quote = parsed.get("quote")
                            is_valid_pol = (
                                isinstance(pol, int)
                                and not isinstance(pol, bool)
                                and pol in (-1, 0, 1)
                            )
                            is_valid_quote = (
                                isinstance(quote, str)
                                and len(quote.strip()) >= 8
                                and (quote in src_text)
                            )
                            llm_cache[str(ev["event_id"])] = {
                                "polarity": pol if is_valid_pol else None,
                                "quote": quote if isinstance(quote, str) else "",
                                "accepted": bool(is_valid_pol and is_valid_quote),
                            }
                            if is_valid_pol and is_valid_quote:
                                ev["polarity"] = pol
                                ev["polarity_source"] = "llm_grounded"
                                ev["quote"] = quote
                                ev["quote_grounded"] = True
                                ev["llm_rejected"] = False
                                llm_grounded += 1
                            else:
                                llm_rejected += 1
                                ev["llm_rejected"] = True
                        except (httpx.HTTPError, ValueError, KeyError, TypeError):
                            llm_errors += 1
                            llm_rejected += 1
                            ev["llm_rejected"] = True
            finally:
                _unload_ollama()
                fcntl.flock(lock_f.fileno(), fcntl.LOCK_UN)
        llm_elapsed = time.monotonic() - t0
        LLM_CACHE_PATH.parent.mkdir(parents=True, exist_ok=True)
        LLM_CACHE_PATH.write_text(json.dumps(llm_cache, indent=2), encoding="utf-8")

    # Hard assertion: ZERO grounding violations on llm_grounded rows.
    grounding_violations = sum(
        1
        for ev in events
        if ev["polarity_source"] == "llm_grounded"
        and (
            not ev["quote"]
            or str(ev["quote"]) not in str(ev["source_text"])
            or not ev["quote_grounded"]
        )
    )
    if grounding_violations > 0:
        raise AssertionError(
            f"LLM quote grounding violation count={grounding_violations} (must be 0)"
        )

    return {
        "ollama_available": ollama_available,
        "ollama_model": OLLAMA_MODEL,
        "llm_targets_selected": len(llm_targets),
        "llm_attempted": llm_attempted,
        "llm_grounded": llm_grounded,
        "llm_rejected": llm_rejected,
        "llm_errors": llm_errors,
        "llm_rejection_rate": round(llm_rejected / llm_attempted, 4) if llm_attempted else 0.0,
        "llm_elapsed_sec": round(llm_elapsed, 2),
        "llm_grounding_violations": grounding_violations,
    }


# ---------------------------------------------------------------------------
# Write Events Parquet & Audit
# ---------------------------------------------------------------------------


def _advance_to_trading_day(
    candidate_iso: str,
    event_date_iso: str,
    trading_dates: list[str],
) -> str:
    """Advance ``candidate_iso`` to the first actual market session strictly > ``event_date_iso``.

    Handles US federal/market holidays (e.g. Thanksgiving, Veterans Day, Christmas,
    Labor Day, July 4, National Days of Mourning) where SEC ``filingDate`` rolls past
    the holiday while ``edgar_first_tradable_date`` only skips weekends.
    """
    target = max(candidate_iso, event_date_iso)
    need_strict = candidate_iso <= event_date_iso
    lo, hi = 0, len(trading_dates) - 1
    ans: str | None = None
    while lo <= hi:
        mid = (lo + hi) // 2
        d = trading_dates[mid]
        if (d > event_date_iso) and ((d > target) if need_strict else (d >= candidate_iso)):
            ans = d
            hi = mid - 1
        else:
            lo = mid + 1
    if ans is not None:
        return ans
    # Fallback strictly past the final trading bar (tail events on 2026-12-29).
    cur = max(
        date.fromisoformat(candidate_iso), date.fromisoformat(event_date_iso) + timedelta(days=1)
    )
    while cur.weekday() >= 5:
        cur += timedelta(days=1)
    return cur.isoformat()


def write_events_parquet(
    events: list[dict[str, Any]],
    trading_dates: list[str],
) -> dict[str, Any]:
    """Align holidays, sort deterministically, verify bitemporal invariants, and write Parquet."""
    holiday_adjusted = 0
    for e in events:
        old_ftd = str(e["first_tradable_date"])
        new_ftd = _advance_to_trading_day(old_ftd, str(e["event_date"]), trading_dates)
        if new_ftd != old_ftd:
            e["first_tradable_date"] = new_ftd
            holiday_adjusted += 1

    events.sort(key=lambda e: (str(e["first_tradable_date"]), str(e["source"]), str(e["event_id"])))

    # Verify first_tradable_date > event_date (strict next-session discipline) for all rows.
    tradable_violations = sum(
        1 for e in events if str(e["first_tradable_date"]) <= str(e["event_date"])
    )
    if tradable_violations > 0:
        raise AssertionError(
            f"Bitemporal violation: {tradable_violations} events have "
            "first_tradable_date <= event_date"
        )

    schema = pa.schema(
        [
            ("event_id", pa.string()),
            ("event_date", pa.string()),
            ("filed_at_utc", pa.string()),
            ("first_tradable_date", pa.string()),
            ("source", pa.string()),
            ("event_type", pa.string()),
            ("ticker", pa.string()),
            ("cik", pa.string()),
            ("sub_industry", pa.string()),
            ("accession_or_doc_id", pa.string()),
            ("item_codes", pa.string()),
            ("n_insiders", pa.int32()),
            ("dollar_value", pa.float64()),
            ("title", pa.string()),
            ("source_text", pa.string()),
            ("source_url", pa.string()),
            ("source_sha256", pa.string()),
            ("locator", pa.string()),
            ("polarity", pa.int8()),
            ("polarity_source", pa.string()),
            ("quote", pa.string()),
            ("quote_grounded", pa.bool_()),
            ("llm_attempted", pa.bool_()),
            ("llm_rejected", pa.bool_()),
        ]
    )
    table = pa.Table.from_pylist(events, schema=schema)
    pq.write_table(table, OUT_EDGAR_PARQUET, compression="zstd")

    source_counts: dict[str, int] = {}
    polarity_source_counts: dict[str, int] = {}
    split_counts: dict[str, dict[str, int]] = {}
    for e in events:
        src = str(e["source"])
        source_counts[src] = source_counts.get(src, 0) + 1
        ps = str(e["polarity_source"])
        polarity_source_counts[ps] = polarity_source_counts.get(ps, 0) + 1
        d = str(e["event_date"])
        sp = (
            "DEV_2010_2022"
            if d <= "2022-12-31"
            else ("VAL_2023_2024" if d <= "2024-12-31" else "SEALED_2025_2026")
        )
        split_counts.setdefault(src, {}).setdefault(sp, 0)
        split_counts[src][sp] += 1

    return {
        "parquet_path": str(OUT_EDGAR_PARQUET),
        "n_events": table.num_rows,
        "source_counts": dict(sorted(source_counts.items())),
        "polarity_source_counts": dict(sorted(polarity_source_counts.items())),
        "split_counts": {k: dict(sorted(v.items())) for k, v in sorted(split_counts.items())},
        "first_tradable_date_violations": tradable_violations,
        "first_tradable_holiday_adjusted": holiday_adjusted,
        "date_min": min((str(e["event_date"]) for e in events), default=None),
        "date_max": max((str(e["event_date"]) for e in events), default=None),
    }


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    t_start = time.monotonic()

    series_map, skipped_fetch = fetch_yahoo_supplychain()
    equities_audit = build_equities_panel(series_map, skipped_fetch)

    live_tickers = sorted(s.ticker for s in EQUITY_UNIVERSE if s.ticker in series_map)
    sec_events, sec_stats = collect_sec_edgar_events(live_tickers, series_map["SPY"])
    fedreg_events, fedreg_stats = collect_federal_register_events()

    all_events = [*sec_events, *fedreg_events]
    llm_stats = apply_polarity_and_llm_grounding(all_events)
    events_audit = write_events_parquet(all_events, series_map["SPY"].dates)

    summary: dict[str, Any] = {
        "built_at_utc": datetime.now(tz=UTC).isoformat(),
        "elapsed_sec": round(time.monotonic() - t_start, 2),
        "equities": equities_audit,
        "sec_edgar": sec_stats,
        "federal_register": fedreg_stats,
        "llm_grounding": llm_stats,
        "events": events_audit,
    }
    OUT_SUMMARY_JSON.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    logger.info(
        "Summary written to %s (total elapsed %.1fs)", OUT_SUMMARY_JSON, summary["elapsed_sec"]
    )


if __name__ == "__main__":
    main()
