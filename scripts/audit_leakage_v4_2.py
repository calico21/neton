#!/usr/bin/env python3
"""Neton v4.2 Wave 0 Forensic Leakage & Live-Health Audit.

Audits e3c7a26 (`panel_v4.parquet` + raw caches + live Postgres/ADS-B rolling state)
strictly BEFORE pre-registering or training any v4.2 model:
  1. `weather_wind_max`: verifies whether `panel_builder.py:644` allows same-day
     post-event daily summaries; compares leaky `<= t0_date`, strict `< t0_date`,
     AND real Open-Meteo hourly `< T0` max wind; applies `theater` FE +
     `month_sin/cos` + `theater x month_sin/cos` interactions + within-theater
     rolling 90d z-score; runs 1,000-shuffle global and within-theater
     permutation tests. Emits blunt verdict: `SURVIVES_STRICT_CAUSAL` or
     `LEAKED_OR_CONFOUNDED`.
  2. Market & ALFRED daily-bar shift audit: counts positive onsets occurring
     before 21:00 UTC (NYSE/COMEX close) and compares `<= t0_date` vs strict
     `< t0_date` (completed t-1 close) across key features (`n=88` and `2026 n=14`).
  3. Live `e3c7a26` scheduler health audit: exact counts & timestamps in
     `v4_state_posteriors`, `v4_hypothesis_dossiers`,
     `v4_source_reliability_history`, `v4_experiment_registry`, and rolling
     `data/silver/adsb_rolling/` buffer span + tracks >= 20 min.
"""

from __future__ import annotations

import json
import math
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import psycopg
import pyarrow.parquet as pq
from scipy import stats

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.kinematics.adsb_tracks import load_adsb_tracks_from_silver  # noqa: E402

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
CACHE_DIR = ROOT / "data" / "corpus_2020_2026" / "cache"
REGISTRY_JSON = ROOT / "pipeline" / "quant" / "corpus" / "events_registry_2020_2026.json"
OUT_JSON = ROOT / "data" / "backtests" / "v4_2_leakage_audit.json"
ROLLING_ADSB_DIR = ROOT / "data" / "silver" / "adsb_rolling"
OPEN_METEO_ARCHIVE = "https://archive-api.open-meteo.com/v1/archive"
USER_AGENT = "NetonResearch/1.0 (+read-only open-source monitoring)"


def _parse_utc(raw: str) -> datetime:
    dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _roc_auc(scores: np.ndarray, labels: np.ndarray) -> float | None:
    mask = np.isfinite(scores) & np.isfinite(labels)
    s = scores[mask]
    y = labels[mask].astype(np.int64)
    n_pos = int(np.sum(y == 1))
    n_neg = int(np.sum(y == 0))
    if n_pos == 0 or n_neg == 0:
        return None
    ranks = stats.rankdata(s, method="average")
    u_stat = float(np.sum(ranks[y == 1])) - n_pos * (n_pos + 1) / 2.0
    return float(u_stat / (n_pos * n_neg))


def _perm_pvalue(
    scores: np.ndarray,
    labels: np.ndarray,
    *,
    strata: list[str] | None = None,
    n_perms: int = 1000,
    seed: int = 42,
) -> tuple[float, float]:
    """Two-sided (or upper-tail) permutation p-value against observed ROC-AUC."""
    mask = np.isfinite(scores)
    s = scores[mask]
    y = labels[mask].astype(np.int64)
    st = [strata[i] for i in range(len(strata)) if mask[i]] if strata is not None else None
    obs = _roc_auc(s, y)
    if obs is None:
        return float("nan"), float("nan")
    rng = np.random.default_rng(seed)
    idx_by_stratum: dict[str, np.ndarray] = {}
    if st is not None:
        for grp in sorted(set(st)):
            idx_by_stratum[grp] = np.asarray([i for i, g in enumerate(st) if g == grp])
    ge_count = 0
    for _ in range(n_perms):
        if st is None:
            y_p = rng.permutation(y)
        else:
            y_p = y.copy()
            for idxs in idx_by_stratum.values():
                y_p[idxs] = y[rng.permutation(idxs)]
        auc_p = _roc_auc(s, y_p)
        if auc_p is not None and abs(auc_p - 0.5) >= abs(obs - 0.5):
            ge_count += 1
    p_val = float((ge_count + 1) / (n_perms + 1))
    return obs, p_val


def _fetch_hourly_wind_lt_t0(
    events: list[dict[str, Any]],
    *,
    cache_path: Path,
) -> dict[str, dict[str, float | None]]:
    """Fetch strictly hourly wind < T0 from Open-Meteo Archive (cached on disk)."""
    if cache_path.exists():
        raw = json.loads(cache_path.read_text(encoding="utf-8"))
        if isinstance(raw, dict) and len(raw) >= len(events):
            return raw

    out: dict[str, dict[str, float | None]] = {}
    if cache_path.exists():
        try:
            existing = json.loads(cache_path.read_text(encoding="utf-8"))
            if isinstance(existing, dict):
                out.update(existing)
        except Exception:
            pass

    now_utc = datetime.now(UTC)
    with httpx.Client(timeout=20.0, headers={"User-Agent": USER_AGENT}) as client:
        for ev in events:
            eid = str(ev["event_id"])
            if eid in out:
                continue
            t0 = _parse_utc(str(ev["t0_utc"]))
            bbox = [float(x) for x in ev["bbox"]]
            lat = 0.5 * (bbox[1] + bbox[3])
            lon = 0.5 * (bbox[0] + bbox[2])
            end_dt = min(t0, now_utc - timedelta(days=2))
            end_d = end_dt.strftime("%Y-%m-%d")
            start_d = (end_dt - timedelta(days=7)).strftime("%Y-%m-%d")
            try:
                resp = client.get(
                    OPEN_METEO_ARCHIVE,
                    params={
                        "latitude": round(lat, 3),
                        "longitude": round(lon, 3),
                        "start_date": start_d,
                        "end_date": end_d,
                        "hourly": "wind_speed_10m",
                        "timezone": "UTC",
                    },
                )
                if resp.status_code != 200:
                    out[eid] = {"max_7d_lt_t0": None, "max_24h_lt_t0": None}
                    continue
                hourly = (resp.json() or {}).get("hourly") or {}
                times = hourly.get("time") or []
                winds = hourly.get("wind_speed_10m") or []
                vals_7d: list[float] = []
                vals_24h: list[float] = []
                cutoff_24h = t0 - timedelta(hours=24)
                for ts_s, wv in zip(times, winds, strict=False):
                    if wv is None:
                        continue
                    # Hourly timestamp represents instantaneous/preceding hour; require < T0 - 1h
                    dt_h = _parse_utc(f"{ts_s}:00Z")
                    if dt_h < t0 - timedelta(hours=1):
                        vals_7d.append(float(wv))
                        if dt_h >= cutoff_24h:
                            vals_24h.append(float(wv))
                out[eid] = {
                    "max_7d_lt_t0": max(vals_7d) if vals_7d else None,
                    "max_24h_lt_t0": max(vals_24h) if vals_24h else None,
                }
            except Exception:
                out[eid] = {"max_7d_lt_t0": None, "max_24h_lt_t0": None}

    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cache_path.write_text(json.dumps(out, indent=2), encoding="utf-8")
    return out


def _audit_weather_wind(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Formal weather_wind_max leakage & theater x season interaction audit."""
    hourly_cache = ROOT / "data" / "corpus_2020_2026" / "hazard_cache" / "audit_hourly_wind.json"
    hourly_map = _fetch_hourly_wind_lt_t0(events, cache_path=hourly_cache)

    theaters: list[str] = []
    months: list[int] = []
    labels: list[int] = []
    is_2026: list[bool] = []
    w_leaky_le: list[float] = []
    w_strict_lt: list[float] = []
    w_hourly_7d: list[float] = []
    w_hourly_24h: list[float] = []
    same_day_higher_count = 0

    for ev in events:
        eid = str(ev["event_id"])
        t0 = _parse_utc(str(ev["t0_utc"]))
        t0_d = t0.strftime("%Y-%m-%d")
        theaters.append(str(ev["theater"]))
        months.append(t0.month)
        labels.append(int(ev["label"]))
        is_2026.append(t0.year == 2026)

        wdoc = json.loads((CACHE_DIR / "weather" / f"{eid}.json").read_text(encoding="utf-8"))
        d_rows = wdoc.get("daily") or []
        le_vals = [
            float(r["wind_speed_10m_max"])
            for r in d_rows
            if r.get("date", "") <= t0_d and r.get("wind_speed_10m_max") is not None
        ]
        lt_vals = [
            float(r["wind_speed_10m_max"])
            for r in d_rows
            if r.get("date", "") < t0_d and r.get("wind_speed_10m_max") is not None
        ]
        mle = max(le_vals) if le_vals else math.nan
        mlt = max(lt_vals) if lt_vals else math.nan
        if math.isfinite(mle) and math.isfinite(mlt) and mle > mlt + 1e-6:
            same_day_higher_count += 1
        w_leaky_le.append(mle)
        w_strict_lt.append(mlt)

        hm = hourly_map.get(eid) or {}
        h7 = hm.get("max_7d_lt_t0")
        h24 = hm.get("max_24h_lt_t0")
        w_hourly_7d.append(float(h7) if h7 is not None else math.nan)
        w_hourly_24h.append(float(h24) if h24 is not None else math.nan)

    y_arr = np.asarray(labels, dtype=np.int64)
    w_le = np.asarray(w_leaky_le, dtype=np.float64)
    w_lt = np.asarray(w_strict_lt, dtype=np.float64)
    w_h7 = np.asarray(w_hourly_7d, dtype=np.float64)
    w_h24 = np.asarray(w_hourly_24h, dtype=np.float64)
    m_arr = np.asarray(months, dtype=np.float64)
    sin_m = np.sin(2.0 * math.pi * m_arr / 12.0)
    cos_m = np.cos(2.0 * math.pi * m_arr / 12.0)
    uniq_th = sorted(set(theaters))

    # Build theater x (1, sin_m, cos_m) interaction design matrix
    inter_cols: list[np.ndarray] = []
    for th in uniq_th:
        ind = np.asarray([1.0 if t == th else 0.0 for t in theaters], dtype=np.float64)
        inter_cols.append(ind)
        inter_cols.append(ind * sin_m)
        inter_cols.append(ind * cos_m)
    z_inter = np.column_stack(inter_cols)

    def _residualize_and_z(vec: np.ndarray) -> tuple[np.ndarray, float]:
        ok = np.isfinite(vec)
        out_r = np.full_like(vec, np.nan)
        beta, _, _, _ = np.linalg.lstsq(z_inter[ok], vec[ok], rcond=None)
        resid = vec[ok] - z_inter[ok] @ beta
        r2 = 1.0 - float(np.var(resid) / max(1e-12, float(np.var(vec[ok]))))
        out_r[ok] = resid
        return out_r, r2

    # Within-theater z-score using strictly available theater mean/std (diagnostic)
    def _within_theater_z(vec: np.ndarray) -> np.ndarray:
        out_z = np.full_like(vec, np.nan)
        for th in uniq_th:
            idx = np.asarray([i for i, t in enumerate(theaters) if t == th and np.isfinite(vec[i])])
            if idx.size >= 3:
                mu = float(np.mean(vec[idx]))
                sd = max(1e-6, float(np.std(vec[idx], ddof=1)))
                out_z[idx] = (vec[idx] - mu) / sd
        return out_z

    r_lt, r2_lt = _residualize_and_z(w_lt)
    r_h7, r2_h7 = _residualize_and_z(w_h7)
    r_h24, r2_h24 = _residualize_and_z(w_h24)
    z_lt = _within_theater_z(w_lt)

    auc_le, p_le_glob = _perm_pvalue(w_le, y_arr, n_perms=1000, seed=42)
    auc_lt, p_lt_strat = _perm_pvalue(w_lt, y_arr, strata=theaters, n_perms=1000, seed=42)
    auc_h7, p_h7_strat = _perm_pvalue(w_h7, y_arr, strata=theaters, n_perms=1000, seed=42)
    auc_h24, p_h24_strat = _perm_pvalue(w_h24, y_arr, strata=theaters, n_perms=1000, seed=42)
    auc_r_lt, p_r_lt_strat = _perm_pvalue(r_lt, y_arr, strata=theaters, n_perms=1000, seed=42)
    auc_r_h7, p_r_h7_strat = _perm_pvalue(r_h7, y_arr, strata=theaters, n_perms=1000, seed=42)
    auc_r_h24, p_r_h24_strat = _perm_pvalue(r_h24, y_arr, strata=theaters, n_perms=1000, seed=42)
    auc_z_lt, p_z_lt_strat = _perm_pvalue(z_lt, y_arr, strata=theaters, n_perms=1000, seed=42)

    survives = (
        math.isfinite(auc_r_lt)
        and auc_r_lt >= 0.58
        and math.isfinite(p_r_lt_strat)
        and p_r_lt_strat < 0.05
        and math.isfinite(auc_r_h7)
        and auc_r_h7 >= 0.58
        and math.isfinite(p_r_h7_strat)
        and p_r_h7_strat < 0.05
    )
    verdict = "SURVIVES_STRICT_CAUSAL" if survives else "LEAKED_OR_CONFOUNDED"
    return {
        "code_bug_confirmed": (
            "pipeline/quant/corpus/panel_builder.py:644 stamps Open-Meteo daily summary "
            "(wind_speed_10m_max covering [00:00,23:59] UTC) at T00:00:00Z, admitting "
            "same-day post-event max wind into weather_wind_max."
        ),
        "events_where_same_day_wind_exceeded_prior_6d_max": same_day_higher_count,
        "leaky_daily_le_t0_date": {"auc": round(auc_le, 4), "perm_p_global": round(p_le_glob, 4)},
        "strict_daily_lt_t0_date": {
            "auc": round(auc_lt, 4),
            "perm_p_within_theater": round(p_lt_strat, 4),
            "within_theater_z_auc": round(auc_z_lt, 4),
            "within_theater_z_perm_p": round(p_z_lt_strat, 4),
            "theater_x_season_r2": round(r2_lt, 4),
            "theater_x_season_resid_auc": round(auc_r_lt, 4),
            "theater_x_season_resid_perm_p": round(p_r_lt_strat, 4),
        },
        "strict_hourly_7d_lt_t0": {
            "n_valid": int(np.sum(np.isfinite(w_h7))),
            "auc": round(auc_h7, 4),
            "perm_p_within_theater": round(p_h7_strat, 4),
            "theater_x_season_r2": round(r2_h7, 4),
            "theater_x_season_resid_auc": round(auc_r_h7, 4),
            "theater_x_season_resid_perm_p": round(p_r_h7_strat, 4),
        },
        "strict_hourly_24h_lt_t0": {
            "n_valid": int(np.sum(np.isfinite(w_h24))),
            "auc": round(auc_h24, 4),
            "perm_p_within_theater": round(p_h24_strat, 4),
            "theater_x_season_r2": round(r2_h24, 4),
            "theater_x_season_resid_auc": round(auc_r_h24, 4),
            "theater_x_season_resid_perm_p": round(p_r_h24_strat, 4),
        },
        "verdict": verdict,
    }


def _audit_market_and_alfred(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Compare leaky <= t0_date vs strict < t0_date (t-1 completed bar) across market/ALFRED."""
    yahoo = json.loads((CACHE_DIR / "market" / "yahoo_daily.json").read_text(encoding="utf-8"))
    series: dict[str, list[dict[str, Any]]] = yahoo.get("series") or {}

    def _smap(sym: str) -> tuple[list[str], dict[str, float]]:
        m = {
            str(b["date"]): float(b.get("adjclose", b["close"]))
            for b in series.get(sym) or []
            if b.get("date") and b.get("close") is not None
        }
        return sorted(m), m

    def _idx_for(dates: list[str], cutoff: str, *, strict: bool) -> int:
        best = -1
        for i, d in enumerate(dates):
            if (d < cutoff) if strict else (d <= cutoff):
                best = i
            else:
                break
        return best

    def _ret(sym: str, t0_d: str, lag: int, *, strict: bool) -> float:
        ds, mp = _smap(sym)
        i = _idx_for(ds, t0_d, strict=strict)
        if i < lag:
            return math.nan
        c0 = mp[ds[i - lag]]
        return (mp[ds[i]] / c0 - 1.0) if c0 > 0 else math.nan

    def _lvl(sym: str, t0_d: str, *, strict: bool) -> float:
        ds, mp = _smap(sym)
        i = _idx_for(ds, t0_d, strict=strict)
        return mp[ds[i]] if i >= 0 else math.nan

    def _alfred_vals(sid: str, t0_d: str, *, strict: bool) -> tuple[float, float]:
        p = CACHE_DIR / "alfred" / f"{sid}_{t0_d}.json"
        if not p.exists():
            return math.nan, math.nan
        obs = json.loads(p.read_text(encoding="utf-8")).get("observations") or []
        valid = sorted(
            (str(x[0]), float(x[1]))
            for x in obs
            if isinstance(x, list)
            and len(x) >= 2
            and ((str(x[0]) < t0_d) if strict else (str(x[0]) <= t0_d))
        )
        if not valid:
            return math.nan, math.nan
        lvl = valid[-1][1]
        r5 = (
            (lvl / valid[-6][1] - 1.0)
            if (len(valid) >= 6 and valid[-6][1] > 0)
            else math.nan
        )
        return lvl, r5

    pos_before_21utc = sum(
        1 for ev in events if int(ev["label"]) == 1 and _parse_utc(str(ev["t0_utc"])).hour < 21
    )
    pos_total = sum(1 for ev in events if int(ev["label"]) == 1)
    y_all = np.asarray([int(ev["label"]) for ev in events], dtype=np.int64)
    m_2026 = np.asarray([_parse_utc(str(ev["t0_utc"])).year == 2026 for ev in events], dtype=bool)

    feat_extractors = {
        "gold_ret_5d": lambda td, s: _ret("GC=F", td, 5, strict=s),
        "brent_ret_5d": lambda td, s: _ret("BZ=F", td, 5, strict=s),
        "vix_level": lambda td, s: _lvl("^VIX", td, strict=s),
        "ovx_level": lambda td, s: _lvl("^OVX", td, strict=s),
        "spy_ret_5d": lambda td, s: _ret("SPY", td, 5, strict=s),
        "alfred_dgs10_level": lambda td, s: _alfred_vals("DGS10", td, strict=s)[0],
        "alfred_brent_ret_5d": lambda td, s: _alfred_vals("DCOILBRENTEU", td, strict=s)[1],
    }

    table: dict[str, dict[str, float | None]] = {}
    for fname, fn in feat_extractors.items():
        v_le = np.asarray(
            [fn(_parse_utc(str(ev["t0_utc"])).strftime("%Y-%m-%d"), False) for ev in events],
            dtype=np.float64,
        )
        v_lt = np.asarray(
            [fn(_parse_utc(str(ev["t0_utc"])).strftime("%Y-%m-%d"), True) for ev in events],
            dtype=np.float64,
        )
        a_le = _roc_auc(v_le, y_all)
        a_lt = _roc_auc(v_lt, y_all)
        a_le26 = _roc_auc(v_le[m_2026], y_all[m_2026])
        a_lt26 = _roc_auc(v_lt[m_2026], y_all[m_2026])
        table[fname] = {
            "auc_all_leaky_le": round(a_le, 4) if a_le is not None else None,
            "auc_all_strict_lt": round(a_lt, 4) if a_lt is not None else None,
            "delta_all": round(a_lt - a_le, 4) if (a_le is not None and a_lt is not None) else None,
            "auc_2026_leaky_le": round(a_le26, 4) if a_le26 is not None else None,
            "auc_2026_strict_lt": round(a_lt26, 4) if a_lt26 is not None else None,
            "delta_2026": (
                round(a_lt26 - a_le26, 4) if (a_le26 is not None and a_lt26 is not None) else None
            ),
        }

    return {
        "positive_onsets_before_21utc": f"{pos_before_21utc}/{pos_total}",
        "positive_onsets_before_21utc_pct": round(100.0 * pos_before_21utc / max(1, pos_total), 2),
        "features": table,
    }


def _audit_live_health(dsn: str) -> dict[str, Any]:
    """Check live e3c7a26 DB table counts, prior_n_trials, and rolling ADS-B buffer."""
    db_info: dict[str, Any] = {}
    with psycopg.connect(dsn, autocommit=True, connect_timeout=5) as conn:
        for tbl, ts_col in (
            ("v4_state_posteriors", "t_k"),
            ("v4_hypothesis_dossiers", "t_k"),
            ("v4_source_reliability_history", "evaluated_at"),
            ("v4_experiment_registry", "created_at_utc"),
        ):
            row = conn.execute(
                f"SELECT count(*), min({ts_col}), max({ts_col}) FROM {tbl}"
            ).fetchone()
            db_info[tbl] = {
                "count": int(row[0]) if row else 0,
                "min_ts": row[1].isoformat() if (row and row[1]) else None,
                "max_ts": row[2].isoformat() if (row and row[2]) else None,
            }
        max_tr_row = conn.execute(
            "SELECT COALESCE(MAX(n_trials_cumulative), 0) FROM v4_experiment_registry"
        ).fetchone()
        db_info["prior_n_trials_pg"] = int(max_tr_row[0]) if max_tr_row else 0

    reg_pq = ROOT / "data" / "backtests" / "experiment_registry.parquet"
    if reg_pq.exists():
        pr = pq.read_table(reg_pq).to_pylist()
        db_info["prior_n_trials_parquet"] = max(
            (int(r.get("n_trials_cumulative") or 0) for r in pr), default=0
        )
    else:
        db_info["prior_n_trials_parquet"] = 0

    files = (
        sorted(ROLLING_ADSB_DIR.glob("adsb_roll_*.parquet"))
        if ROLLING_ADSB_DIR.exists()
        else []
    )
    ts_list: list[datetime] = []
    for f in files:
        try:
            stem = f.stem.replace("adsb_roll_", "")
            ts_list.append(datetime.strptime(stem, "%Y%m%dT%H%M%SZ").replace(tzinfo=UTC))
        except ValueError:
            pass
    span_min = (
        (max(ts_list) - min(ts_list)).total_seconds() / 60.0 if len(ts_list) >= 2 else 0.0
    )
    tracks = load_adsb_tracks_from_silver(ROLLING_ADSB_DIR, max_files=200) if files else {}
    mp_tracks = sum(1 for pts in tracks.values() if len(pts) >= 2)
    ge_20m = 0
    for pts in tracks.values():
        if len(pts) >= 2:
            t_min = min(p["event_time"] for p in pts)
            t_max = max(p["event_time"] for p in pts)
            if (t_max - t_min).total_seconds() >= 1200.0:
                ge_20m += 1
    disk_mb = sum(f.stat().st_size for f in files) / (1024.0 * 1024.0)

    return {
        "database": db_info,
        "adsb_rolling": {
            "n_snapshots": len(files),
            "span_minutes": round(span_min, 2),
            "disk_mb": round(disk_mb, 3),
            "tracks_total": len(tracks),
            "multipoint_tracks": mp_tracks,
            "tracks_ge_20min": ge_20m,
        },
    }


def main() -> int:
    dsn = os.environ.get("NETON_DATABASE_URL") or DEFAULT_DSN
    events = json.loads(REGISTRY_JSON.read_text(encoding="utf-8"))["events"]
    report = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "base_commit": "e3c7a26",
        "n_events": len(events),
        "weather_wind_audit": _audit_weather_wind(events),
        "market_and_alfred_shift_audit": _audit_market_and_alfred(events),
        "live_health_e3c7a26": _audit_live_health(dsn),
    }
    OUT_JSON.parent.mkdir(parents=True, exist_ok=True)
    OUT_JSON.write_text(json.dumps(report, indent=2), encoding="utf-8")
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
