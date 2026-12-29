"""Deflated Sharpe Ratio (DSR), Probabilistic Sharpe Ratio (PSR), and immutable registry.

Implements Bailey & López de Prado (2012, 2014) exactly:
- ``compute_psr``: probability that true Sharpe exceeds ``sr_benchmark`` accounting
  for skewness, Pearson kurtosis (normal = 3.0), and sample length ``n_obs``.
- ``expected_max_sharpe``: Euler-Mascheroni extreme-value approximation for the
  expected maximum Sharpe across ``n_trials`` independent trials (returns ``0.0``
  when ``n_trials == 1`` and strictly increases for ``n_trials >= 1``).
- ``compute_dsr``: PSR evaluated against ``expected_max_sharpe(n_trials)``,
  guaranteed monotonically non-increasing as ``n_trials`` grows.
- ``append_experiment_record`` / ``load_experiment_registry``: immutable append-only
  Parquet ledger (deduped by ``experiment_id``) with optional PostgreSQL insert into
  ``v4_experiment_registry`` (``ON CONFLICT (experiment_id) DO NOTHING``).
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
from scipy.stats import norm

from pipeline.contracts_v4 import ExperimentRecord

logger = logging.getLogger(__name__)

EULER_MASCHERONI: float = 0.5772156649015329
DEFAULT_REGISTRY_PARQUET = Path("data/backtests/experiment_registry.parquet")

_REGISTRY_SCHEMA = pa.schema(
    [
        ("experiment_id", pa.string()),
        ("created_at_utc", pa.string()),
        ("git_hash", pa.string()),
        ("arm_name", pa.string()),
        ("model_family", pa.string()),
        ("target_name", pa.string()),
        ("feature_list", pa.string()),
        ("hyperparams_json", pa.string()),
        ("n_folds", pa.int64()),
        ("n_episodes", pa.int64()),
        ("n_trials_cumulative", pa.int64()),
        ("roc_auc", pa.float64()),
        ("pr_auc", pa.float64()),
        ("brier_score", pa.float64()),
        ("bss", pa.float64()),
        ("log_loss", pa.float64()),
        ("conformal_coverage", pa.float64()),
        ("net_sharpe", pa.float64()),
        ("sortino", pa.float64()),
        ("calmar", pa.float64()),
        ("max_drawdown", pa.float64()),
        ("psr", pa.float64()),
        ("dsr", pa.float64()),
        ("status", pa.string()),
        ("notes", pa.string()),
    ]
)


def compute_psr(
    sr_hat: float,
    n_obs: int,
    *,
    sr_benchmark: float = 0.0,
    skew: float = 0.0,
    kurtosis: float = 3.0,
) -> float:
    """Compute Probabilistic Sharpe Ratio (Bailey & López de Prado).

    Parameters
    ----------
    sr_hat:
        Estimated (non-annualized per-period or per-episode) Sharpe ratio.
    n_obs:
        Number of return observations ``T``.
    sr_benchmark:
        Benchmark Sharpe threshold ``SR*`` (default ``0.0``).
    skew:
        Sample skewness ``gamma_3`` of returns (normal = ``0.0``).
    kurtosis:
        Sample Pearson kurtosis ``gamma_4`` of returns (normal = ``3.0``; not excess).

    Returns
    -------
    float
        Probability in ``[0.0, 1.0]`` that the true Sharpe exceeds ``sr_benchmark``.
    """
    if not (
        math.isfinite(sr_hat)
        and math.isfinite(sr_benchmark)
        and math.isfinite(skew)
        and math.isfinite(kurtosis)
    ):
        return 0.5
    if n_obs <= 1:
        return 0.5

    denom_sq = 1.0 - float(skew) * float(sr_hat) + ((float(kurtosis) - 1.0) / 4.0) * (
        float(sr_hat) ** 2
    )
    denom = math.sqrt(max(denom_sq, 1e-12))
    z = (float(sr_hat) - float(sr_benchmark)) * math.sqrt(float(n_obs - 1)) / denom
    val = float(norm.cdf(z))
    if not math.isfinite(val):
        return 1.0 if z > 0.0 else 0.0
    return float(min(1.0, max(0.0, val)))


def expected_max_sharpe(n_trials: int, *, trial_sr_std: float = 0.25) -> float:
    """Expected maximum Sharpe across ``n_trials`` independent trials.

    Uses the Bailey & López de Prado Euler-Mascheroni extreme-value formula:
        SR*_N = sigma_SR * ((1 - gamma_E) * Phi^-1(1 - 1/N) + gamma_E * Phi^-1(1 - 1/(N*e)))

    Returns ``0.0`` for ``n_trials == 1`` and is strictly increasing in ``n_trials >= 1``
    whenever ``trial_sr_std > 0``.
    """
    if n_trials < 1:
        raise ValueError(f"n_trials must be >= 1, got {n_trials}")
    if trial_sr_std < 0.0 or not math.isfinite(trial_sr_std):
        raise ValueError(f"trial_sr_std must be finite and >= 0, got {trial_sr_std}")
    if n_trials == 1 or trial_sr_std == 0.0:
        return 0.0

    p1 = 1.0 - 1.0 / float(n_trials)
    p2 = 1.0 - 1.0 / (float(n_trials) * math.e)
    z1 = float(norm.ppf(p1))
    z2 = float(norm.ppf(p2))
    sr_star = float(trial_sr_std) * (
        (1.0 - EULER_MASCHERONI) * z1 + EULER_MASCHERONI * z2
    )
    return float(max(0.0, sr_star))


def null_iid_period_sr_std(n_obs: int) -> float:
    """Analytical null IID standard deviation of period-space Sharpe ``1 / sqrt(n_obs - 1)``.

    Under the zero-mean IID null, a sample Sharpe estimated from ``n_obs`` non-overlapping
    periods has asymptotic standard error ``1 / sqrt(n_obs - 1)``. Using an arbitrary
    constant like ``0.25`` inflates ``expected_max_sharpe`` dramatically for large ``n_obs``
    (e.g. ``0.25`` vs ``0.05234`` at ``n_obs = 366``, a 4.78x inflation).
    """
    return float(1.0 / math.sqrt(float(max(1, int(n_obs) - 1))))


def expected_max_sharpe_null_iid(n_trials: int, n_obs: int) -> float:
    """Expected maximum period-space Sharpe across ``n_trials`` under the IID null."""
    return expected_max_sharpe(n_trials, trial_sr_std=null_iid_period_sr_std(n_obs))


def compute_dsr(
    sr_hat: float,
    n_obs: int,
    n_trials: int,
    *,
    trial_sr_std: float = 0.25,
    skew: float = 0.0,
    kurtosis: float = 3.0,
) -> float:
    """Compute Deflated Sharpe Ratio (DSR), monotonically non-increasing in ``n_trials``."""
    sr_star = expected_max_sharpe(n_trials, trial_sr_std=trial_sr_std)
    return compute_psr(
        sr_hat,
        n_obs,
        sr_benchmark=sr_star,
        skew=skew,
        kurtosis=kurtosis,
    )


def compute_homogeneous_dsr(
    sr_hat_period: float,
    n_obs: int,
    *,
    homogeneous_srs_period: list[float] | tuple[float, ...],
    total_n_trials: int,
    n_eff: float | None = None,
    skew: float = 0.0,
    kurtosis: float = 3.0,
) -> dict[str, float | int]:
    """Compute DSR strictly in homogeneous period-space Sharpe units.

    Reports BOTH:
    - ``dsr_homogeneous_trials``: uses empirical ``std(homogeneous_srs_period)`` across
      ONLY matching target/frequency/period-space trials (falls back to the null IID
      bound ``1 / sqrt(n_eff - 1)`` when fewer than 2 homogeneous trials are available).
    - ``dsr_null_iid``: uses the analytical null IID std ``1 / sqrt(n_eff - 1)`` across
      ``total_n_trials`` without ever pooling annualized, mixed-horizon, or broken-scale
      Sharpe ratios into ``V[SR_hat]``.
    """
    n_eff_i = (
        max(2, round(float(n_eff)))
        if (n_eff is not None and math.isfinite(n_eff))
        else max(2, int(n_obs))
    )
    finite_h = [float(s) for s in homogeneous_srs_period if math.isfinite(float(s))]
    n_hom = max(1, len(finite_h))

    std_null = null_iid_period_sr_std(n_eff_i)
    sr_star_null = expected_max_sharpe(max(1, int(total_n_trials)), trial_sr_std=std_null)
    psr = compute_psr(sr_hat_period, n_eff_i, sr_benchmark=0.0, skew=skew, kurtosis=kurtosis)
    dsr_null = compute_psr(
        sr_hat_period, n_eff_i, sr_benchmark=sr_star_null, skew=skew, kurtosis=kurtosis
    )

    if len(finite_h) >= 2:
        mu_h = sum(finite_h) / float(len(finite_h))
        var_h = sum((x - mu_h) ** 2 for x in finite_h) / float(len(finite_h) - 1)
        std_hom = math.sqrt(max(var_h, 0.0))
    else:
        std_hom = std_null
    # Ensure homogeneous std never collapses below numerical floor if all trials identical.
    effective_hom_std = max(std_hom, std_null) if len(finite_h) < 2 else std_hom
    sr_star_hom = expected_max_sharpe(n_hom, trial_sr_std=effective_hom_std)
    dsr_hom = compute_psr(
        sr_hat_period, n_eff_i, sr_benchmark=sr_star_hom, skew=skew, kurtosis=kurtosis
    )

    return {
        "sr_hat_period": float(sr_hat_period),
        "n_obs": int(n_obs),
        "n_eff": int(n_eff_i),
        "total_n_trials": int(max(1, int(total_n_trials))),
        "n_homogeneous_trials": len(finite_h),
        "trial_sr_std_null_iid": float(std_null),
        "expected_max_sr_null_iid": float(sr_star_null),
        "dsr_null_iid": float(dsr_null),
        "trial_sr_std_homogeneous": float(effective_hom_std),
        "expected_max_sr_homogeneous": float(sr_star_hom),
        "dsr_homogeneous_trials": float(dsr_hom),
        "psr": float(psr),
    }


def _record_to_row(record: ExperimentRecord) -> dict[str, Any]:
    return {
        "experiment_id": record.experiment_id,
        "created_at_utc": record.created_at_utc.isoformat(),
        "git_hash": record.git_hash,
        "arm_name": record.arm_name,
        "model_family": record.model_family,
        "target_name": record.target_name,
        "feature_list": json.dumps(list(record.feature_list)),
        "hyperparams_json": json.dumps(dict(record.hyperparams_json), default=str),
        "n_folds": int(record.n_folds),
        "n_episodes": int(record.n_episodes),
        "n_trials_cumulative": int(record.n_trials_cumulative),
        "roc_auc": record.roc_auc,
        "pr_auc": record.pr_auc,
        "brier_score": record.brier_score,
        "bss": record.bss,
        "log_loss": record.log_loss,
        "conformal_coverage": record.conformal_coverage,
        "net_sharpe": record.net_sharpe,
        "sortino": record.sortino,
        "calmar": record.calmar,
        "max_drawdown": record.max_drawdown,
        "psr": record.psr,
        "dsr": record.dsr,
        "status": record.status.value,
        "notes": record.notes,
    }


def _insert_record_postgres(record: ExperimentRecord, dsn: str) -> None:
    import psycopg

    row = _record_to_row(record)
    with psycopg.connect(dsn, autocommit=True) as conn, conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO v4_experiment_registry (
                experiment_id, created_at_utc, git_hash, arm_name, model_family,
                target_name, feature_list, hyperparams_json, n_folds, n_episodes,
                n_trials_cumulative, roc_auc, pr_auc, brier_score, bss, log_loss,
                conformal_coverage, net_sharpe, sortino, calmar, max_drawdown,
                psr, dsr, status, notes
            ) VALUES (
                %(experiment_id)s, %(created_at_utc)s, %(git_hash)s, %(arm_name)s,
                %(model_family)s, %(target_name)s, %(feature_list)s::jsonb,
                %(hyperparams_json)s::jsonb, %(n_folds)s, %(n_episodes)s,
                %(n_trials_cumulative)s, %(roc_auc)s, %(pr_auc)s, %(brier_score)s,
                %(bss)s, %(log_loss)s, %(conformal_coverage)s, %(net_sharpe)s,
                %(sortino)s, %(calmar)s, %(max_drawdown)s, %(psr)s, %(dsr)s,
                %(status)s, %(notes)s
            )
            ON CONFLICT (experiment_id) DO NOTHING
            """,
            row,
        )


def append_experiment_record(
    record: ExperimentRecord,
    *,
    parquet_path: Path = DEFAULT_REGISTRY_PARQUET,
    dsn: str | None = None,
) -> None:
    """Append an immutable ``ExperimentRecord`` to Parquet and optionally PostgreSQL.

    Deduplicates strictly by ``experiment_id`` so existing records are never mutated
    or deleted (preserving immutable audit history and trigger invariants).
    """
    parquet_path.parent.mkdir(parents=True, exist_ok=True)
    existing: list[dict[str, Any]] = []
    if parquet_path.exists():
        existing = pq.read_table(parquet_path).to_pylist()

    seen_ids = {str(r.get("experiment_id") or "") for r in existing}
    if record.experiment_id not in seen_ids:
        merged = [*existing, _record_to_row(record)]
        table = pa.Table.from_pylist(merged, schema=_REGISTRY_SCHEMA)
        pq.write_table(table, parquet_path)

    if dsn:
        try:
            _insert_record_postgres(record, dsn)
        except Exception as exc:
            logger.warning(
                "Could not persist ExperimentRecord %s to Postgres: %s",
                record.experiment_id,
                exc,
            )


def load_experiment_registry(
    parquet_path: Path = DEFAULT_REGISTRY_PARQUET,
) -> list[dict[str, Any]]:
    """Load all records from the immutable experiment registry Parquet file."""
    if not parquet_path.exists():
        return []
    rows = pq.read_table(parquet_path).to_pylist()
    out: list[dict[str, Any]] = []
    for r in rows:
        item = dict(r)
        raw_feats = item.get("feature_list")
        if isinstance(raw_feats, str):
            try:
                item["feature_list"] = json.loads(raw_feats)
            except json.JSONDecodeError:
                item["feature_list"] = []
        raw_hp = item.get("hyperparams_json")
        if isinstance(raw_hp, str):
            try:
                item["hyperparams_json"] = json.loads(raw_hp)
            except json.JSONDecodeError:
                item["hyperparams_json"] = {}
        out.append(item)
    return out
