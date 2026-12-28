"""INSTITUTIONAL domain connector: coordinated travel/embassy advisories (US State, UK FCDO)."""

from __future__ import annotations

import json
import re
import xml.etree.ElementTree as ET
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx

from pipeline.signals.baseline import clamp_score
from pipeline.signals.connectors._common import (
    SIGNAL_CACHE_DIR,
    USER_AGENT,
    as_utc,
    cache_read,
    cache_write,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
)
from pipeline.signals.contract import (
    BaselineMode,
    Cadence,
    ConnectorStatus,
    Direction,
    DomainId,
    SignalReading,
    SignalRole,
)

INSTITUTIONAL_CFG_PATH = Path("data/configs/institutional_feeds.json")
US_STATE_RSS_URL = "https://travel.state.gov/_res/rss/TAsTWs.xml"
UK_FCDO_BASE_URL = "https://www.gov.uk/api/content/foreign-travel-advice"

_ALERT_UPGRADE_RE = re.compile(
    r"\b(do\s+not\s+travel|ordered\s+departure|authorized\s+departure|evacuat\w*|"
    r"leave\s+(?:immediately|now)|level\s+4|advise\s+against\s+all\s+travel|"
    r"suspend\w*\s+(?:operations|flights|embassy))\b",
    re.IGNORECASE,
)


def parse_us_state_rss(xml_text: str) -> list[dict[str, Any]]:
    """Parse US State Dept Travel Advisories RSS items."""
    out: list[dict[str, Any]] = []
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []
    for item in root.findall(".//item"):
        title = (item.findtext("title") or "").strip()
        pub = (item.findtext("pubDate") or "").strip()
        desc = (item.findtext("description") or "").strip()
        if not title:
            continue
        out.append(
            {
                "source": "us_state_travel",
                "title": title,
                "pub_date": pub,
                "is_severe": bool(_ALERT_UPGRADE_RE.search(f"{title} {desc}")),
            }
        )
    return out


def fetch_uk_fcdo_history(
    country_slug: str,
    *,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 8.0,
) -> list[dict[str, Any]]:
    """Fetch UK FCDO dated travel advice change history (free public JSON)."""
    slug = country_slug.strip().lower()
    cpath = cache_dir / f"uk_fcdo_{slug}.json"
    cached = cache_read(cpath, max_age_s=6 * 3600.0)
    if cached and isinstance(cached.get("changes"), list):
        return list(cached["changes"])
    if not allow_network or cb_is_open("uk_fcdo"):
        return []

    try:
        resp = httpx.get(
            f"{UK_FCDO_BASE_URL}/{slug}",
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        changes_raw = ((resp.json() or {}).get("details") or {}).get("change_history") or []
        changes = [
            {
                "source": "uk_fcdo_travel",
                "country_slug": slug,
                "public_timestamp": str(ch.get("public_timestamp") or ""),
                "note": str(ch.get("note") or ""),
                "is_severe": bool(_ALERT_UPGRADE_RE.search(str(ch.get("note") or ""))),
            }
            for ch in changes_raw
            if isinstance(ch, dict)
        ]
        cb_record_ok("uk_fcdo")
        cache_write(cpath, {"fetched_at": datetime.now(UTC).isoformat(), "changes": changes})
        return changes
    except Exception:
        cb_record_fail("uk_fcdo")
        return []


def fetch_us_state_advisories(
    *,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 8.0,
) -> list[dict[str, Any]]:
    """Fetch live US State Dept Travel Advisories RSS (polite 6h cache)."""
    cpath = cache_dir / "us_state_rss.json"
    cached = cache_read(cpath, max_age_s=6 * 3600.0)
    if cached and isinstance(cached.get("items"), list):
        return list(cached["items"])
    if not allow_network or cb_is_open("us_state_rss"):
        return []

    try:
        resp = httpx.get(US_STATE_RSS_URL, timeout=timeout_s, headers={"User-Agent": USER_AGENT})
        resp.raise_for_status()
        items = parse_us_state_rss(resp.text)
        cb_record_ok("us_state_rss")
        cache_write(cpath, {"fetched_at": datetime.now(UTC).isoformat(), "items": items})
        return items
    except Exception:
        cb_record_fail("us_state_rss")
        return []


def detect_coordinated_upgrades(
    advisories: list[dict[str, Any]],
    *,
    t_c: datetime,
    window_hours: int = 72,
) -> dict[str, Any]:
    """Detect coordinated multi-country severe advisory upgrades within `window_hours` <= `t_c`."""
    tc = as_utc(t_c)
    win_start = tc - timedelta(hours=window_hours)
    sources_upgrading: set[str] = set()
    ev_ids: list[str] = []
    for adv in advisories:
        ts_raw = adv.get("public_timestamp") or adv.get("timestamp")
        if not ts_raw:
            continue
        try:
            dt_u = as_utc(datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")))
        except ValueError:
            continue
        if dt_u > tc or dt_u < win_start:
            continue
        if adv.get("is_severe"):
            src = str(adv.get("source") or "gov")
            sources_upgrading.add(src)
            ev_ids.append(f"adv:{src}:{dt_u.date().isoformat()}")

    coordinated = len(sources_upgrading) >= 2
    return {
        "coordinated": coordinated,
        "upgrading_sources": sorted(sources_upgrading),
        "evidence_ids": sorted(set(ev_ids))[:4],
        "score": clamp_score(0.80 if coordinated else (0.45 if sources_upgrading else 0.0)),
    }


def load_institutional_feed_config(path: Path = INSTITUTIONAL_CFG_PATH) -> dict[str, Any]:
    """Load declarative institutional feed registry JSON."""
    if not path.exists():
        return {"travel_feeds": [], "maritime_feeds": [], "status_pages": []}
    return dict(json.loads(path.read_text(encoding="utf-8")))


def build_institutional_reading(
    advisories: list[dict[str, Any]],
    *,
    t_v: datetime,
    t_k: datetime,
) -> tuple[SignalReading, dict[str, Any]]:
    """Build `INSTITUTIONAL` reading from verified travel/embassy advisory events."""
    info = detect_coordinated_upgrades(advisories, t_c=t_v)
    return (
        SignalReading(
            connector_id="institutional_travel",
            domain=DomainId.INSTITUTIONAL,
            sub_signal="coordinated_travel_advisory",
            cadence=Cadence.MEDIUM_6_24H,
            role=SignalRole.CORROBORATOR,
            value=float(len(info["upgrading_sources"])),
            baseline_days=0.0,
            baseline_mode=BaselineMode.FLAT_14D,
            anomaly_score=float(info["score"]),
            direction=Direction.ESCALATING if info["upgrading_sources"] else Direction.NEUTRAL,
            status=ConnectorStatus.LIVE if advisories else ConnectorStatus.WARMUP,
            is_optional=True,
            event_time=as_utc(t_v),
            ingested_at=as_utc(t_k),
            evidence_ids=list(info["evidence_ids"]),
        ),
        info,
    )
