"""Wave 0 polite live endpoint probes for Neton v5 ULTRA OMNISCIENCE."""

from __future__ import annotations

import csv
import io
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import numpy as np
from scipy.stats import ks_2samp

ROOT = Path(__file__).resolve().parents[2]
OUT_PATH = ROOT / "data/v5_ultra/probe_report.json"
HEADERS = {"User-Agent": "NetonGeoIntel/5.0 (research; contact=local)"}

ETF_UNIVERSE: tuple[str, ...] = (
    "USO", "BNO", "UNG", "UGA", "XLE", "XOP", "OIH", "ITA", "JETS",
    "BDRY", "BOAT", "SMH", "SOXX", "GLD", "SLV", "TLT", "IEF", "UUP",
    "SPY", "QQQ", "^VIX", "^OVX", "^TNX",
)


def _load_dotenv_key(key: str) -> str:
    val = os.environ.get(key, "").strip()
    if val:
        return val
    env_file = ROOT / ".env"
    if env_file.exists():
        for raw in env_file.read_text(encoding="utf-8", errors="ignore").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            if k.strip() == key:
                return v.strip().strip('"').strip("'")
    return ""


def probe_portwatch_verified() -> dict[str, Any]:
    """Probe the verified IMF PortWatch ArcGIS FeatureServer layer schemas & counts."""
    base = "https://services9.arcgis.com/weJ1QsnbMYJlCHdG/arcgis/rest/services"
    layers = (
        "Daily_Chokepoints_Data",
        "Daily_Ports_Data",
        "PortWatch_chokepoints_database",
        "portwatch_disruptions_database",
    )
    out: dict[str, Any] = {"status": "OK", "base_url": base, "layers": {}}
    for svc in layers:
        u = f"{base}/{svc}/FeatureServer/0"
        try:
            rm = httpx.get(u, params={"f": "json"}, headers=HEADERS, timeout=15.0)
            rc = httpx.get(
                f"{u}/query",
                params={"where": "1=1", "returnCountOnly": "true", "f": "json"},
                headers=HEADERS,
                timeout=15.0,
            )
            m_js = rm.json() if rm.status_code == 200 else {}
            c_js = rc.json() if rc.status_code == 200 else {}
            out["layers"][svc] = {
                "url": f"{u}/query",
                "http": rm.status_code,
                "max_record_count": m_js.get("maxRecordCount"),
                "count": c_js.get("count"),
                "fields": [f["name"] for f in (m_js.get("fields") or [])],
                "quota_note": c_js.get("error", {}).get("message") if "error" in c_js else None,
            }
        except Exception as exc:
            out["layers"][svc] = {"error": f"{type(exc).__name__}: {exc}"}
        time.sleep(0.5)
    return out


def probe_cftc_cot() -> dict[str, Any]:
    """Probe CFTC Disaggregated Commodities & Financial Futures zip archives (2019-2026)."""
    res: dict[str, Any] = {"status": "UNAVAILABLE", "archives": {}}
    ok_cnt = 0
    for yr in range(2019, 2027):
        for kind, slug in (("disagg", "fut_disagg_txt"), ("tff", "fut_fin_txt")):
            url = f"https://www.cftc.gov/files/dea/history/{slug}_{yr}.zip"
            try:
                r = httpx.head(url, headers=HEADERS, timeout=12.0, follow_redirects=True)
                res["archives"][f"{kind}_{yr}"] = {
                    "url": url,
                    "http": r.status_code,
                    "content_length": r.headers.get("content-length"),
                }
                if r.status_code == 200:
                    ok_cnt += 1
            except Exception as exc:
                res["archives"][f"{kind}_{yr}"] = {"error": f"{type(exc).__name__}: {exc}"}
    res["ok_count"] = ok_cnt
    res["status"] = "OK" if ok_cnt >= 14 else ("PARTIAL" if ok_cnt > 0 else "UNAVAILABLE")
    return res


def probe_yahoo_23() -> dict[str, Any]:
    """Verify full 2019-2026 adjusted OHLCV coverage across the 20-ETF + 3 index universe."""
    p1 = int(datetime(2019, 1, 1, tzinfo=UTC).timestamp())
    p2 = int(datetime(2026, 12, 30, tzinfo=UTC).timestamp())
    out: dict[str, Any] = {"status": "UNAVAILABLE", "symbols": {}}
    ok = 0
    for sym in ETF_UNIVERSE:
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
            f"?period1={p1}&period2={p2}&interval=1d&events=div,splits"
        )
        try:
            r = httpx.get(url, headers=HEADERS, timeout=15.0)
            if r.status_code == 200:
                res0 = (r.json().get("chart", {}).get("result") or [None])[0]
                if res0:
                    ts = [t for t in (res0.get("timestamp") or []) if t is not None]
                    d0 = (
                        datetime.fromtimestamp(ts[0], tz=UTC).strftime("%Y-%m-%d")
                        if ts
                        else None
                    )
                    d1 = (
                        datetime.fromtimestamp(ts[-1], tz=UTC).strftime("%Y-%m-%d")
                        if ts
                        else None
                    )
                    out["symbols"][sym] = {
                        "http": 200,
                        "n_bars": len(ts),
                        "first_date": d0,
                        "last_date": d1,
                        "late_inception": bool(d0 and d0 > "2019-02-01"),
                    }
                    ok += 1
                    continue
            out["symbols"][sym] = {"http": r.status_code}
        except Exception as exc:
            out["symbols"][sym] = {"error": f"{type(exc).__name__}: {exc}"}
        time.sleep(0.08)
    out["n_ok"] = ok
    out["status"] = "OK" if ok == len(ETF_UNIVERSE) else ("PARTIAL" if ok >= 18 else "UNAVAILABLE")
    return out


def probe_macro_and_security() -> dict[str, Any]:
    """Probe ALFRED, EIA, GIE AGSI+, GFW v3, NGA MSI, and Esri ASAM_events_V1."""
    out: dict[str, Any] = {}
    for sid in ("BAMLH0A0HYM2", "T10Y2Y", "DGS2"):
        url = (
            f"https://alfred.stlouisfed.org/graph/alfredgraph.csv"
            f"?id={sid}&vintage_date=2026-12-28"
        )
        try:
            r = httpx.get(url, headers=HEADERS, timeout=15.0)
            ls = r.text.splitlines() if r.status_code == 200 else []
            out[f"alfred_{sid}"] = {
                "status": "OK" if r.status_code == 200 and len(ls) > 100 else "UNAVAILABLE",
                "http": r.status_code,
                "n_lines": len(ls),
                "tail": ls[-1] if ls else "",
            }
        except Exception as exc:
            out[f"alfred_{sid}"] = {"status": "UNAVAILABLE", "error": str(exc)}

    checks = {
        "eia_v2": "https://api.eia.gov/v2/petroleum/sum/sndw/data/?length=1",
        "gie_agsi": "https://agsi.gie.eu/api?country=EU&size=2",
        "gfw_v3": "https://gateway.api.globalfishingwatch.org/v3/datasets",
        "nga_msi_api": "https://msi.nga.mil/api/publications/asam?output=json&minOccurDate=2024-01-01",
        "esri_asam_v1": (
            "https://services9.arcgis.com/RHVPKKiFTONKtxq3/arcgis/rest/services/"
            "ASAM_events_V1/FeatureServer/0/query?where=1%3D1&returnCountOnly=true&f=json"
        ),
    }
    for name, url in checks.items():
        try:
            r = httpx.get(url, headers=HEADERS, timeout=12.0, follow_redirects=True)
            if (
                (name == "gie_agsi" and "access denied" in r.text.lower())
                or r.status_code in (401, 403)
            ):
                status = "AUTH_REQUIRED"
            elif r.status_code == 200:
                status = "OK"
            else:
                status = "UNAVAILABLE"
            out[name] = {
                "status": status,
                "http": r.status_code,
                "body_len": len(r.content),
            }
            if name == "esri_asam_v1" and r.status_code == 200:
                out[name]["count"] = r.json().get("count")
        except Exception as exc:
            out[name] = {"status": "UNAVAILABLE", "error": str(exc)}
    return out


def probe_firms_sp_vs_nrt() -> dict[str, Any]:
    """Compare NASA FIRMS VIIRS_NOAA20_SP vs NRT on Hormuz box (key never printed)."""
    key = _load_dotenv_key("FIRMS_MAP_KEY")
    if not key:
        return {"status": "NO_KEY"}
    bbox = "52,24,59,28"
    vals: dict[str, list[float]] = {}
    statuses: dict[str, int] = {}
    for tag, src, dt in (
        ("SP_2025_10", "VIIRS_NOAA20_SP", "2025-10-01"),
        ("NRT_2026_12", "VIIRS_NOAA20_NRT", "2026-12-24"),
    ):
        url = f"https://firms.modaps.eosdis.nasa.gov/api/area/csv/{key}/{src}/{bbox}/5/{dt}"
        try:
            r = httpx.get(url, headers=HEADERS, timeout=20.0)
            statuses[tag] = r.status_code
            frps: list[float] = []
            if r.status_code == 200 and not r.text.strip().startswith("Invalid"):
                for row in csv.DictReader(io.StringIO(r.text)):
                    try:
                        frps.append(float(row["frp"]))
                    except (KeyError, TypeError, ValueError):
                        continue
            vals[tag] = frps
        except Exception:
            statuses[tag] = -1
            vals[tag] = []
    sp_v = vals.get("SP_2025_10") or []
    nrt_v = vals.get("NRT_2026_12") or []
    ks_stat: float | None = None
    ks_p: float | None = None
    if len(sp_v) >= 10 and len(nrt_v) >= 10:
        ks = ks_2samp(np.asarray(sp_v), np.asarray(nrt_v))
        ks_stat = round(float(ks.statistic), 4)
        ks_p = float(ks.pvalue)
    return {
        "status": "OK" if sp_v and nrt_v else "PARTIAL",
        "http_statuses": statuses,
        "sp_n": len(sp_v),
        "nrt_n": len(nrt_v),
        "sp_mean_frp": round(float(np.mean(sp_v)), 3) if sp_v else None,
        "nrt_mean_frp": round(float(np.mean(nrt_v)), 3) if nrt_v else None,
        "sp_p95_frp": round(float(np.percentile(sp_v, 95)), 3) if sp_v else None,
        "nrt_p95_frp": round(float(np.percentile(nrt_v, 95)), 3) if nrt_v else None,
        "ks_stat": ks_stat,
        "ks_p_value": ks_p,
        "drift_significant": bool(ks_p is not None and ks_p < 0.01),
    }


def main() -> int:
    report: dict[str, Any] = {
        "probed_at_utc": datetime.now(UTC).isoformat(),
        "portwatch": probe_portwatch_verified(),
        "cftc_cot": probe_cftc_cot(),
        "yahoo_23": probe_yahoo_23(),
        "macro_and_security": probe_macro_and_security(),
        "firms_sp_vs_nrt": probe_firms_sp_vs_nrt(),
    }
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    OUT_PATH.write_text(json.dumps(report, indent=2, default=str), encoding="utf-8")
    print(f"Saved {OUT_PATH}")
    print(
        json.dumps(
            {
                "portwatch_status": report["portwatch"]["status"],
                "cftc_cot_ok": report["cftc_cot"]["ok_count"],
                "yahoo_ok": report["yahoo_23"]["n_ok"],
                "firms_ks": report["firms_sp_vs_nrt"]["ks_stat"],
                "esri_asam_count": report["macro_and_security"]["esri_asam_v1"].get("count"),
            },
            indent=2,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
