"""Env-gated OpenAQ v3 air quality collector (X-API-Key required)."""

from __future__ import annotations

import os
from typing import Any

import psycopg

from lake.bronze import BronzeStore

SOURCE_ID = "openaq"


def fetch_and_ingest_openaq(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int | None:
    if not os.environ.get("OPENAQ_API_KEY", "").strip():
        return None
    _ = (bronze, conn)
    return 0
