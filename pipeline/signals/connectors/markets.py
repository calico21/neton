"""MARKETS_BEHAVIOR connector: Polymarket v2 prices, trade microstructure & divergence."""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal

import duckdb
import httpx

from pipeline.signals.baseline import clamp_score
from pipeline.signals.connectors._common import (
    DEFAULT_SILVER_DIR,
    SIGNAL_CACHE_DIR,
    USER_AGENT,
    as_utc,
    cache_read,
    cache_write,
    cb_is_open,
    cb_record_fail,
    cb_record_ok,
    parquet_glob,
    slug_hash,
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

POLYMARKET_SEARCH_URL = "https://gamma-api.polymarket.com/public-search"
POLYMARKET_PRICES_URL = "https://data-api.polymarket.com/v2/prices-history"
POLYMARKET_TRADES_URL = "https://data-api.polymarket.com/v2/trades"

MarketSignal = Literal["CONFIRMING", "DECOUPLING_SPIN", "NEUTRAL", "UNAVAILABLE"]


def compute_trade_microstructure(trades: list[dict[str, Any]]) -> dict[str, Any]:
    """Compute taker wallet concentration (HHI, top-3 share) & off-hours accumulation ratio."""
    if not trades:
        return {
            "status": "NO_TRADES",
            "trade_count": 0,
            "wallet_hhi": 0.0,
            "top3_share": 0.0,
            "off_hours_share": 0.0,
            "silent_accumulation": False,
        }

    vol_by_wallet: dict[str, float] = defaultdict(float)
    total_vol = 0.0
    off_hours_vol = 0.0
    for tr in trades:
        w = str(tr.get("proxy_wallet") or "").strip().lower() or "anon"
        size = float(tr.get("size") or 0.0)
        price = float(tr.get("price") or 0.5)
        usd = max(0.0, size * price)
        vol_by_wallet[w] += usd
        total_vol += usd
        ts_raw = tr.get("timestamp")
        if ts_raw is not None:
            try:
                dt_u = (
                    datetime.fromtimestamp(int(ts_raw), tz=UTC)
                    if isinstance(ts_raw, (int, float))
                    else as_utc(datetime.fromisoformat(str(ts_raw).replace("Z", "+00:00")))
                )
                if 0 <= dt_u.hour <= 6:
                    off_hours_vol += usd
            except (TypeError, ValueError):
                pass

    if total_vol <= 0.0:
        return {
            "status": "ZERO_VOLUME",
            "trade_count": len(trades),
            "wallet_hhi": 0.0,
            "top3_share": 0.0,
            "off_hours_share": 0.0,
            "silent_accumulation": False,
        }

    shares = sorted((v / total_vol for v in vol_by_wallet.values()), reverse=True)
    hhi = round(sum(s * s for s in shares), 4)
    top3 = round(sum(shares[:3]), 4)
    off_share = round(off_hours_vol / total_vol, 4)
    silent_acc = len(trades) >= 10 and (hhi >= 0.25 or top3 >= 0.65) and off_share >= 0.35

    return {
        "status": "OK",
        "trade_count": len(trades),
        "unique_wallets": len(vol_by_wallet),
        "total_usd_proxy": round(total_vol, 2),
        "wallet_hhi": hhi,
        "top3_share": top3,
        "off_hours_share": off_share,
        "silent_accumulation": silent_acc,
    }


def fetch_polymarket_trades(
    *,
    condition_id: str | None = None,
    limit: int = 100,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Fetch read-only Polymarket `/v2/trades` snapshot for microstructure analysis."""
    key = condition_id or "global_latest"
    cpath = cache_dir / f"pm_trades_{slug_hash(key)}.json"
    cached = cache_read(cpath, max_age_s=1800.0)
    if cached:
        return cached
    if not allow_network or cb_is_open("polymarket_trades"):
        return {"status": "SKIPPED_CACHE_ONLY", "trades": []}

    params: dict[str, Any] = {"limit": min(250, limit)}
    if condition_id:
        params["market"] = condition_id
    try:
        resp = httpx.get(
            POLYMARKET_TRADES_URL,
            params=params,
            timeout=timeout_s,
            headers={"User-Agent": USER_AGENT},
        )
        resp.raise_for_status()
        rows = (resp.json() or {}).get("data") or []
        compact = [
            {
                "proxy_wallet": str(r.get("proxy_wallet") or ""),
                "side": str(r.get("side") or ""),
                "size": float(r.get("size") or 0.0),
                "price": float(r.get("price") or 0.0),
                "timestamp": r.get("timestamp"),
                "slug": str(r.get("slug") or ""),
            }
            for r in rows
            if isinstance(r, dict)
        ]
        payload = {
            "status": "OK",
            "fetched_at": datetime.now(UTC).isoformat(),
            "trades": compact,
            "microstructure": compute_trade_microstructure(compact),
        }
        cb_record_ok("polymarket_trades")
        cache_write(cpath, payload)
        return payload
    except Exception as exc:
        cb_record_fail("polymarket_trades")
        return {"status": f"ERROR:{type(exc).__name__}", "trades": []}


def fetch_prediction_market_signal(
    query: str,
    *,
    theater_iso2: str | None = None,
    t_c: datetime | None = None,
    rhetoric_elevated: bool = False,
    silver_dir: Path = DEFAULT_SILVER_DIR,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = True,
    timeout_s: float = 8.0,
) -> dict[str, Any]:
    """Read-only Polymarket odds trend strictly <= `t_c` (local Silver first, then public API)."""
    cutoff = as_utc(t_c or datetime.now(UTC))
    win_start = cutoff - timedelta(hours=72)

    if theater_iso2:
        glob_mv = parquet_glob(silver_dir, "macro_vintages")
        if glob_mv:
            try:
                dcon = duckdb.connect()
                try:
                    rows = dcon.execute(
                        f"""
                        SELECT series_id, event_time, value
                        FROM read_parquet('{glob_mv}', union_by_name=true)
                        WHERE source_id = 'polymarket'
                          AND event_time <= ? AND ingested_at <= ?
                          AND event_time >= ?
                          AND UPPER(series_id) LIKE ?
                        ORDER BY event_time ASC
                        """,
                        [cutoff, cutoff, win_start, f"%:{theater_iso2.upper()}"],
                    ).fetchall()
                finally:
                    dcon.close()
                if len(rows) >= 2:
                    by_series: dict[str, list[float]] = {}
                    for sid, _et, val in rows:
                        if val is not None:
                            by_series.setdefault(str(sid), []).append(float(val))
                    best_sid, best_vals = max(
                        by_series.items(),
                        key=lambda kv: abs(kv[1][-1] - kv[1][0]) if len(kv[1]) >= 2 else -1.0,
                    )
                    if len(best_vals) >= 2:
                        p_first, p_last = best_vals[0], best_vals[-1]
                        delta = round(p_last - p_first, 4)
                        # Cross-market sibling divergence: check if series disagree on sign
                        deltas = [v[-1] - v[0] for v in by_series.values() if len(v) >= 2]
                        has_div = bool(
                            len(deltas) >= 2
                            and any(d >= 0.05 for d in deltas)
                            and any(d <= -0.05 for d in deltas)
                        )
                        sig: MarketSignal = "NEUTRAL"
                        if delta >= 0.06 or (p_last >= 0.55 and delta >= 0.02):
                            sig = "CONFIRMING"
                        elif rhetoric_elevated and (delta <= -0.04 or p_last <= 0.22):
                            sig = "DECOUPLING_SPIN"
                        return {
                            "status": "OK_SILVER",
                            "signal": sig,
                            "source": "polymarket_silver",
                            "market_slug": best_sid,
                            "p_latest": round(p_last, 4),
                            "delta_72h": delta,
                            "points_72h": len(best_vals),
                            "sibling_divergence": has_div,
                        }
            except Exception:
                pass

    cpath = cache_dir / f"market_{slug_hash(query)}.json"
    cached = cache_read(cpath, max_age_s=6 * 3600.0 if t_c is None else 0.0)
    points: list[dict[str, Any]] = []
    market_slug: str | None = None

    if cached and cached.get("status") == "OK":
        points = list(cached.get("points") or [])
        market_slug = cached.get("market_slug")
    elif allow_network and not cb_is_open("polymarket"):
        try:
            sr = httpx.get(
                POLYMARKET_SEARCH_URL,
                params={"q": query},
                timeout=timeout_s,
                headers={"User-Agent": USER_AGENT},
            )
            sr.raise_for_status()
            events = (sr.json() or {}).get("events") or []
            chosen_token: str | None = None
            for ev in events:
                if not isinstance(ev, dict):
                    continue
                title = str(ev.get("title") or "").lower()
                if any(bad in title for bad in ("esport", "counter-strike", "nba", "nfl")):
                    continue
                for mkt in ev.get("markets") or []:
                    if not isinstance(mkt, dict):
                        continue
                    clob_raw = mkt.get("clobTokenIds")
                    token_ids: list[str] = []
                    if isinstance(clob_raw, list):
                        token_ids = [str(x) for x in clob_raw]
                    elif isinstance(clob_raw, str) and clob_raw.startswith("["):
                        try:
                            parsed_ids = json.loads(clob_raw)
                            if isinstance(parsed_ids, list):
                                token_ids = [str(x) for x in parsed_ids]
                        except Exception:
                            token_ids = []
                    if token_ids:
                        chosen_token = token_ids[0]
                        market_slug = str(ev.get("slug") or mkt.get("slug") or query)
                        break
                if chosen_token:
                    break

            if chosen_token:
                pr = httpx.get(
                    POLYMARKET_PRICES_URL,
                    params={"market": chosen_token, "interval": "all"},
                    timeout=timeout_s,
                    headers={"User-Agent": USER_AGENT},
                )
                if pr.status_code == 200:
                    doc = pr.json() or {}
                    for pt in doc.get("data") or doc.get("history") or []:
                        ts_raw = pt.get("timestamp") if "timestamp" in pt else pt.get("t")
                        p_raw = pt.get("price") if "price" in pt else pt.get("p")
                        if ts_raw is None or p_raw is None:
                            continue
                        points.append(
                            {
                                "ts": datetime.fromtimestamp(int(ts_raw), tz=UTC).isoformat(),
                                "p": round(float(p_raw), 4),
                            }
                        )
            cb_record_ok("polymarket")
            cache_write(
                cpath,
                {
                    "status": "OK",
                    "fetched_at": datetime.now(UTC).isoformat(),
                    "query": query,
                    "source": "polymarket",
                    "market_slug": market_slug,
                    "points": points,
                },
            )
        except Exception as exc:
            cb_record_fail("polymarket")
            return {
                "status": f"ERROR:{type(exc).__name__}",
                "signal": "UNAVAILABLE",
                "source": "polymarket",
                "market_slug": None,
                "delta_72h": None,
            }

    pts_le_tc = [pt for pt in points if datetime.fromisoformat(pt["ts"]) <= cutoff]
    pts_72h = [pt for pt in pts_le_tc if datetime.fromisoformat(pt["ts"]) >= win_start]
    if len(pts_72h) < 2:
        return {
            "status": "MISSING_HISTORICAL" if not pts_le_tc else "INSUFFICIENT_HISTORY",
            "signal": "UNAVAILABLE",
            "source": "polymarket",
            "market_slug": market_slug,
            "delta_72h": None,
        }

    p_first = float(pts_72h[0]["p"])
    p_last = float(pts_72h[-1]["p"])
    delta = round(p_last - p_first, 4)
    signal: MarketSignal = "NEUTRAL"
    if delta >= 0.06 or (p_last >= 0.55 and delta >= 0.02):
        signal = "CONFIRMING"
    elif rhetoric_elevated and (delta <= -0.04 or p_last <= 0.22):
        signal = "DECOUPLING_SPIN"
    return {
        "status": "OK",
        "signal": signal,
        "source": "polymarket",
        "market_slug": market_slug,
        "p_latest": p_last,
        "delta_72h": delta,
        "points_72h": len(pts_72h),
    }


def evaluate_market_reading(
    query: str,
    *,
    theater_iso2: str | None = None,
    t_c: datetime | None = None,
    rhetoric_elevated: bool = False,
    silver_dir: Path = DEFAULT_SILVER_DIR,
    cache_dir: Path = SIGNAL_CACHE_DIR,
    allow_network: bool = False,
) -> tuple[SignalReading, dict[str, Any]]:
    """Emit a unified `SignalReading` for `MARKETS_BEHAVIOR` (corroborator role)."""
    cutoff = as_utc(t_c or datetime.now(UTC))
    res = fetch_prediction_market_signal(
        query,
        theater_iso2=theater_iso2,
        t_c=cutoff,
        rhetoric_elevated=rhetoric_elevated,
        silver_dir=silver_dir,
        cache_dir=cache_dir,
        allow_network=allow_network,
    )
    sig = str(res.get("signal") or "UNAVAILABLE")
    delta_raw = res.get("delta_72h")
    delta = float(delta_raw) if delta_raw is not None else None
    p_latest_raw = res.get("p_latest")
    p_latest = float(p_latest_raw) if p_latest_raw is not None else None

    ok_status = (
        ConnectorStatus.WARMUP if res.get("status") == "OK_SILVER" else ConnectorStatus.LIVE
    )
    if sig == "CONFIRMING":
        direction = Direction.ESCALATING
        score = clamp_score(max(0.55, abs(delta or 0.0) * 4.0))
        status = ok_status
    elif sig == "DECOUPLING_SPIN":
        direction = Direction.STAND_DOWN
        score = clamp_score(max(0.50, abs(delta or 0.0) * 4.0))
        status = ok_status
    elif sig == "NEUTRAL":
        direction = Direction.NEUTRAL
        score = 0.0
        status = ok_status
    else:
        direction = Direction.NEUTRAL
        score = 0.0
        status = ConnectorStatus.DEGRADED

    ev_ids = (
        [f"mkt:{res['market_slug']}"]
        if res.get("market_slug") and sig != "UNAVAILABLE"
        else []
    )
    reading = SignalReading(
        connector_id="macro_vintages",
        domain=DomainId.MARKETS_BEHAVIOR,
        sub_signal="polymarket_odds_trend",
        cadence=Cadence.MEDIUM_6_24H,
        role=SignalRole.CORROBORATOR,
        value=p_latest,
        baseline_days=1.0 if status == ConnectorStatus.WARMUP else 0.0,
        baseline_mode=BaselineMode.WARMUP_SHRINK,
        anomaly_score=score,
        direction=direction,
        status=status,
        event_time=cutoff,
        ingested_at=cutoff,
        evidence_ids=ev_ids,
        missing_reason=None if sig != "UNAVAILABLE" else str(res.get("status")),
    )
    return reading, res
