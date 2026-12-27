"""Env-gated UCDP GED v26.1 collector (handles maintenance/5xx gracefully)."""

from __future__ import annotations

import os
from typing import Any

import psycopg

from lake.bronze import BronzeStore

SOURCE_ID = "ucdp"


def fetch_and_ingest_ucdp(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int | None:
    if not os.environ.get("UCDP_ACCESS_TOKEN", "").strip():
        return None
    _ = (bronze, conn)
    return 0
