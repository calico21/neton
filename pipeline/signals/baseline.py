"""Shared baseline math helpers for signal connectors (zero duplicated math)."""

from __future__ import annotations

import math
from collections.abc import Sequence
from datetime import UTC, datetime

from pipeline.signals.contract import BaselineMode

HOUR_OF_WEEK_MIN_DAYS = 14.0
DEFAULT_MATURITY_DAYS = 7.0


def compute_mean_std(values: Sequence[float], *, min_std: float = 1.0) -> tuple[float, float]:
    """Compute population mean and floored standard deviation."""
    if not values:
        return 0.0, min_std
    mean = sum(values) / len(values)
    var = sum((float(x) - mean) ** 2 for x in values) / max(1, len(values))
    return round(mean, 4), round(max(min_std, math.sqrt(var)), 4)


def compute_z_score(
    value: float,
    baseline_mean: float,
    baseline_std: float,
    *,
    min_std: float = 1.0,
) -> float:
    """Compute z-score with safe standard-deviation floor."""
    std = max(min_std, float(baseline_std))
    return round((float(value) - float(baseline_mean)) / std, 3)


def _median(vals: Sequence[float]) -> float:
    s = sorted(float(x) for x in vals)
    n = len(s)
    mid = n // 2
    if n % 2 == 1:
        return s[mid]
    return 0.5 * (s[mid - 1] + s[mid])


def robust_modified_z(
    value: float,
    history: Sequence[float],
    *,
    min_scale: float = 1.0,
) -> tuple[float, float, float]:
    """Compute Iglewicz-Hoaglin Modified Z-score: `0.6745 * (x - median) / MAD`.

    Handles skewed/fat-tailed BGP churn and constant (`MAD == 0`) histories safely:
    - Returns `(0.0, 0.0, 0.0)` when `history` is empty.
    - When `MAD == 0`: falls back to IQR / 1.349 if positive, else `min_scale`.
    - When `x == median`, modified z-score is exactly `0.0`.
    Returns `(mod_z, median, eff_mad)`.
    """
    if not history:
        return 0.0, 0.0, 0.0
    med = _median(history)
    abs_devs = [abs(float(x) - med) for x in history]
    mad = _median(abs_devs)
    scale = mad
    if scale <= 0.0:
        s_vals = sorted(float(x) for x in history)
        n = len(s_vals)
        q25 = s_vals[n // 4]
        q75 = s_vals[(3 * n) // 4]
        iqr_scale = (q75 - q25) / 1.349
        scale = iqr_scale if iqr_scale > 0.0 else min_scale
    else:
        scale = max(scale, min_scale * 0.6745)
    diff = float(value) - med
    if diff == 0.0:
        return 0.0, round(med, 4), round(scale, 4)
    mod_z = 0.6745 * diff / scale
    return round(mod_z, 3), round(med, 4), round(scale, 4)


def compute_spike_ratio(value: float, baseline_mean: float, *, floor: float = 1.0) -> float:
    """Compute multiplicative spike ratio safely guarded against zero baselines."""
    denom = max(floor, float(baseline_mean))
    return round(float(value) / denom, 3)


def apply_warmup_shrinkage(
    spike_ratio: float,
    baseline_days: float,
    maturity_days: float = DEFAULT_MATURITY_DAYS,
) -> float:
    """Conservatively shrink `spike_ratio` toward 1.0 when baseline depth < `maturity_days`."""
    if maturity_days <= 0.0:
        return round(float(spike_ratio), 3)
    weight = max(0.0, min(1.0, float(baseline_days) / float(maturity_days)))
    return round(1.0 + (float(spike_ratio) - 1.0) * weight, 3)


def shrink_anomaly_score(
    raw_score: float,
    baseline_days: float,
    maturity_days: float = DEFAULT_MATURITY_DAYS,
) -> float:
    """Conservatively shrink a `[0, 1]` anomaly score toward `0.0` during warmup."""
    clamped = max(0.0, min(1.0, float(raw_score)))
    if maturity_days <= 0.0:
        return round(clamped, 4)
    weight = max(0.0, min(1.0, float(baseline_days) / float(maturity_days)))
    return round(clamped * weight, 4)


def clamp_score(score: float) -> float:
    """Clamp any score strictly into `[0.0, 1.0]`."""
    return round(max(0.0, min(1.0, float(score))), 4)


def select_baseline_mode(
    baseline_days: float,
    *,
    warmup_threshold_days: float = 3.0,
    hour_of_week_min_days: float = HOUR_OF_WEEK_MIN_DAYS,
    from_backfill: bool = False,
) -> BaselineMode:
    """Select baseline mode strictly from observed baseline depth (tags backfill warmup)."""
    if baseline_days >= hour_of_week_min_days:
        return (
            BaselineMode.HOUR_OF_WEEK_BACKFILL
            if from_backfill
            else BaselineMode.HOUR_OF_WEEK
        )
    if baseline_days < warmup_threshold_days:
        return BaselineMode.WARMUP_SHRINK
    return BaselineMode.FLAT_14D


def hour_of_week_bucket(dt: datetime) -> int:
    """Return canonical UTC hour-of-week bucket in `[0, 167]`."""
    u = dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)
    return u.weekday() * 24 + u.hour


def compute_hour_of_week_baseline(
    samples: Sequence[tuple[datetime, float]],
    target_time: datetime,
    *,
    baseline_days: float,
    min_bucket_samples: int = 2,
    min_std: float = 1.0,
) -> tuple[float, float, BaselineMode]:
    """Compute baseline `(mean, std, mode)` using hour-of-week buckets when mature (>= 14d).

    Falls back cleanly to flat historical mean/std (`FLAT_14D` or `WARMUP_SHRINK`)
    when total baseline depth < 14 days or the target bucket lacks samples.
    """
    mode = select_baseline_mode(baseline_days)
    all_vals = [float(v) for _t, v in samples]
    if not all_vals:
        return 0.0, min_std, BaselineMode.WARMUP_SHRINK

    if mode == BaselineMode.HOUR_OF_WEEK:
        target_b = hour_of_week_bucket(target_time)
        bucket_vals = [float(v) for t, v in samples if hour_of_week_bucket(t) == target_b]
        if len(bucket_vals) >= min_bucket_samples:
            mean, std = compute_mean_std(bucket_vals, min_std=min_std)
            return mean, std, BaselineMode.HOUR_OF_WEEK
        mean, std = compute_mean_std(all_vals, min_std=min_std)
        return mean, std, BaselineMode.FLAT_14D

    mean, std = compute_mean_std(all_vals, min_std=min_std)
    return mean, std, mode
