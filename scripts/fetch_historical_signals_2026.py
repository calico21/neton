#!/usr/bin/env python3
"""Fetch real 2026 historical signal slices for the 14-case benchmark into cache_v3/.

Reuses the existing 879 GDELT 2.0 14-day slices in `cache/`. Fetches strictly bounded,
polite slices from reachable 2026 archives verified in Phase 0:
  - USGS FDSN seismic (`GEOPHYSICAL`)
  - RIPEstat hourly `country-routing-stats` (`EW_NET` BGP microstructure)
  - Wikimedia multilingual revisions (`CONTEXT_ONLY`, curated pre-existing entities)
  - IEM historical ASOS/METAR + Open-Meteo Marine wave heights (`ENVIRONMENTAL_GATE`)
  - UK FCDO dated `change_history` (optional institutional context)
  - Records `MISSING_HISTORICAL` explicitly for Polymarket pre-Dec-2026 trade trails,
    ADS-B, AIS, GPSJam, and Space-Track.
"""

from __future__ import annotations

import json
import sys
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from pipeline.signals.connectors.context import (  # noqa: E402
    fetch_wikimedia_revisions,
    load_wiki_entities,
)
from pipeline.signals.connectors.ew_net import fetch_ripestat_country_stats  # noqa: E402
from pipeline.signals.connectors.gates import (  # noqa: E402
    THEATER_METAR_STATIONS,
    fetch_iem_metar_history,
    fetch_marine_wave_history,
)
from pipeline.signals.connectors.geophysical import fetch_seismic_events  # noqa: E402
from pipeline.signals.connectors.institutional import fetch_uk_fcdo_history  # noqa: E402

MANIFEST_PATH = ROOT / "data" / "backtests" / "historical_2026_cases.json"
CACHE_V3_DIR = ROOT / "data" / "backtests" / "historical_2026" / "cache_v3"
HTTP_CACHE_DIR = CACHE_V3_DIR / "http"

_COUNTRY_MARINE_PTS: dict[str, tuple[float, float]] = {
    "CU": (23.25, -82.38),
    "IR": (26.55, 56.25),
    "SY": (35.53, 35.75),
    "VE": (10.65, -66.95),
}
_UK_FCDO_SLUGS: dict[str, str] = {
    "CU": "cuba",
    "IR": "iran",
    "SY": "syria",
    "VE": "venezuela",
    "IL": "israel",
    "LB": "lebanon",
}


def _parse_utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts.replace("Z", "+00:00"))
    return dt.replace(tzinfo=UTC) if dt.tzinfo is None else dt.astimezone(UTC)


def main() -> int:
    CACHE_V3_DIR.mkdir(parents=True, exist_ok=True)
    HTTP_CACHE_DIR.mkdir(parents=True, exist_ok=True)
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))

    # Pre-fetch UK FCDO history once per unique country slug
    fcdo_cache: dict[str, list[dict[str, Any]]] = {}
    for cc, slug in _UK_FCDO_SLUGS.items():
        fcdo_cache[cc] = fetch_uk_fcdo_history(slug, cache_dir=HTTP_CACHE_DIR, allow_network=True)
        time.sleep(0.15)

    summary_rows: list[str] = []
    for case in manifest["cases"]:
        cid = str(case["case_id"])
        out_path = CACHE_V3_DIR / f"{cid}.json"
        t0 = _parse_utc(case["t0_utc"])
        w_start = t0 - timedelta(days=14)
        w_end = t0 + timedelta(hours=2)
        bbox = [float(x) for x in case["bbox"]]
        ccs = [str(x).upper() for x in case.get("country_codes") or []]
        primary_cc = ccs[0] if ccs else "IR"

        # 1. USGS FDSN seismic
        seismic = fetch_seismic_events(
            bbox,
            start_utc=w_start,
            end_utc=w_end,
            cache_dir=HTTP_CACHE_DIR,
            allow_network=True,
            min_mag=1.5,
        )
        time.sleep(0.12)

        # 2. RIPEstat country routing stats (hourly BGP microstructure)
        bgp_stats = fetch_ripestat_country_stats(
            primary_cc,
            start_utc=w_start,
            end_utc=w_end,
            cache_dir=HTTP_CACHE_DIR,
            allow_network=True,
        )
        time.sleep(0.12)

        # 3. Wikimedia multilingual revisions (curated pre-existing entities only)
        wiki_entities = load_wiki_entities(case_id=cid, country_codes=ccs)
        wiki_revs: list[dict[str, Any]] = []
        for lang, titles in wiki_entities.items():
            for title in titles[:2]:
                wiki_revs.extend(
                    fetch_wikimedia_revisions(
                        lang,
                        title,
                        start_utc=w_start,
                        end_utc=w_end,
                        cache_dir=HTTP_CACHE_DIR,
                        allow_network=True,
                        max_revs=100,
                    )
                )
                time.sleep(0.08)

        # 4. IEM historical ASOS/METAR + Open-Meteo marine wave heights
        stations = THEATER_METAR_STATIONS.get(primary_cc, ())
        metar_obs: list[dict[str, Any]] = []
        if stations:
            metar_obs = fetch_iem_metar_history(
                stations[0],
                start_utc=t0 - timedelta(days=6),
                end_utc=w_end,
                cache_dir=HTTP_CACHE_DIR,
                allow_network=True,
                timeout_s=10.0,
            )
            time.sleep(0.12)

        marine_pts: list[dict[str, Any]] = []
        mp = _COUNTRY_MARINE_PTS.get(primary_cc)
        if mp:
            marine_pts = fetch_marine_wave_history(
                mp[0],
                mp[1],
                start_utc=t0 - timedelta(days=6),
                end_utc=t0,
                cache_dir=HTTP_CACHE_DIR,
                allow_network=True,
            )

        # 5. UK FCDO dated advisories filtered into [w_start, t0]
        fcdo_hits = [
            ch
            for ch in fcdo_cache.get(primary_cc, [])
            if ch.get("public_timestamp")
            and w_start <= _parse_utc(ch["public_timestamp"]) <= w_end
        ]

        payload: dict[str, Any] = {
            "case_id": cid,
            "t0_utc": t0.isoformat(),
            "fetched_at": datetime.now(UTC).isoformat(),
            "seismic_events": seismic,
            "bgp_stats": bgp_stats,
            "wikimedia_revisions": wiki_revs,
            "metar_obs": metar_obs,
            "marine_hours": marine_pts,
            "uk_fcdo_changes": fcdo_hits,
            "missing_historical_feeds": [
                "adsb_states",
                "ais_positions",
                "gpsjam_h3",
                "polymarket_v2_trades_hist",
                "space_track_gp_hist",
            ]
            if cid != "strike_01_cuba_havana"
            else ["polymarket_v2_trades_hist", "space_track_gp_hist"],
        }
        out_path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")
        summary_rows.append(
            f"  {cid:<34} seis={len(seismic):>3} bgp={len(bgp_stats):>3} "
            f"wiki={len(wiki_revs):>3} metar={len(metar_obs):>3} "
            f"marine={len(marine_pts):>3} fcdo={len(fcdo_hits):>2}"
        )
        print(summary_rows[-1], flush=True)

    print(f"Fetched v3 historical caches for {len(summary_rows)} cases -> {CACHE_V3_DIR}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
