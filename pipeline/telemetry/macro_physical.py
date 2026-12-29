"""Macro-physical, energy storage, SEC EDGAR & sanctions/export-control telemetry.

Strict secret hygiene & bitemporality:
- ALFRED vintage CSV uses the verified zero-key public endpoint and strictly
  filters ``observation_date <= vintage_date``.
- Optional ``FRED_API_KEY``, ``GIE_API_KEY``, and ``EIA_API_KEY`` are loaded via
  ``load_dotenv_if_present()`` and NEVER logged, printed, or stored in URIs.
- SEC EDGAR ingestion enforces compliant ``User-Agent`` and ``<= 8 req/s``.
- Federal Register export-control / sanctions notices are persisted into
  ``BronzeV4Store`` with exact ``valid_from`` (publication date) and ``ingested_at``.
"""

from __future__ import annotations

import csv
import io
import json
import os
import time
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from pipeline.bronze import BronzeV4Store, sanitize_uri
from pipeline.contracts_v4 import BackfillMode, BronzeArtifactRef
from pipeline.signals.connectors._common import load_dotenv_if_present

ALFRED_GRAPH_CSV_URL = "https://alfred.stlouisfed.org/graph/alfredgraph.csv"
FRED_OBS_API_URL = "https://api.stlouisfed.org/fred/series/observations"
GIE_AGSI_URL = "https://agsi.gie.eu/api"
EIA_API_V2_BASE = "https://api.eia.gov/v2"
SEC_TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SEC_SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
FEDERAL_REGISTER_URL = "https://www.federalregister.gov/api/v1/documents.json"

SEC_USER_AGENT = "NetonResearch/4.0 (research@neton-local.org; read-only intelligence)"
DEFAULT_ALFRED_CACHE_DIR = Path("data/corpus_2020_2026/cache/alfred")
DEFAULT_SEC_TICKERS: tuple[str, ...] = (
    "NVDA",
    "AMD",
    "AVGO",
    "MU",
    "INTC",
    "ASML",
    "TSM",
    "XOM",
    "CVX",
    "SHEL",
)
TARGET_8K_ITEMS = frozenset({"1.01", "2.02", "7.01", "8.01"})


def _normalize_date_str(d: str | date | datetime) -> str:
    if isinstance(d, datetime):
        return d.date().isoformat()
    if isinstance(d, date):
        return d.isoformat()
    s = str(d).strip()[:10]
    date.fromisoformat(s)  # validate YYYY-MM-DD
    return s


def _parse_alfred_csv(
    csv_text: str,
    *,
    series_id: str,
    vintage_str: str,
    ingested_at_iso: str,
) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    reader = csv.reader(io.StringIO(csv_text))
    header = next(reader, None)
    if not header or len(header) < 2:
        return rows
    for line in reader:
        if len(line) < 2:
            continue
        obs_date = line[0].strip()
        raw_val = line[1].strip()
        if not obs_date or not raw_val or raw_val == ".":
            continue
        # Strict vintage filter: NEVER return observations after vintage_date
        if obs_date > vintage_str:
            continue
        try:
            val = float(raw_val)
        except ValueError:
            continue
        rows.append(
            {
                "series_id": series_id,
                "observation_date": obs_date,
                "value": val,
                "vintage_date": vintage_str,
                "ingested_at": ingested_at_iso,
            }
        )
    return rows


def fetch_alfred_vintage(
    series_id: str,
    vintage_date: str | date | datetime,
    *,
    cache_dir: Path = DEFAULT_ALFRED_CACHE_DIR,
    timeout_s: float = 25.0,
) -> list[dict[str, Any]]:
    """Fetch point-in-time ALFRED vintage observations (strictly ``<= vintage_date``).

    Uses the verified zero-key ``alfredgraph.csv`` endpoint and respects optional
    ``FRED_API_KEY`` as a secondary fallback if configured.
    """
    load_dotenv_if_present()
    sid = series_id.strip().upper()
    v_str = _normalize_date_str(vintage_date)
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache_path = cache_dir / f"{sid}_{v_str}.csv"
    now_iso = datetime.now(UTC).isoformat()

    if cache_path.exists():
        return _parse_alfred_csv(
            cache_path.read_text(encoding="utf-8"),
            series_id=sid,
            vintage_str=v_str,
            ingested_at_iso=now_iso,
        )

    csv_text: str | None = None
    try:
        resp = httpx.get(
            ALFRED_GRAPH_CSV_URL,
            params={"id": sid, "vintage_date": v_str},
            headers={"User-Agent": SEC_USER_AGENT},
            timeout=timeout_s,
            follow_redirects=True,
        )
        resp.raise_for_status()
        text = resp.text
        if "," in text.splitlines()[0] if text.splitlines() else False:
            csv_text = text
    except Exception:
        csv_text = None

    if csv_text is not None:
        cache_path.write_text(csv_text, encoding="utf-8")
        return _parse_alfred_csv(
            csv_text,
            series_id=sid,
            vintage_str=v_str,
            ingested_at_iso=now_iso,
        )

    # Optional FRED_API_KEY fallback (never logs or stores the key)
    fred_key = os.environ.get("FRED_API_KEY", "").strip()
    if fred_key:
        try:
            r_fred = httpx.get(
                FRED_OBS_API_URL,
                params={
                    "series_id": sid,
                    "api_key": fred_key,
                    "file_type": "json",
                    "realtime_start": v_str,
                    "realtime_end": v_str,
                    "observation_end": v_str,
                },
                headers={"User-Agent": SEC_USER_AGENT},
                timeout=timeout_s,
            )
            r_fred.raise_for_status()
            obs = (r_fred.json() or {}).get("observations") or []
            out: list[dict[str, Any]] = []
            for o in obs:
                od = str(o.get("date") or "").strip()
                rv = str(o.get("value") or "").strip()
                if not od or od > v_str or not rv or rv == ".":
                    continue
                try:
                    val = float(rv)
                except ValueError:
                    continue
                out.append(
                    {
                        "series_id": sid,
                        "observation_date": od,
                        "value": val,
                        "vintage_date": v_str,
                        "ingested_at": now_iso,
                    }
                )
            return out
        except Exception:
            return []

    return []


def fetch_gie_agsi_storage(*, timeout_s: float = 12.0) -> dict[str, Any]:
    """Fetch EU gas storage fill levels from GIE AGSI+ (graceful when key absent)."""
    load_dotenv_if_present()
    key = os.environ.get("GIE_API_KEY", "").strip()
    if not key:
        return {
            "status": "AUTH_MISSING",
            "provider": "gie_agsi",
            "data": [],
            "reason": "GIE_API_KEY not configured",
        }
    try:
        resp = httpx.get(
            GIE_AGSI_URL,
            params={"type": "eu", "size": 14},
            headers={"x-key": key, "User-Agent": SEC_USER_AGENT},
            timeout=timeout_s,
        )
        if resp.status_code in (401, 403):
            return {
                "status": "AUTH_INVALID",
                "provider": "gie_agsi",
                "data": [],
                "reason": f"HTTP {resp.status_code}",
            }
        resp.raise_for_status()
        body = resp.json() or {}
        items = list(body.get("data") or [])
        latest = items[0] if items else None
        return {
            "status": "OK",
            "provider": "gie_agsi",
            "fetched_at_utc": datetime.now(UTC).isoformat(),
            "latest_full_pct": (
                float(latest["full"])
                if latest and latest.get("full") not in (None, "")
                else None
            ),
            "observations": len(items),
            "data": items,
        }
    except Exception as exc:
        return {
            "status": "DEGRADED",
            "provider": "gie_agsi",
            "data": [],
            "reason": type(exc).__name__,
        }


def fetch_eia_series(series_id: str, *, timeout_s: float = 12.0) -> dict[str, Any]:
    """Fetch an EIA v2 energy series (env-gated on ``EIA_API_KEY``, zero secret leakage)."""
    load_dotenv_if_present()
    key = os.environ.get("EIA_API_KEY", "").strip()
    if not key:
        return {
            "status": "AUTH_MISSING",
            "provider": "eia",
            "series_id": series_id,
            "data": [],
            "reason": "EIA_API_KEY not configured",
        }
    sid = series_id.strip()
    url = f"{EIA_API_V2_BASE}/seriesid/{sid}"
    try:
        resp = httpx.get(
            url,
            params={"api_key": key},
            headers={"User-Agent": SEC_USER_AGENT},
            timeout=timeout_s,
        )
        if resp.status_code in (401, 403):
            return {
                "status": "AUTH_INVALID",
                "provider": "eia",
                "series_id": sid,
                "data": [],
                "reason": f"HTTP {resp.status_code}",
            }
        resp.raise_for_status()
        data = (((resp.json() or {}).get("response") or {}).get("data")) or []
        return {
            "status": "OK",
            "provider": "eia",
            "series_id": sid,
            "uri_sanitized": sanitize_uri(url),
            "fetched_at_utc": datetime.now(UTC).isoformat(),
            "observations": len(data),
            "data": data,
        }
    except Exception as exc:
        return {
            "status": "DEGRADED",
            "provider": "eia",
            "series_id": sid,
            "data": [],
            "reason": type(exc).__name__,
        }


def _rate_sleep(last_req_mono: float, min_interval_s: float) -> float:
    elapsed = time.monotonic() - last_req_mono
    if elapsed < min_interval_s:
        time.sleep(min_interval_s - elapsed)
    return time.monotonic()


def _extract_selected_filings(
    submissions_json: dict[str, Any],
    *,
    ticker: str,
    cik_str: str,
    max_filings: int,
) -> list[dict[str, Any]]:
    recent = ((submissions_json.get("filings") or {}).get("recent")) or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    accessions = recent.get("accessionNumber") or []
    items_col = recent.get("items") or []
    docs = recent.get("primaryDocument") or []
    descs = recent.get("primaryDocDescription") or []

    out: list[dict[str, Any]] = []
    for i, form in enumerate(forms):
        f_up = str(form or "").strip().upper()
        if f_up not in ("8-K", "10-K"):
            continue
        raw_items = items_col[i] if i < len(items_col) else []
        norm_items = [str(it).strip() for it in (raw_items or []) if str(it).strip()]
        if f_up == "8-K":
            matched_items = [it for it in norm_items if it in TARGET_8K_ITEMS]
            if not matched_items:
                continue
        else:
            matched_items = norm_items
        filing_date = str(dates[i]) if i < len(dates) else ""
        accession = str(accessions[i]) if i < len(accessions) else ""
        doc = str(docs[i]) if i < len(docs) else ""
        desc = str(descs[i]) if i < len(descs) else ""
        acc_nodash = accession.replace("-", "")
        cik_int = str(int(cik_str)) if cik_str.isdigit() else cik_str
        doc_url = (
            f"https://www.sec.gov/Archives/edgar/data/{cik_int}/{acc_nodash}/{doc}"
            if acc_nodash and doc
            else ""
        )
        out.append(
            {
                "ticker": ticker,
                "cik": cik_str,
                "company_name": str(submissions_json.get("name") or ""),
                "form": f_up,
                "filing_date": filing_date,
                "valid_from": f"{filing_date}T00:00:00+00:00" if filing_date else None,
                "accession_number": accession,
                "items": matched_items,
                "primary_document": doc,
                "description": desc,
                "document_url": doc_url,
            }
        )
        if len(out) >= max_filings:
            break
    return out


def ingest_sec_edgar_filings(
    bronze_store: BronzeV4Store,
    *,
    tickers: tuple[str, ...] = DEFAULT_SEC_TICKERS,
    max_filings_per_ticker: int = 3,
    min_interval_s: float = 0.14,
    timeout_s: float = 15.0,
) -> list[BronzeArtifactRef]:
    """Ingest SEC EDGAR 8-K (1.01/2.02/7.01/8.01) & 10-K index metadata into Bronze.

    Enforces SEC fair-access rate limit (``<= 8 req/s``) and compliant ``User-Agent``.
    """
    eff_interval = max(0.125, float(min_interval_s))
    headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
    refs: list[BronzeArtifactRef] = []

    last_mono = 0.0
    try:
        last_mono = _rate_sleep(last_mono, eff_interval)
        r_map = httpx.get(SEC_TICKERS_URL, headers=headers, timeout=timeout_s)
        r_map.raise_for_status()
        ticker_data = r_map.json() or {}
    except Exception:
        return refs

    ticker_to_cik: dict[str, str] = {}
    for entry in ticker_data.values():
        if not isinstance(entry, dict):
            continue
        tk = str(entry.get("ticker") or "").strip().upper()
        cik = entry.get("cik_str")
        if tk and cik is not None:
            ticker_to_cik[tk] = str(int(cik)).zfill(10)

    for raw_tk in tickers:
        tk = raw_tk.strip().upper()
        cik_str = ticker_to_cik.get(tk)
        if not cik_str:
            continue
        sub_url = SEC_SUBMISSIONS_URL.format(cik=cik_str)
        try:
            last_mono = _rate_sleep(last_mono, eff_interval)
            r_sub = httpx.get(sub_url, headers=headers, timeout=timeout_s)
            r_sub.raise_for_status()
            sub_json = r_sub.json() or {}
        except Exception:
            continue

        selected = _extract_selected_filings(
            sub_json,
            ticker=tk,
            cik_str=cik_str,
            max_filings=max(1, int(max_filings_per_ticker)),
        )
        if not selected:
            continue
        ingested_at = datetime.now(UTC)
        payload = {
            "source": "sec_edgar",
            "ticker": tk,
            "cik": cik_str,
            "ingested_at": ingested_at.isoformat(),
            "filings": selected,
        }
        raw_bytes = json.dumps(payload, sort_keys=True, ensure_ascii=True).encode("utf-8")
        ref, _ = bronze_store.put_bytes(
            raw_bytes,
            source_id="sec_edgar_filings",
            uri=sanitize_uri(sub_url),
            content_type="application/json",
            fetched_at_utc=ingested_at,
            headers_json={
                "ticker": tk,
                "cik": cik_str,
                "filing_count": str(len(selected)),
            },
            backfill_mode=BackfillMode.LIVE,
        )
        refs.append(ref)
    return refs


def fetch_sanctions_and_export_controls_diff(
    bronze_store: BronzeV4Store,
    *,
    lookback_days: int = 30,
    timeout_s: float = 15.0,
) -> list[BronzeArtifactRef]:
    """Fetch Federal Register BIS export-control, Entity List & OFAC sanctions notices.

    Persists each notice into ``BronzeV4Store`` with exact ``valid_from``
    (``publication_date`` 00:00Z) and ``ingested_at`` timestamps.
    """
    end_d = datetime.now(UTC).date()
    start_d = end_d - timedelta(days=max(1, int(lookback_days)))
    queries = (
        ("bis_export_controls", "BIS semiconductor export control"),
        ("bis_entity_list", "Entity List Bureau of Industry and Security"),
        ("ofac_sanctions", "OFAC sanctions specially designated"),
    )
    headers = {"User-Agent": SEC_USER_AGENT, "Accept": "application/json"}
    refs: list[BronzeArtifactRef] = []
    seen_doc_nums: set[str] = set()

    for query_tag, term in queries:
        try:
            resp = httpx.get(
                FEDERAL_REGISTER_URL,
                params={
                    "conditions[term]": term,
                    "conditions[publication_date][gte]": start_d.isoformat(),
                    "conditions[publication_date][lte]": end_d.isoformat(),
                    "per_page": 20,
                    "order": "newest",
                },
                headers=headers,
                timeout=timeout_s,
            )
            resp.raise_for_status()
            results = (resp.json() or {}).get("results") or []
        except Exception:
            continue

        ingested_at = datetime.now(UTC)
        for doc in results:
            if not isinstance(doc, dict):
                continue
            doc_num = str(doc.get("document_number") or "").strip()
            if not doc_num or doc_num in seen_doc_nums:
                continue
            seen_doc_nums.add(doc_num)
            pub_date = str(doc.get("publication_date") or "").strip()
            valid_from = f"{pub_date}T00:00:00+00:00" if pub_date else ingested_at.isoformat()
            agencies = [
                str(a.get("name") or a.get("raw_name") or "")
                for a in (doc.get("agencies") or [])
                if isinstance(a, dict)
            ]
            html_url = str(doc.get("html_url") or FEDERAL_REGISTER_URL)
            record = {
                "source": "federal_register",
                "query_tag": query_tag,
                "document_number": doc_num,
                "title": str(doc.get("title") or ""),
                "abstract": str(doc.get("abstract") or ""),
                "type": str(doc.get("type") or ""),
                "agencies": agencies,
                "publication_date": pub_date,
                "valid_from": valid_from,
                "ingested_at": ingested_at.isoformat(),
                "html_url": html_url,
            }
            raw_bytes = json.dumps(record, sort_keys=True, ensure_ascii=True).encode("utf-8")
            ref, _ = bronze_store.put_bytes(
                raw_bytes,
                source_id=f"federal_register_{query_tag}",
                uri=sanitize_uri(html_url),
                content_type="application/json",
                fetched_at_utc=ingested_at,
                headers_json={
                    "x-document-number": doc_num,
                    "x-valid-from": valid_from,
                    "x-ingested-at": ingested_at.isoformat(),
                },
                backfill_mode=BackfillMode.LIVE,
            )
            refs.append(ref)
    return refs
