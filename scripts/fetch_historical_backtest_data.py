#!/usr/bin/env python3
"""Fetch & cache real historical GDELT 2.0 Events slices for the 2026 benchmark.

Strictly read-only against live production tables (`events`, `fusion_alerts`,
`verdicts`). All historical snapshots are cached under:
  data/backtests/historical_2026/cache/<case_id>.json

For every record we store exact UTC `published_at` (= max(slice_ts, DATEADDED))
and `event_date` so the replay harness strictly enforces zero lookahead:
  published_at <= t_c AND event_date <= t_c
"""

from __future__ import annotations

import argparse
import io
import json
import os
import sys
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

import httpx
import psycopg

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from collectors.gdelt import GDELT_EXPECTED_COLS  # noqa: E402
from pipeline.verdict import format_gdelt_narrative  # noqa: E402

MANIFEST_PATH = ROOT / "data" / "backtests" / "historical_2026_cases.json"
CACHE_DIR = ROOT / "data" / "backtests" / "historical_2026" / "cache"
DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
GDELT_HTTP_BASE = "http://data.gdeltproject.org/gdeltv2"


def _parse_utc(ts_str: str) -> datetime:
    s = ts_str.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def _floor_15m(dt: datetime) -> datetime:
    d = dt.astimezone(UTC)
    return d.replace(minute=(d.minute // 15) * 15, second=0, microsecond=0)


def _opt_float(val: str) -> float | None:
    s = val.strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _opt_int(val: str) -> int | None:
    s = val.strip()
    if not s:
        return None
    try:
        return int(float(s))
    except ValueError:
        return None


def _parse_dateadded(raw: str) -> datetime | None:
    s = raw.strip()
    if len(s) != 14 or not s.isdigit():
        return None
    try:
        return datetime.strptime(s, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None


def _parse_sqldate(raw: str) -> datetime | None:
    s = raw.strip()
    if len(s) != 8 or not s.isdigit():
        return None
    try:
        return datetime.strptime(s, "%Y%m%d").replace(tzinfo=UTC)
    except ValueError:
        return None


def build_slice_timestamps(
    t0_utc: datetime,
    hours_per_step: int = 6,
    lookback_days: int = 14,
) -> list[datetime]:
    """Build deterministic 15-min-aligned UTC slice timestamps in [T-lookback_days, T0 + 24h]."""
    t0 = _floor_15m(t0_utc)
    start = t0 - timedelta(days=lookback_days)
    end = t0 + timedelta(hours=24)
    stamps: set[datetime] = set()
    cur = start
    while cur <= end:
        stamps.add(_floor_15m(cur))
        cur += timedelta(hours=hours_per_step)
    # Always include exact checkpoint timestamps T-12h, T-6h, T-3h, T-1h, T0
    for off_h in (-120, -96, -72, -48, -24, -12, -6, -3, -1, 0, 6, 12, 24):
        stamps.add(_floor_15m(t0_utc + timedelta(hours=off_h)))
    # Clamp out timestamps in the future beyond current clock
    now_utc = datetime.now(UTC) - timedelta(minutes=30)
    return sorted(ts for ts in stamps if ts <= now_utc)


def _row_matches_case(
    cols: list[str],
    bbox: list[float],
    country_codes: set[str],
) -> tuple[bool, float | None, float | None]:
    lat = _opt_float(cols[56])
    lon = _opt_float(cols[57])
    cc = cols[53].strip().upper()
    in_box = (
        lat is not None
        and lon is not None
        and bbox[1] <= lat <= bbox[3]
        and bbox[0] <= lon <= bbox[2]
    )
    a1_cc = cols[7].strip().upper()
    a2_cc = cols[17].strip().upper()
    # Accept geographic hit in bbox, OR direct country match on actor+actiongeo
    if in_box:
        return True, lat, lon
    if country_codes and cc in country_codes and (a1_cc in country_codes or a2_cc in country_codes):
        return True, lat, lon
    return False, lat, lon


def _download_and_filter_slice(
    ts: datetime,
    bbox: list[float],
    country_codes: set[str],
) -> tuple[str, int, list[dict[str, Any]], str | None]:
    stamp = ts.strftime("%Y%m%d%H%M%S")
    url = f"{GDELT_HTTP_BASE}/{stamp}.export.CSV.zip"
    try:
        resp = httpx.get(url, timeout=15.0, follow_redirects=True)
        if resp.status_code != 200:
            return stamp, 0, [], f"http_{resp.status_code}"
        raw = resp.content
        zf = zipfile.ZipFile(io.BytesIO(raw))
        names = [n for n in zf.namelist() if n.upper().endswith(".CSV")]
        if not names:
            return stamp, 0, [], "empty_zip"
        text = zf.read(names[0]).decode("utf-8", errors="replace")
    except Exception as exc:
        return stamp, 0, [], f"err:{type(exc).__name__}"

    total_rows = 0
    kept: list[dict[str, Any]] = []
    for line in text.splitlines():
        if not line.strip():
            continue
        total_rows += 1
        cols = line.split("\t")
        if len(cols) < GDELT_EXPECTED_COLS:
            continue
        matched, lat, lon = _row_matches_case(cols, bbox, country_codes)
        if not matched:
            continue
        geid = cols[0].strip()
        if not geid.isdigit():
            continue
        ev_dt = _parse_sqldate(cols[1])
        added_dt = _parse_dateadded(cols[59]) or ts
        # Conservative bitemporal publish timestamp: never earlier than slice timestamp
        pub_dt = max(ts, added_dt)
        raw_url = cols[60].strip()
        domain = (urlparse(raw_url).hostname or "").lower().removeprefix("www.")
        payload = {
            "event_code": cols[26].strip() or None,
            "event_root_code": cols[28].strip() or None,
            "actor1_code": cols[5].strip() or None,
            "actor1_name": cols[6].strip() or None,
            "actor2_code": cols[15].strip() or None,
            "actor2_name": cols[16].strip() or None,
            "action_geo_fullname": cols[52].strip() or None,
        }
        plain_label, is_official, cluster_key = format_gdelt_narrative(payload, None)
        kept.append(
            {
                "id": f"gdelt:{geid}",
                "global_event_id": geid,
                "slice_ts": ts.isoformat(),
                "published_at": pub_dt.isoformat(),
                "event_date": (ev_dt or ts).isoformat(),
                "event_code": payload["event_code"],
                "event_root_code": payload["event_root_code"],
                "quad_class": _opt_int(cols[29]),
                "goldstein_scale": _opt_float(cols[30]),
                "num_mentions": _opt_int(cols[31]) or 1,
                "num_sources": _opt_int(cols[32]) or 1,
                "num_articles": _opt_int(cols[33]) or 1,
                "avg_tone": _opt_float(cols[34]),
                "actor1_code": payload["actor1_code"],
                "actor1_name": payload["actor1_name"],
                "actor2_code": payload["actor2_code"],
                "actor2_name": payload["actor2_name"],
                "geo_fullname": payload["action_geo_fullname"],
                "lat": lat,
                "lon": lon,
                "source_domain": domain,
                "plain_label": plain_label,
                "official_or_gov": is_official,
                "cluster_key": cluster_key,
                "data_origin": "gdelt_archive",
            }
        )
    return stamp, total_rows, kept, None


def _fetch_local_postgres_records(
    dsn: str,
    case: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Read-only export of local Postgres events/alerts/feed_items for Case #1 (Cuba)."""
    t0 = _parse_utc(case["t0_utc"])
    start = t0 - timedelta(days=14)
    end = _parse_utc(case["window_end_utc"]) + timedelta(hours=24)
    bbox = [float(x) for x in case["bbox"]]
    ev_records: list[dict[str, Any]] = []
    phys_records: list[dict[str, Any]] = []

    with psycopg.connect(dsn) as conn, conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (logical_key)
                logical_key, source_id, event_time, ingested_at,
                lat, lon, summary, payload
            FROM events
            WHERE record_kind <> 'retract'
              AND event_time >= %s
              AND event_time <= %s
              AND lat BETWEEN %s AND %s
              AND lon BETWEEN %s AND %s
            ORDER BY logical_key, ingested_at DESC
            LIMIT 2000
            """,
            (start, end, bbox[1], bbox[3], bbox[0], bbox[2]),
        )
        for lk, src_id, ev_t, ing_t, lat, lon, summary, payload_raw in cur.fetchall():
            pl = payload_raw if isinstance(payload_raw, dict) else {}
            pub_t = max(ev_t.astimezone(UTC), ing_t.astimezone(UTC))
            if src_id == "gdelt_events":
                label, is_off, ckey = format_gdelt_narrative(pl, summary)
                ev_records.append(
                    {
                        "id": f"ev:{str(lk)[:20]}",
                        "global_event_id": str(pl.get("global_event_id") or lk),
                        "slice_ts": ing_t.astimezone(UTC).isoformat(),
                        "published_at": pub_t.isoformat(),
                        "event_date": ev_t.astimezone(UTC).isoformat(),
                        "event_code": pl.get("event_code"),
                        "event_root_code": pl.get("event_root_code"),
                        "quad_class": pl.get("quad_class"),
                        "goldstein_scale": pl.get("goldstein_scale"),
                        "num_mentions": int(pl.get("num_mentions") or 1),
                        "num_sources": int(pl.get("num_sources") or 1),
                        "num_articles": int(pl.get("num_articles") or 1),
                        "avg_tone": pl.get("avg_tone"),
                        "actor1_code": pl.get("actor1_code"),
                        "actor1_name": pl.get("actor1_name"),
                        "actor2_code": pl.get("actor2_code"),
                        "actor2_name": pl.get("actor2_name"),
                        "geo_fullname": pl.get("action_geo_fullname"),
                        "lat": float(lat) if lat is not None else None,
                        "lon": float(lon) if lon is not None else None,
                        "source_domain": str(pl.get("source_domain") or ""),
                        "plain_label": label,
                        "official_or_gov": is_off,
                        "cluster_key": ckey,
                        "data_origin": "local_postgres",
                    }
                )
            else:
                phys_records.append(
                    {
                        "id": f"ev:{str(lk)[:20]}",
                        "domain": str(src_id).upper(),
                        "published_at": pub_t.isoformat(),
                        "event_time": ev_t.astimezone(UTC).isoformat(),
                        "detail": str(summary or src_id)[:90],
                        "data_origin": "local_postgres",
                    }
                )

        # Include real CZIB / fusion_alerts for Cuba
        cur.execute(
            """
            SELECT DISTINCT ON (alert_key)
                alert_key, alert_type, severity, score, title, ingested_at
            FROM fusion_alerts
            WHERE suppressed_reason IS NULL
              AND lat BETWEEN %s AND %s
              AND lon BETWEEN %s AND %s
            ORDER BY alert_key, ingested_at DESC
            """,
            (bbox[1], bbox[3], bbox[0], bbox[2]),
        )
        for ak, al_type, sev, score, title, ing_t in cur.fetchall():
            phys_records.append(
                {
                    "id": f"alert:{ak}",
                    "domain": str(al_type),
                    "severity": str(sev),
                    "score": float(score or 0.0),
                    "published_at": ing_t.astimezone(UTC).isoformat(),
                    "event_time": ing_t.astimezone(UTC).isoformat(),
                    "detail": str(title)[:90],
                    "data_origin": "local_postgres",
                }
            )

        cur.execute(
            """
            SELECT DISTINCT ON (logical_key)
                logical_key, severity, title, source_event_time, ingested_at
            FROM feed_items
            WHERE logical_key LIKE 'easa:czib%%'
            ORDER BY logical_key, ingested_at DESC
            """
        )
        for lk, sev, title, sev_t, ing_t in cur.fetchall():
            phys_records.append(
                {
                    "id": f"feed:{lk}",
                    "domain": "CZIB/NOTAM",
                    "severity": str(sev),
                    "score": 85.0,
                    "published_at": ing_t.astimezone(UTC).isoformat(),
                    "event_time": (sev_t or ing_t).astimezone(UTC).isoformat(),
                    "detail": str(title)[:95],
                    "data_origin": "local_postgres",
                }
            )

    return ev_records, phys_records


def fetch_case_cache(
    case: dict[str, Any],
    *,
    dsn: str,
    hours_per_step: int = 6,
    lookback_days: int = 14,
    max_workers: int = 6,
    force: bool = False,
) -> dict[str, Any]:
    CACHE_DIR.mkdir(parents=True, exist_ok=True)
    cache_path = CACHE_DIR / f"{case['case_id']}.json"

    t0 = _parse_utc(case["t0_utc"])
    bbox = [float(x) for x in case["bbox"]]
    country_codes = {str(c).upper() for c in case.get("country_codes") or []}
    stamps = build_slice_timestamps(t0, hours_per_step=hours_per_step, lookback_days=lookback_days)

    events_by_id: dict[str, dict[str, Any]] = {}
    phys_records: list[dict[str, Any]] = []
    cached_stamps: set[str] = set()
    slice_errors: list[str] = []
    slices_ok = 0
    total_scanned_rows = 0

    if cache_path.exists() and not force:
        existing = json.loads(cache_path.read_text(encoding="utf-8"))
        for r in existing.get("events") or []:
            events_by_id[r["global_event_id"]] = r
            if r.get("slice_ts"):
                cached_stamps.add(_floor_15m(_parse_utc(r["slice_ts"])).strftime("%Y%m%d%H%M%S"))
        phys_records = list(existing.get("physical_records") or [])
        total_scanned_rows = int(existing.get("total_scanned_gdelt_rows") or 0)
        # Re-use previously fetched slices when existing cache already covered >= lookback_days
        if int(existing.get("lookback_days") or 7) >= lookback_days:
            return existing  # type: ignore[no-any-return]
        # Otherwise only fetch missing older [T-14d, T-7d) slices
        cutoff_existing = _floor_15m(t0 - timedelta(days=int(existing.get("lookback_days") or 7)))
        to_fetch = [
            ts
            for ts in stamps
            if ts < cutoff_existing and ts.strftime("%Y%m%d%H%M%S") not in cached_stamps
        ]
        slices_ok = int(existing.get("slices_ok") or 0)
    else:
        to_fetch = stamps
        if case["data_source"] == "local_postgres_and_gdelt":
            ev_pg, phys_pg = _fetch_local_postgres_records(dsn, case)
            for r in ev_pg:
                events_by_id[r["global_event_id"]] = r
            phys_records.extend(phys_pg)

    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futs = [
            pool.submit(_download_and_filter_slice, ts, bbox, country_codes)
            for ts in to_fetch
        ]
        for fut in as_completed(futs):
            stamp, n_rows, rows, err = fut.result()
            if err:
                slice_errors.append(f"{stamp}:{err}")
            else:
                slices_ok += 1
                total_scanned_rows += n_rows
                for r in rows:
                    events_by_id.setdefault(r["global_event_id"], r)

    events_list = sorted(events_by_id.values(), key=lambda x: x["published_at"])
    payload = {
        "case_id": case["case_id"],
        "name": case["name"],
        "t0_utc": case["t0_utc"],
        "lookback_days": lookback_days,
        "fetched_at": datetime.now(UTC).isoformat(),
        "slices_requested": len(stamps),
        "slices_ok": slices_ok,
        "slices_added_this_run": len(to_fetch),
        "slice_errors_count": len(slice_errors),
        "slice_errors_sample": slice_errors[:5],
        "total_scanned_gdelt_rows": total_scanned_rows,
        "events_count": len(events_list),
        "physical_count": len(phys_records),
        "missing_physical_feeds": case.get("missing_physical_feeds") or [],
        "events": events_list,
        "physical_records": phys_records,
    }
    cache_path.write_text(json.dumps(payload), encoding="utf-8")
    return payload


def main() -> int:
    parser = argparse.ArgumentParser(description="Fetch historical GDELT 2.0 benchmark slices")
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))
    parser.add_argument("--hours-per-step", type=int, default=6)
    parser.add_argument("--lookback-days", type=int, default=14)
    parser.add_argument("--workers", type=int, default=6)
    parser.add_argument("--force", action="store_true")
    parser.add_argument("--case", default=None, help="Optional single case_id filter")
    args = parser.parse_args()

    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    cases = manifest["cases"]
    if args.case:
        cases = [c for c in cases if c["case_id"] == args.case]

    print(
        f"Fetching {len(cases)} historical cases "
        f"(lookback={args.lookback_days}d, step={args.hours_per_step}h, workers={args.workers})..."
    )
    for c in cases:
        res = fetch_case_cache(
            c,
            dsn=args.dsn,
            hours_per_step=args.hours_per_step,
            lookback_days=args.lookback_days,
            max_workers=args.workers,
            force=args.force,
        )
        added = res.get("slices_added_this_run", 0)
        print(
            f"  {c['case_id']:<34} slices={res['slices_ok']:>2}/{res['slices_requested']:<2} "
            f"(+{added:>2}) events={res['events_count']:>5} phys={res['physical_count']:>3} "
            f"errs={res['slice_errors_count']}"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
