"""Immutable experiment registry persistence for Neton v6 TITAN.

Mirrors every trial immutably into PostgreSQL ``v6_experiment_registry`` (append-only
trigger forbidding UPDATE/DELETE) and ``data/v6_titan/v6_experiment_registry.parquet``.
Enforces the closed hypothesis budget ``MAX_V6_TOTAL_TRIALS = 24``.
"""

from __future__ import annotations

import json
import logging
import math
import subprocess
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field

from pipeline.v6_titan.contracts import (
    MAX_V6_TOTAL_TRIALS,
    V6_DEFAULT_PG_DSN,
    V6_REGISTRY_PARQUET,
    EngineName,
    SplitName,
)

logger = logging.getLogger(__name__)


class V6TrialRecord(BaseModel):
    """Strict immutable trial record stored in ``v6_experiment_registry``."""

    model_config = ConfigDict(extra="forbid")

    experiment_key: str = Field(..., min_length=4, max_length=160)
    engine: EngineName
    tier: str = Field(..., min_length=1, max_length=64)
    hypothesis_hash: str = Field(..., min_length=8, max_length=64)
    git_commit: str = Field(..., min_length=4, max_length=40)
    split: SplitName
    n_obs: int = Field(..., ge=0)
    n_eff: float = Field(..., ge=0.0)
    n_trials_cum: int = Field(..., ge=1, le=MAX_V6_TOTAL_TRIALS)
    metrics_json: dict[str, Any] = Field(default_factory=dict)
    passed_9_of_10: bool = False
    status: str = Field(default="EVALUATED", max_length=64)
    created_at_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))


_V6_REG_SCHEMA = pa.schema(
    [
        ("experiment_key", pa.string()),
        ("engine", pa.string()),
        ("tier", pa.string()),
        ("hypothesis_hash", pa.string()),
        ("git_commit", pa.string()),
        ("split", pa.string()),
        ("n_obs", pa.int64()),
        ("n_eff", pa.float64()),
        ("n_trials_cum", pa.int64()),
        ("metrics_json", pa.string()),
        ("passed_9_of_10", pa.bool_()),
        ("status", pa.string()),
        ("created_at_utc", pa.string()),
    ]
)


def current_git_commit() -> str:
    """Return short HEAD commit SHA (fallback ``unknown``)."""
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return out.strip() or "unknown"
    except Exception:
        return "unknown"


def load_v6_registry(parquet_path: Path = V6_REGISTRY_PARQUET) -> list[dict[str, Any]]:
    """Load all immutable v6 trials from Parquet."""
    if not parquet_path.exists():
        return []
    rows = pq.read_table(parquet_path).to_pylist()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        raw_m = item.get("metrics_json")
        if isinstance(raw_m, str):
            try:
                item["metrics_json"] = json.loads(raw_m)
            except json.JSONDecodeError:
                item["metrics_json"] = {}
        out.append(item)
    return out


def count_v6_trials(
    *,
    parquet_path: Path = V6_REGISTRY_PARQUET,
    dsn: str | None = V6_DEFAULT_PG_DSN,
) -> int:
    """Return exact cumulative v6 trial count (max of Parquet & PostgreSQL)."""
    rows = load_v6_registry(parquet_path)
    pq_max = max((int(r.get("n_trials_cum") or 0) for r in rows), default=len(rows))
    pq_count = len(rows)
    pg_max = 0
    if dsn:
        try:
            import psycopg

            with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT COALESCE(MAX(n_trials_cum), 0), COUNT(*) FROM v6_experiment_registry"
                )
                row = cur.fetchone()
                if row:
                    pg_max = max(int(row[0] or 0), int(row[1] or 0))
        except Exception as exc:
            logger.warning("Could not query v6_experiment_registry count: %s", exc)
    return max(pq_max, pq_count, pg_max)


def next_v6_trial_number(
    *,
    parquet_path: Path = V6_REGISTRY_PARQUET,
    dsn: str | None = V6_DEFAULT_PG_DSN,
) -> int:
    """Return next monotonic cumulative v6 trial counter (never resets, hard-capped)."""
    nxt = count_v6_trials(parquet_path=parquet_path, dsn=dsn) + 1
    if nxt > MAX_V6_TOTAL_TRIALS:
        raise RuntimeError(
            f"v6 trial budget exhausted: next={nxt} > MAX_V6_TOTAL_TRIALS={MAX_V6_TOTAL_TRIALS}"
        )
    return nxt


def append_v6_trial(
    record: V6TrialRecord,
    *,
    parquet_path: Path = V6_REGISTRY_PARQUET,
    dsn: str | None = V6_DEFAULT_PG_DSN,
) -> None:
    """Append an immutable ``V6TrialRecord`` to Parquet + PostgreSQL."""
    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if parquet_path.exists():
        existing = pq.read_table(parquet_path).to_pylist()
    seen = {str(r.get("experiment_key") or "") for r in existing}
    row_dict: dict[str, Any] = {
        "experiment_key": record.experiment_key,
        "engine": record.engine,
        "tier": record.tier,
        "hypothesis_hash": record.hypothesis_hash,
        "git_commit": record.git_commit,
        "split": record.split,
        "n_obs": int(record.n_obs),
        "n_eff": float(record.n_eff) if math.isfinite(record.n_eff) else 0.0,
        "n_trials_cum": int(record.n_trials_cum),
        "metrics_json": json.dumps(record.metrics_json, default=str),
        "passed_9_of_10": bool(record.passed_9_of_10),
        "status": record.status,
        "created_at_utc": record.created_at_utc.astimezone(UTC).isoformat(),
    }
    if record.experiment_key not in seen:
        merged = [*existing, row_dict]
        pq.write_table(pa.Table.from_pylist(merged, schema=_V6_REG_SCHEMA), parquet_path)

    if dsn:
        try:
            import psycopg

            with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO v6_experiment_registry (
                        experiment_key, engine, tier, hypothesis_hash, git_commit,
                        split, n_obs, n_eff, n_trials_cum, metrics_json,
                        passed_9_of_10, status, created_at_utc
                    ) VALUES (
                        %(experiment_key)s, %(engine)s, %(tier)s, %(hypothesis_hash)s,
                        %(git_commit)s, %(split)s, %(n_obs)s, %(n_eff)s,
                        %(n_trials_cum)s, %(metrics_json)s::jsonb,
                        %(passed_9_of_10)s, %(status)s, %(created_at_utc)s
                    )
                    ON CONFLICT (experiment_key) DO NOTHING
                    """,
                    row_dict,
                )
        except Exception as exc:
            logger.warning("Could not persist v6 trial %s to PG: %s", record.experiment_key, exc)


__all__ = [
    "V6TrialRecord",
    "append_v6_trial",
    "count_v6_trials",
    "current_git_commit",
    "load_v6_registry",
    "next_v6_trial_number",
]
