"""AIR domain connectors: ADS-B roles, VIP STAND_DOWN, geometric NOTAM/CZIB/KICZ & silence."""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import duckdb
import httpx
import psycopg

from pipeline.signals.baseline import (
    clamp_score,
    compute_mean_std,
    compute_z_score,
    select_baseline_mode,
    shrink_anomaly_score,
)
from pipeline.signals.connectors._common import (
    DEFAULT_SILVER_DIR,
    SIGNAL_CACHE_DIR,
    USER_AGENT,
    as_utc,
    cache_read,
    cache_write,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
    evaluate_dead_mans_switch,
    parquet_glob,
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

FAA_KICZ_URL = "https://www.faa.gov/air_traffic/publications/us_restrictions"

_TANKER_ISR_TYPE_RE = re.compile(
    r"\b(K35[RE]|KC135|KC46|K46|A332|A330|MRTT|E3[A-Z]*|RC135|R135|RQ4|P8|E8|KC10|B703)\b",
    re.IGNORECASE,
)
_HEAVY_AIRLIFT_TYPE_RE = re.compile(
    r"\b(C17|C5M|C5|A400|A40M|IL76|A124|AN124|C130|C30J)\b",
    re.IGNORECASE,
)
_VIP_GOV_TYPE_RE = re.compile(
    r"\b(GLF[456]|G550|G650|C32A|C40|B752|VC25|A319|E4B)\b",
    re.IGNORECASE,
)
_VIP_CALLSIGN_RE = re.compile(
    r"^(SAM|AF1|AF2|EXEC|CTM|IAM|RFR|KAF|QTR\d{1,2}|GAF)\d*",
    re.IGNORECASE,
)
_ALT_BAND_RE = re.compile(r"\b(SFC|GND|FL\d{3})\s*(?:-|TO)\s*(UNL|FL\d{3}|\d{4,5}FT)\b", re.I)
_UTC_WINDOW_RE = re.compile(r"\b(20\d{2}-\d{2}-\d{2}[T\s]\d{2}:\d{2}Z?)\b")
_LATLON_POLY_RE = re.compile(r"\b([NS]\d{4,6}[EW]\d{5,7})\b")


def classify_aircraft_role(
    aircraft_type: str | None,
    callsign: str | None = None,
    *,
    is_military: bool = False,
) -> str:
    """Separate aircraft observations into operational roles."""
    ac = str(aircraft_type or "").strip()
    cs = str(callsign or "").strip()
    if cs and _VIP_CALLSIGN_RE.search(cs):
        return "VIP_GOV_MEDIATION"
    if ac and _TANKER_ISR_TYPE_RE.search(ac):
        return "TANKER_ISR"
    if ac and _HEAVY_AIRLIFT_TYPE_RE.search(ac):
        return "HEAVY_AIRLIFT_SURGE"
    if is_military and ac and _VIP_GOV_TYPE_RE.search(ac):
        return "VIP_GOV_MEDIATION"
    if is_military:
        return "MIL_OTHER"
    return "CIVIL"


def parse_airspace_notice_geometry(text: str) -> dict[str, Any]:
    """Extract altitude band, UTC effective window, polygon tokens, and tightness from notices."""
    alt_m = _ALT_BAND_RE.search(text or "")
    alt_band = f"{alt_m.group(1).upper()}-{alt_m.group(2).upper()}" if alt_m else None
    utc_hits = sorted(set(_UTC_WINDOW_RE.findall(text or "")))
    poly_pts = _LATLON_POLY_RE.findall(text or "")

    tightness = "UNKNOWN"
    if len(utc_hits) >= 2:
        try:
            t1 = as_utc(datetime.fromisoformat(utc_hits[0].replace("Z", "+00:00")))
            t2 = as_utc(datetime.fromisoformat(utc_hits[1].replace("Z", "+00:00")))
            span_h = abs((t2 - t1).total_seconds()) / 3600.0
            tightness = "TIGHT_WINDOW" if span_h <= 168.0 else "BROAD_MULTI_MONTH"
        except Exception:
            tightness = "UNKNOWN"
    elif re.search(r"\b(until\s+further\s+notice|permanent|multi-month|90\s*days?)\b", text, re.I):
        tightness = "BROAD_MULTI_MONTH"

    return {
        "altitude_band": alt_band,
        "utc_window_tokens": utc_hits[:4],
        "polygon_point_count": len(poly_pts),
        "operational_tightness": tightness,
    }


def compute_air_tanker_isr_and_avoidance(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    t_v: datetime,
    t_k: datetime,
    silver_dir: Path = DEFAULT_SILVER_DIR,
    weather_explained: bool = False,
) -> dict[str, Any]:
    """Compute live tanker/ISR, airlift, VIP stand-down & civil density drop <= (t_v, t_k)."""
    if len(bbox) != 4:
        return {
            "status": "NO_BBOX",
            "baseline_days": 0.0,
            "warmup": True,
            "tanker_racetrack_alerts": 0,
            "isr_awacs_alerts": 0,
            "mil_recent_6h": 0,
            "tanker_isr_recent_6h": 0,
            "heavy_airlift_recent_6h": 0,
            "vip_mediation_recent_6h": 0,
            "mil_base_mean": 0.0,
            "mil_base_std": 1.0,
            "mil_z_score": 0.0,
            "civil_recent_3h": 0,
            "civil_baseline_mean_3h": 0.0,
            "civil_baseline_std_3h": 1.0,
            "civil_drop_pct": 0.0,
            "tanker_isr_active": False,
            "heavy_airlift_active": False,
            "vip_mediation_active": False,
            "civil_avoidance_flagged": False,
            "weather_explained": weather_explained,
            "dead_mans_switch": {"triggered": False},
            "evidence_ids": [],
        }

    tv = as_utc(t_v)
    tk = as_utc(t_k)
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
    airlift_recent = 0
    vip_recent = 0
    civil_recent = 0
    civil_base_mean = 0.0
    civil_base_std = 1.0
    mil_base_mean = 0.0
    mil_base_std = 1.0
    mil_z = 0.0
    civil_drop_pct = 0.0
    baseline_days = 0.0

    glob_p = parquet_glob(silver_dir, "adsb_states")
    if glob_p:
        try:
            dcon = duckdb.connect()
            try:
                rows = dcon.execute(
                    f"""
                    SELECT icao24, aircraft_type, is_military, event_time, callsign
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
                times = [as_utc(r[3]) for r in rows if r[3] is not None]
                if times:
                    baseline_days = round(max(0.0, (tv - min(times)).total_seconds() / 86400.0), 2)
                recent_mil_ids: set[str] = set()
                recent_tanker_ids: set[str] = set()
                recent_airlift_ids: set[str] = set()
                recent_vip_ids: set[str] = set()
                recent_civ_ids: set[str] = set()
                civ_buckets: dict[int, set[str]] = {}
                mil_buckets: dict[int, set[str]] = {}
                for icao, ac_type, is_mil, et, callsign in rows:
                    if et is None:
                        continue
                    dt_utc = as_utc(et)
                    role = classify_aircraft_role(
                        str(ac_type) if ac_type else None,
                        str(callsign) if callsign else None,
                        is_military=bool(is_mil),
                    )
                    if dt_utc >= recent_6h:
                        if role in ("TANKER_ISR", "HEAVY_AIRLIFT_SURGE", "MIL_OTHER"):
                            recent_mil_ids.add(str(icao))
                        if role == "TANKER_ISR":
                            recent_tanker_ids.add(str(icao))
                        elif role == "HEAVY_AIRLIFT_SURGE":
                            recent_airlift_ids.add(str(icao))
                        elif role == "VIP_GOV_MEDIATION":
                            recent_vip_ids.add(str(icao))
                    if dt_utc >= recent_3h and role == "CIVIL":
                        recent_civ_ids.add(str(icao))
                    elif dt_utc < recent_3h:
                        bidx = int((recent_3h - dt_utc).total_seconds() // (3 * 3600))
                        if role in ("TANKER_ISR", "HEAVY_AIRLIFT_SURGE", "MIL_OTHER"):
                            mil_buckets.setdefault(bidx, set()).add(str(icao))
                        elif role == "CIVIL":
                            civ_buckets.setdefault(bidx, set()).add(str(icao))

                mil_recent = len(recent_mil_ids)
                tanker_isr_recent = len(recent_tanker_ids)
                airlift_recent = len(recent_airlift_ids)
                vip_recent = len(recent_vip_ids)
                civil_recent = len(recent_civ_ids)

                if civ_buckets:
                    c_vals = [float(len(v)) for v in civ_buckets.values()]
                    civil_base_mean, civil_base_std = compute_mean_std(c_vals, min_std=1.0)
                    civil_base_mean = round(civil_base_mean, 2)
                    if civil_base_mean >= 5.0:
                        civil_drop_pct = round(
                            max(0.0, (civil_base_mean - civil_recent) / civil_base_mean) * 100.0,
                            1,
                        )
                if mil_buckets:
                    m_vals = [float(len(v)) for v in mil_buckets.values()]
                    mil_base_mean, mil_base_std = compute_mean_std(m_vals, min_std=1.0)
                    mil_base_mean = round(mil_base_mean, 2)
                    mil_z = round(
                        compute_z_score(float(mil_recent), mil_base_mean, mil_base_std), 2
                    )
        except Exception:
            pass

    warmup = baseline_days < 3.0
    min_drop_pct = 65.0 if warmup else 55.0
    raw_civil_avoidance = civil_base_mean >= 5.0 and civil_drop_pct >= min_drop_pct
    civil_avoidance = raw_civil_avoidance and not weather_explained
    tanker_isr_active = (
        (tanker_alerts + isr_alerts) > 0
        or tanker_isr_recent >= 2
        or (mil_z >= 2.0 and mil_recent >= 3)
    )
    heavy_airlift_active = airlift_recent >= 2
    vip_mediation_active = vip_recent >= 1

    dms = evaluate_dead_mans_switch(
        observed_count=float(civil_recent),
        baseline_mean=float(civil_base_mean),
        collector_status="WARMUP" if warmup else "LIVE",
        weather_explained=weather_explained,
        min_baseline=8.0,
    )

    if civil_avoidance:
        ev_ids.append(f"adsb:civil_drop:{int(civil_drop_pct)}pct")
    if tanker_isr_recent >= 2 and not any(e.startswith("alert:") for e in ev_ids):
        ev_ids.append(f"adsb:tanker_isr:{tanker_isr_recent}")
    if heavy_airlift_active:
        ev_ids.append(f"adsb:airlift:{airlift_recent}")
    if vip_mediation_active:
        ev_ids.append(f"adsb:vip_mediation:{vip_recent}")

    return {
        "status": "WARMUP" if warmup else "LIVE",
        "historical_archive": "AVAILABLE_HEAVY_3GB_DAY",
        "baseline_days": baseline_days,
        "warmup": warmup,
        "tanker_racetrack_alerts": tanker_alerts,
        "isr_awacs_alerts": isr_alerts,
        "mil_recent_6h": mil_recent,
        "tanker_isr_recent_6h": tanker_isr_recent,
        "heavy_airlift_recent_6h": airlift_recent,
        "vip_mediation_recent_6h": vip_recent,
        "mil_base_mean": mil_base_mean,
        "mil_base_std": mil_base_std,
        "mil_z_score": mil_z,
        "civil_recent_3h": civil_recent,
        "civil_baseline_mean_3h": civil_base_mean,
        "civil_baseline_std_3h": civil_base_std,
        "civil_drop_pct": civil_drop_pct,
        "tanker_isr_active": tanker_isr_active,
        "heavy_airlift_active": heavy_airlift_active,
        "vip_mediation_active": vip_mediation_active,
        "civil_avoidance_flagged": civil_avoidance,
        "weather_explained": weather_explained,
        "dead_mans_switch": dms,
        "evidence_ids": ev_ids[:4],
    }


def fetch_faa_kicz_advisories(
    *,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Fetch public read-only FAA KICZ / international flight restriction notices."""
    cpath = cache_dir / "faa_kicz.json"
    cached = cache_read(cpath, max_age_s=6 * 3600.0)
    if cached:
        return cached
    if cb_is_open("faa_kicz"):
        return {
            "status": "CIRCUIT_OPEN",
            "fetched_at": datetime.now(UTC).isoformat(),
            "kicz_refs": [],
            "fir_mentions": [],
            "geometry": {},
        }

    try:
        resp = httpx.get(
            FAA_KICZ_URL,
            timeout=timeout_s,
            follow_redirects=True,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        text = resp.text
        hits = sorted(set(re.findall(r"\bKICZ\s+[A-Z0-9/-]{3,16}\b", text)))
        fir_hits = sorted(set(re.findall(r"\b(?:MUFH|OIIX|OSTT|SVZM|ORBB|LLLL)\b", text)))
        geom = parse_airspace_notice_geometry(text)
        payload: dict[str, Any] = {
            "status": "OK",
            "fetched_at": datetime.now(UTC).isoformat(),
            "source_url": FAA_KICZ_URL,
            "kicz_refs": hits[:25],
            "fir_mentions": fir_hits[:25],
            "geometry": geom,
        }
        cb_record_ok("faa_kicz")
        cache_write(cpath, payload)
        return payload
    except Exception as exc:
        cb_record_fail("faa_kicz")
        return {
            "status": f"ERROR:{type(exc).__name__}",
            "fetched_at": datetime.now(UTC).isoformat(),
            "kicz_refs": [],
            "fir_mentions": [],
            "geometry": {},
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
    tv = as_utc(t_v)
    tk = as_utc(t_k)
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
        cached_kicz = cache_read(cache_dir / "faa_kicz.json", max_age_s=0.0) or {}
        fetched_str = cached_kicz.get("fetched_at")
        if fetched_str and as_utc(datetime.fromisoformat(str(fetched_str))) <= tk:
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
        "kicz_fetched_at": kicz.get("fetched_at"),
        "kicz_geometry": kicz.get("geometry") or {},
        "civil_avoidance_flagged": civil_avoidance_flagged,
        "compound_closure_confirmed": compound,
    }


def evaluate_air_readings(
    conn: psycopg.Connection[Any],
    *,
    bbox: list[float],
    fir_codes: list[str],
    t_v: datetime,
    t_k: datetime,
    silver_dir: Path = DEFAULT_SILVER_DIR,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = False,
    weather_explained: bool = False,
) -> tuple[list[SignalReading], dict[str, Any], dict[str, Any]]:
    """Emit unified `SignalReading` observations for the `AIR` domain."""
    tv = as_utc(t_v)
    tk = as_utc(t_k)
    air_sig = compute_air_tanker_isr_and_avoidance(
        conn,
        bbox=bbox,
        t_v=tv,
        t_k=tk,
        silver_dir=silver_dir,
        weather_explained=weather_explained,
    )
    closure_sig = compute_airspace_closure_compound(
        conn,
        fir_codes=fir_codes,
        civil_avoidance_flagged=bool(air_sig.get("civil_avoidance_flagged")),
        t_v=tv,
        t_k=tk,
        cache_dir=cache_dir,
        allow_network=allow_network,
    )

    b_days = float(air_sig.get("baseline_days") or 0.0)
    b_mode = select_baseline_mode(b_days)
    status = ConnectorStatus.WARMUP if bool(air_sig.get("warmup")) else ConnectorStatus.LIVE
    readings: list[SignalReading] = []

    if air_sig.get("tanker_isr_active"):
        mil_z = float(air_sig.get("mil_z_score") or 0.0)
        raw_tkr = clamp_score(
            max(
                0.62
                if (
                    int(air_sig.get("tanker_racetrack_alerts") or 0)
                    + int(air_sig.get("isr_awacs_alerts") or 0)
                )
                > 0
                else 0.0,
                0.55 if int(air_sig.get("tanker_isr_recent_6h") or 0) >= 2 else 0.0,
                mil_z / 4.0,
            )
        )
        tkr_score = shrink_anomaly_score(raw_tkr, max(b_days, 3.5)) if b_days < 3.0 else raw_tkr
        readings.append(
            SignalReading(
                connector_id="adsb_states",
                domain=DomainId.AIR,
                sub_signal="tanker_isr_surge",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.PRIMARY_VOTE,
                value=float(air_sig.get("tanker_isr_recent_6h") or 0.0),
                baseline_mean=float(air_sig.get("mil_base_mean") or 0.0),
                baseline_std=float(air_sig.get("mil_base_std") or 1.0),
                baseline_days=b_days,
                baseline_mode=b_mode,
                anomaly_score=tkr_score,
                direction=Direction.ESCALATING,
                status=status,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=list(air_sig.get("evidence_ids") or []),
            )
        )

    if air_sig.get("heavy_airlift_active"):
        cnt = int(air_sig.get("heavy_airlift_recent_6h") or 0)
        readings.append(
            SignalReading(
                connector_id="adsb_states",
                domain=DomainId.AIR,
                sub_signal="heavy_airlift_surge",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.CORROBORATOR,
                value=float(cnt),
                baseline_days=b_days,
                baseline_mode=b_mode,
                anomaly_score=clamp_score(min(0.85, 0.45 + 0.08 * cnt)),
                direction=Direction.ESCALATING,
                status=status,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=[f"adsb:airlift:{cnt}"],
            )
        )

    if air_sig.get("vip_mediation_active"):
        cnt = int(air_sig.get("vip_mediation_recent_6h") or 0)
        readings.append(
            SignalReading(
                connector_id="adsb_states",
                domain=DomainId.AIR,
                sub_signal="vip_gov_mediation",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.CORROBORATOR,
                value=float(cnt),
                baseline_days=b_days,
                baseline_mode=b_mode,
                anomaly_score=clamp_score(min(0.75, 0.40 + 0.10 * cnt)),
                direction=Direction.STAND_DOWN,
                status=status,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=[f"adsb:vip_mediation:{cnt}"],
            )
        )

    if air_sig.get("civil_avoidance_flagged"):
        drop_pct = float(air_sig.get("civil_drop_pct") or 0.0)
        readings.append(
            SignalReading(
                connector_id="adsb_states",
                domain=DomainId.AIR,
                sub_signal="civil_air_avoidance",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.CORROBORATOR,
                value=float(air_sig.get("civil_recent_3h") or 0.0),
                baseline_mean=float(air_sig.get("civil_baseline_mean_3h") or 0.0),
                baseline_std=float(air_sig.get("civil_baseline_std_3h") or 1.0),
                baseline_days=b_days,
                baseline_mode=b_mode,
                anomaly_score=clamp_score(drop_pct / 100.0),
                direction=Direction.ESCALATING,
                status=status,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=[f"adsb:civil_drop:{int(drop_pct)}pct"],
            )
        )

    dms = air_sig.get("dead_mans_switch") or {}
    if dms.get("triggered"):
        readings.append(
            SignalReading(
                connector_id="adsb_states",
                domain=DomainId.AIR,
                sub_signal="DEAD_MANS_SWITCH",
                cadence=Cadence.FAST_2_12H,
                role=SignalRole.CORROBORATOR,
                value=float(dms.get("drop_ratio") or 0.0),
                baseline_days=b_days,
                baseline_mode=b_mode,
                anomaly_score=clamp_score(float(dms.get("drop_ratio") or 0.7)),
                direction=Direction.ESCALATING,
                status=status,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=["adsb:dead_mans_switch"],
            )
        )

    czib_ids = list(closure_sig.get("czib_ids") or [])
    if czib_ids:
        readings.append(
            SignalReading(
                connector_id="easa_czib",
                domain=DomainId.AIR,
                sub_signal="easa_czib_advisory",
                cadence=Cadence.MEDIUM_6_24H,
                role=SignalRole.CORROBORATOR,
                value=float(len(czib_ids)),
                baseline_days=0.0,
                baseline_mode=BaselineMode.FLAT_14D,
                anomaly_score=0.80,
                direction=Direction.ESCALATING,
                status=ConnectorStatus.LIVE,
                event_time=tv,
                ingested_at=tk,
                evidence_ids=czib_ids[:4],
            )
        )

    kicz_firs = list(closure_sig.get("kicz_firs") or [])
    if kicz_firs:
        fetched_raw = closure_sig.get("kicz_fetched_at")
        fetched_dt = as_utc(datetime.fromisoformat(str(fetched_raw))) if fetched_raw else tk
        readings.append(
            SignalReading(
                connector_id="faa_kicz",
                domain=DomainId.AIR,
                sub_signal="faa_kicz_restriction",
                cadence=Cadence.MEDIUM_6_24H,
                role=SignalRole.CORROBORATOR,
                value=float(len(kicz_firs)),
                baseline_days=0.0,
                baseline_mode=BaselineMode.FLAT_14D,
                anomaly_score=0.80,
                direction=Direction.ESCALATING,
                status=ConnectorStatus.LIVE,
                event_time=fetched_dt,
                ingested_at=fetched_dt,
                evidence_ids=[f"faa:kicz:{','.join(kicz_firs[:2])}"],
            )
        )

    return readings, air_sig, closure_sig
