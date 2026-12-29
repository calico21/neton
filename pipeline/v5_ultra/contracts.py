"""Strict Pydantic v2 contracts, bitemporal T_k lag rules & v5 registry persistence.

Zero mutations to frozen v4.4 modules or ``v4_experiment_registry``.
Every v5 trial (including failures) is appended immutably to ``v5_experiment_registry``
(both PostgreSQL and Parquet under ``data/v5_ultra/v5_experiment_registry.parquet``).
"""

from __future__ import annotations

import hashlib
import json
import logging
import math
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any, Literal

import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field

logger = logging.getLogger(__name__)

V5_DATA_DIR = Path("data/v5_ultra")
V5_REGISTRY_PARQUET = V5_DATA_DIR / "v5_experiment_registry.parquet"

DEV_START_DATE = date(2019, 1, 1)
DEV_END_DATE = date(2024, 12, 31)
VAL_START_DATE = date(2025, 1, 1)
VAL_END_DATE = date(2025, 12, 31)
HOLDOUT_START_DATE = date(2026, 1, 1)
HOLDOUT_END_DATE = date(2026, 12, 29)

MAX_TRIALS_PER_PILLAR = 12

SplitName = Literal["DEV_TRAIN_CV", "LOCKED_VAL_2025", "SEALED_HOLDOUT_2026", "GAUNTLET"]
PillarName = Literal[
    "P1_PORTWATCH_TRAFFIC",
    "P2_VOLATILITY_REGIME",
    "P3_MULTIFACTOR_ALPHA",
    "P4_REGIME_LEONTIEF",
]


def cot_publication_t_k_utc(as_of_tuesday: date) -> datetime:
    """Exact CFTC COT publication timestamp ``T_k`` for a Tuesday observation ``T_v``.

    CFTC measures positions on Tuesday (``weekday == 1``) and publishes Friday 15:30 ET.
    To be strictly conservative across both EST (UTC-5 -> 20:30 UTC) and EDT (UTC-4 ->
    19:30 UTC), visibility is gated at Friday **20:30 UTC** (so the first tradable daily
    close/open using the report is **Monday**).
    """
    wd = as_of_tuesday.weekday()
    days_to_fri = (4 - wd) % 7
    if days_to_fri < 3:
        days_to_fri += 7
    pub_fri = as_of_tuesday + timedelta(days=days_to_fri)
    return datetime.combine(pub_fri, time(20, 30, 0), tzinfo=UTC)


def cot_first_tradable_date(as_of_tuesday: date) -> date:
    """First daily trading date (Monday) strictly after CFTC Friday 15:30 ET publication."""
    pub_fri = cot_publication_t_k_utc(as_of_tuesday).date()
    return pub_fri + timedelta(days=3)


def portwatch_publication_t_k_utc(obs_date: date) -> datetime:
    """Exact IMF PortWatch Tuesday release timestamp ``T_k`` for daily observation ``T_v``.

    IMF PortWatch refreshes weekly on Tuesdays (~14:00 UTC). Any daily observation
    ``obs_date`` becomes available for live Pillar 2/3 market forecasting only on the
    **strictly subsequent Tuesday** ``>= obs_date + 1 day`` at ``14:00 UTC``.
    """
    wd = obs_date.weekday()  # Mon=0, Tue=1, ..., Sun=6
    days_until_next_tue = (1 - wd) % 7
    if days_until_next_tue == 0:
        days_until_next_tue = 7
    pub_tue = obs_date + timedelta(days=days_until_next_tue)
    return datetime.combine(pub_tue, time(14, 0, 0), tzinfo=UTC)


def portwatch_first_tradable_date(obs_date: date) -> date:
    """First daily cutoff ``T00:00Z`` strictly after PortWatch Tuesday 14:00 UTC release."""
    return portwatch_publication_t_k_utc(obs_date).date() + timedelta(days=1)


def compute_hypothesis_hash(payload: dict[str, Any]) -> str:
    """Deterministic SHA-256 hex digest (24 chars) of a frozen model/feature/tier config."""
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class V5TrialRecord(BaseModel):
    """Immutable trial record written to ``v5_experiment_registry``."""

    model_config = ConfigDict(extra="forbid")

    experiment_key: str = Field(..., min_length=4, max_length=160)
    pillar: PillarName
    tier: str = Field(..., min_length=1, max_length=64)
    hypothesis_hash: str = Field(..., min_length=8, max_length=64)
    git_commit: str = Field(..., min_length=4, max_length=40)
    split: SplitName
    n_obs: int = Field(..., ge=0)
    n_eff: float = Field(..., ge=0.0)
    n_trials_cum: int = Field(..., ge=1)
    metrics_json: dict[str, Any] = Field(default_factory=dict)
    passed_9_of_10: bool = False
    status: str = Field(default="EVALUATED", max_length=64)
    created_at_utc: datetime = Field(default_factory=lambda: datetime.now(UTC))


_V5_REG_SCHEMA = pa.schema(
    [
        ("experiment_key", pa.string()),
        ("pillar", pa.string()),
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


def load_v5_registry(parquet_path: Path = V5_REGISTRY_PARQUET) -> list[dict[str, Any]]:
    """Read all immutable v5 trials from Parquet."""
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


def next_v5_trial_number(
    *,
    parquet_path: Path = V5_REGISTRY_PARQUET,
    dsn: str | None = None,
) -> int:
    """Return the next monotonic cumulative v5 trial counter (never resets)."""
    rows = load_v5_registry(parquet_path)
    pq_max = max((int(r.get("n_trials_cum") or 0) for r in rows), default=len(rows))
    pg_max = 0
    if dsn:
        try:
            import psycopg

            with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT COALESCE(MAX(n_trials_cum), 0), COUNT(*) FROM v5_experiment_registry"
                )
                row = cur.fetchone()
                if row:
                    pg_max = max(int(row[0] or 0), int(row[1] or 0))
        except Exception as exc:
            logger.warning("Could not query v5_experiment_registry count: %s", exc)
    return max(pq_max, pg_max) + 1


def append_v5_trial(
    record: V5TrialRecord,
    *,
    parquet_path: Path = V5_REGISTRY_PARQUET,
    dsn: str | None = None,
) -> None:
    """Append an immutable ``V5TrialRecord`` to Parquet + optional PostgreSQL."""
    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if parquet_path.exists():
        existing = pq.read_table(parquet_path).to_pylist()
    seen = {str(r.get("experiment_key") or "") for r in existing}
    row_dict: dict[str, Any] = {
        "experiment_key": record.experiment_key,
        "pillar": record.pillar,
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
        pq.write_table(pa.Table.from_pylist(merged, schema=_V5_REG_SCHEMA), parquet_path)

    if dsn:
        try:
            import psycopg

            with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
                cur.execute(
                    """
                    INSERT INTO v5_experiment_registry (
                        experiment_key, pillar, tier, hypothesis_hash, git_commit,
                        split, n_obs, n_eff, n_trials_cum, metrics_json,
                        passed_9_of_10, status, created_at_utc
                    ) VALUES (
                        %(experiment_key)s, %(pillar)s, %(tier)s, %(hypothesis_hash)s,
                        %(git_commit)s, %(split)s, %(n_obs)s, %(n_eff)s,
                        %(n_trials_cum)s, %(metrics_json)s::jsonb,
                        %(passed_9_of_10)s, %(status)s, %(created_at_utc)s
                    )
                    ON CONFLICT (experiment_key) DO NOTHING
                    """,
                    row_dict,
                )
        except Exception as exc:
            logger.warning("Could not persist v5 trial %s to PG: %s", record.experiment_key, exc)


__all__ = [
    "DEV_END_DATE",
    "DEV_START_DATE",
    "HOLDOUT_END_DATE",
    "HOLDOUT_START_DATE",
    "MAX_TRIALS_PER_PILLAR",
    "V5_DATA_DIR",
    "V5_REGISTRY_PARQUET",
    "VAL_END_DATE",
    "VAL_START_DATE",
    "PillarName",
    "SplitName",
    "V5TrialRecord",
    "append_v5_trial",
    "compute_hypothesis_hash",
    "cot_first_tradable_date",
    "cot_publication_t_k_utc",
    "load_v5_registry",
    "next_v5_trial_number",
    "portwatch_first_tradable_date",
    "portwatch_publication_t_k_utc",
]
