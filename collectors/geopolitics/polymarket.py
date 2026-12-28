"""Read-only Polymarket Data API v2 crowd-signal collector (epistemic only; zero trading).

Discovers active geopolitical/conflict/energy markets via gamma-api.polymarket.com and
fetches hourly odds via data-api.polymarket.com/v2/prices-history (NEVER deprecated CLOB 410).
Stores bitemporally (T_v, T_k) in Silver `macro_vintages` + `feed_items`.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime
from typing import Any

import psycopg

from collectors.core.http import SafeHttpClient
from collectors.core.ingest import ensure_source_tx, upsert_artifact_tx, write_bronze_first
from collectors.core.multidomain import insert_feed_item_tx
from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "polymarket"
GAMMA_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
DATA_API_PRICES_URL = "https://data-api.polymarket.com/v2/prices-history"

SEARCH_QUERIES: tuple[str, ...] = (
    "US strike",
    "strike Cuba",
    "strikes Iran",
    "strike Venezuela",
    "China invade Taiwan",
    "Strait of Hormuz",
)

_THEATER_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("CU", re.compile(r"\b(cuba|havana|guantanamo)\b", re.I)),
    ("IR", re.compile(r"\b(iran|tehran|hormuz)\b", re.I)),
    ("VE", re.compile(r"\b(venezuela|caracas|maduro)\b", re.I)),
    ("SY", re.compile(r"\b(syria|damascus|isis)\b", re.I)),
    ("TW", re.compile(r"\b(taiwan|strait)\b", re.I)),
    ("UA", re.compile(r"\b(ukraine|russia|kyiv)\b", re.I)),
)

_EXCLUDE_RE = re.compile(r"\b(counter-strike|cs2|esport|bo3|valorant|nba|nfl|soccer|cup)\b", re.I)


def infer_theater(text: str) -> str:
    for code, pat in _THEATER_PATTERNS:
        if pat.search(text):
            return code
    return "GLOBAL"


def parse_polymarket_prices_v2(
    raw_doc: dict[str, Any],
    *,
    slug: str,
    theater: str,
    artifact_id: str,
    ingested_at: datetime,
) -> list[dict[str, Any]]:
    """Convert Data API v2 prices-history payload into Silver `macro_vintages` rows."""
    eff_tk = ingested_at.astimezone(UTC)
    rows: list[dict[str, Any]] = []
    for pt in raw_doc.get("data") or []:
        ts_raw = pt.get("timestamp")
        p_raw = pt.get("price")
        if ts_raw is None or p_raw is None:
            continue
        ev_t = datetime.fromtimestamp(int(ts_raw), tz=UTC)
        rows.append(
            {
                "series_id": f"polymarket:{slug}:{theater}",
                "observation_date": ev_t.strftime("%Y-%m-%dT%H:%MZ"),
                "realtime_start": ev_t.isoformat(),
                "realtime_end": eff_tk.isoformat(),
                "value": round(float(p_raw), 6),
                "event_time": ev_t,
                "ingested_at": eff_tk,
                "source_id": SOURCE_ID,
                "artifact_id": artifact_id,
            }
        )
    return rows


def fetch_and_ingest_polymarket(
    *,
    bronze: BronzeStore,
    silver: SilverStore,
    conn: psycopg.Connection[Any],
    max_markets: int = 12,
) -> int:
    """Discover active geopolitical markets and store read-only odds bitemporally."""
    fetched_at = datetime.now(UTC)
    discovered: dict[str, dict[str, Any]] = {}
    with SafeHttpClient(rate_per_sec=1.0, timeout_s=15.0) as http:
        for q in SEARCH_QUERIES:
            try:
                resp = http.request("GET", GAMMA_SEARCH_URL, params={"q": q, "limit_per_type": 10})
                if resp.status_code != 200:
                    continue
                for ev in (json.loads(resp.content).get("events") or []):
                    title = str(ev.get("title") or "")
                    if _EXCLUDE_RE.search(title):
                        continue
                    if ev.get("closed"):
                        continue
                    slug = str(ev.get("slug") or "")
                    if slug and slug not in discovered:
                        discovered[slug] = ev
            except Exception:
                continue

        candidates = sorted(
            discovered.values(),
            key=lambda e: float(e.get("volume") or 0.0),
            reverse=True,
        )[:max_markets]

        silver_rows: list[dict[str, Any]] = []
        feed_entries: list[dict[str, Any]] = []
        last_art: str | None = None

        for ev in candidates:
            slug = str(ev.get("slug") or "")
            mkts = ev.get("markets") or []
            if not mkts:
                continue
            m = mkts[0]
            q_txt = str(m.get("question") or ev.get("title") or slug)
            if _EXCLUDE_RE.search(q_txt):
                continue
            clob_raw = m.get("clobTokenIds")
            try:
                clobs = json.loads(clob_raw) if isinstance(clob_raw, str) else (clob_raw or [])
            except Exception:
                continue
            if not clobs:
                continue
            tid = str(clobs[0])
            theater = infer_theater(f"{ev.get('title', '')} {q_txt}")
            try:
                rp = http.request(
                    "GET",
                    DATA_API_PRICES_URL,
                    params={"token_id": tid, "interval": "1d", "bucket_seconds": 3600},
                )
            except Exception:
                continue
            ref, _ = write_bronze_first(
                bronze,
                rp.content,
                source_id=SOURCE_ID,
                uri=rp.url,
                content_type="application/json",
                fetched_at=fetched_at,
                knowledge_mode="live",
            )
            last_art = ref.artifact_id
            with conn.transaction():
                ensure_source_tx(
                    conn,
                    source_id=SOURCE_ID,
                    display_name="Polymarket Data API v2 (Crowd Signal)",
                    domain="geopolitics",
                    license_tier="free_public",
                    base_url=DATA_API_PRICES_URL,
                    rate_limit_rpm=30,
                    requires_api_key=False,
                    enabled=True,
                )
                upsert_artifact_tx(conn, ref, ingested_at=fetched_at)
            doc = json.loads(rp.content.decode("utf-8"))
            parsed = parse_polymarket_prices_v2(
                doc,
                slug=slug,
                theater=theater,
                artifact_id=ref.artifact_id,
                ingested_at=fetched_at,
            )
            silver_rows.extend(parsed)
            if parsed:
                latest_p = parsed[-1]["value"]
                feed_entries.append(
                    {
                        "logical_key": f"polymarket:{slug}:{fetched_at.strftime('%Y%m%d%H')}",
                        "title": f"[{theater}] Crowd odds: {q_txt[:110]} ({latest_p * 100:.1f}%)",
                        "summary": (
                            f"epistemic / crowd_signal (read-only, zero trading) · "
                            f"vol=${float(ev.get('volume') or 0):,.0f}"
                        ),
                        "url": f"https://polymarket.com/event/{slug}",
                        "tags": ["polymarket", "epistemic", "crowd_signal", theater.lower()],
                        "event_time": parsed[-1]["event_time"],
                        "metadata": {
                            "slug": slug,
                            "theater": theater,
                            "price": latest_p,
                            "data_tier": "epistemic_crowd_signal",
                            "volume_usd": float(ev.get("volume") or 0),
                        },
                        "artifact_id": ref.artifact_id,
                    }
                )

    if last_art and (silver_rows or feed_entries):
        with conn.transaction():
            if silver_rows:
                silver.write_and_register(
                    conn,
                    dataset="macro_vintages",
                    source_id=SOURCE_ID,
                    artifact_id=last_art,
                    aoi_id="cuba_caribbean_theater",
                    rows=silver_rows,
                    ingested_at=fetched_at,
                )
            for fe in feed_entries:
                insert_feed_item_tx(
                    conn,
                    logical_key=fe["logical_key"],
                    source_id=SOURCE_ID,
                    domain="geopolitics",
                    severity="info",
                    title=fe["title"],
                    summary=fe["summary"],
                    url=fe["url"],
                    tags=fe["tags"],
                    source_event_time=fe["event_time"],
                    metadata=fe["metadata"],
                    artifact_id=fe["artifact_id"],
                    ingested_at=fetched_at,
                )
    return len(silver_rows)
