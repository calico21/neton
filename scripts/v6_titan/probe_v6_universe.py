"""Polite live universe & public-endpoint probe for Neton v6 TITAN (Wave 0).

Checks reachability and historical date coverage (2010-2026) for:
- Yahoo Finance daily OHLCV (macro ETFs, volatility indices, sample supply-chain stocks)
- CFTC COT bulk historical zips (2010 & 2026)
- ALFRED archival CSV endpoint (DGS10, T10Y2Y, BAMLH0A0HYM2, VIXCLS, DCOILBRENTEU)
- SEC EDGAR company_tickers.json, submissions JSON & Form 4 XML (<= 5 req/s)
- Federal Register API

Saves ``data/v6_titan/probe_v6_report.json``. Zero secret printing; zero WAF bypass.
"""

from __future__ import annotations

import json
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

OUT_PATH = Path("data/v6_titan/probe_v6_report.json")
SEC_UA = "NetonGeoIntel/6.0 research@neton-local.invalid"
YAHOO_UA = "Mozilla/5.0 (compatible; NetonGeoIntel/6.0)"

SAMPLE_YAHOO = (
    "SPY",
    "TLT",
    "USO",
    "GLD",
    "BDRY",
    "BOAT",
    "^VIX",
    "^VIX3M",
    "^VVIX",
    "^SKEW",
    "^OVX",
    "^TNX",
    "FRO",
    "NVDA",
    "TSM",
    "LMT",
    "NTR",
    "XOM",
)

ALFRED_SERIES = ("DGS10", "T10Y2Y", "BAMLH0A0HYM2", "VIXCLS", "DCOILBRENTEU")


def probe_yahoo(client: httpx.Client) -> dict[str, Any]:
    """Check Yahoo Finance v8 chart API coverage from 2010-01-01 to 2026-12-29."""
    p1 = int(datetime(2010, 1, 1, tzinfo=UTC).timestamp())
    p2 = int(datetime(2026, 12, 30, tzinfo=UTC).timestamp())
    results: dict[str, Any] = {}
    for sym in SAMPLE_YAHOO:
        url = (
            f"https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
            f"?period1={p1}&period2={p2}&interval=1d"
        )
        try:
            r = client.get(url, headers={"User-Agent": YAHOO_UA})
            if r.status_code == 200:
                res0 = (r.json().get("chart", {}).get("result") or [{}])[0]
                ts = res0.get("timestamp") or []
                first = (
                    datetime.fromtimestamp(int(ts[0]), tz=UTC).strftime("%Y-%m-%d") if ts else None
                )
                last = (
                    datetime.fromtimestamp(int(ts[-1]), tz=UTC).strftime("%Y-%m-%d") if ts else None
                )
                results[sym] = {"status": 200, "bars": len(ts), "first": first, "last": last}
            else:
                results[sym] = {"status": r.status_code}
        except Exception as exc:
            results[sym] = {"status": "ERROR", "error": exc.__class__.__name__}
        time.sleep(0.15)
    return results


def probe_cftc(client: httpx.Client) -> dict[str, Any]:
    """Check CFTC Disaggregated & TFF historical zip reachability via HEAD."""
    urls = {
        "disagg_2010": "https://www.cftc.gov/files/dea/history/fut_disagg_txt_2010.zip",
        "disagg_2026": "https://www.cftc.gov/files/dea/history/fut_disagg_txt_2026.zip",
        "tff_2010": "https://www.cftc.gov/files/dea/history/fut_fin_txt_2010.zip",
        "tff_2026": "https://www.cftc.gov/files/dea/history/fut_fin_txt_2026.zip",
    }
    out: dict[str, Any] = {}
    for key, url in urls.items():
        try:
            r = client.head(url, headers={"User-Agent": YAHOO_UA})
            out[key] = {
                "status": r.status_code,
                "content_length": r.headers.get("content-length"),
            }
        except Exception as exc:
            out[key] = {"status": "ERROR", "error": exc.__class__.__name__}
        time.sleep(0.2)
    return out


def probe_alfred(client: httpx.Client) -> dict[str, Any]:
    """Check ALFRED CSV archival endpoint for key macro series."""
    out: dict[str, Any] = {}
    for sid in ALFRED_SERIES:
        url = (
            f"https://alfred.stlouisfed.org/graph/alfredgraph.csv?id={sid}"
            "&cosd=2010-01-01&coed=2026-12-29"
        )
        try:
            r = client.get(url, headers={"User-Agent": YAHOO_UA})
            if r.status_code == 200:
                lines = [ln for ln in r.text.splitlines() if ln.strip()]
                first_row = lines[1] if len(lines) > 1 else None
                last_row = lines[-1] if len(lines) > 1 else None
                out[sid] = {
                    "status": 200,
                    "rows": max(0, len(lines) - 1),
                    "first": first_row,
                    "last": last_row,
                }
            else:
                out[sid] = {"status": r.status_code}
        except Exception as exc:
            out[sid] = {"status": "ERROR", "error": exc.__class__.__name__}
        time.sleep(0.25)
    return out


def probe_sec_edgar(client: httpx.Client) -> dict[str, Any]:
    """Check SEC EDGAR company_tickers.json and sample CIK submissions JSON."""
    out: dict[str, Any] = {}
    headers = {"User-Agent": SEC_UA, "Accept-Encoding": "gzip, deflate"}
    try:
        r = client.get("https://www.sec.gov/files/company_tickers.json", headers=headers)
        if r.status_code == 200:
            data = r.json()
            out["company_tickers"] = {"status": 200, "count": len(data)}
        else:
            out["company_tickers"] = {"status": r.status_code}
    except Exception as exc:
        out["company_tickers"] = {"status": "ERROR", "error": exc.__class__.__name__}
    time.sleep(0.25)
    try:
        r = client.get("https://data.sec.gov/submissions/CIK0001045810.json", headers=headers)
        if r.status_code == 200:
            sub = r.json()
            recent = sub.get("filings", {}).get("recent", {})
            forms = recent.get("form") or []
            out["sample_cik_nvda"] = {
                "status": 200,
                "recent_filings": len(forms),
                "form4_recent_count": sum(1 for f in forms if f == "4"),
                "form8k_recent_count": sum(1 for f in forms if f == "8-K"),
                "older_files": len(sub.get("filings", {}).get("files") or []),
            }
        else:
            out["sample_cik_nvda"] = {"status": r.status_code}
    except Exception as exc:
        out["sample_cik_nvda"] = {"status": "ERROR", "error": exc.__class__.__name__}
    return out


def probe_fedreg(client: httpx.Client) -> dict[str, Any]:
    """Check Federal Register API availability for BIS/OFAC documents."""
    url = (
        "https://www.federalregister.gov/api/v1/documents.json"
        "?conditions[agencies][]=industry-and-security-bureau&per_page=1"
    )
    try:
        r = client.get(url, headers={"User-Agent": YAHOO_UA})
        if r.status_code == 200:
            return {"status": 200, "count": r.json().get("count")}
        return {"status": r.status_code}
    except Exception as exc:
        return {"status": "ERROR", "error": exc.__class__.__name__}


def main() -> None:
    OUT_PATH.parent.mkdir(parents=True, exist_ok=True)
    with httpx.Client(timeout=20.0, follow_redirects=True) as client:
        report: dict[str, Any] = {
            "probed_at_utc": datetime.now(UTC).isoformat(),
            "yahoo": probe_yahoo(client),
            "cftc": probe_cftc(client),
            "alfred": probe_alfred(client),
            "sec_edgar": probe_sec_edgar(client),
            "federal_register": probe_fedreg(client),
        }
    OUT_PATH.write_text(json.dumps(report, indent=2), encoding="utf-8")
    yahoo_ok = sum(1 for v in report["yahoo"].values() if v.get("status") == 200)
    cftc_ok = sum(1 for v in report["cftc"].values() if v.get("status") == 200)
    alfred_ok = sum(1 for v in report["alfred"].values() if v.get("status") == 200)
    print(
        f"Probe complete -> {OUT_PATH} | yahoo={yahoo_ok}/{len(SAMPLE_YAHOO)} "
        f"cftc={cftc_ok}/4 alfred={alfred_ok}/{len(ALFRED_SERIES)} "
        f"edgar={report['sec_edgar'].get('company_tickers', {}).get('status')} "
        f"fedreg={report['federal_register'].get('status')}"
    )


if __name__ == "__main__":
    main()
