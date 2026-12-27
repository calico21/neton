"""SEC EDGAR zero-key collector (dynamic CIK resolution, <=8 req/s, mandatory custom User-Agent).

Vertical #1 tickers: NVDA, AMD, AVGO, MU, ASML, TSM, XOM, CVX, SHEL, LMT, NOC, RTX, GD.
Stores survivorship-free CIK/ticker TRADED_AS edges + recent 10-K/10-Q/8-K/Form 4 filings in `feed_items`.
"""

from __future__ import annotations

import json
import os
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import (
    upsert_artifact_tx,
    upsert_entity_with_identifiers_tx,
    write_bronze_first,
)
from collectors.core.multidomain import (
    insert_corporate_edge_tx,
    insert_feed_item_tx,
    parse_iso_utc,
    sync_source_from_registry_tx,
)
from lake.bronze import BronzeStore

SOURCE_ID = "sec_edgar"
TICKERS_URL = "https://www.sec.gov/files/company_tickers.json"
SUBMISSIONS_URL = "https://data.sec.gov/submissions/CIK{cik}.json"
VERTICAL1_TICKERS: tuple[str, ...] = (
    "NVDA",
    "AMD",
    "AVGO",
    "MU",
    "ASML",
    "TSM",
    "XOM",
    "CVX",
    "SHEL",
    "LMT",
    "NOC",
    "RTX",
    "GD",
)


def ingest_sec_submission_json(
    *,
    raw_bytes: bytes,
    uri: str,
    ticker: str,
    fetched_at: datetime,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    max_filings: int = 8,
    ingested_at: datetime | None = None,
) -> int:
    eff_tk = (ingested_at or datetime.now(UTC)).astimezone(UTC)
    ref, _ = write_bronze_first(
        bronze,
        raw_bytes,
        source_id=SOURCE_ID,
        uri=uri,
        content_type="application/json",
        fetched_at=fetched_at,
    )
    doc = json.loads(raw_bytes.decode("utf-8"))
    cik = str(doc.get("cik") or "").zfill(10)
    name = str(doc.get("name") or ticker).strip()
    recent = (doc.get("filings") or {}).get("recent") or {}
    forms = recent.get("form") or []
    dates = recent.get("filingDate") or []
    accs = recent.get("accessionNumber") or []
    prim = recent.get("primaryDocument") or []
    target_forms = {"10-K", "10-Q", "8-K", "4", "20-F", "6-K"}

    written = 0
    with conn.transaction():
        sync_source_from_registry_tx(conn, SOURCE_ID)
        upsert_artifact_tx(conn, ref, ingested_at=eff_tk)
        ent_id, _ = upsert_entity_with_identifiers_tx(
            conn,
            entity_type="company",
            canonical_name=name,
            aoi_id=None,
            lat=None,
            lon=None,
            geo_precision="unknown",
            source_artifact_id=ref.artifact_id,
            attributes={
                "sic": doc.get("sic"),
                "sic_desc": doc.get("sicDescription"),
                "ticker": ticker,
                "source_id": SOURCE_ID,
            },
            identifiers=[("CIK", cik), ("TICKER", ticker)],
        )
        insert_corporate_edge_tx(
            conn,
            logical_key=f"sec:traded_as:{cik}:{ticker}",
            src_entity_id=ent_id,
            dst_entity_id=None,
            relation_type="TRADED_AS",
            label_value=ticker,
            valid_from=eff_tk,
            valid_to=None,
            properties={
                "cik": cik,
                "exchange": (doc.get("exchanges") or [None])[0] if doc.get("exchanges") else None,
            },
            artifact_id=ref.artifact_id,
            ingested_at=eff_tk,
        )
        added_filings = 0
        for form, fdate, acc, pdoc in zip(forms, dates, accs, prim, strict=False):
            if form not in target_forms:
                continue
            acc_clean = str(acc).replace("-", "")
            ev_t = parse_iso_utc(f"{fdate}T00:00:00Z", eff_tk)
            url = (
                f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{acc_clean}/{pdoc}"
                if cik.isdigit()
                else None
            )
            if insert_feed_item_tx(
                conn,
                logical_key=f"sec:{acc}",
                source_id=SOURCE_ID,
                domain="macro",
                severity="info" if form in ("4", "10-Q") else "medium",
                title=f"{ticker} ({form}) filed {fdate}",
                summary=f"{name} CIK {cik} — SEC EDGAR filing {acc}",
                url=url,
                tags=["sec_edgar", ticker, str(form)],
                source_event_time=ev_t,
                metadata={"cik": cik, "ticker": ticker, "form": form, "accession": acc},
                artifact_id=ref.artifact_id,
                ingested_at=eff_tk,
                related_entity_ids=[ent_id],
            ):
                written += 1
            added_filings += 1
            if added_filings >= max_filings:
                break
    return written + 1


def fetch_and_ingest_sec_edgar(
    *,
    bronze: BronzeStore,
    conn: psycopg.Connection[Any],
    tickers: tuple[str, ...] = VERTICAL1_TICKERS,
    max_tickers: int = 8,
) -> int:
    ua = os.environ.get("SEC_EDGAR_USER_AGENT", "NetonGeoResearch research@neton.local").strip()
    total = 0
    with SafeHttpClient(user_agent=ua, rate_per_sec=4.0, burst=2.0, timeout_s=20.0) as http:
        fetched_at = datetime.now(UTC)
        t_resp = http.request("GET", TICKERS_URL)
        mapping_doc = json.loads(t_resp.content.decode("utf-8"))
        ticker_to_cik: dict[str, str] = {}
        for rec in mapping_doc.values() if isinstance(mapping_doc, dict) else []:
            if isinstance(rec, dict) and rec.get("ticker") and rec.get("cik_str") is not None:
                ticker_to_cik[str(rec["ticker"]).upper()] = str(rec["cik_str"]).zfill(10)
        for tk in tickers[:max_tickers]:
            cik = ticker_to_cik.get(tk.upper())
            if not cik:
                continue
            try:
                url = SUBMISSIONS_URL.format(cik=cik)
                r_sub = http.request("GET", url)
                total += ingest_sec_submission_json(
                    raw_bytes=r_sub.content,
                    uri=url,
                    ticker=tk.upper(),
                    fetched_at=datetime.now(UTC),
                    ingested_at=fetched_at,
                    bronze=bronze,
                    conn=conn,
                )
            except Exception:
                continue
    return total
