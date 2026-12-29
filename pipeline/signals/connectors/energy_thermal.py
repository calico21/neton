"""ENERGY_THERMAL domain connector: NASA FIRMS VIIRS & CDSE Sentinel-5P NO2.

Reads credentials strictly from environment variables (`FIRMS_MAP_KEY`, never logged or
included in error messages). Isolated cleanly as optional `AUTH_MISSING` / `AUTH_INVALID`
when missing or rejected. Respects `max_votes=1`, strict bitemporal gating
(`event_time <= t_v AND ingested_at <= t_k`), and `WARMUP` baseline tracking.
"""

from __future__ import annotations

import csv
import io
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from pipeline.signals.baseline import clamp_score
from pipeline.signals.connectors._common import (
    BACKFILL_MODE_WARMUP,
    DEFAULT_WARMUP_DIR,
    USER_AGENT,
    as_utc,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
    write_warmup_parquet,
)
from pipeline.signals.contract import (
    BaselineMode,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)

FIRMS_AREA_CSV_BASE = "https://firms.modaps.eosdis.nasa.gov/api/area/csv"
FIRMS_DEFAULT_SOURCES = ("VIIRS_NOAA20_NRT", "VIIRS_NOAA21_NRT", "VIIRS_SNPP_NRT")
CDSE_STATISTICS_URL = "https://sh.dataspace.copernicus.eu/api/v1/statistics"

_S5P_NO2_EVALSCRIPT = """//VERSION=3
function setup() {
  return {
    input: [{ bands: ["NO2", "dataMask"] }],
    output: [
      { id: "data", bands: 1, sampleType: "FLOAT32" },
      { id: "dataMask", bands: 1 }
    ]
  };
}
function evaluatePixel(s) {
  return { data: [s.NO2], dataMask: [s.dataMask] };
}"""


def has_firms_key() -> bool:
    """Return True when `FIRMS_MAP_KEY` is configured in the environment."""
    return bool(os.environ.get("FIRMS_MAP_KEY", "").strip())


def has_energy_api_keys() -> dict[str, bool]:
    """Check optional energy/gas API environment variables."""
    return {
        "FIRMS_MAP_KEY": has_firms_key(),
        "ENTSOE_TOKEN": bool(
            os.environ.get("ENTSOE_TOKEN", "").strip()
            or os.environ.get("ENTSOE_API_KEY", "").strip()
        ),
        "GIE_API_KEY": bool(os.environ.get("GIE_API_KEY", "").strip()),
        "EIA_API_KEY": bool(os.environ.get("EIA_API_KEY", "").strip()),
    }


def _parse_acq_utc(acq_date: str, acq_time: str) -> str | None:
    d = acq_date.strip()
    t = acq_time.strip().zfill(4)
    if len(d) != 10 or len(t) != 4:
        return None
    try:
        dt = datetime.strptime(f"{d} {t}", "%Y-%m-%d %H%M").replace(tzinfo=UTC)
        return dt.isoformat()
    except ValueError:
        return None


def parse_firms_viirs_csv(
    csv_text: str,
    *,
    min_frp: float = 15.0,
    allowed_confidence: frozenset[str] = frozenset({"n", "h", "nominal", "high", ""}),
    source: str = "VIIRS_NOAA20_NRT",
) -> list[dict[str, Any]]:
    """Parse NASA FIRMS VIIRS area CSV rows into normalized thermal hotspot dicts."""
    reader = csv.DictReader(io.StringIO(csv_text or ""))
    out: list[dict[str, Any]] = []
    for row in reader:
        try:
            lat = float(row["latitude"])
            lon = float(row["longitude"])
            frp = float(row["frp"])
        except (KeyError, TypeError, ValueError):
            continue
        if frp < min_frp:
            continue
        conf_raw = str(row.get("confidence") or "").strip().lower()
        if allowed_confidence and conf_raw not in allowed_confidence:
            continue
        acq_date = str(row.get("acq_date") or "").strip()
        acq_time = str(row.get("acq_time") or "").strip().zfill(4)
        out.append(
            {
                "lat": lat,
                "lon": lon,
                "frp": round(frp, 2),
                "confidence": conf_raw,
                "acq_date": acq_date,
                "acq_time": acq_time,
                "event_time": _parse_acq_utc(acq_date, acq_time),
                "satellite": str(row.get("satellite") or "").strip(),
                "source": source,
            }
        )
    return out


def fetch_firms_area_csv(
    bbox: list[float] | tuple[float, float, float, float],
    *,
    source: str = "VIIRS_NOAA20_NRT",
    day_range: int = 5,
    min_frp: float = 15.0,
    timeout_s: float = 20.0,
    backfill_mode: str = "LIVE",
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch FIRMS VIIRS area CSV safely without ever logging or leaking `FIRMS_MAP_KEY`.

    Returns `(status, hotspots)` where status is one of:
      `OK`, `AUTH_MISSING`, `AUTH_INVALID`, `AUTH_INVALID_WRONG_PORTAL`, `DEGRADED`, `CIRCUIT_OPEN`.
    """
    key = os.environ.get("FIRMS_MAP_KEY", "").strip()
    if not key:
        return "AUTH_MISSING", []
    if len(bbox) != 4:
        return "INVALID_BBOX", []
    if cb_is_open("nasa_firms"):
        return "CIRCUIT_OPEN", []

    w, s, e, n = (round(float(x), 3) for x in bbox)
    days = max(1, min(5, int(day_range)))
    url = f"{FIRMS_AREA_CSV_BASE}/{key}/{source}/{w},{s},{e},{n}/{days}"
    fetched_at = datetime.now(UTC).isoformat()
    try:
        resp = httpx.get(url, timeout=timeout_s, headers={"User-Agent": USER_AGENT})
        if resp.status_code in (401, 403):
            cb_record_fail("nasa_firms")
            return "AUTH_INVALID", []
        if resp.status_code == 400:
            body_low = resp.text[:200].lower()
            cb_record_fail("nasa_firms")
            if "invalid" in body_low and "key" in body_low:
                return "AUTH_INVALID_WRONG_PORTAL", []
            return "DEGRADED", []
        if resp.status_code == 429:
            cb_record_fail("nasa_firms", cooldown_s=600.0)
            return "DEGRADED", []
        resp.raise_for_status()
        text = resp.text
        if "invalid map_key" in text[:200].lower():
            cb_record_fail("nasa_firms")
            return "AUTH_INVALID", []
        rows = parse_firms_viirs_csv(text, min_frp=min_frp, source=source)
        for r in rows:
            r["ingested_at"] = fetched_at
            r["backfill_mode"] = backfill_mode
        cb_record_ok("nasa_firms")
        return "OK", rows
    except Exception:
        cb_record_fail("nasa_firms")
        return "DEGRADED", []


def fetch_firms_warmup_aois(
    aois: list[dict[str, Any]],
    *,
    day_range: int = 5,
    source: str = "VIIRS_NOAA20_NRT",
    warmup_dir: Path = DEFAULT_WARMUP_DIR,
) -> dict[str, Any]:
    """Fetch trailing `day_range` days of FIRMS VIIRS hotspots into `RETROSPECTIVE_WARMUP`."""
    if not has_firms_key():
        return {"status": "AUTH_MISSING", "aois_queried": 0, "total_rows": 0, "by_aoi": {}}
    all_rows: list[dict[str, Any]] = []
    by_aoi: dict[str, dict[str, Any]] = {}
    overall_status = "OK"
    for aoi in aois:
        aid = str(aoi["aoi_id"])
        bbox = list(aoi["bbox"])
        st, rows = fetch_firms_area_csv(
            bbox,
            source=source,
            day_range=day_range,
            backfill_mode=BACKFILL_MODE_WARMUP,
        )
        by_aoi[aid] = {"status": st, "rows": len(rows)}
        if st in ("AUTH_INVALID", "AUTH_INVALID_WRONG_PORTAL"):
            overall_status = st
            break
        if st != "OK":
            overall_status = "DEGRADED"
        for r in rows:
            r["aoi_id"] = aid
        all_rows.extend(rows)

    out_path = (
        write_warmup_parquet(
            all_rows,
            dataset="nasa_firms",
            warmup_dir=warmup_dir,
            filename=f"firms_{source.lower()}_5d.parquet",
        )
        if all_rows
        else None
    )
    return {
        "status": overall_status,
        "source": source,
        "aois_queried": len(by_aoi),
        "total_rows": len(all_rows),
        "by_aoi": by_aoi,
        "parquet_path": str(out_path) if out_path else None,
        "backfill_mode": BACKFILL_MODE_WARMUP,
    }


def fetch_s5p_no2_stats(
    aoi_id: str,
    bbox: list[float] | tuple[float, float, float, float],
    *,
    access_token: str,
    start_utc: datetime,
    end_utc: datetime,
    timeout_s: float = 25.0,
    backfill_mode: str = BACKFILL_MODE_WARMUP,
) -> tuple[str, list[dict[str, Any]]]:
    """Fetch compact daily Sentinel-5P NO2 mean stats via CDSE Statistical API (0 rasters)."""
    if not access_token:
        return "AUTH_MISSING", []
    if len(bbox) != 4:
        return "INVALID_BBOX", []
    if cb_is_open("cdse_s5p"):
        return "CIRCUIT_OPEN", []

    s_u = as_utc(start_utc)
    e_u = as_utc(end_utc)
    body = {
        "input": {
            "bounds": {
                "bbox": [float(x) for x in bbox],
                "properties": {"crs": "http://www.opengis.net/def/crs/OGC/1.3/CRS84"},
            },
            "data": [{"type": "sentinel-5p-l2", "dataFilter": {"timeliness": "OFFL"}}],
        },
        "aggregation": {
            "timeRange": {
                "from": s_u.strftime("%Y-%m-%dT00:00:00Z"),
                "to": e_u.strftime("%Y-%m-%dT23:59:59Z"),
            },
            "aggregationInterval": {"of": "P1D"},
            "resx": 0.05,
            "resy": 0.05,
            "evalscript": _S5P_NO2_EVALSCRIPT,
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
            cb_record_fail("cdse_s5p")
            return "AUTH_INVALID", []
        if resp.status_code == 429:
            cb_record_fail("cdse_s5p", cooldown_s=600.0)
            return "DEGRADED", []
        resp.raise_for_status()
        out: list[dict[str, Any]] = []
        for item in (resp.json() or {}).get("data") or []:
            interval = item.get("interval") or {}
            stats = (((item.get("outputs") or {}).get("data") or {}).get("bands") or {}).get("B0")
            s_vals = (stats or {}).get("stats") or {}
            mean_v = s_vals.get("mean")
            sample_cnt = int(s_vals.get("sampleCount") or 0)
            no_data = int(s_vals.get("noDataCount") or 0)
            if mean_v is None or sample_cnt <= no_data:
                continue
            out.append(
                {
                    "aoi_id": aoi_id,
                    "event_time": str(interval.get("from") or ""),
                    "ingested_at": fetched_at,
                    "no2_mean": round(float(mean_v), 8),
                    "no2_std": round(float(s_vals.get("stDev") or 0.0), 8),
                    "valid_pixels": max(0, sample_cnt - no_data),
                    "backfill_mode": backfill_mode,
                    "baseline_mode": "WARMUP",
                }
            )
        cb_record_ok("cdse_s5p")
        return "OK", out
    except Exception:
        cb_record_fail("cdse_s5p")
        return "DEGRADED", []


def build_firms_status_reading(
    *,
    hotspots: list[dict[str, Any]] | None = None,
    t_v: datetime | None = None,
    t_k: datetime | None = None,
    status_override: ConnectorStatus | None = None,
    baseline_days: float = 0.0,
    eonet_explained: bool = False,
) -> SignalReading:
    """Return honest `ENERGY_THERMAL` reading (strictly <= t_v / t_k, WARMUP until mature)."""
    now = as_utc(t_v or datetime.now(UTC))
    tk = as_utc(t_k or now)
    if status_override == ConnectorStatus.AUTH_INVALID or not has_firms_key():
        st = status_override or ConnectorStatus.AUTH_MISSING
        return SignalReading(
            connector_id="nasa_firms",
            domain=DomainId.ENERGY_THERMAL,
            sub_signal="viirs_thermal_anomaly",
            cadence=Cadence.FAST_2_12H,
            role=SignalRole.PRIMARY_VOTE,
            baseline_days=0.0,
            baseline_mode=BaselineMode.FLAT_14D,
            anomaly_score=0.0,
            direction=Direction.NEUTRAL,
            status=st,
            is_optional=True,
            event_time=now,
            ingested_at=tk,
            missing_reason=(
                "FIRMS_MAP_KEY rejected"
                if st == ConnectorStatus.AUTH_INVALID
                else "FIRMS_MAP_KEY not configured"
            ),
        )
    # Strict bitemporal filtering when event_time / ingested_at present
    hits: list[dict[str, Any]] = []
    for h in hotspots or []:
        et_raw = h.get("event_time")
        it_raw = h.get("ingested_at")
        if et_raw:
            try:
                if as_utc(datetime.fromisoformat(str(et_raw).replace("Z", "+00:00"))) > now:
                    continue
            except ValueError:
                pass
        if it_raw:
            try:
                if as_utc(datetime.fromisoformat(str(it_raw).replace("Z", "+00:00"))) > tk:
                    continue
            except ValueError:
                pass
        hits.append(h)

    score = 0.0 if eonet_explained or not hits else clamp_score(min(0.90, 0.35 + 0.08 * len(hits)))
    conn_status = (
        status_override
        if status_override is not None
        else (ConnectorStatus.WARMUP if baseline_days < 7.0 else ConnectorStatus.LIVE)
    )
    return SignalReading(
        connector_id="nasa_firms",
        domain=DomainId.ENERGY_THERMAL,
        sub_signal="viirs_thermal_anomaly",
        cadence=Cadence.FAST_2_12H,
        role=SignalRole.PRIMARY_VOTE,
        value=float(len(hits)),
        baseline_days=baseline_days,
        baseline_mode=(
            BaselineMode.WARMUP_SHRINK if baseline_days < 3.0 else BaselineMode.FLAT_14D
        ),
        anomaly_score=score,
        direction=(
            Direction.NEUTRAL
            if eonet_explained
            else (Direction.ESCALATING if len(hits) >= 2 else Direction.NEUTRAL)
        ),
        status=conn_status,
        is_optional=True,
        event_time=now,
        ingested_at=tk,
        evidence_ids=[f"firms:{h['acq_date']}:{h['acq_time']}" for h in hits[:4]],
        missing_reason="EONET_NATURAL_HAZARD_EXPLAINED" if eonet_explained else None,
    )


def default_firms_window(days_back: int = 5) -> tuple[datetime, datetime]:
    end = datetime.now(UTC)
    return end - timedelta(days=max(1, min(5, days_back))), end
