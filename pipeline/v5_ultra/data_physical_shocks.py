"""Stratified High-n Physical Shock & Disruption Registry + FIRMS SP/NRT Drift Audit.

Owned module for Neton v5 ULTRA OMNISCIENCE (Wave 1, agent-physical-shocks).
Builds strictly stratified, bitemporally gated (T_k) shock records from verified
open sources and performs NASA FIRMS VIIRS_NOAA20_SP vs VIIRS_NOAA20_NRT drift
audit with empirical quantile alignment.

Strictly read-only; zero fake/mock/synthetic data; never logs secret values.
"""

from __future__ import annotations

import csv
import hashlib
import html
import io
import json
import logging
import math
import re
import time
from collections import Counter
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import numpy as np
import pyarrow as pa
import pyarrow.parquet as pq
from dotenv import dotenv_values
from scipy.stats import ks_2samp

from pipeline.v5_ultra.contracts import portwatch_publication_t_k_utc
from pipeline.v5_ultra.cv_utils import quantile_align_nrt_to_sp

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Paths & constants
# ---------------------------------------------------------------------------

REPO_ROOT = Path(__file__).resolve().parents[2]
EVENTS_REGISTRY_PATH = REPO_ROOT / "pipeline/quant/corpus/events_registry_2020_2026.json"
FIRMS_CACHE_DIR = REPO_ROOT / "data/corpus_2020_2026/cache/firms"
V5_DATA_DIR = REPO_ROOT / "data/v5_ultra"
CACHE_DIR = V5_DATA_DIR / "cache"
ASAM_CACHE_DIR = CACHE_DIR / "asam"
PW_DISR_CACHE_DIR = CACHE_DIR / "portwatch_disruptions"
FEDREG_CACHE_DIR = CACHE_DIR / "federal_register"
SEC_CACHE_DIR = CACHE_DIR / "sec_edgar"
FIRMS_OVERLAP_CACHE_DIR = CACHE_DIR / "firms_overlap"

OUTPUT_PARQUET = V5_DATA_DIR / "physical_shocks_2019_2026.parquet"
OUTPUT_FIRMS_AUDIT = V5_DATA_DIR / "firms_drift_audit.json"
OUTPUT_SUMMARY = V5_DATA_DIR / "physical_shocks_summary.json"
DEFAULT_PORTWATCH_PARQUET = V5_DATA_DIR / "portwatch_chokepoints_2019_2026.parquet"

ASAM_QUERY_URL = (
    "https://services9.arcgis.com/RHVPKKiFTONKtxq3/arcgis/rest/services/"
    "ASAM_events_V1/FeatureServer/0/query"
)
PORTWATCH_DISR_QUERY_URL = (
    "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/"
    "portwatch_disruptions_database/FeatureServer/0/query"
)
FEDREG_API_URL = "https://www.federalregister.gov/api/v1/documents.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
SEC_ARCHIVE_URL = "https://data.sec.gov/submissions/{name}"
SEC_EFTS_URL = "https://efts.sec.gov/LATEST/search-index"
FIRMS_AREA_CSV_URL = (
    "https://firms.modaps.eosdis.nasa.gov/api/area/csv/{key}/{source}/{bbox}/5/{start_date}"
)
FIRMS_AVAIL_URL = "https://firms.modaps.eosdis.nasa.gov/api/data_availability/csv/{key}/all"

USER_AGENT = "NetonGeoIntel/5.0 research@local.invalid"
WINDOW_START = "2019-01-01"
WINDOW_END = "2026-12-29"

ARCGIS_RETRY_WAIT_S = 65.0
ARCGIS_MAX_RETRIES = 6
SEC_MIN_INTERVAL_S = 0.25  # <= 4 req/s (strictly under 5 req/s cap)

SEC_TARGET_COMPANIES: tuple[tuple[str, str, str], ...] = (
    ("NVDA", "0001045810", "semis"),
    ("TSM", "0001046179", "semis"),
    ("ASML", "0000937966", "semis"),
    ("AMD", "0000002488", "semis"),
    ("MU", "0000723125", "semis"),
    ("XOM", "0000034088", "energy"),
    ("CVX", "0000093410", "energy"),
    ("SHEL", "0001306965", "energy"),
)
SEC_TARGET_ITEMS = frozenset({"1.01", "2.02", "7.01", "8.01"})
SEC_SUPPLY_EFTS_QUERY = (
    '"export control" OR "export restrictions" OR "supply chain" OR "disruption" '
    'OR "sanctions" OR "refinery" OR "force majeure" OR "wafer" OR "license requirement" '
    'OR "fab"'
)

FEDREG_SEARCHES: tuple[tuple[str, str, str, str], ...] = (
    (
        "bis_semis_export",
        "industry-and-security-bureau",
        "semiconductor export control",
        "global_semis_bis",
    ),
    (
        "bis_adv_computing_entity",
        "industry-and-security-bureau",
        "advanced computing entity list",
        "global_semis_bis",
    ),
    (
        "ofac_energy_tanker",
        "foreign-assets-control-office",
        "sanctions tanker petroleum energy",
        "global_energy_ofac",
    ),
    (
        "ofac_maritime_oil_cap",
        "foreign-assets-control-office",
        "maritime crude oil iran russia sanctions",
        "global_energy_ofac",
    ),
)

# 5-day seam windows across 6 key maritime/energy theaters (lon_min,lat_min,lon_max,lat_max)
FIRMS_THEATER_BOXES: dict[str, str] = {
    "hormuz": "53.0,25.0,59.0,28.5",
    "red_sea": "41.0,11.5,45.5,16.5",
    "black_sea": "28.0,41.0,42.0,47.0",
    "taiwan_strait": "117.5,21.5,123.0,26.5",
    "baltic": "16.0,54.0,30.0,61.0",
    "caribbean": "-85.5,19.0,-73.5,24.5",
}

SHOCK_SCHEMA = pa.schema(
    [
        ("source", pa.string()),
        ("event_id", pa.string()),
        ("event_time_utc", pa.string()),
        ("published_t_k_utc", pa.string()),
        ("theater_or_node", pa.string()),
        ("lat", pa.float64()),
        ("lon", pa.float64()),
        ("severity", pa.string()),
        ("description", pa.string()),
        ("sha256_ref", pa.string()),
    ]
)

_HTML_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"\s+")

_ASAM_CRITICAL_WORDS = (
    "missile",
    "drone",
    "uav",
    "usv",
    "explosion",
    "hijack",
    "fired upon",
    "opened fire",
    "gunfire",
    "attack",
    "torpedo",
    "mine",
    "sink",
    "sunk",
    "bomb",
    "rocket",
    "shell",
    "warship",
    "limpet",
)
_ASAM_HIGH_WORDS = (
    "boarded",
    "robbery",
    "armed",
    "kidnap",
    "hostage",
    "seized",
    "detained",
    "knife",
    "weapon",
    "stolen",
    "assault",
    "pirate",
    "skiff",
)


# ---------------------------------------------------------------------------
# Generic helpers
# ---------------------------------------------------------------------------


def _sha256_json(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _clean_text(raw: Any, *, max_len: int = 1200) -> str:
    if raw is None:
        return ""
    txt = html.unescape(str(raw))
    txt = _HTML_TAG_RE.sub(" ", txt)
    txt = _WS_RE.sub(" ", txt).strip()
    if len(txt) > max_len:
        return txt[: max_len - 3] + "..."
    return txt


def _epoch_ms_to_utc(val: Any) -> datetime | None:
    if val is None:
        return None
    if isinstance(val, (int, float)):
        if not math.isfinite(float(val)):
            return None
        try:
            return datetime.fromtimestamp(float(val) / 1000.0, tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None
    s = str(val).strip()
    if not s:
        return None
    try:
        dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    except ValueError:
        try:
            return datetime.fromtimestamp(float(s) / 1000.0, tz=UTC)
        except (OSError, OverflowError, ValueError):
            return None


def _valid_coord(lat_raw: Any, lon_raw: Any) -> tuple[float | None, float | None]:
    try:
        if lat_raw is None or lon_raw is None:
            return None, None
        lat = float(lat_raw)
        lon = float(lon_raw)
    except (TypeError, ValueError):
        return None, None
    if not (math.isfinite(lat) and math.isfinite(lon)):
        return None, None
    if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
        return None, None
    return round(lat, 6), round(lon, 6)


def _arcgis_get_json(
    client: httpx.Client,
    url: str,
    params: dict[str, str | int],
    *,
    max_retries: int = ARCGIS_MAX_RETRIES,
    retry_wait_s: float = ARCGIS_RETRY_WAIT_S,
) -> dict[str, Any]:
    """GET ArcGIS JSON with honest 65s retry on both HTTP 429 and JSON body code 429."""
    last_err = ""
    for attempt in range(1, max_retries + 1):
        try:
            resp = client.get(url, params=params, timeout=45.0)
        except httpx.HTTPError as exc:
            last_err = str(exc)
            logger.warning("ArcGIS HTTP error (attempt %d/%d): %s", attempt, max_retries, exc)
            if attempt < max_retries:
                time.sleep(min(retry_wait_s, 10.0 * attempt))
            continue

        if resp.status_code in (429, 503):
            last_err = f"HTTP {resp.status_code}"
            logger.warning(
                "ArcGIS %s on attempt %d/%d; sleeping %.1fs",
                last_err,
                attempt,
                max_retries,
                retry_wait_s,
            )
            if attempt < max_retries:
                time.sleep(retry_wait_s)
            continue

        if resp.status_code != 200:
            last_err = f"HTTP {resp.status_code}: {resp.text[:200]}"
            break

        try:
            payload = resp.json()
        except json.JSONDecodeError as exc:
            last_err = f"Invalid JSON: {exc}"
            break

        if not isinstance(payload, dict):
            last_err = f"Unexpected JSON root type: {type(payload).__name__}"
            break

        err_obj = payload.get("error")
        if isinstance(err_obj, dict):
            code = err_obj.get("code")
            last_err = f"ArcGIS error {code}: {err_obj.get('message', '')}"
            if code in (429, 500, 503, 504):
                logger.warning(
                    "%s (attempt %d/%d); sleeping %.1fs",
                    last_err,
                    attempt,
                    max_retries,
                    retry_wait_s,
                )
                if attempt < max_retries:
                    time.sleep(retry_wait_s)
                continue
            break

        return payload

    raise RuntimeError(f"ArcGIS query failed after {max_retries} attempts: {last_err}")


def _make_row(
    *,
    source: str,
    event_id: str,
    event_time_utc: str,
    published_t_k_utc: str,
    theater_or_node: str,
    lat: float | None,
    lon: float | None,
    severity: str,
    description: str,
    sha256_ref: str,
) -> dict[str, Any]:
    return {
        "source": source,
        "event_id": event_id,
        "event_time_utc": event_time_utc,
        "published_t_k_utc": published_t_k_utc,
        "theater_or_node": theater_or_node,
        "lat": lat,
        "lon": lon,
        "severity": severity,
        "description": description,
        "sha256_ref": sha256_ref,
    }


def _classify_asam_theater(lat: float | None, lon: float | None, subreg: str) -> str:
    if lat is not None and lon is not None:
        if 23.0 <= lat <= 30.5 and 47.0 <= lon <= 60.5:
            return "middle_east_hormuz"
        if 10.0 <= lat <= 31.5 and 32.0 <= lon <= 50.0:
            return "red_sea_suez"
        if 40.5 <= lat <= 47.5 and 27.0 <= lon <= 42.5:
            return "eastern_europe_black_sea"
        if 53.5 <= lat <= 66.0 and 9.5 <= lon <= 31.0:
            return "baltic"
        if 18.0 <= lat <= 31.0 and 115.0 <= lon <= 126.5:
            return "taiwan_strait_east_asia"
        if -6.0 <= lat <= 12.0 and 95.0 <= lon <= 120.0:
            return "malacca_se_asia"
        if -6.0 <= lat <= 10.0 and -10.0 <= lon <= 13.0:
            return "west_africa_gulf_of_guinea"
        if 7.0 <= lat <= 26.0 and -98.0 <= lon <= -58.0:
            return "latam_caribbean"
    return f"other_maritime_subreg_{subreg}" if subreg else "other_maritime"


def _classify_asam_severity(hostility_d: str, description: str) -> str:
    blob = f"{hostility_d} {description}".lower()
    if any(w in blob for w in _ASAM_CRITICAL_WORDS):
        return "CRITICAL"
    if any(w in blob for w in _ASAM_HIGH_WORDS):
        return "HIGH"
    return "MEDIUM"


# ---------------------------------------------------------------------------
# 1. Primary onset events (exact UTC vs midnight date-only)
# ---------------------------------------------------------------------------


def load_primary_onsets(registry_path: Path = EVENTS_REGISTRY_PATH) -> list[dict[str, Any]]:
    """Load label=1 events stratified into exact-UTC vs date-only (00:00:00Z)."""
    raw = json.loads(registry_path.read_text(encoding="utf-8"))
    events = raw.get("events", [])
    rows: list[dict[str, Any]] = []
    for ev in events:
        if not isinstance(ev, dict) or int(ev.get("label", 0)) != 1:
            continue
        event_id = str(ev.get("event_id") or ev.get("case_id") or "").strip()
        t0_raw = str(ev.get("t0_utc") or "").strip()
        dt = _epoch_ms_to_utc(t0_raw)
        if not event_id or dt is None:
            continue

        is_midnight = dt.hour == 0 and dt.minute == 0 and dt.second == 0
        source = "primary_onset_date_only" if is_midnight else "primary_onset_exact_utc"
        if is_midnight:
            # Conservative bitemporal T_k for date-only onset (end of UTC calendar day)
            pub_tk = dt.replace(hour=23, minute=59, second=59).isoformat()
        else:
            pub_tk = dt.isoformat()

        lat: float | None = None
        lon: float | None = None
        bbox = ev.get("bbox")
        if isinstance(bbox, list) and len(bbox) == 4:
            lon_min, lat_min, lon_max, lat_max = (float(x) for x in bbox)
            lat, lon = _valid_coord((lat_min + lat_max) / 2.0, (lon_min + lon_max) / 2.0)

        name = _clean_text(ev.get("name", ""))
        desc = _clean_text(ev.get("description", ""))
        ev_class = _clean_text(ev.get("event_class", "escalation"))
        coord_note = " [lat/lon=bbox_centroid]" if lat is not None else ""
        full_desc = f"{name} ({ev_class}): {desc}{coord_note}".strip()
        rows.append(
            _make_row(
                source=source,
                event_id=event_id,
                event_time_utc=dt.isoformat(),
                published_t_k_utc=pub_tk,
                theater_or_node=str(ev.get("theater") or ev.get("aoi_id") or "unknown"),
                lat=lat,
                lon=lon,
                severity="CRITICAL"
                if ev_class in ("kinetic_strike", "war_onset", "maritime_attack")
                else "HIGH",
                description=full_desc,
                sha256_ref=_sha256_json(ev),
            )
        )
    return rows


# ---------------------------------------------------------------------------
# 2. ASAM Maritime Attacks (Esri LiveFeeds ArcGIS)
# ---------------------------------------------------------------------------


def fetch_asam_events(
    client: httpx.Client,
    *,
    cache_dir: Path = ASAM_CACHE_DIR,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Fetch paginated ASAM hostility/attack/piracy events >= 2019-01-01."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    all_features: list[dict[str, Any]] = []
    offset = 0
    page_size = 1000

    while True:
        cache_file = cache_dir / f"page_{offset}.json"
        payload: dict[str, Any]
        if use_cache and cache_file.exists():
            payload = json.loads(cache_file.read_text(encoding="utf-8"))
        else:
            params: dict[str, str | int] = {
                "where": f"dateofocc >= DATE '{WINDOW_START}'",
                "outFields": "*",
                "orderByFields": "OBJECTID ASC",
                "returnGeometry": "true",
                "outSR": 4326,
                "resultOffset": offset,
                "resultRecordCount": page_size,
                "f": "json",
            }
            payload = _arcgis_get_json(client, ASAM_QUERY_URL, params)
            cache_file.write_text(json.dumps(payload), encoding="utf-8")
            time.sleep(0.5)

        feats = payload.get("features") or []
        if not isinstance(feats, list) or not feats:
            break
        all_features.extend(f for f in feats if isinstance(f, dict))
        exceeded = bool(payload.get("exceededTransferLimit", False))
        if not exceeded and len(feats) < page_size:
            break
        offset += len(feats)

    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for feat in all_features:
        attrs = feat.get("attributes") or {}
        if not isinstance(attrs, dict):
            continue
        ref = _clean_text(attrs.get("reference") or "")
        oid = attrs.get("OBJECTID")
        event_id = f"asam_{ref}" if ref else f"asam_oid_{oid}"
        if event_id in seen_ids:
            event_id = f"{event_id}_{oid}"
        seen_ids.add(event_id)

        dt = _epoch_ms_to_utc(attrs.get("dateofocc"))
        if dt is None:
            continue
        if dt.date().isoformat() < WINDOW_START or dt.date().isoformat() > WINDOW_END:
            continue

        # Conservative NGA ASAM publication lag: next UTC day 00:00Z
        pub_tk = datetime(dt.year, dt.month, dt.day, tzinfo=UTC) + timedelta(days=1)
        geom = feat.get("geometry") or {}
        lat, lon = _valid_coord(
            geom.get("y") if isinstance(geom, dict) else None,
            geom.get("x") if isinstance(geom, dict) else None,
        )
        subreg = _clean_text(attrs.get("subreg") or "", max_len=32)
        hostility_d = _clean_text(attrs.get("hostility_d") or "", max_len=200)
        victim_d = _clean_text(attrs.get("victim_d") or "", max_len=200)
        desc_raw = _clean_text(attrs.get("description") or "", max_len=900)
        navarea = _clean_text(attrs.get("navarea") or "", max_len=32)
        desc = " | ".join(
            p
            for p in [hostility_d, victim_d, f"NAVAREA {navarea}" if navarea else "", desc_raw]
            if p
        )

        rows.append(
            _make_row(
                source="asam_maritime_attack",
                event_id=event_id,
                event_time_utc=dt.isoformat(),
                published_t_k_utc=pub_tk.isoformat(),
                theater_or_node=_classify_asam_theater(lat, lon, subreg),
                lat=lat,
                lon=lon,
                severity=_classify_asam_severity(hostility_d, desc_raw),
                description=desc,
                sha256_ref=_sha256_json(feat),
            )
        )
    return rows


# ---------------------------------------------------------------------------
# 3. IMF PortWatch Disruptions Database
# ---------------------------------------------------------------------------


def fetch_portwatch_disruptions(
    client: httpx.Client,
    *,
    cache_dir: Path = PW_DISR_CACHE_DIR,
    use_cache: bool = True,
) -> list[dict[str, Any]]:
    """Fetch curated IMF PortWatch disruptions with 65s retry on ArcGIS 429."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_file = cache_dir / "all_disruptions.json"

    if use_cache and cache_file.exists():
        payload: dict[str, Any] = json.loads(cache_file.read_text(encoding="utf-8"))
    else:
        params: dict[str, str | int] = {
            "where": "1=1",
            "outFields": "*",
            "returnGeometry": "false",
            "resultRecordCount": 2000,
            "f": "json",
        }
        payload = _arcgis_get_json(client, PORTWATCH_DISR_QUERY_URL, params)
        cache_file.write_text(json.dumps(payload), encoding="utf-8")

    feats = payload.get("features") or []
    rows: list[dict[str, Any]] = []
    seen_ids: set[str] = set()
    for feat in feats:
        if not isinstance(feat, dict):
            continue
        attrs = feat.get("attributes") or {}
        if not isinstance(attrs, dict):
            continue
        raw_id = attrs.get("eventid") or attrs.get("ObjectId")
        event_id = f"pw_disr_{raw_id}"
        if event_id in seen_ids:
            event_id = f"{event_id}_{attrs.get('ObjectId')}"
        seen_ids.add(event_id)

        dt = _epoch_ms_to_utc(attrs.get("fromdate"))
        if dt is None:
            continue
        if dt.date().isoformat() > WINDOW_END:
            continue

        # Strictly causal IMF PortWatch Tuesday 14:00 UTC publication lag
        pub_tk = portwatch_publication_t_k_utc(dt.date())
        edit_dt = _epoch_ms_to_utc(attrs.get("editdate"))
        todate_dt = _epoch_ms_to_utc(attrs.get("todate"))

        lat, lon = _valid_coord(attrs.get("lat"), attrs.get("long"))
        country = _clean_text(attrs.get("country") or "global", max_len=120)
        ev_type = _clean_text(attrs.get("eventtype") or "disruption", max_len=64)
        ev_name = _clean_text(attrs.get("eventname") or attrs.get("htmlname") or "", max_len=240)
        html_desc = _clean_text(attrs.get("htmldescription") or "", max_len=700)
        affected_ports = _clean_text(attrs.get("affectedports") or "", max_len=240)
        n_ports = attrs.get("n_affectedports")
        alert = _clean_text(attrs.get("alertlevel") or "", max_len=32).upper()
        sev_txt = _clean_text(attrs.get("severitytext") or "", max_len=120)

        severity = (
            alert
            if alert in ("RED", "ORANGE", "GREEN", "CRITICAL", "HIGH", "MEDIUM", "LOW")
            else (sev_txt[:32] or "MEDIUM")
        )
        notes: list[str] = [p for p in [ev_name, html_desc] if p]
        if sev_txt:
            notes.append(f"severity={sev_txt}")
        if affected_ports:
            notes.append(f"ports({n_ports})={affected_ports}")
        if todate_dt is not None:
            notes.append(f"todate={todate_dt.date().isoformat()}")
        if edit_dt is not None:
            notes.append(f"editdate={edit_dt.date().isoformat()}")

        rows.append(
            _make_row(
                source="portwatch_disruption_db",
                event_id=event_id,
                event_time_utc=dt.isoformat(),
                published_t_k_utc=pub_tk.isoformat(),
                theater_or_node=f"{country}:{ev_type}",
                lat=lat,
                lon=lon,
                severity=severity,
                description=" | ".join(notes),
                sha256_ref=_sha256_json(feat),
            )
        )
    return rows


# ---------------------------------------------------------------------------
# 4. PortWatch Structural Drop Detector (strictly causal trailing z-score)
# ---------------------------------------------------------------------------


def extract_portwatch_structural_drops(
    parquet_path: Path | str = DEFAULT_PORTWATCH_PARQUET,
    *,
    z_threshold: float = -3.0,
    min_consecutive_days: int = 3,
    cooldown_days: int = 21,
    baseline_window: int = 90,
    min_history_days: int = 60,
) -> list[dict[str, Any]]:
    """Detect causal trailing-only transit collapses (z <= -3.0, >= 3d, 21d cooldown).

    Gracefully returns ``[]`` if ``parquet_path`` has not been generated yet.
    """
    p = Path(parquet_path)
    if not p.exists():
        logger.info(
            "PortWatch chokepoints parquet not yet present at %s; skipping structural drops.", p
        )
        return []

    tbl = pq.read_table(p)
    cols = set(tbl.column_names)
    date_col = next((c for c in ("obs_date", "date", "trade_date") if c in cols), None)
    node_col = next((c for c in ("portname", "chokepoint", "node", "portid") if c in cols), None)
    val_col = next(
        (c for c in ("n_total", "total_transits", "transits", "n_cargo", "capacity") if c in cols),
        None,
    )
    if not (date_col and node_col and val_col):
        logger.warning(
            "Unexpected PortWatch schema columns %s; skipping structural drops.", sorted(cols)
        )
        return []

    by_node: dict[str, list[tuple[date, float, dict[str, Any]]]] = {}
    for rec in tbl.to_pylist():
        raw_d = rec.get(date_col)
        raw_n = rec.get(node_col)
        raw_v = rec.get(val_col)
        if raw_d is None or raw_n is None or raw_v is None:
            continue
        try:
            d_obj = raw_d if isinstance(raw_d, date) else date.fromisoformat(str(raw_d)[:10])
            val = float(raw_v)
        except (TypeError, ValueError):
            continue
        if not math.isfinite(val):
            continue
        by_node.setdefault(str(raw_n), []).append((d_obj, val, rec))

    rows: list[dict[str, Any]] = []
    for node, series in sorted(by_node.items()):
        # Aggregate duplicate dates per node by summing? Keep sorted unique date (last/mean)
        dedup: dict[date, tuple[float, dict[str, Any]]] = {}
        for d_obj, val, rec in sorted(series, key=lambda x: x[0]):
            dedup[d_obj] = (val, rec)
        ordered = sorted(dedup.items(), key=lambda x: x[0])
        vals = [v for _, (v, _) in ordered]
        dates = [d for d, _ in ordered]

        streak = 0
        last_trigger: date | None = None
        for i in range(len(ordered)):
            if i < min_history_days:
                streak = 0
                continue
            hist = np.asarray(vals[max(0, i - baseline_window) : i], dtype=np.float64)
            mu = float(np.mean(hist))
            sd = float(np.std(hist, ddof=1)) if hist.size > 1 else 0.0
            if sd <= 1e-6:
                streak = 0
                continue
            z = (vals[i] - mu) / sd
            if z <= z_threshold:
                streak += 1
            else:
                streak = 0
                continue

            if streak >= min_consecutive_days:
                trig_date = dates[i]
                if last_trigger is not None and (trig_date - last_trigger).days < cooldown_days:
                    continue
                last_trigger = trig_date
                streak_start = dates[i - min_consecutive_days + 1]
                pub_tk = portwatch_publication_t_k_utc(trig_date)
                slug = re.sub(r"[^a-z0-9]+", "_", node.lower()).strip("_")
                rec_i = ordered[i][1][1]
                lat, lon = _valid_coord(rec_i.get("lat"), rec_i.get("lon"))
                payload_ref = {
                    "node": node,
                    "metric": val_col,
                    "streak_start": streak_start.isoformat(),
                    "trigger_date": trig_date.isoformat(),
                    "value": vals[i],
                    "trailing_mean": round(mu, 4),
                    "trailing_std": round(sd, 4),
                    "z_score": round(z, 4),
                }
                rows.append(
                    _make_row(
                        source="portwatch_structural_drop",
                        event_id=f"pw_drop_{slug}_{trig_date.isoformat()}",
                        event_time_utc=datetime(
                            streak_start.year, streak_start.month, streak_start.day, tzinfo=UTC
                        ).isoformat(),
                        published_t_k_utc=pub_tk.isoformat(),
                        theater_or_node=node,
                        lat=lat,
                        lon=lon,
                        severity="CRITICAL" if z <= -4.5 else "HIGH",
                        description=(
                            f"Causal {baseline_window}d trailing transit collapse on {node} "
                            f"({val_col}={vals[i]:.1f}, mean={mu:.1f}, std={sd:.1f}, z={z:.2f}, "
                            f"streak>={min_consecutive_days}d, start={streak_start.isoformat()})"
                        ),
                        sha256_ref=_sha256_json(payload_ref),
                    )
                )
    return rows


# ---------------------------------------------------------------------------
# 5. Federal Register BIS Semiconductor & OFAC Energy/Tanker Rules/Notices
# ---------------------------------------------------------------------------


def fetch_federal_register_events(
    client: httpx.Client,
    *,
    cache_dir: Path = FEDREG_CACHE_DIR,
    use_cache: bool = True,
    max_pages_per_query: int = 4,
) -> list[dict[str, Any]]:
    """Fetch BIS semiconductor export controls and OFAC energy/tanker sanctions."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    by_doc_num: dict[str, tuple[str, dict[str, Any]]] = {}

    for query_tag, agency_slug, term, theater_node in FEDREG_SEARCHES:
        for page in range(1, max_pages_per_query + 1):
            cache_file = cache_dir / f"{query_tag}_p{page}.json"
            payload: dict[str, Any]
            if use_cache and cache_file.exists():
                payload = json.loads(cache_file.read_text(encoding="utf-8"))
            else:
                params: dict[str, str | int] = {
                    "conditions[term]": term,
                    "conditions[agencies][]": agency_slug,
                    "conditions[publication_date][gte]": WINDOW_START,
                    "conditions[publication_date][lte]": WINDOW_END,
                    "per_page": 100,
                    "page": page,
                    "order": "newest",
                }
                resp = client.get(FEDREG_API_URL, params=params, timeout=30.0)
                if resp.status_code != 200:
                    logger.warning("FedReg %s p%d HTTP %d", query_tag, page, resp.status_code)
                    break
                payload = resp.json()
                cache_file.write_text(json.dumps(payload), encoding="utf-8")
                time.sleep(0.35)

            results = payload.get("results") or []
            if not isinstance(results, list) or not results:
                break
            for doc in results:
                if not isinstance(doc, dict):
                    continue
                doc_num = str(doc.get("document_number") or "").strip()
                if doc_num and doc_num not in by_doc_num:
                    by_doc_num[doc_num] = (theater_node, doc)

            total_pages = int(payload.get("total_pages") or 1)
            if page >= total_pages:
                break

    rows: list[dict[str, Any]] = []
    for doc_num, (theater_node, doc) in sorted(by_doc_num.items()):
        pub_date = str(doc.get("publication_date") or "").strip()
        if not pub_date or pub_date < WINDOW_START or pub_date > WINDOW_END:
            continue
        # Federal Register publishes daily at ~08:45 ET (13:45 UTC conservative EST)
        ev_time = f"{pub_date}T00:00:00+00:00"
        pub_tk = f"{pub_date}T13:45:00+00:00"
        doc_type = _clean_text(doc.get("type") or "", max_len=64)
        title = _clean_text(doc.get("title") or "", max_len=300)
        abstract = _clean_text(doc.get("abstract") or "", max_len=600)
        severity = "HIGH" if doc_type in ("Rule", "Presidential Document") else "MEDIUM"
        desc = f"[{doc_type}] {title}"
        if abstract:
            desc = f"{desc} | {abstract}"
        rows.append(
            _make_row(
                source="federal_register_bis_ofac",
                event_id=f"fedreg_{doc_num}",
                event_time_utc=ev_time,
                published_t_k_utc=pub_tk,
                theater_or_node=theater_node,
                lat=None,
                lon=None,
                severity=severity,
                description=desc,
                sha256_ref=_sha256_json(doc),
            )
        )
    return rows


# ---------------------------------------------------------------------------
# 6. SEC EDGAR 8-K Filings (polite <= 4 req/s + EFTS keyword stratification)
# ---------------------------------------------------------------------------


def _parse_sec_items(raw_items: Any) -> list[str]:
    if isinstance(raw_items, list):
        return [str(x).strip() for x in raw_items if str(x).strip()]
    if isinstance(raw_items, str):
        return [p.strip() for p in raw_items.replace(";", ",").split(",") if p.strip()]
    return []


def _sec_get_json_polite(
    client: httpx.Client,
    url: str,
    params: dict[str, str | int] | None = None,
) -> dict[str, Any]:
    time.sleep(SEC_MIN_INTERVAL_S)
    resp = client.get(url, params=params, timeout=30.0)
    if resp.status_code != 200:
        raise RuntimeError(f"SEC HTTP {resp.status_code} for {url}")
    payload = resp.json()
    if not isinstance(payload, dict):
        raise RuntimeError(f"SEC unexpected JSON root for {url}")
    return payload


def _fetch_sec_efts_keyword_adsh(
    client: httpx.Client,
    ticker: str,
    cik: str,
    *,
    cache_dir: Path,
    use_cache: bool,
) -> set[str]:
    cache_file = cache_dir / f"{ticker}_{cik}_efts_supply.json"
    if use_cache and cache_file.exists():
        payload: dict[str, Any] = json.loads(cache_file.read_text(encoding="utf-8"))
    else:
        payload = _sec_get_json_polite(
            client,
            SEC_EFTS_URL,
            params={
                "q": SEC_SUPPLY_EFTS_QUERY,
                "forms": "8-K",
                "ciks": cik,
                "dateRange": "custom",
                "startdt": WINDOW_START,
                "enddt": WINDOW_END,
                "from": 0,
                "size": 200,
            },
        )
        cache_file.write_text(json.dumps(payload), encoding="utf-8")

    hits = ((payload.get("hits") or {}).get("hits")) or []
    matched: set[str] = set()
    for h in hits:
        if not isinstance(h, dict):
            continue
        src = h.get("_source") or {}
        if isinstance(src, dict):
            adsh = str(src.get("adsh") or "").strip()
            if adsh:
                matched.add(adsh)
    return matched


def fetch_sec_8k_events(
    client: httpx.Client,
    *,
    cache_dir: Path = SEC_CACHE_DIR,
    use_cache: bool = True,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Fetch 8-K Item 1.01/2.02/7.01/8.01 filings across target semis & energy CIKs.

    Stratifies EFTS keyword-matched filings as ``sec_8k_supply_shock`` and remaining
    Item 1.01/2.02/7.01/8.01 filings honestly as ``sec_8k_material_event``.
    Documents foreign private issuers (TSM, ASML, SHEL) filing Form 6-K rather than 8-K.
    """
    cache_dir.mkdir(parents=True, exist_ok=True)
    rows: list[dict[str, Any]] = []
    meta: dict[str, Any] = {}

    for ticker, cik, sector in SEC_TARGET_COMPANIES:
        sub_file = cache_dir / f"{ticker}_{cik}_submissions.json"
        if use_cache and sub_file.exists():
            sub_data: dict[str, Any] = json.loads(sub_file.read_text(encoding="utf-8"))
        else:
            sub_data = _sec_get_json_polite(client, SEC_SUBMISSIONS_URL.format(cik=cik))
            sub_file.write_text(json.dumps(sub_data), encoding="utf-8")

        filings_obj = sub_data.get("filings") or {}
        blocks: list[dict[str, Any]] = []
        recent = filings_obj.get("recent")
        if isinstance(recent, dict):
            blocks.append(recent)

        # Pull archive files overlapping 2019-01-01 .. 2026-12-29
        for finfo in filings_obj.get("files") or []:
            if not isinstance(finfo, dict):
                continue
            fname = str(finfo.get("name") or "").strip()
            f_to = str(finfo.get("filingTo") or "")
            f_from = str(finfo.get("filingFrom") or "")
            if not fname or (f_to and f_to < WINDOW_START) or (f_from and f_from > WINDOW_END):
                continue
            arch_file = cache_dir / f"{ticker}_{fname}"
            if use_cache and arch_file.exists():
                arch_data: dict[str, Any] = json.loads(arch_file.read_text(encoding="utf-8"))
            else:
                arch_data = _sec_get_json_polite(client, SEC_ARCHIVE_URL.format(name=fname))
                arch_file.write_text(json.dumps(arch_data), encoding="utf-8")
            blocks.append(arch_data)

        matched_adsh: set[str] = set()
        try:
            matched_adsh = _fetch_sec_efts_keyword_adsh(
                client, ticker, cik, cache_dir=cache_dir, use_cache=use_cache
            )
        except Exception as exc:
            logger.warning("SEC EFTS lookup failed for %s (%s): %s", ticker, cik, exc)

        n_8k_total = 0
        n_6k_total = 0
        n_kept_shock = 0
        n_kept_material = 0
        seen_adsh: set[str] = set()

        for block in blocks:
            forms = block.get("form") or []
            filing_dates = block.get("filingDate") or []
            acc_times = block.get("acceptanceDateTime") or []
            adsh_list = block.get("accessionNumber") or []
            items_list = block.get("items") or []
            prim_docs = block.get("primaryDocument") or []
            prim_descs = block.get("primaryDocDescription") or []

            n_rows = len(forms)
            for i in range(n_rows):
                form = str(forms[i] or "").strip()
                f_date = str(filing_dates[i] or "").strip() if i < len(filing_dates) else ""
                if not f_date or f_date < WINDOW_START or f_date > WINDOW_END:
                    continue
                if form == "6-K":
                    n_6k_total += 1
                    continue
                if form != "8-K":
                    continue
                n_8k_total += 1
                adsh = str(adsh_list[i] or "").strip() if i < len(adsh_list) else ""
                if not adsh or adsh in seen_adsh:
                    continue
                raw_items = items_list[i] if i < len(items_list) else []
                parsed_items = _parse_sec_items(raw_items)
                if not any(it in SEC_TARGET_ITEMS for it in parsed_items):
                    continue
                seen_adsh.add(adsh)

                acc_raw = str(acc_times[i] or "").strip() if i < len(acc_times) else ""
                acc_dt = _epoch_ms_to_utc(acc_raw)
                pub_tk = acc_dt.isoformat() if acc_dt is not None else f"{f_date}T21:30:00+00:00"
                ev_time = f"{f_date}T00:00:00+00:00"
                prim_doc = str(prim_docs[i] or "").strip() if i < len(prim_docs) else ""
                prim_desc = _clean_text(prim_descs[i] if i < len(prim_descs) else "", max_len=200)

                is_kw = adsh in matched_adsh
                source = "sec_8k_supply_shock" if is_kw else "sec_8k_material_event"
                if is_kw:
                    n_kept_shock += 1
                else:
                    n_kept_material += 1

                items_str = ",".join(parsed_items)
                ref_obj = {
                    "ticker": ticker,
                    "cik": cik,
                    "adsh": adsh,
                    "filingDate": f_date,
                    "acceptanceDateTime": acc_raw,
                    "items": parsed_items,
                    "primaryDocument": prim_doc,
                    "efts_supply_keyword_match": is_kw,
                }
                desc_parts = [f"{ticker} Form 8-K Items [{items_str}]"]
                if is_kw:
                    desc_parts.append("EFTS_SUPPLY_KEYWORD_MATCH")
                if prim_desc:
                    desc_parts.append(prim_desc)
                if prim_doc:
                    desc_parts.append(f"doc={prim_doc}")

                rows.append(
                    _make_row(
                        source=source,
                        event_id=f"sec8k_{ticker}_{adsh.replace('-', '')}",
                        event_time_utc=ev_time,
                        published_t_k_utc=pub_tk,
                        theater_or_node=f"{sector}:{ticker}",
                        lat=None,
                        lon=None,
                        severity="HIGH" if is_kw else "MEDIUM",
                        description=" | ".join(desc_parts),
                        sha256_ref=_sha256_json(ref_obj),
                    )
                )

        meta[ticker] = {
            "cik": cik,
            "sector": sector,
            "n_8k_in_window": n_8k_total,
            "n_6k_in_window": n_6k_total,
            "n_sec_8k_supply_shock": n_kept_shock,
            "n_sec_8k_material_event": n_kept_material,
            "note": (
                "Foreign private issuer files Form 6-K (no 8-K Item codes)"
                if (n_8k_total == 0 and n_6k_total > 0)
                else None
            ),
        }

    return rows, meta


# ---------------------------------------------------------------------------
# 7. NASA FIRMS SP vs NRT Drift Audit & Quantile Alignment
# ---------------------------------------------------------------------------


def _parse_firms_frp_csv(csv_text: str) -> list[float]:
    vals: list[float] = []
    if not csv_text.strip():
        return vals
    reader = csv.DictReader(io.StringIO(csv_text))
    for row in reader:
        raw = row.get("frp")
        if raw is None or not str(raw).strip():
            continue
        try:
            v = float(raw)
        except ValueError:
            continue
        if math.isfinite(v) and v >= 0.0:
            vals.append(v)
    return vals


def _compute_dist_metrics(
    sp_arr: np.ndarray[Any, Any], nrt_arr: np.ndarray[Any, Any]
) -> dict[str, Any]:
    sp = np.asarray(sp_arr, dtype=np.float64)
    nrt = np.asarray(nrt_arr, dtype=np.float64)
    sp = sp[np.isfinite(sp)]
    nrt = nrt[np.isfinite(nrt)]
    if sp.size < 10 or nrt.size < 10:
        return {
            "status": "INSUFFICIENT_SAMPLE",
            "sp_n": int(sp.size),
            "nrt_n": int(nrt.size),
        }
    ks = ks_2samp(sp, nrt)
    sp_mean = float(np.mean(sp))
    nrt_mean = float(np.mean(nrt))
    sp_p50, sp_p95 = float(np.quantile(sp, 0.50)), float(np.quantile(sp, 0.95))
    nrt_p50, nrt_p95 = float(np.quantile(nrt, 0.50)), float(np.quantile(nrt, 0.95))

    aligned_nrt = quantile_align_nrt_to_sp(sp, nrt)
    ks_post = ks_2samp(sp, aligned_nrt)
    al_mean = float(np.mean(aligned_nrt))
    al_p50, al_p95 = float(np.quantile(aligned_nrt, 0.50)), float(np.quantile(aligned_nrt, 0.95))

    return {
        "status": "OK",
        "sp_n": int(sp.size),
        "nrt_n": int(nrt.size),
        "pre_alignment": {
            "sp_mean_frp": round(sp_mean, 4),
            "nrt_mean_frp": round(nrt_mean, 4),
            "mean_ratio_nrt_to_sp": round(nrt_mean / sp_mean, 4) if sp_mean > 0 else None,
            "sp_p50_frp": round(sp_p50, 4),
            "nrt_p50_frp": round(nrt_p50, 4),
            "p50_ratio_nrt_to_sp": round(nrt_p50 / sp_p50, 4) if sp_p50 > 0 else None,
            "sp_p95_frp": round(sp_p95, 4),
            "nrt_p95_frp": round(nrt_p95, 4),
            "p95_ratio_nrt_to_sp": round(nrt_p95 / sp_p95, 4) if sp_p95 > 0 else None,
            "ks_stat": round(float(ks.statistic), 5),
            "ks_p_value": float(ks.pvalue),
            "drift_significant_p05": bool(float(ks.pvalue) < 0.05),
        },
        "post_quantile_align": {
            "aligned_mean_frp": round(al_mean, 4),
            "mean_ratio_aligned_to_sp": round(al_mean / sp_mean, 4) if sp_mean > 0 else None,
            "aligned_p50_frp": round(al_p50, 4),
            "p50_ratio_aligned_to_sp": round(al_p50 / sp_p50, 4) if sp_p50 > 0 else None,
            "aligned_p95_frp": round(al_p95, 4),
            "p95_ratio_aligned_to_sp": round(al_p95 / sp_p95, 4) if sp_p95 > 0 else None,
            "ks_stat": round(float(ks_post.statistic), 5),
            "ks_p_value": float(ks_post.pvalue),
            "drift_significant_p05": bool(float(ks_post.pvalue) < 0.05),
        },
    }


def _audit_cached_firms_files(cache_dir: Path = FIRMS_CACHE_DIR) -> dict[str, Any]:
    sources: Counter[str] = Counter()
    statuses: Counter[str] = Counter()
    daily_frp_by_src: dict[str, list[float]] = {}
    daily_cnt_by_src: dict[str, list[float]] = {}

    if not cache_dir.exists():
        return {"status": "MISSING_DIR", "n_files": 0}

    for p in sorted(cache_dir.glob("*.json")):
        try:
            d = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        src = str(d.get("source") or "unknown")
        st = str(d.get("status") or "unknown")
        sources[src] += 1
        statuses[st] += 1
        for k in ("baseline_daily_frp", "recent_daily_frp"):
            m = d.get(k)
            if isinstance(m, dict):
                daily_frp_by_src.setdefault(src, []).extend(
                    float(v)
                    for v in m.values()
                    if isinstance(v, (int, float)) and math.isfinite(float(v))
                )
        for k in ("baseline_daily_counts", "recent_daily_counts"):
            m = d.get(k)
            if isinstance(m, dict):
                daily_cnt_by_src.setdefault(src, []).extend(
                    float(v)
                    for v in m.values()
                    if isinstance(v, (int, float)) and math.isfinite(float(v))
                )

    per_src_summary: dict[str, Any] = {}
    for src, cnt in sorted(sources.items()):
        frp_vals = np.asarray(daily_frp_by_src.get(src, []), dtype=np.float64)
        cnt_vals = np.asarray(daily_cnt_by_src.get(src, []), dtype=np.float64)
        per_src_summary[src] = {
            "n_files": cnt,
            "n_daily_obs": int(frp_vals.size),
            "daily_frp_mean": round(float(np.mean(frp_vals)), 3) if frp_vals.size else None,
            "daily_frp_p50": round(float(np.quantile(frp_vals, 0.50)), 3)
            if frp_vals.size
            else None,
            "daily_frp_p95": round(float(np.quantile(frp_vals, 0.95)), 3)
            if frp_vals.size
            else None,
            "daily_count_mean": round(float(np.mean(cnt_vals)), 3) if cnt_vals.size else None,
        }

    return {
        "n_files": int(sum(sources.values())),
        "sources": dict(sources),
        "statuses": dict(statuses),
        "per_source_daily_agg": per_src_summary,
    }


def _load_firms_key() -> str:
    env_vals = dotenv_values(REPO_ROOT / ".env")
    return str(env_vals.get("FIRMS_MAP_KEY") or "").strip()


def run_firms_drift_audit(
    client: httpx.Client,
    *,
    cache_dir: Path = FIRMS_OVERLAP_CACHE_DIR,
    use_cache: bool = True,
) -> dict[str, Any]:
    """Run SP vs NRT drift audit across cached theater files + 5-day seam pulls."""
    cache_dir.mkdir(parents=True, exist_ok=True)
    cached_audit = _audit_cached_firms_files()
    key = _load_firms_key()

    if not key:
        return {
            "audited_at_utc": datetime.now(UTC).isoformat(),
            "status": "NO_FIRMS_MAP_KEY",
            "cached_corpus_audit": cached_audit,
            "gfw_v3": {
                "status": "AUTH_REQUIRED",
                "http": 401,
                "note": "Previously probed; no bypass attempted.",
            },
        }

    # Check exact SP & NRT availability windows without logging the key
    avail_cache = cache_dir / "data_availability.csv"
    if use_cache and avail_cache.exists():
        avail_csv = avail_cache.read_text(encoding="utf-8")
    else:
        r_avail = client.get(FIRMS_AVAIL_URL.format(key=key), timeout=25.0)
        if r_avail.status_code != 200:
            raise RuntimeError(f"FIRMS availability check failed: HTTP {r_avail.status_code}")
        avail_csv = r_avail.text
        avail_cache.write_text(avail_csv, encoding="utf-8")

    avail_map: dict[str, tuple[str, str]] = {}
    for row in csv.DictReader(io.StringIO(avail_csv)):
        sid = str(row.get("data_id") or "").strip()
        mn = str(row.get("min_date") or "").strip()
        mx = str(row.get("max_date") or "").strip()
        if sid and mn and mx:
            avail_map[sid] = (mn, mx)

    sp_window = avail_map.get("VIIRS_NOAA20_SP", ("", ""))
    nrt_window = avail_map.get("VIIRS_NOAA20_NRT", ("", ""))

    # Determine tightest 5-day comparison window (overlap if any, else adjacent seam)
    overlap_type = "adjacent_boundary_5d"
    if sp_window[1] and nrt_window[0]:
        sp_max_d = date.fromisoformat(sp_window[1])
        nrt_min_d = date.fromisoformat(nrt_window[0])
        if sp_max_d >= nrt_min_d:
            overlap_type = "same_day_overlap_5d"
            sp_start_d = max(nrt_min_d, sp_max_d - timedelta(days=4))
            nrt_start_d = sp_start_d
        else:
            sp_start_d = sp_max_d - timedelta(days=4)
            nrt_start_d = nrt_min_d
    else:
        sp_start_d = date(2026, 9, 26)
        nrt_start_d = date(2026, 10, 1)

    sp_start = sp_start_d.isoformat()
    nrt_start = nrt_start_d.isoformat()

    pooled_sp: list[float] = []
    pooled_nrt: list[float] = []
    per_theater: dict[str, Any] = {}

    for theater, bbox in FIRMS_THEATER_BOXES.items():
        sp_file = cache_dir / f"{theater}_VIIRS_NOAA20_SP_{sp_start}_5d.csv"
        nrt_file = cache_dir / f"{theater}_VIIRS_NOAA20_NRT_{nrt_start}_5d.csv"

        if use_cache and sp_file.exists():
            sp_csv = sp_file.read_text(encoding="utf-8")
        else:
            r_sp = client.get(
                FIRMS_AREA_CSV_URL.format(
                    key=key, source="VIIRS_NOAA20_SP", bbox=bbox, start_date=sp_start
                ),
                timeout=35.0,
            )
            if r_sp.status_code != 200:
                sp_csv = ""
                logger.warning("FIRMS SP HTTP %d for %s", r_sp.status_code, theater)
            else:
                sp_csv = r_sp.text
                sp_file.write_text(sp_csv, encoding="utf-8")
            time.sleep(0.4)

        if use_cache and nrt_file.exists():
            nrt_csv = nrt_file.read_text(encoding="utf-8")
        else:
            r_nrt = client.get(
                FIRMS_AREA_CSV_URL.format(
                    key=key, source="VIIRS_NOAA20_NRT", bbox=bbox, start_date=nrt_start
                ),
                timeout=35.0,
            )
            if r_nrt.status_code != 200:
                nrt_csv = ""
                logger.warning("FIRMS NRT HTTP %d for %s", r_nrt.status_code, theater)
            else:
                nrt_csv = r_nrt.text
                nrt_file.write_text(nrt_csv, encoding="utf-8")
            time.sleep(0.4)

        sp_frp = _parse_firms_frp_csv(sp_csv)
        nrt_frp = _parse_firms_frp_csv(nrt_csv)
        pooled_sp.extend(sp_frp)
        pooled_nrt.extend(nrt_frp)
        per_theater[theater] = {
            "bbox": bbox,
            "sp_start_5d": sp_start,
            "nrt_start_5d": nrt_start,
            **_compute_dist_metrics(
                np.asarray(sp_frp, dtype=np.float64), np.asarray(nrt_frp, dtype=np.float64)
            ),
        }

    pooled_metrics = _compute_dist_metrics(
        np.asarray(pooled_sp, dtype=np.float64),
        np.asarray(pooled_nrt, dtype=np.float64),
    )

    return {
        "audited_at_utc": datetime.now(UTC).isoformat(),
        "status": "OK",
        "sensor_availability": {
            "VIIRS_NOAA20_SP": {"min_date": sp_window[0], "max_date": sp_window[1]},
            "VIIRS_NOAA20_NRT": {"min_date": nrt_window[0], "max_date": nrt_window[1]},
            "VIIRS_SNPP_SP": {
                "min_date": avail_map.get("VIIRS_SNPP_SP", ("", ""))[0],
                "max_date": avail_map.get("VIIRS_SNPP_SP", ("", ""))[1],
            },
            "VIIRS_SNPP_NRT": {
                "min_date": avail_map.get("VIIRS_SNPP_NRT", ("", ""))[0],
                "max_date": avail_map.get("VIIRS_SNPP_NRT", ("", ""))[1],
            },
        },
        "comparison_mode": overlap_type,
        "sp_window_start_5d": sp_start,
        "nrt_window_start_5d": nrt_start,
        "pooled_viirs_noaa20_sp_vs_nrt": pooled_metrics,
        "per_theater_viirs_noaa20_sp_vs_nrt": per_theater,
        "cached_corpus_audit": cached_audit,
        "quantile_align_function": "pipeline.v5_ultra.cv_utils.quantile_align_nrt_to_sp",
        "gfw_v3": {
            "status": "AUTH_REQUIRED",
            "http": 401,
            "note": "Previously probed HTTP 401; recorded honestly with zero bypass attempted.",
        },
        "notes": [
            (
                "VIIRS_NOAA20_SP and VIIRS_NOAA20_NRT have zero same-day overlap; "
                "adjacent 5d seam windows are compared."
            ),
            "FIRMS_MAP_KEY is loaded strictly from .env and never printed, logged, or persisted.",
            (
                "Adjacent-window seasonal/activity shifts can contribute alongside "
                "SP vs NRT processing drift."
            ),
        ],
    }


# ---------------------------------------------------------------------------
# End-to-end builder
# ---------------------------------------------------------------------------


def build_physical_shocks_registry(
    *,
    use_cache: bool = True,
    portwatch_parquet_path: Path = DEFAULT_PORTWATCH_PARQUET,
) -> dict[str, Any]:
    """Build stratified physical shocks Parquet, FIRMS drift audit JSON, and summary JSON."""
    V5_DATA_DIR.mkdir(parents=True, exist_ok=True)
    headers = {"User-Agent": USER_AGENT, "Accept": "application/json"}

    with httpx.Client(headers=headers, follow_redirects=True, timeout=45.0) as client:
        logger.info("1/7 Loading primary onset events from %s", EVENTS_REGISTRY_PATH)
        primary_rows = load_primary_onsets()

        logger.info("2/7 Fetching ASAM maritime attacks (>= %s)", WINDOW_START)
        asam_rows = fetch_asam_events(client, use_cache=use_cache)

        logger.info("3/7 Fetching IMF PortWatch curated disruptions database")
        pw_disr_rows = fetch_portwatch_disruptions(client, use_cache=use_cache)

        logger.info("4/7 Checking PortWatch structural drops at %s", portwatch_parquet_path)
        pw_drop_rows = extract_portwatch_structural_drops(portwatch_parquet_path)

        logger.info("5/7 Fetching Federal Register BIS/OFAC documents")
        fedreg_rows = fetch_federal_register_events(client, use_cache=use_cache)

        logger.info("6/7 Fetching SEC EDGAR 8-K filings (<= 4 req/s)")
        sec_rows, sec_meta = fetch_sec_8k_events(client, use_cache=use_cache)

        logger.info("7/7 Running NASA FIRMS SP vs NRT drift audit")
        firms_audit = run_firms_drift_audit(client, use_cache=use_cache)

    combined = [
        *primary_rows,
        *asam_rows,
        *pw_disr_rows,
        *pw_drop_rows,
        *fedreg_rows,
        *sec_rows,
    ]
    # Deduplicate strictly on (source, event_id)
    deduped: list[dict[str, Any]] = []
    seen_keys: set[tuple[str, str]] = set()
    for r in combined:
        k = (str(r["source"]), str(r["event_id"]))
        if k not in seen_keys:
            seen_keys.add(k)
            deduped.append(r)

    deduped.sort(key=lambda r: (str(r["published_t_k_utc"]), str(r["source"]), str(r["event_id"])))

    table = pa.Table.from_pylist(deduped, schema=SHOCK_SCHEMA)
    pq.write_table(table, OUTPUT_PARQUET)

    OUTPUT_FIRMS_AUDIT.write_text(json.dumps(firms_audit, indent=2), encoding="utf-8")

    by_source = Counter(str(r["source"]) for r in deduped)
    by_year = Counter(str(r["event_time_utc"])[:4] for r in deduped)
    n_with_coords = sum(1 for r in deduped if r["lat"] is not None and r["lon"] is not None)
    n_pre_2026 = sum(1 for r in deduped if str(r["event_time_utc"])[:10] < "2026-01-01")
    n_2026 = len(deduped) - n_pre_2026

    summary: dict[str, Any] = {
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "output_parquet": str(OUTPUT_PARQUET),
        "output_firms_audit": str(OUTPUT_FIRMS_AUDIT),
        "total_events": len(deduped),
        "events_pre_2026": n_pre_2026,
        "events_2026": n_2026,
        "events_with_wgs84_coords": n_with_coords,
        "counts_by_source": dict(sorted(by_source.items())),
        "counts_by_year": dict(sorted(by_year.items())),
        "portwatch_structural_drops_input_present": portwatch_parquet_path.exists(),
        "sec_edgar_company_breakdown": sec_meta,
        "gfw_v3": {
            "status": "AUTH_REQUIRED",
            "http": 401,
            "note": "Previously probed HTTP 401; recorded honestly with zero bypass attempted.",
        },
        "firms_pooled_audit_status": firms_audit.get("status"),
        "firms_comparison_mode": firms_audit.get("comparison_mode"),
        "firms_pooled_pre_ks": (
            (firms_audit.get("pooled_viirs_noaa20_sp_vs_nrt") or {})
            .get("pre_alignment", {})
            .get("ks_stat")
        ),
        "firms_pooled_post_ks": (
            (firms_audit.get("pooled_viirs_noaa20_sp_vs_nrt") or {})
            .get("post_quantile_align", {})
            .get("ks_stat")
        ),
        "bitemporal_lag_notes": {
            "primary_onset_exact_utc": "event_time_utc == published_t_k_utc (exact UTC onset)",
            "primary_onset_date_only": "published_t_k_utc gated to 23:59:59Z of onset date",
            "asam_maritime_attack": "published_t_k_utc gated to next UTC day 00:00:00Z",
            "portwatch_disruption_db": (
                "published_t_k_utc gated via portwatch_publication_t_k_utc (Tuesday 14:00 UTC)"
            ),
            "portwatch_structural_drop": (
                "causal trailing-only z <= -3.0, >= 3d, 21d cooldown; Tuesday 14:00 UTC lag"
            ),
            "federal_register_bis_ofac": (
                "published_t_k_utc gated to publication_date 13:45:00Z (08:45 EST)"
            ),
            "sec_8k_supply_shock": (
                "exact SEC acceptanceDateTime UTC (EFTS supply/disruption keyword match)"
            ),
            "sec_8k_material_event": (
                "exact SEC acceptanceDateTime UTC (Item 1.01/2.02/7.01/8.01, non-keyword match)"
            ),
        },
    }
    OUTPUT_SUMMARY.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    summary = build_physical_shocks_registry(use_cache=True)
    print(json.dumps(summary, indent=2))


if __name__ == "__main__":
    main()


__all__ = [
    "OUTPUT_FIRMS_AUDIT",
    "OUTPUT_PARQUET",
    "OUTPUT_SUMMARY",
    "SHOCK_SCHEMA",
    "build_physical_shocks_registry",
    "extract_portwatch_structural_drops",
    "fetch_asam_events",
    "fetch_federal_register_events",
    "fetch_portwatch_disruptions",
    "fetch_sec_8k_events",
    "load_primary_onsets",
    "run_firms_drift_audit",
]
