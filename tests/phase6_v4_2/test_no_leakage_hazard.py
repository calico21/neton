"""Adversarial zero-leakage tests for Neton v4.2 hazard panel & feature builders.

All tests are strictly deterministic and zero-network.
"""

from __future__ import annotations

import json
import math
from datetime import date, timedelta
from pathlib import Path
from typing import Any

import pyarrow.parquet as pq
import pytest

from pipeline.quant.hazard_panel import (
    DEV_END_DATE,
    HOLDOUT_START_DATE,
    THEATER_ORDER,
    build_hazard_panel_v4_2,
    compute_forward_market_targets,
)
from pipeline.quant.models_v4_2 import (
    COMBINED_12_FEATURES,
    MACRO_CROSS_ASSET_FEATURES,
    OSINT_PHYSICAL_RESIDUAL_FEATURES,
)
from pipeline.telemetry.highsnr_v4_2 import (
    CURATED_WIKI_ARTICLES,
    compute_causal_theater_stochastics,
    compute_daily_cross_asset_features,
    compute_gdelt_cameo_daily_features,
    fetch_wikimedia_pageviews_bulk,
)

HAZARD_PANEL_PATH = Path("data/corpus_2020_2026/hazard_panel_v4_2.parquet")

_BANNED_WEATHER_SUBSTRINGS = ("weather_wind", "open_meteo", "wind_speed_10m_max")
_MODEL_WHITELISTS = (
    ("MACRO_CROSS_ASSET_FEATURES", MACRO_CROSS_ASSET_FEATURES),
    ("OSINT_PHYSICAL_RESIDUAL_FEATURES", OSINT_PHYSICAL_RESIDUAL_FEATURES),
    ("COMBINED_12_FEATURES", COMBINED_12_FEATURES),
)


def _business_dates(start: date, count: int) -> list[str]:
    out: list[str] = []
    cur = start
    while len(out) < count:
        if cur.weekday() < 5:
            out.append(cur.isoformat())
        cur += timedelta(days=1)
    return out


def _make_synthetic_yahoo_series(
    dates: list[str],
    *,
    mutate_on: dict[str, float] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Build deterministic multi-symbol Yahoo-format bars with optional multiplier mutation."""
    symbols_base: dict[str, float] = {
        "^OVX": 35.0,
        "^VIX": 18.0,
        "BZ=F": 78.0,
        "CL=F": 74.0,
        "TTF=F": 38.0,
        "NG=F": 2.8,
        "ITA": 120.0,
        "JETS": 20.0,
        "XLE": 85.0,
        "SPY": 480.0,
        "GC=F": 2100.0,
        "BDRY": 12.0,
        "SMH": 190.0,
        "QQQ": 410.0,
    }
    series: dict[str, list[dict[str, Any]]] = {}
    for s_idx, (sym, base) in enumerate(symbols_base.items()):
        bars: list[dict[str, Any]] = []
        for i, d_str in enumerate(dates):
            wave = 1.0 + 0.015 * math.sin(0.21 * i + 0.7 * s_idx) + 0.0008 * i
            price = base * wave
            if mutate_on and d_str in mutate_on:
                price *= mutate_on[d_str]
            bars.append(
                {
                    "date": d_str,
                    "close": round(price, 6),
                    "adjclose": round(price, 6),
                }
            )
        series[sym] = bars
    return series


def _make_synthetic_alfred_vintages(
    dates: list[str],
    *,
    mutate_obs: dict[str, float] | None = None,
    extra_future_vintage: tuple[str, str, float] | None = None,
) -> dict[str, dict[str, list[tuple[str, float]]]]:
    out: dict[str, dict[str, list[tuple[str, float]]]] = {}
    for sid, base, scale in (
        ("DGS10", 3.5, 0.02),
        ("DCOILBRENTEU", 78.0, 0.5),
        ("VIXCLS", 18.0, 0.3),
    ):
        obs: list[tuple[str, float]] = []
        for i, d_str in enumerate(dates):
            val = base + scale * math.sin(0.19 * i) + 0.005 * i
            if mutate_obs and d_str in mutate_obs:
                val += mutate_obs[d_str]
            obs.append((d_str, round(val, 6)))
        # Single vintage stamped at start of each month containing obs <= vintage_date
        v_map: dict[str, list[tuple[str, float]]] = {}
        for v_idx in range(0, len(dates), 20):
            v_date = dates[v_idx]
            v_map[v_date] = [(od, val) for od, val in obs if od <= v_date]
        v_map[dates[-1]] = list(obs)
        if extra_future_vintage is not None:
            fv_date, f_od, f_val = extra_future_vintage
            v_map[fv_date] = [(f_od, f_val)]
        out[sid] = v_map
    return out


def _dump_json_bytes(obj: Any) -> bytes:
    return json.dumps(obj, sort_keys=True, separators=(",", ":")).encode("utf-8")


def test_cross_asset_and_alfred_strict_t_minus_1_byte_identical() -> None:
    """Mutating day t market closes & ALFRED future obs/vintages MUST NOT change t features."""
    bdates = _business_dates(date(2024, 1, 2), 110)
    target_d = bdates[85]
    prev_d = bdates[84]
    future_d = bdates[86]

    base_yahoo = _make_synthetic_yahoo_series(bdates)
    base_alfred = _make_synthetic_alfred_vintages(bdates)
    base_feats = compute_daily_cross_asset_features(base_yahoo, base_alfred, bdates)

    # Aggressive mutation on day t (target_d) and future days (> target_d), plus future vintage.
    mut_yahoo = _make_synthetic_yahoo_series(
        bdates,
        mutate_on={target_d: 9.75, future_d: 0.12, bdates[90]: 5.5},
    )
    mut_alfred = _make_synthetic_alfred_vintages(
        bdates,
        mutate_obs={target_d: 500.0, future_d: -300.0},
        extra_future_vintage=(future_d, prev_d, 9999.0),
    )
    mut_feats = compute_daily_cross_asset_features(mut_yahoo, mut_alfred, bdates)

    assert _dump_json_bytes(base_feats[target_d]) == _dump_json_bytes(mut_feats[target_d])
    assert _dump_json_bytes(base_feats[prev_d]) == _dump_json_bytes(mut_feats[prev_d])

    # Non-vacuous check: mutating day t-1 (completed prior bar) MUST change day t features.
    prev_mut_yahoo = _make_synthetic_yahoo_series(bdates, mutate_on={prev_d: 4.0})
    prev_mut_feats = compute_daily_cross_asset_features(prev_mut_yahoo, base_alfred, bdates)
    assert _dump_json_bytes(base_feats[target_d]) != _dump_json_bytes(prev_mut_feats[target_d])


def test_gdelt_cameo_strict_t_minus_1_byte_identical() -> None:
    """Mutating day t GDELT CAMEO counts/Goldstein MUST NOT alter day t features."""
    start = date(2024, 3, 1)
    days = [(start + timedelta(days=i)).isoformat() for i in range(60)]
    target_d = days[45]
    prev_d = days[44]

    def _build_rows(mutate_date: str | None, mult: float = 1.0) -> list[dict[str, Any]]:
        rows: list[dict[str, Any]] = []
        for i, d_str in enumerate(days):
            cnt = 40 + (i % 7) * 5
            gs_mean = -2.0 + 0.4 * math.sin(0.3 * i)
            gs_p10 = -6.0 - 0.5 * (i % 3)
            qc3 = 10 + (i % 4)
            qc4 = 6 + (i % 5)
            if mutate_date == d_str:
                cnt = int(cnt * mult)
                gs_mean = -9.9
                gs_p10 = -10.0
                qc3 = 0
                qc4 = 999
            rows.append(
                {
                    "date": d_str,
                    "event_count": cnt,
                    "goldstein_mean": gs_mean,
                    "goldstein_p10": gs_p10,
                    "qc3_count": qc3,
                    "qc4_count": qc4,
                }
            )
        return rows

    base = compute_gdelt_cameo_daily_features({"middle_east_hormuz": _build_rows(None)})
    mut_t = compute_gdelt_cameo_daily_features(
        {"middle_east_hormuz": _build_rows(target_d, mult=50.0)}
    )
    key_t = ("middle_east_hormuz", target_d)
    assert _dump_json_bytes(base[key_t]) == _dump_json_bytes(mut_t[key_t])
    assert base[key_t]["gdelt_missing_flag"] == 0.0
    assert base[key_t]["neg_goldstein_z30"] is not None

    # Non-vacuous check: mutating day t-1 MUST change day t features.
    mut_prev = compute_gdelt_cameo_daily_features(
        {"middle_east_hormuz": _build_rows(prev_d, mult=50.0)}
    )
    assert _dump_json_bytes(base[key_t]) != _dump_json_bytes(mut_prev[key_t])


def test_wikimedia_pageviews_strict_t_minus_1_byte_identical(tmp_path: Path) -> None:
    """Mutating day t Wikimedia pageviews in disk cache MUST NOT alter day t features."""
    start = date(2024, 4, 1)
    days = [(start + timedelta(days=i)).isoformat() for i in range(50)]
    target_d = days[40]
    prev_d = days[39]

    def _populate_cache(root: Path, spike_date: str | None) -> None:
        root.mkdir(parents=True, exist_ok=True)
        for articles in CURATED_WIKI_ARTICLES.values():
            for title in articles:
                items = []
                for i, d_str in enumerate(days):
                    views = 1000 + (i % 11) * 50
                    if spike_date == d_str:
                        views = 5_000_000
                    items.append(
                        {
                            "article": title,
                            "timestamp": d_str.replace("-", "") + "00",
                            "views": views,
                        }
                    )
                (root / f"{title}.json").write_text(
                    json.dumps({"article": title, "items": items}),
                    encoding="utf-8",
                )

    c_base = tmp_path / "wiki_base"
    c_mut_t = tmp_path / "wiki_mut_t"
    c_mut_prev = tmp_path / "wiki_mut_prev"
    _populate_cache(c_base, None)
    _populate_cache(c_mut_t, target_d)
    _populate_cache(c_mut_prev, prev_d)

    res_base = fetch_wikimedia_pageviews_bulk(cache_dir=c_base, pause_s=0.0)
    res_mut_t = fetch_wikimedia_pageviews_bulk(cache_dir=c_mut_t, pause_s=0.0)
    res_mut_prev = fetch_wikimedia_pageviews_bulk(cache_dir=c_mut_prev, pause_s=0.0)

    assert res_base["fetched_live"] == 0
    key_t = ("middle_east_hormuz", target_d)
    assert _dump_json_bytes(res_base["features_by_theater_date"][key_t]) == _dump_json_bytes(
        res_mut_t["features_by_theater_date"][key_t]
    )
    assert res_base["features_by_theater_date"][key_t]["wiki_burst_z30"] is not None

    # Non-vacuous check: mutating day t-1 MUST alter day t wiki_burst_z30 & views.
    assert _dump_json_bytes(res_base["features_by_theater_date"][key_t]) != _dump_json_bytes(
        res_mut_prev["features_by_theater_date"][key_t]
    )


def test_hazard_panel_builder_mutations_and_weather_diag_isolation(tmp_path: Path) -> None:
    """Mutating day t market/ALFRED/GDELT/Wiki/weather MUST NOT alter day t model features."""
    start_d = date(2024, 1, 1)
    n_days = 100
    all_dates = [(start_d + timedelta(days=i)).isoformat() for i in range(n_days)]
    bdates = [d for d in all_dates if date.fromisoformat(d).weekday() < 5]
    target_d = bdates[55]
    target_dt = date.fromisoformat(target_d)
    future_dates = [d for d in all_dates if d >= target_d]

    def _setup_workspace(
        ws: Path,
        *,
        mutate_day_t: bool,
        mutate_weather_prev_day: bool,
    ) -> Path:
        h_cache = ws / "hazard_cache"
        c_cache = ws / "corpus_cache"
        (c_cache / "market").mkdir(parents=True, exist_ok=True)
        (c_cache / "kp").mkdir(parents=True, exist_ok=True)
        (h_cache / "gdelt_daily").mkdir(parents=True, exist_ok=True)
        (h_cache / "ripestat_daily").mkdir(parents=True, exist_ok=True)
        (h_cache / "open_meteo_diag").mkdir(parents=True, exist_ok=True)
        (h_cache / "usgs_daily").mkdir(parents=True, exist_ok=True)
        (h_cache / "alfred_quarterly").mkdir(parents=True, exist_ok=True)
        (h_cache / "wikimedia").mkdir(parents=True, exist_ok=True)

        yahoo = _make_synthetic_yahoo_series(
            bdates,
            mutate_on={d: 7.5 for d in future_dates} if mutate_day_t else None,
        )
        (c_cache / "market" / "yahoo_daily.json").write_text(
            json.dumps({"series": yahoo}), encoding="utf-8"
        )
        (c_cache / "kp" / "gfz_kp_2020_2026.json").write_text(
            json.dumps(
                {
                    "status": "OBSERVED",
                    "rows": [[f"{d}T12:00:00Z", 2.0] for d in all_dates],
                }
            ),
            encoding="utf-8",
        )

        # ALFRED quarterly snapshots
        for sid, base in (("DGS10", 3.8), ("DCOILBRENTEU", 79.0), ("VIXCLS", 17.0)):
            obs = [
                [d, round(base + (500.0 if (mutate_day_t and d >= target_d) else 0.01 * i), 4)]
                for i, d in enumerate(all_dates)
            ]
            (h_cache / "alfred_quarterly" / f"{sid}_2024-04-01.json").write_text(
                json.dumps(
                    {
                        "status": "OBSERVED",
                        "vintage_date": "2024-04-01",
                        "observations": obs,
                    }
                ),
                encoding="utf-8",
            )

        # GDELT daily cache
        g_days: dict[str, dict[str, Any]] = {}
        for i, d in enumerate(all_dates):
            spike = mutate_day_t and d >= target_d
            g_days[d] = {
                th: {
                    "zip_ok": True,
                    "event_count": 5000 if spike else 25 + (i % 6),
                    "qc3": 0 if spike else 8,
                    "qc4": 4999 if spike else 4 + (i % 3),
                    "goldstein_mean": -9.5 if spike else -1.5 + 0.2 * math.sin(i),
                    "goldstein_p10": -10.0 if spike else -5.0,
                    "tone_sum": -1000.0 if spike else -40.0,
                    "tone_count": 10,
                    "unique_domains": 12,
                }
                for th in THEATER_ORDER
            }
        (h_cache / "gdelt_daily" / "daily_2024.json").write_text(
            json.dumps({"days": g_days}), encoding="utf-8"
        )

        # RIPEstat, Open-Meteo diag, USGS
        from pipeline.quant.hazard_panel import THEATERS_6

        prev_d_iso = (target_dt - timedelta(days=1)).isoformat()
        for th in THEATER_ORDER:
            stats = [
                {"date": d, "v4_prefixes_ris": 10.0 if (mutate_day_t and d >= target_d) else 1000.0}
                for d in all_dates
            ]
            p_cc = THEATERS_6[th]["primary_cc"]
            (h_cache / "ripestat_daily" / f"{th}_{p_cc}.json").write_text(
                json.dumps({"status": "OBSERVED", "stats": stats}), encoding="utf-8"
            )
            m_rows = []
            for d in all_dates:
                w_val = 20.0
                if mutate_day_t and d >= target_d:
                    w_val = 250.0
                if mutate_weather_prev_day and d == prev_d_iso:
                    w_val = 199.0
                m_rows.append({"date": d, "wind_speed_10m_max": w_val, "precipitation_sum": 1.0})
            (h_cache / "open_meteo_diag" / f"{th}.json").write_text(
                json.dumps({"status": "OBSERVED", "rows": m_rows}), encoding="utf-8"
            )
            (h_cache / "usgs_daily" / f"{th}.json").write_text(
                json.dumps({"status": "OBSERVED", "events": []}), encoding="utf-8"
            )

        # Wikimedia cache
        for articles in CURATED_WIKI_ARTICLES.values():
            for title in articles:
                items = [
                    {
                        "timestamp": d.replace("-", "") + "00",
                        "views": 9_000_000 if (mutate_day_t and d >= target_d) else 1000 + i * 3,
                    }
                    for i, d in enumerate(all_dates)
                ]
                (h_cache / "wikimedia" / f"{title}.json").write_text(
                    json.dumps({"items": items}), encoding="utf-8"
                )

        # Minimal empty registry JSON
        reg_path = ws / "registry.json"
        reg_path.write_text(json.dumps({"events": []}), encoding="utf-8")

        out_pq = ws / "hazard_panel.parquet"
        out_sum = ws / "hazard_summary.json"
        build_hazard_panel_v4_2(
            start_date=all_dates[0],
            end_date=all_dates[-1],
            cache_dir=h_cache,
            corpus_cache_dir=c_cache,
            registry_path=reg_path,
            panel_v4_path=ws / "missing_panel_v4.parquet",
            out_parquet=out_pq,
            out_summary=out_sum,
            skip_gdelt_download=True,
        )
        return out_pq

    pq_base = _setup_workspace(tmp_path / "base", mutate_day_t=False, mutate_weather_prev_day=False)
    pq_mut = _setup_workspace(tmp_path / "mut", mutate_day_t=True, mutate_weather_prev_day=True)

    rows_base = {
        (r["theater"], r["date"]): r for r in pq.read_table(pq_base).to_pylist()
    }
    rows_mut = {
        (r["theater"], r["date"]): r for r in pq.read_table(pq_mut).to_pylist()
    }

    feature_cols = sorted(
        set(MACRO_CROSS_ASSET_FEATURES)
        | set(OSINT_PHYSICAL_RESIDUAL_FEATURES)
        | set(COMBINED_12_FEATURES)
        | {
            "alfred_dgs10_level",
            "alfred_brent_ret_5d",
            "alfred_vix_level",
            "gdelt_event_count",
            "neg_goldstein_mean",
            "hawkes_intensity_proxy",
        }
    )

    for th in THEATER_ORDER:
        rb = rows_base[(th, target_d)]
        rm = rows_mut[(th, target_d)]
        # Weather diagnostic MUST reflect t-1 mutation, confirming mutation took effect.
        assert rb["open_meteo_wind_max_diag"] == 20.0
        assert rm["open_meteo_wind_max_diag"] == 199.0
        # EVERY model feature at t_cutoff = target_d T00:00:00Z MUST be byte-identical.
        b_vec = {k: rb[k] for k in feature_cols}
        m_vec = {k: rm[k] for k in feature_cols}
        assert _dump_json_bytes(b_vec) == _dump_json_bytes(m_vec), f"Leakage detected for {th}"

    # Forward targets at target_d MUST reflect mutated future closes (>= target_d).
    rb_t = rows_base[("middle_east_hormuz", target_d)]
    rm_t = rows_mut[("middle_east_hormuz", target_d)]
    assert rb_t["brent_wti_spread_chg_5d"] != rm_t["brent_wti_spread_chg_5d"]


def test_forward_market_targets_mutate_cleanly_without_feature_drift() -> None:
    """Changing day t+1..t+5 closes must update forward targets, never t-1 features."""
    bdates = _business_dates(date(2024, 1, 2), 110)
    target_d = bdates[80]
    mut_future = {
        bdates[81]: 1.4,
        bdates[82]: 1.8,
        bdates[83]: 2.2,
        bdates[84]: 2.6,
        bdates[85]: 3.0,
    }

    y_base = _make_synthetic_yahoo_series(bdates)
    y_mut = _make_synthetic_yahoo_series(bdates)
    # Apply symbol-distinct multipliers on t+1..t+5 so relative-value spreads don't cancel.
    for s_idx, bars in enumerate(y_mut.values()):
        sym_factor = 1.0 + 0.12 * (s_idx + 1)
        for b in bars:
            if b["date"] in mut_future:
                scaled = round(float(b["close"]) * mut_future[b["date"]] * sym_factor, 6)
                b["close"] = scaled
                b["adjclose"] = scaled
    alfred = _make_synthetic_alfred_vintages(bdates)

    f_base = compute_daily_cross_asset_features(y_base, alfred, bdates)
    f_mut = compute_daily_cross_asset_features(y_mut, alfred, bdates)
    assert _dump_json_bytes(f_base[target_d]) == _dump_json_bytes(f_mut[target_d])

    t_base = compute_forward_market_targets(y_base, bdates)[target_d]
    t_mut = compute_forward_market_targets(y_mut, bdates)[target_d]
    for tgt_key in (
        "ovx_expansion_5d",
        "ttf_ng_vol_expansion_5d",
        "bdry_stress_5d",
        "bdry_vol_ratio_5d",
        "chokepoint_spread_5d",
        "brent_wti_spread_chg_5d",
        "semis_capex_excess_5d",
    ):
        assert t_base[tgt_key] is not None
        assert t_mut[tgt_key] is not None
        assert t_base[tgt_key] != pytest.approx(t_mut[tgt_key], abs=1e-9), (
            f"Forward target {tgt_key} failed to respond to future t+1..t+5 mutation"
        )


def test_causal_theater_stochastics_strictly_forward_only() -> None:
    """Mutating future rows t+1..T-1 must leave BOCPD/Hawkes/HMM outputs at 0..t identical."""
    rows_base = [
        {
            "neg_goldstein_z30": math.sin(0.3 * i),
            "brent_wti_z60": math.cos(0.2 * i),
            "event_count": 20 + (i % 5),
            "material_conflict_ratio": 0.25,
            "wiki_burst_z30": 0.1 * (i % 4),
            "bgp_pfx_drop_z30": 0.0,
        }
        for i in range(40)
    ]
    rows_mut = [dict(r) for r in rows_base]
    cut = 24
    for i in range(cut + 1, len(rows_mut)):
        rows_mut[i]["neg_goldstein_z30"] = 12.0
        rows_mut[i]["brent_wti_z60"] = 12.0
        rows_mut[i]["event_count"] = 5000
        rows_mut[i]["material_conflict_ratio"] = 1.0

    out_base = compute_causal_theater_stochastics(rows_base)
    out_mut = compute_causal_theater_stochastics(rows_mut)
    assert _dump_json_bytes(out_base[: cut + 1]) == _dump_json_bytes(out_mut[: cut + 1])
    assert _dump_json_bytes(out_base[cut + 1 :]) != _dump_json_bytes(out_mut[cut + 1 :])


def test_model_whitelists_strictly_exclude_weather_diagnostics() -> None:
    """PREREGISTRATION_V4_2 §1.1: weather_wind_max / open_meteo_* banned from ALL whitelists."""
    for name, feats in _MODEL_WHITELISTS:
        for feat in feats:
            fl = feat.lower()
            for banned in _BANNED_WEATHER_SUBSTRINGS:
                assert banned not in fl, f"Banned weather feature {feat!r} in {name}"
    assert len(MACRO_CROSS_ASSET_FEATURES) == 10
    assert len(OSINT_PHYSICAL_RESIDUAL_FEATURES) == 10
    assert len(COMBINED_12_FEATURES) == 12


@pytest.mark.skipif(
    not HAZARD_PANEL_PATH.exists(),
    reason="hazard_panel_v4_2.parquet not present on disk",
)
def test_hazard_panel_on_disk_split_integrity_and_no_overlap() -> None:
    """Verify sealed DEV vs HOLDOUT_2026 split boundary, uniqueness, and no weather leakage."""
    table = pq.read_table(HAZARD_PANEL_PATH)
    cols = set(table.column_names)
    for _, feats in _MODEL_WHITELISTS:
        for f in feats:
            assert f in cols, f"Whitelist feature {f!r} missing from hazard_panel_v4_2.parquet"

    rows = table.to_pylist()
    assert len(rows) > 0

    dev_dates: set[str] = set()
    holdout_dates: set[str] = set()
    keys_seen: set[tuple[str, str]] = set()
    for r in rows:
        key = (str(r["theater"]), str(r["date"]))
        assert key not in keys_seen, f"Duplicate theater-date row: {key}"
        keys_seen.add(key)

        d_str = str(r["date"])
        split = str(r["split"])
        assert str(r["t_cutoff_utc"]) == f"{d_str}T00:00:00Z"
        if split == "DEV_WALKFORWARD":
            assert d_str <= DEV_END_DATE, f"DEV row leaked into 2026: {d_str}"
            dev_dates.add(d_str)
        elif split == "SEALED_HOLDOUT_2026":
            assert d_str >= HOLDOUT_START_DATE, f"HOLDOUT row leaked into DEV: {d_str}"
            holdout_dates.add(d_str)
        else:
            pytest.fail(f"Unexpected split value: {split!r}")

    assert dev_dates and holdout_dates
    assert dev_dates.isdisjoint(holdout_dates)
    assert max(dev_dates) <= "2025-12-31"
    assert min(holdout_dates) >= "2026-01-01"
