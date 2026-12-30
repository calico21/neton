"""Canonical split dates, bitemporal T_k publication lags, CV splits & hashing for Neton v6 TITAN.

Zero mutations to frozen v4.4 or v5_ultra artifacts.
Every timestamp and visibility lag is enforced conservatively to guarantee zero look-ahead.
"""

from __future__ import annotations

import hashlib
import json
import math
from collections.abc import Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import numpy as np
from numpy.typing import NDArray

V6_DATA_DIR = Path("data/v6_titan")
V6_REGISTRY_PARQUET = V6_DATA_DIR / "v6_experiment_registry.parquet"
V6_DEFAULT_PG_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
GPU_LOCK_PATH = Path("/tmp/neton_gpu.lock")

# 16-year Market / Equity / Volatility / Portfolio split
DEV_START_DATE = date(2010, 1, 1)
DEV_END_DATE = date(2022, 12, 31)
VAL_START_DATE = date(2023, 1, 1)
VAL_END_DATE = date(2024, 12, 31)
SEALED_START_DATE = date(2025, 1, 1)
SEALED_END_DATE = date(2026, 12, 29)

# PortWatch traffic split (full PortWatch history 2019-2026)
PW_DEV_START_DATE = date(2019, 1, 1)
PW_DEV_END_DATE = date(2023, 12, 31)
PW_VAL_START_DATE = date(2024, 1, 1)
PW_VAL_END_DATE = date(2024, 12, 31)
PW_SEALED_START_DATE = date(2025, 1, 1)
PW_SEALED_END_DATE = date(2026, 12, 27)

# Closed hypothesis budget across Neton v6.0 + v6.1 TITAN
MAX_V6_0_TRIALS = 24
MAX_V6_1_NEW_TRIALS = 14
MAX_V6_TOTAL_TRIALS = 33
MAX_V6_TIERS_PER_ENGINE = 4

EngineName = Literal[
    "ENGINE_A_PORTFOLIO",
    "ENGINE_B_LEONTIEF",
    "ENGINE_C_PORTWATCH_KF",
    "ENGINE_D_ROUGH_HAR_ACI",
]

SplitName = Literal[
    "DEV_TRAIN_CV",
    "LOCKED_VAL_2023_2024",
    "LOCKED_VAL_2024",
    "DEV_VAL_ESCALATION",
    "SEALED_TEST_2025_2026",
    "STITCHED_OOF_2010_2026",
    "GAUNTLET",
]

_ET = ZoneInfo("America/New_York")


def cot_publication_t_k_utc(as_of_tuesday: date) -> datetime:
    """Exact conservative CFTC COT publication timestamp ``T_k`` for a Tuesday report ``T_v``.

    CFTC reports Tuesday positions on Friday 15:30 ET (19:30 EDT / 20:30 EST).
    To remain strictly conservative year-round, visibility is gated at Friday 20:30 UTC.
    """
    wd = as_of_tuesday.weekday()
    days_to_fri = (4 - wd) % 7
    if days_to_fri < 3:
        days_to_fri += 7
    pub_fri = as_of_tuesday + timedelta(days=days_to_fri)
    return datetime.combine(pub_fri, time(20, 30, 0), tzinfo=UTC)


def cot_first_tradable_date(as_of_tuesday: date) -> date:
    """First daily trading date (Monday) strictly after Friday 20:30 UTC COT publication."""
    pub_fri = cot_publication_t_k_utc(as_of_tuesday).date()
    return pub_fri + timedelta(days=3)


def portwatch_publication_t_k_utc(obs_date: date) -> datetime:
    """Exact IMF PortWatch Tuesday 14:00 UTC publication timestamp ``T_k`` for ``obs_date``.

    Every daily observation ``obs_date`` is released on the strictly subsequent Tuesday
    ``pub_tue > obs_date`` at 14:00 UTC (so an observation on Tuesday ``d`` is released
    on Tuesday ``d + 7``).
    """
    wd = obs_date.weekday()  # Mon=0, Tue=1, ..., Sun=6
    days_until_next_tue = (1 - wd) % 7
    if days_until_next_tue == 0:
        days_until_next_tue = 7
    pub_tue = obs_date + timedelta(days=days_until_next_tue)
    return datetime.combine(pub_tue, time(14, 0, 0), tzinfo=UTC)


def portwatch_first_tradable_date(obs_date: date) -> date:
    """First calendar date ``t`` (Wednesday) strictly after PortWatch Tuesday 14:00 UTC release.

    Produces an exact publication age ``t - obs_date`` in ``[2, 8]`` days.
    """
    return portwatch_publication_t_k_utc(obs_date).date() + timedelta(days=1)


def portwatch_last_published_obs_date(as_of_date: date) -> date:
    """Latest ``obs_date`` whose ``portwatch_first_tradable_date(obs_date) <= as_of_date``.

    Examples:
        - Wed ``2024-01-10`` (just after Tue ``2024-01-09`` release): ``2024-01-08`` (age 2d)
        - Tue ``2024-01-16`` (before Tue ``2024-01-16`` release):     ``2024-01-08`` (age 8d)
        - Wed ``2024-01-17`` (after Tue ``2024-01-16`` release):      ``2024-01-15`` (age 2d)
    """
    # Most recent Tuesday strictly before as_of_date
    wd = as_of_date.weekday()  # Mon=0, Tue=1, ..., Sun=6
    days_since_prev_tue = (wd - 1) % 7
    if days_since_prev_tue == 0:
        days_since_prev_tue = 7
    last_release_tue = as_of_date - timedelta(days=days_since_prev_tue)
    # Observations released on last_release_tue are strictly before last_release_tue
    return last_release_tue - timedelta(days=1)


def edgar_first_tradable_date(filed_at_utc: datetime) -> date:
    """Conservative first tradable date for an SEC EDGAR / BIS / OFAC filing timestamp.

    Converts ``filed_at_utc`` to ``America/New_York``:
    - Any weekday filing strictly before ``16:00 ET`` is actionable after that day's close
      (i.e. next trading day for daily close-to-close execution to prevent same-day leakage).
    - Any filing at or after ``16:00 ET`` maps to ``et_date + 1``, then advances past weekends,
      and for daily close-to-close backtests is strictly usable on the following trading day
      (at minimum ``next_weekday(et_date + 1)`` when filed >= 16:00 ET, or ``next_weekday(et_date)``
      when filed < 16:00 ET).

    More explicitly:
      - Mon 14:00 ET -> Tue (next trading day)
      - Mon 16:05 ET -> Wed (post-close Mon counts as Tue arrival -> actionable Wed close/open)
      - Fri 15:00 ET -> Mon
      - Fri 16:30 ET -> Tue (post-close Fri counts as Mon arrival -> actionable Tue)
      - Sat/Sun      -> Tue (arrives Mon -> actionable Tue)
    """
    if filed_at_utc.tzinfo is None:
        dt_utc = filed_at_utc.replace(tzinfo=UTC)
    else:
        dt_utc = filed_at_utc.astimezone(UTC)
    dt_et = dt_utc.astimezone(_ET)

    def _next_weekday(d: date) -> date:
        cur = d + timedelta(days=1)
        while cur.weekday() >= 5:
            cur += timedelta(days=1)
        return cur

    # Arrival trading day (the first market session that can react at/after filing)
    if dt_et.weekday() >= 5 or dt_et.time() >= time(16, 0, 0):
        arrival = _next_weekday(dt_et.date())
    else:
        arrival = dt_et.date()

    # Conservative daily-bar rule: tradable strictly on the next weekday after arrival close
    return _next_weekday(arrival)


def assert_no_sealed_access(
    dates: Sequence[Any] | NDArray[Any],
    *,
    split: str,
    sealed_start: date = SEALED_START_DATE,
) -> None:
    """Fail-closed guard ensuring Wave 2 DEV/VAL paths NEVER touch sealed 2025-2026 rows."""
    if split == "SEALED_TEST_2025_2026" or split == "STITCHED_OOF_2010_2026":
        return
    cutoff = sealed_start.isoformat()
    for raw in dates:
        s = str(raw)[:10]
        if s >= cutoff:
            raise AssertionError(
                f"SEALED_TEST violation: split={split!r} accessed date {s} >= {cutoff}"
            )


def to_utc_day_array(dates: Sequence[Any] | NDArray[Any]) -> NDArray[Any]:
    """Normalize ISO strings, dates, or tz-aware datetimes to ``datetime64[D]``."""
    out: list[str] = []
    for raw in dates:
        if isinstance(raw, np.datetime64):
            out.append(str(np.datetime_as_string(raw, unit="D"))[:10])
        elif hasattr(raw, "astimezone") and hasattr(raw, "utcoffset"):
            try:
                dt_utc = raw.astimezone(UTC) if raw.utcoffset() is not None else raw
                out.append(dt_utc.strftime("%Y-%m-%d"))
            except Exception:
                out.append(str(raw)[:10])
        else:
            out.append(str(raw)[:10])
    return np.asarray(out, dtype="datetime64[D]")


def purged_date_splits(
    dates: Sequence[Any] | NDArray[Any],
    *,
    n_splits: int = 5,
    horizon_days: int = 5,
    embargo_days: int = 20,
    expanding: bool = True,
) -> list[tuple[NDArray[np.int64], NDArray[np.int64]]]:
    """Strict calendar-date purged & embargoed walk-forward CV splits.

    Enforces ``purge = max(2 * horizon_days, 10)`` calendar days and
    ``embargo >= embargo_days`` calendar days around every validation window.
    """
    day_arr = to_utc_day_array(dates)
    uniq = np.unique(day_arr)
    if uniq.size < n_splits + 2:
        return []
    purge = np.timedelta64(max(2 * int(horizon_days), 10), "D")
    embargo = np.timedelta64(max(20, int(embargo_days)), "D")
    chunks = np.array_split(uniq, n_splits + (1 if expanding else 0))

    splits: list[tuple[NDArray[np.int64], NDArray[np.int64]]] = []
    start_i = 1 if expanding else 0
    for i in range(start_i, len(chunks)):
        val_chunk = chunks[i]
        if val_chunk.size == 0:
            continue
        v_start, v_end = val_chunk[0], val_chunk[-1]
        va_mask = (day_arr >= v_start) & (day_arr <= v_end)
        if expanding:
            tr_mask = day_arr < (v_start - purge)
        else:
            tr_mask = (day_arr < (v_start - purge)) | (day_arr > (v_end + embargo))
        tr_idx = np.flatnonzero(tr_mask).astype(np.int64)
        va_idx = np.flatnonzero(va_mask).astype(np.int64)
        if tr_idx.size >= 20 and va_idx.size >= 5:
            splits.append((tr_idx, va_idx))
    return splits


def right_censor_targets(
    dates: Sequence[str | date],
    values: Sequence[float | int | None],
    *,
    horizon_days: int,
    observed_through: date,
) -> list[float | None]:
    """Mask any target whose forward window ``[d, d + horizon_days]`` exceeds ``observed_through``.

    Drops incomplete ``1``s and ``0``s symmetrically to prevent right-censoring bias.
    """
    h = max(0, int(horizon_days))
    out: list[float | None] = []
    for d_raw, v in zip(dates, values, strict=True):
        d_obj = d_raw if isinstance(d_raw, date) else date.fromisoformat(str(d_raw)[:10])
        if (
            d_obj + timedelta(days=h) > observed_through
            or v is None
            or (isinstance(v, float) and math.isnan(v))
        ):
            out.append(None)
        else:
            out.append(float(v))
    return out


def compute_hypothesis_hash(payload: dict[str, Any]) -> str:
    """Deterministic 24-char SHA-256 hex digest of a frozen engine/tier specification."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


__all__ = [
    "DEV_END_DATE",
    "DEV_START_DATE",
    "GPU_LOCK_PATH",
    "MAX_V6_TIERS_PER_ENGINE",
    "MAX_V6_TOTAL_TRIALS",
    "PW_DEV_END_DATE",
    "PW_DEV_START_DATE",
    "PW_SEALED_END_DATE",
    "PW_SEALED_START_DATE",
    "PW_VAL_END_DATE",
    "PW_VAL_START_DATE",
    "SEALED_END_DATE",
    "SEALED_START_DATE",
    "V6_DATA_DIR",
    "V6_DEFAULT_PG_DSN",
    "V6_REGISTRY_PARQUET",
    "VAL_END_DATE",
    "VAL_START_DATE",
    "EngineName",
    "SplitName",
    "assert_no_sealed_access",
    "compute_hypothesis_hash",
    "cot_first_tradable_date",
    "cot_publication_t_k_utc",
    "edgar_first_tradable_date",
    "portwatch_first_tradable_date",
    "portwatch_last_published_obs_date",
    "portwatch_publication_t_k_utc",
    "purged_date_splits",
    "right_censor_targets",
    "to_utc_day_array",
]
