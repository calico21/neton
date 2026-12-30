"""Polite live public endpoint probe for Neton v7 Orbital World Model.

Checks HTTP status, latency, schema health, and auth requirements for public
EO catalogs, orbital TLE feeds, and live multi-source context APIs.
NEVER prints secret values or writes credentials to disk.
"""

from __future__ import annotations

import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

REPORT_PATH = Path("/home/alexr/Neton_v7/data/v7_orbital/feed_probe_report.json")
ENV_PATH = Path("/home/alexr/Neton/.env")

USER_AGENT = "Neton-v7-Orbital-Probe/1.0 (+research-non-commercial)"


def _load_env_keys_silently(env_path: Path) -> dict[str, bool]:
    """Read key presence from .env WITHOUT printing or storing secret values."""
    present: dict[str, bool] = {}
    if not env_path.exists():
        return present
    for raw_line in env_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        k = key.strip()
        v = val.strip().strip('"').strip("'")
        if v:
            present[k] = True
            os.environ.setdefault(k, v)
    return present


def _probe_get(
    client: httpx.Client,
    name: str,
    url: str,
    *,
    category: str,
    params: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
    expect_hint: str = "",
) -> dict[str, Any]:
    t0 = time.monotonic()
    try:
        resp = client.get(url, params=params, headers=headers)
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        body_preview = resp.text[:300].replace("\n", " ")
        status_label = "OK" if 200 <= resp.status_code < 300 else (
            "AUTH_REQUIRED" if resp.status_code in (401, 403) else
            "RATE_LIMITED" if resp.status_code == 429 else
            "DEGRADED"
        )
        return {
            "feed": name,
            "category": category,
            "url": url,
            "http_status": resp.status_code,
            "status": status_label,
            "latency_ms": ms,
            "content_type": resp.headers.get("content-type", ""),
            "bytes_preview": len(resp.content),
            "expect_hint": expect_hint,
            "sample_keys_or_head": _safe_head(resp, body_preview),
        }
    except Exception as exc:
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        return {
            "feed": name,
            "category": category,
            "url": url,
            "http_status": None,
            "status": "DEGRADED",
            "latency_ms": ms,
            "error": type(exc).__name__,
            "expect_hint": expect_hint,
        }


def _safe_head(resp: httpx.Response, body_preview: str) -> str:
    try:
        if "json" in resp.headers.get("content-type", "").lower():
            obj = resp.json()
            if isinstance(obj, dict):
                return f"json_keys={list(obj.keys())[:8]}"
            if isinstance(obj, list):
                return f"json_list_len={len(obj)}"
    except Exception:
        pass
    return body_preview[:120]


def _probe_cdse_auth(client: httpx.Client, env_present: dict[str, bool]) -> dict[str, Any]:
    cid = os.environ.get("CDSE_CLIENT_ID", "")
    csec = os.environ.get("CDSE_CLIENT_SECRET", "")
    if not (cid and csec):
        return {
            "feed": "cdse_oauth_token",
            "category": "eo_stac",
            "status": "AUTH_REQUIRED",
            "keys_present": {
                "CDSE_CLIENT_ID": bool(env_present.get("CDSE_CLIENT_ID")),
                "CDSE_CLIENT_SECRET": bool(env_present.get("CDSE_CLIENT_SECRET")),
            },
            "note": "Credentials not configured",
        }
    token_url = (
        "https://identity.dataspace.copernicus.eu/auth/realms/CDSE/protocol/openid-connect/token"
    )
    t0 = time.monotonic()
    try:
        resp = client.post(
            token_url,
            data={
                "grant_type": "client_credentials",
                "client_id": cid,
                "client_secret": csec,
            },
        )
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        ok = resp.status_code == 200 and "access_token" in resp.text
        return {
            "feed": "cdse_oauth_token",
            "category": "eo_stac",
            "url": token_url,
            "http_status": resp.status_code,
            "status": "OK" if ok else "AUTH_REQUIRED",
            "latency_ms": ms,
            "token_obtained": ok,
            "note": "OAuth2 client_credentials check (token not logged)",
        }
    except Exception as exc:
        return {
            "feed": "cdse_oauth_token",
            "category": "eo_stac",
            "status": "DEGRADED",
            "error": type(exc).__name__,
        }


def _probe_firms(client: httpx.Client) -> dict[str, Any]:
    key = os.environ.get("FIRMS_MAP_KEY", "")
    if not key:
        return {
            "feed": "nasa_firms_viirs",
            "category": "live_layer",
            "status": "AUTH_REQUIRED",
            "note": "FIRMS_MAP_KEY not set",
        }
    # Small Hormuz bbox, 1 day, strictly redacted URL in report
    url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{key}/VIIRS_SNPP_NRT/55,25,58,28/1"
    t0 = time.monotonic()
    try:
        resp = client.get(url)
        ms = round((time.monotonic() - t0) * 1000.0, 1)
        lines = [ln for ln in resp.text.splitlines() if ln.strip()]
        ok = resp.status_code == 200 and bool(lines) and "latitude" in lines[0].lower()
        return {
            "feed": "nasa_firms_viirs",
            "category": "live_layer",
            "url": "https://firms.modaps.eosdis.nasa.gov/api/area/csv/<REDACTED>/VIIRS_SNPP_NRT/...",
            "http_status": resp.status_code,
            "status": (
                "OK"
                if ok
                else ("AUTH_REQUIRED" if resp.status_code in (401, 403) else "DEGRADED")
            ),
            "latency_ms": ms,
            "csv_rows": max(0, len(lines) - 1) if ok else 0,
        }
    except Exception as exc:
        return {
            "feed": "nasa_firms_viirs",
            "category": "live_layer",
            "status": "DEGRADED",
            "error": type(exc).__name__,
        }


def run_probes() -> dict[str, Any]:
    env_present = _load_env_keys_silently(ENV_PATH)
    results: list[dict[str, Any]] = []
    with httpx.Client(
        timeout=httpx.Timeout(12.0, connect=6.0),
        headers={"User-Agent": USER_AGENT},
        follow_redirects=True,
    ) as client:
        # 1. CelesTrak active EO TLEs
        results.append(
            _probe_get(
                client,
                "celestrak_resource_gp",
                "https://celestrak.org/NORAD/elements/gp.php",
                category="orbital_tle",
                params={"GROUP": "resource", "FORMAT": "tle"},
                expect_hint="Active Earth observation TLEs (S1/S2/S5P/Landsat)",
            )
        )
        results.append(
            _probe_get(
                client,
                "celestrak_weather_gp",
                "https://celestrak.org/NORAD/elements/gp.php",
                category="orbital_tle",
                params={"GROUP": "weather", "FORMAT": "tle"},
                expect_hint="Suomi NPP / NOAA-20 / NOAA-21 VIIRS",
            )
        )
        # 2. Earth Search STAC (Element84)
        results.append(
            _probe_get(
                client,
                "earth_search_stac_collections",
                "https://earth-search.aws.element84.com/v1/collections",
                category="eo_stac",
                expect_hint="sentinel-2-l2a, landsat-c2-l2 public COGs",
            )
        )
        results.append(
            _probe_get(
                client,
                "earth_search_s2_sample",
                "https://earth-search.aws.element84.com/v1/collections/sentinel-2-l2a/items",
                category="eo_stac",
                params={"limit": 1, "bbox": "50.0,26.5,50.3,26.8"},
                expect_hint="Ras Tanura S2 L2A zero-auth check",
            )
        )
        # 3. Microsoft Planetary Computer STAC
        results.append(
            _probe_get(
                client,
                "planetary_computer_stac",
                "https://planetarycomputer.microsoft.com/api/stac/v1/collections/sentinel-1-rtc",
                category="eo_stac",
                expect_hint="Sentinel-1 RTC STAC metadata",
            )
        )
        # 4. CDSE STAC + OAuth
        results.append(
            _probe_get(
                client,
                "cdse_stac_collections",
                "https://catalogue.dataspace.copernicus.eu/stac/collections",
                category="eo_stac",
                expect_hint="CDSE public STAC catalog",
            )
        )
        results.append(_probe_cdse_auth(client, env_present))
        # 5. Open-Meteo cloud cover forecast
        results.append(
            _probe_get(
                client,
                "open_meteo_cloud",
                "https://api.open-meteo.com/v1/forecast",
                category="weather",
                params={
                    "latitude": 26.566,
                    "longitude": 56.25,
                    "hourly": "cloud_cover",
                    "forecast_days": 3,
                },
                expect_hint="Hourly cloud_cover % for overpass planner",
            )
        )
        # 6. Digitraffic AIS (Baltic)
        results.append(
            _probe_get(
                client,
                "digitraffic_ais_locations",
                "https://meri.digitraffic.fi/api/ais/v1/locations",
                category="live_layer",
                expect_hint="Live Baltic AIS vessel positions",
            )
        )
        # 7. adsb.lol live aircraft (Hormuz/Persian Gulf radius)
        results.append(
            _probe_get(
                client,
                "adsb_lol_hormuz",
                "https://api.adsb.lol/v2/lat/26.566/lon/56.25/dist/250",
                category="live_layer",
                expect_hint="Live ADS-B tracks near Hormuz",
            )
        )
        # 8. GDELT DOC 2.0
        results.append(
            _probe_get(
                client,
                "gdelt_doc_v2",
                "https://api.gdeltproject.org/api/v2/doc/doc",
                category="live_layer",
                params={
                    "query": "Hormuz OR Suez",
                    "mode": "artlist",
                    "format": "json",
                    "maxrecords": 5,
                },
                expect_hint="Recent maritime/chokepoint articles",
            )
        )
        # 9. IMF PortWatch ArcGIS FeatureServer
        results.append(
            _probe_get(
                client,
                "portwatch_arcgis",
                "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services/Daily_Chokepoints_Data/FeatureServer/0/query",
                category="live_layer",
                params={
                    "where": "1=1",
                    "outFields": "portid,portname,date,n_total",
                    "resultRecordCount": 3,
                    "f": "json",
                },
                expect_hint="IMF PortWatch daily chokepoint transits",
            )
        )
        # 10. IODA outage signals
        now_s = int(time.time())
        results.append(
            _probe_get(
                client,
                "ioda_internet_outages",
                "https://api.ioda.inetintel.cc.gatech.edu/v2/outages/alerts",
                category="live_layer",
                params={"from": now_s - 86400, "until": now_s, "limit": 5},
                expect_hint="IODA internet outage alerts",
            )
        )
        # 11. RIPEstat routing
        results.append(
            _probe_get(
                client,
                "ripestat_country_asns",
                "https://stat.ripe.net/data/country-resource-list/data.json",
                category="live_layer",
                params={"resource": "TW"},
                expect_hint="RIPEstat routing baseline",
            )
        )
        # 12. NGA ASAM Esri mirror
        results.append(
            _probe_get(
                client,
                "nga_asam_esri_mirror",
                "https://services.arcgis.com/LBbVDC0hKPAnLRpO/arcgis/rest/services/ASAM_events/FeatureServer/0/query",
                category="live_layer",
                params={"where": "1=1", "resultRecordCount": 3, "f": "json"},
                expect_hint="NGA ASAM maritime security incidents mirror",
            )
        )
        # 13. NASA FIRMS (key-gated)
        results.append(_probe_firms(client))
        # Policy-excluded feeds explicitly documented
        for ex_name, reason in [
            ("eia_v2", "Previously blocked / policy excluded"),
            ("gie_agsi_plus", "Previously blocked / policy excluded"),
            ("gfw_sar_v3", "Previously blocked / policy excluded"),
            ("msi_nga_mil", "Previously blocked; use Esri ASAM mirror"),
        ]:
            results.append(
                {
                    "feed": ex_name,
                    "category": "excluded",
                    "status": "EXCLUDED_POLICY",
                    "note": reason,
                }
            )

    report = {
        "probed_at_utc": datetime.now(UTC).isoformat(),
        "env_capabilities": {
            "cdse_configured": bool(
                env_present.get("CDSE_CLIENT_ID") and env_present.get("CDSE_CLIENT_SECRET")
            ),
            "firms_configured": bool(env_present.get("FIRMS_MAP_KEY")),
            "nasa_configured": bool(env_present.get("NASA_API_KEY")),
            "total_env_keys_count": len(env_present),
        },
        "summary": {
            "ok": sum(1 for r in results if r.get("status") == "OK"),
            "auth_required": sum(1 for r in results if r.get("status") == "AUTH_REQUIRED"),
            "degraded": sum(1 for r in results if r.get("status") == "DEGRADED"),
            "excluded": sum(1 for r in results if r.get("status") == "EXCLUDED_POLICY"),
        },
        "feeds": results,
    }
    REPORT_PATH.parent.mkdir(parents=True, exist_ok=True)
    REPORT_PATH.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    return report


def main() -> None:
    report = run_probes()
    print(json.dumps(report["summary"]))
    for f in report["feeds"]:
        print(
            f"  [{f['status']:15s}] {f['feed']:32s} "
            f"http={f.get('http_status')} ms={f.get('latency_ms')}"
        )


if __name__ == "__main__":
    main()
