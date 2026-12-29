"""Adversarial QA tests for bitemporal T_k lags, censoring, and purged date CV."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path

import numpy as np
import pyarrow.compute as pc
import pyarrow.parquet as pq

from pipeline.v5_ultra.contracts import (
    cot_first_tradable_date,
    cot_publication_t_k_utc,
    portwatch_first_tradable_date,
    portwatch_publication_t_k_utc,
)
from pipeline.v5_ultra.cv_utils import (
    right_censor_targets,
    to_utc_day_array,
    v5_purged_date_splits,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
MARKET_MICRO_PATH = REPO_ROOT / "data" / "v5_ultra" / "market_micro_2019_2026.parquet"
PORTWATCH_PATH = REPO_ROOT / "data" / "v5_ultra" / "portwatch_chokepoints_2019_2026.parquet"

ENERGY_COT_CONTRACTS = {"WTI", "HO", "RBOB", "NATGAS"}
EQUITY_COT_CONTRACTS = {"SP500", "NDX"}


def test_cot_publication_lag_est_and_edt_safety() -> None:
    """Tuesday T_v maps to Friday 20:30 UTC -> Monday (>= 6 calendar days) in EST & EDT."""
    tuesdays = [
        date(2024, 2, 27),  # EST leap year
        date(2024, 12, 31),  # EST year boundary
        date(2025, 1, 7),  # EST
        date(2025, 3, 11),  # post-DST spring forward (EDT)
        date(2025, 6, 10),  # EDT mid-summer
        date(2025, 11, 4),  # post-DST fall back (EST)
        date(2025, 12, 9),  # EST
    ]
    for tue in tuesdays:
        assert tue.weekday() == 1
        pub = cot_publication_t_k_utc(tue)
        tradable = cot_first_tradable_date(tue)
        assert pub.tzinfo == UTC
        assert pub.weekday() == 4, f"Expected Friday for {tue}, got {pub}"
        assert (pub.hour, pub.minute, pub.second) == (20, 30, 0)
        assert (pub.date() - tue).days == 3
        assert tradable.weekday() == 0, f"Expected Monday for {tue}, got {tradable}"
        assert (tradable - tue).days == 6

    # Non-Tuesday inputs must never leak the same-week Friday release (< 3d).
    for offset in range(14):
        d = date(2025, 6, 2) + timedelta(days=offset)
        pub = cot_publication_t_k_utc(d)
        tradable = cot_first_tradable_date(d)
        assert pub.weekday() == 4
        assert (pub.date() - d).days >= 3
        assert tradable.weekday() == 0
        assert (tradable - d).days >= 6


def test_portwatch_publication_lag_every_weekday_no_same_day_leak() -> None:
    """Every weekday T_v maps to the strictly subsequent Tuesday 14:00 UTC -> Wednesday."""
    start = date(2025, 3, 3)  # Monday
    seen_weekdays: set[int] = set()
    for offset in range(14):
        obs = start + timedelta(days=offset)
        seen_weekdays.add(obs.weekday())
        pub = portwatch_publication_t_k_utc(obs)
        tradable = portwatch_first_tradable_date(obs)
        assert pub.tzinfo == UTC
        assert pub.weekday() == 1, f"Expected Tuesday release for {obs}, got {pub}"
        assert (pub.hour, pub.minute, pub.second) == (14, 0, 0)
        delta_pub = (pub.date() - obs).days
        assert 1 <= delta_pub <= 7
        if obs.weekday() == 1:
            # Explicit no-same-day-leak check when T_v itself is Tuesday.
            assert delta_pub == 7
            assert (tradable - obs).days == 8
        assert tradable.weekday() == 2, f"Expected Wednesday tradable for {obs}, got {tradable}"
        assert tradable > pub.date()
        assert (tradable - obs).days >= 2
    assert seen_weekdays == set(range(7))


def test_right_censor_targets_incomplete_ones_and_zeros() -> None:
    """Incomplete forward windows past observed_through become None for both 1s and 0s."""
    observed_through = date(2025, 12, 31)
    dates = [
        date(2025, 12, 24),  # +5 = Dec 29 <= Dec 31 (complete 1)
        date(2025, 12, 25),  # +5 = Dec 30 <= Dec 31 (complete 0)
        date(2025, 12, 26),  # +5 = Dec 31 == Dec 31 (boundary complete 1)
        date(2025, 12, 27),  # +5 = Jan 01 > Dec 31 (incomplete 1 -> MUST censor!)
        date(2025, 12, 28),  # +5 = Jan 02 > Dec 31 (incomplete 0 -> MUST censor!)
        date(2025, 12, 29),  # +5 = Jan 03 > Dec 31 (incomplete 1 -> MUST censor!)
        date(2025, 12, 30),  # +5 = Jan 04 > Dec 31 (incomplete 0 -> MUST censor!)
        date(2025, 12, 23),  # explicit None stays None
        date(2025, 12, 22),  # explicit NaN becomes None
    ]
    values: list[float | int | None] = [1, 0, 1, 1, 0, 1, 0, None, float("nan")]
    censored = right_censor_targets(
        dates, values, horizon_days=5, observed_through=observed_through
    )
    assert censored == [1.0, 0.0, 1.0, None, None, None, None, None, None]

    # Also verify ISO string dates work identically.
    censored_iso = right_censor_targets(
        [d.isoformat() for d in dates],
        values,
        horizon_days=5,
        observed_through=observed_through,
    )
    assert censored_iso == censored


def test_market_micro_parquet_cot_lags_and_boat_inception() -> None:
    """Real market_micro parquet has 0 COT/bar lookahead leaks and masks BOAT < inception+60d."""
    assert MARKET_MICRO_PATH.exists(), f"Missing {MARKET_MICRO_PATH}"
    cols = [
        "date",
        "symbol",
        "is_investable",
        "days_since_inception",
        "prev_bar_date",
        "cot_contract",
        "cot_report_date",
        "cot_first_tradable_date",
    ]
    tbl = pq.read_table(MARKET_MICRO_PATH, columns=cols)
    assert tbl.num_rows > 0

    dates = tbl["date"].to_pylist()
    prev_bars = tbl["prev_bar_date"].to_pylist()
    cot_contracts = tbl["cot_contract"].to_pylist()
    cot_reports = tbl["cot_report_date"].to_pylist()
    cot_tradables = tbl["cot_first_tradable_date"].to_pylist()

    bar_violations = 0
    cot_energy_violations = 0
    cot_equity_violations = 0
    cot_other_violations = 0
    cot_report_lag_violations = 0

    seen_energy: set[str] = set()
    seen_equity: set[str] = set()
    for d_raw, p_raw, c_raw, r_raw, f_raw in zip(
        dates, prev_bars, cot_contracts, cot_reports, cot_tradables, strict=True
    ):
        d_s = str(d_raw)[:10]
        if p_raw is not None and str(p_raw)[:10] >= d_s:
            bar_violations += 1
        if f_raw is not None:
            f_s = str(f_raw)[:10]
            c_s = str(c_raw) if c_raw is not None else ""
            if c_s in ENERGY_COT_CONTRACTS:
                seen_energy.add(c_s)
                if f_s > d_s:
                    cot_energy_violations += 1
            elif c_s in EQUITY_COT_CONTRACTS:
                seen_equity.add(c_s)
                if f_s > d_s:
                    cot_equity_violations += 1
            elif f_s > d_s:
                cot_other_violations += 1
        if r_raw is not None:
            r_d = date.fromisoformat(str(r_raw)[:10])
            d_d = date.fromisoformat(d_s)
            if (d_d - r_d).days < 6:
                cot_report_lag_violations += 1

    assert seen_energy, "Expected energy COT contracts in market_micro parquet"
    assert seen_equity, "Expected equity COT contracts in market_micro parquet"
    assert bar_violations == 0
    assert cot_energy_violations == 0
    assert cot_equity_violations == 0
    assert cot_other_violations == 0
    assert cot_report_lag_violations == 0

    # Verify BOAT late-inception (2021-08-04) is masked out before inception + 60 trading bars.
    boat = tbl.filter(pc.equal(tbl["symbol"], "BOAT"))
    assert boat.num_rows > 0
    b_dates = [str(x)[:10] for x in boat["date"].to_pylist()]
    b_inv = boat["is_investable"].to_pylist()
    b_dsi = boat["days_since_inception"].to_pylist()

    assert min(b_dates) >= "2021-08-04"
    premature = [
        (d, inv, dsi)
        for d, inv, dsi in zip(b_dates, b_inv, b_dsi, strict=True)
        if inv and (dsi is None or int(dsi) < 60 or d < "2021-10-03")
    ]
    assert premature == [], f"BOAT premature investable rows: {premature[:5]}"
    first_inv_date = min(d for d, inv in zip(b_dates, b_inv, strict=True) if inv)
    assert first_inv_date >= "2021-10-28"


def test_portwatch_parquet_weather_and_tk_lags() -> None:
    """Real PortWatch parquet enforces weather_obs_date < obs_date and Wednesday tradable lag."""
    assert PORTWATCH_PATH.exists(), f"Missing {PORTWATCH_PATH}"
    pw = pq.read_table(
        PORTWATCH_PATH,
        columns=["obs_date", "first_tradable_date", "weather_obs_date"],
    )
    assert pw.num_rows > 0
    obs_list = pw["obs_date"].to_pylist()
    ftd_list = pw["first_tradable_date"].to_pylist()
    wobs_list = pw["weather_obs_date"].to_pylist()

    weather_viol = 0
    ftd_viol = 0
    ftd_weekday_viol = 0
    for o_raw, f_raw, w_raw in zip(obs_list, ftd_list, wobs_list, strict=True):
        o_d = o_raw if isinstance(o_raw, date) else date.fromisoformat(str(o_raw)[:10])
        if w_raw is not None:
            w_d = w_raw if isinstance(w_raw, date) else date.fromisoformat(str(w_raw)[:10])
            if w_d >= o_d:
                weather_viol += 1
        if f_raw is not None:
            f_d = f_raw if isinstance(f_raw, date) else date.fromisoformat(str(f_raw)[:10])
            if f_d <= o_d:
                ftd_viol += 1
            if f_d.weekday() != 2:
                ftd_weekday_viol += 1

    assert weather_viol == 0
    assert ftd_viol == 0
    assert ftd_weekday_viol == 0


def test_v5_purged_date_splits_strict_calendar_purge_and_duplicates() -> None:
    """v5_purged_date_splits enforces purge >= max(2*h, 10d), UTC normalization, and no leaks."""
    # Multi-symbol duplicated calendar dates with mixed UTC ISO strings and tz-aware datetimes.
    base_days = [date(2023, 1, 1) + timedelta(days=i) for i in range(180)]
    est = timezone(timedelta(hours=-5))
    panel_dates: list[str | datetime] = []
    for d in base_days:
        # Symbol A: UTC string
        panel_dates.append(f"{d.isoformat()}T00:00:00+00:00")
        # Symbol B: tz-aware datetime in UTC
        panel_dates.append(datetime(d.year, d.month, d.day, 12, 0, tzinfo=UTC))
        # Symbol C: 19:30 EST == 00:30 UTC next day -> tests UTC rollover safety
        prev = d - timedelta(days=1)
        panel_dates.append(datetime(prev.year, prev.month, prev.day, 19, 30, tzinfo=est))

    # Shuffle row order adversarially to prove splitting is strictly by date, NOT row position.
    rng = np.random.default_rng(42)
    perm = rng.permutation(len(panel_dates))
    shuffled_dates = [panel_dates[int(i)] for i in perm]
    day_arr = to_utc_day_array(shuffled_dates)

    # Check both small horizon (triggers 10d floor) and large horizon (triggers 2*h).
    for horizon_days, embargo_days in [(2, 10), (7, 20)]:
        expected_purge = np.timedelta64(max(2 * horizon_days, 10), "D")
        expected_embargo = np.timedelta64(embargo_days, "D")

        for expanding in (True, False):
            splits = v5_purged_date_splits(
                shuffled_dates,
                n_splits=5,
                horizon_days=horizon_days,
                embargo_days=embargo_days,
                expanding=expanding,
            )
            assert len(splits) >= 4
            for tr_idx, va_idx in splits:
                tr_days = day_arr[tr_idx]
                va_days = day_arr[va_idx]
                v_start = va_days.min()
                v_end = va_days.max()

                # Zero overlapping calendar dates (even with duplicate multi-symbol rows).
                assert np.intersect1d(tr_days, va_days).size == 0

                before_tr = tr_days[tr_days <= v_end]
                after_tr = tr_days[tr_days > v_end]
                if before_tr.size > 0:
                    assert (v_start - before_tr.max()) > expected_purge
                if expanding:
                    assert after_tr.size == 0
                elif after_tr.size > 0:
                    assert (after_tr.min() - v_end) > expected_embargo

    # Empty/too-short date inputs return empty split list cleanly.
    short_splits = v5_purged_date_splits(["2024-01-01", "2024-01-02"], n_splits=5)
    assert short_splits == []
