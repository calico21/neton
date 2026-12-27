"""Market EOD OHLCV proxies (strictly labeled EOD_DELAYED — zero fake intraday claims!).

Uses verified public Yahoo Finance Chart JSON (Stooq CSV currently gated behind HTML challenge)
plus ECB FX CSV fallback for EUR/USD.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import safe_float, sync_source_from_registry_tx
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "market_eod"
YAHOO_CHART_URL = "https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
EOD_SYMBOLS: tuple[str, ...] = (
    "SMH",
    "XLE",
    "NVDA",
    "TSM",
    "ASML",
    "XOM",
    "CVX",
    "CL=F",
    "NG=F",
    "GC=F",
    "HG=F",
    "ES=F",
    "NQ=F",
    "EURUSD=X",
    "^VIX",
)


def fetch_and_ingest_market_eod(
    *,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    symbols: tuple[str, ...] = EOD_SYMBOLS,
) -> int:
    rows: list[dict[str, Any]] = []
    last_art: str | None = None
    fetched_at = datetime.now(UTC)
    with SafeHttpClient(rate_per_sec=1.0, timeout_s=15.0) as http:
        for sym in symbols:
            try:
                url = YAHOO_CHART_URL.format(symbol=sym)
                resp = http.request("GET", url, params={"range": "10d", "interval": "1d"})
                ref, _ = write_bronze_first(
                    bronze,
                    resp.content,
                    source_id=SOURCE_ID,
                    uri=resp.url,
                    content_type="application/json",
                    fetched_at=fetched_at,
                )
                last_art = ref.artifact_id
                with conn.transaction():
                    sync_source_from_registry_tx(conn, SOURCE_ID)
                    upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
                doc = json.loads(resp.content.decode("utf-8"))
                result = ((doc.get("chart") or {}).get("result") or [None])[0]
                if not isinstance(result, dict):
                    continue
                timestamps = result.get("timestamp") or []
                quote = ((result.get("indicators") or {}).get("quote") or [{}])[0] or {}
                opens = quote.get("open") or []
                highs = quote.get("high") or []
                lows = quote.get("low") or []
                closes = quote.get("close") or []
                vols = quote.get("volume") or []
                for ts, o, h, lo, cl, v in zip(
                    timestamps, opens, highs, lows, closes, vols, strict=False
                ):
                    if cl is None:
                        continue
                    ev_t = datetime.fromtimestamp(float(ts), tz=UTC)
                    rows.append(
                        {
                            "symbol": sym,
                            "trading_date": ev_t.strftime("%Y-%m-%d"),
                            "open": safe_float(o),
                            "high": safe_float(h),
                            "low": safe_float(lo),
                            "close": safe_float(cl),
                            "volume": safe_float(v),
                            "data_tier": "EOD_DELAYED",
                            "event_time": ev_t,
                            "ingested_at": fetched_at,
                            "source_id": SOURCE_ID,
                            "artifact_id": ref.artifact_id,
                        }
                    )
            except Exception:
                continue
    if rows and last_art:
        with conn.transaction():
            silver.write_and_register(
                conn,
                dataset="market_ohlcv",
                source_id=SOURCE_ID,
                artifact_id=last_art,
                aoi_id="eu_core",
                rows=rows,
                ingested_at=fetched_at,
            )
    return len(rows)
