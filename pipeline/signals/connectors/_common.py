"""Shared connector utilities: circuit breakers, disk cache, parquet globbing, UTC helpers."""

from __future__ import annotations

import hashlib
import json
import os
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

SIGNAL_CACHE_DIR = Path("data/signal_cache")
DEFAULT_SILVER_DIR = Path("data/silver")
DEFAULT_WARMUP_DIR = Path("data/silver/warmup")
USER_AGENT = "NetonResearch/1.0 (+read-only open-source monitoring)"
BACKFILL_MODE_WARMUP = "RETROSPECTIVE_WARMUP"


def load_dotenv_if_present(env_path: Path = Path(".env")) -> int:
    """Load key=value pairs from `.env` via `os.environ.setdefault` without logging values."""
    if not env_path.exists():
        return 0
    loaded = 0
    for line in env_path.read_text(encoding="utf-8").splitlines():
        s = line.strip()
        if not s or s.startswith("#") or "=" not in s:
            continue
        k, v = s.split("=", 1)
        key = k.strip()
        val = v.strip().strip('"').strip("'")
        if key and key not in os.environ:
            os.environ[key] = val
            loaded += 1
    return loaded


def write_warmup_parquet(
    rows: list[dict[str, Any]],
    *,
    dataset: str,
    warmup_dir: Path = DEFAULT_WARMUP_DIR,
    filename: str = "warmup.parquet",
) -> Path | None:
    """Write rows to an isolated `RETROSPECTIVE_WARMUP` Parquet file under `data/silver/warmup/`."""
    if not rows:
        return None
    import pyarrow as pa
    import pyarrow.parquet as pq

    out_dir = warmup_dir / dataset
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / filename
    norm_rows = []
    for r in rows:
        nr = dict(r)
        nr["backfill_mode"] = BACKFILL_MODE_WARMUP
        norm_rows.append(nr)
    table = pa.Table.from_pylist(norm_rows)
    pq.write_table(table, out_path)
    return out_path

# In-process circuit breaker state: connector_name -> (consecutive_failures, open_until_mono)
_CIRCUIT_STATE: dict[str, tuple[int, float]] = {}


def cb_is_open(name: str, threshold: int = 3) -> bool:
    """Return True if the connector circuit breaker is currently open."""
    fails, open_until = _CIRCUIT_STATE.get(name, (0, 0.0))
    return fails >= threshold and time.monotonic() < open_until


def cb_record_ok(name: str) -> None:
    """Reset connector failure count after a successful fetch."""
    _CIRCUIT_STATE[name] = (0, 0.0)


def cb_record_fail(name: str, cooldown_s: float = 300.0) -> None:
    """Increment connector failure count and open cooldown window."""
    fails, _ = _CIRCUIT_STATE.get(name, (0, 0.0))
    _CIRCUIT_STATE[name] = (fails + 1, time.monotonic() + cooldown_s)


def cache_read(path: Path, max_age_s: float = 3600.0) -> dict[str, Any] | None:
    """Read cached JSON payload if present and younger than `max_age_s` (0 disables expiry)."""
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
        ts_str = raw.get("fetched_at")
        if ts_str and max_age_s > 0:
            age = (datetime.now(UTC) - datetime.fromisoformat(str(ts_str))).total_seconds()
            if age > max_age_s:
                return None
        return raw if isinstance(raw, dict) else None
    except Exception:
        return None


def cache_write(path: Path, payload: dict[str, Any]) -> None:
    """Atomically create parent dirs and write cached JSON payload."""
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")


def slug_hash(key: str) -> str:
    """Return short deterministic SHA-256 hex key for cache filenames."""
    return hashlib.sha256(key.encode("utf-8")).hexdigest()[:16]


def parquet_glob(silver_dir: Path, dataset: str) -> str | None:
    """Return recursive parquet glob path when dataset has at least one `.parquet` file."""
    root = silver_dir / dataset
    if not root.exists():
        return None
    if not any(root.rglob("*.parquet")):
        return None
    return str(root / "**" / "*.parquet")


def as_utc(dt: datetime) -> datetime:
    """Normalize a datetime to timezone-aware UTC."""
    return dt.astimezone(UTC) if dt.tzinfo else dt.replace(tzinfo=UTC)


def evaluate_dead_mans_switch(
    *,
    observed_count: float,
    baseline_mean: float,
    collector_status: str,
    weather_explained: bool = False,
    min_baseline: float = 8.0,
    collapse_ratio: float = 0.15,
) -> dict[str, Any]:
    """Detect abnormal feed silence (`DEAD_MANS_SWITCH`) without mistaking broken scrapers.

    Fires ONLY when:
    1. Our own collector/ingest heartbeat is healthy (`collector_status != 'DEGRADED'`).
    2. The AOI/bucket is normally dense (`baseline_mean >= min_baseline`).
    3. Observed count collapsed (`observed_count <= baseline_mean * collapse_ratio`).
    4. Not explained by convective/volcanic `SIGMET` weather (`weather_explained == False`).
    """
    st_up = str(collector_status or "").upper()
    if st_up in ("DEGRADED", "OFFLINE", "AUTH_MISSING") or st_up.startswith("ERROR"):
        return {
            "triggered": False,
            "suppressed_reason": f"COLLECTOR_{st_up}",
            "drop_ratio": 0.0,
        }
    if weather_explained:
        return {
            "triggered": False,
            "suppressed_reason": "WEATHER_EXPLAINED",
            "drop_ratio": 0.0,
        }
    if baseline_mean < min_baseline:
        return {
            "triggered": False,
            "suppressed_reason": "SPARSE_BASELINE",
            "drop_ratio": 0.0,
        }
    ratio = max(0.0, float(observed_count) / max(1e-6, float(baseline_mean)))
    triggered = ratio <= collapse_ratio
    return {
        "triggered": triggered,
        "suppressed_reason": None if triggered else "WITHIN_NORMAL",
        "drop_ratio": round(1.0 - min(1.0, ratio), 3),
    }
