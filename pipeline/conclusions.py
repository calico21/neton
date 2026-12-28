"""Evidence-linked bitemporal Situation / Conclusion Engine (Phase 6).

Synthesizes active global hotspots (8 fixed theaters + dynamically discovered regions)
together with fusion_alerts, quote-verified claims, sanctions, corporate_edges,
nearby infrastructure geometries, and EOD macro context into structured, auditable
Conclusion Cards.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg

ENGINE_VERSION = "phase6-v1"


def _in_bbox(lat: float | None, lon: float | None, bbox: list[float]) -> bool:
    if lat is None or lon is None or len(bbox) != 4:
        return False
    return bbox[1] <= float(lat) <= bbox[3] and bbox[0] <= float(lon) <= bbox[2]


def _hypothesis_for(h: dict[str, Any], infra_types: list[str], alerts: list[dict[str, Any]]) -> str:
    doms = set(h.get("signal_domains") or [])
    parts: list[str] = []
    if "F_rf_space_phys" in doms or "ew_gnss" in doms:
        parts.append("localized GNSS degradation affecting maritime/aviation navigation")
    if any(a.get("alert_type") == "sanctioned_or_dark_vessel" for a in alerts):
        parts.append("sanctions-evasion or dark-vessel routing scrutiny near choke corridors")
    if "narrative" in doms or "F_narrative" in doms:
        parts.append("escalating open-source conflict/coercion narrative requiring corroboration")
    if "hazards" in doms:
        parts.append("physical hazard disruption to regional transport or energy nodes")
    if "mil_air" in doms:
        parts.append("elevated military air presence warranting tanker/ISR baseline comparison")
    infra_note = (
        f" Exposed asset classes: {', '.join(sorted(set(infra_types))[:4])}." if infra_types else ""
    )
    if not parts:
        return (
            f"HYPOTHESIS: Routine monitoring signal in {h['name']}; "
            f"insufficient multi-domain convergence.{infra_note}"
        )
    return f"HYPOTHESIS: Potential {'; '.join(parts)} in {h['name']}.{infra_note}"


def build_and_persist_conclusions(
    conn: psycopg.Connection[Any],
    *,
    as_of_tk: datetime | None = None,
    max_cards: int = 20,
    persist: bool = True,
) -> list[dict[str, Any]]:
    """Build strictly bitemporal Situation / Conclusion Cards for active hotspots."""
    tk = (as_of_tk or datetime.now(UTC)).astimezone(UTC)
    ev_cutoff = tk - timedelta(hours=72)
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT DISTINCT ON (hotspot_id)
                hotspot_id, kind, name, country_iso2, lat, lon, bbox, level, score,
                signal_domains, event_count, gpsjam_cells, mil_aircraft_count,
                alert_count, warmup_baseline, evidence, artifact_ids
            FROM hotspots
            WHERE t_k <= %s AND level <> 'L0_NORMAL'
            ORDER BY hotspot_id, t_k DESC
            """,
            (tk,),
        )
        h_cols = [d.name for d in cur.description or ()]
        hotspots = [dict(zip(h_cols, r, strict=False)) for r in cur.fetchall()]
        hotspots.sort(key=lambda x: float(x["score"]), reverse=True)
        hotspots = hotspots[:max_cards]

        cur.execute(
            """
            SELECT DISTINCT ON (alert_key)
                alert_key, alert_type, severity, title, summary, lat, lon, evidence
            FROM fusion_alerts
            WHERE ingested_at <= %s AND suppressed_reason IS NULL
            ORDER BY alert_key, ingested_at DESC
            """,
            (tk,),
        )
        al_cols = [d.name for d in cur.description or ()]
        alerts = [dict(zip(al_cols, r, strict=False)) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT canonical_name, entity_type, lat, lon
            FROM entities
            WHERE created_at <= %s AND canonical_name NOT LIKE 'node:%%'
              AND entity_type IN (
                  'port', 'airport', 'power_plant', 'facility', 'chokepoint', 'company'
              )
              AND lat IS NOT NULL AND lon IS NOT NULL
            LIMIT 400
            """,
            (tk,),
        )
        ent_rows: list[dict[str, Any]] = [
            {"name": str(r[0]), "type": str(r[1]), "lat": float(r[2]), "lon": float(r[3])}
            for r in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT layer_type, name, properties
            FROM infra_geometries
            WHERE ingested_at <= %s
              AND layer_type IN ('submarine_cable', 'pipeline', 'military_zone')
              AND name IS NOT NULL
            LIMIT 300
            """,
            (tk,),
        )
        infra_rows: list[dict[str, Any]] = [
            {"layer_type": str(r[0]), "name": str(r[1]), "properties": r[2] or {}}
            for r in cur.fetchall()
        ]

        cur.execute(
            """
            SELECT source_id, extractor, subject, predicate, object,
                   location, quote, artifact_id, confidence
            FROM extracted_claims
            WHERE t_k <= %s AND quote_verified = true
            ORDER BY t_k DESC, confidence DESC
            LIMIT 60
            """,
            (tk,),
        )
        claim_cols = [d.name for d in cur.description or ()]
        claims = [dict(zip(claim_cols, r, strict=False)) for r in cur.fetchall()]

        cur.execute(
            """
            SELECT ce.relation_type, s.canonical_name, t.canonical_name
            FROM corporate_edges ce
            JOIN entities s ON s.entity_id = ce.src_entity_id
            JOIN entities t ON t.entity_id = ce.dst_entity_id
            WHERE ce.ingested_at <= %s
            LIMIT 20
            """,
            (tk,),
        )
        corp_edges = [
            {"edge_type": str(r[0]), "src": str(r[1]), "dst": str(r[2])} for r in cur.fetchall()
        ]

    cards: list[dict[str, Any]] = []
    for h in hotspots:
        bbox = list(h.get("bbox") or [])
        near_alerts = [a for a in alerts if _in_bbox(a.get("lat"), a.get("lon"), bbox)]
        near_ents = [e for e in ent_rows if _in_bbox(e["lat"], e["lon"], bbox)][:8]
        # Match verified claims by country or hotspot name tokens
        name_toks = {
            tok.lower()
            for tok in str(h["name"]).replace("&", " ").replace("(", " ").replace(")", " ").split()
            if len(tok) >= 4
        }
        cc = str(h.get("country_iso2") or "").lower()
        near_claims = [
            c
            for c in claims
            if (
                cc
                and len(cc) >= 2
                and cc in f"{c.get('location') or ''} {c.get('subject') or ''}".lower()
            )
            or any(tok in str(c.get("quote") or "").lower() for tok in name_toks)
        ][:5]

        # Match relevant infrastructure references
        exposed_infra: list[dict[str, str]] = [
            {"name": str(ir["name"]), "type": str(ir["layer_type"])}
            for ir in infra_rows
            if any(tok in str(ir["name"]).lower() for tok in name_toks)
        ][:6]
        infra_types: list[str] = [ir["type"] for ir in exposed_infra]

        supporting: list[dict[str, Any]] = []
        missing_or_contra: list[str] = []
        art_ids: set[str] = set(str(a).strip() for a in (h.get("artifact_ids") or []) if a)

        if h.get("gpsjam_cells", 0) > 0:
            supporting.append(
                {
                    "domain": "ew_gnss",
                    "detail": f"{h['gpsjam_cells']} elevated GPSJam H3 r4 cells (n_obs >= 10)",
                }
            )
        if h.get("event_count", 0) > 0:
            supporting.append(
                {
                    "domain": "events",
                    "detail": f"{h['event_count']} bitemporal events within 72h window",
                }
            )
        if h.get("mil_aircraft_count", 0) > 0:
            supporting.append(
                {
                    "domain": "mil_air",
                    "detail": f"{h['mil_aircraft_count']} adsb.lol /v2/mil aircraft tracked",
                }
            )
        for a in near_alerts[:4]:
            supporting.append(
                {
                    "domain": "fusion_alert",
                    "detail": f"{a['alert_type']}: {a['title']}",
                    "severity": a["severity"],
                }
            )
        for cl in near_claims:
            if cl.get("artifact_id"):
                art_ids.add(str(cl["artifact_id"]).strip())

        if h.get("warmup_baseline"):
            missing_or_contra.append(
                "WARMUP_BASELINE: < 7 days of live ADS-B/AIS baseline "
                "accumulated for statistical z-scores."
            )
        if h["level"] == "L4_UNCORROBORATED":
            missing_or_contra.append(
                "Single-channel spike only — lacks independent physical/cyber/crowd corroboration."
            )
        if not near_claims:
            missing_or_contra.append(
                "No verbatim quote-verified claims matched this cluster in the current 72h window."
            )
        if h.get("mil_aircraft_count", 0) == 0:
            missing_or_contra.append("No adsb.lol military tracks observed inside bbox.")

        tier = str(h["level"])
        if tier == "L0_NORMAL":
            tier = "L1_WATCH"
        dom_str = ", ".join(h.get("signal_domains") or []) or "multi-signal"
        headline = f"{h['name']} — {tier} ({dom_str})"
        cid = f"conc:{h['hotspot_id']}"
        hyp = _hypothesis_for(h, infra_types, near_alerts)

        card = {
            "conclusion_id": cid,
            "t_k": tk.isoformat(),
            "t_v": ev_cutoff.isoformat(),
            "hotspot_id": h["hotspot_id"],
            "headline": headline[:180],
            "confidence_tier": tier,
            "supporting_signals": supporting,
            "contradicting_or_missing_signals": missing_or_contra,
            "linked_entities": [{"name": e["name"], "type": e["type"]} for e in near_ents]
            + (
                [
                    {"name": f"{ce['src']} → {ce['dst']}", "type": ce["edge_type"]}
                    for ce in corp_edges[:2]
                ]
                if h["kind"] == "theater"
                else []
            ),
            "exposed_infrastructure": exposed_infra,
            "verified_claims": [
                {
                    "extractor": c["extractor"],
                    "subject": c["subject"],
                    "predicate": c["predicate"],
                    "object": c["object"],
                    "quote": c["quote"],
                    "artifact_id": c["artifact_id"],
                }
                for c in near_claims
            ],
            "downstream_impact_hypothesis": hyp,
            "artifact_ids": sorted(art_ids)[:20],
            "engine_version": ENGINE_VERSION,
        }
        cards.append(card)

    if persist and cards:
        with conn.transaction(), conn.cursor() as cur:
            for c in cards:
                cur.execute(
                    """
                    INSERT INTO conclusions (
                        conclusion_id, t_k, t_v, hotspot_id, headline, confidence_tier,
                        supporting_signals, contradicting_or_missing_signals,
                        linked_entities, exposed_infrastructure, verified_claims,
                        downstream_impact_hypothesis, artifact_ids, engine_version
                    ) VALUES (
                        %s, %s, %s, %s, %s, %s,
                        %s::jsonb, %s::jsonb,
                        %s::jsonb, %s::jsonb, %s::jsonb,
                        %s, %s, %s
                    )
                    ON CONFLICT (conclusion_id, t_k) DO NOTHING
                    """,
                    (
                        c["conclusion_id"],
                        tk,
                        tk,
                        c["hotspot_id"],
                        c["headline"],
                        c["confidence_tier"],
                        json.dumps(c["supporting_signals"]),
                        json.dumps(c["contradicting_or_missing_signals"]),
                        json.dumps(c["linked_entities"]),
                        json.dumps(c["exposed_infrastructure"]),
                        json.dumps(c["verified_claims"]),
                        c["downstream_impact_hypothesis"],
                        c["artifact_ids"],
                        c["engine_version"],
                    ),
                )
    return cards
