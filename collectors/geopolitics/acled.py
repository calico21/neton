"""Env-gated ACLED Conflict Events collector (free myACLED OAuth, non-commercial)."""

from __future__ import annotations

import os
from typing import Any

import psycopg

from lake.bronze import BronzeStore

SOURCE_ID = "acled"


def fetch_and_ingest_acled(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int | None:
    if not (
        os.environ.get("ACLED_EMAIL", "").strip() and os.environ.get("ACLED_PASSWORD", "").strip()
    ):
        return None
    _ = (bronze, conn)
    return 0
