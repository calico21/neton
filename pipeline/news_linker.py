"""Deterministic, strictly bitemporal cross-domain news/event/entity relationship engine.

Zero LLMs, zero generic `RELATED_TO` edges, zero mock data.
Every link carries explicit `match_method`, `confidence`, `evidence`, and Bronze `artifact_id`.

Usage:
    .venv/bin/python -m pipeline.news_linker --summary
"""

from __future__ import annotations

import argparse
import math
import os
import re
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import h3
import numpy as np
import psycopg
from psycopg.rows import dict_row
from scipy.sparse import csr_matrix

from lake.silver import SilverStore

DEFAULT_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"

# Deterministic strategic chokepoint gazetteer (real WGS-84 coordinates).
CHOKEPOINTS: tuple[dict[str, Any], ...] = (
    {"id": "gibraltar", "name": "Strait of Gibraltar", "lat": 35.98, "lon": -5.50,
     "aliases": ("strait of gibraltar", "gibraltar", "algeciras", "tangier med", "ceuta")},
    {"id": "hormuz", "name": "Strait of Hormuz", "lat": 26.57, "lon": 56.25,
     "aliases": ("strait of hormuz", "hormuz")},
    {"id": "suez", "name": "Suez Canal", "lat": 30.58, "lon": 32.33,
     "aliases": ("suez canal", "suez")},
    {"id": "bab_el_mandeb", "name": "Bab el-Mandeb Strait", "lat": 12.58, "lon": 43.33,
     "aliases": ("bab el-mandeb", "bab-el-mandeb", "red sea")},
    {"id": "bosporus", "name": "Bosporus Strait", "lat": 41.12, "lon": 29.07,
     "aliases": ("bosporus", "bosphorus", "dardanelles")},
    {"id": "malacca", "name": "Malacca Strait", "lat": 2.50, "lon": 101.20,
     "aliases": ("malacca strait", "strait of malacca")},
    {"id": "panama", "name": "Panama Canal", "lat": 9.08, "lon": -79.68,
     "aliases": ("panama canal",)},
    {"id": "taiwan_strait", "name": "Taiwan Strait", "lat": 24.50, "lon": 119.50,
     "aliases": ("taiwan strait",)},
    {"id": "black_sea", "name": "Black Sea", "lat": 43.30, "lon": 34.00,
     "aliases": ("black sea", "kerch strait")},
    {"id": "baltic", "name": "Baltic Sea", "lat": 58.60, "lon": 20.50,
     "aliases": ("baltic sea", "baltic", "gulf of finland")},
    {"id": "english_channel", "name": "English Channel", "lat": 50.45, "lon": -0.50,
     "aliases": ("english channel", "dover strait")},
    {"id": "south_china_sea", "name": "South China Sea", "lat": 14.50, "lon": 114.50,
     "aliases": ("south china sea", "east china sea")},
    {"id": "florida_strait", "name": "Florida Strait", "lat": 24.00, "lon": -81.00,
     "aliases": ("florida strait", "straits of florida", "key west", "nas key west", "macdill")},
    {"id": "havana_corridor", "name": "Havana-Mariel-Matanzas Corridor",
     "lat": 23.09, "lon": -82.35,
     "aliases": (
         "port of havana", "havana", "la habana", "mariel", "matanzas",
         "santa cruz del norte", "san antonio de los baños", "alba-1", "arimao",
         "mufh", "czib-2026-10", "mv grace",
     )},
    {"id": "guantanamo", "name": "Guantánamo Bay", "lat": 19.92, "lon": -75.16,
     "aliases": (
         "guantanamo", "guantánamo", "guantanamo bay", "felton",
         "santiago de cuba", "camaguey", "camagüey", "playa covarrubias",
     )},
    {"id": "windward_passage", "name": "Windward Passage", "lat": 19.95, "lon": -73.81,
     "aliases": ("windward passage", "port of haina", "haina", "yucatan channel",
                 "old bahama channel")},
)

COUNTRIES: tuple[dict[str, Any], ...] = (
    {"code": "ES", "name": "Spain", "aliases": ("spain", "spanish")},
    {"code": "MA", "name": "Morocco", "aliases": ("morocco", "moroccan")},
    {"code": "PT", "name": "Portugal", "aliases": ("portugal", "portuguese")},
    {"code": "GI", "name": "Gibraltar", "aliases": ("gibraltar",)},
    {"code": "GB", "name": "United Kingdom", "aliases": ("united kingdom", "britain", "british")},
    {"code": "UA", "name": "Ukraine", "aliases": ("ukraine", "ukrainian")},
    {"code": "RU", "name": "Russia", "aliases": ("russia", "russian")},
    {"code": "IR", "name": "Iran", "aliases": ("iran", "iranian")},
    {"code": "TW", "name": "Taiwan", "aliases": ("taiwan", "taiwanese")},
    {"code": "CN", "name": "China", "aliases": ("china", "chinese")},
    {"code": "EG", "name": "Egypt", "aliases": ("egypt", "egyptian")},
    {"code": "AU", "name": "Australia", "aliases": ("australia", "australian")},
    {"code": "ID", "name": "Indonesia", "aliases": ("indonesia", "indonesian")},
    {"code": "US", "name": "United States", "aliases": ("united states", "texas", "california", "alaska", "florida", "new jersey", "wyoming")},
    {"code": "GH", "name": "Ghana", "aliases": ("ghana",)},
    {"code": "SD", "name": "South Sudan", "aliases": ("south sudan",)},
    {"code": "CF", "name": "Central African Republic", "aliases": ("central african republic",)},
    {"code": "CI", "name": "Côte d'Ivoire", "aliases": ("côte d'ivoire", "cote d'ivoire", "ivory coast")},
    {"code": "BF", "name": "Burkina Faso", "aliases": ("burkina faso",)},
    {"code": "FI", "name": "Finland", "aliases": ("finland", "finnish")},
    {"code": "NL", "name": "Netherlands", "aliases": ("netherlands", "dutch")},
    {"code": "DE", "name": "Germany", "aliases": ("germany", "german")},
    {"code": "FR", "name": "France", "aliases": ("france", "french")},
    {"code": "CU", "name": "Cuba", "aliases": ("cuba", "cuban", "gaesa", "cubametales", "bruno rodriguez")},
    {"code": "VE", "name": "Venezuela", "aliases": ("venezuela", "venezuelan", "pdvsa")},
    {"code": "MX", "name": "Mexico", "aliases": ("mexico", "mexican")},
    {"code": "DO", "name": "Dominican Republic", "aliases": ("dominican republic", "santo domingo")},
    {"code": "HT", "name": "Haiti", "aliases": ("haiti", "haitian")},
    {"code": "JM", "name": "Jamaica", "aliases": ("jamaica", "jamaican")},
    {"code": "BS", "name": "Bahamas", "aliases": ("bahamas",)},
)

COUNTRY_TOKENS: frozenset[str] = frozenset(
    tok.lower()
    for c in COUNTRIES
    for tok in (c["name"], *c["aliases"])
)

# Stopwords that must NEVER trigger standalone alias matching.
NOISE_TERMS: frozenset[str] = frozenset(
    {
        "port", "ports", "north", "south", "east", "west", "central", "bank",
        "energy", "group", "union", "united", "national", "global", "city",
        "river", "sea", "bay", "strait", "island", "alpha", "beta", "delta",
        "server", "platform", "system", "systems", "backup", "cloud", "data",
        "corp", "inc", "ltd", "llc", "limited", "holding", "holdings", "company",
        "minist", "minister", "chief", "fire", "storm", "warning", "watch",
        "notice", "alert", "green", "orange", "red", "yellow", "blue", "open",
        "core", "base", "line", "star", "link", "news", "map", "area", "zone",
        "terminal", "airport", "station", "plant", "power", "water", "land",
        "canal", "channel", "gulf", "cape", "mount", "lake", "high", "low",
        "new", "old", "big", "pro", "max", "air", "gas", "oil", "pet", "eco",
        "eastern", "western", "northern", "southern", "pacific", "atlantic",
        "coastal", "metro", "first", "second", "royal", "state", "federal",
        "american", "european", "asian", "african", "international", "general",
        "advanced", "micro", "standard", "public", "joint", "stock",
        "commercial", "industrial", "financial", "digital", "marine", "shipping",
        "trading", "investment", "tech", "technology", "technologies",
        "ai", "os", "id", "us", "uk", "eu", "un", "it", "in", "on", "at", "to",
        "is", "or", "as", "an", "no", "go", "up", "by", "of", "ex", "nv", "bv",
        "sa", "ag", "se", "co", "plc", "isc", "and", "the", "for", "with",
    }
)

TOKEN_RE = re.compile(r"[a-z0-9][a-z0-9_-]{1,}")
STOP_TOKENS: frozenset[str] = frozenset(
    {
        "the", "and", "for", "with", "from", "that", "this", "into", "over",
        "under", "after", "before", "about", "until", "issued", "near", "utc",
        "est", "pst", "mst", "akst", "cst", "contains", "improper", "missing",
        "vulnerability", "used", "notice", "early", "vendor", "filed", "filing",
        "stored", "raw", "snapshot", "bronze", "non", "commercial", "tos",
        "sec", "edgar", "cik", "accession", "january", "february", "march",
        "april", "may", "june", "july", "august", "september", "october",
        "november", "december", "2026", "2027", "pm", "am", "at", "by", "in",
        "on", "of", "to", "is", "are", "was", "be", "an", "as", "or", "has",
    }
)


def _iso(dt: datetime | None) -> str | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat()
    return dt.astimezone(UTC).isoformat()


def _haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    r = 6371.0088
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2.0 * r * math.asin(min(1.0, math.sqrt(a)))


def _word_boundary_pattern(term: str, *, case_sensitive: bool = False) -> re.Pattern[str]:
    flags = 0 if case_sensitive else re.IGNORECASE
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(term)}(?![A-Za-z0-9])", flags)


@dataclass
class CompiledAlias:
    term: str
    pattern: re.Pattern[str]
    target_id: str
    target_kind: str  # "entity" | "chokepoint" | "country"
    label: str
    sublabel: str
    match_method: str  # "hard_id" | "alias_exact"
    confidence: float
    lat: float | None = None
    lon: float | None = None
    artifact_id: str | None = None
    entity_type: str | None = None


@dataclass
class TextItem:
    id: str
    kind: str  # "feed_item" | "event" | "advisory"
    source_id: str
    domain: str
    title: str
    text: str
    event_time: datetime
    ingested_at: datetime
    artifact_id: str | None = None
    lat: float | None = None
    lon: float | None = None
    geo_precision: str = "none"
    severity: str = "info"
    meta: dict[str, Any] = field(default_factory=dict)


@dataclass
class LinkResult:
    nodes: list[dict[str, Any]]
    edges: list[dict[str, Any]]
    stats: dict[str, Any]
    clusters: list[dict[str, Any]]
    item_annotations: dict[str, dict[str, Any]]


def compile_entity_matcher(
    entities: list[dict[str, Any]],
    *,
    tickers: dict[str, str] | None = None,
) -> list[CompiledAlias]:
    """Compile word-boundary patterns for entities, hard IDs, chokepoints & countries."""
    aliases: list[CompiledAlias] = []
    seen: set[tuple[str, str]] = set()

    def _add(entry: CompiledAlias) -> None:
        key = (entry.term.lower(), entry.target_id)
        if key in seen:
            return
        seen.add(key)
        aliases.append(entry)

    # 1. Strategic chokepoints
    for cp in CHOKEPOINTS:
        tid = f"chokepoint:{cp['id']}"
        for raw_alias in cp["aliases"]:
            _add(
                CompiledAlias(
                    term=raw_alias,
                    pattern=_word_boundary_pattern(raw_alias),
                    target_id=tid,
                    target_kind="chokepoint",
                    label=cp["name"],
                    sublabel="Strategic Chokepoint",
                    match_method="alias_exact",
                    confidence=0.92,
                    lat=float(cp["lat"]),
                    lon=float(cp["lon"]),
                )
            )

    # 2. Countries
    for ct in COUNTRIES:
        tid = f"country:{ct['code']}"
        for raw_alias in ct["aliases"]:
            _add(
                CompiledAlias(
                    term=raw_alias,
                    pattern=_word_boundary_pattern(raw_alias),
                    target_id=tid,
                    target_kind="country",
                    label=ct["name"],
                    sublabel=f"ISO {ct['code']}",
                    match_method="alias_exact",
                    confidence=0.88,
                )
            )

    # 3. Canonical entities & hard identifiers
    for ent in entities:
        eid = str(ent["entity_id"])
        etype = str(ent.get("entity_type") or "entity")
        cname = str(ent.get("canonical_name") or ent.get("name") or "").strip()
        if not cname:
            continue
        nid = f"company:{eid}" if etype == "company" else f"entity:{eid}"
        lat = float(ent["lat"]) if ent.get("lat") is not None else None
        lon = float(ent["lon"]) if ent.get("lon") is not None else None
        art = str(ent["artifact_id"]).strip() if ent.get("artifact_id") else None
        def _add_ent(
            term: str,
            method: str,
            conf: float,
            *,
            case_sensitive: bool = False,
            _nid: str = nid,
            _cname: str = cname,
            _etype: str = etype,
            _lat: float | None = lat,
            _lon: float | None = lon,
            _art: str | None = art,
        ) -> None:
            _add(
                CompiledAlias(
                    term=term,
                    pattern=_word_boundary_pattern(term, case_sensitive=case_sensitive),
                    target_id=_nid,
                    target_kind="entity",
                    label=_cname,
                    sublabel=_etype,
                    match_method=method,
                    confidence=conf,
                    lat=_lat,
                    lon=_lon,
                    artifact_id=_art,
                    entity_type=_etype,
                )
            )

        # Exact hard identifiers (CIK, LEI, IMO, MMSI, ICAO24, TICKER)
        for ident in ent.get("identifiers") or []:
            scheme = str(ident.get("scheme") or "").upper()
            val = str(ident.get("value") or "").strip()
            if not val:
                continue
            if scheme in ("CIK", "LEI", "IMO", "MMSI", "ICAO24", "OFAC_ID") and len(val) >= 5:
                _add_ent(val, "hard_id", 0.98)
            elif scheme == "TICKER" and 2 <= len(val) <= 6 and val.upper() not in NOISE_TERMS:
                # Case-sensitive word boundary for tickers prevents "am" / "or" / "mu" false hits.
                _add_ent(val.upper(), "hard_id", 0.94, case_sensitive=True)

        # Canonical entity name (reject noisy/short/numbered names like "Port 1")
        clean_name = re.sub(r"\s+", " ", cname).strip()
        if (
            len(clean_name) >= 5
            and clean_name.lower() not in NOISE_TERMS
            and not re.fullmatch(r"[A-Za-z]+\s+\d+", clean_name)
        ):
            _add_ent(
                clean_name,
                "alias_exact",
                0.86 if etype in ("company", "port", "airport", "refinery", "chokepoint") else 0.78,
            )

        # Corporate brand token ONLY for tracked public/SEC companies (avoids bank adjectives like "Eastern").
        attrs = ent.get("attributes") or {}
        if etype == "company" and (attrs.get("source_id") == "sec_edgar" or attrs.get("ticker")):
            toks = [
                t
                for t in clean_name.split()
                if t.lower() not in NOISE_TERMS
                and t.lower() not in COUNTRY_TOKENS
                and len(t) >= 4
            ]
            if toks:
                _add_ent(toks[0], "alias_exact", 0.84)

    if tickers:
        for tkr, entity_id in tickers.items():
            tu = tkr.strip().upper()
            if len(tu) >= 2 and tu not in NOISE_TERMS:
                _add(
                    CompiledAlias(
                        term=tu,
                        pattern=_word_boundary_pattern(tu, case_sensitive=True),
                        target_id=f"company:{entity_id}",
                        target_kind="entity",
                        label=tu,
                        sublabel="ticker",
                        match_method="hard_id",
                        confidence=0.94,
                        entity_type="company",
                    )
                )

    # Prefer longer, higher-confidence aliases first.
    aliases.sort(key=lambda a: (a.match_method != "hard_id", -len(a.term)))
    return aliases


def match_mentions(
    text: str,
    matcher: list[CompiledAlias],
    *,
    max_per_kind: int = 4,
) -> list[CompiledAlias]:
    """Match strict word-boundary mentions in text with no substring collisions."""
    if not text:
        return []
    hits: list[CompiledAlias] = []
    seen_targets: set[str] = set()
    counts_by_kind: dict[str, int] = defaultdict(int)
    for alias in matcher:
        if alias.target_id in seen_targets:
            continue
        if counts_by_kind[alias.target_kind] >= max_per_kind:
            continue
        if alias.pattern.search(text):
            seen_targets.add(alias.target_id)
            counts_by_kind[alias.target_kind] += 1
            hits.append(alias)
    return hits


def _tokenize_for_tfidf(text: str) -> list[str]:
    low = text.lower()
    raw = TOKEN_RE.findall(low)
    toks = [t for t in raw if t not in STOP_TOKENS and not t.isdigit()]
    # Include adjacent bigrams for tighter anti-echo clustering of headlines/wire rewrites
    bigrams = [f"{toks[i]}_{toks[i + 1]}" for i in range(len(toks) - 1)]
    return toks + bigrams


def build_story_clusters(
    items: list[TextItem],
    *,
    window_hours: float = 48.0,
    cosine_threshold: float = 0.48,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Group near-duplicate / related stories within `window_hours` via sparse TF-IDF cosine.

    Tracks `unique_source_count` honestly so single-source echoes collapse rather than
    masquerading as independent corroboration.
    """
    n = len(items)
    if n < 2:
        return [], []

    # Build sparse TF-IDF CSR matrix using stdlib + scipy.sparse (no sklearn needed)
    vocab: dict[str, int] = {}
    doc_tf: list[dict[int, float]] = []
    df: dict[int, int] = defaultdict(int)
    for it in items:
        toks = _tokenize_for_tfidf(f"{it.title} {it.text}")
        counts: dict[int, float] = defaultdict(float)
        for tok in toks:
            idx = vocab.get(tok)
            if idx is None:
                idx = len(vocab)
                vocab[tok] = idx
            counts[idx] += 1.0
        for idx in counts:
            df[idx] += 1
        doc_tf.append(counts)

    if not vocab:
        return [], []

    rows_i: list[int] = []
    cols_j: list[int] = []
    vals: list[float] = []
    idf = {idx: math.log((1.0 + n) / (1.0 + c)) + 1.0 for idx, c in df.items()}
    for i, counts in enumerate(doc_tf):
        if not counts:
            continue
        norm_sq = 0.0
        weighted: list[tuple[int, float]] = []
        for idx, tf in counts.items():
            w = (1.0 + math.log(tf)) * idf[idx]
            weighted.append((idx, w))
            norm_sq += w * w
        norm = math.sqrt(norm_sq) or 1.0
        for idx, w in weighted:
            rows_i.append(i)
            cols_j.append(idx)
            vals.append(w / norm)

    mat = csr_matrix((np.array(vals, dtype=np.float32), (rows_i, cols_j)), shape=(n, len(vocab)))
    sim = (mat @ mat.T).tocoo()

    max_sec = window_hours * 3600.0
    pair_edges: list[dict[str, Any]] = []
    parent = list(range(n))

    def find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    def union(a: int, b: int) -> None:
        ra, rb = find(a), find(b)
        if ra != rb:
            parent[rb] = ra

    seen_pairs: set[tuple[int, int]] = set()
    for i, j, score_f in zip(sim.row, sim.col, sim.data, strict=True):
        ii, jj = int(i), int(j)
        if ii >= jj:
            continue
        score = float(score_f)
        if score < cosine_threshold:
            continue
        a, b = items[ii], items[jj]
        dt_sec = abs((a.event_time - b.event_time).total_seconds())
        if dt_sec > max_sec:
            continue
        pair_key = (ii, jj)
        if pair_key in seen_pairs:
            continue
        seen_pairs.add(pair_key)
        union(ii, jj)
        cross_source = a.source_id != b.source_id
        relation = "CORROBORATES" if cross_source else "SAME_STORY_CLUSTER"
        pair_edges.append(
            {
                "id": f"{a.id}|{relation}|{b.id}",
                "source": a.id,
                "target": b.id,
                "relation": relation,
                "group": "news_web",
                "score": round(score, 3),
                "confidence": round(min(0.95, score + (0.08 if cross_source else 0.0)), 3),
                "match_method": "tfidf_cluster",
                "artifact_id": a.artifact_id or b.artifact_id,
                "evidence": {
                    "cosine": round(score, 3),
                    "delta_hours": round(dt_sec / 3600.0, 2),
                    "cross_source": cross_source,
                    "sources": sorted({a.source_id, b.source_id}),
                },
            }
        )

    groups: dict[int, list[int]] = defaultdict(list)
    for idx in range(n):
        groups[find(idx)].append(idx)

    clusters: list[dict[str, Any]] = []
    for root, members in groups.items():
        if len(members) < 2:
            continue
        member_items = [items[m] for m in members]
        sources = sorted({m.source_id for m in member_items})
        rep = sorted(member_items, key=lambda x: x.event_time, reverse=True)[0]
        clusters.append(
            {
                "cluster_id": f"story:{root}:{rep.source_id}",
                "title": rep.title[:100],
                "member_ids": [m.id for m in member_items],
                "member_count": len(member_items),
                "independent_sources": sources,
                "unique_source_count": len(sources),
                "echo_only": len(sources) == 1,
                "latest_time": _iso(rep.event_time),
            }
        )

    clusters.sort(key=lambda c: (-c["unique_source_count"], -c["member_count"]))
    return clusters, pair_edges


def find_spatiotemporal_links(
    geo_items: list[TextItem],
    targets: list[dict[str, Any]],
    *,
    max_hours: float = 48.0,
    h3_res: int = 4,
    k_ring: int = 1,
    max_edges_per_item: int = 3,
) -> list[dict[str, Any]]:
    """Link geolocated news/events to nearby physical records via H3 k-ring + `Δt <= 48h`.

    Blocks fine-resolution joins on `country` or `centroid_fallback` geocodes.
    """
    fine_precisions = {"point", "exact", "port", "airport", "facility", "street", "city", "admin2"}
    targets_by_cell: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for tgt in targets:
        lat, lon = tgt.get("lat"), tgt.get("lon")
        if lat is None or lon is None:
            continue
        gp = str(tgt.get("geo_precision") or "point").lower()
        if gp in ("country", "centroid_fallback"):
            continue
        cell = h3.latlng_to_cell(float(lat), float(lon), h3_res)
        targets_by_cell[cell].append(tgt)

    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    max_sec = max_hours * 3600.0

    for it in geo_items:
        if it.lat is None or it.lon is None:
            continue
        if it.geo_precision.lower() not in fine_precisions:
            continue
        origin = h3.latlng_to_cell(it.lat, it.lon, h3_res)
        ring = h3.grid_disk(origin, k_ring)
        candidates: list[tuple[float, float | None, dict[str, Any]]] = []
        for cell in ring:
            for tgt in targets_by_cell.get(cell, ()):
                tid = str(tgt["id"])
                if tid == it.id or (it.id, tid) in seen or (tid, it.id) in seen:
                    continue
                t_dt = tgt.get("event_time")
                dt_h: float | None = None
                if isinstance(t_dt, datetime):
                    dt_sec = abs((it.event_time - t_dt).total_seconds())
                    if dt_sec > max_sec:
                        continue
                    dt_h = round(dt_sec / 3600.0, 2)
                dist_km = _haversine_km(it.lat, it.lon, float(tgt["lat"]), float(tgt["lon"]))
                if dist_km > 120.0:
                    continue
                candidates.append((dist_km, dt_h, tgt))

        # Prioritize cross-domain / physical-infrastructure targets over same-source echoes.
        candidates.sort(
            key=lambda x: (
                1 if str(x[2].get("kind") or "") == str(it.meta.get("event_type") or "") else 0,
                x[0],
                x[1] or 0.0,
            )
        )
        for dist_km, dt_h, tgt in candidates[:max_edges_per_item]:
            tid = str(tgt["id"])
            seen.add((it.id, tid))
            conf = round(max(0.45, min(0.92, 0.92 - (dist_km / 220.0))), 3)
            out.append(
                {
                    "id": f"{it.id}|SPATIOTEMPORAL_NEAR|{tid}",
                    "source": it.id,
                    "target": tid,
                    "relation": "SPATIOTEMPORAL_NEAR",
                    "group": "geo_cooc",
                    "score": conf,
                    "confidence": conf,
                    "match_method": "h3_temporal_join",
                    "artifact_id": it.artifact_id or tgt.get("artifact_id"),
                    "evidence": {
                        "h3_res": h3_res,
                        "h3_cell": origin,
                        "distance_km": round(dist_km, 2),
                        "delta_hours": dt_h,
                        "src_precision": it.geo_precision,
                        "dst_kind": tgt.get("kind"),
                    },
                }
            )
    return out


def build_bitemporal_news_graph(
    conn: psycopg.Connection[Any],
    *,
    t_v: datetime,
    t_k: datetime,
    aoi_id: str | None = None,
    min_confidence: float = 0.45,
    silver: SilverStore | None = None,
) -> LinkResult:
    """Build strictly bitemporal deterministic news/event/advisory/entity link web."""
    nodes_by_id: dict[str, dict[str, Any]] = {}
    edges: list[dict[str, Any]] = []
    edge_seen: set[str] = set()
    pair_seen: set[tuple[str, str]] = set()
    annotations: dict[str, dict[str, Any]] = defaultdict(
        lambda: {"linked_entities": [], "chokepoints": [], "countries": [], "cluster_size": 1, "unique_sources": 1}
    )

    def _add_node(node: dict[str, Any]) -> None:
        nid = str(node["id"])
        if nid not in nodes_by_id:
            nodes_by_id[nid] = node

    def _add_edge(edge: dict[str, Any]) -> None:
        if edge["confidence"] < min_confidence:
            return
        if edge["source"] == edge["target"]:
            return
        if edge["source"] not in nodes_by_id or edge["target"] not in nodes_by_id:
            return
        pair = (str(edge["source"]), str(edge["target"]))
        if pair in pair_seen:
            return
        ek = str(edge["id"])
        if ek in edge_seen:
            return
        pair_seen.add(pair)
        edge_seen.add(ek)
        edges.append(edge)

    with conn.cursor(row_factory=dict_row) as cur:
        # 1. Load entities + identifiers (strictly created_at/ingested_at <= t_k)
        cur.execute(
            """
            SELECT e.entity_id, e.entity_type, e.canonical_name, e.aoi_id,
                   e.lat, e.lon, e.geo_precision, e.attributes, e.source_artifact_id,
                   COALESCE(
                       jsonb_agg(DISTINCT jsonb_build_object(
                           'scheme', ei.id_scheme, 'value', ei.id_value
                       )) FILTER (WHERE ei.id_scheme IS NOT NULL),
                       '[]'::jsonb
                   ) AS identifiers
            FROM entities e
            LEFT JOIN entity_identifiers ei
              ON ei.entity_id = e.entity_id AND ei.ingested_at <= %s
            WHERE e.created_at <= %s
              AND e.entity_type IN (
                  'company', 'port', 'airport', 'refinery', 'chokepoint',
                  'power_plant', 'substation', 'landing_point', 'organization'
              )
            GROUP BY e.entity_id
            """,
            (t_k, t_k),
        )
        ent_rows = [
            {
                "entity_id": str(r["entity_id"]),
                "entity_type": r["entity_type"],
                "canonical_name": r["canonical_name"],
                "aoi_id": r["aoi_id"],
                "lat": r["lat"],
                "lon": r["lon"],
                "geo_precision": r["geo_precision"] or "point",
                "attributes": r["attributes"] or {},
                "artifact_id": str(r["source_artifact_id"]).strip() if r["source_artifact_id"] else None,
                "identifiers": list(r["identifiers"] or []),
            }
            for r in cur.fetchall()
        ]
        # Prefer key strategic entities (skip huge bulk un-geocoded SDN orgs for regex speed)
        matcher_entities = [
            e
            for e in ent_rows
            if e["entity_type"] in ("company", "port", "airport", "refinery", "chokepoint")
            or (e["entity_type"] == "organization" and not e["attributes"].get("sanctioned"))
        ]
        matcher = compile_entity_matcher(matcher_entities)

        # 2. Load feed_items (strictly ingested_at <= t_k AND source_event_time <= t_v)
        cur.execute(
            """
            SELECT logical_key, source_id, domain, severity, title, summary, url,
                   tags, related_entity_ids, source_event_time, metadata, artifact_id, ingested_at
            FROM feed_items
            WHERE ingested_at <= %s AND source_event_time <= %s
            ORDER BY source_event_time DESC
            LIMIT 250
            """,
            (t_k, t_v),
        )
        feed_rows = cur.fetchall()

        # 3. Load latest active events (distinct-on before retract drop!)
        cur.execute(
            """
            WITH latest_events AS (
                SELECT DISTINCT ON (e.logical_key) e.*
                FROM events e
                WHERE e.ingested_at <= %s
                ORDER BY e.logical_key, e.ingested_at DESC, e.revision_no DESC, e.id DESC
            )
            SELECT id, logical_key, source_id, event_type, summary, event_time,
                   lat, lon, geo_precision, aoi_id, severity, artifact_id, ingested_at
            FROM latest_events
            WHERE record_kind <> 'retract'
              AND event_time <= %s
              AND (%s::text IS NULL OR aoi_id = %s::text OR aoi_id IS NULL)
            ORDER BY event_time DESC
            LIMIT 160
            """,
            (t_k, t_v, aoi_id, aoi_id),
        )
        event_rows = cur.fetchall()

        # 4. Load cyber advisories (strictly ingested_at <= t_k AND date_added <= t_v)
        cur.execute(
            """
            SELECT advisory_id, title, vendor, product, date_added,
                   ransomware_use, artifact_id, ingested_at
            FROM cyber_advisories
            WHERE ingested_at <= %s
              AND (date_added IS NULL OR date_added <= %s::date)
            ORDER BY date_added DESC NULLS LAST
            LIMIT 40
            """,
            (t_k, t_v),
        )
        kev_rows = cur.fetchall()

        # 5. Load corporate edges for supply-chain lookups
        cur.execute(
            """
            SELECT src_entity_id, label_value, relation_type, artifact_id
            FROM corporate_edges
            WHERE ingested_at <= %s
            """,
            (t_k,),
        )
        corp_by_entity = {str(r["src_entity_id"]): dict(r) for r in cur.fetchall()}

    # Build TextItems
    text_items: list[TextItem] = []
    feed_ent_map: dict[str, list[str]] = {}
    for fr in feed_rows:
        fid = f"feed:{fr['logical_key']}"
        title = str(fr["title"] or "")
        summary = str(fr["summary"] or "")
        tags_txt = " ".join(str(t) for t in (fr["tags"] or []))
        art_id = str(fr["artifact_id"]).strip() if fr["artifact_id"] else None
        ev_time = fr["source_event_time"]
        if ev_time.tzinfo is None:
            ev_time = ev_time.replace(tzinfo=UTC)
        item = TextItem(
            id=fid,
            kind="feed_item",
            source_id=str(fr["source_id"]),
            domain=str(fr["domain"]),
            title=title,
            text=f"{summary} {tags_txt}".strip(),
            event_time=ev_time,
            ingested_at=fr["ingested_at"],
            artifact_id=art_id,
            severity=str(fr["severity"] or "info"),
            meta={"logical_key": fr["logical_key"], "source_id": fr["source_id"], "url": fr["url"]},
        )
        text_items.append(item)
        feed_ent_map[fid] = [str(u) for u in (fr["related_entity_ids"] or [])]

    geo_event_items: list[TextItem] = []
    for er in event_rows:
        eid = f"event:{er['id']}"
        ev_time = er["event_time"]
        if ev_time.tzinfo is None:
            ev_time = ev_time.replace(tzinfo=UTC)
        item = TextItem(
            id=eid,
            kind="event",
            source_id=str(er["source_id"]),
            domain="earth" if er["source_id"] in ("usgs_eq", "ign_eq", "gdacs", "nasa_eonet", "safecast") else "geopolitics",
            title=str(er["summary"] or er["logical_key"]),
            text=str(er["event_type"] or ""),
            event_time=ev_time,
            ingested_at=er["ingested_at"],
            artifact_id=str(er["artifact_id"]).strip() if er["artifact_id"] else None,
            lat=float(er["lat"]) if er["lat"] is not None else None,
            lon=float(er["lon"]) if er["lon"] is not None else None,
            geo_precision=str(er["geo_precision"] or "point"),
            severity="high" if (er["severity"] or 0) >= 60 else "medium",
            meta={
                "event_id": str(er["id"]),
                "logical_key": er["logical_key"],
                "source_id": er["source_id"],
                "event_type": er["event_type"],
                "event_time": _iso(ev_time),
                "geo_precision": er["geo_precision"],
            },
        )
        text_items.append(item)
        if item.lat is not None and item.lon is not None:
            geo_event_items.append(item)

    # A. Match entities, chokepoints, countries & supply-chain exposure
    linked_source_ids: set[str] = set()
    for it in text_items:
        # Skip low-signal bulk weather watches if no strategic match unless clustered
        mentions = match_mentions(f"{it.title} {it.text}", matcher, max_per_kind=3)
        # Ensure direct SEC EDGAR related_entity_ids emit SUPPLY_CHAIN_EXPOSURE
        direct_cids = feed_ent_map.get(it.id, [])
        if not mentions and not direct_cids:
            continue

        linked_source_ids.add(it.id)
        _add_node(
            {
                "id": it.id,
                "kind": "filing" if it.source_id == "sec_edgar" else ("event" if it.kind == "event" else "feed_item"),
                "group": "news_web",
                "label": it.title[:48],
                "sublabel": f"{it.source_id} · {it.domain}",
                "severity": it.severity,
                "score": None,
                "lat": it.lat,
                "lon": it.lon,
                "suppressed_reason": None,
                "artifact_id": it.artifact_id,
                "ingested_at": _iso(it.ingested_at),
                "meta": it.meta,
            }
        )

        # Direct corporate/supply-chain edges (SEC EDGAR filings)
        for cid in direct_cids:
            if cid in corp_by_entity:
                cnode_id = f"company:{cid}"
                cent = next((e for e in ent_rows if e["entity_id"] == cid), None)
                if cent:
                    _add_node(
                        {
                            "id": cnode_id,
                            "kind": "company",
                            "group": "corporate",
                            "label": cent["canonical_name"][:46],
                            "sublabel": "company",
                            "severity": "info",
                            "score": None,
                            "lat": None,
                            "lon": None,
                            "suppressed_reason": None,
                            "artifact_id": cent["artifact_id"],
                            "ingested_at": _iso(it.ingested_at),
                            "meta": {"entity_id": cid, "entity_type": "company"},
                        }
                    )
                    _add_edge(
                        {
                            "id": f"{it.id}|SUPPLY_CHAIN_EXPOSURE|{cnode_id}",
                            "source": it.id,
                            "target": cnode_id,
                            "relation": "SUPPLY_CHAIN_EXPOSURE",
                            "group": "corporate",
                            "score": 0.96,
                            "confidence": 0.96,
                            "match_method": "hard_id",
                            "artifact_id": it.artifact_id,
                            "evidence": {"source_id": it.source_id, "entity_id": cid},
                        }
                    )
                    annotations[it.meta["logical_key"]]["linked_entities"].append(cent["canonical_name"])

        for m in mentions:
            node_kind = (
                "chokepoint"
                if m.target_kind == "chokepoint"
                else "country"
                if m.target_kind == "country"
                else ("company" if m.entity_type == "company" else "entity")
            )
            _add_node(
                {
                    "id": m.target_id,
                    "kind": node_kind,
                    "group": "news_web" if m.target_kind != "entity" or m.entity_type != "company" else "corporate",
                    "label": m.label[:46],
                    "sublabel": m.sublabel,
                    "severity": "info",
                    "score": None,
                    "lat": m.lat,
                    "lon": m.lon,
                    "suppressed_reason": None,
                    "artifact_id": m.artifact_id,
                    "ingested_at": _iso(it.ingested_at),
                    "meta": {"entity_type": m.entity_type, "matched_term": m.term},
                }
            )
            if m.target_kind == "chokepoint":
                rel = "IMPACTS_CHOKEPOINT"
                annotations[it.meta["logical_key"]]["chokepoints"].append(m.label)
            elif m.target_kind == "country":
                rel = "AFFECTS_COUNTRY"
                annotations[it.meta["logical_key"]]["countries"].append(m.label)
            elif it.source_id == "cisa_kev" and m.entity_type == "company":
                rel = "SUPPLY_CHAIN_EXPOSURE"
                annotations[it.meta["logical_key"]]["linked_entities"].append(m.label)
            else:
                rel = "MENTIONS_ENTITY"
                annotations[it.meta["logical_key"]]["linked_entities"].append(m.label)

            _add_edge(
                {
                    "id": f"{it.id}|{rel}|{m.target_id}",
                    "source": it.id,
                    "target": m.target_id,
                    "relation": rel,
                    "group": "news_web",
                    "score": m.confidence,
                    "confidence": m.confidence,
                    "match_method": m.match_method,
                    "artifact_id": it.artifact_id,
                    "evidence": {"matched_term": m.term, "source_id": it.source_id},
                }
            )

    # B. CISA KEV advisories -> matching vendors/entities (SUPPLY_CHAIN_EXPOSURE)
    for kev in kev_rows:
        vendor = str(kev.get("vendor") or "").strip()
        product = str(kev.get("product") or "").strip()
        if not vendor and not product:
            continue
        hits = match_mentions(f"{vendor} {product} {kev['title']}", matcher, max_per_kind=2)
        ent_hits = [h for h in hits if h.target_kind == "entity"]
        if not ent_hits:
            continue
        kid = f"advisory:{kev['advisory_id']}"
        art_id = str(kev["artifact_id"]).strip() if kev.get("artifact_id") else None
        _add_node(
            {
                "id": kid,
                "kind": "advisory",
                "group": "news_web",
                "label": f"{kev['advisory_id']} · {vendor}"[:46],
                "sublabel": f"CISA KEV · {product}",
                "severity": "high",
                "score": None,
                "lat": None,
                "lon": None,
                "suppressed_reason": None,
                "artifact_id": art_id,
                "ingested_at": _iso(kev["ingested_at"]),
                "meta": {"advisory_id": kev["advisory_id"], "vendor": vendor, "product": product},
            }
        )
        for h in ent_hits:
            _add_node(
                {
                    "id": h.target_id,
                    "kind": "company" if h.entity_type == "company" else "entity",
                    "group": "corporate",
                    "label": h.label[:46],
                    "sublabel": h.sublabel,
                    "severity": "info",
                    "score": None,
                    "lat": h.lat,
                    "lon": h.lon,
                    "suppressed_reason": None,
                    "artifact_id": h.artifact_id,
                    "ingested_at": _iso(kev["ingested_at"]),
                    "meta": {"matched_term": h.term},
                }
            )
            _add_edge(
                {
                    "id": f"{kid}|SUPPLY_CHAIN_EXPOSURE|{h.target_id}",
                    "source": kid,
                    "target": h.target_id,
                    "relation": "SUPPLY_CHAIN_EXPOSURE",
                    "group": "news_web",
                    "score": h.confidence,
                    "confidence": h.confidence,
                    "match_method": h.match_method,
                    "artifact_id": art_id,
                    "evidence": {"advisory_id": kev["advisory_id"], "matched_term": h.term},
                }
            )

    # C. Anti-echo narrative & story clustering (48h window, TF-IDF cosine)
    # Exclude raw sensor telemetry (safecast) and cap repetitive SEC Form 4 filings per ticker.
    cluster_candidates: list[TextItem] = []
    sec_seen: dict[str, int] = defaultdict(int)
    for it in text_items:
        if it.source_id in ("safecast", "noaa_swpc", "noaa_gfs", "rainviewer", "openzenith"):
            continue
        if it.source_id == "sec_edgar":
            key_tok = it.title.split()[0] if it.title else "SEC"
            sec_seen[key_tok] += 1
            if sec_seen[key_tok] > 2:
                continue
        cluster_candidates.append(it)

    clusters, cluster_edges = build_story_clusters(
        cluster_candidates, window_hours=48.0, cosine_threshold=0.50
    )
    cand_by_id = {c.id: c for c in cluster_candidates}
    # Keep top clusters + cap total cluster edges so graph stays razor-sharp
    for cl in clusters[:20]:
        for mid in cl["member_ids"]:
            member_it = cand_by_id.get(mid)
            if not member_it:
                continue
            annotations[member_it.meta["logical_key"]]["cluster_size"] = cl["member_count"]
            annotations[member_it.meta["logical_key"]]["unique_sources"] = cl["unique_source_count"]
    for ce in sorted(cluster_edges, key=lambda e: (-e["confidence"], e["id"]))[:48]:
        for end_id in (ce["source"], ce["target"]):
            end_it = cand_by_id.get(end_id)
            if end_it:
                _add_node(
                    {
                        "id": end_it.id,
                        "kind": "event" if end_it.kind == "event" else "feed_item",
                        "group": "news_web",
                        "label": end_it.title[:48],
                        "sublabel": f"{end_it.source_id} · {end_it.domain}",
                        "severity": end_it.severity,
                        "score": None,
                        "lat": end_it.lat,
                        "lon": end_it.lon,
                        "suppressed_reason": None,
                        "artifact_id": end_it.artifact_id,
                        "ingested_at": _iso(end_it.ingested_at),
                        "meta": end_it.meta,
                    }
                )
        _add_edge(ce)

    # D. Cross-domain spatiotemporal co-occurrence (H3 r4 k=1, Δt <= 48h)
    geo_targets: list[dict[str, Any]] = []
    for e in ent_rows:
        if e["lat"] is not None and e["lon"] is not None and e["entity_type"] in ("port", "airport", "refinery", "chokepoint", "landing_point"):
            geo_targets.append(
                {
                    "id": f"entity:{e['entity_id']}",
                    "kind": e["entity_type"],
                    "label": e["canonical_name"],
                    "lat": float(e["lat"]),
                    "lon": float(e["lon"]),
                    "geo_precision": "point",
                    "artifact_id": e["artifact_id"],
                }
            )
    for ev in geo_event_items:
        geo_targets.append(
            {
                "id": ev.id,
                "kind": ev.meta.get("event_type"),
                "label": ev.title,
                "lat": ev.lat,
                "lon": ev.lon,
                "geo_precision": ev.geo_precision,
                "event_time": ev.event_time,
                "artifact_id": ev.artifact_id,
            }
        )
    if silver is not None:
        try:
            for g in silver.query_at(conn, dataset="gpsjam_h3", t_k=t_k, t_v_end=t_v)[:120]:
                if float(g.get("interference_score") or 0) >= 0.4:
                    geo_targets.append(
                        {
                            "id": f"gpsjam:{g['h3_hex']}",
                            "kind": "gpsjam",
                            "label": f"GPSJam {str(g['h3_hex'])[:10]}",
                            "lat": float(g["lat"]),
                            "lon": float(g["lon"]),
                            "geo_precision": "point",
                            "event_time": g.get("event_time"),
                            "artifact_id": g.get("artifact_id"),
                        }
                    )
        except Exception:
            pass

    target_by_id = {t["id"]: t for t in geo_targets}
    st_edges = find_spatiotemporal_links(
        geo_event_items, geo_targets, max_hours=48.0, h3_res=4, k_ring=1, max_edges_per_item=2
    )
    ev_by_id = {ev.id: ev for ev in geo_event_items}
    for se in st_edges[:40]:
        src_ev = ev_by_id.get(se["source"])
        dst_t = target_by_id.get(se["target"])
        if src_ev:
            _add_node(
                {
                    "id": src_ev.id,
                    "kind": "event",
                    "group": "geo_cooc",
                    "label": src_ev.title[:48],
                    "sublabel": f"{src_ev.source_id} · {src_ev.geo_precision}",
                    "severity": src_ev.severity,
                    "score": None,
                    "lat": src_ev.lat,
                    "lon": src_ev.lon,
                    "suppressed_reason": None,
                    "artifact_id": src_ev.artifact_id,
                    "ingested_at": _iso(src_ev.ingested_at),
                    "meta": src_ev.meta,
                }
            )
        if dst_t:
            _add_node(
                {
                    "id": dst_t["id"],
                    "kind": "gpsjam" if dst_t["kind"] == "gpsjam" else ("event" if str(dst_t["id"]).startswith("event:") else "entity"),
                    "group": "geo_cooc",
                    "label": str(dst_t["label"])[:46],
                    "sublabel": str(dst_t["kind"]),
                    "severity": "medium",
                    "score": None,
                    "lat": dst_t["lat"],
                    "lon": dst_t["lon"],
                    "suppressed_reason": None,
                    "artifact_id": dst_t.get("artifact_id"),
                    "ingested_at": _iso(t_k),
                    "meta": {"kind": dst_t["kind"]},
                }
            )
        _add_edge(se)

    by_relation: dict[str, int] = defaultdict(int)
    for e in edges:
        by_relation[e["relation"]] += 1

    # Deduplicate annotation lists
    clean_annotations: dict[str, dict[str, Any]] = {}
    for k, v in annotations.items():
        clean_annotations[k] = {
            "linked_entities": sorted(set(v["linked_entities"])),
            "chokepoints": sorted(set(v["chokepoints"])),
            "countries": sorted(set(v["countries"])),
            "cluster_size": v["cluster_size"],
            "unique_sources": v["unique_sources"],
        }

    return LinkResult(
        nodes=list(nodes_by_id.values()),
        edges=edges,
        stats={
            "node_count": len(nodes_by_id),
            "edge_count": len(edges),
            "cluster_count": len(clusters),
            "by_relation": dict(sorted(by_relation.items(), key=lambda x: -x[1])),
        },
        clusters=clusters,
        item_annotations=clean_annotations,
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Inspect deterministic bitemporal news links")
    parser.add_argument("--summary", action="store_true")
    parser.add_argument("--dsn", default=os.environ.get("NETON_DATABASE_URL", DEFAULT_DSN))
    args = parser.parse_args()

    now = datetime.now(UTC)
    silver = SilverStore(Path("data/silver"))
    with psycopg.connect(args.dsn) as conn:
        res = build_bitemporal_news_graph(conn, t_v=now, t_k=now, silver=silver)
    print(
        f"Nodes: {res.stats['node_count']}  Edges: {res.stats['edge_count']}  "
        f"Clusters: {res.stats['cluster_count']}"
    )
    print("By relation:", res.stats["by_relation"])
    node_map = {n["id"]: n for n in res.nodes}
    for rel in ("IMPACTS_CHOKEPOINT", "SUPPLY_CHAIN_EXPOSURE", "CORROBORATES", "SAME_STORY_CLUSTER", "SPATIOTEMPORAL_NEAR", "MENTIONS_ENTITY"):
        sample = next((e for e in res.edges if e["relation"] == rel), None)
        if sample:
            s = node_map.get(sample["source"], {}).get("label", sample["source"])
            t = node_map.get(sample["target"], {}).get("label", sample["target"])
            print(f"  [{rel}] {s} -> {t} (method={sample['match_method']}, conf={sample['confidence']}, ev={sample['evidence']})")


if __name__ == "__main__":
    main()
