"""Env-gated abuse.ch collector (post-2026-10-21 mandate: ABUSECH_AUTH_KEY required)."""

from __future__ import annotations

import os
from typing import Any

import psycopg

from lake.bronze import BronzeStore

SOURCE_ID = "abuse_ch"


def fetch_and_ingest_abuse_ch(*, bronze: BronzeStore, conn: psycopg.Connection[Any]) -> int | None:
    if not os.environ.get("ABUSECH_AUTH_KEY", "").strip():
        return None
    _ = (bronze, conn)
    return 0
