"""BGP & RIPE Atlas microstructure telemetry for Neton v4.

Extends raw country prefix counts with:
- RIPEstat ``country-routing-stats`` (prefix withdrawal velocity & visibility drops)
- RIPEstat ``as-path-length`` (AS-path inflation & prepending ratios per critical ASN)
- IODA v2 ``signals/raw/country/{cc}`` (BGP/GTR/active-probing visibility drops)
- RIPE Atlas ping measurements (RTT p95/p99 & packet loss ratio)

Enforces the v3.2 anti-maintenance gate (``>= 2`` independent critical ASNs OR
``1`` critical ASN + RIPE Atlas / IODA corroboration) AND ``Pfx% >= 0.25%``
materiality filter as separate boolean gates — raw continuous features are
NEVER zeroed out before BOCPD / Hawkes ingestion.
"""

from __future__ import annotations

import math
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx

from pipeline.signals.connectors._common import (
    USER_AGENT,
    as_utc,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
)
from pipeline.signals.connectors.ew_net import (
    RIPESTAT_COUNTRY_STATS_URL,
    load_critical_asns,
)

RIPESTAT_AS_PATH_LENGTH_URL = "https://stat.ripe.net/data/as-path-length/data.json"
RIPESTAT_ROUTING_HISTORY_URL = "https://stat.ripe.net/data/routing-history/data.json"
IODA_SIGNALS_RAW_URL = "https://api.ioda.inetintel.cc.gatech.edu/v2/signals/raw/country/{cc}"
RIPE_ATLAS_MEASUREMENTS_URL = "https://atlas.ripe.net/api/v2/measurements/"

MIN_MATERIAL_PFX_DROP_PCT = 0.25


def _percentile(values: list[float], q: float) -> float | None:
    """Linear-interpolated percentile for non-empty float list (q in [0, 100])."""
    if not values:
        return None
    s = sorted(values)
    if len(s) == 1:
        return round(s[0], 3)
    pos = (max(0.0, min(100.0, q)) / 100.0) * (len(s) - 1)
    lo = math.floor(pos)
    hi = min(len(s) - 1, lo + 1)
    frac = pos - lo
    return round(s[lo] + frac * (s[hi] - s[lo]), 3)


def _median(values: list[float]) -> float | None:
    return _percentile(values, 50.0)


def _mad_scale(values: list[float], med: float, min_scale: float = 1.0) -> float:
    if not values:
        return min_scale
    abs_devs = [abs(v - med) for v in values]
    mad = _median(abs_devs) or 0.0
    return max(min_scale, 1.4826 * mad)


def parse_as_path_length_stats(payload: dict[str, Any]) -> dict[str, Any]:
    """Summarize RIPEstat ``as-path-length`` collector statistics for one ASN."""
    stats = ((payload.get("data") or {}).get("stats")) or []
    total_obs = 0.0
    stripped_wsum = 0.0
    unstripped_wsum = 0.0
    max_stripped = 0.0
    max_unstripped = 0.0
    collector_count = 0

    for entry in stats:
        if not isinstance(entry, dict):
            continue
        cnt = float(entry.get("count") or 0.0)
        if cnt <= 0.0:
            continue
        st = entry.get("stripped") or {}
        ust = entry.get("unstripped") or {}
        st_avg = st.get("avg")
        ust_avg = ust.get("avg")
        if st_avg is None:
            continue
        collector_count += 1
        total_obs += cnt
        stripped_wsum += float(st_avg) * cnt
        if ust_avg is not None:
            unstripped_wsum += float(ust_avg) * cnt
        else:
            unstripped_wsum += float(st_avg) * cnt
        max_stripped = max(max_stripped, float(st.get("max") or 0.0))
        max_unstripped = max(max_unstripped, float(ust.get("max") or 0.0))

    if total_obs <= 0.0:
        return {
            "status": "NO_DATA",
            "collector_count": 0,
            "avg_stripped_len": None,
            "avg_unstripped_len": None,
            "prepend_inflation": None,
            "max_stripped_len": None,
            "max_unstripped_len": None,
        }

    avg_st = stripped_wsum / total_obs
    avg_ust = unstripped_wsum / total_obs
    prepend_diff = max(0.0, avg_ust - avg_st)
    return {
        "status": "OK",
        "collector_count": collector_count,
        "avg_stripped_len": round(avg_st, 4),
        "avg_unstripped_len": round(avg_ust, 4),
        "prepend_inflation": round(prepend_diff, 4),
        "max_stripped_len": round(max_stripped, 2),
        "max_unstripped_len": round(max_unstripped, 2),
    }


def compute_ioda_visibility_drop(
    ioda_items: list[dict[str, Any]],
    *,
    recent_fraction: float = 0.25,
) -> dict[str, Any]:
    """Compute continuous visibility drop % across IODA v2 signal datasources."""
    preferred = ("bgp", "ping-slash24", "gtr", "merit-nt")
    by_source: dict[str, dict[str, Any]] = {}
    drops: list[float] = []
    latency_vals: list[float] = []
    loss_vals: list[float] = []

    for item in ioda_items:
        if not isinstance(item, dict):
            continue
        ds = str(item.get("datasource") or "").strip()
        raw_list = item.get("values") or []
        if ds == "ping-slash24-loss":
            for v in raw_list:
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    lp = (v[0].get("agg_values") or {}).get("loss_pct")
                    if isinstance(lp, (int, float)):
                        loss_vals.append(float(lp) / 100.0)
                elif isinstance(v, (int, float)):
                    loss_vals.append(float(v) / 100.0 if float(v) > 1.0 else float(v))
            if loss_vals:
                split_l = max(1, int(len(loss_vals) * (1.0 - recent_fraction)))
                by_source[ds] = {
                    "baseline_median": round(_median(loss_vals[:split_l]) or 0.0, 4),
                    "recent_mean": round(
                        sum(loss_vals[split_l:]) / max(1, len(loss_vals[split_l:])), 4
                    ),
                }
                loss_vals = loss_vals[split_l:]
            continue
        if ds == "ping-slash24-latency":
            for v in raw_list:
                if isinstance(v, list) and v and isinstance(v[0], dict):
                    ml = (v[0].get("agg_values") or {}).get("mean_latency")
                    if isinstance(ml, (int, float)):
                        latency_vals.append(float(ml))
                elif isinstance(v, (int, float)):
                    latency_vals.append(float(v))
            if latency_vals:
                split_t = max(1, int(len(latency_vals) * (1.0 - recent_fraction)))
                by_source[ds] = {
                    "baseline_median": round(_median(latency_vals[:split_t]) or 0.0, 3),
                    "recent_mean": round(
                        sum(latency_vals[split_t:]) / max(1, len(latency_vals[split_t:])),
                        3,
                    ),
                }
                latency_vals = latency_vals[split_t:]
            continue
        raw_vals = [float(v) for v in raw_list if isinstance(v, (int, float))]
        if len(raw_vals) < 4:
            continue
        split_idx = max(1, int(len(raw_vals) * (1.0 - recent_fraction)))
        base = raw_vals[:split_idx]
        rec = raw_vals[split_idx:]
        if not base or not rec:
            continue
        base_med = _median(base) or 0.0
        rec_min = min(rec)
        if base_med <= 0.0:
            continue
        drop_pct = max(0.0, (base_med - rec_min) / base_med) * 100.0
        by_source[ds] = {
            "baseline_median": round(base_med, 3),
            "recent_min": round(rec_min, 3),
            "drop_pct": round(drop_pct, 4),
        }
        if ds in preferred:
            drops.append(drop_pct)

    primary_drop = (
        by_source["bgp"]["drop_pct"]
        if "bgp" in by_source and "drop_pct" in by_source["bgp"]
        else (max(drops) if drops else 0.0)
    )
    corrob_drop = max(drops) if drops else 0.0
    return {
        "status": "OK" if by_source else "NO_DATA",
        "datasources": by_source,
        "bgp_visibility_drop_pct": round(float(primary_drop), 4),
        "max_datasource_drop_pct": round(float(corrob_drop), 4),
        "ioda_ping_loss_mean": (
            round(sum(loss_vals) / len(loss_vals), 4) if loss_vals else None
        ),
        "ioda_ping_latency_mean_ms": (
            round(sum(latency_vals) / len(latency_vals), 3) if latency_vals else None
        ),
    }


def compute_prefix_velocity_features(
    stats: list[dict[str, Any]],
    *,
    recent_hours: int = 24,
    baseline_days: int = 14,
    t_c: datetime | None = None,
) -> dict[str, Any]:
    """Compute continuous prefix drop % and withdrawal velocity (prefixes/hour)."""
    ref_utc = as_utc(t_c or datetime.now(UTC))
    rec_start = ref_utc - timedelta(hours=recent_hours)
    base_start = ref_utc - timedelta(days=baseline_days)

    pts: list[tuple[datetime, float, float]] = []
    for row in stats:
        ts_raw = row.get("stats_date")
        v4 = row.get("v4_prefixes_ris")
        if not ts_raw or v4 is None or float(v4) <= 0.0:
            continue
        try:
            dt = as_utc(datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")))
        except ValueError:
            continue
        if dt > ref_utc or dt < base_start:
            continue
        pts.append((dt, float(v4), float(row.get("asns_ris") or 0.0)))

    pts.sort(key=lambda p: p[0])
    if len(pts) < 2:
        return {
            "status": "INSUFFICIENT_HISTORY",
            "prefix_drop_pct": 0.0,
            "prefix_withdrawal_velocity": 0.0,
            "prefix_net_delta_per_hour": 0.0,
            "asn_drop_pct": 0.0,
            "samples": len(pts),
        }

    base_pts = [p for p in pts if p[0] < rec_start]
    rec_pts = [p for p in pts if p[0] >= rec_start]
    if not rec_pts:
        rec_pts = pts[-max(2, len(pts) // 4) :]
        base_pts = pts[: max(1, len(pts) - len(rec_pts))]
    if not base_pts:
        base_pts = pts[:-1]

    base_v4 = [p[1] for p in base_pts]
    base_med = _median(base_v4) or base_v4[-1]
    rec_min = min(p[1] for p in rec_pts)
    prefix_drop_pct = max(0.0, (base_med - rec_min) / max(1.0, base_med)) * 100.0

    base_asns = [p[2] for p in base_pts if p[2] > 0.0]
    rec_asns = [p[2] for p in rec_pts if p[2] > 0.0]
    if base_asns and rec_asns:
        b_asn_med = _median(base_asns) or 0.0
        r_asn_min = min(rec_asns)
        asn_drop_pct = (
            max(0.0, (b_asn_med - r_asn_min) / max(1.0, b_asn_med)) * 100.0
            if b_asn_med > 0.0
            else 0.0
        )
    else:
        asn_drop_pct = 0.0

    # Continuous withdrawal velocity across recent consecutive pairs (prefixes/hour)
    withdrawal_rates: list[float] = []
    signed_rates: list[float] = []
    for i in range(1, len(rec_pts)):
        dt_h = (rec_pts[i][0] - rec_pts[i - 1][0]).total_seconds() / 3600.0
        if dt_h <= 1e-6:
            continue
        delta = rec_pts[i][1] - rec_pts[i - 1][1]
        rate = delta / dt_h
        signed_rates.append(rate)
        withdrawal_rates.append(max(0.0, -rate))

    if not withdrawal_rates and len(pts) >= 2:
        dt_h = max(1e-6, (pts[-1][0] - pts[-2][0]).total_seconds() / 3600.0)
        rate = (pts[-1][1] - pts[-2][1]) / dt_h
        signed_rates.append(rate)
        withdrawal_rates.append(max(0.0, -rate))

    max_withdrawal_vel = max(withdrawal_rates) if withdrawal_rates else 0.0
    net_delta_rate = signed_rates[-1] if signed_rates else 0.0
    return {
        "status": "OK",
        "prefix_drop_pct": round(prefix_drop_pct, 4),
        "prefix_withdrawal_velocity": round(max_withdrawal_vel, 4),
        "prefix_net_delta_per_hour": round(net_delta_rate, 4),
        "asn_drop_pct": round(asn_drop_pct, 4),
        "baseline_v4_median": round(base_med, 1),
        "recent_v4_min": round(rec_min, 1),
        "samples": len(pts),
    }


def compute_atlas_rtt_loss_features(results: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute RTT p95/p99 and packet loss ratio from RIPE Atlas ping result dicts."""
    rtts: list[float] = []
    total_sent = 0
    total_rcvd = 0

    for row in results:
        if not isinstance(row, dict):
            continue
        sent = row.get("sent")
        rcvd = row.get("rcvd")
        if sent is not None and rcvd is not None:
            s_i = max(0, int(sent))
            r_i = max(0, min(s_i, int(rcvd)))
            total_sent += s_i
            total_rcvd += r_i
        packets = row.get("result")
        if isinstance(packets, list):
            for pkt in packets:
                if not isinstance(pkt, dict):
                    continue
                if "rtt" in pkt and pkt["rtt"] is not None:
                    rtts.append(float(pkt["rtt"]))
                    if sent is None:
                        total_sent += 1
                        total_rcvd += 1
                elif "x" in pkt and sent is None:
                    total_sent += 1
        elif row.get("avg") is not None and float(row["avg"]) >= 0.0:
            rtts.append(float(row["avg"]))

    if not rtts and total_sent == 0:
        return {
            "status": "NO_DATA",
            "rtt_p95_ms": None,
            "rtt_p99_ms": None,
            "packet_loss_ratio": None,
            "total_sent": 0,
            "total_rcvd": 0,
            "sample_count": 0,
        }

    loss_ratio = (
        round(max(0.0, min(1.0, (total_sent - total_rcvd) / total_sent)), 4)
        if total_sent > 0
        else None
    )
    return {
        "status": "OK",
        "rtt_p95_ms": _percentile(rtts, 95.0),
        "rtt_p99_ms": _percentile(rtts, 99.0),
        "packet_loss_ratio": loss_ratio,
        "total_sent": total_sent,
        "total_rcvd": total_rcvd,
        "sample_count": len(rtts),
    }


def evaluate_microstructure_gates(
    *,
    prefix_drop_pct: float,
    bgp_visibility_drop_pct: float,
    critical_asn_drop_count: int,
    packet_loss_ratio: float | None = None,
    rtt_p95_ms: float | None = None,
    ioda_max_drop_pct: float = 0.0,
    min_pfx_drop_pct: float = MIN_MATERIAL_PFX_DROP_PCT,
    loss_corrob_thresh: float = 0.05,
    rtt_p95_corrob_ms: float = 350.0,
    ioda_corrob_drop_pct: float = 1.0,
) -> dict[str, bool]:
    """Evaluate v3.2 anti-maintenance & materiality gates WITHOUT mutating raw features."""
    atlas_corrob = (
        (packet_loss_ratio is not None and packet_loss_ratio >= loss_corrob_thresh)
        or (rtt_p95_ms is not None and rtt_p95_ms >= rtt_p95_corrob_ms)
    )
    ioda_corrob = max(bgp_visibility_drop_pct, ioda_max_drop_pct) >= ioda_corrob_drop_pct
    external_corrob = atlas_corrob or ioda_corrob

    anti_maintenance_pass = critical_asn_drop_count >= 2 or (
        critical_asn_drop_count == 1 and external_corrob
    )
    effective_pfx_drop = max(prefix_drop_pct, bgp_visibility_drop_pct)
    pfx_materiality_pass = effective_pfx_drop >= min_pfx_drop_pct
    return {
        "atlas_corrob": atlas_corrob,
        "ioda_corrob": ioda_corrob,
        "has_external_corrob": external_corrob,
        "anti_maintenance_pass": anti_maintenance_pass,
        "pfx_materiality_pass": pfx_materiality_pass,
        "material_outage_gate": bool(anti_maintenance_pass and pfx_materiality_pass),
    }


def _count_critical_asn_drops(
    asn_histories: dict[int, list[dict[str, Any]]],
    *,
    t_c: datetime,
    recent_hours: int = 24,
    baseline_days: int = 14,
) -> tuple[int, list[dict[str, Any]]]:
    """Count independent critical ASNs exhibiting significant prefix drops."""
    rec_start = t_c - timedelta(hours=recent_hours)
    base_start = t_c - timedelta(days=baseline_days)
    deviating: list[dict[str, Any]] = []

    for asn, series in sorted(asn_histories.items()):
        base_vals: list[float] = []
        rec_vals: list[float] = []
        for row in series:
            ts_raw = row.get("ts")
            if not ts_raw:
                continue
            try:
                dt = as_utc(datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")))
            except ValueError:
                continue
            if dt > t_c or dt < base_start:
                continue
            val = float(row.get("active_prefixes") or 0.0)
            if dt >= rec_start:
                rec_vals.append(val)
            else:
                base_vals.append(val)
        if not rec_vals or len(base_vals) < 3:
            continue
        med = _median(base_vals) or 0.0
        scale = _mad_scale(base_vals, med, min_scale=1.0)
        r_min = min(rec_vals)
        mod_z = (r_min - med) / scale
        drop_pct = max(0.0, (med - r_min) / max(1.0, med)) * 100.0
        if (drop_pct >= 2.0 and mod_z <= -2.5) or drop_pct >= 5.0:
            deviating.append(
                {
                    "asn": asn,
                    "drop_pct": round(drop_pct, 3),
                    "mod_z": round(mod_z, 3),
                    "baseline_median": round(med, 1),
                    "recent_min": round(r_min, 1),
                }
            )
    return len(deviating), deviating


def _extract_asn_checkpoints(data: dict[str, Any]) -> list[dict[str, Any]]:
    """Convert RIPEstat ``routing-history`` ``by_origin`` timelines to 4h checkpoints."""
    by_origin = data.get("by_origin") or []
    events: list[tuple[datetime, int]] = []
    for entry in by_origin:
        if not isinstance(entry, dict):
            continue
        for pref in entry.get("prefixes") or []:
            if not isinstance(pref, dict):
                continue
            for tl in pref.get("timelines") or []:
                st_raw = tl.get("starttime")
                en_raw = tl.get("endtime")
                if not st_raw or not en_raw:
                    continue
                try:
                    st = as_utc(datetime.fromisoformat(str(st_raw).replace("Z", "+00:00")))
                    en = as_utc(datetime.fromisoformat(str(en_raw).replace("Z", "+00:00")))
                except ValueError:
                    continue
                events.append((st, 1))
                events.append((en, -1))
    if not events:
        return []
    events.sort(key=lambda x: x[0])
    t_cur = events[0][0]
    t_max = events[-1][0]
    cur = 0
    idx = 0
    out: list[dict[str, Any]] = []
    # Strictly exclude t_max where all active timeline intervals emit -1 end-markers
    while t_cur < t_max and len(out) < 200:
        while idx < len(events) and events[idx][0] <= t_cur:
            cur += events[idx][1]
            idx += 1
        out.append({"ts": t_cur.isoformat(), "active_prefixes": max(0, cur)})
        t_cur += timedelta(hours=4)
    return out


def fetch_live_bgp_microstructure(
    country_code: str,
    *,
    critical_asns: list[int] | None = None,
    timeout_s: float = 12.0,
) -> dict[str, Any]:
    """Fetch live BGP & RIPE Atlas microstructure telemetry for a country code.

    Continuous features are ALWAYS preserved verbatim for BOCPD / Hawkes models.
    The v3.2 anti-maintenance and ``Pfx% >= 0.25%`` materiality gates are returned
    separately under ``material_outage_gate`` and ``gates``.
    """
    cc = country_code.strip().upper()
    now_utc = datetime.now(UTC)
    start_14d = now_utc - timedelta(days=14)
    start_24h = now_utc - timedelta(hours=24)
    start_30m = now_utc - timedelta(minutes=30)
    headers = {"User-Agent": USER_AGENT}

    if critical_asns is None:
        loaded = load_critical_asns(cc)
        asn_list = [int(a["asn"]) for a in loaded if "asn" in a]
    else:
        asn_list = [int(a) for a in critical_asns]

    source_status: dict[str, str] = {}

    # 1. RIPEstat country-routing-stats
    country_stats: list[dict[str, Any]] = []
    if cb_is_open("ripestat_country_micro"):
        source_status["ripestat_country_stats"] = "CIRCUIT_OPEN"
    else:
        try:
            resp = httpx.get(
                RIPESTAT_COUNTRY_STATS_URL,
                params={
                    "resource": cc,
                    "starttime": start_14d.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "endtime": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                headers=headers,
                timeout=timeout_s,
            )
            resp.raise_for_status()
            raw_stats = ((resp.json() or {}).get("data") or {}).get("stats") or []
            country_stats = [s for s in raw_stats if isinstance(s, dict)]
            cb_record_ok("ripestat_country_micro")
            source_status["ripestat_country_stats"] = "OK"
        except Exception as exc:
            cb_record_fail("ripestat_country_micro")
            source_status["ripestat_country_stats"] = f"DEGRADED:{type(exc).__name__}"

    pfx_feats = compute_prefix_velocity_features(
        country_stats, recent_hours=24, baseline_days=14, t_c=now_utc
    )

    # 2. RIPEstat as-path-length & routing-history for up to 5 critical ASNs
    path_inflations: list[float] = []
    path_lengths: list[float] = []
    asn_path_details: dict[str, dict[str, Any]] = {}
    asn_histories: dict[int, list[dict[str, Any]]] = {}

    for asn in asn_list[:5]:
        try:
            r_pl = httpx.get(
                RIPESTAT_AS_PATH_LENGTH_URL,
                params={"resource": str(asn)},
                headers=headers,
                timeout=timeout_s,
            )
            r_pl.raise_for_status()
            parsed = parse_as_path_length_stats(r_pl.json() or {})
            asn_path_details[f"AS{asn}"] = parsed
            if parsed.get("prepend_inflation") is not None:
                path_inflations.append(float(parsed["prepend_inflation"]))
            if parsed.get("avg_stripped_len") is not None:
                path_lengths.append(float(parsed["avg_stripped_len"]))
        except Exception:
            asn_path_details[f"AS{asn}"] = {"status": "DEGRADED"}

        try:
            r_rh = httpx.get(
                RIPESTAT_ROUTING_HISTORY_URL,
                params={
                    "resource": f"AS{asn}",
                    "starttime": start_14d.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "endtime": now_utc.strftime("%Y-%m-%dT%H:%M:%SZ"),
                },
                headers=headers,
                timeout=timeout_s,
            )
            r_rh.raise_for_status()
            data_rh = (r_rh.json() or {}).get("data") or {}
            asn_histories[asn] = _extract_asn_checkpoints(data_rh)
        except Exception:
            continue

    source_status["ripestat_as_path_length"] = (
        "OK" if path_lengths else ("NO_CRITICAL_ASNS" if not asn_list else "DEGRADED")
    )
    as_path_inflation = (
        round(sum(path_inflations) / len(path_inflations), 4)
        if path_inflations
        else 0.0
    )
    crit_drop_count, crit_drops = _count_critical_asn_drops(
        asn_histories, t_c=now_utc, recent_hours=24, baseline_days=14
    )

    # 3. IODA v2 signals/raw/country/{cc}
    ioda_res: dict[str, Any] = {
        "status": "NO_DATA",
        "bgp_visibility_drop_pct": 0.0,
        "max_datasource_drop_pct": 0.0,
        "datasources": {},
        "ioda_ping_loss_mean": None,
        "ioda_ping_latency_mean_ms": None,
    }
    if cb_is_open("ioda_v2_micro"):
        source_status["ioda_v2"] = "CIRCUIT_OPEN"
    else:
        try:
            r_ioda = httpx.get(
                IODA_SIGNALS_RAW_URL.format(cc=cc),
                params={
                    "from": int(start_24h.timestamp()),
                    "until": int(now_utc.timestamp()),
                },
                headers=headers,
                timeout=timeout_s,
            )
            r_ioda.raise_for_status()
            data_outer = (r_ioda.json() or {}).get("data") or []
            items = (
                data_outer[0]
                if data_outer and isinstance(data_outer[0], list)
                else data_outer
            )
            ioda_res = compute_ioda_visibility_drop(items)
            cb_record_ok("ioda_v2_micro")
            source_status["ioda_v2"] = ioda_res["status"]
        except Exception as exc:
            cb_record_fail("ioda_v2_micro")
            source_status["ioda_v2"] = f"DEGRADED:{type(exc).__name__}"

    # 4. RIPE Atlas measurements (ping RTT p95/p99 & loss)
    atlas_res: dict[str, Any] = {
        "status": "NO_DATA",
        "rtt_p95_ms": None,
        "rtt_p99_ms": None,
        "packet_loss_ratio": None,
        "total_sent": 0,
        "total_rcvd": 0,
        "sample_count": 0,
    }
    measurement_id: int | None = None
    if cb_is_open("ripe_atlas_micro"):
        source_status["ripe_atlas"] = "CIRCUIT_OPEN"
    else:
        try:
            r_meas = httpx.get(
                RIPE_ATLAS_MEASUREMENTS_URL,
                params={
                    "type": "ping",
                    "status": 2,
                    "is_public": "true",
                    "af": 4,
                    "tags": "anchoring",
                    "search": cc.lower(),
                    "page_size": 3,
                },
                headers=headers,
                timeout=timeout_s,
            )
            r_meas.raise_for_status()
            meas_rows = (r_meas.json() or {}).get("results") or []
            if not meas_rows:
                # Fallback to any ongoing public anchoring ping measurement
                r_meas2 = httpx.get(
                    RIPE_ATLAS_MEASUREMENTS_URL,
                    params={
                        "type": "ping",
                        "status": 2,
                        "is_public": "true",
                        "af": 4,
                        "page_size": 1,
                    },
                    headers=headers,
                    timeout=timeout_s,
                )
                r_meas2.raise_for_status()
                meas_rows = (r_meas2.json() or {}).get("results") or []
            if meas_rows:
                measurement_id = int(meas_rows[0]["id"])
                r_res = httpx.get(
                    f"{RIPE_ATLAS_MEASUREMENTS_URL}{measurement_id}/results/",
                    params={
                        "start": int(start_30m.timestamp()),
                        "stop": int(now_utc.timestamp()),
                        "format": "json",
                    },
                    headers=headers,
                    timeout=timeout_s,
                )
                r_res.raise_for_status()
                raw_results = r_res.json()
                if isinstance(raw_results, list) and raw_results:
                    # Evenly stride across probes to avoid bias from one dead probe
                    stride = max(1, len(raw_results) // 200)
                    sampled = raw_results[::stride][:200]
                    atlas_res = compute_atlas_rtt_loss_features(sampled)
            cb_record_ok("ripe_atlas_micro")
            source_status["ripe_atlas"] = atlas_res["status"]
        except Exception as exc:
            cb_record_fail("ripe_atlas_micro")
            source_status["ripe_atlas"] = f"DEGRADED:{type(exc).__name__}"

    # Blend continuous visibility drop (IODA BGP primary, fallback RIPEstat country stats)
    ioda_drop = float(ioda_res.get("bgp_visibility_drop_pct") or 0.0)
    pfx_drop = float(pfx_feats.get("prefix_drop_pct") or 0.0)
    bgp_vis_drop = ioda_drop if ioda_res.get("status") == "OK" else pfx_drop

    loss_ratio = atlas_res.get("packet_loss_ratio")
    if loss_ratio is None and ioda_res.get("ioda_ping_loss_mean") is not None:
        loss_ratio = float(ioda_res["ioda_ping_loss_mean"])

    gates = evaluate_microstructure_gates(
        prefix_drop_pct=pfx_drop,
        bgp_visibility_drop_pct=bgp_vis_drop,
        critical_asn_drop_count=crit_drop_count,
        packet_loss_ratio=loss_ratio,
        rtt_p95_ms=atlas_res.get("rtt_p95_ms"),
        ioda_max_drop_pct=float(ioda_res.get("max_datasource_drop_pct") or 0.0),
    )

    return {
        "country_code": cc,
        "observed_at_utc": now_utc.isoformat(),
        "critical_asns_monitored": asn_list[:5],
        # Continuous features for BOCPD / Hawkes (NEVER zeroed by gates)
        "as_path_inflation": as_path_inflation,
        "prefix_withdrawal_velocity": float(pfx_feats.get("prefix_withdrawal_velocity") or 0.0),
        "bgp_visibility_drop_pct": round(bgp_vis_drop, 4),
        "rtt_p95_ms": atlas_res.get("rtt_p95_ms"),
        "rtt_p99_ms": atlas_res.get("rtt_p99_ms"),
        "packet_loss_ratio": loss_ratio,
        "critical_asn_drop_count": crit_drop_count,
        # Separate v3.2 gating booleans
        "material_outage_gate": gates["material_outage_gate"],
        "gates": gates,
        # Detailed diagnostics
        "prefix_features": pfx_feats,
        "as_path_details": asn_path_details,
        "critical_asn_drops": crit_drops,
        "ioda_summary": ioda_res,
        "atlas_measurement_id": measurement_id,
        "atlas_summary": atlas_res,
        "source_status": source_status,
    }
