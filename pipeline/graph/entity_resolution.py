"""Reversible 4-stage Entity Resolution & Survivorship-Free Alias Registry.

Stages:
  1. Exact hard-ID match across ``LEI``, ``FIGI``, ``ISIN``, ``CIK``, ``IMO``,
     ``MMSI``, ``ICAO24``, ``ASN``, ``UN_LOCODE``, ``QID``.
  2. Candidate blocking via character trigram Jaccard similarity + optional
     embedding cosine similarity + optional 1-hop neighborhood overlap.
  3. Fellegi-Sunter log-likelihood ratio (LLR) scorer with configurable
     ``merge_threshold``, ``review_band``, and ``reject_threshold``.
  4. Audited Union-Find writing reversible ``CANONICAL_OF`` links (in-memory
     mirror + PostgreSQL ``v4_entity_resolution_links`` persistence helpers).

Calling ``split_entity(entity_id, reason)`` retracts active merge link(s)
without deleting any entity or assertion and deterministically rebuilds the
exact prior canonical partition.
"""

from __future__ import annotations

import hashlib
import json
import math
import re
from collections.abc import Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Literal

import psycopg

from pipeline.contracts_v4 import (
    CanonicalEntity,
    HardIdScheme,
    is_active_bitemporal,
    require_utc,
)

HARD_ID_SCHEMES: tuple[str, ...] = tuple(s.value for s in HardIdScheme)
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_EARTH_RADIUS_KM = 6371.0088


def _normalize_text(text: str) -> str:
    return _NON_ALNUM_RE.sub(" ", text.lower()).strip()


def char_trigrams(text: str) -> set[str]:
    """Generate PostgreSQL ``pg_trgm``-style padded character trigrams."""
    norm = _normalize_text(text)
    if not norm:
        return set()
    tokens = norm.split()
    grams: set[str] = set()
    for tok in tokens:
        padded = f"  {tok} "
        for i in range(len(padded) - 2):
            grams.add(padded[i : i + 3])
    return grams


def trigram_jaccard(a: str, b: str) -> float:
    ga = char_trigrams(a)
    gb = char_trigrams(b)
    if not ga or not gb:
        return 0.0
    union = len(ga | gb)
    return len(ga & gb) / union if union > 0 else 0.0


def cosine_similarity(a: Sequence[float], b: Sequence[float]) -> float:
    if len(a) != len(b) or not a:
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=True))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return max(-1.0, min(1.0, dot / (na * nb)))


def jaccard_set(a: AbstractSet[str], b: AbstractSet[str]) -> float:
    if not a or not b:
        return 0.0
    union = len(a | b)
    return len(a & b) / union if union > 0 else 0.0


def haversine_km(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    h = math.sin(dphi / 2.0) ** 2 + math.cos(phi1) * math.cos(phi2) * math.sin(dl / 2.0) ** 2
    return 2.0 * _EARTH_RADIUS_KM * math.asin(min(1.0, math.sqrt(h)))


def _make_link_id(member_id: str, canonical_id: str, stage: str) -> str:
    payload = f"{member_id}|{canonical_id}|{stage}".encode()
    return f"er_{hashlib.sha256(payload).hexdigest()[:24]}"


def _log_odds_ratio(m_prob: float, u_prob: float) -> float:
    mc = min(max(m_prob, 1e-6), 1.0 - 1e-6)
    uc = min(max(u_prob, 1e-6), 1.0 - 1e-6)
    return math.log(mc / uc)


@dataclass(frozen=True)
class ERCandidateScore:
    """Scored candidate entity pair from Stage 1 or Stage 3."""

    entity_a: str
    entity_b: str
    stage: Literal["hard_id", "blocking_fs"]
    llr_score: float
    decision: Literal["MERGE", "REVIEW", "REJECT"]
    evidence: dict[str, Any] = field(default_factory=dict)


@dataclass
class ERLink:
    """Audited reversible ``CANONICAL_OF`` Union-Find link."""

    link_id: str
    member_id: str
    canonical_id: str
    stage: Literal["hard_id", "blocking_fs", "manual_audit"]
    llr_score: float
    merged_at: datetime
    relation_kind: Literal["CANONICAL_OF"] = "CANONICAL_OF"
    split_at: datetime | None = None
    retracted_at: datetime | None = None
    split_reason: str | None = None
    evidence_json: dict[str, Any] = field(default_factory=dict)

    def is_active(self, at_t_k: datetime | None = None) -> bool:
        if at_t_k is None:
            return self.split_at is None and self.retracted_at is None
        tk = require_utc(at_t_k, field_name="at_t_k")
        assert tk is not None
        if self.merged_at > tk:
            return False
        if self.split_at is not None and tk >= self.split_at:
            return False
        return not (self.retracted_at is not None and tk >= self.retracted_at)


class _UnionFind:
    """Deterministic Union-Find selecting lexicographically smallest root."""

    def __init__(self, items: Iterable[str] = ()) -> None:
        self._parent: dict[str, str] = {x: x for x in items}

    def add(self, x: str) -> None:
        if x not in self._parent:
            self._parent[x] = x

    def find(self, x: str) -> str:
        self.add(x)
        root = x
        while self._parent[root] != root:
            root = self._parent[root]
        while self._parent[x] != root:
            nxt = self._parent[x]
            self._parent[x] = root
            x = nxt
        return root

    def union(self, a: str, b: str) -> tuple[str, str]:
        ra = self.find(a)
        rb = self.find(b)
        if ra == rb:
            return ra, ra
        canonical, member = (ra, rb) if ra < rb else (rb, ra)
        self._parent[member] = canonical
        return member, canonical

    def mapping(self) -> dict[str, str]:
        return {k: self.find(k) for k in sorted(self._parent)}


class EntityResolutionEngine:
    """4-stage reversible entity resolution with audited Union-Find partitioning."""

    def __init__(
        self,
        *,
        merge_threshold: float = 4.0,
        review_band: tuple[float, float] = (1.5, 4.0),
        reject_threshold: float | None = None,
        min_trigram_sim: float = 0.25,
        min_embedding_cos: float = 0.70,
        min_neighbor_jaccard: float = 0.20,
    ) -> None:
        eff_reject = review_band[0] if reject_threshold is None else reject_threshold
        if eff_reject > merge_threshold:
            raise ValueError(
                f"reject_threshold ({eff_reject}) must be <= merge_threshold ({merge_threshold})"
            )
        if review_band[0] > review_band[1]:
            raise ValueError(f"Invalid review_band: {review_band}")
        self.merge_threshold = merge_threshold
        self.review_band = (eff_reject, merge_threshold)
        self.reject_threshold = eff_reject
        self.min_trigram_sim = min_trigram_sim
        self.min_embedding_cos = min_embedding_cos
        self.min_neighbor_jaccard = min_neighbor_jaccard

        self.links: dict[str, ERLink] = {}
        self.last_scores: list[ERCandidateScore] = []
        self._known_entities: set[str] = set()
        self._uf = _UnionFind()

    def _classify_llr(self, llr: float) -> Literal["MERGE", "REVIEW", "REJECT"]:
        if llr >= self.merge_threshold:
            return "MERGE"
        if llr >= self.reject_threshold:
            return "REVIEW"
        return "REJECT"

    def _score_fellegi_sunter(
        self,
        a: CanonicalEntity,
        b: CanonicalEntity,
        *,
        tri_sim: float,
        emb_cos: float | None,
        nbr_jac: float | None,
    ) -> tuple[float, dict[str, Any]]:
        """Compute Fellegi-Sunter log-likelihood ratio over comparable attributes."""
        llr = 0.0
        evidence: dict[str, Any] = {"name_trigram": round(tri_sim, 6)}

        # Name trigram agreement / disagreement
        if tri_sim >= 0.75:
            llr += _log_odds_ratio(0.90, 0.015)
            evidence["name_band"] = "high"
        elif tri_sim >= 0.45:
            llr += _log_odds_ratio(0.70, 0.08)
            evidence["name_band"] = "medium"
        else:
            llr += _log_odds_ratio(0.10, 0.905)
            evidence["name_band"] = "low"

        # Optional embedding cosine
        if emb_cos is not None:
            evidence["embedding_cos"] = round(emb_cos, 6)
            if emb_cos >= 0.85:
                llr += _log_odds_ratio(0.85, 0.02)
            elif emb_cos >= 0.70:
                llr += _log_odds_ratio(0.60, 0.12)
            else:
                llr += _log_odds_ratio(0.15, 0.86)

        # Optional 1-hop graph neighborhood overlap
        if nbr_jac is not None:
            evidence["neighbor_jaccard"] = round(nbr_jac, 6)
            if nbr_jac >= 0.40:
                llr += _log_odds_ratio(0.78, 0.05)
            elif nbr_jac >= 0.15:
                llr += _log_odds_ratio(0.50, 0.18)
            else:
                llr += _log_odds_ratio(0.18, 0.77)

        # Geographic proximity when both entities carry coordinates
        if (
            a.lat is not None
            and a.lon is not None
            and b.lat is not None
            and b.lon is not None
        ):
            dist_km = haversine_km(a.lat, a.lon, b.lat, b.lon)
            evidence["distance_km"] = round(dist_km, 3)
            if dist_km <= 5.0:
                llr += _log_odds_ratio(0.82, 0.04)
            elif dist_km <= 50.0:
                llr += _log_odds_ratio(0.55, 0.15)
            else:
                llr += _log_odds_ratio(0.12, 0.81)

        # Hard-ID conflict penalty (same scheme, different normalized value)
        conflicts: list[str] = []
        for scheme in HARD_ID_SCHEMES:
            va = a.hard_ids.get(scheme)
            vb = b.hard_ids.get(scheme)
            if va and vb and va.strip().upper() != vb.strip().upper():
                conflicts.append(scheme)
                llr += _log_odds_ratio(0.01, 0.95)
        if conflicts:
            evidence["hard_id_conflicts"] = conflicts

        return llr, evidence

    def score_candidates(
        self,
        entities: Sequence[CanonicalEntity],
        *,
        embeddings: Mapping[str, Sequence[float]] | None = None,
        neighbors: Mapping[str, AbstractSet[str]] | None = None,
    ) -> list[ERCandidateScore]:
        """Run Stages 1-3 over ``entities`` and return all scored candidate pairs."""
        ordered = sorted(entities, key=lambda e: e.entity_id)
        by_id = {e.entity_id: e for e in ordered}
        scores: list[ERCandidateScore] = []
        seen_pairs: set[tuple[str, str]] = set()

        # Stage 1: Exact hard-ID match across canonical identifier schemes
        buckets: dict[tuple[str, str], list[str]] = {}
        for ent in ordered:
            for scheme, raw_val in ent.hard_ids.items():
                su = scheme.strip().upper()
                if su not in HARD_ID_SCHEMES:
                    continue
                nv = raw_val.strip().upper()
                if nv:
                    buckets.setdefault((su, nv), []).append(ent.entity_id)

        hard_matches: dict[tuple[str, str], list[str]] = {}
        for (scheme, _val), eids in sorted(buckets.items()):
            if len(eids) < 2:
                continue
            for i in range(len(eids)):
                for j in range(i + 1, len(eids)):
                    pair = (eids[i], eids[j])
                    hard_matches.setdefault(pair, []).append(scheme)

        for (eid_a, eid_b), matched_schemes in sorted(hard_matches.items()):
            ea, eb = by_id[eid_a], by_id[eid_b]
            conflicts = [
                s
                for s in HARD_ID_SCHEMES
                if ea.hard_ids.get(s)
                and eb.hard_ids.get(s)
                and ea.hard_ids[s].strip().upper() != eb.hard_ids[s].strip().upper()
            ]
            seen_pairs.add((eid_a, eid_b))
            if conflicts:
                scores.append(
                    ERCandidateScore(
                        entity_a=eid_a,
                        entity_b=eid_b,
                        stage="hard_id",
                        llr_score=self.reject_threshold,
                        decision="REVIEW",
                        evidence={
                            "matched_schemes": sorted(matched_schemes),
                            "hard_id_conflicts": conflicts,
                        },
                    )
                )
            else:
                scores.append(
                    ERCandidateScore(
                        entity_a=eid_a,
                        entity_b=eid_b,
                        stage="hard_id",
                        llr_score=10.0 * len(matched_schemes),
                        decision="MERGE",
                        evidence={"matched_schemes": sorted(matched_schemes)},
                    )
                )

        # Stage 2 (blocking) + Stage 3 (Fellegi-Sunter LLR scoring)
        for i in range(len(ordered)):
            ea = ordered[i]
            for j in range(i + 1, len(ordered)):
                eb = ordered[j]
                pair = (ea.entity_id, eb.entity_id)
                if pair in seen_pairs:
                    continue
                if ea.object_type != eb.object_type:
                    continue

                tri_sim = trigram_jaccard(ea.canonical_name, eb.canonical_name)
                emb_cos: float | None = None
                if (
                    embeddings is not None
                    and ea.entity_id in embeddings
                    and eb.entity_id in embeddings
                ):
                    emb_cos = cosine_similarity(embeddings[ea.entity_id], embeddings[eb.entity_id])
                nbr_jac: float | None = None
                if (
                    neighbors is not None
                    and ea.entity_id in neighbors
                    and eb.entity_id in neighbors
                ):
                    nbr_jac = jaccard_set(neighbors[ea.entity_id], neighbors[eb.entity_id])

                blocked = (
                    tri_sim >= self.min_trigram_sim
                    or (emb_cos is not None and emb_cos >= self.min_embedding_cos)
                    or (nbr_jac is not None and nbr_jac >= self.min_neighbor_jaccard)
                )
                if not blocked:
                    continue

                llr, evidence = self._score_fellegi_sunter(
                    ea,
                    eb,
                    tri_sim=tri_sim,
                    emb_cos=emb_cos,
                    nbr_jac=nbr_jac,
                )
                scores.append(
                    ERCandidateScore(
                        entity_a=ea.entity_id,
                        entity_b=eb.entity_id,
                        stage="blocking_fs",
                        llr_score=round(llr, 6),
                        decision=self._classify_llr(llr),
                        evidence=evidence,
                    )
                )

        self.last_scores = scores
        return scores

    def _rebuild_partition(self, *, at_t_k: datetime | None = None) -> _UnionFind:
        uf = _UnionFind(sorted(self._known_entities))
        for link in sorted(self.links.values(), key=lambda lnk: (lnk.merged_at, lnk.link_id)):
            if link.is_active(at_t_k=at_t_k):
                uf.union(link.member_id, link.canonical_id)
        if at_t_k is None:
            self._uf = uf
        return uf

    def resolve(
        self,
        entities: Sequence[CanonicalEntity],
        *,
        embeddings: Mapping[str, Sequence[float]] | None = None,
        neighbors: Mapping[str, AbstractSet[str]] | None = None,
        merged_at: datetime | None = None,
        dsn: str | None = None,
    ) -> list[ERLink]:
        """Execute all 4 ER stages and emit audited ``CANONICAL_OF`` merge links."""
        eff_merged_at = require_utc(merged_at or datetime.now(UTC), field_name="merged_at")
        assert eff_merged_at is not None

        for ent in entities:
            self._known_entities.add(ent.entity_id)

        scores = self.score_candidates(entities, embeddings=embeddings, neighbors=neighbors)
        created_links: list[ERLink] = []

        # Rebuild from currently active links before adding newly merged links.
        uf = self._rebuild_partition()
        for sc in sorted(
            scores,
            key=lambda s: (s.stage != "hard_id", -s.llr_score, s.entity_a, s.entity_b),
        ):
            if sc.decision != "MERGE":
                continue
            member_id, canonical_id = (
                (sc.entity_b, sc.entity_a)
                if sc.entity_a < sc.entity_b
                else (sc.entity_a, sc.entity_b)
            )
            link_id = _make_link_id(member_id, canonical_id, sc.stage)
            existing = self.links.get(link_id)
            if existing is not None and existing.is_active():
                continue
            # Ensure union-find reflects merged equivalence class.
            uf.union(member_id, canonical_id)
            link = ERLink(
                link_id=link_id,
                member_id=member_id,
                canonical_id=canonical_id,
                stage=sc.stage,
                llr_score=sc.llr_score,
                merged_at=eff_merged_at,
                evidence_json=dict(sc.evidence),
            )
            self.links[link_id] = link
            created_links.append(link)

        self._rebuild_partition()
        if dsn and created_links:
            persist_er_links(dsn, created_links)
        return created_links

    def canonical_map(self, *, at_t_k: datetime | None = None) -> dict[str, str]:
        """Return deterministic ``entity_id -> canonical_id`` mapping."""
        uf = self._rebuild_partition(at_t_k=at_t_k)
        return uf.mapping()

    def split_entity(
        self,
        entity_id: str,
        reason: str,
        *,
        split_at: datetime | None = None,
        dsn: str | None = None,
    ) -> int:
        """Retract active merge link(s) involving ``entity_id`` and rebuild partition.

        Zero entities or assertions are deleted. Returns the number of retracted links.
        """
        if not reason.strip():
            raise ValueError("split_entity requires a non-empty audit reason")
        eff_split_at = require_utc(split_at or datetime.now(UTC), field_name="split_at")
        assert eff_split_at is not None

        retracted_ids: list[str] = []
        for link_id, link in self.links.items():
            if not link.is_active():
                continue
            if link.member_id == entity_id or link.canonical_id == entity_id:
                ts = max(eff_split_at, link.merged_at)
                link.split_at = ts
                link.retracted_at = ts
                link.split_reason = reason
                retracted_ids.append(link_id)

        if dsn and retracted_ids:
            with psycopg.connect(dsn) as conn:
                for link_id in retracted_ids:
                    link = self.links[link_id]
                    conn.execute(
                        """
                        UPDATE v4_entity_resolution_links
                        SET split_at = %s, retracted_at = %s, split_reason = %s
                        WHERE link_id = %s
                        """,
                        (link.split_at, link.retracted_at, reason, link_id),
                    )
                conn.commit()

        self._rebuild_partition()
        return len(retracted_ids)


def persist_er_links(dsn: str, links: Sequence[ERLink]) -> None:
    """Persist audited ``CANONICAL_OF`` links into ``v4_entity_resolution_links``."""
    with psycopg.connect(dsn) as conn:
        for link in links:
            conn.execute(
                """
                INSERT INTO v4_entity_resolution_links (
                    link_id, member_id, canonical_id, relation_kind,
                    stage, llr_score, merged_at, split_at, retracted_at,
                    split_reason, evidence_json
                ) VALUES (
                    %s, %s, %s, %s,
                    %s, %s, %s, %s, %s,
                    %s, %s::jsonb
                )
                ON CONFLICT (link_id) DO NOTHING
                """,
                (
                    link.link_id,
                    link.member_id,
                    link.canonical_id,
                    link.relation_kind,
                    link.stage,
                    link.llr_score,
                    link.merged_at,
                    link.split_at,
                    link.retracted_at,
                    link.split_reason,
                    json.dumps(link.evidence_json, sort_keys=True),
                ),
            )
        conn.commit()


def load_er_links(dsn: str, *, include_retracted: bool = True) -> list[ERLink]:
    """Load audited ER links from ``v4_entity_resolution_links``."""
    sql = """
        SELECT link_id, member_id, canonical_id, relation_kind,
               stage, llr_score, merged_at, split_at, retracted_at,
               split_reason, evidence_json
        FROM v4_entity_resolution_links
    """
    if not include_retracted:
        sql += " WHERE retracted_at IS NULL AND split_at IS NULL"
    sql += " ORDER BY merged_at ASC, link_id ASC"
    with psycopg.connect(dsn) as conn:
        rows = conn.execute(sql).fetchall()
    out: list[ERLink] = []
    for r in rows:
        stage_val = str(r[4])
        stage_lit: Literal["hard_id", "blocking_fs", "manual_audit"]
        if stage_val == "hard_id":
            stage_lit = "hard_id"
        elif stage_val == "blocking_fs":
            stage_lit = "blocking_fs"
        else:
            stage_lit = "manual_audit"
        out.append(
            ERLink(
                link_id=str(r[0]),
                member_id=str(r[1]),
                canonical_id=str(r[2]),
                relation_kind="CANONICAL_OF",
                stage=stage_lit,
                llr_score=float(r[5]),
                merged_at=r[6],
                split_at=r[7],
                retracted_at=r[8],
                split_reason=str(r[9]) if r[9] is not None else None,
                evidence_json=dict(r[10] or {}),
            )
        )
    return out


@dataclass(frozen=True)
class AliasRecord:
    """Time-bounded survivorship-free ``TRADED_AS`` ticker/symbol alias."""

    entity_id: str
    symbol: str
    exchange: str
    figi: str | None
    valid_from: datetime
    valid_to: datetime | None
    ingested_at: datetime
    retracted_at: datetime | None = None
    artifact_id: str | None = None
    relation_kind: str = "TRADED_AS"


class AliasRegistry:
    """Survivorship-free bitemporal ticker/symbol alias registry."""

    def __init__(self) -> None:
        self._records: list[tuple[int, AliasRecord]] = []
        self._seq: int = 0

    def register_alias(
        self,
        entity_id: str,
        symbol: str,
        exchange: str = "",
        figi: str | None = None,
        valid_from: datetime | None = None,
        valid_to: datetime | None = None,
        ingested_at: datetime | None = None,
        retracted_at: datetime | None = None,
        artifact_id: str | None = None,
        *,
        relation_kind: str = "TRADED_AS",
    ) -> AliasRecord:
        """Register a time-bounded alias (UTC-enforced, half-open validity interval)."""
        if not entity_id.strip():
            raise ValueError("entity_id must be non-empty")
        sym = symbol.strip().upper()
        if not sym:
            raise ValueError("symbol must be non-empty")
        if valid_from is None or ingested_at is None:
            raise ValueError("valid_from and ingested_at are required")
        vf = require_utc(valid_from, field_name="valid_from")
        vt = require_utc(valid_to, field_name="valid_to")
        ia = require_utc(ingested_at, field_name="ingested_at")
        ra = require_utc(retracted_at, field_name="retracted_at")
        assert vf is not None and ia is not None
        if vt is not None and vt <= vf:
            raise ValueError("valid_to must be strictly greater than valid_from")
        if ra is not None and ra < ia:
            raise ValueError("retracted_at must be >= ingested_at")

        rec = AliasRecord(
            entity_id=entity_id.strip(),
            symbol=sym,
            exchange=exchange.strip().upper(),
            figi=figi.strip().upper() if figi else None,
            valid_from=vf,
            valid_to=vt,
            ingested_at=ia,
            retracted_at=ra,
            artifact_id=artifact_id.strip().lower() if artifact_id else None,
            relation_kind=relation_kind.strip().upper() or "TRADED_AS",
        )
        self._seq += 1
        self._records.append((self._seq, rec))
        return rec

    @property
    def records(self) -> list[AliasRecord]:
        return [rec for _, rec in self._records]

    def resolve_symbol_at(
        self,
        symbol: str,
        t_v: datetime,
        t_k: datetime,
        *,
        exchange: str | None = None,
    ) -> str | None:
        """Resolve ``symbol`` to ``entity_id`` strictly at bitemporal slice ``(t_v, t_k)``."""
        sym = symbol.strip().upper()
        ex = exchange.strip().upper() if exchange is not None else None
        tv = require_utc(t_v, field_name="t_v")
        tk = require_utc(t_k, field_name="t_k")
        assert tv is not None and tk is not None

        candidates: list[tuple[datetime, int, AliasRecord]] = []
        for seq, rec in self._records:
            if rec.symbol != sym:
                continue
            if ex is not None and rec.exchange != ex:
                continue
            if is_active_bitemporal(
                rec.valid_from,
                rec.valid_to,
                rec.ingested_at,
                rec.retracted_at,
                t_v=tv,
                t_k=tk,
            ):
                candidates.append((rec.ingested_at, seq, rec))

        if not candidates:
            return None
        candidates.sort(key=lambda item: (item[0], item[1]), reverse=True)
        return candidates[0][2].entity_id

    def save_to_postgres(self, dsn: str) -> int:
        """Idempotently persist alias records into ``v4_entity_aliases``."""
        inserted = 0
        with psycopg.connect(dsn) as conn:
            for _, rec in self._records:
                exists = conn.execute(
                    """
                    SELECT 1 FROM v4_entity_aliases
                    WHERE entity_id = %s
                      AND relation_kind = %s
                      AND symbol = %s
                      AND exchange = %s
                      AND valid_from = %s
                      AND valid_to IS NOT DISTINCT FROM %s
                      AND ingested_at = %s
                      AND retracted_at IS NOT DISTINCT FROM %s
                    LIMIT 1
                    """,
                    (
                        rec.entity_id,
                        rec.relation_kind,
                        rec.symbol,
                        rec.exchange,
                        rec.valid_from,
                        rec.valid_to,
                        rec.ingested_at,
                        rec.retracted_at,
                    ),
                ).fetchone()
                if exists is not None:
                    continue
                conn.execute(
                    """
                    INSERT INTO v4_entity_aliases (
                        entity_id, relation_kind, symbol, exchange, figi,
                        valid_from, valid_to, ingested_at, retracted_at, artifact_id
                    ) VALUES (
                        %s, %s, %s, %s, %s,
                        %s, %s, %s, %s, %s
                    )
                    """,
                    (
                        rec.entity_id,
                        rec.relation_kind,
                        rec.symbol,
                        rec.exchange,
                        rec.figi,
                        rec.valid_from,
                        rec.valid_to,
                        rec.ingested_at,
                        rec.retracted_at,
                        rec.artifact_id,
                    ),
                )
                inserted += 1
            conn.commit()
        return inserted

    @classmethod
    def load_from_postgres(cls, dsn: str) -> AliasRegistry:
        """Load all alias records from ``v4_entity_aliases``."""
        reg = cls()
        with psycopg.connect(dsn) as conn:
            rows = conn.execute(
                """
                SELECT entity_id, symbol, exchange, figi,
                       valid_from, valid_to, ingested_at, retracted_at,
                       artifact_id, relation_kind
                FROM v4_entity_aliases
                ORDER BY alias_id ASC
                """
            ).fetchall()
        for r in rows:
            reg.register_alias(
                entity_id=str(r[0]),
                symbol=str(r[1]),
                exchange=str(r[2]),
                figi=str(r[3]) if r[3] is not None else None,
                valid_from=r[4],
                valid_to=r[5],
                ingested_at=r[6],
                retracted_at=r[7],
                artifact_id=str(r[8]).strip() if r[8] is not None else None,
                relation_kind=str(r[9]),
            )
        return reg


def resolve_symbol_at_postgres(
    dsn: str,
    symbol: str,
    t_v: datetime,
    t_k: datetime,
    *,
    exchange: str | None = None,
) -> str | None:
    """Direct bitemporal alias resolution query against PostgreSQL ``v4_entity_aliases``."""
    sym = symbol.strip().upper()
    tv = require_utc(t_v, field_name="t_v")
    tk = require_utc(t_k, field_name="t_k")
    assert tv is not None and tk is not None

    sql = """
        SELECT entity_id
        FROM v4_entity_aliases
        WHERE upper(symbol) = %s
          AND ingested_at <= %s
          AND (retracted_at IS NULL OR %s < retracted_at)
          AND valid_from <= %s
          AND (valid_to IS NULL OR %s < valid_to)
    """
    params: list[Any] = [sym, tk, tk, tv, tv]
    if exchange is not None:
        sql += " AND upper(exchange) = %s"
        params.append(exchange.strip().upper())
    sql += " ORDER BY ingested_at DESC, alias_id DESC LIMIT 1"

    with psycopg.connect(dsn) as conn:
        row = conn.execute(sql, tuple(params)).fetchone()
    return str(row[0]) if row is not None else None
