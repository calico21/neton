"""Quote-verified structured fact extraction (Phase 6).

Enforces:
1. Explicit file-based GPU mutex (/tmp/neton_gpu.lock) so local Ollama never contends
   with PyTorch/vision/graph jobs on the RTX 4060 (8 GB VRAM).
2. `keep_alive: 0` immediately after every Ollama batch.
3. Strict verbatim substring quote verification against the real Bronze artifact text:
   every extracted claim whose quote is NOT a real substring is dropped automatically.
4. Deterministic fallback (CAMEO / feed_item rules) when Ollama is unavailable or busy.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import re
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import psycopg

from lake.bronze import BronzeStore

OLLAMA_URL = "http://127.0.0.1:11434/api/generate"
OLLAMA_MODEL = "qwen2.5-coder:7b"
GPU_LOCK_PATH = Path("/tmp/neton_gpu.lock")
_WS_RE = re.compile(r"\s+")


def _norm_ws(text: str) -> str:
    return _WS_RE.sub(" ", text).strip()


def verify_quote_in_text(quote: str, source_text: str) -> tuple[bool, dict[str, Any]]:
    """Verify that `quote` is a real verbatim substring inside `source_text`.

    Returns (verified, match_locator). Rejects short (< 6 chars) or hallucinated quotes.
    """
    q_clean = quote.strip()
    if len(q_clean) < 6 or not source_text:
        return False, {}
    idx = source_text.find(q_clean)
    if idx >= 0:
        return True, {"mode": "exact", "start": idx, "end": idx + len(q_clean)}
    # Fallback: whitespace-normalized case-insensitive verbatim check
    q_norm = _norm_ws(q_clean).lower()
    s_norm = _norm_ws(source_text).lower()
    n_idx = s_norm.find(q_norm)
    if n_idx >= 0:
        return True, {"mode": "normalized_ws", "start": n_idx, "end": n_idx + len(q_norm)}
    return False, {}


def filter_verified_claims(claims: list[dict[str, Any]], source_text: str) -> list[dict[str, Any]]:
    """Keep ONLY claims whose quote is verified verbatim in `source_text`."""
    kept: list[dict[str, Any]] = []
    for c in claims:
        quote = str(c.get("quote") or "")
        ok, loc = verify_quote_in_text(quote, source_text)
        if not ok:
            continue
        subj = str(c.get("subject") or "").strip()
        pred = str(c.get("predicate") or "").strip()
        obj = str(c.get("object") or "").strip()
        if not (subj and pred and obj):
            continue
        kept.append(
            {
                **c,
                "subject": subj[:120],
                "predicate": pred[:80],
                "object": obj[:140],
                "quote": quote.strip()[:400],
                "quote_verified": True,
                "match_locator": loc,
            }
        )
    return kept


@contextmanager
def _gpu_mutex() -> Iterator[bool]:
    GPU_LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    with GPU_LOCK_PATH.open("w", encoding="utf-8") as fh:
        try:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            acquired = True
        except BlockingIOError:
            acquired = False
        try:
            yield acquired
        finally:
            if acquired:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _call_ollama_extract(source_text: str, *, model: str = OLLAMA_MODEL) -> list[dict[str, Any]]:
    prompt = (
        "Extract at most 3 factual claims strictly present in the TEXT below.\n"
        'Return ONLY JSON: {"claims": [{"subject": str, "predicate": str, '
        '"object": str, "location": str|null, "quote": str, "confidence": float}]}.\n'
        'CRITICAL: "quote" MUST be an EXACT verbatim substring copied from TEXT.\n'
        f"TEXT:\n{source_text[:1800]}"
    )
    payload = {
        "model": model,
        "prompt": prompt,
        "format": "json",
        "stream": False,
        "keep_alive": 0,
        "options": {"temperature": 0.0, "num_predict": 320},
    }
    resp = httpx.post(OLLAMA_URL, json=payload, timeout=25.0)
    resp.raise_for_status()
    raw = str((resp.json() or {}).get("response") or "{}")
    doc = json.loads(raw)
    items = doc.get("claims") if isinstance(doc, dict) else []
    return [c for c in items if isinstance(c, dict)] if isinstance(items, list) else []


def _extract_deterministic_item(item: dict[str, Any]) -> list[dict[str, Any]]:
    src = str(item.get("source_id") or "")
    title = str(item.get("title") or "").strip()
    summary = str(item.get("summary") or "").strip()
    source_text = f"{title}\n{summary}".strip()
    if len(source_text) < 8:
        return []
    if src == "gdelt_events":
        parts = [p.strip() for p in title.split("|")]
        if len(parts) >= 3:
            raw_claim = {
                "subject": parts[0],
                "predicate": f"cameo:{parts[1]}",
                "object": parts[2],
                "location": parts[3] if len(parts) >= 4 else None,
                "quote": title,
                "confidence": 0.65,
            }
            return filter_verified_claims([raw_claim], source_text)
    if src == "cisa_kev":
        return filter_verified_claims(
            [
                {
                    "subject": title[:80],
                    "predicate": "exploited_vulnerability",
                    "object": summary[:100] or title[:80],
                    "location": None,
                    "quote": title[:180],
                    "confidence": 0.85,
                }
            ],
            source_text,
        )
    if src in ("gdacs", "nasa_eonet", "sec_edgar"):
        return filter_verified_claims(
            [
                {
                    "subject": src,
                    "predicate": "reported_event",
                    "object": title[:120],
                    "location": str(item.get("location") or "") or None,
                    "quote": title[:180],
                    "confidence": 0.72,
                }
            ],
            source_text,
        )
    return []


def _load_bronze_text_hint(bronze: BronzeStore | None, artifact_id: str) -> str:
    if bronze is None or not artifact_id or len(artifact_id) != 64:
        return ""
    try:
        raw, ref = bronze.read(artifact_id)
        if "json" in ref.content_type or "text" in ref.content_type or "csv" in ref.content_type:
            return raw.decode("utf-8", errors="replace")[:20000]
    except Exception:
        return ""
    return ""


_CHOKEPOINT_TERMS = (
    "hormuz",
    "gibraltar",
    "suez",
    "bab el-mandeb",
    "red sea",
    "taiwan",
    "malacca",
    "bosphorus",
    "black sea",
    "baltic",
    "havana",
    "mariel",
    "matanzas",
    "guantanamo",
    "panama",
    "cuba",
    "iran",
    "ukraine",
    "russia",
    "israel",
    "yemen",
    "syria",
    "venezuela",
)
_BOILERPLATE_HAZARD_TERMS = ("wildfire", "forest fire", "brush fire", "prescribed burn", "drought")


def score_extraction_priority(
    item: dict[str, Any], *, hotspot_countries: set[str] | None = None
) -> float:
    """Rank candidate items by intelligence value (never drain wildfire boilerplate first)."""
    src = str(item.get("source_id") or "")
    text = (
        f"{item.get('title') or ''} {item.get('summary') or ''} {item.get('location') or ''}"
    ).lower()
    score = 0.0
    if src == "gdelt_events":
        qc = int(item.get("quad_class") or 0)
        gs = float(item.get("goldstein_scale") or 0.0)
        root_code = str(item.get("event_root_code") or "").strip()
        if qc == 4 or root_code in ("18", "19", "20") or gs <= -7.0:
            score += 45.0
        elif qc == 3 or gs <= -4.0:
            score += 22.0
        else:
            score += 8.0
    elif src == "cisa_kev":
        score += 38.0
    elif src == "sec_edgar":
        score += 20.0
    elif src in ("gdacs", "nasa_eonet"):
        sev = str(item.get("severity") or "").lower()
        score += 18.0 if sev in ("red", "orange", "high", "critical") else 6.0
        if any(bt in text for bt in _BOILERPLATE_HAZARD_TERMS):
            score -= 14.0
    if any(
        t in text
        for t in (
            "ofac",
            "sanction",
            "embargo",
            "missile",
            "airstrike",
            "drone",
            "blockade",
            "cable",
            "pipeline",
        )
    ):
        score += 30.0
    if any(ck in text for ck in _CHOKEPOINT_TERMS):
        score += 25.0
    if hotspot_countries:
        cc = str(item.get("country_iso2") or "").upper()
        if cc and cc in hotspot_countries:
            score += 32.0
    return score


def run_claim_extraction_batch(
    conn: psycopg.Connection[Any],
    *,
    bronze: BronzeStore | None = None,
    max_items: int = 10,
    use_ollama: bool = True,
    as_of_tk: datetime | None = None,
) -> dict[str, int]:
    """Extract and verbatim-verify claims from the highest-priority <= 10 items per cycle."""
    tk = (as_of_tk or datetime.now(UTC)).astimezone(UTC)
    candidates: list[dict[str, Any]] = []
    hotspot_countries: set[str] = set()
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT country_iso2
            FROM hotspots
            WHERE t_k <= %s
              AND level IN ('L2_ELEVATED', 'L3_HIGH', 'L4_UNCORROBORATED', 'L4_CONFIRMED')
              AND country_iso2 IS NOT NULL
            """,
            (tk,),
        )
        hotspot_countries = {str(r[0]).upper() for r in cur.fetchall() if r[0]}

        # 1. Pull recent GDELT conflict/kinetic candidates
        cur.execute(
            """
            SELECT source_id, summary, payload, event_time, artifact_id, severity
            FROM events
            WHERE ingested_at <= %s AND source_id = 'gdelt_events'
              AND event_type = 'conflict_event'
            ORDER BY event_time DESC, COALESCE(severity, 0) DESC
            LIMIT 40
            """,
            (tk,),
        )
        for r in cur.fetchall():
            pl = r[2] or {}
            candidates.append(
                {
                    "source_id": str(r[0]),
                    "title": str(r[1] or ""),
                    "summary": str(pl.get("action_geo_fullname") or ""),
                    "location": str(pl.get("action_geo_fullname") or ""),
                    "country_iso2": str(pl.get("action_geo_country") or "").upper(),
                    "quad_class": pl.get("quad_class"),
                    "goldstein_scale": pl.get("goldstein_scale"),
                    "event_root_code": pl.get("event_root_code"),
                    "severity": r[5],
                    "event_time": r[3],
                    "artifact_id": str(r[4] or "").strip(),
                }
            )

        # 2. Pull recent CISA KEV, SEC filings, and non-trivial GDACS/EONET feed_items
        cur.execute(
            """
            SELECT source_id, title, summary, source_event_time, artifact_id, severity
            FROM feed_items
            WHERE ingested_at <= %s
              AND source_id IN ('cisa_kev', 'sec_edgar', 'gdacs', 'nasa_eonet')
            ORDER BY source_event_time DESC NULLS LAST, ingested_at DESC
            LIMIT 40
            """,
            (tk,),
        )
        for r in cur.fetchall():
            candidates.append(
                {
                    "source_id": str(r[0]),
                    "title": str(r[1] or ""),
                    "summary": str(r[2] or ""),
                    "severity": r[5],
                    "event_time": r[3],
                    "artifact_id": str(r[4] or "").strip(),
                }
            )

    # Deduplicate by title and rank strictly by intelligence priority
    seen_titles: set[str] = set()
    unique_cands: list[dict[str, Any]] = []
    for c in candidates:
        tk_low = str(c["title"]).strip().lower()
        if not tk_low or tk_low in seen_titles:
            continue
        seen_titles.add(tk_low)
        c["_priority"] = score_extraction_priority(c, hotspot_countries=hotspot_countries)
        unique_cands.append(c)
    unique_cands.sort(key=lambda x: float(x["_priority"]), reverse=True)
    items = unique_cands[:max_items]

    stats = {"items": len(items), "verified_claims": 0, "ollama_used": 0, "fallback_used": 0}
    ollama_available = False
    if use_ollama:
        try:
            r = httpx.get("http://127.0.0.1:11434/api/tags", timeout=1.5)
            ollama_available = r.status_code == 200
        except Exception:
            ollama_available = False

    with _gpu_mutex() as got_gpu:
        rows_to_insert: list[tuple[Any, ...]] = []
        for item in items:
            src_text = f"{item['title']}\n{item['summary']}".strip()
            bronze_txt = _load_bronze_text_hint(bronze, item["artifact_id"])
            verify_corpus = (
                bronze_txt if bronze_txt and item["title"][:24] in bronze_txt else src_text
            )
            verified: list[dict[str, Any]] = []
            extractor = "deterministic:cameo"
            # Route pipe-delimited GDELT rows strictly to deterministic:cameo;
            # reserve Ollama for genuine prose sources (CISA KEV, SEC, GDACS, EONET)
            # and the Situation Verdict Engine.
            is_gdelt_pipe = (
                item["source_id"] == "gdelt_events" and "|" in str(item.get("title") or "")
            )
            if ollama_available and got_gpu and len(src_text) >= 20 and not is_gdelt_pipe:
                try:
                    raw_claims = _call_ollama_extract(src_text)
                    verified = filter_verified_claims(raw_claims, verify_corpus)
                    if verified:
                        extractor = f"ollama:{OLLAMA_MODEL}"
                        stats["ollama_used"] += 1
                except Exception:
                    verified = []
            if not verified:
                verified = _extract_deterministic_item(item)
                # Ensure quote is verified against our real record corpus
                verified = filter_verified_claims(verified, verify_corpus)
                if verified:
                    stats["fallback_used"] += 1

            for cl in verified:
                lk_raw = f"{item['artifact_id']}|{cl['subject']}|{cl['predicate']}|{cl['object']}"
                lk = hashlib.sha256(lk_raw.encode("utf-8")).hexdigest()[:32]
                et = item.get("event_time") or tk
                rows_to_insert.append(
                    (
                        lk,
                        tk,
                        et,
                        item["artifact_id"],
                        item["source_id"],
                        extractor,
                        cl["subject"],
                        cl["predicate"],
                        cl["object"],
                        cl.get("location"),
                        et,
                        cl["quote"],
                        True,
                        json.dumps(cl.get("match_locator") or {}),
                        float(cl.get("confidence") or 0.6),
                    )
                )

    if rows_to_insert:
        with conn.transaction(), conn.cursor() as cur:
            for row in rows_to_insert:
                cur.execute(
                    """
                    INSERT INTO extracted_claims (
                        logical_key, t_k, t_v, artifact_id, source_id, extractor,
                        subject, predicate, object, location, event_time, quote,
                        quote_verified, match_locator, confidence
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s, %s,
                        %s, %s::jsonb, %s
                    )
                    ON CONFLICT (logical_key, t_k) DO NOTHING
                    """,
                    row,
                )
                stats["verified_claims"] += cur.rowcount
    return stats
