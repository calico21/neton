"""GPSJam daily GNSS interference collector (H3 r4, time_precision='day').

Formula: score = max(0, bad - 1) / (good + bad).
Always cross-reference NOAA SWPC Kp index to avoid solar-storm false positives!
"""

from __future__ import annotations

import csv
import io
from datetime import UTC, datetime, timedelta
from typing import Any

import h3
import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import ensure_aoi_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import safe_int, sync_source_from_registry_tx
from contracts.core import AoiConfig
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "gpsjam"
MANIFEST_URL = "https://gpsjam.org/data/manifest.csv"


def compute_gpsjam_score(good: int, bad: int) -> float:
    total = good + bad
    if total <= 0:
        return 0.0
    return max(0, bad - 1) / float(total)


def ingest_gpsjam_csv(
    *,
    raw_bytes: bytes,
    uri: str,
    report_date: str,
    fetched_at: datetime,
    aoi: AoiConfig,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    ingested_at: datetime | None = None,
    min_score: float = 0.02,
    max_rows: int = 1200,
) -> int:
    eff_tk = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=SOURCE_ID,
        uri=uri,
        content_type="text/csv",
        fetched_at=fetched_at,
    )
    ev_t = datetime.fromisoformat(f"{report_date}T00:00:00+00:00")
    reader = csv.DictReader(io.StringIO(raw_bytes.decode("utf-8", errors="replace")))
    rows: list[dict[str, Any]] = []
    for rec in reader:
        hx = str(rec.get("hex") or "").strip().lower()
        good = safe_int(rec.get("count_good_aircraft")) or 0
        bad = safe_int(rec.get("count_bad_aircraft")) or 0
        score = compute_gpsjam_score(good, bad)
        if not hx or score < min_score:
            continue
        try:
            lat, lon = h3.cell_to_latlng(hx)
            h3_int = int(h3.str_to_int(hx))
        except Exception:
            continue
        rows.append(
            {
                "h3_r4": h3_int,
                "h3_hex": hx,
                "lat": float(lat),
                "lon": float(lon),
                "good_count": good,
                "bad_count": bad,
                "interference_score": round(score, 5),
                "time_precision": "day",
                "event_time": ev_t,
                "ingested_at": eff_tk,
                "source_id": SOURCE_ID,
                "artifact_id": ref.artifact_id,
            }
        )
    rows.sort(key=lambda r: r["interference_score"], reverse=True)
    rows = rows[:max_rows]
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        ensure_aoi_tx(conn, aoi)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        if rows:
            silver.write_and_register(
                conn,
                dataset="gpsjam_h3",
                source_id=SOURCE_ID,
                artifact_id=ref.artifact_id,
                aoi_id=aoi.aoi_id,
                rows=rows,
                ingested_at=eff_tk,
            )
    return len(rows)


def fetch_and_ingest_gpsjam(
    *, aoi: AoiConfig, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int:
    with SafeHttpClient(rate_per_sec=0.5, timeout_s=25.0) as http:
        fetched_at = datetime.now(UTC)
        # Try yesterday first, then day before yesterday
        for lag_d in (1, 2, 3):
            dt_str = (fetched_at - timedelta(days=lag_d)).strftime("%Y-%m-%d")
            url = f"https://gpsjam.org/data/{dt_str}-h3_4.csv"
            try:
                resp = http.request("GET", url)
                return ingest_gpsjam_csv(
                    raw_bytes=resp.content,
                    uri=url,
                    report_date=dt_str,
                    fetched_at=fetched_at,
                    ingested_at=fetched_at,
                    aoi=aoi,
                    bronze=bronze,
                    silver=silver,
                    conn=conn,
                )
            except Exception:
                continue
    return 0
