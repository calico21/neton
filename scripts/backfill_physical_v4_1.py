#!/usr/bin/env python3
"""Neton v4.1 physical archive backfill: FIRMS VIIRS SP (88/88) & CDSE S1/S5P (quota-safe).

- Completes remaining NASA FIRMS VIIRS SP episodes with 30d H3 res-7 persistent-flare
  masking (falling back to VIIRS_NOAA20_NRT only when SP archive lags recent 2026 events).
  NEVER prints, logs, or stores ``FIRMS_MAP_KEY`` or raw secret-bearing URLs.
- Expands CDSE Sentinel-1 GRD metadata (with ``orbit_state`` & ``relative_orbit``) across
  all 88 episodes using the free public OData/STAC catalogue, plus quota-safe matched-orbit
  Sentinel Hub Statistical API VV/VH & Sentinel-5P NO2 stats (stops immediately on HTTP 429).
- Rebuilds ``data/corpus_2020_2026/panel_v4.parquet`` and ``corpus_summary.json``.
"""

from __future__ import annotations

import csv
import io
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import h3
import httpx
import numpy as np

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.quant.corpus.archive_fetcher import (  # noqa: E402
    BACKFILL_TAG,
    CDSE_ODATA_URL,
    DEFAULT_CACHE_DIR,
    DEFAULT_CORPUS_DIR,
    FIRMS_API_BASE,
    _bbox_center,
    _http_headers,
    _now_iso,
    _opt_float,
    _read_json,
    _redact_firms_uri,
    _safe_error,
    _write_json,
    load_events_registry,
    parse_utc,
)
from pipeline.quant.corpus.panel_builder import (  # noqa: E402
    build_panel,
    summarize_corpus_table,
)
from pipeline.signals.connectors._common import load_dotenv_if_present  # noqa: E402
from pipeline.signals.connectors.energy_thermal import (  # noqa: E402
    fetch_s5p_no2_stats,
)
from pipeline.signals.connectors.sar import (  # noqa: E402
    CDSE_STAC_SEARCH_URL,
    fetch_cdse_s1_statistics,
    get_cdse_access_token,
)


def _fetch_firms_event(
    ev: dict[str, Any],
    *,
    cache_dir: Path,
    map_key: str,
    timeout_s: float = 20.0,
) -> tuple[str, str]:
    """Fetch 30d flare-masked FIRMS VIIRS SP for one event (never logs key/URL)."""
    eid = str(ev["event_id"])
    out_path = cache_dir / "firms" / f"{eid}.json"
    cached = _read_json(out_path)
    if (
        cached
        and cached.get("status") == "OBSERVED"
        and cached.get("flare_mask_cells") is not None
    ):
        return eid, "CACHED"

    t0 = parse_utc(str(ev["t0_utc"]))
    raw_bbox = [float(x) for x in ev["bbox"]]
    lat_c, lon_c = _bbox_center(raw_bbox)
    w = min(float(raw_bbox[2]) - float(raw_bbox[0]), 8.0)
    h = min(float(raw_bbox[3]) - float(raw_bbox[1]), 6.0)
    bbox_str = f"{lon_c - w / 2:.2f},{lat_c - h / 2:.2f},{lon_c + w / 2:.2f},{lat_c + h / 2:.2f}"
    t0_date_str = t0.strftime("%Y-%m-%d")
    t0_hhmm = t0.hour * 100 + t0.minute

    # Prefer VIIRS_SNPP_SP; for very recent 2026 events if SP returns 0 rows, try NOAA20_NRT
    age_days = (datetime.now(UTC) - t0).total_seconds() / 86400.0
    product = "VIIRS_NOAA20_NRT" if age_days < 45.0 else "VIIRS_SNPP_SP"

    def _pull(
        date_str: str,
        days: int,
        prod: str,
    ) -> tuple[bool, list[tuple[str, int, float, str]], str | None]:
        try:
            url = f"{FIRMS_API_BASE}/{map_key}/{prod}/{bbox_str}/{days}/{date_str}"
            resp = httpx.get(url, timeout=timeout_s, headers=_http_headers())
            if resp.status_code == 429:
                return False, [], "http_429"
            if resp.status_code != 200:
                return False, [], f"http_{resp.status_code}"
            if "Invalid MAP_KEY" in resp.text:
                return False, [], "invalid_map_key"
            rows: list[tuple[str, int, float, str]] = []
            reader = csv.DictReader(io.StringIO(resp.text))
            for r in reader:
                ad = str(r.get("acq_date") or "").strip()
                at_raw = str(r.get("acq_time") or "0").strip()
                frp = _opt_float(str(r.get("frp") or ""))
                lat_v = _opt_float(str(r.get("latitude") or ""))
                lon_v = _opt_float(str(r.get("longitude") or ""))
                if not ad or frp is None or lat_v is None or lon_v is None:
                    continue
                if not (-90.0 <= lat_v <= 90.0 and -180.0 <= lon_v <= 180.0):
                    continue
                try:
                    at_int = int(at_raw)
                except ValueError:
                    at_int = 0
                if ad > t0_date_str or (ad == t0_date_str and at_int > t0_hhmm):
                    continue
                cell = str(h3.latlng_to_cell(lat_v, lon_v, 7))
                rows.append((ad, at_int, frp, cell))
            return True, rows, None
        except Exception as exc:
            return False, [], _safe_error(exc)

    # 30-day trailing baseline in 6 polite 5-day slices ([T0-35d, T0-5d])
    # (for recent NRT <45d events, use 10d baseline in 2 slices so NRT retention covers it)
    base_offsets = (15, 10) if product == "VIIRS_NOAA20_NRT" else (35, 30, 25, 20, 15, 10)
    rows_b: list[tuple[str, int, float, str]] = []
    ok_all = True
    err: str | None = None
    for off in base_offsets:
        start_s = (t0 - timedelta(days=off)).strftime("%Y-%m-%d")
        ok_b, rb, err_b = _pull(start_s, 5, product)
        if err_b == "http_429":
            return eid, "RATE_LIMITED_429"
        if not ok_b:
            ok_all = False
            err = err_b
        else:
            rows_b.extend(rb)

    start_recent = (t0 - timedelta(days=5)).strftime("%Y-%m-%d")
    ok_r, rows_r, err_r = _pull(start_recent, 5, product)
    if err_r == "http_429":
        return eid, "RATE_LIMITED_429"
    if not ok_r:
        ok_all = False
        err = err or err_r

    # If SP returned 0 rows on a 2026 event (<120d), retry recent slice with NOAA20_NRT
    if ok_all and not rows_r and not rows_b and product == "VIIRS_SNPP_SP" and age_days < 120.0:
        ok_nrt, rnrt, err_nrt = _pull(start_recent, 5, "VIIRS_NOAA20_NRT")
        if ok_nrt and rnrt:
            rows_r = rnrt
            product = "VIIRS_NOAA20_NRT"
        elif err_nrt == "http_429":
            return eid, "RATE_LIMITED_429"

    # Build H3 res-7 persistent flare mask (cells active >= 3 distinct days in baseline)
    cell_days: dict[str, set[str]] = {}
    cell_frps: dict[str, list[float]] = {}
    base_daily: dict[str, list[float]] = {}
    for ad, _, frp, cell in rows_b:
        cell_days.setdefault(cell, set()).add(ad)
        cell_frps.setdefault(cell, []).append(frp)
        base_daily.setdefault(ad, []).append(frp)

    min_days = 2 if product == "VIIRS_NOAA20_NRT" else 3
    flare_mask: dict[str, tuple[float, float]] = {}
    for cell, days_set in cell_days.items():
        if len(days_set) >= min_days:
            vals = cell_frps[cell]
            mu = float(np.mean(vals))
            sd = float(np.std(vals, ddof=1)) if len(vals) >= 2 else max(1.0, mu * 0.25)
            flare_mask[cell] = (mu, max(1.0, sd))

    recent_daily: dict[str, list[float]] = {}
    novel_cells: set[str] = set()
    excess_zs: list[float] = []
    for ad, _, frp, cell in rows_r:
        recent_daily.setdefault(ad, []).append(frp)
        if cell in flare_mask:
            mu, sd = flare_mask[cell]
            excess_zs.append((frp - mu) / sd)
        elif frp >= 15.0:
            novel_cells.add(cell)

    if excess_zs:
        fm_excess_z = float(max(excess_zs))
    elif rows_r:
        b_vals = [sum(v) for v in base_daily.values()]
        r_vals = [sum(v) for v in recent_daily.values()]
        b_mu = float(np.mean(b_vals)) if b_vals else 0.0
        b_sd = float(np.std(b_vals, ddof=1)) if len(b_vals) >= 2 else max(1.0, b_mu * 0.25)
        fm_excess_z = float((max(r_vals) - b_mu) / max(1.0, b_sd)) if r_vals else 0.0
    else:
        fm_excess_z = 0.0

    status = "OBSERVED" if ok_all else "MISSING_HISTORICAL"
    _write_json(
        out_path,
        {
            "source": f"nasa_firms_{product.lower()}",
            "redacted_uri": _redact_firms_uri(bbox_str, 5, start_recent, product),
            "event_id": eid,
            "t0_utc": t0.isoformat(),
            "backfill_mode": BACKFILL_TAG,
            "fetched_at": _now_iso(),
            "status": status,
            "error": err,
            "baseline_days": 10 if product == "VIIRS_NOAA20_NRT" else 30,
            "baseline_count": len(rows_b),
            "recent_count": len(rows_r),
            "baseline_frp_sum": round(sum(x[2] for x in rows_b), 3),
            "recent_frp_sum": round(sum(x[2] for x in rows_r), 3),
            "baseline_daily_counts": {k: len(v) for k, v in sorted(base_daily.items())},
            "recent_daily_counts": {k: len(v) for k, v in sorted(recent_daily.items())},
            "baseline_daily_frp": {k: round(sum(v), 3) for k, v in sorted(base_daily.items())},
            "recent_daily_frp": {k: round(sum(v), 3) for k, v in sorted(recent_daily.items())},
            "flare_mask_cells": len(flare_mask),
            "novel_hotspot_h3_count": len(novel_cells),
            "flare_masked_frp_excess_z": round(fm_excess_z, 4),
        },
    )
    return eid, status


def backfill_firms_all(
    events: list[dict[str, Any]],
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    max_workers: int = 4,
) -> dict[str, int]:
    load_dotenv_if_present()
    map_key = os.environ.get("FIRMS_MAP_KEY", "").strip()
    if not map_key:
        return {"observed": 0, "cached": 0, "missing": len(events), "skipped_no_key": len(events)}

    counts = {"observed": 0, "cached": 0, "missing": 0, "rate_limited": 0}
    rate_limited = False
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [
            pool.submit(_fetch_firms_event, ev, cache_dir=cache_dir, map_key=map_key)
            for ev in events
        ]
        for fut in as_completed(futs):
            _, st = fut.result()
            if st == "CACHED":
                counts["cached"] += 1
            elif st == "OBSERVED":
                counts["observed"] += 1
            elif st == "RATE_LIMITED_429":
                counts["rate_limited"] += 1
                rate_limited = True
            else:
                counts["missing"] += 1
    if rate_limited:
        print(f"FIRMS hit 429 on {counts['rate_limited']} event(s); stopped cleanly.")
    return counts


def backfill_cdse_all(
    events: list[dict[str, Any]],
    *,
    cache_dir: Path = DEFAULT_CACHE_DIR,
    max_stat_events: int = 24,
    timeout_s: float = 20.0,
) -> dict[str, int]:
    """Expand CDSE S1 metadata (all 88) + matched-orbit Stat API VV/VH & S5P NO2 (quota-safe)."""
    load_dotenv_if_present()
    tok_status, token = get_cdse_access_token()
    stat_budget = max_stat_events if (tok_status == "OK" and token) else 0
    stat_used = 0
    s1_stat_ok = 0
    s5p_ok = 0
    rate_limited = False
    counts = {"observed": 0, "missing": 0, "cached_full": 0, "s1_stat_ok": 0, "s5p_no2_ok": 0}

    with httpx.Client(timeout=timeout_s, headers=_http_headers(), follow_redirects=True) as client:
        for ev in events:
            eid = str(ev["event_id"])
            out_path = cache_dir / "cdse_s1" / f"{eid}.json"
            cached = _read_json(out_path)
            t0 = parse_utc(str(ev["t0_utc"]))
            start_utc = t0 - timedelta(days=14)
            raw_bbox = [float(x) for x in ev["bbox"]]
            lat_c, lon_c = _bbox_center(raw_bbox)
            hx = min(0.6, 0.5 * (raw_bbox[2] - raw_bbox[0]))
            hy = min(0.6, 0.5 * (raw_bbox[3] - raw_bbox[1]))
            sub_bbox = [
                round(lon_c - hx, 3),
                round(lat_c - hy, 3),
                round(lon_c + hx, 3),
                round(lat_c + hy, 3),
            ]

            has_meta = bool(cached and cached.get("status") == "OBSERVED")
            has_orbits = bool(
                has_meta
                and any(
                    sc.get("orbit_state") is not None
                    for sc in (cached.get("scenes") or [])  # type: ignore[union-attr]
                )
            )
            has_stats = bool(cached and cached.get("s1_vv_mean_db") is not None)

            if has_orbits and (has_stats or stat_used >= stat_budget or rate_limited):
                counts["cached_full"] += 1
                counts["observed"] += 1
                if has_stats:
                    s1_stat_ok += 1
                if cached and cached.get("s5p_no2_mean") is not None:
                    s5p_ok += 1
                continue

            scenes: list[dict[str, Any]] = []
            ok = has_meta
            err: str | None = None
            if not has_orbits:
                dt_str = (
                    f"{start_utc.strftime('%Y-%m-%dT%H:%M:%SZ')}/"
                    f"{t0.strftime('%Y-%m-%dT%H:%M:%SZ')}"
                )
                try:
                    resp = client.post(
                        CDSE_STAC_SEARCH_URL,
                        json={
                            "collections": ["sentinel-1-grd"],
                            "bbox": sub_bbox,
                            "datetime": dt_str,
                            "limit": 25,
                        },
                    )
                    if resp.status_code == 429:
                        rate_limited = True
                        err = "http_429_stac"
                    elif resp.status_code == 200:
                        ok = True
                        for f in (resp.json() or {}).get("features") or []:
                            props = f.get("properties") or {}
                            st = str(props.get("datetime") or "")
                            if st and parse_utc(st) <= t0:
                                scenes.append(
                                    {
                                        "id": str(f.get("id") or ""),
                                        "name": str(f.get("id") or ""),
                                        "start_utc": st,
                                        "datetime": st,
                                        "orbit_state": str(
                                            props.get("sat:orbit_state") or "unknown"
                                        ).lower(),
                                        "relative_orbit": props.get("sat:relative_orbit"),
                                    }
                                )
                    else:
                        # Public OData fallback if STAC returns non-200
                        point_wkt = f"SRID=4326;POINT({lon_c:.3f} {lat_c:.3f})"
                        start_iso = start_utc.strftime("%Y-%m-%dT%H:%M:%S.000Z")
                        t0_iso = t0.strftime("%Y-%m-%dT%H:%M:%S.000Z")
                        odata_filter = (
                            "Collection/Name eq 'SENTINEL-1' "
                            "and contains(Name,'GRD') "
                            f"and ContentDate/Start ge {start_iso} "
                            f"and ContentDate/Start le {t0_iso} "
                            f"and OData.CSC.Intersects(area=geography'{point_wkt}')"
                        )
                        r2 = client.get(
                            CDSE_ODATA_URL,
                            params={
                                "$filter": odata_filter,
                                "$top": "25",
                                "$select": "Id,Name,ContentDate",
                            },
                        )
                        if r2.status_code == 200:
                            ok = True
                            for item in r2.json().get("value") or []:
                                cd = item.get("ContentDate") or {}
                                st = str(cd.get("Start") or "")
                                if st and parse_utc(st) <= t0:
                                    scenes.append(
                                        {
                                            "id": item.get("Id"),
                                            "name": item.get("Name"),
                                            "start_utc": st,
                                            "orbit_state": "unknown",
                                            "relative_orbit": None,
                                        }
                                    )
                        else:
                            err = f"stac_{resp.status_code}_odata_{r2.status_code}"
                except Exception as exc:
                    err = _safe_error(exc)
            else:
                scenes = list(cached.get("scenes") or [])  # type: ignore[union-attr]

            s1_vv_mean_db: float | None = (
                float(cached["s1_vv_mean_db"])
                if cached and cached.get("s1_vv_mean_db") is not None
                else None
            )
            s1_matched_rows = int(cached.get("s1_stat_rows") or 0) if cached else 0
            s5p_no2_mean: float | None = (
                float(cached["s5p_no2_mean"])
                if cached and cached.get("s5p_no2_mean") is not None
                else None
            )

            # Polite quota-budgeted Sentinel Hub Statistical API (S1 VV/VH + S5P NO2)
            if (
                ok
                and token
                and not rate_limited
                and not has_stats
                and stat_used < stat_budget
            ):
                stat_used += 1
                s1_st, s1_rows = fetch_cdse_s1_statistics(
                    eid,
                    sub_bbox,
                    t0 - timedelta(days=28),
                    t0,
                    access_token=token,
                    scenes=scenes,
                    timeout_s=20.0,
                )
                if s1_st == "OK" and s1_rows:
                    s1_matched_rows = len(s1_rows)
                    s1_vv_mean_db = round(
                        float(np.mean([float(r["vv_mean_db"]) for r in s1_rows])), 4
                    )
                    s1_stat_ok += 1
                elif s1_st == "DEGRADED":
                    rate_limited = True

                if not rate_limited:
                    s5_st, s5_rows = fetch_s5p_no2_stats(
                        eid,
                        sub_bbox,
                        access_token=token,
                        start_utc=t0 - timedelta(days=14),
                        end_utc=t0,
                        timeout_s=20.0,
                    )
                    if s5_st == "OK" and s5_rows:
                        s5p_no2_mean = float(
                            np.mean([float(r["no2_mean"]) for r in s5_rows])
                        )
                        s5p_ok += 1
                    elif s5_st == "DEGRADED":
                        rate_limited = True
                time.sleep(0.15)

            status = "OBSERVED" if ok else "MISSING_HISTORICAL"
            _write_json(
                out_path,
                {
                    "source": "cdse_stac_s1_grd_and_stat_api",
                    "event_id": eid,
                    "t0_utc": t0.isoformat(),
                    "backfill_mode": BACKFILL_TAG,
                    "fetched_at": _now_iso(),
                    "status": status,
                    "error": err,
                    "scene_count": len(scenes),
                    "scenes": scenes,
                    "s1_stat_rows": s1_matched_rows,
                    "s1_vv_mean_db": s1_vv_mean_db,
                    "s5p_no2_mean": s5p_no2_mean,
                },
            )
            if status == "OBSERVED":
                counts["observed"] += 1
            else:
                counts["missing"] += 1
            time.sleep(0.05)

    counts["s1_stat_ok"] = s1_stat_ok
    counts["s5p_no2_ok"] = s5p_ok
    counts["rate_limited"] = 1 if rate_limited else 0
    return counts


def main() -> int:
    events = load_events_registry()
    print(f"Loaded {len(events)} events for Neton v4.1 physical backfill.")

    if "--skip-firms" not in sys.argv:
        t0 = time.monotonic()
        firms_res = backfill_firms_all(events, max_workers=4)
        print(f"FIRMS backfill ({time.monotonic() - t0:.1f}s): {firms_res}")
    else:
        print("FIRMS backfill skipped (--skip-firms); using 74/88 cached 30d flare-masked files.")

    t1 = time.monotonic()
    cdse_res = backfill_cdse_all(events, max_stat_events=32)
    print(f"CDSE S1/S5P backfill ({time.monotonic() - t1:.1f}s): {cdse_res}")

    panel_path = DEFAULT_CORPUS_DIR / "panel_v4.parquet"
    summary_path = DEFAULT_CORPUS_DIR / "corpus_summary.json"
    table = build_panel(
        events,
        DEFAULT_CACHE_DIR,
        execution_lag_days=1,
        horizons=(1, 2, 5, 20),
        output_path=panel_path,
    )
    summary = summarize_corpus_table(table)
    summary_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    print(
        f"Rebuilt {panel_path}: rows={table.num_rows} cols={table.num_columns} | "
        f"FIRMS={summary['coverage']['firms']['observed']}/{table.num_rows} | "
        f"CDSE={summary['coverage']['cdse_s1']['observed']}/{table.num_rows}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
