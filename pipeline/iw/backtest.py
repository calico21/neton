"""Honest evaluation metrics & statistical intervals for I&W v2 backtesting."""

from __future__ import annotations

import math


def wilson_ci_95(successes: int, total: int, z: float = 1.959963984540054) -> tuple[float, float]:
    """Return exact Wilson score 95% confidence interval [low, high] in [0, 1]."""
    if total <= 0:
        return 0.0, 0.0
    p = successes / total
    denom = 1.0 + (z * z) / total
    center = (p + (z * z) / (2.0 * total)) / denom
    half = (z * math.sqrt((p * (1.0 - p) + (z * z) / (4.0 * total)) / total)) / denom
    return round(max(0.0, center - half), 4), round(min(1.0, center + half), 4)


def brier_score(probs: list[float], labels: list[int]) -> float:
    if not probs or len(probs) != len(labels):
        return 0.0
    return round(sum((p - y) ** 2 for p, y in zip(probs, labels, strict=True)) / len(probs), 6)


def brier_skill_score(probs: list[float], labels: list[int]) -> float:
    """BSS = 1 - BS / BS_clim (0 = no skill vs constant climatology, >0 = skill)."""
    if not probs or len(probs) != len(labels):
        return 0.0
    bs = brier_score(probs, labels)
    clim = sum(labels) / len(labels)
    bs_clim = sum((clim - y) ** 2 for y in labels) / len(labels)
    if bs_clim <= 1e-12:
        return 0.0
    return round(1.0 - (bs / bs_clim), 4)


def log_loss(probs: list[float], labels: list[int], eps: float = 1e-6) -> float:
    if not probs or len(probs) != len(labels):
        return 0.0
    tot = 0.0
    for p, y in zip(probs, labels, strict=True):
        pc = min(max(p, eps), 1.0 - eps)
        tot += -(y * math.log(pc) + (1 - y) * math.log(1.0 - pc))
    return round(tot / len(probs), 5)


def false_alarms_per_theater_month(false_alarms: int, total_control_hours: float) -> float:
    if total_control_hours <= 0:
        return 0.0
    theater_months = total_control_hours / (24.0 * 30.0)
    return round(false_alarms / theater_months, 3)
