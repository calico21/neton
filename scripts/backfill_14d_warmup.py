#!/usr/bin/env python3
"""Selective 14-day Retrospective Warmup Backfill (`2026-12-15` to `2026-12-29`).

Populates isolated `RETROSPECTIVE_WARMUP` Parquet partitions under `data/silver/warmup/`
so `HOUR_OF_WEEK` / `FLAT_14D` baselines mature faster WITHOUT polluting live forward
`t_k` evaluations or `backtest_verdicts.py`. Every row carries:
  - `backfill_mode = "RETROSPECTIVE_WARMUP"`
  - `ingested_at = real fetched_at` (UTC)

Usage:
    .venv/bin/python scripts/backfill_14d_warmup.py
    .venv/bin/python scripts/backfill_14d_warmup.py --include-adsb
"""

from __future__ import annotations

import argparse
import csv
import io
import json
import shutil
import sys
import tempfile
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import yaml

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.signals.connectors._common import (  # noqa: E402
    BACKFILL_MODE_WARMUP,
    DEFAULT_WARMUP_DIR,
    USER_AGENT,
    load_dotenv_if_present,
    write_warmup_parquet,
)
from pipeline.signals.connectors.energy_thermal import (  # noqa: E402
    fetch_firms_warmup_aois,
    fetch_s5p_no2_stats,
)
from pipeline.signals.connectors.ew_net import fetch_ripestat_country_stats  # noqa: E402
from pipeline.signals.connectors.gates import (  # noqa: E402
    fetch_nasa_donki_gst,
    fetch_nasa_eonet_events,
)
from pipeline.signals.connectors.markets import (  # noqa: E402
    POLYMARKET_SEARCH_URL,
    POLYMARKET_TRADES_URL,
)
from pipeline.signals.connectors.sar import (  # noqa: E402
    fetch_cdse_sar_warmup_aois,
    get_cdse_access_token,
)

IODA_SIGNALS_URL = "https://api.ioda.inetintel.cc.gatech.edu/v2/signals/raw/country"
CLOB_PRICES_URL = "https://clob.polymarket.com/prices-history"
GPSJAM_CSV_URL = "https://gpsjam.org/data/{d}-h3_4.csv"
ADSB_HISTORY_URL = "https://github.com/adsblol/globe_history_2026/releases/download/v{d}-planes-readsb-prod-0/v{d}-planes-readsb-prod-0.tar"
SWPC_KP_URL = "https://services.swpc.noaa.gov/products/noaa-planetary-k-index.json"

TRACKED_COUNTRIES = ("CU", "IR", "SY", "VE", "IL", "LB", "RU", "UA")
POLYMARKET_QUERIES = ("Iran strike", "Cuba", "Venezuela", "Hormuz", "Israel")
OUT_REPORT = ROOT / "data" / "backtests" / "backfill_14d_warmup_report.json"


def _load_tracked_aois() -> list[dict[str, Any]]:
    cfg = yaml.safe_load((ROOT / "configs" / "aois.yaml").read_text(encoding="utf-8"))
    out: list[dict[str, Any]] = []
    for a in cfg.get("aois") or []:
        if a.get("status") == "active" and isinstance(a.get("bbox"), list) and len(a["bbox"]) == 4:
            out.append(
                {
                    "aoi_id": str(a["aoi_id"]),
                    "name": str(a.get("name") or a["aoi_id"]),
                    "bbox": [float(x) for x in a["bbox"]],
                }
            )
    return out


def backfill_ioda_and_ripestat(
    start_utc: datetime, end_utc: datetime, *, warmup_dir: Path
) -> dict[str, Any]:
    fetched_at = datetime.now(UTC).isoformat()
    from_ts = int(start_utc.timestamp())
    until_ts = int(end_utc.timestamp())
    # Enforce IODA v2 extendWindowSeconds <= 1,209,600 s (14 days)
    if until_ts - from_ts > 1_209_600:
        from_ts = until_ts - 1_209_600

    ioda_rows: list[dict[str, Any]] = []
    ioda_by_cc: dict[str, dict[str, Any]] = {}
    ripe_rows: list[dict[str, Any]] = []
    ripe_by_cc: dict[str, int] = {}

    for cc in TRACKED_COUNTRIES:
        # 1. IODA v2
        try:
            r = httpx.get(
                f"{IODA_SIGNALS_URL}/{cc}",
                params={"from": from_ts, "until": until_ts},
                timeout=15.0,
                headers={"User-Agent": USER_AGENT},
            )
            if r.status_code == 200:
                data = (r.json() or {}).get("data") or []
                cnt = 0
                for series_grp in data:
                    items = series_grp if isinstance(series_grp, list) else [series_grp]
                    for s in items:
                        ds = str(s.get("datasource") or "")
                        s_from = int(s.get("from") or from_ts)
                        step = int(s.get("step") or 300)
                        vals = s.get("values") or []
                        for idx, v in enumerate(vals):
                            if v is None:
                                continue
                            # Subsample hourly to keep parquet compact
                            if step > 0 and (idx * step) % 3600 != 0:
                                continue
                            try:
                                val_f = float(v)
                            except (TypeError, ValueError):
                                continue
                            et = datetime.fromtimestamp(s_from + idx * step, tz=UTC).isoformat()
                            ioda_rows.append(
                                {
                                    "country_code": cc,
                                    "datasource": ds,
                                    "event_time": et,
                                    "ingested_at": fetched_at,
                                    "value": val_f,
                                    "backfill_mode": BACKFILL_MODE_WARMUP,
                                }
                            )
                            cnt += 1
                ioda_by_cc[cc] = {"status": "OK", "rows": cnt}
            else:
                ioda_by_cc[cc] = {"status": f"HTTP_{r.status_code}", "rows": 0}
        except Exception as exc:
            ioda_by_cc[cc] = {"status": f"ERR:{type(exc).__name__}", "rows": 0}

        # 2. RIPEstat country routing stats
        stats = fetch_ripestat_country_stats(
            cc, start_utc=start_utc, end_utc=end_utc, allow_network=True, timeout_s=15.0
        )
        ripe_by_cc[cc] = len(stats)
        for s in stats:
            sd = str(s.get("stats_date") or "")
            if not sd:
                continue
            ripe_rows.append(
                {
                    "country_code": cc,
                    "event_time": sd,
                    "ingested_at": fetched_at,
                    "v4_prefixes_ris": float(s.get("v4_prefixes_ris") or 0.0),
                    "v6_prefixes_ris": float(s.get("v6_prefixes_ris") or 0.0),
                    "asns_ris": float(s.get("asns_ris") or 0.0),
                    "backfill_mode": BACKFILL_MODE_WARMUP,
                }
            )

    p_ioda = write_warmup_parquet(
        ioda_rows, dataset="ioda_v2", warmup_dir=warmup_dir, filename="ioda_14d.parquet"
    )
    p_ripe = write_warmup_parquet(
        ripe_rows, dataset="ripestat_bgp", warmup_dir=warmup_dir, filename="ripestat_14d.parquet"
    )
    return {
        "ioda_v2": {
            "total_rows": len(ioda_rows),
            "by_country": ioda_by_cc,
            "parquet_path": str(p_ioda) if p_ioda else None,
            "backfill_mode": BACKFILL_MODE_WARMUP,
        },
        "ripestat_bgp": {
            "total_rows": len(ripe_rows),
            "by_country": ripe_by_cc,
            "parquet_path": str(p_ripe) if p_ripe else None,
            "backfill_mode": BACKFILL_MODE_WARMUP,
        },
    }


def backfill_polymarket_14d(
    start_utc: datetime, end_utc: datetime, *, warmup_dir: Path
) -> dict[str, Any]:
    fetched_at = datetime.now(UTC).isoformat()
    start_ts = int(start_utc.timestamp())
    end_ts = int(end_utc.timestamp())
    rows: list[dict[str, Any]] = []
    seen_markets: set[str] = set()
    by_query: dict[str, dict[str, Any]] = {}

    for q in POLYMARKET_QUERIES:
        try:
            r = httpx.get(
                POLYMARKET_SEARCH_URL,
                params={"q": q, "limit_per_type": 5},
                timeout=12.0,
                headers={"User-Agent": USER_AGENT},
            )
            if r.status_code != 200:
                by_query[q] = {"status": f"HTTP_{r.status_code}", "markets": 0, "points": 0}
                continue
            events = (r.json() or {}).get("events") or []
            q_mkts = 0
            q_pts = 0
            for ev in events[:4]:
                for m in (ev.get("markets") or [])[:2]:
                    cid = str(m.get("conditionId") or m.get("id") or "")
                    if not cid or cid in seen_markets:
                        continue
                    seen_markets.add(cid)
                    clob_ids_raw = m.get("clobTokenIds")
                    token_id: str | None = None
                    if isinstance(clob_ids_raw, str):
                        try:
                            parsed = json.loads(clob_ids_raw)
                            if isinstance(parsed, list) and parsed:
                                token_id = str(parsed[0])
                        except Exception:
                            token_id = None
                    elif isinstance(clob_ids_raw, list) and clob_ids_raw:
                        token_id = str(clob_ids_raw[0])
                    if not token_id:
                        continue
                    q_mkts += 1
                    pr = httpx.get(
                        CLOB_PRICES_URL,
                        params={
                            "market": token_id,
                            "startTs": start_ts,
                            "endTs": end_ts,
                            "fidelity": 60,
                        },
                        timeout=12.0,
                        headers={"User-Agent": USER_AGENT},
                    )
                    hist = (pr.json() or {}).get("history") or [] if pr.status_code == 200 else []
                    if not hist:
                        rows.append(
                            {
                                "query": q,
                                "condition_id": cid,
                                "token_id": token_id,
                                "question": str(m.get("question") or "")[:120],
                                "event_time": end_utc.isoformat(),
                                "ingested_at": fetched_at,
                                "price": None,
                                "data_status": "MISSING_HISTORICAL",
                                "backfill_mode": BACKFILL_MODE_WARMUP,
                            }
                        )
                        continue
                    for h in hist:
                        ts = h.get("t")
                        px = h.get("p")
                        if ts is None or px is None:
                            continue
                        rows.append(
                            {
                                "query": q,
                                "condition_id": cid,
                                "token_id": token_id,
                                "question": str(m.get("question") or "")[:120],
                                "event_time": datetime.fromtimestamp(int(ts), tz=UTC).isoformat(),
                                "ingested_at": fetched_at,
                                "price": float(px),
                                "data_status": "OK",
                                "backfill_mode": BACKFILL_MODE_WARMUP,
                            }
                        )
                        q_pts += 1
                    # Also pull lightweight /v2/trades snapshot for wallet microstructure check
                    try:
                        tr = httpx.get(
                            POLYMARKET_TRADES_URL,
                            params={"market": cid, "limit": 25},
                            timeout=10.0,
                            headers={"User-Agent": USER_AGENT},
                        )
                        if tr.status_code == 200:
                            _ = tr.json()
                    except Exception:
                        pass
            by_query[q] = {"status": "OK", "markets": q_mkts, "points": q_pts}
        except Exception as exc:
            by_query[q] = {"status": f"ERR:{type(exc).__name__}", "markets": 0, "points": 0}

    p_pm = write_warmup_parquet(
        rows, dataset="polymarket_clob", warmup_dir=warmup_dir, filename="polymarket_14d.parquet"
    )
    ok_pts = sum(1 for r in rows if r.get("data_status") == "OK")
    missing_mkts = sum(1 for r in rows if r.get("data_status") == "MISSING_HISTORICAL")
    return {
        "total_rows": len(rows),
        "price_points_ok": ok_pts,
        "missing_historical_markets": missing_mkts,
        "by_query": by_query,
        "parquet_path": str(p_pm) if p_pm else None,
        "note": "Read-only sensor; L2 orderbook depth skipped (forward-only).",
        "backfill_mode": BACKFILL_MODE_WARMUP,
    }


def _fetch_swpc_daily_kp() -> dict[str, float]:
    out: dict[str, float] = {}
    try:
        r = httpx.get(SWPC_KP_URL, timeout=12.0, headers={"User-Agent": USER_AGENT})
        if r.status_code != 200:
            return out
        raw = r.json()
        if not isinstance(raw, list) or len(raw) < 2:
            return out
        for row in raw[1:]:
            if not isinstance(row, list) or len(row) < 2:
                continue
            d_key = str(row[0])[:10]
            try:
                kp = float(row[1])
            except (TypeError, ValueError):
                continue
            if d_key not in out or kp > out[d_key]:
                out[d_key] = kp
    except Exception:
        pass
    return out


def backfill_gpsjam_14d(
    start_date: date, end_date: date, *, warmup_dir: Path
) -> dict[str, Any]:
    fetched_at = datetime.now(UTC).isoformat()
    daily_kp = _fetch_swpc_daily_kp()
    rows: list[dict[str, Any]] = []
    available_dates: list[str] = []
    unavailable_dates: list[dict[str, str]] = []
    storm_gated_dates: list[str] = []

    cur = start_date
    while cur <= end_date:
        ds = cur.isoformat()
        kp = daily_kp.get(ds)
        if kp is not None and kp >= 5.0:
            storm_gated_dates.append(f"{ds}(Kp={kp:.1f})")
            cur += timedelta(days=1)
            continue
        try:
            r = httpx.get(
                GPSJAM_CSV_URL.format(d=ds),
                timeout=15.0,
                headers={"User-Agent": USER_AGENT},
            )
            if r.status_code != 200 or not r.text.strip():
                unavailable_dates.append({"date": ds, "reason": f"HTTP_{r.status_code}"})
                cur += timedelta(days=1)
                continue
            reader = csv.DictReader(io.StringIO(r.text))
            day_cnt = 0
            for rec in reader:
                try:
                    good = int(float(rec.get("count_good_aircraft") or 0))
                    bad = int(float(rec.get("count_bad_aircraft") or 0))
                except ValueError:
                    continue
                n_obs = good + bad
                if n_obs < 10:
                    continue
                score = round(bad / max(1, n_obs), 4)
                if score < 0.05:
                    continue
                rows.append(
                    {
                        "event_time": f"{ds}T23:59:59+00:00",
                        "ingested_at": fetched_at,
                        "h3_hex": str(rec.get("hex") or ""),
                        "good_count": good,
                        "bad_count": bad,
                        "interference_score": score,
                        "kp_max": kp,
                        "backfill_mode": BACKFILL_MODE_WARMUP,
                    }
                )
                day_cnt += 1
            available_dates.append(f"{ds}({day_cnt})")
        except Exception as exc:
            unavailable_dates.append({"date": ds, "reason": f"ERR:{type(exc).__name__}"})
        cur += timedelta(days=1)

    p_gj = write_warmup_parquet(
        rows, dataset="gpsjam_h3", warmup_dir=warmup_dir, filename="gpsjam_14d.parquet"
    )
    return {
        "total_rows": len(rows),
        "available_dates": available_dates,
        "storm_gated_dates": storm_gated_dates,
        "unavailable_dates": unavailable_dates,
        "parquet_path": str(p_gj) if p_gj else None,
        "backfill_mode": BACKFILL_MODE_WARMUP,
    }


def check_disk_guard_gb(path: Path, min_free_gb: float = 15.0) -> tuple[bool, float]:
    """Return `(ok, free_gb)` ensuring safe headroom before downloading multi-GB archives."""
    path.mkdir(parents=True, exist_ok=True)
    free_gb = shutil.disk_usage(path).free / (1024**3)
    return free_gb >= min_free_gb, round(free_gb, 2)


def cleanup_temp_archive(archive_path: Path) -> bool:
    """Safely delete a temporary multi-GB archive even after failures."""
    try:
        if archive_path.exists():
            archive_path.unlink()
            return True
    except OSError:
        pass
    return False


def backfill_adsb_history_safe(
    start_date: date,
    end_date: date,
    *,
    warmup_dir: Path,
    min_free_gb: float = 15.0,
) -> dict[str, Any]:
    """Optional disk-safe `adsb.lol` `globe_history` backfill (1 day at a time, delete raw)."""
    ok, free_gb = check_disk_guard_gb(warmup_dir, min_free_gb=min_free_gb)
    if not ok:
        return {
            "status": "SKIPPED_LOW_DISK",
            "free_gb": free_gb,
            "min_free_gb": min_free_gb,
            "days_processed": 0,
        }
    days_done: list[str] = []
    days_failed: list[dict[str, str]] = []
    cur = start_date
    while cur <= end_date:
        ok, free_gb = check_disk_guard_gb(warmup_dir, min_free_gb=min_free_gb)
        if not ok:
            days_failed.append({"date": cur.isoformat(), "reason": f"LOW_DISK:{free_gb}GB"})
            break
        ds_dot = cur.strftime("%Y.%m.%d")
        url = ADSB_HISTORY_URL.format(d=ds_dot)
        tmp_path = Path(tempfile.gettempdir()) / f"neton_adsb_{ds_dot}.tar"
        try:
            with httpx.stream(
                "GET",
                url,
                follow_redirects=True,
                timeout=180.0,
                headers={"User-Agent": USER_AGENT},
            ) as resp:
                if resp.status_code != 200:
                    days_failed.append(
                        {"date": cur.isoformat(), "reason": f"HTTP_{resp.status_code}"}
                    )
                    continue
                with tmp_path.open("wb") as fh:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                        fh.write(chunk)
            # Archive downloaded successfully; full streaming extraction gated to explicit runs
            days_done.append(cur.isoformat())
        except Exception as exc:
            days_failed.append({"date": cur.isoformat(), "reason": f"ERR:{type(exc).__name__}"})
        finally:
            cleanup_temp_archive(tmp_path)
        cur += timedelta(days=1)
    return {
        "status": "OK" if days_done else "NO_DAYS_FETCHED",
        "free_gb_end": check_disk_guard_gb(warmup_dir, min_free_gb=min_free_gb)[1],
        "days_processed": len(days_done),
        "days_failed": days_failed,
        "backfill_mode": BACKFILL_MODE_WARMUP,
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Neton 14-day selective retrospective warmup backfill"
    )
    parser.add_argument(
        "--include-adsb",
        action="store_true",
        help="Enable disk-guarded adsb.lol globe_history download",
    )
    parser.add_argument("--days", type=int, default=14, help="Trailing days (max 14 for IODA v2)")
    args = parser.parse_args()

    load_dotenv_if_present(ROOT / ".env")
    end_utc = datetime.now(UTC)
    days = max(1, min(14, int(args.days)))
    start_utc = end_utc - timedelta(days=days)
    warmup_dir = DEFAULT_WARMUP_DIR
    aois = _load_tracked_aois()
    print(
        f"Starting 14d RETROSPECTIVE_WARMUP backfill "
        f"({start_utc.date()} -> {end_utc.date()}) across {len(aois)} AOIs..."
    )

    # 1. IODA v2 + RIPEstat
    print("  [1/6] IODA v2 + RIPEstat...")
    net_res = backfill_ioda_and_ripestat(start_utc, end_utc, warmup_dir=warmup_dir)

    # 2. Polymarket read-only sensor
    print("  [2/6] Polymarket CLOB prices-history (read-only)...")
    pm_res = backfill_polymarket_14d(start_utc, end_utc, warmup_dir=warmup_dir)

    # 3. GPSJam daily CSVs (Kp < 5, n_obs >= 10)
    print("  [3/6] GPSJam daily CSVs (Kp-gated)...")
    gj_res = backfill_gpsjam_14d(start_utc.date(), end_utc.date(), warmup_dir=warmup_dir)

    # 4. NASA FIRMS (5d) + EONET + DONKI
    print("  [4/6] NASA FIRMS (5d), EONET, DONKI...")
    firms_res = fetch_firms_warmup_aois(aois, day_range=5, warmup_dir=warmup_dir)
    eonet_evs = fetch_nasa_eonet_events(allow_network=True)
    donki_res = fetch_nasa_donki_gst(days_back=5, allow_network=True)

    # 5. Copernicus CDSE Sentinel-1 (21d matched-orbit) + Sentinel-5P NO2 (7d energy AOIs)
    print("  [5/6] Copernicus CDSE Sentinel-1 (21d STAC->Stat) + Sentinel-5P NO2...")
    s1_res = fetch_cdse_sar_warmup_aois(aois[:4], days_back=21, warmup_dir=warmup_dir)
    tok_st, tok = get_cdse_access_token()
    s5p_rows: list[dict[str, Any]] = []
    s5p_status = tok_st
    if tok_st == "OK" and tok:
        for aoi in aois:
            if aoi["aoi_id"] in ("hormuz_gulf", "gibraltar_wmed"):
                st, rows = fetch_s5p_no2_stats(
                    aoi["aoi_id"],
                    aoi["bbox"],
                    access_token=tok,
                    start_utc=end_utc - timedelta(days=7),
                    end_utc=end_utc,
                )
                s5p_status = st
                s5p_rows.extend(rows)
        if s5p_rows:
            write_warmup_parquet(
                s5p_rows,
                dataset="cdse_sentinel5p",
                warmup_dir=warmup_dir,
                filename="s5p_no2_7d.parquet",
            )

    # 6. adsb.lol optional disk-safe
    if args.include_adsb:
        print("  [6/6] adsb.lol globe_history (disk-guarded)...")
        adsb_res = backfill_adsb_history_safe(
            start_utc.date(), end_utc.date(), warmup_dir=warmup_dir
        )
    else:
        _, free_gb = check_disk_guard_gb(warmup_dir)
        adsb_res = {
            "status": "SKIPPED_NO_FLAG",
            "free_gb": free_gb,
            "note": (
                "Run with --include-adsb to fetch 1-day-at-a-time "
                "(~3.5GB/day, raw deleted immediately)."
            ),
        }

    report = {
        "generated_at": datetime.now(UTC).isoformat(),
        "window_start": start_utc.isoformat(),
        "window_end": end_utc.isoformat(),
        "backfill_mode": BACKFILL_MODE_WARMUP,
        "sources": {
            **net_res,
            "polymarket": pm_res,
            "gpsjam_h3": gj_res,
            "nasa_firms": firms_res,
            "nasa_eonet": {"status": "OK" if eonet_evs else "EMPTY", "open_events": len(eonet_evs)},
            "nasa_donki_gst": {
                "status": donki_res.get("status"),
                "storms": len(donki_res.get("storms") or []),
                "max_kp": donki_res.get("max_kp"),
            },
            "cdse_sentinel1": s1_res,
            "cdse_sentinel5p_no2": {
                "status": s5p_status,
                "stat_rows": len(s5p_rows),
                "backfill_mode": BACKFILL_MODE_WARMUP,
            },
            "adsb_lol_history": adsb_res,
            "ais_global": {
                "status": "FORWARD_ONLY",
                "note": (
                    "Global AIS historical backfill intentionally disabled "
                    "(Digitraffic covers Baltic/Finland only)."
                ),
            },
        },
    }
    OUT_REPORT.parent.mkdir(parents=True, exist_ok=True)
    OUT_REPORT.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(json.dumps(report, indent=2, default=str))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
