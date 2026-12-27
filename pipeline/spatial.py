"""Deterministic Uber H3 spatial indexing and neighbor-ring helpers.

Never join cross-domain events by bare H3 equality; use `grid_disk_ids(cell, k)`.
"""

from __future__ import annotations

import math

import h3

from contracts.core import GeoPrecision, H3Cells, compute_h3_cells

EARTH_RADIUS_M = 6_371_008.8


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle WGS-84 Haversine distance in meters."""
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp = math.radians(lat2 - lat1)
    dl = math.radians(lon2 - lon1)
    a = math.sin(dp / 2.0) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2.0) ** 2
    return 2.0 * EARTH_RADIUS_M * math.asin(min(1.0, math.sqrt(a)))


FINE_LINK_BLOCKED_PRECISIONS: frozenset[GeoPrecision] = frozenset(
    {"country", "admin1", "centroid_fallback", "unknown"}
)


def grid_disk_ids(cell: int, k: int = 1) -> frozenset[int]:
    """Return signed 64-bit H3 BIGINT indices within k grid steps of `cell` (inclusive)."""
    if cell <= 0:
        raise ValueError(f"Invalid H3 cell BIGINT: {cell}")
    if k < 0:
        raise ValueError(f"k must be >= 0, got {k}")
    cell_hex = h3.int_to_str(cell)
    return frozenset(h3.str_to_int(neighbor) for neighbor in h3.grid_disk(cell_hex, k))


def can_join_at_resolution(precision_a: GeoPrecision, precision_b: GeoPrecision, res: int) -> bool:
    """Gate cross-domain joins: block fine (r6/r7) links on coarse/centroid geocodes."""
    if not (3 <= res <= 7):
        raise ValueError(f"Resolution must be in 3..7, got {res}")
    return not (
        res >= 6
        and (
            precision_a in FINE_LINK_BLOCKED_PRECISIONS
            or precision_b in FINE_LINK_BLOCKED_PRECISIONS
        )
    )


__all__ = [
    "EARTH_RADIUS_M",
    "FINE_LINK_BLOCKED_PRECISIONS",
    "H3Cells",
    "can_join_at_resolution",
    "compute_h3_cells",
    "grid_disk_ids",
    "haversine_m",
]
