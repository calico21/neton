"""Anti-echo epistemic clustering and calibrated log-odds fusion.

Prevents media echo chambers from artificially inflating posterior confidence:
- Clusters duplicates/reprints via deterministic SimHash, token Jaccard,
  temporal burst window, and shared ``root_attribution_id``.
- Caps every independent cluster to strictly **1 vote** in calibrated log-odds.
- Assigns strictly ``0.0`` weight to any source with empirical reliability ``R_s <= 0.50``.
- Computes Contradiction Entropy ``H`` in nats from independent opposing clusters.
- Enforces the strict production cap: ``voting_domains_active == 0`` caps
  ``p_fused <= 0.35`` and tags ``INSUFFICIENT_PHYSICAL_DATA``.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import Any

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_CONTRADICT_LABELS = frozenset(
    {"CONTRADICT", "CONTRADICTS", "OPPOSE", "OPPOSES", "NEGATIVE", "REFUTES"}
)
_MIN_RELIABILITY = 0.50
_STRICT_ZERO_DOMAIN_CAP = 0.35


def _tokenize(text: str) -> list[str]:
    return _TOKEN_RE.findall(text.lower())


def compute_simhash(text: str, bits: int = 64) -> int:
    """Compute a deterministic ``bits``-bit SimHash fingerprint for ``text``."""
    if bits < 1 or bits > 256:
        raise ValueError(f"bits must be in [1, 256], got {bits!r}")
    tokens = _tokenize(text)
    if not tokens:
        return 0
    weights = [0] * bits
    digest_bytes = (bits + 7) // 8
    for tok in tokens:
        h_bytes = hashlib.blake2b(tok.encode("utf-8"), digest_size=digest_bytes).digest()
        h_int = int.from_bytes(h_bytes, byteorder="big", signed=False)
        for i in range(bits):
            if (h_int >> i) & 1:
                weights[i] += 1
            else:
                weights[i] -= 1
    out = 0
    for i, w in enumerate(weights):
        if w > 0:
            out |= 1 << i
    return out


def hamming_distance(a: int, b: int) -> int:
    """Bitwise Hamming distance between two non-negative integer hashes."""
    return (a ^ b).bit_count()


def _jaccard_similarity(tokens_a: frozenset[str], tokens_b: frozenset[str]) -> float:
    if not tokens_a and not tokens_b:
        return 1.0
    if not tokens_a or not tokens_b:
        return 0.0
    inter = len(tokens_a & tokens_b)
    union = len(tokens_a | tokens_b)
    return float(inter / union) if union > 0 else 0.0


def compute_contradiction_entropy(p_support: float, p_contradict: float) -> float:
    """Compute binary Shannon contradiction entropy in **nats** (``>= 0.0``).

    Normalized over ``(p_support, p_contradict)``:
        H = -p_c ln(p_c) - (1 - p_c) ln(1 - p_c)
    Ranges from ``0.0`` (unanimous) to ``ln(2) ≈ 0.693147`` (50/50 split).
    """
    ps = max(0.0, float(p_support))
    pc = max(0.0, float(p_contradict))
    total = ps + pc
    if total <= 0.0 or not math.isfinite(total):
        return 0.0
    p = pc / total
    if p <= 0.0 or p >= 1.0:
        return 0.0
    h = -(p * math.log(p) + (1.0 - p) * math.log(1.0 - p))
    return max(0.0, h)


def _logit(p: float) -> float:
    pc = min(max(float(p), 1e-6), 1.0 - 1e-6)
    return math.log(pc / (1.0 - pc))


def _sigmoid(x: float) -> float:
    if x >= 0.0:
        z = math.exp(-min(x, 700.0))
        return 1.0 / (1.0 + z)
    z = math.exp(max(x, -700.0))
    return z / (1.0 + z)


def _parse_timestamp(raw: Any) -> datetime | None:
    if raw is None:
        return None
    if isinstance(raw, datetime):
        return raw.astimezone(UTC) if raw.tzinfo is not None else raw.replace(tzinfo=UTC)
    if isinstance(raw, str):
        s = raw.strip()
        if not s:
            return None
        try:
            dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
        except ValueError:
            return None
        return dt.astimezone(UTC) if dt.tzinfo is not None else dt.replace(tzinfo=UTC)
    return None


def _within_burst(
    t1: datetime | None,
    t2: datetime | None,
    burst_window_hours: float,
) -> bool:
    if t1 is None or t2 is None:
        return True
    return abs((t1 - t2).total_seconds()) <= burst_window_hours * 3600.0


def _extract_text(item: Mapping[str, Any]) -> str:
    for key in ("text", "body", "content", "summary", "title"):
        val = item.get(key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return ""


def _extract_polarity(item: Mapping[str, Any]) -> int:
    for key in ("polarity", "stance", "channel"):
        val = item.get(key)
        if isinstance(val, str):
            norm = val.strip().upper()
            if norm in _CONTRADICT_LABELS:
                return -1
            if norm in {"SUPPORT", "SUPPORTS", "POSITIVE", "CONFIRM", "CONFIRMS"}:
                return 1
    return 1


def _extract_delta_log_odds(item: Mapping[str, Any], rel_weight: float, sign: int) -> float:
    lr_raw = item.get("likelihood_ratio")
    if lr_raw is not None:
        lr = float(lr_raw)
        if math.isfinite(lr) and lr > 0.0:
            raw_lo = math.log(lr)
            # If user explicitly marks CONTRADICTS and supplies LR > 1, flip sign.
            if sign < 0 and raw_lo > 0.0:
                raw_lo = -raw_lo
            return max(-3.0, min(3.0, rel_weight * raw_lo))

    for key in ("confidence", "score", "strength"):
        val = item.get(key)
        if val is not None:
            c = float(val)
            if math.isfinite(c):
                # Map confidence in [0, 1] into bounded signed log-odds magnitude.
                mag = abs(_logit(min(max(c, 0.51), 0.98))) if c >= 0.5 else 0.0
                return float(sign) * rel_weight * min(mag, 3.0)

    # Neutral weak evidence default when no explicit LR or confidence is supplied.
    return float(sign) * rel_weight * 0.5


class _UnionFind:
    def __init__(self, n: int) -> None:
        self.parent = list(range(n))

    def find(self, i: int) -> int:
        while self.parent[i] != i:
            self.parent[i] = self.parent[self.parent[i]]
            i = self.parent[i]
        return i

    def union(self, a: int, b: int) -> None:
        ra, rb = self.find(a), self.find(b)
        if ra != rb:
            self.parent[rb] = ra


def cluster_and_fuse_log_odds(
    artifacts: Sequence[Mapping[str, Any]],
    *,
    prior_prob: float = 0.15,
    source_reliability: Mapping[str, float] | None = None,
    simhash_hamming_thresh: int = 10,
    burst_window_hours: float = 24.0,
    voting_domains_active: int = 0,
    jaccard_thresh: float = 0.60,
    strict_production: bool = True,
) -> dict[str, Any]:
    """Cluster echoing artifacts and fuse independent clusters in log-odds space.

    Each independent cluster casts at most **1 vote**. Sources with empirical
    reliability ``R_s <= 0.50`` receive strictly ``0.0`` weight.
    """
    if not math.isfinite(prior_prob) or not (0.0 < prior_prob < 1.0):
        raise ValueError(f"prior_prob must be in (0, 1), got {prior_prob!r}")
    if simhash_hamming_thresh < 0:
        raise ValueError(f"simhash_hamming_thresh must be >= 0, got {simhash_hamming_thresh!r}")
    if burst_window_hours < 0.0:
        raise ValueError(f"burst_window_hours must be >= 0, got {burst_window_hours!r}")
    if voting_domains_active < 0:
        raise ValueError(f"voting_domains_active must be >= 0, got {voting_domains_active!r}")

    rel_map = dict(source_reliability) if source_reliability is not None else {}
    accepted: list[dict[str, Any]] = []
    rejected_low_rel: list[dict[str, Any]] = []

    for idx, item in enumerate(artifacts):
        art_id = str(item.get("artifact_id") or item.get("id") or f"artifact_{idx}")
        source_id = str(item.get("source_id") or item.get("source") or "unknown")
        raw_rel = rel_map.get(source_id, item.get("reliability", 0.75))
        rel = float(raw_rel)
        if not math.isfinite(rel) or rel <= _MIN_RELIABILITY:
            rejected_low_rel.append(
                {
                    "artifact_id": art_id,
                    "source_id": source_id,
                    "reliability": rel if math.isfinite(rel) else 0.0,
                    "weight": 0.0,
                }
            )
            continue

        rel_clamped = min(rel, 1.0)
        rel_weight = 2.0 * (rel_clamped - _MIN_RELIABILITY)
        text = _extract_text(item)
        tokens = frozenset(_tokenize(text))
        sh = compute_simhash(text, bits=64) if text else 0
        ts = _parse_timestamp(
            item.get("timestamp") or item.get("ingested_at") or item.get("published_at")
        )
        root_attr = str(
            item.get("root_attribution_id") or item.get("root_attribution") or ""
        ).strip()
        polarity = _extract_polarity(item)
        delta_lo = _extract_delta_log_odds(item, rel_weight, polarity)

        accepted.append(
            {
                "artifact_id": art_id,
                "source_id": source_id,
                "reliability": rel_clamped,
                "rel_weight": rel_weight,
                "text": text,
                "tokens": tokens,
                "simhash": sh,
                "timestamp": ts,
                "root_attribution_id": root_attr,
                "polarity": polarity,
                "delta_lo": delta_lo,
            }
        )

    n_acc = len(accepted)
    uf = _UnionFind(n_acc)
    for i in range(n_acc):
        ai = accepted[i]
        for j in range(i + 1, n_acc):
            aj = accepted[j]
            same_root = bool(
                ai["root_attribution_id"]
                and ai["root_attribution_id"] == aj["root_attribution_id"]
            )
            if same_root:
                uf.union(i, j)
                continue
            if not _within_burst(ai["timestamp"], aj["timestamp"], burst_window_hours):
                continue
            if (
                ai["text"]
                and aj["text"]
                and hamming_distance(int(ai["simhash"]), int(aj["simhash"]))
                <= simhash_hamming_thresh
            ):
                uf.union(i, j)
                continue
            if (
                ai["tokens"]
                and aj["tokens"]
                and _jaccard_similarity(ai["tokens"], aj["tokens"]) >= jaccard_thresh
            ):
                uf.union(i, j)

    grouped: dict[int, list[dict[str, Any]]] = {}
    for i, rec in enumerate(accepted):
        grouped.setdefault(uf.find(i), []).append(rec)

    clusters_out: list[dict[str, Any]] = []
    total_delta_lo = 0.0
    n_support = 0
    n_contradict = 0
    w_support = 0.0
    w_contradict = 0.0

    for cid, members in enumerate(grouped.values()):
        # Representative = highest reliability member (deterministic tie-break on artifact_id).
        rep = max(members, key=lambda m: (float(m["reliability"]), -len(str(m["artifact_id"]))))
        vote_delta_lo = float(rep["delta_lo"])
        vote_weight = float(rep["rel_weight"])
        vote_polarity = int(rep["polarity"])
        total_delta_lo += vote_delta_lo

        if vote_polarity >= 0:
            n_support += 1
            w_support += vote_weight
        else:
            n_contradict += 1
            w_contradict += vote_weight

        clusters_out.append(
            {
                "cluster_id": f"cluster_{cid}",
                "representative_artifact_id": str(rep["artifact_id"]),
                "representative_source_id": str(rep["source_id"]),
                "member_artifact_ids": [str(m["artifact_id"]) for m in members],
                "member_count": len(members),
                "vote_count": 1,
                "polarity": "SUPPORT" if vote_polarity >= 0 else "CONTRADICTS",
                "reliability": float(rep["reliability"]),
                "vote_log_odds": vote_delta_lo,
            }
        )

    entropy_h = compute_contradiction_entropy(w_support, w_contradict)
    prior_lo = _logit(prior_prob)
    post_lo = prior_lo + total_delta_lo
    p_raw = _sigmoid(post_lo)

    if strict_production and voting_domains_active == 0:
        p_fused = min(p_raw, _STRICT_ZERO_DOMAIN_CAP)
        coverage_tag = "INSUFFICIENT_PHYSICAL_DATA"
    elif voting_domains_active >= 2:
        p_fused = p_raw
        coverage_tag = "SUFFICIENT_PHYSICAL_DATA"
    elif voting_domains_active == 1:
        p_fused = p_raw
        coverage_tag = "SINGLE_DOMAIN_PHYSICAL"
    else:
        p_fused = p_raw
        coverage_tag = "UNCONSTRAINED_NON_STRICT"

    return {
        "p_fused": p_fused,
        "p_fused_raw": p_raw,
        "prior_prob": float(prior_prob),
        "log_odds_prior": prior_lo,
        "log_odds_delta": total_delta_lo,
        "log_odds_posterior": post_lo,
        "n_artifacts_total": len(artifacts),
        "n_artifacts_accepted": n_acc,
        "n_rejected_low_reliability": len(rejected_low_rel),
        "n_clusters": len(clusters_out),
        "n_support_clusters": n_support,
        "n_contradict_clusters": n_contradict,
        "clusters": clusters_out,
        "rejected_low_reliability": rejected_low_rel,
        "contradiction_entropy_H": entropy_h,
        "voting_domains_active": voting_domains_active,
        "data_coverage_tag": coverage_tag,
    }
