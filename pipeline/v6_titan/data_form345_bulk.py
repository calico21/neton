"""Bulk SEC Form 3/4/5 Insider Transactions Data Sets downloader & stream filter (v6.1).

Downloads quarterly SEC Form 3/4/5 zip archives (2010Q1..2026Q3, gracefully skipping
missing quarters such as 2026Q4), caches them under ``data/v6_titan/cache/sec_form345/``
with SHA-256 checksums, and stream-filters each archive strictly inside memory to keep
peak RSS well below 1 GB.

Outputs:
    - ``data/v6_titan/form345_bulk_2010_2026.parquet``
    - ``data/v6_titan/form345_bulk_summary.json``

Strict zero-lookahead ``T_k`` rule:
    ``FILING_DATE`` is treated conservatively as post-16:00 ET (21:00 UTC on filing date),
    passed through ``edgar_first_tradable_date``, and rolled forward to the next live
    ``SPY`` trading date from ``macro_etfs_2010_2026.parquet``.
"""

from __future__ import annotations

import argparse
import bisect
import csv
import hashlib
import io
import json
import logging
import math
import re
import sys
import time
import zipfile
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

import httpx
import pyarrow as pa
import pyarrow.parquet as pq

from pipeline.v6_titan.contracts import (
    DEV_END_DATE,
    V6_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    edgar_first_tradable_date,
)

logger = logging.getLogger(__name__)

SEC_INDEX_URL = "https://www.sec.gov/data-research/sec-markets-data/insider-transactions-data-sets"
SEC_BASE_URL = "https://www.sec.gov"
SEC_HEADERS = {
    "User-Agent": "NetonGeoIntel/6.1 research@neton-local.invalid",
    "Accept-Encoding": "gzip, deflate",
}
MIN_REQUEST_INTERVAL_SEC = 0.165
MAX_RETRIES = 4
MIN_YEAR = 2010
MAX_YEAR = 2026

CACHE_DIR = V6_DATA_DIR / "cache" / "sec_form345"
COMPANY_TICKERS_PATH = V6_DATA_DIR / "cache" / "sec_edgar" / "company_tickers.json"
EQUITIES_PARQUET_PATH = V6_DATA_DIR / "supplychain_equities_2010_2026.parquet"
MACRO_ETFS_PARQUET_PATH = V6_DATA_DIR / "macro_etfs_2010_2026.parquet"
OUTPUT_PARQUET_PATH = V6_DATA_DIR / "form345_bulk_2010_2026.parquet"
OUTPUT_SUMMARY_PATH = V6_DATA_DIR / "form345_bulk_summary.json"

ALLOWED_DOC_TYPES = frozenset({"3", "4", "5", "4/A"})
_QUARTER_RE = re.compile(r"(\d{4})q([1-4])_form345\.zip", re.IGNORECASE)
_HREF_RE = re.compile(r'href="([^"]*form345\.zip[^"]*)"', re.IGNORECASE)
_PLAN_10B51_RE = re.compile(r"10b5[\s\-]?1|\b10b5\b|trading\s+plan", re.IGNORECASE)

_RELATIONSHIP_RANK = {
    "Officer": 3,
    "Director": 2,
    "TenPercentOwner": 1,
}

PARQUET_SCHEMA = pa.schema(
    [
        ("accession_number", pa.string()),
        ("filing_date", pa.string()),
        ("first_tradable_date", pa.string()),
        ("issuer_cik", pa.string()),
        ("ticker", pa.string()),
        ("sub_industry", pa.string()),
        ("sector_etf", pa.string()),
        ("rpt_owner_cik", pa.string()),
        ("owner_relationship", pa.string()),
        ("owner_title", pa.string()),
        ("trans_date", pa.string()),
        ("trans_code", pa.string()),
        ("acq_disp", pa.string()),
        ("shares", pa.float64()),
        ("price", pa.float64()),
        ("dollar_value", pa.float64()),
        ("is_10b5_1", pa.bool_()),
        ("quarter", pa.string()),
        ("source_sha256", pa.string()),
    ]
)

csv.field_size_limit(min(sys.maxsize, 64 * 1024 * 1024))


@dataclass(frozen=True)
class IssuerMeta:
    """Universe metadata for a single supply-chain equity issuer."""

    ticker: str
    issuer_cik_unpadded: str
    issuer_cik_padded: str
    sub_industry: str
    sector_etf: str


@dataclass(frozen=True)
class SubmissionRow:
    """Filtered SUBMISSION.tsv record for a target issuer."""

    accession_number: str
    filing_date: date
    first_tradable_date: date
    issuer_cik: str
    document_type: str
    aff_10b5_1: bool


@dataclass
class OwnerInfo:
    """Primary reporting owner metadata for an accession."""

    rpt_owner_cik: str
    relationship: str
    title: str
    rank: int


def _normalize_cik(raw: str) -> str | None:
    s = raw.strip()
    if not s:
        return None
    if s.isdigit():
        return str(int(s))
    return None


def _parse_sec_date(raw: str) -> date | None:
    s = raw.strip()
    if not s:
        return None
    for fmt in ("%d-%b-%Y", "%Y-%m-%d", "%m/%d/%Y"):
        try:
            return datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def _parse_float(raw: str) -> float | None:
    s = raw.strip().replace(",", "")
    if not s:
        return None
    try:
        v = float(s)
    except ValueError:
        return None
    if not math.isfinite(v):
        return None
    return v


def _canonical_relationship(raw_rel: str) -> tuple[str, int]:
    """Select highest-precedence SEC Section 16 relationship label."""
    parts = [p.strip() for p in re.split(r"[,;/]", raw_rel) if p.strip()]
    best_label = "Other"
    best_rank = 0
    for part in parts:
        pl = part.lower().replace(" ", "")
        if "officer" in pl:
            label = "Officer"
        elif "director" in pl:
            label = "Director"
        elif "tenpercent" in pl or "10%" in pl or "ten%" in pl:
            label = "TenPercentOwner"
        else:
            label = part
        rank = _RELATIONSHIP_RANK.get(label, 0)
        if rank > best_rank:
            best_rank = rank
            best_label = label
    if best_rank == 0 and parts:
        best_label = parts[0]
    return best_label, best_rank


def _is_truthy_flag(raw: str) -> bool:
    return raw.strip().lower() in {"1", "true", "t", "y", "yes"}


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        while True:
            chunk = f.read(1024 * 1024)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def load_spy_trading_dates(path: Path = MACRO_ETFS_PARQUET_PATH) -> list[str]:
    """Load sorted ISO ``SPY`` trading dates from ``macro_etfs_2010_2026.parquet``."""
    tbl = pq.read_table(
        path,
        columns=["date", "symbol"],
        filters=[("symbol", "=", "SPY")],
    )
    dates = sorted({str(d)[:10] for d in tbl.column("date").to_pylist() if d is not None})
    if not dates:
        raise RuntimeError(f"No SPY trading dates found in {path}")
    return dates


def _roll_to_spy_trading_date(target: date, spy_dates: list[str]) -> str:
    iso = target.isoformat()
    idx = bisect.bisect_left(spy_dates, iso)
    if idx < len(spy_dates):
        return spy_dates[idx]
    return iso


def load_universe_cik_map(
    equities_path: Path = EQUITIES_PARQUET_PATH,
    company_tickers_path: Path = COMPANY_TICKERS_PATH,
) -> tuple[dict[str, IssuerMeta], list[str]]:
    """Map all universe tickers from ``supplychain_equities_2010_2026.parquet`` to SEC CIKs.

    Returns ``(cik_to_meta, unmapped_tickers)``. ``cik_to_meta`` is keyed by BOTH
    unpadded integer CIK string and 10-digit zero-padded CIK string for exact matching.
    """
    eq_tbl = pq.read_table(equities_path, columns=["ticker", "sub_industry", "sector_etf"])
    tickers_col = eq_tbl.column("ticker").to_pylist()
    si_col = eq_tbl.column("sub_industry").to_pylist()
    etf_col = eq_tbl.column("sector_etf").to_pylist()

    universe: dict[str, tuple[str, str]] = {}
    for tk_raw, si_raw, etf_raw in zip(tickers_col, si_col, etf_col, strict=True):
        tk = str(tk_raw).upper().strip()
        if tk and tk not in universe:
            universe[tk] = (str(si_raw), str(etf_raw))

    raw_ct: dict[str, dict[str, Any]] = json.loads(company_tickers_path.read_text(encoding="utf-8"))
    ticker_to_cik: dict[str, str] = {}
    for entry in raw_ct.values():
        tk = str(entry.get("ticker") or "").upper().strip()
        cik_raw = entry.get("cik_str")
        if tk and cik_raw is not None:
            cik_norm = _normalize_cik(str(cik_raw))
            if cik_norm is not None:
                ticker_to_cik[tk] = cik_norm

    cik_to_meta: dict[str, IssuerMeta] = {}
    unmapped: list[str] = []
    for tk in sorted(universe):
        si, etf = universe[tk]
        cik_norm = (
            ticker_to_cik.get(tk)
            or ticker_to_cik.get(tk.replace("-", "."))
            or ticker_to_cik.get(tk.replace(".", "-"))
        )
        if cik_norm is None:
            unmapped.append(tk)
            continue
        padded = cik_norm.zfill(10)
        meta = IssuerMeta(
            ticker=tk,
            issuer_cik_unpadded=cik_norm,
            issuer_cik_padded=padded,
            sub_industry=si,
            sector_etf=etf,
        )
        # Key both unpadded and 10-digit zero-padded CIK strings.
        cik_to_meta[cik_norm] = meta
        cik_to_meta[padded] = meta

    return cik_to_meta, unmapped


def _fallback_quarter_url(year: int, q: int) -> str:
    if (year, q) >= (2026, 2):
        prefix = "/files/datastandardsinnovation/data/insider-transactions-data-sets"
    else:
        prefix = "/files/structureddata/data/insider-transactions-data-sets"
    return f"{SEC_BASE_URL}{prefix}/{year}q{q}_form345.zip"


def discover_quarter_urls(client: httpx.Client) -> dict[str, str]:
    """Scrape SEC Form 3/4/5 index page to build exact ``quarter -> url`` mapping."""
    quarter_urls: dict[str, str] = {}
    try:
        resp = client.get(SEC_INDEX_URL, timeout=30.0)
        resp.raise_for_status()
        for href in _HREF_RE.findall(resp.text):
            m = _QUARTER_RE.search(href)
            if not m:
                continue
            year = int(m.group(1))
            q = int(m.group(2))
            if year < MIN_YEAR or year > MAX_YEAR:
                continue
            full_url = href if href.startswith("http") else f"{SEC_BASE_URL}{href}"
            quarter_urls[f"{year}Q{q}"] = full_url
    except httpx.HTTPError as exc:
        logger.warning("Failed to scrape SEC index page (%s); using verified fallback URLs.", exc)

    # Ensure 2010Q1..2026Q3 fallback coverage if index omitted any expected link.
    for year in range(MIN_YEAR, MAX_YEAR + 1):
        for q in range(1, 5):
            key = f"{year}Q{q}"
            if (year, q) == (2026, 4):
                continue
            if key not in quarter_urls:
                quarter_urls[key] = _fallback_quarter_url(year, q)

    return dict(sorted(quarter_urls.items()))


def _download_with_retry(
    client: httpx.Client,
    url: str,
    dest_path: Path,
    last_req_ts: list[float],
) -> tuple[bool, int]:
    """Download ``url`` politely into ``dest_path``; returns ``(ok, http_status)``."""
    dest_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = dest_path.with_suffix(".zip.part")

    for attempt in range(MAX_RETRIES):
        elapsed = time.monotonic() - last_req_ts[0]
        if elapsed < MIN_REQUEST_INTERVAL_SEC:
            time.sleep(MIN_REQUEST_INTERVAL_SEC - elapsed)
        last_req_ts[0] = time.monotonic()

        try:
            with client.stream("GET", url, timeout=120.0) as resp:
                status = resp.status_code
                if status == 404:
                    return False, 404
                if status in (429, 500, 502, 503, 504):
                    wait_s = min(30.0, 2.0 * (2**attempt))
                    logger.warning(
                        "HTTP %d on %s (attempt %d/%d); sleeping %.1fs",
                        status,
                        url,
                        attempt + 1,
                        MAX_RETRIES,
                        wait_s,
                    )
                    time.sleep(wait_s)
                    continue
                if status != 200:
                    logger.error("Unexpected HTTP %d on %s", status, url)
                    return False, status

                with tmp_path.open("wb") as f:
                    for chunk in resp.iter_bytes(chunk_size=1024 * 1024):
                        if chunk:
                            f.write(chunk)
                tmp_path.replace(dest_path)
                return True, 200
        except httpx.HTTPError as exc:
            if tmp_path.exists():
                tmp_path.unlink(missing_ok=True)
            wait_s = min(30.0, 2.0 * (2**attempt))
            logger.warning(
                "Network error on %s (%s, attempt %d/%d); sleeping %.1fs",
                url,
                exc,
                attempt + 1,
                MAX_RETRIES,
                wait_s,
            )
            time.sleep(wait_s)

    if tmp_path.exists():
        tmp_path.unlink(missing_ok=True)
    return False, 0


def _open_tsv_reader(zf: zipfile.ZipFile, member_map: dict[str, str], target_name: str) -> Any:
    key = target_name.upper()
    actual = member_map.get(key)
    if actual is None:
        return None
    raw_stream = zf.open(actual, "r")
    text_stream = io.TextIOWrapper(raw_stream, encoding="utf-8", errors="replace", newline="")
    return csv.DictReader(text_stream, delimiter="\t", quoting=csv.QUOTE_NONE)


def _find_col(fieldnames: list[str] | None, name: str) -> str | None:
    if not fieldnames:
        return None
    target = name.upper()
    for fn in fieldnames:
        if fn.strip().upper() == target:
            return fn
    return None


def parse_form345_zip(
    zip_path: Path,
    quarter: str,
    source_sha256: str,
    cik_to_meta: dict[str, IssuerMeta],
    spy_dates: list[str],
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Stream-filter a single quarterly Form 3/4/5 zip archive inside memory."""
    rows: list[dict[str, Any]] = []
    stats = {
        "submissions_scanned": 0,
        "submissions_matched": 0,
        "owners_matched": 0,
        "footnotes_10b51_accessions": 0,
        "nonderiv_scanned": 0,
        "open_market_p_a_rows": 0,
        "skipped_invalid_num": 0,
        "flagged_10b51_rows": 0,
    }

    with zipfile.ZipFile(zip_path, "r") as zf:
        member_map = {Path(name).name.upper(): name for name in zf.namelist()}

        # 1) SUBMISSION.tsv -> filter target CIKs + allowed document types.
        subs: dict[str, SubmissionRow] = {}
        sub_reader = _open_tsv_reader(zf, member_map, "SUBMISSION.tsv")
        if sub_reader is None:
            logger.warning("%s missing SUBMISSION.tsv", zip_path.name)
            return rows, stats

        sub_fields = sub_reader.fieldnames
        c_acc = _find_col(sub_fields, "ACCESSION_NUMBER")
        c_fdate = _find_col(sub_fields, "FILING_DATE")
        c_cik = _find_col(sub_fields, "ISSUERCIK")
        c_dtype = _find_col(sub_fields, "DOCUMENT_TYPE")
        c_rem = _find_col(sub_fields, "REMARKS")
        c_aff = _find_col(sub_fields, "AFF10B5ONE")

        if not (c_acc and c_fdate and c_cik and c_dtype):
            raise RuntimeError(f"{zip_path.name} SUBMISSION.tsv missing required columns")

        for rec in sub_reader:
            stats["submissions_scanned"] += 1
            raw_cik = (rec.get(c_cik) or "").strip()
            meta = cik_to_meta.get(raw_cik)
            if meta is None:
                norm = _normalize_cik(raw_cik)
                if norm is not None:
                    meta = cik_to_meta.get(norm)
            if meta is None:
                continue

            doc_type = (rec.get(c_dtype) or "").strip().upper()
            if doc_type not in ALLOWED_DOC_TYPES:
                continue

            acc = (rec.get(c_acc) or "").strip()
            fdate = _parse_sec_date(rec.get(c_fdate) or "")
            if not acc or fdate is None:
                continue

            filed_utc = datetime(fdate.year, fdate.month, fdate.day, 21, 0, 0, tzinfo=UTC)
            ftd = edgar_first_tradable_date(filed_utc)

            aff_flag = False
            if c_aff and _is_truthy_flag(rec.get(c_aff) or ""):
                aff_flag = True
            if not aff_flag and c_rem:
                remarks_txt = rec.get(c_rem) or ""
                if remarks_txt and _PLAN_10B51_RE.search(remarks_txt):
                    aff_flag = True

            subs[acc] = SubmissionRow(
                accession_number=acc,
                filing_date=fdate,
                first_tradable_date=ftd,
                issuer_cik=meta.issuer_cik_unpadded,
                document_type=doc_type,
                aff_10b5_1=aff_flag,
            )
        stats["submissions_matched"] = len(subs)
        if not subs:
            return rows, stats

        # 2) REPORTINGOWNER.tsv -> select primary owner per matched accession.
        owners: dict[str, OwnerInfo] = {}
        own_reader = _open_tsv_reader(zf, member_map, "REPORTINGOWNER.tsv")
        if own_reader is not None:
            o_fields = own_reader.fieldnames
            oc_acc = _find_col(o_fields, "ACCESSION_NUMBER")
            oc_cik = _find_col(o_fields, "RPTOWNERCIK")
            oc_rel = _find_col(o_fields, "RPTOWNER_RELATIONSHIP")
            oc_title = _find_col(o_fields, "RPTOWNER_TITLE")
            if oc_acc and oc_cik:
                for rec in own_reader:
                    acc = (rec.get(oc_acc) or "").strip()
                    if acc not in subs:
                        continue
                    rcik = _normalize_cik(rec.get(oc_cik) or "") or (rec.get(oc_cik) or "").strip()
                    rel_raw = rec.get(oc_rel) or "" if oc_rel else ""
                    title_raw = (rec.get(oc_title) or "").strip() if oc_title else ""
                    rel_label, rank = _canonical_relationship(rel_raw)
                    existing = owners.get(acc)
                    if existing is None or rank > existing.rank:
                        owners[acc] = OwnerInfo(
                            rpt_owner_cik=rcik,
                            relationship=rel_label,
                            title=title_raw,
                            rank=rank,
                        )
        stats["owners_matched"] = len(owners)

        # 3) FOOTNOTES.tsv -> flag Rule 10b5-1 trading plan disclosures.
        fn_10b51: set[str] = {acc for acc, sub in subs.items() if sub.aff_10b5_1}
        fn_reader = _open_tsv_reader(zf, member_map, "FOOTNOTES.tsv")
        if fn_reader is not None:
            f_fields = fn_reader.fieldnames
            fc_acc = _find_col(f_fields, "ACCESSION_NUMBER")
            fc_txt = _find_col(f_fields, "FOOTNOTE_TXT")
            if fc_acc and fc_txt:
                for rec in fn_reader:
                    acc = (rec.get(fc_acc) or "").strip()
                    if acc not in subs or acc in fn_10b51:
                        continue
                    txt = rec.get(fc_txt) or ""
                    if txt and _PLAN_10B51_RE.search(txt):
                        fn_10b51.add(acc)
        stats["footnotes_10b51_accessions"] = len(fn_10b51)

        # 4) NONDERIV_TRANS.tsv -> strictly open-market purchases ('P' and 'A').
        nd_reader = _open_tsv_reader(zf, member_map, "NONDERIV_TRANS.tsv")
        if nd_reader is None:
            logger.warning("%s missing NONDERIV_TRANS.tsv", zip_path.name)
            return rows, stats

        n_fields = nd_reader.fieldnames
        nc_acc = _find_col(n_fields, "ACCESSION_NUMBER")
        nc_tdate = _find_col(n_fields, "TRANS_DATE")
        nc_code = _find_col(n_fields, "TRANS_CODE")
        nc_ad = _find_col(n_fields, "TRANS_ACQUIRED_DISP_CD")
        nc_shares = _find_col(n_fields, "TRANS_SHARES")
        nc_price = _find_col(n_fields, "TRANS_PRICEPERSHARE")
        if not (nc_acc and nc_code and nc_ad and nc_shares and nc_price):
            raise RuntimeError(f"{zip_path.name} NONDERIV_TRANS.tsv missing required columns")

        for rec in nd_reader:
            stats["nonderiv_scanned"] += 1
            acc = (rec.get(nc_acc) or "").strip()
            sub = subs.get(acc)
            if sub is None:
                continue

            tcode = (rec.get(nc_code) or "").strip().upper()
            ad = (rec.get(nc_ad) or "").strip().upper()
            if tcode != "P" or ad != "A":
                continue

            shares = _parse_float(rec.get(nc_shares) or "")
            price = _parse_float(rec.get(nc_price) or "")
            if shares is None or price is None or shares <= 0.0 or price <= 0.0:
                stats["skipped_invalid_num"] += 1
                continue
            dval = shares * price
            if not math.isfinite(dval) or dval <= 0.0:
                stats["skipped_invalid_num"] += 1
                continue

            tdate_obj = _parse_sec_date(rec.get(nc_tdate) or "") if nc_tdate else None
            tdate_iso = (
                tdate_obj.isoformat() if tdate_obj is not None else sub.filing_date.isoformat()
            )

            meta = cik_to_meta[sub.issuer_cik]
            own = owners.get(acc)
            is_plan = acc in fn_10b51
            if is_plan:
                stats["flagged_10b51_rows"] += 1

            ftd_spy = _roll_to_spy_trading_date(sub.first_tradable_date, spy_dates)
            stats["open_market_p_a_rows"] += 1
            rows.append(
                {
                    "accession_number": acc,
                    "filing_date": sub.filing_date.isoformat(),
                    "first_tradable_date": ftd_spy,
                    "issuer_cik": meta.issuer_cik_unpadded,
                    "ticker": meta.ticker,
                    "sub_industry": meta.sub_industry,
                    "sector_etf": meta.sector_etf,
                    "rpt_owner_cik": own.rpt_owner_cik if own is not None else "",
                    "owner_relationship": own.relationship if own is not None else "Unknown",
                    "owner_title": own.title if own is not None else "",
                    "trans_date": tdate_iso,
                    "trans_code": tcode,
                    "acq_disp": ad,
                    "shares": float(shares),
                    "price": float(price),
                    "dollar_value": float(dval),
                    "is_10b5_1": bool(is_plan),
                    "quarter": quarter,
                    "source_sha256": source_sha256,
                }
            )

    return rows, stats


def build_form345_bulk(
    *,
    cache_dir: Path = CACHE_DIR,
    output_parquet: Path = OUTPUT_PARQUET_PATH,
    output_summary: Path = OUTPUT_SUMMARY_PATH,
    max_zips: int | None = None,
) -> dict[str, Any]:
    """Download, cache, stream-filter, and persist SEC Form 3/4/5 bulk open-market buys."""
    t_start = time.monotonic()
    cache_dir.mkdir(parents=True, exist_ok=True)
    output_parquet.parent.mkdir(parents=True, exist_ok=True)

    spy_dates = load_spy_trading_dates()
    cik_to_meta, unmapped_tickers = load_universe_cik_map()
    unique_issuers = len({m.ticker for m in cik_to_meta.values()})
    logger.info(
        "Loaded %d mapped issuers (%d unmapped: %s) and %d SPY trading dates.",
        unique_issuers,
        len(unmapped_tickers),
        unmapped_tickers,
        len(spy_dates),
    )

    all_rows: list[dict[str, Any]] = []
    zip_manifest: list[dict[str, Any]] = []
    skipped_quarters: dict[str, str] = {}
    agg_stats = {
        "submissions_scanned": 0,
        "submissions_matched": 0,
        "nonderiv_scanned": 0,
        "open_market_p_a_rows": 0,
        "skipped_invalid_num": 0,
        "flagged_10b51_rows": 0,
    }

    last_req_ts = [0.0]
    with httpx.Client(headers=SEC_HEADERS, follow_redirects=True, timeout=120.0) as client:
        quarter_urls = discover_quarter_urls(client)
        # Also attempt 2026Q4 gracefully if not in index; skip cleanly on 404.
        if "2026Q4" not in quarter_urls:
            quarter_urls["2026Q4"] = _fallback_quarter_url(2026, 4)

        items = sorted(quarter_urls.items())
        if max_zips is not None:
            items = items[: max(1, int(max_zips))]

        for idx, (quarter, url) in enumerate(items, start=1):
            zip_name = f"{quarter.lower()}_form345.zip"
            zip_path = cache_dir / zip_name
            cache_hit = zip_path.exists() and zip_path.stat().st_size > 1000

            if not cache_hit:
                ok, status = _download_with_retry(client, url, zip_path, last_req_ts)
                if not ok:
                    reason = "http_404_not_published" if status == 404 else f"http_error_{status}"
                    skipped_quarters[quarter] = reason
                    logger.info("[%d/%d] %s skipped (%s)", idx, len(items), quarter, reason)
                    continue

            digest = _sha256_file(zip_path)
            size_bytes = zip_path.stat().st_size
            try:
                q_rows, q_stats = parse_form345_zip(
                    zip_path, quarter, digest, cik_to_meta, spy_dates
                )
            except zipfile.BadZipFile:
                if cache_hit:
                    logger.warning("Corrupt cached zip %s; re-downloading.", zip_name)
                    zip_path.unlink(missing_ok=True)
                    ok, status = _download_with_retry(client, url, zip_path, last_req_ts)
                    if not ok:
                        skipped_quarters[quarter] = f"bad_zip_retry_failed_{status}"
                        continue
                    digest = _sha256_file(zip_path)
                    size_bytes = zip_path.stat().st_size
                    q_rows, q_stats = parse_form345_zip(
                        zip_path, quarter, digest, cik_to_meta, spy_dates
                    )
                else:
                    skipped_quarters[quarter] = "bad_zip"
                    continue

            all_rows.extend(q_rows)
            for k in agg_stats:
                agg_stats[k] += q_stats.get(k, 0)

            zip_manifest.append(
                {
                    "quarter": quarter,
                    "url": url,
                    "file": zip_name,
                    "size_bytes": size_bytes,
                    "sha256": digest,
                    "cache_hit": cache_hit,
                    "submissions_matched": q_stats["submissions_matched"],
                    "open_market_p_a_rows": q_stats["open_market_p_a_rows"],
                    "flagged_10b51_rows": q_stats["flagged_10b51_rows"],
                }
            )
            if idx % 10 == 0 or idx == len(items) or q_stats["open_market_p_a_rows"] >= 100:
                logger.info(
                    "[%d/%d] %s: subs=%d, P/A=%d, 10b5-1=%d, total=%d",
                    idx,
                    len(items),
                    quarter,
                    q_stats["submissions_matched"],
                    q_stats["open_market_p_a_rows"],
                    q_stats["flagged_10b51_rows"],
                    len(all_rows),
                )

    # Sort deterministically for reproducibility.
    all_rows.sort(
        key=lambda r: (
            str(r["first_tradable_date"]),
            str(r["ticker"]),
            str(r["accession_number"]),
            str(r["rpt_owner_cik"]),
            float(r["dollar_value"]),
        )
    )

    # Write Parquet atomically.
    if all_rows:
        table = pa.Table.from_pylist(all_rows, schema=PARQUET_SCHEMA)
    else:
        table = pa.Table.from_pylist([], schema=PARQUET_SCHEMA)
    tmp_pq = output_parquet.with_suffix(".parquet.part")
    pq.write_table(table, tmp_pq, compression="zstd")
    tmp_pq.replace(output_parquet)

    # Build summary stats including split counts.
    dev_end = DEV_END_DATE.isoformat()
    val_start = VAL_START_DATE.isoformat()
    val_end = VAL_END_DATE.isoformat()
    split_counts = {"DEV_2010_2022": 0, "VAL_2023_2024": 0, "SEALED_2025_2026": 0}
    split_clean_counts = {"DEV_2010_2022": 0, "VAL_2023_2024": 0, "SEALED_2025_2026": 0}
    distinct_tickers: set[str] = set()
    distinct_accessions: set[str] = set()
    distinct_owners: set[str] = set()
    total_dollar = 0.0
    clean_dollar = 0.0

    for r in all_rows:
        ftd = str(r["first_tradable_date"])
        is_plan = bool(r["is_10b5_1"])
        dval = float(r["dollar_value"])
        total_dollar += dval
        distinct_tickers.add(str(r["ticker"]))
        distinct_accessions.add(str(r["accession_number"]))
        if r["rpt_owner_cik"]:
            distinct_owners.add(str(r["rpt_owner_cik"]))
        if not is_plan:
            clean_dollar += dval
        if ftd <= dev_end:
            split_counts["DEV_2010_2022"] += 1
            if not is_plan:
                split_clean_counts["DEV_2010_2022"] += 1
        elif val_start <= ftd <= val_end:
            split_counts["VAL_2023_2024"] += 1
            if not is_plan:
                split_clean_counts["VAL_2023_2024"] += 1
        else:
            split_counts["SEALED_2025_2026"] += 1
            if not is_plan:
                split_clean_counts["SEALED_2025_2026"] += 1

    # Verify zero T_k violations (first_tradable_date > filing_date strictly).
    tk_violations = sum(
        1 for r in all_rows if str(r["first_tradable_date"]) <= str(r["filing_date"])
    )

    summary: dict[str, Any] = {
        "built_at_utc": datetime.now(UTC).isoformat(),
        "elapsed_sec": round(time.monotonic() - t_start, 2),
        "output_parquet": str(output_parquet),
        "n_mapped_issuers": unique_issuers,
        "unmapped_tickers": unmapped_tickers,
        "n_zips_processed": len(zip_manifest),
        "n_zips_cache_hit": sum(1 for m in zip_manifest if m["cache_hit"]),
        "n_zips_downloaded": sum(1 for m in zip_manifest if not m["cache_hit"]),
        "total_zip_bytes": sum(int(m["size_bytes"]) for m in zip_manifest),
        "skipped_quarters": skipped_quarters,
        "agg_stats": agg_stats,
        "n_rows": len(all_rows),
        "n_clean_non_10b51_rows": len(all_rows) - agg_stats["flagged_10b51_rows"],
        "n_distinct_tickers": len(distinct_tickers),
        "n_distinct_accessions": len(distinct_accessions),
        "n_distinct_owners": len(distinct_owners),
        "total_dollar_value": round(total_dollar, 2),
        "clean_dollar_value": round(clean_dollar, 2),
        "split_counts_all_p_a": split_counts,
        "split_counts_clean_non_10b51": split_clean_counts,
        "tk_violations": tk_violations,
        "date_min": str(all_rows[0]["first_tradable_date"]) if all_rows else None,
        "date_max": str(all_rows[-1]["first_tradable_date"]) if all_rows else None,
        "zip_manifest": zip_manifest,
    }
    output_summary.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    logger.info(
        "Done in %.1fs: %d zips, %d open-market P/A rows (%d clean non-10b5-1), "
        "DEV=%d VAL=%d SEALED=%d, tk_violations=%d",
        summary["elapsed_sec"],
        summary["n_zips_processed"],
        summary["n_rows"],
        summary["n_clean_non_10b51_rows"],
        split_clean_counts["DEV_2010_2022"],
        split_clean_counts["VAL_2023_2024"],
        split_clean_counts["SEALED_2025_2026"],
        tk_violations,
    )
    return summary


def main() -> None:
    parser = argparse.ArgumentParser(description="Download & filter bulk SEC Form 3/4/5 zips.")
    parser.add_argument(
        "--max-zips", type=int, default=None, help="Optional cap for smoke testing."
    )
    args = parser.parse_args()
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    build_form345_bulk(max_zips=args.max_zips)


if __name__ == "__main__":
    main()
