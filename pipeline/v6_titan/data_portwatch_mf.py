"""Neton v6 TITAN — Unified multi-frequency PortWatch dataset builder.

Unifies IMF PortWatch chokepoints (28 corridors) and strategic ports (19 hubs,
fixing v5's skipped ``portcalls`` column) into a strictly causal, bitemporal
daily panel ``data/v6_titan/portwatch_unified_mf.parquet``.

Strict zero-lookahead guarantees:
1. Exact Tuesday 14:00 UTC ``T_k`` publication metadata via
   ``pipeline.v6_titan.contracts`` (``pub_age_days_at_t`` in ``[2, 8]``,
   ``first_tradable_date > obs_date`` on every row).
2. Open-Meteo ``t-1`` weather preserved directly for chokepoints
   (``weather_obs_date == obs_date - 1d``) and corridor-matched via
   ``portwatch_spillover_edges.json`` for ports (global daily median fallback
   when an entity has no edge, e.g. Gibraltar ``port332``).
3. High-frequency daily shipping equity proxies (``BDRY``, ``FRO``, ``STNG``,
   ``ZIM``, ``SBLK``, ``GOGL``) fetched from Yahoo Finance v8 chart API,
   cached locally, and aligned strictly with ``proxy_bar_date < obs_date``.
4. Maritime disruption/conflict burst proxies from
   ``physical_shocks_2019_2026.parquet`` (``primary_onset_exact_utc`` and
   ``asam_maritime_attack``) gated by BOTH ``event_date < obs_date`` AND
   ``published_t_k_date < obs_date``.
5. Optional GDELT ``material_conflict_ratio`` lag-1 from
   ``hazard_panel_v4_2.parquet`` strictly where ``h_date == obs_date - 1d``.
"""

from __future__ import annotations

import argparse
import bisect
import hashlib
import json
import logging
import math
import time
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq

from pipeline.v6_titan.contracts import (
    V6_DATA_DIR,
    portwatch_first_tradable_date,
    portwatch_last_published_obs_date,
    portwatch_publication_t_k_utc,
)

logger = logging.getLogger(__name__)

CHOKEPOINTS_PATH = Path("data/v5_ultra/portwatch_chokepoints_2019_2026.parquet")
PORTS_PATH = Path("data/v5_ultra/portwatch_ports_2019_2026.parquet")
SPILLOVER_EDGES_PATH = Path("data/v5_ultra/portwatch_spillover_edges.json")
PHYSICAL_SHOCKS_PATH = Path("data/v5_ultra/physical_shocks_2019_2026.parquet")
HAZARD_PANEL_PATH = Path("data/corpus_2020_2026/hazard_panel_v4_2.parquet")

PROXY_CACHE_DIR = V6_DATA_DIR / "cache" / "portwatch_proxies"
PROXY_CACHE_PATH = PROXY_CACHE_DIR / "shipping_proxies_yahoo.json"
OUT_PARQUET_PATH = V6_DATA_DIR / "portwatch_unified_mf.parquet"
OUT_SUMMARY_PATH = V6_DATA_DIR / "portwatch_mf_summary.json"

PROXY_START_DATE = date(2018, 11, 1)
PROXY_END_DATE = date(2026, 12, 29)
SHIPPING_TICKERS: tuple[str, ...] = ("BDRY", "FRO", "STNG", "ZIM", "SBLK", "GOGL")
HEADERS: dict[str, str] = {"User-Agent": "NetonGeoIntel/6.0 (research; contact=local)"}

SHOCK_SOURCES: frozenset[str] = frozenset({"primary_onset_exact_utc", "asam_maritime_attack"})
SEVERITY_WEIGHTS: dict[str, float] = {
    "CRITICAL": 3.0,
    "RED": 3.0,
    "HIGH": 2.0,
    "ORANGE": 2.0,
    "MEDIUM": 1.0,
    "YELLOW": 1.0,
    "LOW": 0.5,
}

# Deterministic maritime theater mapping for local disruption/GDELT matching.
ENTITY_THEATER_MAP: dict[str, str] = {
    # Middle East / Hormuz
    "chokepoint6": "middle_east_hormuz",
    "port1091": "middle_east_hormuz",  # Ras Tanura
    "port362": "middle_east_hormuz",  # Fujairah
    "port744": "middle_east_hormuz",  # Jebel Ali
    # Red Sea / Suez
    "chokepoint1": "red_sea_suez",
    "chokepoint4": "red_sea_suez",
    "port192": "red_sea_suez",  # Port Said
    # Black Sea / Eastern Med gateway
    "chokepoint3": "eastern_europe_black_sea",  # Bosporus Strait
    "chokepoint28": "eastern_europe_black_sea",  # Kerch Strait
    # Baltic
    "chokepoint10": "baltic",  # Oresund Strait
    # Taiwan Strait / East Asia
    "chokepoint11": "taiwan_strait_east_asia",
    "chokepoint12": "taiwan_strait_east_asia",
    "chokepoint13": "taiwan_strait_east_asia",
    "chokepoint14": "taiwan_strait_east_asia",
    "chokepoint17": "taiwan_strait_east_asia",
    "chokepoint27": "taiwan_strait_east_asia",
    "port1065": "taiwan_strait_east_asia",  # Busan
    "port1188": "taiwan_strait_east_asia",  # Shanghai
    "port1417": "taiwan_strait_east_asia",  # Yokohama
    "port474": "taiwan_strait_east_asia",  # Hong Kong
    "port541": "taiwan_strait_east_asia",  # Kaohsiung
    "port824": "taiwan_strait_east_asia",  # Ningbo
    # Malacca / SE Asia
    "chokepoint5": "malacca_se_asia",
    "chokepoint15": "malacca_se_asia",
    "chokepoint16": "malacca_se_asia",
    "chokepoint19": "malacca_se_asia",
    "chokepoint20": "malacca_se_asia",
    "chokepoint25": "malacca_se_asia",
    "port1201": "malacca_se_asia",  # Singapore
    "port1269": "malacca_se_asia",  # Tanjung Pelepas
    # LatAm / Caribbean
    "chokepoint2": "latam_caribbean",  # Panama Canal
    "chokepoint21": "latam_caribbean",  # Magellan Strait
    "chokepoint22": "latam_caribbean",  # Yucatan Channel
    "chokepoint23": "latam_caribbean",  # Windward Passage
    "chokepoint24": "latam_caribbean",  # Mona Passage
    "port1160": "latam_caribbean",  # Santos
}

UNIFIED_SCHEMA = pa.schema(
    [
        ("obs_date", pa.date32()),
        ("entity_kind", pa.string()),
        ("entity_id", pa.string()),
        ("entity_name", pa.string()),
        ("country", pa.string()),
        ("iso3", pa.string()),
        ("entity_theater", pa.string()),
        ("volume_count", pa.float64()),
        ("tanker_count", pa.float64()),
        ("container_count", pa.float64()),
        ("dry_bulk_count", pa.float64()),
        ("general_cargo_count", pa.float64()),
        ("roro_count", pa.float64()),
        ("cargo_count", pa.float64()),
        ("capacity_total", pa.float64()),
        ("log1p_volume", pa.float64()),
        ("published_t_k", pa.timestamp("us", tz="UTC")),
        ("first_tradable_date", pa.date32()),
        ("last_pub_obs_date_at_t", pa.date32()),
        ("pub_age_days_at_t", pa.int32()),
        ("weather_obs_date", pa.date32()),
        ("weather_source_entity_id", pa.string()),
        ("wind_speed_10m_max", pa.float64()),
        ("wind_gusts_10m_max", pa.float64()),
        ("surface_pressure_min", pa.float64()),
        ("wave_height_max", pa.float64()),
        ("proxy_bar_date", pa.date32()),
        ("proxy_bdry_ret1d", pa.float64()),
        ("proxy_bdry_ret5d", pa.float64()),
        ("proxy_bdry_vol_shock", pa.float64()),
        ("proxy_tanker_ret1d", pa.float64()),
        ("proxy_tanker_ret5d", pa.float64()),
        ("proxy_container_ret1d", pa.float64()),
        ("proxy_bulk_ret1d", pa.float64()),
        ("proxy_shipping_composite_ret1d", pa.float64()),
        ("shock_global_cnt_7d", pa.float64()),
        ("shock_local_cnt_7d", pa.float64()),
        ("shock_global_sev_7d", pa.float64()),
        ("gdelt_conflict_lag1", pa.float64()),
        ("source_sha256", pa.string()),
    ]
)


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _opt_float(val: Any) -> float | None:
    if val is None:
        return None
    try:
        f = float(val)
    except (TypeError, ValueError):
        return None
    return f if math.isfinite(f) else None


def _opt_mean(values: list[float | None]) -> float | None:
    valid = [v for v in values if v is not None and math.isfinite(v)]
    if not valid:
        return None
    return float(sum(valid) / len(valid))


def _parse_iso_date_utc(raw: str) -> date:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC).date()


def fetch_or_load_shipping_proxies(
    *,
    cache_path: Path = PROXY_CACHE_PATH,
    force: bool = False,
) -> dict[str, dict[str, Any]]:
    """Fetch and cache daily OHLCV for shipping proxy equities via Yahoo v8 chart API."""
    if cache_path.exists() and not force:
        loaded: Any = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(loaded, dict) and all(sym in loaded for sym in SHIPPING_TICKERS):
            logger.info("Loaded cached shipping proxies from %s", cache_path)
            return loaded

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    p1 = int(datetime.combine(PROXY_START_DATE, datetime.min.time(), tzinfo=UTC).timestamp())
    p2 = int(
        datetime.combine(
            PROXY_END_DATE + timedelta(days=1), datetime.min.time(), tzinfo=UTC
        ).timestamp()
    )
    start_iso = PROXY_START_DATE.isoformat()
    end_iso = PROXY_END_DATE.isoformat()
    payload: dict[str, dict[str, Any]] = {}

    with httpx.Client(headers=HEADERS, timeout=25.0, follow_redirects=True) as client:
        for sym in SHIPPING_TICKERS:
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
            timestamps: list[int | None] = res0.get("timestamp") or []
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
                if dt_iso < start_iso or dt_iso > end_iso:
                    continue
                c_val = _opt_float(closes[idx] if idx < len(closes) else None)
                adj_raw = adj_list[idx] if idx < len(adj_list) else None
                adj_val = _opt_float(adj_raw) if adj_raw is not None else c_val
                if c_val is None or adj_val is None or adj_val <= 0.0:
                    continue
                by_date[dt_iso] = {
                    "open": _opt_float(opens[idx] if idx < len(opens) else None),
                    "high": _opt_float(highs[idx] if idx < len(highs) else None),
                    "low": _opt_float(lows[idx] if idx < len(lows) else None),
                    "close": c_val,
                    "adj_close": adj_val,
                    "volume": _opt_float(volumes[idx] if idx < len(volumes) else None),
                }

            sorted_dates = sorted(by_date)
            if not sorted_dates:
                raise RuntimeError(f"Zero valid bars parsed for {sym}")
            payload[sym] = {
                "symbol": sym,
                "first_date": sorted_dates[0],
                "last_date": sorted_dates[-1],
                "n_bars": len(sorted_dates),
                "bars": by_date,
            }
            logger.info(
                "Fetched %s: %d bars (%s..%s)",
                sym,
                len(sorted_dates),
                sorted_dates[0],
                sorted_dates[-1],
            )
            time.sleep(0.25)

    cache_path.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
    return payload


def _build_ticker_features(
    raw_series: dict[str, Any],
) -> tuple[list[date], dict[date, tuple[float | None, float | None, float | None]]]:
    """Compute (ret1d, ret5d, vol_shock_20d) per trading date for a single ticker."""
    bars: dict[str, dict[str, float | None]] = raw_series["bars"]
    iso_dates = sorted(bars)
    dt_dates = [date.fromisoformat(d) for d in iso_dates]
    adj = [bars[d]["adj_close"] for d in iso_dates]
    vol = [bars[d]["volume"] for d in iso_dates]

    out: dict[date, tuple[float | None, float | None, float | None]] = {}
    for i, d_obj in enumerate(dt_dates):
        cur_p = adj[i]
        ret1d: float | None = None
        if i >= 1 and cur_p is not None and adj[i - 1] is not None and adj[i - 1] > 0.0:  # type: ignore[operator]
            prev_p = adj[i - 1]
            assert prev_p is not None
            ret1d = cur_p / prev_p - 1.0

        ret5d: float | None = None
        if i >= 5 and cur_p is not None and adj[i - 5] is not None and adj[i - 5] > 0.0:  # type: ignore[operator]
            p5 = adj[i - 5]
            assert p5 is not None
            ret5d = cur_p / p5 - 1.0

        vol_shock: float | None = None
        cur_v = vol[i]
        if cur_v is not None and i >= 5:
            win = [
                v
                for v in vol[max(0, i - 20) : i]
                if v is not None and math.isfinite(v) and v >= 0.0
            ]
            if len(win) >= 5:
                mean_v = sum(win) / len(win)
                if mean_v > 0.0:
                    vol_shock = cur_v / mean_v

        out[d_obj] = (ret1d, ret5d, vol_shock)
    return dt_dates, out


def _build_shipping_proxy_lookup(
    raw_proxies: dict[str, dict[str, Any]],
    obs_dates: list[date],
) -> dict[date, dict[str, Any]]:
    """Build strictly causal ``proxy_bar_date < obs_date`` shipping feature lookup."""
    per_ticker: dict[
        str, tuple[list[date], dict[date, tuple[float | None, float | None, float | None]]]
    ] = {sym: _build_ticker_features(raw_proxies[sym]) for sym in SHIPPING_TICKERS}
    all_bar_dates = sorted({d for dates, _ in per_ticker.values() for d in dates})

    lookup: dict[date, dict[str, Any]] = {}
    for obs_d in obs_dates:
        # Strictly < obs_date via bisect_left - 1
        idx = bisect.bisect_left(all_bar_dates, obs_d) - 1
        if idx < 0:
            lookup[obs_d] = {
                "proxy_bar_date": None,
                "proxy_bdry_ret1d": None,
                "proxy_bdry_ret5d": None,
                "proxy_bdry_vol_shock": None,
                "proxy_tanker_ret1d": None,
                "proxy_tanker_ret5d": None,
                "proxy_container_ret1d": None,
                "proxy_bulk_ret1d": None,
                "proxy_shipping_composite_ret1d": None,
            }
            continue
        bar_d = all_bar_dates[idx]
        assert bar_d < obs_d

        def _get_latest(sym: str, cutoff: date) -> tuple[float | None, float | None, float | None]:
            dates_s, feats_s = per_ticker[sym]
            j = bisect.bisect_left(dates_s, cutoff) - 1
            if j < 0:
                return (None, None, None)
            # Reject stale quotes > 10 calendar days old (e.g. pre-IPO / halted).
            if (cutoff - dates_s[j]).days > 10:
                return (None, None, None)
            return feats_s[dates_s[j]]

        bdry_r1, bdry_r5, bdry_vs = _get_latest("BDRY", obs_d)
        fro_r1, fro_r5, _ = _get_latest("FRO", obs_d)
        stng_r1, stng_r5, _ = _get_latest("STNG", obs_d)
        zim_r1, _, _ = _get_latest("ZIM", obs_d)
        sblk_r1, _, _ = _get_latest("SBLK", obs_d)
        gogl_r1, _, _ = _get_latest("GOGL", obs_d)

        lookup[obs_d] = {
            "proxy_bar_date": bar_d,
            "proxy_bdry_ret1d": bdry_r1,
            "proxy_bdry_ret5d": bdry_r5,
            "proxy_bdry_vol_shock": bdry_vs,
            "proxy_tanker_ret1d": _opt_mean([fro_r1, stng_r1]),
            "proxy_tanker_ret5d": _opt_mean([fro_r5, stng_r5]),
            "proxy_container_ret1d": zim_r1,
            "proxy_bulk_ret1d": _opt_mean([sblk_r1, gogl_r1]),
            "proxy_shipping_composite_ret1d": _opt_mean(
                [bdry_r1, fro_r1, stng_r1, zim_r1, sblk_r1, gogl_r1]
            ),
        }
    return lookup


def _build_port_weather_mapping(
    port_ids: set[str],
    chokepoint_ids: set[str],
    edges_path: Path = SPILLOVER_EDGES_PATH,
) -> dict[str, str | None]:
    """Map each port to its nearest corridor-matched chokepoint via spillover edges."""
    raw = json.loads(edges_path.read_text(encoding="utf-8"))
    edges: list[dict[str, Any]] = raw.get("edges", [])

    candidates: dict[str, list[tuple[int, float, str]]] = defaultdict(list)
    for e in edges:
        src_id = e.get("source_portid")
        dst_id = e.get("target_portid")
        lag = float(e.get("lag_days_mid") or 999.0)
        if dst_id in port_ids and src_id in chokepoint_ids:
            # Priority 0 = inbound edge from chokepoint to port.
            candidates[str(dst_id)].append((0, lag, str(src_id)))
        elif src_id in port_ids and dst_id in chokepoint_ids:
            # Priority 1 = outbound edge from port to chokepoint.
            candidates[str(src_id)].append((1, lag, str(dst_id)))

    mapping: dict[str, str | None] = {}
    for pid in sorted(port_ids):
        if candidates[pid]:
            candidates[pid].sort()
            mapping[pid] = candidates[pid][0][2]
        else:
            mapping[pid] = None
    return mapping


def _build_shock_lookup(
    obs_dates: list[date],
    shocks_path: Path = PHYSICAL_SHOCKS_PATH,
) -> tuple[
    dict[date, tuple[float, float]],
    dict[tuple[date, str], float],
    dict[str, int],
]:
    """Aggregate trailing 7d maritime shocks strictly with event_date < t AND pub_date < t."""
    tbl = pq.read_table(
        shocks_path,
        columns=["source", "event_time_utc", "published_t_k_utc", "theater_or_node", "severity"],
    )
    events: list[tuple[date, date, str, float, str]] = []
    source_counts: dict[str, int] = defaultdict(int)

    for row in tbl.to_pylist():
        src = str(row["source"] or "")
        if src not in SHOCK_SOURCES:
            continue
        ev_d = _parse_iso_date_utc(str(row["event_time_utc"]))
        pub_d = _parse_iso_date_utc(str(row["published_t_k_utc"]))
        theater = str(row["theater_or_node"] or "")
        sev = SEVERITY_WEIGHTS.get(str(row["severity"] or "").upper(), 1.0)
        events.append((ev_d, pub_d, theater, sev, src))
        source_counts[src] += 1

    global_lookup: dict[date, tuple[float, float]] = {}
    local_lookup: dict[tuple[date, str], float] = {}

    for obs_d in obs_dates:
        win_start = obs_d - timedelta(days=7)
        g_cnt = 0.0
        g_sev = 0.0
        t_cnt: dict[str, float] = defaultdict(float)
        for ev_d, pub_d, theater, sev, _src in events:
            if win_start <= ev_d < obs_d and pub_d < obs_d:
                g_cnt += 1.0
                g_sev += sev
                if theater:
                    t_cnt[theater] += 1.0
        global_lookup[obs_d] = (g_cnt, g_sev)
        for theater, cnt in t_cnt.items():
            local_lookup[(obs_d, theater)] = cnt

    return global_lookup, local_lookup, dict(sorted(source_counts.items()))


def _build_gdelt_lookup(
    hazard_path: Path = HAZARD_PANEL_PATH,
) -> tuple[dict[tuple[date, str], float], dict[date, float], bool]:
    """Load strictly lag-1 (h_date == obs_date - 1d) GDELT material_conflict_ratio."""
    if not hazard_path.exists():
        return {}, {}, False

    tbl = pq.read_table(
        hazard_path,
        columns=["theater", "date", "material_conflict_ratio", "gdelt_missing_flag"],
    )
    by_theater: dict[tuple[date, str], float] = {}
    by_date_vals: dict[date, list[float]] = defaultdict(list)

    for row in tbl.to_pylist():
        miss = row.get("gdelt_missing_flag")
        val = _opt_float(row.get("material_conflict_ratio"))
        if val is None or (miss is not None and float(miss) >= 0.5):
            continue
        h_d = date.fromisoformat(str(row["date"])[:10])
        theater = str(row["theater"] or "")
        if theater:
            by_theater[(h_d, theater)] = val
        by_date_vals[h_d].append(val)

    by_date_mean: dict[date, float] = {
        d: float(sum(vs) / len(vs)) for d, vs in by_date_vals.items() if vs
    }
    return by_theater, by_date_mean, True


def _non_null_rate(col: pa.Array[Any] | pa.ChunkedArray[Any]) -> float:
    n = len(col)
    if n == 0:
        return 0.0
    return float((n - col.null_count) / n)


def build_unified_portwatch(*, force_fetch_proxies: bool = False) -> dict[str, Any]:
    """Build ``portwatch_unified_mf.parquet`` and ``portwatch_mf_summary.json``."""
    V6_DATA_DIR.mkdir(parents=True, exist_ok=True)

    cp_tbl = pq.read_table(CHOKEPOINTS_PATH)
    pt_tbl = pq.read_table(PORTS_PATH)
    cp_rows = cp_tbl.to_pylist()
    pt_rows = pt_tbl.to_pylist()

    chokepoint_ids = {str(r["portid"]) for r in cp_rows}
    port_ids = {str(r["portid"]) for r in pt_rows}
    all_obs_dates = sorted({r["obs_date"] for r in cp_rows} | {r["obs_date"] for r in pt_rows})

    # Index chokepoint t-1 weather by (portid, obs_date) and daily global median.
    cp_weather: dict[
        tuple[str, date], tuple[date, float | None, float | None, float | None, float | None]
    ] = {}
    daily_wind: dict[date, list[float]] = defaultdict(list)
    daily_gust: dict[date, list[float]] = defaultdict(list)
    daily_pres: dict[date, list[float]] = defaultdict(list)
    daily_wave: dict[date, list[float]] = defaultdict(list)

    for r in cp_rows:
        obs_d: date = r["obs_date"]
        w_d: date = r["weather_obs_date"]
        if w_d != obs_d - timedelta(days=1):
            raise AssertionError(
                f"Chokepoint weather lag violation for {r['portid']} on {obs_d}: "
                f"weather_obs_date={w_d}"
            )
        ws = _opt_float(r["wind_speed_10m_max"])
        wg = _opt_float(r["wind_gusts_10m_max"])
        sp = _opt_float(r["surface_pressure_min"])
        wh = _opt_float(r["wave_height_max"])
        cp_weather[(str(r["portid"]), obs_d)] = (w_d, ws, wg, sp, wh)
        if ws is not None:
            daily_wind[obs_d].append(ws)
        if wg is not None:
            daily_gust[obs_d].append(wg)
        if sp is not None:
            daily_pres[obs_d].append(sp)
        if wh is not None:
            daily_wave[obs_d].append(wh)

    def _median_or_none(vals: list[float]) -> float | None:
        return float(np.median(vals)) if vals else None

    global_med_weather: dict[
        date, tuple[date, float | None, float | None, float | None, float | None]
    ] = {
        d: (
            d - timedelta(days=1),
            _median_or_none(daily_wind[d]),
            _median_or_none(daily_gust[d]),
            _median_or_none(daily_pres[d]),
            _median_or_none(daily_wave[d]),
        )
        for d in all_obs_dates
    }

    port_weather_map = _build_port_weather_mapping(port_ids, chokepoint_ids)

    # Precompute exact Tuesday T_k metadata per obs_date.
    tk_meta: dict[date, tuple[datetime, date, date, int]] = {}
    for d in all_obs_dates:
        pub_tk = portwatch_publication_t_k_utc(d)
        first_trad = portwatch_first_tradable_date(d)
        last_pub = portwatch_last_published_obs_date(d)
        pub_age = (d - last_pub).days
        if not (2 <= pub_age <= 8):
            raise AssertionError(f"pub_age_days_at_t out of [2,8] for {d}: {pub_age}")
        if first_trad <= d:
            raise AssertionError(f"first_tradable_date <= obs_date for {d}: {first_trad}")
        tk_meta[d] = (pub_tk, first_trad, last_pub, pub_age)

    # Fetch/load daily shipping proxies and build strictly causal lookup.
    raw_proxies = fetch_or_load_shipping_proxies(force=force_fetch_proxies)
    proxy_lookup = _build_shipping_proxy_lookup(raw_proxies, all_obs_dates)

    # Build strictly causal maritime shock and optional GDELT conflict lookups.
    shock_global, shock_local, shock_src_counts = _build_shock_lookup(all_obs_dates)
    gdelt_by_theater, gdelt_by_date_mean, gdelt_loaded = _build_gdelt_lookup()

    unified_rows: list[dict[str, Any]] = []

    def _common_tail(
        obs_d: date,
        entity_theater: str | None,
        source_sha256: str | None,
    ) -> dict[str, Any]:
        prx = proxy_lookup[obs_d]
        if prx["proxy_bar_date"] is not None and prx["proxy_bar_date"] >= obs_d:
            raise AssertionError(
                f"Shipping proxy leakage on {obs_d}: proxy_bar_date={prx['proxy_bar_date']}"
            )
        g_cnt, g_sev = shock_global[obs_d]
        l_cnt = shock_local.get((obs_d, entity_theater), 0.0) if entity_theater else 0.0

        gdelt_val: float | None = None
        if gdelt_loaded:
            h_d = obs_d - timedelta(days=1)
            if entity_theater and (h_d, entity_theater) in gdelt_by_theater:
                gdelt_val = gdelt_by_theater[(h_d, entity_theater)]
            elif h_d in gdelt_by_date_mean:
                gdelt_val = gdelt_by_date_mean[h_d]

        return {
            **prx,
            "shock_global_cnt_7d": g_cnt,
            "shock_local_cnt_7d": l_cnt,
            "shock_global_sev_7d": g_sev,
            "gdelt_conflict_lag1": gdelt_val,
            "source_sha256": source_sha256,
        }

    # 1. Chokepoints
    for r in cp_rows:
        obs_d = r["obs_date"]
        eid = str(r["portid"])
        vol = _opt_float(r["n_total"])
        log1p_vol = math.log1p(max(0.0, vol)) if vol is not None else None
        pub_tk, first_trad, last_pub, pub_age = tk_meta[obs_d]
        w_d, ws, wg, sp, wh = cp_weather[(eid, obs_d)]
        theater = ENTITY_THEATER_MAP.get(eid)

        unified_rows.append(
            {
                "obs_date": obs_d,
                "entity_kind": "chokepoint",
                "entity_id": eid,
                "entity_name": str(r["portname"]),
                "country": r["country"],
                "iso3": r["iso3"],
                "entity_theater": theater,
                "volume_count": vol,
                "tanker_count": _opt_float(r["n_tanker"]),
                "container_count": _opt_float(r["n_container"]),
                "dry_bulk_count": _opt_float(r["n_dry_bulk"]),
                "general_cargo_count": _opt_float(r["n_general_cargo"]),
                "roro_count": _opt_float(r["n_roro"]),
                "cargo_count": _opt_float(r["n_cargo"]),
                "capacity_total": _opt_float(r["capacity"]),
                "log1p_volume": log1p_vol,
                "published_t_k": pub_tk,
                "first_tradable_date": first_trad,
                "last_pub_obs_date_at_t": last_pub,
                "pub_age_days_at_t": pub_age,
                "weather_obs_date": w_d,
                "weather_source_entity_id": eid,
                "wind_speed_10m_max": ws,
                "wind_gusts_10m_max": wg,
                "surface_pressure_min": sp,
                "wave_height_max": wh,
                **_common_tail(obs_d, theater, r["source_sha256"]),
            }
        )

    # 2. Ports (using portcalls — NEVER null-skipped!)
    weather_fallback_ports: list[str] = []
    for r in pt_rows:
        obs_d = r["obs_date"]
        eid = str(r["portid"])
        vol = _opt_float(r["portcalls"])
        log1p_vol = math.log1p(max(0.0, vol)) if vol is not None else None
        imp_tot = _opt_float(r["import_total"])
        exp_tot = _opt_float(r["export_total"])
        if imp_tot is not None or exp_tot is not None:
            cap_tot: float | None = (imp_tot or 0.0) + (exp_tot or 0.0)
        else:
            cap_tot = None

        pub_tk, first_trad, last_pub, pub_age = tk_meta[obs_d]
        matched_cp = port_weather_map.get(eid)
        if matched_cp is not None and (matched_cp, obs_d) in cp_weather:
            w_d, ws, wg, sp, wh = cp_weather[(matched_cp, obs_d)]
            w_src = matched_cp
        else:
            w_d, ws, wg, sp, wh = global_med_weather[obs_d]
            w_src = "global_median"
            if eid not in weather_fallback_ports:
                weather_fallback_ports.append(eid)

        theater = ENTITY_THEATER_MAP.get(eid)

        unified_rows.append(
            {
                "obs_date": obs_d,
                "entity_kind": "port",
                "entity_id": eid,
                "entity_name": str(r["portname"]),
                "country": r["country"],
                "iso3": r["iso3"],
                "entity_theater": theater,
                "volume_count": vol,
                "tanker_count": _opt_float(r["portcalls_tanker"]),
                "container_count": _opt_float(r["portcalls_container"]),
                "dry_bulk_count": _opt_float(r["portcalls_dry_bulk"]),
                "general_cargo_count": _opt_float(r["portcalls_general_cargo"]),
                "roro_count": _opt_float(r["portcalls_roro"]),
                "cargo_count": _opt_float(r["portcalls_cargo"]),
                "capacity_total": cap_tot,
                "log1p_volume": log1p_vol,
                "published_t_k": pub_tk,
                "first_tradable_date": first_trad,
                "last_pub_obs_date_at_t": last_pub,
                "pub_age_days_at_t": pub_age,
                "weather_obs_date": w_d,
                "weather_source_entity_id": w_src,
                "wind_speed_10m_max": ws,
                "wind_gusts_10m_max": wg,
                "surface_pressure_min": sp,
                "wave_height_max": wh,
                **_common_tail(obs_d, theater, r["source_sha256"]),
            }
        )

    unified_rows.sort(key=lambda x: (x["entity_kind"], x["entity_id"], x["obs_date"]))
    table = pa.Table.from_pylist(unified_rows, schema=UNIFIED_SCHEMA)

    # Hard verification assertions
    cp_sub = table.filter(pc.equal(table["entity_kind"], "chokepoint"))
    pt_sub = table.filter(pc.equal(table["entity_kind"], "port"))

    n_cp_entities = int(pc.count_distinct(cp_sub["entity_id"]).as_py())
    n_pt_entities = int(pc.count_distinct(pt_sub["entity_id"]).as_py())
    n_total_entities = n_cp_entities + n_pt_entities
    if n_cp_entities != 28 or n_pt_entities != 19 or n_total_entities != 47:
        raise AssertionError(
            f"Entity count mismatch: chokepoints={n_cp_entities}, ports={n_pt_entities}"
        )

    cp_vol_nn = _non_null_rate(cp_sub["volume_count"])
    pt_vol_nn = _non_null_rate(pt_sub["volume_count"])
    if cp_vol_nn <= 0.99 or pt_vol_nn <= 0.99:
        raise AssertionError(
            f"volume_count non-null rate <= 0.99: "
            f"chokepoints={cp_vol_nn:.4f}, ports={pt_vol_nn:.4f}"
        )

    min_age = int(pc.min(table["pub_age_days_at_t"]).as_py())
    max_age = int(pc.max(table["pub_age_days_at_t"]).as_py())
    if min_age < 2 or max_age > 8:
        raise AssertionError(f"pub_age_days_at_t out of [2,8]: min={min_age}, max={max_age}")

    # Verify first_tradable_date > obs_date and weather_obs_date < obs_date on every row.
    first_gt_obs = pc.all(pc.greater(table["first_tradable_date"], table["obs_date"])).as_py()
    if not first_gt_obs:
        raise AssertionError("Found row where first_tradable_date <= obs_date")
    weather_lt_obs = pc.all(pc.less(table["weather_obs_date"], table["obs_date"])).as_py()
    if not weather_lt_obs:
        raise AssertionError("Found row where weather_obs_date >= obs_date")

    # Verify proxy_bar_date < obs_date whenever present
    prx_non_null = table.filter(pc.is_valid(table["proxy_bar_date"]))
    if prx_non_null.num_rows > 0:
        prx_lt_obs = pc.all(
            pc.less(prx_non_null["proxy_bar_date"], prx_non_null["obs_date"])
        ).as_py()
        if not prx_lt_obs:
            raise AssertionError("Found row where proxy_bar_date >= obs_date")

    pq.write_table(table, OUT_PARQUET_PATH, compression="zstd")

    # Compute exact first_tradable_date - obs_date min/max for audit
    obs_list = table["obs_date"].to_pylist()
    ft_list = table["first_tradable_date"].to_pylist()
    w_list = table["weather_obs_date"].to_pylist()
    ft_lags = [(ft - ob).days for ft, ob in zip(ft_list, obs_list, strict=True)]
    w_lags = [(ob - w).days for ob, w in zip(obs_list, w_list, strict=True)]

    non_null_coverage = {col: round(_non_null_rate(table[col]), 6) for col in table.column_names}
    proxy_ticker_stats = {
        sym: {
            "first_date": raw_proxies[sym]["first_date"],
            "last_date": raw_proxies[sym]["last_date"],
            "n_bars": raw_proxies[sym]["n_bars"],
        }
        for sym in SHIPPING_TICKERS
    }

    summary: dict[str, Any] = {
        "schema_version": "v6_titan.portwatch_unified_mf.v1",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "output_parquet": str(OUT_PARQUET_PATH),
        "output_sha256": _sha256_file(OUT_PARQUET_PATH),
        "source_inputs": {
            "chokepoints_parquet": str(CHOKEPOINTS_PATH),
            "chokepoints_sha256": _sha256_file(CHOKEPOINTS_PATH),
            "ports_parquet": str(PORTS_PATH),
            "ports_sha256": _sha256_file(PORTS_PATH),
            "spillover_edges_json": str(SPILLOVER_EDGES_PATH),
            "spillover_edges_sha256": _sha256_file(SPILLOVER_EDGES_PATH),
            "physical_shocks_parquet": str(PHYSICAL_SHOCKS_PATH),
            "physical_shocks_sha256": _sha256_file(PHYSICAL_SHOCKS_PATH),
            "hazard_panel_loaded": gdelt_loaded,
            "hazard_panel_parquet": str(HAZARD_PANEL_PATH) if gdelt_loaded else None,
            "hazard_panel_sha256": _sha256_file(HAZARD_PANEL_PATH) if gdelt_loaded else None,
            "shipping_proxies_cache": str(PROXY_CACHE_PATH),
            "shipping_proxies_sha256": _sha256_file(PROXY_CACHE_PATH),
        },
        "row_counts": {
            "total": table.num_rows,
            "chokepoints": cp_sub.num_rows,
            "ports": pt_sub.num_rows,
        },
        "entity_counts": {
            "total": n_total_entities,
            "chokepoints": n_cp_entities,
            "ports": n_pt_entities,
        },
        "date_spans": {
            "overall_min": str(pc.min(table["obs_date"]).as_py()),
            "overall_max": str(pc.max(table["obs_date"]).as_py()),
            "chokepoints_min": str(pc.min(cp_sub["obs_date"]).as_py()),
            "chokepoints_max": str(pc.max(cp_sub["obs_date"]).as_py()),
            "ports_min": str(pc.min(pt_sub["obs_date"]).as_py()),
            "ports_max": str(pc.max(pt_sub["obs_date"]).as_py()),
        },
        "volume_coverage": {
            "chokepoints_non_null_rate": round(cp_vol_nn, 6),
            "ports_non_null_rate": round(pt_vol_nn, 6),
            "chokepoints_zero_count": int(
                pc.sum(pc.equal(cp_sub["volume_count"], 0.0)).as_py() or 0
            ),
            "ports_zero_count": int(pc.sum(pc.equal(pt_sub["volume_count"], 0.0)).as_py() or 0),
        },
        "t_k_lag_audit": {
            "pub_age_days_at_t_min": min_age,
            "pub_age_days_at_t_max": max_age,
            "first_tradable_minus_obs_min": min(ft_lags),
            "first_tradable_minus_obs_max": max(ft_lags),
            "obs_minus_weather_min": min(w_lags),
            "obs_minus_weather_max": max(w_lags),
            "all_first_tradable_gt_obs": bool(first_gt_obs),
            "all_weather_lt_obs": bool(weather_lt_obs),
            "all_proxy_bar_lt_obs": True,
        },
        "weather_port_mapping": port_weather_map,
        "weather_fallback_ports_global_median": sorted(weather_fallback_ports),
        "shipping_proxy_tickers": proxy_ticker_stats,
        "shock_sources_included": shock_src_counts,
        "column_non_null_rates": non_null_coverage,
    }
    OUT_SUMMARY_PATH.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    logger.info(
        "Wrote %s (%d rows, %d entities) and %s",
        OUT_PARQUET_PATH,
        table.num_rows,
        n_total_entities,
        OUT_SUMMARY_PATH,
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Build unified PortWatch MF dataset (v6 TITAN).")
    parser.add_argument(
        "--force-fetch-proxies",
        action="store_true",
        help="Re-fetch Yahoo Finance daily shipping proxy cache.",
    )
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    summary = build_unified_portwatch(force_fetch_proxies=args.force_fetch_proxies)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()
