"""Adversarial T_k lag, bitemporal causality, and right-censoring tests for Neton v6 TITAN."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import numpy as np
import pyarrow.parquet as pq
import pytest

from pipeline.v6_titan.contracts import (
    assert_no_sealed_access,
    cot_first_tradable_date,
    cot_publication_t_k_utc,
    edgar_first_tradable_date,
    portwatch_first_tradable_date,
    portwatch_last_published_obs_date,
    portwatch_publication_t_k_utc,
    purged_date_splits,
    right_censor_targets,
)

MACRO_PARQUET = Path("data/v6_titan/macro_etfs_2010_2026.parquet")
PORTWATCH_PARQUET = Path("data/v6_titan/portwatch_unified_mf.parquet")
EDGAR_PARQUET = Path("data/v6_titan/edgar_events_2010_2026.parquet")


def test_cot_publication_and_first_tradable_date_lags() -> None:
    # Tuesday 2024-01-02 -> Friday 2024-01-05 20:30 UTC -> Monday 2024-01-08 (lag 6d)
    tue = date(2024, 1, 2)
    pub = cot_publication_t_k_utc(tue)
    assert pub == datetime(2024, 1, 5, 20, 30, 0, tzinfo=UTC)
    assert pub.weekday() == 4
    ftd = cot_first_tradable_date(tue)
    assert ftd == date(2024, 1, 8)
    assert ftd.weekday() == 0
    assert (ftd - tue).days >= 6

    # Check across a full year of Tuesdays (DST summer + winter)
    cur = date(2024, 1, 2)
    for _ in range(52):
        p = cot_publication_t_k_utc(cur)
        f = cot_first_tradable_date(cur)
        assert p.tzinfo == UTC
        assert p.weekday() == 4
        assert p.hour == 20 and p.minute == 30
        assert f.weekday() == 0
        assert (f - cur).days >= 6
        assert f > p.date()
        cur += timedelta(days=7)

    # Adversarial late-week input (e.g. Wednesday/Thursday/Friday) still respects >= 3d pub lag
    for wd_offset in range(7):
        d = date(2024, 6, 3) + timedelta(days=wd_offset)
        p = cot_publication_t_k_utc(d)
        f = cot_first_tradable_date(d)
        assert p.weekday() == 4
        assert (p.date() - d).days >= 3
        assert f.weekday() == 0
        assert (f - d).days >= 6


def test_macro_etfs_parquet_tk_and_tail_censoring() -> None:
    assert MACRO_PARQUET.exists(), f"Missing {MACRO_PARQUET}"
    tbl = pq.read_table(
        MACRO_PARQUET,
        columns=[
            "date",
            "symbol",
            "prev_bar_date",
            "cot_report_date",
            "cot_first_tradable_date",
            "fwd_ret_1d",
            "fwd_ret_5d",
            "fwd_ret_20d",
            "rv_next_5d",
        ],
    )
    dates = tbl["date"].to_pylist()
    prev_bars = tbl["prev_bar_date"].to_pylist()
    cot_reports = tbl["cot_report_date"].to_pylist()
    cot_ftds = tbl["cot_first_tradable_date"].to_pylist()
    fwd1 = tbl["fwd_ret_1d"].to_pylist()
    fwd5 = tbl["fwd_ret_5d"].to_pylist()
    fwd20 = tbl["fwd_ret_20d"].to_pylist()
    rv5 = tbl["rv_next_5d"].to_pylist()

    cot_violations = 0
    cot_report_violations = 0
    prev_bar_violations = 0
    tail_rows = 0
    tail_non_nan = 0

    for d_s, pb_s, cr_s, cf_s, f1, f5, f20, r5 in zip(
        dates, prev_bars, cot_reports, cot_ftds, fwd1, fwd5, fwd20, rv5, strict=True
    ):
        if cf_s is not None and str(cf_s) > str(d_s):
            cot_violations += 1
        if cr_s is not None and str(cr_s) >= str(d_s):
            cot_report_violations += 1
        if pb_s is not None and str(pb_s) >= str(d_s):
            prev_bar_violations += 1
        if str(d_s) == "2026-12-29":
            tail_rows += 1
            for val in (f1, f5, f20, r5):
                if val is not None and not (isinstance(val, float) and math.isnan(val)):
                    tail_non_nan += 1

    assert cot_violations == 0, f"Found {cot_violations} rows where cot_first_tradable_date > date"
    assert cot_report_violations == 0, (
        f"Found {cot_report_violations} rows where cot_report_date >= date"
    )
    assert prev_bar_violations == 0, f"Found {prev_bar_violations} rows where prev_bar_date >= date"
    assert tail_rows > 0, "Expected tail date 2026-12-29 to be present in macro_etfs parquet"
    assert tail_non_nan == 0, (
        f"Expected all fwd_ret_1d/5d/20d and rv_next_5d on 2026-12-29 to be NaN/null, "
        f"found {tail_non_nan} non-NaN entries"
    )


def test_portwatch_publication_tk_exact_2_to_8_day_lag_all_weekdays() -> None:
    # Mon=2024-01-08 .. Sun=2024-01-14
    expected_ages: dict[int, int] = {}
    for offset in range(7):
        obs = date(2024, 1, 8) + timedelta(days=offset)
        pub = portwatch_publication_t_k_utc(obs)
        assert pub.tzinfo == UTC
        assert pub.weekday() == 1  # Tuesday
        assert pub.hour == 14 and pub.minute == 0
        assert pub.date() > obs
        ftd = portwatch_first_tradable_date(obs)
        assert ftd == pub.date() + timedelta(days=1)
        assert ftd.weekday() == 2  # Wednesday
        age = (ftd - obs).days
        assert 2 <= age <= 8, f"obs={obs} ({obs.weekday()}) gave age={age}"
        expected_ages[obs.weekday()] = age

    # Tuesday obs released next Tuesday -> Wed is +8d; Monday obs released next day -> Wed is +2d
    assert expected_ages[0] == 2
    assert expected_ages[1] == 8
    assert expected_ages[6] == 3
    assert min(expected_ages.values()) == 2
    assert max(expected_ages.values()) == 8

    # Verify inverse monotonicity across every weekday Mon-Sun for as_of_date
    for offset in range(7):
        as_of = date(2024, 1, 15) + timedelta(days=offset)
        last_obs = portwatch_last_published_obs_date(as_of)
        age = (as_of - last_obs).days
        assert 2 <= age <= 8, f"as_of={as_of} last_obs={last_obs} age={age}"
        assert portwatch_first_tradable_date(last_obs) <= as_of
        assert portwatch_first_tradable_date(last_obs + timedelta(days=1)) > as_of


def test_portwatch_unified_parquet_tk_and_weather_lags() -> None:
    assert PORTWATCH_PARQUET.exists(), f"Missing {PORTWATCH_PARQUET}"
    tbl = pq.read_table(
        PORTWATCH_PARQUET,
        columns=[
            "obs_date",
            "first_tradable_date",
            "last_pub_obs_date_at_t",
            "pub_age_days_at_t",
            "weather_obs_date",
        ],
    )
    obs_list = tbl["obs_date"].to_pylist()
    ftd_list = tbl["first_tradable_date"].to_pylist()
    last_pub_list = tbl["last_pub_obs_date_at_t"].to_pylist()
    age_list = tbl["pub_age_days_at_t"].to_pylist()
    wx_list = tbl["weather_obs_date"].to_pylist()

    assert len(obs_list) > 0
    bad_age = 0
    bad_ftd = 0
    bad_last_pub = 0
    bad_wx = 0
    for obs, ftd, lp, age, wx in zip(
        obs_list, ftd_list, last_pub_list, age_list, wx_list, strict=True
    ):
        if age is None or not (2 <= int(age) <= 8):
            bad_age += 1
        if ftd is None or obs is None or ftd <= obs:
            bad_ftd += 1
        if lp is not None and obs is not None and lp >= obs:
            bad_last_pub += 1
        if wx is not None and obs is not None and wx >= obs:
            bad_wx += 1

    assert bad_age == 0, f"Found {bad_age} rows with pub_age_days_at_t outside [2, 8]"
    assert bad_ftd == 0, f"Found {bad_ftd} rows with first_tradable_date <= obs_date"
    assert bad_last_pub == 0, f"Found {bad_last_pub} rows with last_pub_obs_date_at_t >= obs_date"
    assert bad_wx == 0, f"Found {bad_wx} rows with weather_obs_date >= obs_date"


def test_edgar_first_tradable_date_rules_and_live_parquet() -> None:
    # Winter (EST = UTC-5): 2024-01-08 is Monday
    # Pre-16:00 ET weekday -> next weekday
    assert edgar_first_tradable_date(datetime(2024, 1, 8, 19, 0, tzinfo=UTC)) == date(
        2024, 1, 9
    )  # 14:00 EST -> Tue
    # Post-16:00 ET weekday -> +2 sessions
    assert edgar_first_tradable_date(datetime(2024, 1, 8, 21, 5, tzinfo=UTC)) == date(
        2024, 1, 10
    )  # 16:05 EST -> Wed
    # Exact 16:00 ET boundary counts as post-close -> +2 sessions
    assert edgar_first_tradable_date(datetime(2024, 1, 8, 21, 0, tzinfo=UTC)) == date(
        2024, 1, 10
    )  # 16:00 EST -> Wed
    # Friday pre-16:00 ET -> Monday
    assert edgar_first_tradable_date(datetime(2024, 1, 12, 20, 0, tzinfo=UTC)) == date(
        2024, 1, 15
    )  # Fri 15:00 EST -> Mon
    # Friday post-close -> Tuesday
    assert edgar_first_tradable_date(datetime(2024, 1, 12, 21, 30, tzinfo=UTC)) == date(
        2024, 1, 16
    )  # Fri 16:30 EST -> Tue
    # Saturday & Sunday -> Tuesday
    assert edgar_first_tradable_date(datetime(2024, 1, 13, 15, 0, tzinfo=UTC)) == date(2024, 1, 16)
    assert edgar_first_tradable_date(datetime(2024, 1, 14, 15, 0, tzinfo=UTC)) == date(2024, 1, 16)
    # Summer (EDT = UTC-4): Mon 2024-07-08 19:50 UTC = 15:50 EDT -> Tue; 20:05 UTC -> Wed
    assert edgar_first_tradable_date(datetime(2024, 7, 8, 19, 50, tzinfo=UTC)) == date(2024, 7, 9)
    assert edgar_first_tradable_date(datetime(2024, 7, 8, 20, 5, tzinfo=UTC)) == date(2024, 7, 10)

    # Verify live EDGAR parquet
    assert EDGAR_PARQUET.exists(), f"Missing {EDGAR_PARQUET}"
    tbl = pq.read_table(
        EDGAR_PARQUET, columns=["event_date", "filed_at_utc", "first_tradable_date"]
    )
    ev_dates = tbl["event_date"].to_pylist()
    filed_list = tbl["filed_at_utc"].to_pylist()
    ftd_list = tbl["first_tradable_date"].to_pylist()
    assert len(ev_dates) > 0

    ev_violations = 0
    filed_violations = 0
    for ev_s, fil_s, ftd_s in zip(ev_dates, filed_list, ftd_list, strict=True):
        assert ftd_s is not None
        ftd_day = str(ftd_s)[:10]
        if ev_s is not None and ftd_day <= str(ev_s)[:10]:
            ev_violations += 1
        if fil_s is not None and ftd_day <= str(fil_s)[:10]:
            filed_violations += 1

    assert ev_violations == 0, f"Found {ev_violations} rows with first_tradable_date <= event_date"
    assert filed_violations == 0, (
        f"Found {filed_violations} rows with first_tradable_date <= filed_at_utc date"
    )


def test_right_censor_targets_masks_incomplete_ones_to_none() -> None:
    obs_through = date(2024, 12, 31)
    dates = [
        date(2024, 12, 20),  # +5 = Dec 25 <= Dec 31 (kept)
        date(2024, 12, 26),  # +5 = Dec 31 <= Dec 31 (kept)
        date(2024, 12, 27),  # +5 = Jan 1 > Dec 31 (censored to None even though value=1!)
        date(2024, 12, 30),  # +5 = Jan 4 > Dec 31 (censored to None even though value=0!)
        date(2024, 12, 31),  # +5 = Jan 5 > Dec 31 (censored to None even though value=1!)
    ]
    raw_vals: list[float | int | None] = [1, 0, 1, 0, 1]
    censored = right_censor_targets(dates, raw_vals, horizon_days=5, observed_through=obs_through)
    assert censored == [1.0, 0.0, None, None, None]
    # Verify incomplete 1s are explicitly None, never 0.0
    for idx in (2, 4):
        assert censored[idx] is None


def test_assert_no_sealed_access_fail_closed() -> None:
    assert_no_sealed_access(["2024-12-30", "2024-12-31"], split="DEV_VAL_ESCALATION")

    for bad_date in ("2025-01-01", "2025-06-15", "2026-12-29", date(2025, 1, 1)):
        with pytest.raises(AssertionError, match="SEALED_TEST violation"):
            assert_no_sealed_access(["2024-12-31", bad_date], split="DEV_VAL_ESCALATION")

    # Sealed and stitched splits are allowed
    assert_no_sealed_access(["2025-01-01", "2026-12-29"], split="SEALED_TEST_2025_2026")
    assert_no_sealed_access(["2025-01-01", "2026-12-29"], split="STITCHED_OOF_2010_2026")


@pytest.mark.parametrize("horizon_days", [1, 5, 10, 20])
def test_purged_date_splits_enforces_purge_gap(horizon_days: int) -> None:
    base = date(2020, 1, 1)
    dates = np.asarray([(base + timedelta(days=i)).isoformat() for i in range(600)])
    day_arr = np.asarray(dates, dtype="datetime64[D]")
    min_purge = max(2 * horizon_days, 10)

    splits = purged_date_splits(dates, n_splits=5, horizon_days=horizon_days, expanding=True)
    assert len(splits) >= 3
    for tr_idx, va_idx in splits:
        assert np.intersect1d(tr_idx, va_idx).size == 0
        tr_max = day_arr[tr_idx].max()
        va_min = day_arr[va_idx].min()
        gap = int((va_min - tr_max) / np.timedelta64(1, "D"))
        assert gap > min_purge, (
            f"horizon={horizon_days}: train max {tr_max} too close to val min {va_min} (gap={gap})"
        )

    # Non-expanding also enforces embargo after validation end
    splits_ne = purged_date_splits(
        dates, n_splits=5, horizon_days=horizon_days, embargo_days=20, expanding=False
    )
    assert len(splits_ne) >= 3
    for tr_idx, va_idx in splits_ne:
        assert np.intersect1d(tr_idx, va_idx).size == 0
        va_min = day_arr[va_idx].min()
        va_max = day_arr[va_idx].max()
        tr_days = day_arr[tr_idx]
        before = tr_days[tr_days <= va_min]
        after = tr_days[tr_days >= va_max]
        if before.size > 0:
            gap_before = int((va_min - before.max()) / np.timedelta64(1, "D"))
            assert gap_before > min_purge
        if after.size > 0:
            gap_after = int((after.min() - va_max) / np.timedelta64(1, "D"))
            assert gap_after > 20
