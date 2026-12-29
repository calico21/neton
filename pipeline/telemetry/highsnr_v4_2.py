"""High-SNR Cross-Asset, SAR-Tail, Thermal, NGA MSI, Wikimedia & Causal Stochastics (v4.2).

Strict invariants enforced throughout:
- Every daily feature obeys ``obs_date < t_cutoff_date`` (completed ``t - 1`` day
  when ``strict_lag_days=1``); ALFRED vintages obey ``vintage_date <= t_cutoff_date``
  and ``observation_date < t_cutoff_date``.
- Zero forward-filling of future data; insufficient trailing history yields ``None``.
- Zero secret leaks: ``FIRMS_MAP_KEY`` and CDSE OAuth tokens are never logged, printed,
  returned, or stored inside URIs (all URIs pass through ``sanitize_uri``).
- SAR statistics never mix ascending and descending orbits.
- Stochastic filters (BOCPD, Hawkes proxy, 5-state EscalationHMM) are strictly
  forward-only (no backward pass, no Viterbi smoothing).
"""

from __future__ import annotations

import bisect
import csv
import io
import json
import math
import os
import time
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import h3
import httpx
import numpy as np
from numpy.typing import NDArray

from pipeline.bronze import BronzeV4Store, sanitize_uri
from pipeline.contracts_v4 import BackfillMode
from pipeline.inference import (
    GammaPoissonBOCPD,
    NormalInverseGammaBOCPD,
    default_prior_hmm,
)
from pipeline.signals.connectors._common import (
    BACKFILL_MODE_WARMUP,
    USER_AGENT,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
    load_dotenv_if_present,
)
from pipeline.signals.connectors.sar import (
    _S1_DB_EVALSCRIPT,
    CDSE_STATISTICS_URL,
    get_cdse_access_token,
    query_cdse_sentinel1_scenes,
)

FIRMS_API_BASE = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"
NGA_MSI_WARNINGS_URL = "https://msi.nga.mil/api/publications/broadcast-warn?output=json"
WIKIMEDIA_PAGEVIEWS_BASE = (
    "https://wikimedia.org/api/rest_v1/metrics/pageviews/per-article"
    "/en.wikipedia/all-access/user"
)
DEFAULT_CORPUS_CACHE_DIR = Path("data/corpus_2020_2026/cache")
DEFAULT_WIKI_CACHE_DIR = Path("data/corpus_2020_2026/hazard_cache/wikimedia")
DEFAULT_S1_TAIL_PROBE_PATH = Path("data/corpus_2020_2026/hazard_cache/s1_tail_probe.json")

# Representative center bboxes (<= 1.5 deg span) for the 6 v4.2 theaters.
THEATER_CENTER_BBOXES: dict[str, list[float]] = {
    "middle_east_hormuz": [55.75, 25.80, 57.25, 27.10],
    "red_sea_suez": [42.60, 12.10, 44.10, 13.40],
    "eastern_europe_black_sea": [33.20, 44.20, 34.70, 45.50],
    "taiwan_strait_east_asia": [119.00, 23.60, 120.50, 24.90],
    "latam_caribbean": [-67.60, 10.10, -66.10, 11.40],
    "baltic": [15.00, 54.80, 16.50, 56.10],
}

# Curated strategic ports, chokepoints, bases, energy & semiconductor nodes per theater.
CURATED_WIKI_ARTICLES: dict[str, tuple[str, ...]] = {
    "middle_east_hormuz": (
        "Strait_of_Hormuz",
        "Kharg_Island",
        "Bandar_Abbas",
        "Natanz_Nuclear_Facility",
    ),
    "red_sea_suez": (
        "Bab-el-Mandeb",
        "Suez_Canal",
        "Al_Hudaydah",
        "Red_Sea",
    ),
    "eastern_europe_black_sea": (
        "Crimean_Bridge",
        "Port_of_Odesa",
        "Novorossiysk",
        "Zaporizhzhia_Nuclear_Power_Plant",
    ),
    "taiwan_strait_east_asia": (
        "Taiwan_Strait",
        "TSMC",
        "Port_of_Kaohsiung",
        "Kinmen",
    ),
    "latam_caribbean": (
        "Port_of_Havana",
        "Guantanamo_Bay_Naval_Base",
        "Orinoco_Belt",
        "Essequibo_River",
    ),
    "baltic": (
        "Nord_Stream",
        "Kaliningrad",
        "Gulf_of_Finland",
        "Gotland",
    ),
}

_CROSS_ASSET_KEYS: tuple[str, ...] = (
    "ovx_vix_ratio",
    "ovx_vix_z60",
    "brent_wti_spread",
    "brent_wti_z60",
    "defense_vs_airlines_mom5",
    "defense_vs_airlines_mom20",
    "energy_vs_spy_mom5",
    "energy_vs_spy_mom20",
    "gold_vs_dgs10_resid",
    "freight_vol_ratio",
    "semis_rel_mom5",
    "semis_rel_mom20",
    "alfred_dgs10_chg20",
    "alfred_brent_mom20",
    "alfred_vix_term_proxy",
)


def _opt_finite(val: Any) -> float | None:
    if val is None or isinstance(val, bool):
        return None
    try:
        fv = float(val)
    except (TypeError, ValueError):
        return None
    return fv if math.isfinite(fv) else None


def _shift_iso_date(iso_date: str, days: int) -> str:
    return (date.fromisoformat(iso_date[:10]) - timedelta(days=days)).isoformat()


def _parse_utc_iso(ts: str) -> datetime:
    norm = ts.strip()
    if norm.endswith("Z"):
        norm = norm[:-1] + "+00:00"
    dt = datetime.fromisoformat(norm)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _redact_secret(text: str, secret: str) -> str:
    cleaned = sanitize_uri(text)
    if secret and secret in cleaned:
        cleaned = cleaned.replace(secret, "[REDACTED]")
    return cleaned


def _normalize_yahoo_series(
    yahoo_series: Mapping[str, Any],
) -> dict[str, tuple[list[str], dict[str, float]]]:
    """Normalize Yahoo series from bar-list dicts, `(date, close)` pairs, or date maps."""
    raw = yahoo_series.get("series") if "series" in yahoo_series and isinstance(
        yahoo_series.get("series"), Mapping
    ) else yahoo_series
    out: dict[str, tuple[list[str], dict[str, float]]] = {}
    if not isinstance(raw, Mapping):
        return out
    for sym, entries in raw.items():
        cmap: dict[str, float] = {}
        if isinstance(entries, Mapping):
            for d_key, v in entries.items():
                fv = _opt_finite(v)
                d_str = str(d_key)[:10]
                if d_str and fv is not None:
                    cmap[d_str] = fv
        elif isinstance(entries, Sequence) and not isinstance(entries, (str, bytes)):
            for item in entries:
                if isinstance(item, Mapping):
                    d_str = str(item.get("date") or "")[:10]
                    raw_c = item.get("adjclose")
                    if raw_c is None:
                        raw_c = item.get("close")
                    fv = _opt_finite(raw_c)
                    if d_str and fv is not None:
                        cmap[d_str] = fv
                elif isinstance(item, Sequence) and len(item) >= 2:
                    d_str = str(item[0])[:10]
                    fv = _opt_finite(item[1])
                    if d_str and fv is not None:
                        cmap[d_str] = fv
        if cmap:
            ds = sorted(cmap)
            out[str(sym)] = (ds, cmap)
    return out


def _normalize_alfred_vintages(
    alfred_obs_by_series: Mapping[str, Any],
) -> dict[str, list[tuple[str, list[tuple[str, float]]]]]:
    """Normalize ALFRED vintage observations into sorted ``[(vintage_date, [(obs_date, val)])]``.

    Accepts:
    - ``series_id -> {vintage_date: [(obs_date, val), ...]}``
    - ``series_id -> [(vintage_date, obs_date, val), ...]``
    - ``series_id -> [{"vintage_date": ..., "observation_date": ..., "value": ...}, ...]``
    - ``series_id -> [(obs_date, val), ...]`` (fallback: ``vintage_date = obs_date``)
    """
    normalized: dict[str, list[tuple[str, list[tuple[str, float]]]]] = {}
    for sid, payload in alfred_obs_by_series.items():
        by_vintage: dict[str, list[tuple[str, float]]] = {}
        if isinstance(payload, Mapping):
            for v_key, obs_list in payload.items():
                v_str = str(v_key)[:10]
                if not isinstance(obs_list, Sequence) or isinstance(obs_list, (str, bytes)):
                    continue
                bucket = by_vintage.setdefault(v_str, [])
                for item in obs_list:
                    if isinstance(item, Mapping):
                        od = str(
                            item.get("observation_date") or item.get("date") or ""
                        )[:10]
                        fv = _opt_finite(item.get("value"))
                    elif isinstance(item, Sequence) and len(item) >= 2:
                        od = str(item[0])[:10]
                        fv = _opt_finite(item[1])
                    else:
                        continue
                    if od and fv is not None:
                        bucket.append((od, fv))
        elif isinstance(payload, Sequence) and not isinstance(payload, (str, bytes)):
            for item in payload:
                v_str = ""
                od = ""
                fv = None
                if isinstance(item, Mapping):
                    od = str(item.get("observation_date") or item.get("date") or "")[:10]
                    v_str = str(item.get("vintage_date") or od)[:10]
                    fv = _opt_finite(item.get("value"))
                elif isinstance(item, Sequence) and len(item) >= 3:
                    v_str = str(item[0])[:10]
                    od = str(item[1])[:10]
                    fv = _opt_finite(item[2])
                elif isinstance(item, Sequence) and len(item) == 2:
                    od = str(item[0])[:10]
                    v_str = od
                    fv = _opt_finite(item[1])
                if v_str and od and fv is not None:
                    by_vintage.setdefault(v_str, []).append((od, fv))

        if by_vintage:
            v_entries: list[tuple[str, list[tuple[str, float]]]] = []
            for v_str in sorted(by_vintage):
                obs_dedup: dict[str, float] = {}
                for od, fv in by_vintage[v_str]:
                    obs_dedup[od] = fv
                obs_sorted = sorted(obs_dedup.items(), key=lambda p: p[0])
                v_entries.append((v_str, obs_sorted))
            normalized[str(sid)] = v_entries
    return normalized


def _causal_zscore(
    values: Sequence[float],
    idx: int,
    window: int,
    *,
    min_obs: int = 20,
) -> float | None:
    """Compute causal z-score of ``values[idx]`` vs trailing window ending at ``idx``."""
    if idx < 0 or idx >= len(values):
        return None
    start = max(0, idx - window + 1)
    seg = values[start : idx + 1]
    if len(seg) < min_obs:
        return None
    arr = np.asarray(seg, dtype=np.float64)
    sd = float(np.std(arr, ddof=1))
    if not math.isfinite(sd) or sd <= 1e-12:
        return None
    mu = float(np.mean(arr))
    z = (float(values[idx]) - mu) / sd
    return round(z, 6) if math.isfinite(z) else None


def _aligned_pair_series(
    norm: Mapping[str, tuple[list[str], dict[str, float]]],
    sym_a: str,
    sym_b: str,
) -> tuple[list[str], list[float], list[float]]:
    if sym_a not in norm or sym_b not in norm:
        return [], [], []
    dates_a, map_a = norm[sym_a]
    _, map_b = norm[sym_b]
    common_dates = [d for d in dates_a if d in map_b]
    vals_a = [map_a[d] for d in common_dates]
    vals_b = [map_b[d] for d in common_dates]
    return common_dates, vals_a, vals_b


def _log_ratio_momentum(
    dates: Sequence[str],
    log_ratios: Sequence[float],
    cutoff_iso: str,
    lag: int,
) -> float | None:
    idx = bisect.bisect_right(dates, cutoff_iso) - 1
    if idx < lag:
        return None
    val = log_ratios[idx] - log_ratios[idx - lag]
    return round(float(val), 6) if math.isfinite(val) else None


def _latest_le_value(dates: Sequence[str], vals: Sequence[float], cutoff: str) -> float | None:
    idx = bisect.bisect_right(dates, cutoff) - 1
    if idx < 0:
        return None
    return vals[idx]


def _rolling_ols_resid_gold_dgs10(
    gc_dates: Sequence[str],
    gc_closes: Sequence[float],
    cutoff_iso: str,
    dgs_dates: Sequence[str],
    dgs_vals: Sequence[float],
    *,
    ret_lag: int = 5,
    ols_window: int = 60,
    min_obs: int = 20,
) -> float | None:
    """Strictly causal OLS residual of ``GC=F`` 5d return vs ALFRED ``DGS10`` 5d change.

    Fits ``alpha, beta`` strictly on trailing prior observations ``[last-ols_window, last)``
    with zero future bars so a shock on ``last`` cannot attenuate its own residual.
    """
    end_idx = bisect.bisect_right(gc_dates, cutoff_iso) - 1
    if end_idx < ret_lag + min_obs:
        return None
    start_idx = max(ret_lag, end_idx - ols_window - ret_lag)

    xs: list[float] = []
    ys: list[float] = []
    for i in range(start_idx, end_idx + 1):
        p_now = gc_closes[i]
        p_prev = gc_closes[i - ret_lag]
        if p_prev <= 0.0 or p_now <= 0.0:
            continue
        d_now = _latest_le_value(dgs_dates, dgs_vals, gc_dates[i])
        d_prev = _latest_le_value(dgs_dates, dgs_vals, gc_dates[i - ret_lag])
        if d_now is None or d_prev is None:
            continue
        xs.append(d_now - d_prev)
        ys.append(p_now / p_prev - 1.0)

    if len(xs) < min_obs + 1:
        return None
    x_fit = np.asarray(xs[-(ols_window + 1) : -1], dtype=np.float64)
    y_fit = np.asarray(ys[-(ols_window + 1) : -1], dtype=np.float64)
    if x_fit.size < min_obs:
        return None

    x_mean = float(np.mean(x_fit))
    y_mean = float(np.mean(y_fit))
    x_c = x_fit - x_mean
    denom = float(np.dot(x_c, x_c))
    if denom <= 1e-12:
        resid = ys[-1] - y_mean
    else:
        beta = float(np.dot(x_c, y_fit - y_mean)) / denom
        alpha = y_mean - beta * x_mean
        resid = ys[-1] - (alpha + beta * xs[-1])
    return round(float(resid), 6) if math.isfinite(resid) else None


def compute_daily_cross_asset_features(
    yahoo_series: Mapping[str, Any],
    alfred_obs_by_series: Mapping[str, Any],
    dates_sorted: Sequence[str],
    *,
    strict_lag_days: int = 1,
) -> dict[str, dict[str, float | None]]:
    """Compute strictly causal ``t - 1`` cross-asset and ALFRED features for each ISO date.

    Enforces ``bar_date <= date - strict_lag_days`` (so ``bar_date < date`` when
    ``strict_lag_days=1``) and ALFRED ``vintage_date <= date`` with
    ``observation_date <= date - strict_lag_days``.
    """
    if strict_lag_days < 0:
        raise ValueError(f"strict_lag_days must be >= 0, got {strict_lag_days}")

    norm_y = _normalize_yahoo_series(yahoo_series)
    norm_a = _normalize_alfred_vintages(alfred_obs_by_series)

    # Precompute aligned Yahoo derived series once.
    ovx_d, ovx_v, vix_v = _aligned_pair_series(norm_y, "^OVX", "^VIX")
    ovx_vix_dates: list[str] = []
    ovx_vix_vals: list[float] = []
    for d, ov, vx in zip(ovx_d, ovx_v, vix_v, strict=True):
        if vx > 0.0:
            ovx_vix_dates.append(d)
            ovx_vix_vals.append(ov / vx)

    bw_d, bz_v, cl_v = _aligned_pair_series(norm_y, "BZ=F", "CL=F")
    bw_spreads = [bz - cl for bz, cl in zip(bz_v, cl_v, strict=True)]

    def _build_log_ratio(sym_num: str, sym_den: str) -> tuple[list[str], list[float]]:
        ds, vn, vd = _aligned_pair_series(norm_y, sym_num, sym_den)
        out_d: list[str] = []
        out_lr: list[float] = []
        for d, a, b in zip(ds, vn, vd, strict=True):
            if a > 0.0 and b > 0.0:
                out_d.append(d)
                out_lr.append(math.log(a / b))
        return out_d, out_lr

    def_air_d, def_air_lr = _build_log_ratio("ITA", "JETS")
    ene_spy_d, ene_spy_lr = _build_log_ratio("XLE", "SPY")
    smi_qqq_d, smi_qqq_lr = _build_log_ratio("SMH", "QQQ")

    bdry_dates, bdry_map = norm_y.get("BDRY", ([], {}))
    bdry_ret_dates: list[str] = []
    bdry_log_rets: list[float] = []
    for i in range(1, len(bdry_dates)):
        p0 = bdry_map[bdry_dates[i - 1]]
        p1 = bdry_map[bdry_dates[i]]
        if p0 > 0.0 and p1 > 0.0:
            bdry_ret_dates.append(bdry_dates[i])
            bdry_log_rets.append(math.log(p1 / p0))

    gc_dates, gc_map = norm_y.get("GC=F", ([], {}))
    gc_closes = [gc_map[d] for d in gc_dates]

    # Incremental ALFRED vintage cursors for fast O(N_vintages + N_dates) bitemporal merge.
    alfred_cursors: dict[str, int] = {sid: 0 for sid in norm_a}
    alfred_merged: dict[str, dict[str, float]] = {sid: {} for sid in norm_a}
    alfred_sorted_cache: dict[str, tuple[list[str], list[float]]] = {}

    def _advance_alfred(sid: str, target_date: str) -> tuple[list[str], list[float]]:
        entries = norm_a.get(sid)
        if not entries:
            return [], []
        cur = alfred_cursors[sid]
        merged = alfred_merged[sid]
        changed = False
        while cur < len(entries) and entries[cur][0] <= target_date:
            for od, fv in entries[cur][1]:
                merged[od] = fv
            cur += 1
            changed = True
        alfred_cursors[sid] = cur
        if changed or sid not in alfred_sorted_cache:
            ds_s = sorted(merged)
            vs_s = [merged[od] for od in ds_s]
            alfred_sorted_cache[sid] = (ds_s, vs_s)
        return alfred_sorted_cache[sid]

    # Sort processing order for monotonic ALFRED cursor advance; output preserves caller order.
    ordered_dates = sorted({str(d)[:10] for d in dates_sorted})
    computed: dict[str, dict[str, float | None]] = {}

    for d_iso in ordered_dates:
        cutoff_iso = _shift_iso_date(d_iso, strict_lag_days)
        row: dict[str, float | None] = {k: None for k in _CROSS_ASSET_KEYS}

        # OVX / VIX ratio & 60d causal z-score
        ov_idx = bisect.bisect_right(ovx_vix_dates, cutoff_iso) - 1
        if ov_idx >= 0:
            row["ovx_vix_ratio"] = round(ovx_vix_vals[ov_idx], 6)
            row["ovx_vix_z60"] = _causal_zscore(ovx_vix_vals, ov_idx, 60, min_obs=20)

        # Brent - WTI spread & 60d causal z-score
        bw_idx = bisect.bisect_right(bw_d, cutoff_iso) - 1
        if bw_idx >= 0:
            row["brent_wti_spread"] = round(bw_spreads[bw_idx], 6)
            row["brent_wti_z60"] = _causal_zscore(bw_spreads, bw_idx, 60, min_obs=20)

        # Relative log-ratio momentums (5d & 20d)
        row["defense_vs_airlines_mom5"] = _log_ratio_momentum(def_air_d, def_air_lr, cutoff_iso, 5)
        row["defense_vs_airlines_mom20"] = _log_ratio_momentum(
            def_air_d, def_air_lr, cutoff_iso, 20
        )
        row["energy_vs_spy_mom5"] = _log_ratio_momentum(ene_spy_d, ene_spy_lr, cutoff_iso, 5)
        row["energy_vs_spy_mom20"] = _log_ratio_momentum(ene_spy_d, ene_spy_lr, cutoff_iso, 20)
        row["semis_rel_mom5"] = _log_ratio_momentum(smi_qqq_d, smi_qqq_lr, cutoff_iso, 5)
        row["semis_rel_mom20"] = _log_ratio_momentum(smi_qqq_d, smi_qqq_lr, cutoff_iso, 20)

        # Freight 5d / 20d realized volatility ratio (BDRY)
        br_idx = bisect.bisect_right(bdry_ret_dates, cutoff_iso) - 1
        if br_idx >= 19:
            r5 = np.asarray(bdry_log_rets[br_idx - 4 : br_idx + 1], dtype=np.float64)
            r20 = np.asarray(bdry_log_rets[br_idx - 19 : br_idx + 1], dtype=np.float64)
            v5 = float(np.std(r5, ddof=1))
            v20 = float(np.std(r20, ddof=1))
            if math.isfinite(v5) and math.isfinite(v20) and v20 > 1e-12:
                row["freight_vol_ratio"] = round(v5 / v20, 6)

        # Archival ALFRED series (vintage_date <= d_iso AND obs_date <= cutoff_iso)
        dgs_all_d, dgs_all_v = _advance_alfred("DGS10", d_iso)
        dgs_end = bisect.bisect_right(dgs_all_d, cutoff_iso) - 1
        if dgs_end >= 20:
            row["alfred_dgs10_chg20"] = round(
                dgs_all_v[dgs_end] - dgs_all_v[dgs_end - 20], 6
            )

        if dgs_end >= 5 and gc_dates:
            dgs_vis_d = dgs_all_d[: dgs_end + 1]
            dgs_vis_v = dgs_all_v[: dgs_end + 1]
            row["gold_vs_dgs10_resid"] = _rolling_ols_resid_gold_dgs10(
                gc_dates, gc_closes, cutoff_iso, dgs_vis_d, dgs_vis_v
            )

        brent_all_d, brent_all_v = _advance_alfred("DCOILBRENTEU", d_iso)
        brent_end = bisect.bisect_right(brent_all_d, cutoff_iso) - 1
        if brent_end >= 20 and brent_all_v[brent_end - 20] > 0.0:
            row["alfred_brent_mom20"] = round(
                brent_all_v[brent_end] / brent_all_v[brent_end - 20] - 1.0, 6
            )

        vix_all_d, vix_all_v = _advance_alfred("VIXCLS", d_iso)
        vix_end = bisect.bisect_right(vix_all_d, cutoff_iso) - 1
        if vix_end >= 9:
            start_v = max(0, vix_end - 19)
            mu_vix = float(np.mean(np.asarray(vix_all_v[start_v : vix_end + 1], dtype=np.float64)))
            if math.isfinite(mu_vix) and mu_vix > 1e-12:
                row["alfred_vix_term_proxy"] = round(vix_all_v[vix_end] / mu_vix, 6)

        computed[d_iso] = row

    return {str(d)[:10]: computed[str(d)[:10]] for d in dates_sorted}


def compute_gdelt_cameo_daily_features(
    daily_rows_by_theater: Mapping[str, Sequence[Mapping[str, Any]]],
    *,
    strict_lag_days: int = 1,
) -> dict[tuple[str, str], dict[str, float | None]]:
    """Compute strictly lagged (``obs_date < t_cutoff_date``) GDELT CAMEO daily features.

    Emits within-theater causal rolling ``z30`` and ``z90`` scores using strictly
    prior observations (never current-day-contaminated or future rows).
    """
    if strict_lag_days < 0:
        raise ValueError(f"strict_lag_days must be >= 0, got {strict_lag_days}")

    out: dict[tuple[str, str], dict[str, float | None]] = {}

    for theater, raw_rows in daily_rows_by_theater.items():
        by_date: dict[str, Mapping[str, Any]] = {}
        for r in raw_rows:
            d_str = str(r.get("date") or r.get("obs_date") or "")[:10]
            if d_str:
                by_date[d_str] = r
        obs_dates = sorted(by_date)
        if not obs_dates:
            continue

        # Pre-extract raw daily series ordered by obs_date.
        neg_g_series: list[float | None] = []
        neg_p10_series: list[float | None] = []
        log_cnt_series: list[float | None] = []
        mat_ratio_series: list[float | None] = []
        event_cnt_series: list[int] = []

        for od in obs_dates:
            rec = by_date[od]
            cnt_raw = rec.get("event_count")
            if cnt_raw is None:
                cnt_raw = rec.get("count", 0)
            cnt_f = _opt_finite(cnt_raw)
            cnt = max(0, int(cnt_f)) if cnt_f is not None else 0
            event_cnt_series.append(cnt)

            if cnt <= 0:
                neg_g_series.append(None)
                neg_p10_series.append(None)
                log_cnt_series.append(0.0)
                mat_ratio_series.append(None)
                continue

            g_mean = _opt_finite(rec.get("goldstein_mean"))
            g_p10 = _opt_finite(rec.get("goldstein_p10"))
            neg_g_series.append(-g_mean if g_mean is not None else None)
            neg_p10_series.append(-g_p10 if g_p10 is not None else None)
            log_cnt_series.append(math.log1p(float(cnt)))

            qc3_raw = _opt_finite(rec.get("qc3_count", rec.get("qc3", 0.0)))
            qc4_raw = _opt_finite(rec.get("qc4_count", rec.get("qc4", 0.0)))
            qc3 = max(0.0, qc3_raw) if qc3_raw is not None else 0.0
            qc4 = max(0.0, qc4_raw) if qc4_raw is not None else 0.0
            mat_ratio_series.append(qc4 / max(1.0, qc3 + qc4))

        def _prior_zscore(
            series: Sequence[float | None],
            idx: int,
            window: int,
            min_obs: int,
        ) -> float | None:
            cur = series[idx]
            if cur is None:
                return None
            hist: list[float] = []
            j = idx - 1
            while j >= 0 and len(hist) < window:
                v = series[j]
                if v is not None:
                    hist.append(v)
                j -= 1
            if len(hist) < min_obs:
                return None
            arr = np.asarray(hist, dtype=np.float64)
            sd = float(np.std(arr, ddof=1))
            if not math.isfinite(sd) or sd <= 1e-12:
                return None
            mu = float(np.mean(arr))
            z = (cur - mu) / sd
            return round(z, 6) if math.isfinite(z) else None

        for target_d in obs_dates:
            cutoff_iso = _shift_iso_date(target_d, strict_lag_days)
            idx = bisect.bisect_right(obs_dates, cutoff_iso) - 1
            exact_match = idx >= 0 and obs_dates[idx] == cutoff_iso
            if not exact_match or event_cnt_series[idx] <= 0:
                burst_z = _prior_zscore(log_cnt_series, idx, 30, 10) if exact_match else None
                out[(str(theater), target_d)] = {
                    "neg_goldstein_mean": None,
                    "neg_goldstein_z30": None,
                    "neg_goldstein_z90": None,
                    "neg_goldstein_p10_tail": None,
                    "material_conflict_ratio": None,
                    "gdelt_event_burst_z30": burst_z,
                    "gdelt_missing_flag": 1.0,
                }
                continue

            ng = neg_g_series[idx]
            np10 = neg_p10_series[idx]
            mcr = mat_ratio_series[idx]
            out[(str(theater), target_d)] = {
                "neg_goldstein_mean": round(ng, 6) if ng is not None else None,
                "neg_goldstein_z30": _prior_zscore(neg_g_series, idx, 30, 10),
                "neg_goldstein_z90": _prior_zscore(neg_g_series, idx, 90, 20),
                "neg_goldstein_p10_tail": round(np10, 6) if np10 is not None else None,
                "material_conflict_ratio": round(mcr, 6) if mcr is not None else None,
                "gdelt_event_burst_z30": _prior_zscore(log_cnt_series, idx, 30, 10),
                "gdelt_missing_flag": 0.0,
            }

    return out


def _bbox_center(bbox: Sequence[float]) -> tuple[float, float]:
    return (0.5 * (float(bbox[1]) + float(bbox[3])), 0.5 * (float(bbox[0]) + float(bbox[2])))


def _compute_firms_novelty_from_rows(
    base_rows: Sequence[tuple[str, float, float, float]],
    recent_rows: Sequence[tuple[str, float, float, float]],
    *,
    h3_res: int = 6,
) -> tuple[int, int, float | None]:
    """Compute `(flare_mask_cells, novel_hotspot_h3_count, flare_masked_frp_excess_z)`."""
    base_cells: dict[str, int] = {}
    base_daily_frp: dict[str, float] = {}
    for ad, lat, lon, frp in base_rows:
        cell = str(h3.latlng_to_cell(lat, lon, h3_res))
        base_cells[cell] = base_cells.get(cell, 0) + 1
        base_daily_frp[ad] = base_daily_frp.get(ad, 0.0) + frp

    flare_mask = {c for c, cnt in base_cells.items() if cnt >= 2}
    novel_cells: set[str] = set()
    recent_masked_daily: dict[str, float] = {}
    for ad, lat, lon, frp in recent_rows:
        cell = str(h3.latlng_to_cell(lat, lon, h3_res))
        if cell in flare_mask:
            continue
        if cell not in base_cells:
            novel_cells.add(cell)
        recent_masked_daily[ad] = recent_masked_daily.get(ad, 0.0) + frp

    excess_z: float | None = None
    if base_daily_frp and recent_masked_daily:
        b_vals = np.asarray(list(base_daily_frp.values()), dtype=np.float64)
        mu = float(np.mean(b_vals))
        sd = max(1.0, float(np.std(b_vals, ddof=1)) if b_vals.size > 1 else 1.0)
        r_max = float(max(recent_masked_daily.values()))
        excess_z = round((r_max - mu) / sd, 4)

    return len(flare_mask), len(novel_cells), excess_z


def retry_missing_firms_and_score_novelty(
    events: Sequence[Mapping[str, Any]],
    cache_dir: Path = DEFAULT_CORPUS_CACHE_DIR,
    *,
    timeout_s: float = 25.0,
    pause_s: float = 0.5,
) -> dict[str, Any]:
    """Retry ONLY missing FIRMS events in ``cache_dir/firms`` and compute H3 novelty ranks.

    Loads ``FIRMS_MAP_KEY`` via ``load_dotenv_if_present()`` without ever printing,
    logging, or storing the key or secret-bearing URLs. Stops immediately on HTTP
    ``429`` or ``400 Invalid MAP_KEY.``.
    """
    load_dotenv_if_present()
    map_key = os.environ.get("FIRMS_MAP_KEY", "").strip()
    firms_dir = cache_dir / "firms"
    firms_dir.mkdir(parents=True, exist_ok=True)

    by_id = {str(e["event_id"]): e for e in events if "event_id" in e}
    existing_payloads: dict[str, dict[str, Any]] = {}
    for eid in sorted(by_id):
        p = firms_dir / f"{eid}.json"
        if p.exists():
            try:
                existing_payloads[eid] = json.loads(p.read_text(encoding="utf-8"))
            except Exception:
                continue

    missing_ids = [
        eid
        for eid in sorted(by_id)
        if existing_payloads.get(eid, {}).get("status") != "OBSERVED"
    ]
    observed_before = len(by_id) - len(missing_ids)
    newly_recovered = 0
    stopped_reason: str | None = None
    errors_summary: dict[str, int] = {}

    def _bump_err(label: str) -> None:
        errors_summary[label] = errors_summary.get(label, 0) + 1

    if missing_ids and not map_key:
        stopped_reason = "firms_map_key_unset"
    elif missing_ids:
        product = "VIIRS_SNPP_SP"
        with httpx.Client(
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        ) as client:
            for eid in missing_ids:
                ev = by_id[eid]
                t0 = _parse_utc_iso(str(ev["t0_utc"]))
                raw_bbox = [float(x) for x in ev["bbox"]]
                lat_c, lon_c = _bbox_center(raw_bbox)
                w = min(raw_bbox[2] - raw_bbox[0], 8.0)
                h = min(raw_bbox[3] - raw_bbox[1], 6.0)
                bbox_str = (
                    f"{lon_c - w / 2:.2f},{lat_c - h / 2:.2f},"
                    f"{lon_c + w / 2:.2f},{lat_c + h / 2:.2f}"
                )
                t0_date_str = t0.strftime("%Y-%m-%d")
                t0_hhmm = t0.hour * 100 + t0.minute
                start_recent = (t0 - timedelta(days=5)).strftime("%Y-%m-%d")
                # NASA FIRMS area CSV API caps day_range to 1..5 days; pull 6 x 5-day windows
                # ending strictly before the 5-day recent window (30-day baseline total).
                base_starts = [
                    (t0 - timedelta(days=offset)).strftime("%Y-%m-%d")
                    for offset in (35, 30, 25, 20, 15, 10)
                ]

                def _fetch_win(
                    date_str: str,
                    days: int,
                    *,
                    bb: str = bbox_str,
                    cut_d: str = t0_date_str,
                    cut_hm: int = t0_hhmm,
                ) -> tuple[bool, list[tuple[str, float, float, float]], str | None, bool]:
                    url = f"{FIRMS_API_BASE}/{map_key}/{product}/{bb}/{days}/{date_str}"
                    try:
                        resp = client.get(url)
                    except Exception as exc:
                        return False, [], f"exc_{type(exc).__name__}", False
                    if resp.status_code == 429:
                        return False, [], "http_429", True
                    body_low = resp.text[:240].lower()
                    if resp.status_code == 400 and "invalid map_key" in body_low:
                        return False, [], "invalid_map_key", True
                    if resp.status_code == 400 and (
                        "exceeded" in body_low or "limit" in body_low
                    ):
                        return False, [], "http_400_rate_limit", True
                    if resp.status_code != 200:
                        return False, [], f"http_{resp.status_code}", False
                    if "invalid map_key" in body_low:
                        return False, [], "invalid_map_key", True

                    parsed: list[tuple[str, float, float, float]] = []
                    reader = csv.DictReader(io.StringIO(resp.text))
                    for r in reader:
                        ad = str(r.get("acq_date") or "").strip()
                        at_raw = str(r.get("acq_time") or "0").strip()
                        lat = _opt_finite(r.get("latitude"))
                        lon = _opt_finite(r.get("longitude"))
                        frp = _opt_finite(r.get("frp"))
                        if not ad or lat is None or lon is None or frp is None:
                            continue
                        try:
                            at_int = int(at_raw)
                        except ValueError:
                            at_int = 0
                        if ad > cut_d or (ad == cut_d and at_int > cut_hm):
                            continue
                        parsed.append((ad, lat, lon, frp))
                    return True, parsed, None, False

                ok_all = True
                err_msg: str | None = None
                hard_stop = False
                base_rows: list[tuple[str, float, float, float]] = []
                for bs in base_starts:
                    ok_w, rows_w, err_w, stop_w = _fetch_win(bs, 5)
                    if not ok_w:
                        ok_all = False
                        err_msg = _redact_secret(str(err_w), map_key)
                        hard_stop = stop_w
                        break
                    base_rows.extend(rows_w)
                    if pause_s > 0:
                        time.sleep(pause_s)

                recent_rows: list[tuple[str, float, float, float]] = []
                if ok_all:
                    ok_r, rows_r, err_r, stop_r = _fetch_win(start_recent, 5)
                    if not ok_r:
                        ok_all = False
                        err_msg = _redact_secret(str(err_r), map_key)
                        hard_stop = stop_r
                    else:
                        recent_rows = rows_r
                        if pause_s > 0:
                            time.sleep(pause_s)

                redacted_uri = sanitize_uri(
                    f"{FIRMS_API_BASE}/[REDACTED]/{product}/{bbox_str}/5/{start_recent}"
                )
                if ok_all:
                    base_daily_cnt: dict[str, int] = {}
                    base_daily_frp: dict[str, float] = {}
                    for ad, _, _, frp in base_rows:
                        base_daily_cnt[ad] = base_daily_cnt.get(ad, 0) + 1
                        base_daily_frp[ad] = round(base_daily_frp.get(ad, 0.0) + frp, 3)
                    rec_daily_cnt: dict[str, int] = {}
                    rec_daily_frp: dict[str, float] = {}
                    for ad, _, _, frp in recent_rows:
                        rec_daily_cnt[ad] = rec_daily_cnt.get(ad, 0) + 1
                        rec_daily_frp[ad] = round(rec_daily_frp.get(ad, 0.0) + frp, 3)
                    flare_cells, novel_cnt, excess_z = _compute_firms_novelty_from_rows(
                        base_rows, recent_rows
                    )
                    payload: dict[str, Any] = {
                        "source": "nasa_firms_viirs_snpp_sp",
                        "redacted_uri": redacted_uri,
                        "event_id": eid,
                        "t0_utc": t0.isoformat(),
                        "backfill_mode": BACKFILL_MODE_WARMUP,
                        "fetched_at": datetime.now(UTC).isoformat(),
                        "status": "OBSERVED",
                        "error": None,
                        "baseline_days": 30,
                        "baseline_count": len(base_rows),
                        "recent_count": len(recent_rows),
                        "baseline_frp_sum": round(sum(x[3] for x in base_rows), 3),
                        "recent_frp_sum": round(sum(x[3] for x in recent_rows), 3),
                        "baseline_daily_counts": dict(sorted(base_daily_cnt.items())),
                        "recent_daily_counts": dict(sorted(rec_daily_cnt.items())),
                        "baseline_daily_frp": dict(sorted(base_daily_frp.items())),
                        "recent_daily_frp": dict(sorted(rec_daily_frp.items())),
                        "flare_mask_cells": flare_cells,
                        "novel_hotspot_h3_count": novel_cnt,
                        "flare_masked_frp_excess_z": excess_z,
                    }
                    (firms_dir / f"{eid}.json").write_text(
                        json.dumps(payload, indent=2), encoding="utf-8"
                    )
                    existing_payloads[eid] = payload
                    newly_recovered += 1
                else:
                    _bump_err(err_msg or "unknown_error")
                    if hard_stop:
                        stopped_reason = err_msg or "hard_stop"
                        break

    # Build novelty scores across all observed events.
    raw_novelty: dict[str, float] = {}
    novelty_by_event: dict[str, dict[str, float | None]] = {}
    for eid in sorted(by_id):
        pl = existing_payloads.get(eid) or {}
        if pl.get("status") != "OBSERVED":
            novelty_by_event[eid] = {
                "novel_hotspot_h3_log": None,
                "novel_hotspot_rank_pct": None,
            }
            continue
        nv_raw = _opt_finite(pl.get("novel_hotspot_h3_count"))
        if nv_raw is None:
            novelty_by_event[eid] = {
                "novel_hotspot_h3_log": None,
                "novel_hotspot_rank_pct": None,
            }
        else:
            raw_novelty[eid] = max(0.0, nv_raw)
            novelty_by_event[eid] = {
                "novel_hotspot_h3_log": round(math.log1p(max(0.0, nv_raw)), 6),
                "novel_hotspot_rank_pct": None,
            }

    if raw_novelty:
        vals_arr = np.asarray(list(raw_novelty.values()), dtype=np.float64)
        n_val = float(vals_arr.size)
        for eid, val in raw_novelty.items():
            # Mid-rank percentile in [0, 1].
            less = float(np.sum(vals_arr < val))
            equal = float(np.sum(vals_arr == val))
            rank_pct = (less + 0.5 * equal) / n_val
            novelty_by_event[eid]["novel_hotspot_rank_pct"] = round(rank_pct, 6)

    observed_after = observed_before + newly_recovered
    still_missing = len(by_id) - observed_after
    return {
        "total_events": len(by_id),
        "observed_before": observed_before,
        "missing_attempted": len(missing_ids),
        "observed": observed_after,
        "still_missing": still_missing,
        "newly_recovered": newly_recovered,
        "stopped_reason": stopped_reason,
        "errors_summary": errors_summary,
        "novelty_by_event": novelty_by_event,
    }


def compute_sar_tail_contrast(
    vv_db_grid: NDArray[np.floating[Any]] | Sequence[Sequence[float]],
    *,
    water_mask: NDArray[np.bool_] | Sequence[Sequence[bool]] | None = None,
) -> dict[str, float | None]:
    """Compute open-water SAR VV dB tail-contrast metrics (sensitive to sparse steel targets).

    A single 200 m steel tanker barely shifts ``vv_mean_db`` over a wide basin,
    but sharply elevates ``vv_tail_contrast_db = vv_p99_db - vv_p50_db`` and kurtosis.
    """
    arr = np.asarray(vv_db_grid, dtype=np.float64)
    if water_mask is not None:
        mask = np.asarray(water_mask, dtype=bool)
        if mask.shape != arr.shape:
            raise ValueError(
                f"water_mask shape {mask.shape} does not match vv_db_grid shape {arr.shape}"
            )
        pixels = arr[mask]
    else:
        pixels = arr.ravel()

    finite = pixels[np.isfinite(pixels)]
    if finite.size == 0:
        return {
            "vv_mean_db": None,
            "vv_std_db": None,
            "vv_p50_db": None,
            "vv_p90_db": None,
            "vv_p95_db": None,
            "vv_p99_db": None,
            "vv_tail_contrast_db": None,
            "vv_kurtosis": None,
        }

    mean_v = float(np.mean(finite))
    std_v = float(np.std(finite))
    p50, p90, p95, p99 = (float(x) for x in np.percentile(finite, [50.0, 90.0, 95.0, 99.0]))
    tail_contrast = p99 - p50
    kurt: float | None = None
    if std_v > 1e-12:
        z = (finite - mean_v) / std_v
        kurt = round(float(np.mean(z**4) - 3.0), 6)
    return {
        "vv_mean_db": round(mean_v, 6),
        "vv_std_db": round(std_v, 6),
        "vv_p50_db": round(p50, 6),
        "vv_p90_db": round(p90, 6),
        "vv_p95_db": round(p95, 6),
        "vv_p99_db": round(p99, 6),
        "vv_tail_contrast_db": round(tail_contrast, 6),
        "vv_kurtosis": kurt,
    }


def _parse_s1_tail_response(
    payload: Mapping[str, Any],
    *,
    aoi_id: str,
    fetched_at: str,
    scene_orbit_index: Mapping[str, tuple[str, int | None]] | None = None,
    backfill_mode: str = BACKFILL_MODE_WARMUP,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for item in payload.get("data") or []:
        if not isinstance(item, Mapping):
            continue
        interval = item.get("interval") or {}
        dt_from = str(interval.get("from") or "")
        date_key = dt_from[:10]
        bands = ((item.get("outputs") or {}).get("data") or {}).get("bands") or {}
        vv_stats = (bands.get("B0") or {}).get("stats") or {}
        vh_stats = (bands.get("B1") or {}).get("stats") or {}
        sample_cnt = int(vv_stats.get("sampleCount") or 0)
        no_data = int(vv_stats.get("noDataCount") or 0)
        if sample_cnt <= no_data or vv_stats.get("mean") is None:
            continue
        orbit_state, rel_orbit = (
            scene_orbit_index.get(date_key, ("unknown", None))
            if scene_orbit_index
            else ("unknown", None)
        )
        vv_pct = vv_stats.get("percentiles") or {}
        p50 = float(vv_pct.get("50.0", vv_stats["mean"]))
        p90 = float(vv_pct.get("90.0", p50))
        p95 = float(vv_pct.get("95.0", p90))
        p99 = float(vv_pct.get("99.0", p95))
        rows.append(
            {
                "aoi_id": aoi_id,
                "event_time": dt_from,
                "ingested_at": fetched_at,
                "orbit_state": orbit_state,
                "relative_orbit": int(rel_orbit) if rel_orbit is not None else -1,
                "orbit_key": (
                    f"{orbit_state}:{int(rel_orbit)}"
                    if orbit_state != "unknown" and rel_orbit is not None
                    else "unknown"
                ),
                "vv_mean_db": round(float(vv_stats["mean"]), 4),
                "vv_std_db": round(float(vv_stats.get("stDev") or 0.0), 4),
                "vv_p50_db": round(p50, 4),
                "vv_p90_db": round(p90, 4),
                "vv_p95_db": round(p95, 4),
                "vv_p99_db": round(p99, 4),
                "vv_tail_contrast_db": round(p99 - p50, 4),
                "vh_mean_db": round(float(vh_stats.get("mean") or -30.0), 4),
                "valid_pixels": max(0, sample_cnt - no_data),
                "backfill_mode": backfill_mode,
            }
        )
    return rows


def fetch_s1_tail_statistics(
    aoi_id: str,
    bbox: Sequence[float],
    t_start: datetime,
    t_end: datetime,
    *,
    access_token: str,
    scenes: Sequence[Mapping[str, Any]] | None = None,
    timeout_s: float = 25.0,
    backfill_mode: str = BACKFILL_MODE_WARMUP,
) -> tuple[str, list[dict[str, Any]]]:
    """Request matched-orbit Sentinel-1 ``p50/p90/p95/p99`` dB stats via CDSE Statistical API.

    Never mixes ascending vs descending orbits. Stops cleanly on HTTP ``429`` (``DEGRADED``).
    """
    if not access_token:
        return "AUTH_MISSING", []
    if len(bbox) != 4:
        return "INVALID_BBOX", []
    if cb_is_open("cdse_stat_tail"):
        return "CIRCUIT_OPEN", []

    s_u = t_start.astimezone(UTC) if t_start.tzinfo else t_start.replace(tzinfo=UTC)
    e_u = t_end.astimezone(UTC) if t_end.tzinfo else t_end.replace(tzinfo=UTC)

    orbit_idx: dict[str, tuple[str, int | None]] = {}
    for sc in scenes or []:
        dk = str(sc.get("datetime") or "")[:10]
        if dk:
            ro = sc.get("relative_orbit")
            orbit_idx[dk] = (
                str(sc.get("orbit_state") or "unknown").lower(),
                int(ro) if isinstance(ro, (int, float)) else None,
            )

    body = {
        "input": {
            "bounds": {
                "bbox": [float(x) for x in bbox],
                "properties": {"crs": "http://www.opengis.net/def/crs/OGC/1.3/CRS84"},
            },
            "data": [
                {
                    "type": "sentinel-1-grd",
                    "dataFilter": {"acquisitionMode": "IW", "polarization": "DV"},
                }
            ],
        },
        "aggregation": {
            "timeRange": {
                "from": s_u.strftime("%Y-%m-%dT00:00:00Z"),
                "to": e_u.strftime("%Y-%m-%dT23:59:59Z"),
            },
            "aggregationInterval": {"of": "P1D"},
            "resx": 0.005,
            "resy": 0.005,
            "evalscript": _S1_DB_EVALSCRIPT,
        },
        "calculations": {
            "default": {"statistics": {"default": {"percentiles": {"k": [50, 90, 95, 99]}}}}
        },
    }
    fetched_at = datetime.now(UTC).isoformat()
    try:
        resp = httpx.post(
            CDSE_STATISTICS_URL,
            json=body,
            headers={
                "Authorization": f"Bearer {access_token}",
                "Content-Type": "application/json",
                "User-Agent": USER_AGENT,
            },
            timeout=timeout_s,
        )
        if resp.status_code in (401, 403):
            cb_record_fail("cdse_stat_tail")
            return "AUTH_INVALID", []
        if resp.status_code == 429:
            cb_record_fail("cdse_stat_tail", cooldown_s=600.0)
            return "DEGRADED", []
        resp.raise_for_status()
        rows = _parse_s1_tail_response(
            resp.json() or {},
            aoi_id=aoi_id,
            fetched_at=fetched_at,
            scene_orbit_index=orbit_idx,
            backfill_mode=backfill_mode,
        )
        cb_record_ok("cdse_stat_tail")
        return "OK", rows
    except Exception:
        cb_record_fail("cdse_stat_tail")
        return "DEGRADED", []


def probe_s1_tail_theater_centers(
    *,
    max_aois: int = 6,
    days_back: int = 14,
    out_path: Path = DEFAULT_S1_TAIL_PROBE_PATH,
    timeout_s: float = 25.0,
) -> dict[str, Any]:
    """Run a quota-safe live Sentinel-1 tail-contrast probe across the 6 theater centers."""
    load_dotenv_if_present()
    tok_status, token = get_cdse_access_token(timeout_s=timeout_s)
    end_dt = datetime.now(UTC)
    start_dt = end_dt - timedelta(days=days_back)

    result: dict[str, Any] = {
        "source": "cdse_sentinel1_statistical_tail",
        "fetched_at": end_dt.isoformat(),
        "backfill_mode": BACKFILL_MODE_WARMUP,
        "window_start": start_dt.strftime("%Y-%m-%d"),
        "window_end": end_dt.strftime("%Y-%m-%d"),
        "auth_status": tok_status,
        "status": tok_status,
        "aois_queried": 0,
        "total_stat_rows": 0,
        "by_theater": {},
        "rows": [],
    }
    if tok_status != "OK" or not token:
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
        return result

    all_rows: list[dict[str, Any]] = []
    overall = "OK"
    for theater, bbox in list(THEATER_CENTER_BBOXES.items())[:max_aois]:
        stac = query_cdse_sentinel1_scenes(
            list(bbox), start_dt, end_dt, rhetoric_score=1.0, min_rhetoric=0.0, limit=20
        )
        scenes = list(stac.get("scenes") or [])
        if stac.get("status") == "DEGRADED":
            overall = "DEGRADED"
            result["by_theater"][theater] = {
                "stac_status": "DEGRADED",
                "stat_status": "SKIPPED",
                "scenes": 0,
                "stat_rows": 0,
            }
            break
        stat_st, rows = fetch_s1_tail_statistics(
            theater, bbox, start_dt, end_dt, access_token=token, scenes=scenes, timeout_s=timeout_s
        )
        result["aois_queried"] += 1
        orbits = sorted({str(r["orbit_key"]) for r in rows if r.get("orbit_key") != "unknown"})
        tail_vals = [float(r["vv_tail_contrast_db"]) for r in rows]
        result["by_theater"][theater] = {
            "stac_status": stac.get("status"),
            "stat_status": stat_st,
            "scenes": len(scenes),
            "stat_rows": len(rows),
            "matched_orbits": orbits,
            "mean_tail_contrast_db": (
                round(float(np.mean(np.asarray(tail_vals, dtype=np.float64))), 4)
                if tail_vals
                else None
            ),
        }
        all_rows.extend(rows)
        if stat_st in ("AUTH_INVALID", "DEGRADED"):
            overall = stat_st
            break

    result["status"] = overall
    result["total_stat_rows"] = len(all_rows)
    result["rows"] = all_rows
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(json.dumps(result, indent=2), encoding="utf-8")
    return result


def probe_nga_msi_warnings(
    *,
    bronze_store: BronzeV4Store | None = None,
    timeout_s: float = 10.0,
) -> dict[str, Any]:
    """Single polite GET probe to NGA MSI broadcast navigational warnings (no retry storm)."""
    fetched_at = datetime.now(UTC)
    try:
        resp = httpx.get(
            NGA_MSI_WARNINGS_URL,
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
            follow_redirects=False,
        )
    except Exception as exc:
        return {
            "status": "UNAVAILABLE",
            "http_status": None,
            "fetched_at": fetched_at.isoformat(),
            "error": type(exc).__name__,
            "warning_count": 0,
            "warnings": [],
            "artifact_id": None,
        }

    code = int(resp.status_code)
    if code != 200:
        return {
            "status": "UNAVAILABLE",
            "http_status": code,
            "fetched_at": fetched_at.isoformat(),
            "error": f"http_{code}",
            "warning_count": 0,
            "warnings": [],
            "artifact_id": None,
        }

    raw_bytes = resp.content
    try:
        data = resp.json()
    except ValueError:
        return {
            "status": "UNAVAILABLE",
            "http_status": code,
            "fetched_at": fetched_at.isoformat(),
            "error": "invalid_json",
            "warning_count": 0,
            "warnings": [],
            "artifact_id": None,
        }

    warnings: list[dict[str, Any]] = []
    if isinstance(data, Mapping):
        raw_list = data.get("broadcast-warn") or data.get("warnings") or []
        if isinstance(raw_list, list):
            warnings = [w for w in raw_list if isinstance(w, dict)]
    elif isinstance(data, list):
        warnings = [w for w in data if isinstance(w, dict)]

    artifact_id: str | None = None
    if bronze_store is not None:
        ref, _ = bronze_store.put_bytes(
            raw_bytes,
            source_id="nga_msi_broadcast_warn",
            uri=sanitize_uri(NGA_MSI_WARNINGS_URL),
            content_type="application/json",
            fetched_at_utc=fetched_at,
            backfill_mode=BackfillMode.RETROSPECTIVE_WARMUP,
        )
        artifact_id = ref.artifact_id

    return {
        "status": "OK",
        "http_status": code,
        "fetched_at": fetched_at.isoformat(),
        "error": None,
        "warning_count": len(warnings),
        "warnings": warnings,
        "artifact_id": artifact_id,
    }


def fetch_wikimedia_pageviews_bulk(
    cache_dir: Path = DEFAULT_WIKI_CACHE_DIR,
    *,
    start_date: str = "20200101",
    end_date: str = "20261229",
    timeout_s: float = 15.0,
    pause_s: float = 0.15,
) -> dict[str, Any]:
    """Fetch & permanently cache Wikimedia daily pageviews and compute causal ``t - 1`` z30.

    Uses descriptive User-Agent, caches each article JSON under ``cache_dir``, stops
    cleanly on HTTP ``429``, and computes strictly causal ``wiki_burst_z30`` on
    ``log1p(sum_views)`` per ``(theater, YYYY-MM-DD)`` using ``obs_date < date``.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

    article_series: dict[str, dict[str, int]] = {}
    article_status: dict[str, str] = {}
    fetched_live = 0
    cache_hits = 0
    stopped_reason: str | None = None

    with httpx.Client(timeout=timeout_s, headers=headers, follow_redirects=True) as client:
        for articles in CURATED_WIKI_ARTICLES.values():
            for title in articles:
                if title in article_series:
                    continue
                cpath = cache_dir / f"{title}.json"
                if cpath.exists():
                    try:
                        cached = json.loads(cpath.read_text(encoding="utf-8"))
                        if isinstance(cached, Mapping) and isinstance(cached.get("items"), list):
                            cmap: dict[str, int] = {}
                            for it in cached["items"]:
                                ts = str(it.get("timestamp") or "")
                                if len(ts) >= 8:
                                    iso_d = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
                                    cmap[iso_d] = int(it.get("views") or 0)
                            article_series[title] = cmap
                            article_status[title] = "CACHED"
                            cache_hits += 1
                            continue
                    except Exception:
                        pass

                if stopped_reason is not None:
                    article_status[title] = f"SKIPPED:{stopped_reason}"
                    continue

                url = f"{WIKIMEDIA_PAGEVIEWS_BASE}/{title}/daily/{start_date}/{end_date}"
                try:
                    resp = client.get(url)
                    if resp.status_code == 429:
                        stopped_reason = "http_429"
                        article_status[title] = "DEGRADED:http_429"
                        continue
                    if resp.status_code != 200:
                        article_status[title] = f"MISSING:http_{resp.status_code}"
                        continue
                    payload = resp.json()
                    items = payload.get("items") if isinstance(payload, Mapping) else None
                    if not isinstance(items, list):
                        article_status[title] = "MISSING:invalid_payload"
                        continue
                    save_obj = {
                        "source": "wikimedia_pageviews_rest_v1",
                        "article": title,
                        "start_date": start_date,
                        "end_date": end_date,
                        "backfill_mode": BACKFILL_MODE_WARMUP,
                        "fetched_at": datetime.now(UTC).isoformat(),
                        "items": items,
                    }
                    cpath.write_text(json.dumps(save_obj), encoding="utf-8")
                    cmap = {}
                    for it in items:
                        ts = str(it.get("timestamp") or "")
                        if len(ts) >= 8:
                            iso_d = f"{ts[:4]}-{ts[4:6]}-{ts[6:8]}"
                            cmap[iso_d] = int(it.get("views") or 0)
                    article_series[title] = cmap
                    article_status[title] = "OBSERVED"
                    fetched_live += 1
                    if pause_s > 0:
                        time.sleep(pause_s)
                except Exception as exc:
                    article_status[title] = f"ERROR:{type(exc).__name__}"

    # Aggregate daily sum per theater and compute strictly causal t-1 wiki_burst_z30.
    features_by_theater_date: dict[tuple[str, str], dict[str, float | None]] = {}
    theater_coverage: dict[str, int] = {}

    for theater, articles in CURATED_WIKI_ARTICLES.items():
        all_dates: set[str] = set()
        for title in articles:
            all_dates.update(article_series.get(title, {}).keys())
        dates_sorted = sorted(all_dates)
        if not dates_sorted:
            theater_coverage[theater] = 0
            continue

        sums: list[float] = []
        log_sums: list[float] = []
        for od in dates_sorted:
            total_v = sum(article_series.get(t, {}).get(od, 0) for t in articles)
            sums.append(float(total_v))
            log_sums.append(math.log1p(float(total_v)))

        theater_coverage[theater] = len(dates_sorted)
        for target_d in dates_sorted:
            cutoff_iso = _shift_iso_date(target_d, 1)
            idx = bisect.bisect_right(dates_sorted, cutoff_iso) - 1
            if idx < 0:
                features_by_theater_date[(theater, target_d)] = {
                    "wiki_views_lag1": None,
                    "wiki_burst_z30": None,
                }
                continue
            z30: float | None = None
            if idx >= 10:
                hist = np.asarray(log_sums[max(0, idx - 30) : idx], dtype=np.float64)
                sd = float(np.std(hist, ddof=1))
                if math.isfinite(sd) and sd > 1e-12:
                    mu = float(np.mean(hist))
                    z_val = (log_sums[idx] - mu) / sd
                    if math.isfinite(z_val):
                        z30 = round(z_val, 6)
            features_by_theater_date[(theater, target_d)] = {
                "wiki_views_lag1": sums[idx],
                "wiki_burst_z30": z30,
            }

    return {
        "status": "DEGRADED" if stopped_reason else "OK",
        "stopped_reason": stopped_reason,
        "articles_total": sum(len(v) for v in CURATED_WIKI_ARTICLES.values()),
        "articles_ok": len(article_series),
        "fetched_live": fetched_live,
        "cache_hits": cache_hits,
        "article_status": article_status,
        "theater_day_counts": theater_coverage,
        "features_by_theater_date": features_by_theater_date,
    }


def compute_causal_theater_stochastics(
    theater_rows: Sequence[Mapping[str, Any]],
    *,
    hazard_lambda: float = 45.0,
    hawkes_halflife_days: float = 4.0,
) -> list[dict[str, float]]:
    """Run strictly forward-only BOCPD, Hawkes proxy, and 5-state EscalationHMM on one theater.

    Expects chronologically ordered daily rows ``0..T-1`` (never peeks ahead).
    Emits ``bocpd_cp_prob``, ``hawkes_intensity_proxy``, and
    ``hmm_p_escalated = P(S2_SHAPING_EW_ISR) + P(S3_IMMINENT_EXECUTION)``.
    """
    if not theater_rows:
        return []
    if hawkes_halflife_days <= 0.0:
        raise ValueError(f"hawkes_halflife_days must be > 0, got {hawkes_halflife_days}")

    bocpd_gold = NormalInverseGammaBOCPD(
        hazard_lambda=hazard_lambda, mu0=0.0, kappa0=0.5, alpha0=1.5, beta0=1.5, short_k=3
    )
    bocpd_brent = NormalInverseGammaBOCPD(
        hazard_lambda=hazard_lambda, mu0=0.0, kappa0=0.5, alpha0=1.5, beta0=1.5, short_k=3
    )
    bocpd_cnt = GammaPoissonBOCPD(
        hazard_lambda=hazard_lambda, alpha0=1.0, beta0=0.5, short_k=3
    )
    hmm = default_prior_hmm(
        feature_names=(
            "logistics_score",
            "isr_ew_score",
            "kinetic_score",
            "deescalation_score",
            "anomaly_count_z",
        )
    )

    # Extract causal observation streams.
    gold_stream: list[float | None] = []
    brent_stream: list[float | None] = []
    cnt_stream: list[float | None] = []
    hmm_obs: list[dict[str, float | None]] = []

    for r in theater_rows:
        g_z = _opt_finite(r.get("neg_goldstein_z30"))
        b_z = _opt_finite(r.get("brent_wti_z60"))
        c_v = _opt_finite(r.get("event_count"))
        mcr = _opt_finite(r.get("material_conflict_ratio"))
        wiki_z = _opt_finite(r.get("wiki_burst_z30"))
        bgp_z = _opt_finite(r.get("bgp_pfx_drop_z30"))

        gold_stream.append(g_z)
        brent_stream.append(b_z)
        cnt_stream.append(max(0.0, c_v) if c_v is not None else None)

        # Map available orthogonal physical/OSINT indicators onto HMM canonical channels;
        # missing channels remain None so HMM marginalizes them with likelihood factor 1.0.
        logistics = max(0.0, min(1.0, 0.5 + 0.25 * b_z)) if b_z is not None else None
        ew_raw = bgp_z if bgp_z is not None else wiki_z
        isr_ew: float | None = (
            max(0.0, min(1.0, 0.5 + 0.25 * ew_raw)) if ew_raw is not None else None
        )
        kinetic = max(0.0, min(1.0, mcr)) if mcr is not None else None
        deesc = max(0.0, min(1.0, 0.5 - 0.25 * g_z)) if g_z is not None else None
        hmm_obs.append(
            {
                "logistics_score": logistics,
                "isr_ew_score": isr_ew,
                "kinetic_score": kinetic,
                "deescalation_score": deesc,
                "anomaly_count_z": g_z,
            }
        )

    res_gold = bocpd_gold.run(gold_stream)
    res_brent = bocpd_brent.run(brent_stream)
    res_cnt = bocpd_cnt.run(cnt_stream)
    hmm_res = hmm.forward(hmm_obs)

    decay = math.exp(-math.log(2.0) / hawkes_halflife_days)
    hawkes_intensity = 0.0
    out: list[dict[str, float]] = []

    for t in range(len(theater_rows)):
        cp_g = float(res_gold.cp_prob_short[t])
        cp_b = float(res_brent.cp_prob_short[t])
        cp_c = float(res_cnt.cp_prob_short[t])
        cp_max = max(cp_g, cp_b, cp_c)

        g_t = gold_stream[t]
        k_t = hmm_obs[t]["kinetic_score"]
        shock_t = (max(0.0, g_t) * 0.5 if g_t is not None else 0.0) + (
            k_t if k_t is not None else 0.0
        )
        hawkes_intensity = decay * hawkes_intensity + shock_t

        probs_t = hmm_res.state_probs_seq[t]
        p_s2 = float(probs_t[2])
        p_s3 = float(probs_t[3])
        out.append(
            {
                "bocpd_cp_prob": round(cp_max, 6),
                "bocpd_cp_goldstein": round(cp_g, 6),
                "bocpd_cp_brent": round(cp_b, 6),
                "bocpd_cp_count": round(cp_c, 6),
                "hawkes_intensity_proxy": round(hawkes_intensity, 6),
                "hmm_p_escalated": round(min(1.0, max(0.0, p_s2 + p_s3)), 6),
            }
        )
    return out


__all__ = [
    "CURATED_WIKI_ARTICLES",
    "THEATER_CENTER_BBOXES",
    "compute_causal_theater_stochastics",
    "compute_daily_cross_asset_features",
    "compute_gdelt_cameo_daily_features",
    "compute_sar_tail_contrast",
    "fetch_s1_tail_statistics",
    "fetch_wikimedia_pageviews_bulk",
    "probe_nga_msi_warnings",
    "probe_s1_tail_theater_centers",
    "retry_missing_firms_and_score_novelty",
]
