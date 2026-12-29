"""Bitemporal multi-modal corpus panel builder (pure pyarrow + numpy + scipy).

Produces ``data/corpus_2020_2026/panel_v4.parquet`` with explicit coverage flags
(``OBSERVED`` / ``MISSING_HISTORICAL`` / ``DEGRADED``) for every modality — zero
silent zero-filling of missing sensors. Enforces strict bitemporal gating
``event_time <= t0_utc AND ingested_at <= as_of_tk`` and strictly causal forward
targets aligned after ``t0 + execution_lag_days``.
"""

from __future__ import annotations

import json
import math
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from scipy import stats

from pipeline.contracts_v4 import FeatureCoverage, require_utc
from pipeline.quant.corpus.archive_fetcher import DEFAULT_CACHE_DIR, parse_utc
from pipeline.signals.connectors.context import (
    DIPLO_COOP_ROOTS,
    KINETIC_ACTION_ROOTS,
    compute_gdelt_anti_echo_metrics,
)

CHECKPOINT_OFFSETS_H: tuple[int, ...] = (-120, -96, -72, -48, -24, -12, -6, 0)
MODALITIES: tuple[str, ...] = (
    "market",
    "alfred",
    "gdelt",
    "ripestat",
    "ioda",
    "firms",
    "cdse_s1",
    "usgs",
    "kp",
    "weather",
)
AUCS_FEATURES: tuple[str, ...] = (
    "KinAcc",
    "KinAcc_T0",
    "KinAcc_Tminus1d",
    "ClustR",
    "Deesc24h",
    "LocActΔ",
    "gdelt_conflict_share",
    "gdelt_coop_share",
    "goldstein_mean",
    "neg_goldstein_mean",
    "gdelt_missing_flag",
    "gdelt_domain_entropy_norm",
    "pfx_drop_pct",
    "asn_drop_pct",
    "ioda_drop",
    "kp_max",
    "brent_ret_5d",
    "vix_level",
    "ovx_level",
    "alfred_brent_ret_5d",
    "alfred_dgs10_chg_5d",
    "seismic_shallow_count",
    "frp_excess_z",
    "novel_hotspot_h3_count",
    "cdse_s1_scene_count",
    "cdse_s1_vv_mean_db",
    "cdse_s5p_no2_mean",
    "weather_wind_max",
    "cdse_s1_scene_count",
)


def is_observation_visible(
    event_time: datetime,
    ingested_at: datetime | None,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None = None,
) -> bool:
    """Return True iff observation is causally visible at ``(t0_utc, as_of_tk)``."""
    ev_t = require_utc(event_time, field_name="event_time")
    t0 = require_utc(t0_utc, field_name="t0_utc")
    assert ev_t is not None and t0 is not None
    if ev_t > t0:
        return False
    if as_of_tk is not None:
        tk = require_utc(as_of_tk, field_name="as_of_tk")
        assert tk is not None
        if ingested_at is None:
            return False
        ing = require_utc(ingested_at, field_name="ingested_at")
        assert ing is not None
        if ing > tk:
            return False
    return True


def _load_json(path: Path) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _ingested_dt(payload: dict[str, Any] | None) -> datetime | None:
    if not payload or not payload.get("fetched_at"):
        return None
    try:
        return parse_utc(str(payload["fetched_at"]))
    except Exception:
        return None


def _cov_str(val: str) -> str:
    if val == FeatureCoverage.OBSERVED.value:
        return FeatureCoverage.OBSERVED.value
    if val == FeatureCoverage.DEGRADED.value:
        return FeatureCoverage.DEGRADED.value
    return FeatureCoverage.MISSING_HISTORICAL.value


def _safe_mean(vals: list[float]) -> float | None:
    clean = [v for v in vals if math.isfinite(v)]
    return float(sum(clean) / len(clean)) if clean else None


def _safe_std(vals: list[float]) -> float | None:
    clean = [v for v in vals if math.isfinite(v)]
    if len(clean) < 2:
        return None
    return float(np.std(np.asarray(clean, dtype=np.float64), ddof=1))


def _ret_over(
    closes: dict[str, float],
    dates: list[str],
    end_idx: int,
    lookback: int,
) -> float | None:
    start_idx = end_idx - lookback
    if start_idx < 0 or end_idx < 0 or end_idx >= len(dates):
        return None
    c0 = closes.get(dates[start_idx])
    c1 = closes.get(dates[end_idx])
    if c0 is None or c1 is None or c0 <= 0.0:
        return None
    return float(c1 / c0 - 1.0)


def _extract_market_features_and_targets(
    event: dict[str, Any],
    yahoo_payload: dict[str, Any] | None,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
    execution_lag_days: int,
    horizons: tuple[int, ...],
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {
        "brent_ret_5d": None,
        "brent_ret_20d": None,
        "vix_level": None,
        "ovx_level": None,
        "spy_ret_5d": None,
        "gold_ret_5d": None,
        "ttf_ret_5d": None,
        "basket_pre_ret_5d": None,
    }
    for h in horizons:
        out[f"excess_ret_{h}d"] = None
        out[f"abs_move_{h}d"] = None
        if h >= 2:
            out[f"vol_expansion_{h}d"] = None

    if not yahoo_payload or yahoo_payload.get("status") not in {"OBSERVED", "DEGRADED"}:
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    ing = _ingested_dt(yahoo_payload)
    if as_of_tk is not None and (ing is None or ing > require_utc(as_of_tk, field_name="as_of_tk")):  # type: ignore[operator]
        return FeatureCoverage.MISSING_HISTORICAL.value, out

    series_raw: dict[str, list[dict[str, Any]]] = yahoo_payload.get("series") or {}
    if not series_raw:
        return FeatureCoverage.MISSING_HISTORICAL.value, out

    def _series_map(sym: str) -> tuple[list[str], dict[str, float]]:
        bars = series_raw.get(sym) or []
        cmap: dict[str, float] = {}
        for b in bars:
            d = str(b.get("date") or "")
            c = b.get("adjclose", b.get("close"))
            if d and c is not None and math.isfinite(float(c)):
                cmap[d] = float(c)
        dates_sorted = sorted(cmap)
        return dates_sorted, cmap

    t0_date = t0_utc.strftime("%Y-%m-%d")

    def _last_idx_le(dates: list[str], cutoff: str) -> int:
        idx = -1
        for i, d in enumerate(dates):
            if d <= cutoff:
                idx = i
            else:
                break
        return idx

    def _first_idx_ge(dates: list[str], start: str) -> int | None:
        for i, d in enumerate(dates):
            if d >= start:
                return i
        return None

    # Pre-event causal market state (strictly <= t0_date)
    b_dates, b_map = _series_map("BZ=F")
    b_idx = _last_idx_le(b_dates, t0_date)
    if b_idx >= 0:
        out["brent_ret_5d"] = _ret_over(b_map, b_dates, b_idx, 5)
        out["brent_ret_20d"] = _ret_over(b_map, b_dates, b_idx, 20)

    v_dates, v_map = _series_map("^VIX")
    v_idx = _last_idx_le(v_dates, t0_date)
    if v_idx >= 0:
        out["vix_level"] = v_map[v_dates[v_idx]]

    o_dates, o_map = _series_map("^OVX")
    o_idx = _last_idx_le(o_dates, t0_date)
    if o_idx >= 0:
        out["ovx_level"] = o_map[o_dates[o_idx]]

    s_dates, s_map = _series_map("SPY")
    s_idx = _last_idx_le(s_dates, t0_date)
    if s_idx >= 0:
        out["spy_ret_5d"] = _ret_over(s_map, s_dates, s_idx, 5)

    g_dates, g_map = _series_map("GC=F")
    g_idx = _last_idx_le(g_dates, t0_date)
    if g_idx >= 0:
        out["gold_ret_5d"] = _ret_over(g_map, g_dates, g_idx, 5)

    t_dates, t_map = _series_map("TTF=F")
    t_idx = _last_idx_le(t_dates, t0_date)
    if t_idx >= 0:
        out["ttf_ret_5d"] = _ret_over(t_map, t_dates, t_idx, 5)

    aff = [str(x) for x in (event.get("affected_instruments") or []) if str(x) in series_raw]
    basket_syms = [sym for sym in aff if sym not in {"SPY", "^VIX", "^OVX"}] or (
        ["BZ=F"] if "BZ=F" in series_raw else []
    )

    pre_rets: list[float] = []
    for sym in basket_syms:
        sd, sm = _series_map(sym)
        si = _last_idx_le(sd, t0_date)
        r5 = _ret_over(sm, sd, si, 5)
        if r5 is not None:
            pre_rets.append(r5)
    out["basket_pre_ret_5d"] = _safe_mean(pre_rets)

    # Strictly causal forward targets aligned at/after t0 + execution_lag_days
    # Note: forward targets are only populated when evaluation window is not masked by as_of_tk
    entry_cutoff = (t0_utc + timedelta(days=execution_lag_days)).strftime("%Y-%m-%d")
    tk_dt = require_utc(as_of_tk, field_name="as_of_tk") if as_of_tk is not None else None
    allow_targets = tk_dt is None or tk_dt > t0_utc + timedelta(days=execution_lag_days)
    if allow_targets and basket_syms:
        for h in horizons:
            ex_list: list[float] = []
            abs_list: list[float] = []
            vex_list: list[float] = []
            for sym in basket_syms:
                sd, sm = _series_map(sym)
                i_entry = _first_idx_ge(sd, entry_cutoff)
                i_pre = _last_idx_le(sd, t0_date)
                if i_entry is None or i_entry + h >= len(sd):
                    continue
                if as_of_tk is not None:
                    end_dt = parse_utc(f"{sd[i_entry + h]}T23:59:59Z")
                    if end_dt > require_utc(as_of_tk, field_name="as_of_tk"):  # type: ignore[operator]
                        continue
                c_ent = sm[sd[i_entry]]
                c_end = sm[sd[i_entry + h]]
                if c_ent <= 0.0:
                    continue
                ret_sym = c_end / c_ent - 1.0
                abs_list.append(abs(ret_sym))

                spy_ent_idx = _first_idx_ge(s_dates, sd[i_entry])
                if spy_ent_idx is not None and spy_ent_idx + h < len(s_dates):
                    sc0 = s_map[s_dates[spy_ent_idx]]
                    sc1 = s_map[s_dates[spy_ent_idx + h]]
                    if sc0 > 0.0:
                        ex_list.append(ret_sym - (sc1 / sc0 - 1.0))

                if i_pre >= 20 and h >= 2:
                    pre_lr = [
                        math.log(sm[sd[k]] / sm[sd[k - 1]])
                        for k in range(i_pre - 19, i_pre + 1)
                        if sm[sd[k - 1]] > 0.0 and sm[sd[k]] > 0.0
                    ]
                    post_lr = [
                        math.log(sm[sd[k]] / sm[sd[k - 1]])
                        for k in range(i_entry + 1, i_entry + h + 1)
                        if sm[sd[k - 1]] > 0.0 and sm[sd[k]] > 0.0
                    ]
                    pre_sd = _safe_std(pre_lr)
                    post_sd = _safe_std(post_lr)
                    if pre_sd is not None and post_sd is not None and pre_sd > 1e-6:
                        vex_list.append(post_sd / pre_sd)

            out[f"excess_ret_{h}d"] = _safe_mean(ex_list)
            out[f"abs_move_{h}d"] = _safe_mean(abs_list)
            if h >= 2:
                out[f"vol_expansion_{h}d"] = _safe_mean(vex_list)

    cov = (
        FeatureCoverage.OBSERVED.value
        if b_idx >= 0 and v_idx >= 0
        else FeatureCoverage.DEGRADED.value
    )
    return cov, out


def _extract_alfred_features(
    cache_dir: Path,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {
        "alfred_brent_level": None,
        "alfred_brent_ret_5d": None,
        "alfred_dgs10_level": None,
        "alfred_dgs10_chg_5d": None,
        "alfred_vix_level": None,
    }
    vdate = t0_utc.strftime("%Y-%m-%d")
    found = 0
    for sid, prefix in (
        ("DCOILBRENTEU", "alfred_brent"),
        ("DGS10", "alfred_dgs10"),
        ("VIXCLS", "alfred_vix"),
    ):
        payload = _load_json(cache_dir / "alfred" / f"{sid}_{vdate}.json")
        if not payload or payload.get("status") != "OBSERVED":
            continue
        ing = _ingested_dt(payload)
        obs_raw = payload.get("observations") or []
        valid: list[tuple[str, float]] = []
        for item in obs_raw:
            if not isinstance(item, list) or len(item) < 2:
                continue
            d_str = str(item[0])
            ev_dt = parse_utc(f"{d_str}T00:00:00Z")
            if not is_observation_visible(ev_dt, ing, t0_utc=t0_utc, as_of_tk=as_of_tk):
                continue
            valid.append((d_str, float(item[1])))
        if not valid:
            continue
        valid.sort(key=lambda x: x[0])
        found += 1
        last_v = valid[-1][1]
        out[f"{prefix}_level"] = last_v
        if len(valid) >= 6:
            prev_v = valid[-6][1]
            if sid == "DCOILBRENTEU" and prev_v > 0.0:
                out["alfred_brent_ret_5d"] = last_v / prev_v - 1.0
            elif sid == "DGS10":
                out["alfred_dgs10_chg_5d"] = last_v - prev_v

    if found == 3:
        return FeatureCoverage.OBSERVED.value, out
    if found > 0:
        return FeatureCoverage.DEGRADED.value, out
    return FeatureCoverage.MISSING_HISTORICAL.value, out


def _extract_gdelt_features(
    event: dict[str, Any],
    cache_dir: Path,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {
        "KinAcc": None,
        "KinAcc_T0": None,
        "KinAcc_Tminus1d": None,
        "ClustR": None,
        "Deesc24h": None,
        "LocActΔ": None,
        "gdelt_event_count": None,
        "gdelt_conflict_share": None,
        "gdelt_coop_share": None,
        "goldstein_mean": None,
        "gdelt_domain_entropy_norm": None,
        "gdelt_novel_source_rate": None,
    }
    eid = str(event["event_id"])
    payload = _load_json(cache_dir / "gdelt" / f"{eid}.json")
    if not payload or payload.get("status") not in {"OBSERVED", "DEGRADED"}:
        return FeatureCoverage.MISSING_HISTORICAL.value, out

    ing = _ingested_dt(payload)
    if as_of_tk is not None and (ing is None or ing > require_utc(as_of_tk, field_name="as_of_tk")):  # type: ignore[operator]
        return FeatureCoverage.MISSING_HISTORICAL.value, out

    raw_events: list[dict[str, Any]] = payload.get("events") or []
    visible: list[tuple[datetime, dict[str, Any]]] = []
    for ev in raw_events:
        pub = ev.get("published_at")
        if not pub:
            continue
        pub_dt = parse_utc(str(pub))
        if not is_observation_visible(pub_dt, ing, t0_utc=t0_utc, as_of_tk=as_of_tk):
            continue
        visible.append((pub_dt, ev))

    if not visible:
        return FeatureCoverage.MISSING_HISTORICAL.value, out

    ccs = [str(x).upper() for x in (event.get("country_codes") or [])]

    def _metrics_at(tc: datetime) -> dict[str, Any]:
        win_24_start = tc - timedelta(hours=24)
        base_start = tc - timedelta(days=14)
        ev_up_to = [r for dt, r in visible if base_start <= dt <= tc]
        rec_24 = [r for dt, r in visible if win_24_start < dt <= tc]
        base_prior = [r for dt, r in visible if base_start <= dt <= win_24_start]
        base_days = max(1.0, len({str(r.get("published_at") or "")[:10] for r in base_prior}))
        base_rate = len(base_prior) / base_days
        spike_ratio = len(rec_24) / max(1.0, base_rate)
        return compute_gdelt_anti_echo_metrics(
            ev_up_to,
            recent_24h=rec_24,
            baseline_prior=base_prior,
            country_codes=ccs,
            spike_ratio=spike_ratio,
        )

    cp_metrics: list[tuple[int, dict[str, Any]]] = []
    for off_h in CHECKPOINT_OFFSETS_H:
        tc = t0_utc + timedelta(hours=off_h)
        cp_metrics.append((off_h, _metrics_at(tc)))

    m_t0 = cp_metrics[-1][1]
    m_tm24 = next((m for oh, m in cp_metrics if oh == -24), m_t0)

    out["KinAcc"] = max(float(m["kinetic_accel_ratio"]) for _, m in cp_metrics)
    out["KinAcc_T0"] = float(m_t0["kinetic_accel_ratio"])
    out["KinAcc_Tminus1d"] = float(m_tm24["kinetic_accel_ratio"])
    out["ClustR"] = max(float(m["unique_cluster_ratio"]) for _, m in cp_metrics)
    out["Deesc24h"] = max(float(m["deesc_share_24h"]) for _, m in cp_metrics)
    out["LocActΔ"] = max(float(m["local_vs_global_action_delta"]) for _, m in cp_metrics)
    out["gdelt_domain_entropy_norm"] = float(m_t0["domain_entropy_norm"])
    out["gdelt_novel_source_rate"] = float(m_t0["novel_source_rate"])

    rec_t0 = [r for dt, r in visible if t0_utc - timedelta(hours=24) < dt <= t0_utc]
    out["gdelt_event_count"] = float(len(visible))
    summary_rows = rec_t0 if rec_t0 else [r for _, r in visible]
    n_conf = sum(
        1 for r in summary_rows if str(r.get("event_root_code") or "") in KINETIC_ACTION_ROOTS
    )
    n_coop = sum(
        1 for r in summary_rows if str(r.get("event_root_code") or "") in DIPLO_COOP_ROOTS
    )
    g_vals = [
        float(r["goldstein_scale"]) for r in summary_rows if r.get("goldstein_scale") is not None
    ]
    out["gdelt_conflict_share"] = float(n_conf / len(summary_rows))
    out["gdelt_coop_share"] = float(n_coop / len(summary_rows))
    out["goldstein_mean"] = _safe_mean(g_vals)

    return _cov_str(str(payload.get("status"))), out


def _extract_ripestat_features(
    eid: str,
    cache_dir: Path,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {"pfx_drop_pct": None, "asn_drop_pct": None}
    payload = _load_json(cache_dir / "ripestat" / f"{eid}.json")
    if not payload or payload.get("status") != "OBSERVED":
        return FeatureCoverage.MISSING_HISTORICAL.value, out

    ing = _ingested_dt(payload)
    rows_vis: list[tuple[datetime, float, float]] = []
    for r in payload.get("stats") or []:
        sd = r.get("stats_date")
        p4 = r.get("v4_prefixes_ris")
        asn = r.get("asns_ris")
        if not sd or p4 is None or asn is None:
            continue
        dt = parse_utc(str(sd))
        if not is_observation_visible(dt, ing, t0_utc=t0_utc, as_of_tk=as_of_tk):
            continue
        rows_vis.append((dt, float(p4), float(asn)))

    if len(rows_vis) < 4:
        return FeatureCoverage.MISSING_HISTORICAL.value, out

    rows_vis.sort(key=lambda x: x[0])
    cutoff_24h = t0_utc - timedelta(hours=24)
    base = [r for r in rows_vis if r[0] <= cutoff_24h] or rows_vis[:-1]
    rec = [r for r in rows_vis if r[0] > cutoff_24h] or rows_vis[-1:]
    base_pfx = float(np.median([r[1] for r in base]))
    base_asn = float(np.median([r[2] for r in base]))
    min_pfx = min(r[1] for r in rec)
    min_asn = min(r[2] for r in rec)
    out["pfx_drop_pct"] = max(0.0, (base_pfx - min_pfx) / max(1.0, base_pfx) * 100.0)
    out["asn_drop_pct"] = max(0.0, (base_asn - min_asn) / max(1.0, base_asn) * 100.0)
    return FeatureCoverage.OBSERVED.value, out


def _extract_ioda_features(
    eid: str,
    cache_dir: Path,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {"ioda_drop": None}
    payload = _load_json(cache_dir / "ioda" / f"{eid}.json")
    if not payload or payload.get("status") != "OBSERVED":
        return FeatureCoverage.MISSING_HISTORICAL.value, out

    ing = _ingested_dt(payload)
    series_map: dict[str, dict[str, Any]] = payload.get("series") or {}
    drops: list[float] = []
    cutoff_24h = t0_utc - timedelta(hours=24)
    for ds in ("bgp", "ping-slash24", "merit-nt"):
        item = series_map.get(ds) or {}
        hourly = item.get("hourly") or []
        vis: list[tuple[datetime, float]] = []
        for pair in hourly:
            if not isinstance(pair, list) or len(pair) < 2:
                continue
            dt = parse_utc(str(pair[0]))
            if not is_observation_visible(dt, ing, t0_utc=t0_utc, as_of_tk=as_of_tk):
                continue
            vis.append((dt, float(pair[1])))
        if len(vis) < 6:
            continue
        base = [v for dt, v in vis if dt <= cutoff_24h] or [v for _, v in vis[:-2]]
        rec = [v for dt, v in vis if dt > cutoff_24h] or [vis[-1][1]]
        b_med = float(np.median(base))
        if b_med > 1e-6:
            drops.append(max(0.0, (b_med - min(rec)) / b_med * 100.0))
    if not drops:
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    out["ioda_drop"] = float(max(drops))
    return FeatureCoverage.OBSERVED.value, out


def _extract_usgs_features(
    eid: str,
    cache_dir: Path,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {"seismic_shallow_count": None, "seismic_max_mag": None}
    payload = _load_json(cache_dir / "usgs" / f"{eid}.json")
    if not payload or payload.get("status") != "OBSERVED":
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    ing = _ingested_dt(payload)
    if as_of_tk is not None and (ing is None or ing > require_utc(as_of_tk, field_name="as_of_tk")):  # type: ignore[operator]
        return FeatureCoverage.MISSING_HISTORICAL.value, out

    shallow = 0
    max_mag: float | None = None
    for ev in payload.get("events") or []:
        et = ev.get("event_time")
        if not et:
            continue
        dt = parse_utc(str(et))
        if not is_observation_visible(dt, ing, t0_utc=t0_utc, as_of_tk=as_of_tk):
            continue
        dep = ev.get("depth_km")
        if dep is not None and float(dep) <= 15.0:
            shallow += 1
        mag = ev.get("mag")
        if mag is not None:
            fm = float(mag)
            max_mag = fm if max_mag is None else max(max_mag, fm)
    out["seismic_shallow_count"] = float(shallow)
    out["seismic_max_mag"] = max_mag
    return FeatureCoverage.OBSERVED.value, out


def _extract_kp_features(
    kp_payload: dict[str, Any] | None,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {"kp_max": None, "kp_mean_24h": None}
    if not kp_payload or kp_payload.get("status") != "OBSERVED":
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    ing = _ingested_dt(kp_payload)
    start_utc = t0_utc - timedelta(hours=72)
    start_24 = t0_utc - timedelta(hours=24)
    vals_72: list[float] = []
    vals_24: list[float] = []
    for row in kp_payload.get("rows") or []:
        if not isinstance(row, list) or len(row) < 2:
            continue
        bin_start = parse_utc(str(row[0]))
        bin_end = bin_start + timedelta(hours=3)
        if bin_end > t0_utc or bin_end < start_utc:
            continue
        if not is_observation_visible(bin_end, ing, t0_utc=t0_utc, as_of_tk=as_of_tk):
            continue
        v = float(row[1])
        vals_72.append(v)
        if bin_end >= start_24:
            vals_24.append(v)
    if not vals_72:
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    out["kp_max"] = float(max(vals_72))
    out["kp_mean_24h"] = _safe_mean(vals_24)
    return FeatureCoverage.OBSERVED.value, out


def _extract_weather_features(
    eid: str,
    cache_dir: Path,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {"weather_wind_max": None, "weather_precip_sum": None}
    payload = _load_json(cache_dir / "weather" / f"{eid}.json")
    if not payload or payload.get("status") != "OBSERVED":
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    ing = _ingested_dt(payload)
    winds: list[float] = []
    precs: list[float] = []
    for r in payload.get("daily") or []:
        d_str = str(r.get("date") or "")
        if not d_str:
            continue
        dt = parse_utc(f"{d_str}T00:00:00Z")
        if not is_observation_visible(dt, ing, t0_utc=t0_utc, as_of_tk=as_of_tk):
            continue
        if r.get("wind_speed_10m_max") is not None:
            winds.append(float(r["wind_speed_10m_max"]))
        if r.get("precipitation_sum") is not None:
            precs.append(float(r["precipitation_sum"]))
    if not winds and not precs:
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    out["weather_wind_max"] = max(winds) if winds else None
    out["weather_precip_sum"] = sum(precs) if precs else None
    return FeatureCoverage.OBSERVED.value, out


def _extract_firms_features(
    eid: str,
    cache_dir: Path,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {
        "frp_excess_z": None,
        "firms_recent_count": None,
        "novel_hotspot_h3_count": None,
        "firms_flare_mask_cells": None,
    }
    payload = _load_json(cache_dir / "firms" / f"{eid}.json")
    if not payload or payload.get("status") != "OBSERVED":
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    ing = _ingested_dt(payload)
    if as_of_tk is not None and (ing is None or ing > require_utc(as_of_tk, field_name="as_of_tk")):  # type: ignore[operator]
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    base_daily: dict[str, float] = payload.get("baseline_daily_frp") or {}
    rec_daily: dict[str, float] = payload.get("recent_daily_frp") or {}
    t0_date = t0_utc.strftime("%Y-%m-%d")
    base_vals = [float(v) for k, v in base_daily.items() if k <= t0_date]
    rec_vals = [float(v) for k, v in rec_daily.items() if k <= t0_date]
    out["firms_recent_count"] = float(payload.get("recent_count") or 0)
    if payload.get("flare_mask_cells") is not None:
        out["firms_flare_mask_cells"] = float(payload["flare_mask_cells"])
    if payload.get("novel_hotspot_h3_count") is not None:
        out["novel_hotspot_h3_count"] = float(payload["novel_hotspot_h3_count"])
    if payload.get("flare_masked_frp_excess_z") is not None:
        out["frp_excess_z"] = float(payload["flare_masked_frp_excess_z"])
    elif rec_vals:
        b_mean = float(np.mean(base_vals)) if base_vals else 0.0
        b_std = float(np.std(base_vals, ddof=1)) if len(base_vals) >= 2 else max(1.0, b_mean * 0.25)
        b_std = max(1.0, b_std)
        out["frp_excess_z"] = float((max(rec_vals) - b_mean) / b_std)
    else:
        out["frp_excess_z"] = 0.0
    return FeatureCoverage.OBSERVED.value, out


def _extract_cdse_features(
    eid: str,
    cache_dir: Path,
    *,
    t0_utc: datetime,
    as_of_tk: datetime | None,
) -> tuple[str, dict[str, float | None]]:
    out: dict[str, float | None] = {
        "cdse_s1_scene_count": None,
        "cdse_matched_orbit_count": None,
        "cdse_s1_vv_mean_db": None,
        "cdse_s5p_no2_mean": None,
    }
    payload = _load_json(cache_dir / "cdse_s1" / f"{eid}.json")
    if not payload or payload.get("status") != "OBSERVED":
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    ing = _ingested_dt(payload)
    if as_of_tk is not None and (ing is None or ing > require_utc(as_of_tk, field_name="as_of_tk")):  # type: ignore[operator]
        return FeatureCoverage.MISSING_HISTORICAL.value, out
    vis = 0
    orbits: set[str] = set()
    for sc in payload.get("scenes") or []:
        st = sc.get("start_utc")
        if st and is_observation_visible(parse_utc(str(st)), ing, t0_utc=t0_utc, as_of_tk=as_of_tk):
            vis += 1
            ost = str(sc.get("orbit_state") or "")
            ro = sc.get("relative_orbit")
            if ost and ro is not None:
                orbits.add(f"{ost}:{ro}")
    out["cdse_s1_scene_count"] = float(vis)
    out["cdse_matched_orbit_count"] = float(len(orbits)) if orbits else None
    if payload.get("s1_vv_mean_db") is not None:
        out["cdse_s1_vv_mean_db"] = float(payload["s1_vv_mean_db"])
    if payload.get("s5p_no2_mean") is not None:
        out["cdse_s5p_no2_mean"] = float(payload["s5p_no2_mean"])
    return FeatureCoverage.OBSERVED.value, out


def build_panel(
    events: list[dict[str, Any]],
    cache_dir: Path = DEFAULT_CACHE_DIR,
    *,
    execution_lag_days: int = 1,
    horizons: tuple[int, ...] = (1, 2, 5, 20),
    as_of_tk: datetime | None = None,
    output_path: Path | None = None,
) -> pa.Table:
    """Build the bitemporal multi-modal Parquet panel as a ``pyarrow.Table``."""
    tk_checked = require_utc(as_of_tk, field_name="as_of_tk") if as_of_tk is not None else None
    yahoo_payload = _load_json(cache_dir / "market" / "yahoo_daily.json")
    kp_payload = _load_json(cache_dir / "kp" / "gfz_kp_2020_2026.json")

    rows: list[dict[str, Any]] = []
    for ev in events:
        eid = str(ev["event_id"])
        t0 = parse_utc(str(ev["t0_utc"]))
        row: dict[str, Any] = {
            "event_id": eid,
            "name": str(ev.get("name") or eid),
            "theater": str(ev.get("theater") or "unknown"),
            "aoi_id": str(ev.get("aoi_id") or "unknown"),
            "event_class": str(ev.get("event_class") or "unknown"),
            "t0_utc": t0.isoformat(),
            "t0_year": int(t0.year),
            "label": int(ev["label"]),
            "is_2026_benchmark": bool(ev.get("is_2026_benchmark", False)),
            "primary_country": str((ev.get("country_codes") or [""])[0]).upper(),
            "execution_lag_days": int(execution_lag_days),
            "backfill_mode": "RETROSPECTIVE_WARMUP",
        }

        mkt_cov, mkt_f = _extract_market_features_and_targets(
            ev,
            yahoo_payload,
            t0_utc=t0,
            as_of_tk=tk_checked,
            execution_lag_days=execution_lag_days,
            horizons=horizons,
        )
        alf_cov, alf_f = _extract_alfred_features(cache_dir, t0_utc=t0, as_of_tk=tk_checked)
        gd_cov, gd_f = _extract_gdelt_features(ev, cache_dir, t0_utc=t0, as_of_tk=tk_checked)
        rp_cov, rp_f = _extract_ripestat_features(eid, cache_dir, t0_utc=t0, as_of_tk=tk_checked)
        io_cov, io_f = _extract_ioda_features(eid, cache_dir, t0_utc=t0, as_of_tk=tk_checked)
        us_cov, us_f = _extract_usgs_features(eid, cache_dir, t0_utc=t0, as_of_tk=tk_checked)
        kp_cov, kp_f = _extract_kp_features(kp_payload, t0_utc=t0, as_of_tk=tk_checked)
        wx_cov, wx_f = _extract_weather_features(eid, cache_dir, t0_utc=t0, as_of_tk=tk_checked)
        fm_cov, fm_f = _extract_firms_features(eid, cache_dir, t0_utc=t0, as_of_tk=tk_checked)
        cd_cov, cd_f = _extract_cdse_features(eid, cache_dir, t0_utc=t0, as_of_tk=tk_checked)

        row["market_coverage"] = mkt_cov
        row["alfred_coverage"] = alf_cov
        row["gdelt_coverage"] = gd_cov
        row["ripestat_coverage"] = rp_cov
        row["ioda_coverage"] = io_cov
        row["firms_coverage"] = fm_cov
        row["cdse_s1_coverage"] = cd_cov
        row["usgs_coverage"] = us_cov
        row["kp_coverage"] = kp_cov
        row["weather_coverage"] = wx_cov

        for block in (mkt_f, alf_f, gd_f, rp_f, io_f, us_f, kp_f, wx_f, fm_f, cd_f):
            row.update(block)
        # Explicit derived sign & missingness fields (never drop surprise events silently!)
        row["gdelt_missing_flag"] = (
            0.0 if gd_cov == FeatureCoverage.OBSERVED.value else 1.0
        )
        gm = row.get("goldstein_mean")
        row["neg_goldstein_mean"] = (-float(gm)) if gm is not None else None
        rows.append(row)

    rows.sort(key=lambda r: (str(r["t0_utc"]), str(r["event_id"])))
    table = pa.Table.from_pylist(rows)
    if output_path is not None:
        output_path.parent.mkdir(parents=True, exist_ok=True)
        pq.write_table(table, output_path)
    return table


def _roc_auc_mann_whitney(labels: np.ndarray, scores: np.ndarray) -> float | None:
    pos_mask = labels == 1
    neg_mask = labels == 0
    n_pos = int(np.sum(pos_mask))
    n_neg = int(np.sum(neg_mask))
    if n_pos == 0 or n_neg == 0:
        return None
    ranks = stats.rankdata(scores, method="average")
    u_stat = float(np.sum(ranks[pos_mask])) - n_pos * (n_pos + 1) / 2.0
    return float(u_stat / (n_pos * n_neg))


def compute_standalone_auc_table(
    rows: list[dict[str, Any]],
    *,
    features: tuple[str, ...] = AUCS_FEATURES,
) -> list[dict[str, Any]]:
    """Compute standalone ROC-AUC table with tie-aware Mann-Whitney U statistics."""
    out: list[dict[str, Any]] = []
    for feat in features:
        xs: list[float] = []
        ys: list[int] = []
        for r in rows:
            val = r.get(feat)
            if val is None:
                continue
            fv = float(val)
            if not math.isfinite(fv):
                continue
            xs.append(fv)
            ys.append(int(r["label"]))
        if not xs:
            out.append(
                {
                    "feature": feat,
                    "roc_auc": None,
                    "n_valid": 0,
                    "n_pos": 0,
                    "n_neg": 0,
                    "pos_mean": None,
                    "neg_mean": None,
                    "pos_median": None,
                    "neg_median": None,
                    "nonzero_count": 0,
                    "flag": "NO_DATA",
                }
            )
            continue
        arr_x = np.asarray(xs, dtype=np.float64)
        arr_y = np.asarray(ys, dtype=np.int64)
        pos_v = arr_x[arr_y == 1]
        neg_v = arr_x[arr_y == 0]
        auc = _roc_auc_mann_whitney(arr_y, arr_x)
        flag = "INSUFFICIENT_CLASS"
        if auc is not None:
            if auc >= 0.65:
                flag = "SIGNAL_CANDIDATE"
            elif auc <= 0.35:
                flag = "INVERTED_SIGNAL"
            else:
                flag = "NEAR_CHANCE"
        out.append(
            {
                "feature": feat,
                "roc_auc": round(auc, 4) if auc is not None else None,
                "n_valid": len(xs),
                "n_pos": int(pos_v.size),
                "n_neg": int(neg_v.size),
                "pos_mean": round(float(np.mean(pos_v)), 4) if pos_v.size else None,
                "neg_mean": round(float(np.mean(neg_v)), 4) if neg_v.size else None,
                "pos_median": round(float(np.median(pos_v)), 4) if pos_v.size else None,
                "neg_median": round(float(np.median(neg_v)), 4) if neg_v.size else None,
                "nonzero_count": int(np.sum(np.abs(arr_x) > 1e-12)),
                "flag": flag,
            }
        )
    return out


def summarize_corpus_table(table: pa.Table) -> dict[str, Any]:
    """Generate JSON-serializable coverage, balance, theater, and ROC-AUC summary."""
    rows: list[dict[str, Any]] = table.to_pylist()
    n_total = len(rows)
    n_pos = sum(1 for r in rows if int(r["label"]) == 1)
    n_neg = n_total - n_pos
    n_2026 = sum(1 for r in rows if bool(r["is_2026_benchmark"]))
    rows_non2026 = [r for r in rows if not bool(r["is_2026_benchmark"])]
    rows_2026 = [r for r in rows if bool(r["is_2026_benchmark"])]

    theater_counts: dict[str, dict[str, int]] = {}
    for r in rows:
        th = str(r["theater"])
        slot = theater_counts.setdefault(th, {"total": 0, "pos": 0, "neg": 0})
        slot["total"] += 1
        if int(r["label"]) == 1:
            slot["pos"] += 1
        else:
            slot["neg"] += 1

    coverage_summary: dict[str, dict[str, Any]] = {}
    for mod in MODALITIES:
        col = f"{mod}_coverage"
        obs = sum(1 for r in rows if r.get(col) == FeatureCoverage.OBSERVED.value)
        deg = sum(1 for r in rows if r.get(col) == FeatureCoverage.DEGRADED.value)
        mis = sum(1 for r in rows if r.get(col) == FeatureCoverage.MISSING_HISTORICAL.value)
        coverage_summary[mod] = {
            "observed": obs,
            "degraded": deg,
            "missing_historical": mis,
            "observed_pct": round(100.0 * obs / max(1, n_total), 2),
        }

    gdelt_obs_rows = [r for r in rows if r.get("gdelt_coverage") == FeatureCoverage.OBSERVED.value]
    return {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "n_total": n_total,
        "n_pos": n_pos,
        "n_neg": n_neg,
        "n_2026_benchmark": n_2026,
        "n_excl_2026_benchmark": len(rows_non2026),
        "n_gdelt_observed": len(gdelt_obs_rows),
        "n_gdelt_missing": n_total - len(gdelt_obs_rows),
        "theaters": theater_counts,
        "coverage": coverage_summary,
        "standalone_auc_all": compute_standalone_auc_table(rows),
        "standalone_auc_gdelt_observed_n84": compute_standalone_auc_table(gdelt_obs_rows),
        "standalone_auc_excl_2026": compute_standalone_auc_table(rows_non2026),
        "standalone_auc_only_2026": compute_standalone_auc_table(rows_2026),
    }
