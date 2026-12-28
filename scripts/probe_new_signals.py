#!/usr/bin/env python3
"""Phase 0 live & 2026 historical archive feasibility probe for Neton v3 signals.

Probes all 10 requested $0 public source families politely (timeouts, UA header,
bounded payload checks), records actual HTTP status, latency, sample fields, auth
requirements, and 2026 historical date coverage, and writes `data/signals_probe_v3.json`.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

ROOT = Path(__file__).resolve().parents[1]
OUT_PATH = ROOT / "data" / "signals_probe_v3.json"
UA = "NetonResearch/1.0 (+read-only open-source monitoring; contact: research@localhost)"
TIMEOUT = 10.0


def _http_probe(
    name: str,
    url: str,
    *,
    method: str = "GET",
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
    timeout: float = TIMEOUT,
    max_preview: int = 350,
) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        with httpx.Client(timeout=timeout, follow_redirects=True, headers={"User-Agent": UA}) as c:
            if method == "POST":
                r = c.post(url, params=params, json=json_body)
            else:
                r = c.get(url, params=params)
        lat_ms = int((time.monotonic() - t0) * 1000)
        ct = r.headers.get("content-type", "")
        text = r.text[:max_preview].replace("\n", " ").strip()
        summary: dict[str, Any] = {
            "name": name,
            "url": url,
            "http_status": r.status_code,
            "latency_ms": lat_ms,
            "content_type": ct,
            "content_len": len(r.content),
            "ok": 200 <= r.status_code < 300,
            "preview": text,
        }
        if "json" in ct.lower() and r.status_code == 200:
            try:
                j = r.json()
                if isinstance(j, dict):
                    summary["json_keys"] = sorted(j.keys())[:20]
                    for k in ("features", "data", "events", "pages", "results"):
                        if isinstance(j.get(k), list):
                            summary[f"{k}_len"] = len(j[k])
                elif isinstance(j, list):
                    summary["json_list_len"] = len(j)
                    if j and isinstance(j[0], dict):
                        summary["first_item_keys"] = sorted(j[0].keys())[:20]
            except Exception:
                pass
        return summary
    except Exception as exc:
        lat_ms = int((time.monotonic() - t0) * 1000)
        return {
            "name": name,
            "url": url,
            "http_status": None,
            "latency_ms": lat_ms,
            "ok": False,
            "error": f"{type(exc).__name__}: {str(exc)[:180]}",
        }


def main() -> int:
    results: dict[str, Any] = {
        "probed_at_utc": datetime.now(UTC).isoformat(),
        "hist_test_dates": ["2026-01-03", "2026-02-28", "2026-07-15"],
        "sources": {},
    }

    # 1. Polymarket public APIs + Polygon public RPC
    pm_gamma = _http_probe(
        "polymarket_gamma_search",
        "https://gamma-api.polymarket.com/public-search",
        params={"q": "Iran strike"},
    )
    pm_trades = _http_probe(
        "polymarket_data_trades",
        "https://data-api.polymarket.com/trades",
        params={"limit": 5},
    )
    pm_v2_hist = _http_probe(
        "polymarket_data_v2_markets",
        "https://data-api.polymarket.com/v2/markets",
        params={"limit": 3},
    )
    pm_clob_markets = _http_probe(
        "polymarket_clob_book",
        "https://clob.polymarket.com/markets",
        params={"limit": 2},
    )
    polygon_rpc = _http_probe(
        "polygon_public_rpc",
        "https://polygon-rpc.com",
        method="POST",
        json_body={"jsonrpc": "2.0", "method": "eth_blockNumber", "params": [], "id": 1},
    )
    results["sources"]["polymarket"] = {
        "gamma_search": pm_gamma,
        "data_trades": pm_trades,
        "data_v2_markets": pm_v2_hist,
        "clob_markets": pm_clob_markets,
        "polygon_rpc": polygon_rpc,
        "status": "LIVE" if pm_gamma["ok"] else "DEGRADED",
        "historical_2026": "CHECK_PER_MARKET_CLOSED_FLAG",
    }

    # 2. METAR / TAF / SIGMET (NOAA AWC live + IEM 2026 historical archives)
    awc_metar = _http_probe(
        "noaa_awc_metar_live",
        "https://aviationweather.gov/api/data/metar",
        params={"ids": "OIII,MUHA,OSDI,SVMI", "format": "json"},
    )
    awc_sigmet = _http_probe(
        "noaa_awc_sigmet_live",
        "https://aviationweather.gov/api/data/isigmet",
        params={"format": "json"},
    )
    iem_asos_hist = _http_probe(
        "iem_asos_hist_2026_02_28",
        "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py",
        params={
            "station": "OIII",
            "data": "all",
            "year1": "2026",
            "month1": "2",
            "day1": "27",
            "year2": "2026",
            "month2": "3",
            "day2": "1",
            "tz": "Etc/UTC",
            "format": "onlycomma",
            "report_type": "3",
        },
    )
    iem_sigmet_hist = _http_probe(
        "iem_sigmet_hist_2026_02_28",
        "https://mesonet.agron.iastate.edu/cgi-bin/request/gis/sigmets.py",
        params={
            "sts": "2026-02-27T00:00Z",
            "ets": "2026-03-01T00:00Z",
            "format": "geojson",
        },
    )
    iem_asos_caracas = _http_probe(
        "iem_asos_hist_2026_01_03_svmi",
        "https://mesonet.agron.iastate.edu/cgi-bin/request/asos.py",
        params={
            "station": "SVMI",
            "data": "tmpf,vsby,sknt,gust,wxcodes,skyc1,skyl1",
            "year1": "2026",
            "month1": "1",
            "day1": "2",
            "year2": "2026",
            "month2": "1",
            "day2": "4",
            "tz": "Etc/UTC",
            "format": "onlycomma",
            "report_type": "3",
        },
    )
    results["sources"]["metar_taf_sigmet"] = {
        "awc_metar_live": awc_metar,
        "awc_sigmet_live": awc_sigmet,
        "iem_asos_hist_oiii": iem_asos_hist,
        "iem_asos_hist_svmi": iem_asos_caracas,
        "iem_sigmet_hist": iem_sigmet_hist,
        "status": "LIVE" if (awc_metar["ok"] or iem_asos_hist["ok"]) else "DEGRADED",
        "historical_2026": "AVAILABLE" if iem_asos_hist["ok"] else "MISSING_HISTORICAL",
    }

    # 3. USGS FDSN + EMSC seismic 2026 historical
    usgs_hist = _http_probe(
        "usgs_fdsn_hist_2026_02_28",
        "https://earthquake.usgs.gov/fdsnws/event/1/query",
        params={
            "format": "geojson",
            "starttime": "2026-02-20T00:00:00",
            "endtime": "2026-03-02T00:00:00",
            "minlatitude": 24.5,
            "maxlatitude": 39.8,
            "minlongitude": 44.0,
            "maxlongitude": 63.5,
            "minmagnitude": 1.5,
        },
    )
    emsc_hist = _http_probe(
        "emsc_fdsn_hist_2026_02_28",
        "https://www.seismicportal.eu/fdsnws/event/1/query",
        params={
            "format": "json",
            "start": "2026-02-20T00:00:00",
            "end": "2026-03-02T00:00:00",
            "minlat": 24.5,
            "maxlat": 39.8,
            "minlon": 44.0,
            "maxlon": 63.5,
            "limit": 20,
        },
    )
    results["sources"]["seismic"] = {
        "usgs_fdsn_2026": usgs_hist,
        "emsc_fdsn_2026": emsc_hist,
        "status": "LIVE" if (usgs_hist["ok"] or emsc_hist["ok"]) else "DEGRADED",
        "historical_2026": (
            "AVAILABLE" if (usgs_hist["ok"] or emsc_hist["ok"]) else "MISSING_HISTORICAL"
        ),
    }

    # 4. RIPEstat BGP microstructure & RIPE Atlas
    ripestat_bgplay = _http_probe(
        "ripestat_routing_status_ir_asn",
        "https://stat.ripe.net/data/routing-status/data.json",
        params={"resource": "AS12880", "timestamp": "2026-02-28T06:00:00Z"},
    )
    ripestat_updates = _http_probe(
        "ripestat_bgp_updates_hist",
        "https://stat.ripe.net/data/bgp-updates/data.json",
        params={
            "resource": "AS12880",
            "starttime": "2026-02-28T00:00:00Z",
            "endtime": "2026-02-28T12:00:00Z",
        },
    )
    ripestat_country = _http_probe(
        "ripestat_country_routing_stats",
        "https://stat.ripe.net/data/country-routing-stats/data.json",
        params={
            "resource": "IR",
            "starttime": "2026-02-20T00:00:00Z",
            "endtime": "2026-03-01T00:00:00Z",
        },
    )
    ripe_atlas_probes = _http_probe(
        "ripe_atlas_probes_ir",
        "https://atlas.ripe.net/api/v2/probes/",
        params={"country_code": "IR", "status": 1, "page_size": 5},
    )
    results["sources"]["ripe_bgp_atlas"] = {
        "ripestat_routing_status": ripestat_bgplay,
        "ripestat_bgp_updates_hist": ripestat_updates,
        "ripestat_country_routing_stats": ripestat_country,
        "ripe_atlas_probes": ripe_atlas_probes,
        "status": "LIVE" if ripestat_country["ok"] else "DEGRADED",
        "historical_2026": (
            "AVAILABLE"
            if (ripestat_country["ok"] or ripestat_updates["ok"])
            else "MISSING_HISTORICAL"
        ),
    }

    # 5. Wikimedia Action API (historical 2026 revisions)
    wiki_en = _http_probe(
        "wikimedia_en_revisions_2026",
        "https://en.wikipedia.org/w/api.php",
        params={
            "action": "query",
            "prop": "revisions",
            "titles": "Strait of Hormuz",
            "rvlimit": 10,
            "rvstart": "2026-02-28T12:00:00Z",
            "rvend": "2026-02-20T00:00:00Z",
            "rvprop": "timestamp|size|user",
            "format": "json",
            "formatversion": 2,
        },
    )
    wiki_fa = _http_probe(
        "wikimedia_fa_revisions_2026",
        "https://fa.wikipedia.org/w/api.php",
        params={
            "action": "query",
            "prop": "revisions",
            "titles": "تنگه هرمز",
            "rvlimit": 10,
            "rvstart": "2026-02-28T12:00:00Z",
            "rvend": "2026-02-20T00:00:00Z",
            "rvprop": "timestamp|size|user",
            "format": "json",
            "formatversion": 2,
        },
    )
    results["sources"]["wikimedia_revisions"] = {
        "en_wiki": wiki_en,
        "fa_wiki": wiki_fa,
        "status": "LIVE" if wiki_en["ok"] else "DEGRADED",
        "historical_2026": "AVAILABLE" if wiki_en["ok"] else "MISSING_HISTORICAL",
    }

    # 6. crt.sh Certificate Transparency
    crtsh = _http_probe(
        "crt_sh_test",
        "https://crt.sh/",
        params={"q": "nioc.ir", "output": "json"},
        timeout=12.0,
    )
    results["sources"]["crt_sh"] = {
        "probe": crtsh,
        "status": "LIVE" if crtsh["ok"] else "DEGRADED",
        "historical_2026": "AVAILABLE_PASSIVE_NOT_BEFORE" if crtsh["ok"] else "DEGRADED",
    }

    # 7. CelesTrak live + Space-Track env
    celestrak = _http_probe(
        "celestrak_gp_sar",
        "https://celestrak.org/NORAD/elements/gp.php",
        params={"GROUP": "resource", "FORMAT": "json"},
    )
    has_spacetrack = bool(
        os.environ.get("SPACE_TRACK_USER", "").strip()
        and os.environ.get("SPACE_TRACK_PASS", "").strip()
    )
    results["sources"]["orbital"] = {
        "celestrak_live": celestrak,
        "space_track_env": has_spacetrack,
        "status": "LIVE" if celestrak["ok"] else "DEGRADED",
        "historical_2026": "AVAILABLE_AUTH" if has_spacetrack else "AUTH_MISSING",
    }

    # 8. UKMTO / MARAD maritime security advisories
    ukmto = _http_probe("ukmto_advisories", "https://www.ukmto.org/indian-ocean/recent-incidents")
    marad_rss = _http_probe(
        "marad_advisories",
        "https://www.maritime.dot.gov/msci-advisories",
    )
    results["sources"]["maritime_advisories"] = {
        "ukmto": ukmto,
        "marad": marad_rss,
        "status": "LIVE" if (ukmto["ok"] or marad_rss["ok"]) else "DEGRADED",
        "historical_2026": "LIVE_ONLY_OR_LIMITED",
    }

    # 9. Travel / embassy advisories RSS
    us_travel = _http_probe(
        "us_state_travel_rss",
        "https://travel.state.gov/_res/rss/TAsTWs.xml",
    )
    uk_fcdo = _http_probe(
        "uk_fcdo_iran_json",
        "https://www.gov.uk/api/content/foreign-travel-advice/iran",
    )
    ca_travel = _http_probe(
        "canada_travel_rss",
        "https://travel.gc.ca/rss/travel-advice-advisories.xml",
    )
    es_exteriores = _http_probe(
        "spain_exteriores_travel",
        "https://www.exteriores.gob.es/es/ServiciosAlCiudadano/Paginas/Recomendaciones-de-viaje.aspx",
    )
    results["sources"]["institutional_travel"] = {
        "us_state_rss": us_travel,
        "uk_fcdo_api": uk_fcdo,
        "canada_rss": ca_travel,
        "spain_exteriores": es_exteriores,
        "status": "LIVE" if (us_travel["ok"] or uk_fcdo["ok"] or ca_travel["ok"]) else "DEGRADED",
        "historical_2026": "UK_FCDO_CHANGES_OR_LIVE_ONLY",
    }

    # 10. Env-gated keys check (FIRMS, ENTSO-E, GIE AGSI+, EIA, CDSE)
    env_checks = {
        "FIRMS_MAP_KEY": bool(os.environ.get("FIRMS_MAP_KEY", "").strip()),
        "ENTSOE_TOKEN": bool(
            os.environ.get("ENTSOE_TOKEN", "").strip()
            or os.environ.get("ENTSOE_API_KEY", "").strip()
        ),
        "GIE_API_KEY": bool(os.environ.get("GIE_API_KEY", "").strip()),
        "EIA_API_KEY": bool(os.environ.get("EIA_API_KEY", "").strip()),
        "CDSE_OAUTH": bool(
            os.environ.get("CDSE_CLIENT_ID", "").strip()
            and os.environ.get("CDSE_CLIENT_SECRET", "").strip()
        ),
        "SPACE_TRACK": has_spacetrack,
        "CLOUDFLARE_API_TOKEN": bool(os.environ.get("CLOUDFLARE_API_TOKEN", "").strip()),
    }
    results["sources"]["env_gated"] = {
        k: {"configured": v, "status": "LIVE" if v else "AUTH_MISSING"}
        for k, v in env_checks.items()
    }

    # Bonus quick check: NOAA NDBC / Open-Meteo marine historical wave/wind for weather viability
    om_marine = _http_probe(
        "open_meteo_marine_2026",
        "https://marine-api.open-meteo.com/v1/marine",
        params={
            "latitude": 26.5,
            "longitude": 56.2,
            "hourly": "wave_height",
            "start_date": "2026-02-27",
            "end_date": "2026-02-28",
        },
    )
    results["sources"]["marine_weather_bonus"] = {
        "open_meteo_marine_2026": om_marine,
        "status": "LIVE" if om_marine["ok"] else "DEGRADED",
        "historical_2026": "AVAILABLE" if om_marine["ok"] else "MISSING_HISTORICAL",
    }

    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")

    # Compact console table
    print("=== NETON V3 PHASE 0 PROBE SUMMARY ===")
    for group, val in results["sources"].items():
        if group == "env_gated":
            for ek, ev in val.items():
                print(f"  [ENV] {ek:<24} -> {ev['status']}")
            continue
        sub_summary = []
        for sk, sv in val.items():
            if isinstance(sv, dict) and "http_status" in sv:
                tag = f"{sv['http_status']}" + (
                    f"({sv['latency_ms']}ms)" if sv.get("ok") else "(ERR)"
                )
                sub_summary.append(f"{sk}={tag}")
        hist_lbl = str(val.get("historical_2026", "?"))
        print(
            f"  [{val.get('status', '?'):<8}] {group:<24} hist2026={hist_lbl:<22} "
            + ", ".join(sub_summary)
        )
    print(f"Saved: {OUT_PATH}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
