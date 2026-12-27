"""airplanes.live adapter (graceful skip when HTTP 403 / no token)."""

from __future__ import annotations

import os

SOURCE_ID = "airplanes_live"


def fetch_and_ingest_airplanes_live() -> None:
    """Returns None cleanly when AIRPLANES_LIVE_TOKEN is unset to avoid 403 retry spam."""
    if not os.environ.get("AIRPLANES_LIVE_TOKEN", "").strip():
        return None
    return None
