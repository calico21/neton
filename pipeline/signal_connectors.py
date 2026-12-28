"""Modular $0 public signal connectors & anomaly detectors for Neton's Verdict Engine.

All connectors are strictly read-only, rate-limit polite, bitemporal
(`event_time <= t_v AND ingested_at <= t_k`), cached locally under
`data/signal_cache/`, and explicitly honest about warmup depth (`WARMUP`),
missing credentials (`CDSE_AUTH_MISSING`), or unavailable historical archives
(`MISSING_HISTORICAL`). Zero fake/mock data.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import duckdb
import httpx
import psycopg

SIGNAL_CACHE_DIR = Path("data/signal_cache")
DEFAULT_SILVER_DIR = Path("data/silver")
CDSE_STAC_SEARCH_URL = "https://catalogue.dataspace.copernicus.eu/stac/search"
FAA_KICZ_URL = "https://www.faa.gov/air_traffic/publications/us_restrictions"
POLYMARKET_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
POLYMARKET_PRICES_URL = "https://data-api.polymarket.com/v2/prices-history"

_TANKER_ISR_TYPE_RE = re.compile(
    r"\b(K35[RE]|KC135|KC46|K46|A332|A330|MRTT|E3[A-Z]*|RC135|R135|RQ4|P8|E8|C17|KC10|B703)\b",
    re.IGNORECASE,
)
_USER_AGENT = "NetonResearch/1.0 (+read-only open-source monitoring)"

MarketSignal = Literal["CONFIRMING", "DECOUPLING_SPIN", "NEUTRAL", "UNAVAILABLE"]

# Simple in-process circuit breaker state: connector_name -> (consecutive_failures, open_until_mono)
_CIRCUIT_STATE: dict[str, tuple[int, float]] = {}


def _cb_is_open(name: str) -> bool:
    fails, open_until = _CIRCUIT_STATE.get(name, (0, 0.0))
    return fails >= 3 and time.monotonic() < open_until


def _cb_record_ok(name: str) -> None:
    _CIRCUIT_STATE[name] = (0, 0.0)


def _cb_record_fail(name: str, cooldown_s: float = 300.0) -> None:
    fails, _ = _CIRCUIT_STATE.get(name, (0, 0.0))
    _CIRCUIT_STATE[name] = (fails + 1, time.monotonic() + cooldown_s)


def _cache_read(path: Path, max_age_s: float = 3600.0) -> dict[str, Any] | None:
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        ts_str = raw.get("fetched_at")
        if ts_str and max_age_s > 0:
            age = (datetime.now(UTC) - datetime.fromisoformat(ts_str)).total_seconds()
            if age > max_age_s:
                return None
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def _cache_write(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def _slug_hash(key: str) -> str:
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def _parquet_glob(silver_dir: Path, dataset: str) -> str | None:
    root = silver_dir / dataset
    if not root.exists():
        return None
    if not any(root.rglob("*.parquet")):
        return None
    return str(root / "**" / "*.parquet")


def _as_utc(dt: datetime) -> datetime:
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def compute_air_tanker_isr_and_avoidance(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    t_v: datetime,
    t_k: datetime,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> dict[str, Any]:
    """Compute live tanker/ISR surge z-scores & civil corridor density drop strictly <= (t_v, t_k).

    Combines Silver `adsb_states` (real aircraft telemetry) with Postgres
    `fusion_alerts` (`tanker_racetrack_orbit`, `isr_awacs_loiter`).
    """
    if len(bbox) != 4:
        return {
            "status": "NO_BBOX",
            "baseline_days": 0.0,
            "warmup": True,
            "tanker_racetrack_alerts": 0,
            "isr_awacs_alerts": 0,
            "mil_recent_6h": 0,
            "tanker_isr_recent_6h": 0,
            "mil_z_score": 0.0,
            "civil_recent_3h": 0,
            "civil_baseline_mean_3h": 0.0,
            "civil_drop_pct": 0.0,
            "tanker_isr_active": False,
            "civil_avoidance_flagged": False,
            "evidence_ids": [],
        }
    tv = t_v.astimezone(UTC)
    tk = t_k.astimezone(UTC)
    recent_6h = tv - timedelta(hours=6)
    recent_3h = tv - timedelta(hours=3)
    base_start = tv - timedelta(days=14)

    tanker_alerts = 0
    isr_alerts = 0
    ev_ids: list[str] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT alert_key, alert_type
            FROM (
                SELECT DISTINCT ON (alert_key)
                    alert_key, alert_type, lat, lon, suppressed_reason, ingested_at
                FROM fusion_alerts
                WHERE ingested_at <= %s
                  AND ingested_at >= %s
                  AND alert_type IN ('tanker_racetrack_orbit', 'isr_awacs_loiter')
                ORDER BY alert_key, ingested_at DESC
            ) a
            WHERE a.suppressed_reason IS NULL
              AND a.lat BETWEEN %s AND %s
              AND a.lon BETWEEN %s AND %s
            """,
            (tk, tv - timedelta(hours=24), bbox[1], bbox[3], bbox[0], bbox[2]),
        )
        for ak, al_type in cur.fetchall():
            if al_type == "tanker_racetrack_orbit":
                tanker_alerts += 1
            elif al_type == "isr_awacs_loiter":
                isr_alerts += 1
            if len(ev_ids) < 4:
                ev_ids.append(f"alert:{ak}")

    mil_recent = 0
    tanker_isr_recent = 0
    civil_recent = 0
    civil_base_mean = 0.0
    mil_base_mean = 0.0
    mil_z = 0.0
    civil_drop_pct = 0.0
    baseline_days = 0.0

    glob_p = _parquet_glob(silver_dir, "adsb_states")
    if glob_p:
        try:
            dcon = duckdb.connect()
            try:
                rows = dcon.execute(
                    f"""
                    SELECT icao24, aircraft_type, is_military, event_time
                    FROM read_parquet('{glob_p}', union_by_name=true)
                    WHERE event_time <= ? AND ingested_at <= ?
                      AND event_time >= ?
                      AND lat BETWEEN ? AND ?
                      AND lon BETWEEN ? AND ?
                    """,
                    [tv, tk, base_start, bbox[1], bbox[3], bbox[0], bbox[2]],
                ).fetchall()
            finally:
                dcon.close()

            if rows:
                times = [_as_utc(r[3]) for r in rows if r[3] is not None]
                if times:
                    baseline_days = round(
                        max(0.0, (tv - min(times)).total_seconds() / 86400.0), 2
                    )
                recent_mil_ids: set[str] = set()
                recent_tanker_ids: set[str] = set()
                recent_civ_ids: set[str] = set()
                civ_buckets: dict[int, set[str]] = {}
                mil_buckets: dict[int, set[str]] = {}
                for icao, ac_type, is_mil, et in rows:
                    if et is None:
                        continue
                    dt_utc = _as_utc(et)
                    is_tkr = bool(ac_type and _TANKER_ISR_TYPE_RE.search(str(ac_type)))
                    if dt_utc >= recent_6h and (bool(is_mil) or is_tkr):
                        recent_mil_ids.add(str(icao))
                        if is_tkr:
                            recent_tanker_ids.add(str(icao))
                    if dt_utc >= recent_3h and not bool(is_mil):
                        recent_civ_ids.add(str(icao))
                    elif dt_utc < recent_3h:
                        bidx = int((recent_3h - dt_utc).total_seconds() // (3 * 3600))
                        if bool(is_mil) or is_tkr:
                            mil_buckets.setdefault(bidx, set()).add(str(icao))
                        else:
                            civ_buckets.setdefault(bidx, set()).add(str(icao))

                mil_recent = len(recent_mil_ids)
                tanker_isr_recent = len(recent_tanker_ids)
                civil_recent = len(recent_civ_ids)

                if civ_buckets:
                    c_vals = [len(v) for v in civ_buckets.values()]
                    civil_base_mean = round(sum(c_vals) / len(c_vals), 2)
                    if civil_base_mean >= 5.0:
                        civil_drop_pct = round(
                            max(0.0, (civil_base_mean - civil_recent) / civil_base_mean) * 100.0,
                            1,
                        )
                if mil_buckets:
                    m_vals = [len(v) for v in mil_buckets.values()]
                    mil_base_mean = round(sum(m_vals) / len(m_vals), 2)
                    var = sum((x - mil_base_mean) ** 2 for x in m_vals) / max(1, len(m_vals))
                    std = max(1.0, math.sqrt(var))
                    mil_z = round((mil_recent - mil_base_mean) / std, 2)
        except Exception:
            pass

    warmup = baseline_days < 3.0
    min_drop_pct = 65.0 if warmup else 55.0
    civil_avoidance = civil_base_mean >= 5.0 and civil_drop_pct >= min_drop_pct
    tanker_isr_active = (
        (tanker_alerts + isr_alerts) > 0
        or tanker_isr_recent >= 2
        or (mil_z >= 2.0 and mil_recent >= 3)
    )
    if civil_avoidance:
        ev_ids.append(f"adsb:civil_drop:{int(civil_drop_pct)}pct")
    if tanker_isr_recent >= 2 and not any(e.startswith("alert:") for e in ev_ids):
        ev_ids.append(f"adsb:tanker_isr:{tanker_isr_recent}")

    return {
        "status": "WARMUP" if warmup else "LIVE",
        "historical_archive": "AVAILABLE_HEAVY_3GB_DAY",
        "baseline_days": baseline_days,
        "warmup": warmup,
        "tanker_racetrack_alerts": tanker_alerts,
        "isr_awacs_alerts": isr_alerts,
        "mil_recent_6h": mil_recent,
        "tanker_isr_recent_6h": tanker_isr_recent,
        "mil_z_score": mil_z,
        "civil_recent_3h": civil_recent,
        "civil_baseline_mean_3h": civil_base_mean,
        "civil_drop_pct": civil_drop_pct,
        "tanker_isr_active": tanker_isr_active,
        "civil_avoidance_flagged": civil_avoidance,
        "evidence_ids": ev_ids[:4],
    }


def compute_ais_evasive_flags(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    t_v: datetime,
    t_k: datetime,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> dict[str, Any]:
    """Compute live AIS dark-gap, abnormal slowdown, & OFAC flags strictly <= (t_v, t_k)."""
    if len(bbox) != 4:
        return {
            "status": "NO_BBOX",
            "baseline_days": 0.0,
            "warmup": True,
            "ofac_or_dark_count": 0,
            "dark_gap_vessels": 0,
            "slowdown_vessels": 0,
            "evasive_active": False,
            "evidence_ids": [],
        }
    tv = t_v.astimezone(UTC)
    tk = t_k.astimezone(UTC)
    ev_ids: list[str] = []

    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT alert_key
            FROM (
                SELECT DISTINCT ON (alert_key) alert_key, alert_type, lat, lon, suppressed_reason
                FROM fusion_alerts
                WHERE ingested_at <= %s
                  AND alert_type = 'sanctioned_or_dark_vessel'
                ORDER BY alert_key, ingested_at DESC
            ) a
            WHERE a.suppressed_reason IS NULL
              AND a.lat BETWEEN %s AND %s
              AND a.lon BETWEEN %s AND %s
            """,
            (tk, bbox[1], bbox[3], bbox[0], bbox[2]),
        )
        ofac_keys = [str(r[0]) for r in cur.fetchall()]
    for ak in ofac_keys[:3]:
        ev_ids.append(f"alert:{ak}")

    dark_gap_vessels = 0
    slowdown_vessels = 0
    baseline_days = 0.0
    for ds in ("ais_positions", "digitraffic_ais"):
        glob_p = _parquet_glob(silver_dir, ds)
        if not glob_p:
            continue
        try:
            dcon = duckdb.connect()
            try:
                rows = dcon.execute(
                    f"""
                    SELECT mmsi, event_time, sog_kn, nav_status
                    FROM read_parquet('{glob_p}', union_by_name=true)
                    WHERE event_time <= ? AND ingested_at <= ?
                      AND event_time >= ?
                      AND lat BETWEEN ? AND ?
                      AND lon BETWEEN ? AND ?
                    ORDER BY mmsi, event_time ASC
                    LIMIT 15000
                    """,
                    [tv, tk, tv - timedelta(hours=24), bbox[1], bbox[3], bbox[0], bbox[2]],
                ).fetchall()
            finally:
                dcon.close()
            if not rows:
                continue
            by_mmsi: dict[str, list[tuple[datetime, float | None, int | None]]] = {}
            min_t = tv
            for mmsi, et, sog, nav in rows:
                if et is None:
                    continue
                dt_u = _as_utc(et)
                if dt_u < min_t:
                    min_t = dt_u
                by_mmsi.setdefault(str(mmsi), []).append(
                    (
                        dt_u,
                        float(sog) if sog is not None else None,
                        int(nav) if nav is not None else None,
                    )
                )
            baseline_days = max(
                baseline_days, round((tv - min_t).total_seconds() / 86400.0, 2)
            )
            for _mmsi, pts in by_mmsi.items():
                if len(pts) >= 2:
                    max_gap_h = max(
                        (pts[i][0] - pts[i - 1][0]).total_seconds() / 3600.0
                        for i in range(1, len(pts))
                    )
                    if max_gap_h >= 4.0:
                        dark_gap_vessels += 1
                    sogs = [p[1] for p in pts if p[1] is not None]
                    if len(sogs) >= 2 and max(sogs) >= 6.0 and sogs[-1] < 1.0:
                        slowdown_vessels += 1
        except Exception:
            continue

    warmup = baseline_days < 3.0
    evasive_active = len(ofac_keys) > 0 or dark_gap_vessels >= 3 or slowdown_vessels >= 4
    if dark_gap_vessels >= 3:
        ev_ids.append(f"ais:dark_gaps:{dark_gap_vessels}")
    if slowdown_vessels >= 4:
        ev_ids.append(f"ais:slowdowns:{slowdown_vessels}")

    return {
        "status": "WARMUP" if warmup else "LIVE",
        "historical_archive": "MISSING_HISTORICAL",
        "baseline_days": baseline_days,
        "warmup": warmup,
        "ofac_or_dark_count": len(ofac_keys),
        "dark_gap_vessels": dark_gap_vessels,
        "slowdown_vessels": slowdown_vessels,
        "evasive_active": evasive_active,
        "evidence_ids": ev_ids[:4],
    }


def compute_ew_and_infra_signals(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    country_iso2: str | None,
    t_v: datetime,
    t_k: datetime,
    kp_index: float | None,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> dict[str, Any]:
    """Strictly gated EW_GNSS_CLEAN (Kp < 5.0 & n_obs >= 10) + regional INFRA_OUTAGE."""
    tv = t_v.astimezone(UTC)
    tk = t_k.astimezone(UTC)
    high_kp = kp_index is not None and kp_index >= 5.0

    clean_ew_cells = 0
    ew_max_score = 0.0
    ev_ids: list[str] = []

    if len(bbox) == 4 and not high_kp:
        glob_gj = _parquet_glob(silver_dir, "gpsjam_h3")
        if glob_gj:
            try:
                dcon = duckdb.connect()
                try:
                    rows = dcon.execute(
                        f"""
                        SELECT h3_hex, good_count, bad_count, interference_score
                        FROM read_parquet('{glob_gj}', union_by_name=true)
                        WHERE event_time <= ? AND ingested_at <= ?
                          AND event_time >= ?
                          AND lat BETWEEN ? AND ?
                          AND lon BETWEEN ? AND ?
                          AND (COALESCE(good_count, 0) + COALESCE(bad_count, 0)) >= 10
                          AND interference_score >= 0.15
                        """,
                        [tv, tk, tv - timedelta(hours=72), bbox[1], bbox[3], bbox[0], bbox[2]],
                    ).fetchall()
                finally:
                    dcon.close()
                clean_ew_cells = len(rows)
                if rows:
                    ew_max_score = round(max(float(r[3] or 0.0) for r in rows), 3)
                    ev_ids.append(f"gpsjam:clean_cells:{clean_ew_cells}")
            except Exception:
                pass

    infra_outage_hits = 0
    if country_iso2:
        glob_cy = _parquet_glob(silver_dir, "cyber_outages")
        if glob_cy:
            try:
                dcon = duckdb.connect()
                try:
                    rows = dcon.execute(
                        f"""
                        SELECT datasource, severity, value
                        FROM read_parquet('{glob_cy}', union_by_name=true)
                        WHERE event_time <= ? AND ingested_at <= ?
                          AND event_time >= ?
                          AND UPPER(country_code) = ?
                          AND LOWER(COALESCE(severity, '')) IN ('high', 'critical')
                        LIMIT 20
                        """,
                        [tv, tk, tv - timedelta(hours=24), country_iso2.upper()],
                    ).fetchall()
                finally:
                    dcon.close()
                infra_outage_hits = len(rows)
                if infra_outage_hits > 0:
                    ev_ids.append(f"ioda:outage:{country_iso2.upper()}:{infra_outage_hits}")
            except Exception:
                pass

    _ = conn
    return {
        "kp_suppressed": high_kp,
        "clean_ew_cells": clean_ew_cells,
        "ew_max_score": ew_max_score,
        "ew_clean_active": (not high_kp) and clean_ew_cells >= 2,
        "infra_outage_hits": infra_outage_hits,
        "infra_outage_active": infra_outage_hits > 0,
        "evidence_ids": ev_ids[:4],
    }


def fetch_faa_kicz_advisories(
    *,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Fetch public read-only FAA KICZ / international flight restriction notices."""
    cpath = cache_dir / "faa_kicz.json"
    cached = _cache_read(cpath, max_age_s=6 * 3600.0)
    if cached:
        return cached
    if _cb_is_open("faa_kicz"):
        return {
            "status": "CIRCUIT_OPEN",
            "fetched_at": datetime.now(UTC).isoformat(),
            "kicz_refs": [],
            "fir_mentions": [],
        }

    try:
        resp = httpx.get(
            FAA_KICZ_URL,
            timeout=timeout_s,
            follow_redirects=True,
            headers={"User-Agent": _USER_AGENT},
        )
        resp.raise_for_status()
        text = resp.text
        hits = sorted(set(re.findall(r"\bKICZ\s+[A-Z0-9/-]{3,16}\b", text)))
        fir_hits = sorted(set(re.findall(r"\b(?:MUFH|OIIX|OSTT|SVZM|ORBB|LLLL)\b", text)))
        payload: dict[str, Any] = {
            "status": "OK",
            "fetched_at": datetime.now(UTC).isoformat(),
            "source_url": FAA_KICZ_URL,
            "kicz_refs": hits[:25],
            "fir_mentions": fir_hits[:25],
        }
        _cb_record_ok("faa_kicz")
        _cache_write(cpath, payload)
        return payload
    except Exception as exc:
        _cb_record_fail("faa_kicz")
        return {
            "status": f"ERROR:{type(exc).__name__}",
            "fetched_at": datetime.now(UTC).isoformat(),
            "kicz_refs": [],
            "fir_mentions": [],
        }


def compute_airspace_closure_compound(
    conn: psycopg.Connection[Any],
    *,
    fir_codes: list[str],
    civil_avoidance_flagged: bool,
    t_v: datetime,
    t_k: datetime,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = False,
) -> dict[str, Any]:
    """Cross-reference EASA CZIB + FAA KICZ advisories against civil air avoidance."""
    tv = t_v.astimezone(UTC)
    tk = t_k.astimezone(UTC)
    fir_set = {f.upper() for f in fir_codes if f}
    czib_hits: list[str] = []
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (logical_key) logical_key, metadata
            FROM feed_items
            WHERE ingested_at <= %s
              AND (source_event_time IS NULL OR source_event_time <= %s)
              AND logical_key LIKE 'easa:czib%%'
            ORDER BY logical_key, ingested_at DESC
            """,
            (tk, tv),
        )
        for lk, meta_raw in cur.fetchall():
            meta = meta_raw if isinstance(meta_raw, dict) else {}
            fir = str(meta.get("fir") or "").upper()
            if not fir_set or fir in fir_set:
                czib_hits.append(f"feed:{lk}")

    kicz: dict[str, Any]
    if allow_network:
        kicz = fetch_faa_kicz_advisories(cache_dir=cache_dir)
    else:
        cached_kicz = _cache_read(cache_dir / "faa_kicz.json", max_age_s=0.0) or {}
        # Strict bitemporal guard: never leak today's live FAA KICZ snapshot into past t_k
        fetched_str = cached_kicz.get("fetched_at")
        if fetched_str and _as_utc(datetime.fromisoformat(str(fetched_str))) <= tk:
            kicz = cached_kicz
        else:
            kicz = {"fir_mentions": []}
    kicz_firs = [f for f in (kicz.get("fir_mentions") or []) if not fir_set or f in fir_set]
    advisory_active = bool(czib_hits or kicz_firs)
    compound = bool(advisory_active and civil_avoidance_flagged)
    return {
        "advisory_active": advisory_active,
        "czib_ids": czib_hits,
        "kicz_firs": kicz_firs,
        "civil_avoidance_flagged": civil_avoidance_flagged,
        "compound_closure_confirmed": compound,
    }


def fetch_prediction_market_signal(
    query: str,
    *,
    theater_iso2: str | None = None,
    t_c: datetime | None = None,
    rhetoric_elevated: bool = False,
    silver_dir: Path = DEFAULT_SILVER_DIR,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Read-only Polymarket odds trend strictly <= `t_c` (local Silver first, then public API)."""
    cutoff = (t_c or datetime.now(UTC)).astimezone(UTC)
    win_start = cutoff - timedelta(hours=72)

    if theater_iso2:
        glob_mv = _parquet_glob(silver_dir, "macro_vintages")
        if glob_mv:
            try:
                dcon = duckdb.connect()
                try:
                    rows = dcon.execute(
                        f"""
                        SELECT series_id, event_time, value
                        FROM read_parquet('{glob_mv}', union_by_name=true)
                        WHERE source_id = 'polymarket'
                          AND event_time <= ? AND ingested_at <= ?
                          AND event_time >= ?
                          AND UPPER(series_id) LIKE ?
                        ORDER BY event_time ASC
                        """,
                        [cutoff, cutoff, win_start, f"%:{theater_iso2.upper()}"],
                    ).fetchall()
                finally:
                    dcon.close()
                if len(rows) >= 2:
                    by_series: dict[str, list[float]] = {}
                    for sid, _et, val in rows:
                        if val is not None:
                            by_series.setdefault(str(sid), []).append(float(val))
                    best_sid, best_vals = max(
                        by_series.items(),
                        key=lambda kv: abs(kv[1][-1] - kv[1][0]) if len(kv[1]) >= 2 else -1.0,
                    )
                    if len(best_vals) >= 2:
                        p_first, p_last = best_vals[0], best_vals[-1]
                        delta = round(p_last - p_first, 4)
                        sig: MarketSignal = "NEUTRAL"
                        if delta >= 0.06 or (p_last >= 0.55 and delta >= 0.02):
                            sig = "CONFIRMING"
                        elif rhetoric_elevated and (delta <= -0.04 or p_last <= 0.22):
                            sig = "DECOUPLING_SPIN"
                        return {
                            "status": "OK_SILVER",
                            "signal": sig,
                            "source": "polymarket_silver",
                            "market_slug": best_sid,
                            "p_latest": round(p_last, 4),
                            "delta_72h": delta,
                            "points_72h": len(best_vals),
                        }
            except Exception:
                pass

    cpath = cache_dir / f"market_{_slug_hash(query)}.json"
    cached = _cache_read(cpath, max_age_s=6 * 3600.0 if t_c is None else 0.0)
    points: list[dict[str, Any]] = []
    market_slug: str | None = None

    if cached and cached.get("status") == "OK":
        points = list(cached.get("points") or [])
        market_slug = cached.get("market_slug")
    elif allow_network and not _cb_is_open("polymarket"):
        try:
            sr = httpx.get(
                POLYMARKET_SEARCH_URL,
                params={"q": query},
                timeout=timeout_s,
                headers={"User-Agent": _USER_AGENT},
            )
            sr.raise_for_status()
            events = (sr.json() or {}).get("events") or []
            chosen_token: str | None = None
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                title = str(ev.get("title") or "").lower()
                if any(bad in title for bad in ("esport", "counter-strike", "nba", "nfl")):
                    continue
                for mkt in ev.get("markets") or []:
                    if not isinstance(mkt, dict):
                        continue
                    clob_raw = mkt.get("clobTokenIds")
                    token_ids: list[str] = []
                    if isinstance(clob_raw, list):
                        token_ids = [str(x) for x in clob_raw]
                    elif isinstance(clob_raw, str) and clob_raw.startswith("["):
                        try:
                            parsed_ids = json.loads(clob_raw)
                            if isinstance(parsed_ids, list):
                                token_ids = [str(x) for x in parsed_ids]
                        except Exception:
                            token_ids = []
                    if token_ids:
                        chosen_token = token_ids[0]
                        market_slug = str(ev.get("slug") or mkt.get("slug") or query)
                        break
                if chosen_token:
                    break

            if chosen_token:
                pr = httpx.get(
                    POLYMARKET_PRICES_URL,
                    params={"market": chosen_token, "interval": "all"},
                    timeout=timeout_s,
                    headers={"User-Agent": _USER_AGENT},
                )
                if pr.status_code == 200:
                    doc = pr.json() or {}
                    for pt in doc.get("data") or doc.get("history") or []:
                        ts_raw = pt.get("timestamp") if "timestamp" in pt else pt.get("t")
                        p_raw = pt.get("price") if "price" in pt else pt.get("p")
                        if ts_raw is None or p_raw is None:
                            continue
                        points.append(
                            {
                                "ts": datetime.fromtimestamp(int(ts_raw), tz=UTC).isoformat(),
                                "p": round(float(p_raw), 4),
                            }
                        )
            _cb_record_ok("polymarket")
            _cache_write(
                cpath,
                {
                    "status": "OK",
                    "fetched_at": datetime.now(UTC).isoformat(),
                    "query": query,
                    "source": "polymarket",
                    "market_slug": market_slug,
                    "points": points,
                },
            )
        except Exception as exc:
            _cb_record_fail("polymarket")
            return {
                "status": f"ERROR:{type(exc).__name__}",
                "signal": "UNAVAILABLE",
                "source": "polymarket",
                "market_slug": None,
                "delta_72h": None,
            }

    pts_le_tc = [pt for pt in points if datetime.fromisoformat(pt["ts"]) <= cutoff]
    pts_72h = [pt for pt in pts_le_tc if datetime.fromisoformat(pt["ts"]) >= win_start]
    if len(pts_72h) < 2:
        return {
            "status": "INSUFFICIENT_HISTORY" if pts_le_tc else "NO_HISTORY_AT_TC",
            "signal": "UNAVAILABLE",
            "source": "polymarket",
            "market_slug": market_slug,
            "delta_72h": None,
        }

    p_first = float(pts_72h[0]["p"])
    p_last = float(pts_72h[-1]["p"])
    delta = round(p_last - p_first, 4)
    signal: MarketSignal = "NEUTRAL"
    if delta >= 0.06 or (p_last >= 0.55 and delta >= 0.02):
        signal = "CONFIRMING"
    elif rhetoric_elevated and (delta <= -0.04 or p_last <= 0.22):
        signal = "DECOUPLING_SPIN"
    return {
        "status": "OK",
        "signal": signal,
        "source": "polymarket",
        "market_slug": market_slug,
        "p_latest": p_last,
        "delta_72h": delta,
        "points_72h": len(pts_72h),
    }


def query_cdse_sentinel1_scenes(
    bbox: list[float],
    t_start: datetime,
    t_end: datetime,
    *,
    rhetoric_score: float,
    min_rhetoric: float = 0.45,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    limit: int = 5,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Lightweight CDSE Sentinel-1 GRD STAC metadata hook (gated by rhetoric_score)."""
    has_oauth = bool(
        os.environ.get("CDSE_CLIENT_ID", "").strip()
        and os.environ.get("CDSE_CLIENT_SECRET", "").strip()
    )
    auth_status = "CDSE_OAUTH_READY" if has_oauth else "CDSE_AUTH_MISSING"

    if rhetoric_score < min_rhetoric:
        return {
            "status": "SKIPPED_LOW_RHETORIC",
            "auth_status": auth_status,
            "scenes_count": 0,
            "scenes": [],
        }
    if len(bbox) != 4:
        return {
            "status": "NO_BBOX",
            "auth_status": auth_status,
            "scenes_count": 0,
            "scenes": [],
        }

    dt_str = (
        f"{t_start.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}/"
        f"{t_end.astimezone(UTC).strftime('%Y-%m-%dT%H:%M:%SZ')}"
    )
    key = f"cdse:{bbox}:{dt_str}"
    cpath = cache_dir / f"cdse_{_slug_hash(key)}.json"
    cached = _cache_read(cpath, max_age_s=0.0)
    if cached:
        cached["auth_status"] = auth_status
        return cached
    if _cb_is_open("cdse_stac"):
        return {
            "status": "CIRCUIT_OPEN",
            "auth_status": auth_status,
            "scenes_count": 0,
            "scenes": [],
        }

    try:
        resp = httpx.post(
            CDSE_STAC_SEARCH_URL,
            json={
                "collections": ["sentinel-1-grd"],
                "bbox": bbox,
                "datetime": dt_str,
                "limit": limit,
            },
            timeout=timeout_s,
            headers={"User-Agent": _USER_AGENT},
        )
        resp.raise_for_status()
        feats = (resp.json() or {}).get("features") or []
        scenes = [
            {
                "id": str(f.get("id") or ""),
                "datetime": str((f.get("properties") or {}).get("datetime") or ""),
                "platform": str((f.get("properties") or {}).get("platform") or ""),
            }
            for f in feats[:limit]
        ]
        payload: dict[str, Any] = {
            "status": "OK",
            "auth_status": auth_status,
            "fetched_at": datetime.now(UTC).isoformat(),
            "scenes_count": len(scenes),
            "scenes": scenes,
        }
        _cb_record_ok("cdse_stac")
        _cache_write(cpath, payload)
        return payload
    except Exception as exc:
        _cb_record_fail("cdse_stac")
        return {
            "status": f"ERROR:{type(exc).__name__}",
            "auth_status": auth_status,
            "scenes_count": 0,
            "scenes": [],
        }


def audit_connector_health(
    conn: psycopg.Connection[Any],
    *,
    silver_dir: Path = DEFAULT_SILVER_DIR,
) -> list[dict[str, Any]]:
    """Audit live status, row counts, and baseline depth (days) of every physical/market feed."""
    now_utc = datetime.now(UTC)
    has_cdse_oauth = bool(
        os.environ.get("CDSE_CLIENT_ID", "").strip()
        and os.environ.get("CDSE_CLIENT_SECRET", "").strip()
    )
    silver_specs = [
        ("adsb_states", "AIR_TANKER_ISR / CIVIL_AIR_AVOIDANCE", "adsb.lol + OpenSky"),
        ("ais_positions", "MARITIME_EVASIVE", "Open Waters AIS"),
        ("digitraffic_ais", "MARITIME_EVASIVE", "Digitraffic Baltic AIS"),
        ("gpsjam_h3", "EW_GNSS_CLEAN", "GPSJam H3 (Kp < 5.0)"),
        ("cyber_outages", "INFRA_OUTAGE", "IODA / RIPEstat"),
        ("macro_vintages", "PREDICTION_MARKET", "Polymarket Data API v2"),
        ("space_weather", "SOLAR_GATE", "NOAA SWPC Kp"),
    ]
    dcon = duckdb.connect()
    results: list[dict[str, Any]] = []
    try:
        for ds, family, label in silver_specs:
            glob_p = _parquet_glob(silver_dir, ds)
            if not glob_p:
                results.append(
                    {
                        "connector": ds,
                        "family": family,
                        "label": label,
                        "status": "OFFLINE",
                        "rows": 0,
                        "baseline_days": 0.0,
                        "latest_utc": None,
                    }
                )
                continue
            try:
                row = dcon.execute(
                    f"""
                    SELECT COUNT(*), MIN(event_time), MAX(event_time)
                    FROM read_parquet('{glob_p}', union_by_name=true)
                    """
                ).fetchone()
                cnt = int(row[0]) if row else 0
                min_t = row[1] if row else None
                max_t = row[2] if row else None
                b_days = 0.0
                if min_t is not None and max_t is not None:
                    t1 = _as_utc(min_t)
                    t2 = _as_utc(max_t)
                    b_days = round(max(0.0, (t2 - t1).total_seconds() / 86400.0), 2)
                    stale_h = (now_utc - t2).total_seconds() / 3600.0
                else:
                    stale_h = 999.0
                status = "STALE" if stale_h > 48.0 else ("WARMUP" if b_days < 7.0 else "LIVE")
                results.append(
                    {
                        "connector": ds,
                        "family": family,
                        "label": label,
                        "status": status,
                        "rows": cnt,
                        "baseline_days": b_days,
                        "latest_utc": _as_utc(max_t).isoformat() if max_t else None,
                    }
                )
            except Exception as exc:
                results.append(
                    {
                        "connector": ds,
                        "family": family,
                        "label": label,
                        "status": f"ERROR:{type(exc).__name__}",
                        "rows": 0,
                        "baseline_days": 0.0,
                        "latest_utc": None,
                    }
                )
    finally:
        dcon.close()

    kicz = fetch_faa_kicz_advisories()
    results.append(
        {
            "connector": "faa_kicz",
            "family": "AIRSPACE_ADVISORY",
            "label": "FAA KICZ / EASA CZIB",
            "status": "LIVE" if kicz.get("status") == "OK" else str(kicz.get("status")),
            "rows": len(kicz.get("fir_mentions") or []),
            "baseline_days": 0.0,
            "latest_utc": kicz.get("fetched_at"),
        }
    )
    results.append(
        {
            "connector": "cdse_sentinel1",
            "family": "SAR_OPTICAL",
            "label": "Copernicus CDSE Sentinel-1 GRD",
            "status": "LIVE" if has_cdse_oauth else "CDSE_AUTH_MISSING",
            "rows": 0,
            "baseline_days": 0.0,
            "latest_utc": None,
        }
    )
    _ = conn
    return results
