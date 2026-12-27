"""Env-gated EU ENTSO-E Transparency API collector (republication restriction outside CC BY 4.0)."""

from __future__ import annotations

import os
from typing import Any

import psycopg

from lake.bronze import BronzeStore
from lake.silver import SilverStore

SOURCE_ID = "entsoe"


def fetch_and_ingest_entsoe(
    *, bronze: BronzeStore, silver: SilverStore, conn: psycopg.Connection[Any]
) -> int | None:
    if not os.environ.get("ENTSOE_API_TOKEN", "").strip():
        return None
    _ = (bronze, silver, conn)
    return 0
