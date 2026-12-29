"""Pre-registered parsimonious model families & CQR regression for Neton v4.2.

Implements the exact locked feature whitelists and 5 model families specified in
``docs/PREREGISTRATION_V4_2.md`` (ZERO ``weather_wind_max`` features!):

- ``MACRO_CROSS_ASSET_FEATURES`` (10 features)
- ``OSINT_PHYSICAL_RESIDUAL_FEATURES`` (10 features)
- ``COMBINED_12_FEATURES`` (12 features)
- ``MONOTONE_CONSTRAINTS_12`` (exact ``+1`` on all except ``0`` on ``gdelt_missing_flag``)

Model families (all expose ``.fit(...)`` and ``.predict_proba(...) -> 1D float64``):
1. ``M0ClimatologyPrior`` — Empirical-Bayes shrunk per-theater prevalence.
2. ``M1ArmAMacroPrice`` — L2 LogisticRegression on ``MACRO_CROSS_ASSET_FEATURES``.
3. ``M2SparseL2LinearV42`` — L2 LogisticRegression on ``COMBINED_12_FEATURES``.
4. ``M3MonotonicShallowLGBM`` — Shallow monotone LightGBM + monotone Platt calibration.
5. ``M4NestedLogOddsStacker`` — Frozen ``logit(p_m1)`` offset + L2-shrunk OSINT residual
   with explicit ``0.0`` null weight option so pure noise reverts identically to ``M1``.

Plus ``fit_predict_regression_cqr`` implementing chronological 75%/25% split
Conformalized Quantile Regression (Romano, Patterson & Candès 2019).
"""

from __future__ import annotations

import math
import warnings
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

import lightgbm as lgb
import numpy as np
from numpy.typing import ArrayLike, NDArray
from scipy.optimize import minimize
from scipy.special import expit
from sklearn.linear_model import LogisticRegression, QuantileRegressor, Ridge

FloatArray = NDArray[np.float64]

MACRO_CROSS_ASSET_FEATURES: tuple[str, ...] = (
    "ovx_vix_ratio",
    "ovx_vix_z60",
    "brent_wti_spread",
    "brent_wti_z60",
    "defense_vs_airlines_mom5",
    "energy_vs_spy_mom5",
    "gold_vs_dgs10_resid",
    "freight_vol_ratio",
    "semis_rel_mom5",
    "alfred_dgs10_chg20",
)

OSINT_PHYSICAL_RESIDUAL_FEATURES: tuple[str, ...] = (
    "neg_goldstein_z30",
    "neg_goldstein_p10_tail",
    "material_conflict_ratio",
    "gdelt_event_burst_z30",
    "gdelt_missing_flag",
    "wiki_burst_z30",
    "bgp_pfx_drop_z30",
    "novel_hotspot_h3_log",
    "bocpd_cp_prob",
    "hmm_p_escalated",
)

COMBINED_12_FEATURES: tuple[str, ...] = (
    "ovx_vix_z60",
    "brent_wti_z60",
    "defense_vs_airlines_mom5",
    "energy_vs_spy_mom5",
    "gold_vs_dgs10_resid",
    "freight_vol_ratio",
    "neg_goldstein_z30",
    "material_conflict_ratio",
    "gdelt_missing_flag",
    "wiki_burst_z30",
    "bgp_pfx_drop_z30",
    "bocpd_cp_prob",
)

MONOTONE_CONSTRAINTS_12: tuple[int, ...] = (
    1,  # ovx_vix_z60
    1,  # brent_wti_z60
    1,  # defense_vs_airlines_mom5
    1,  # energy_vs_spy_mom5
    1,  # gold_vs_dgs10_resid
    1,  # freight_vol_ratio
    1,  # neg_goldstein_z30
    1,  # material_conflict_ratio
    0,  # gdelt_missing_flag
    1,  # wiki_burst_z30
    1,  # bgp_pfx_drop_z30
    1,  # bocpd_cp_prob
)

_C_GRID_STANDARD: tuple[float, ...] = (0.01, 0.05, 0.1, 0.5, 1.0)
_C_GRID_RESIDUAL: tuple[float, ...] = (0.0, 0.001, 0.005, 0.01, 0.05, 0.1, 0.5)
_RIDGE_ALPHA_GRID: tuple[float, ...] = (0.1, 1.0, 10.0, 100.0)


def _safe_float(val: Any) -> float:
    if val is None:
        return float("nan")
    try:
        out = float(val)
    except (TypeError, ValueError):
        return float("nan")
    return out if math.isfinite(out) else float("nan")


def _logit(p: FloatArray) -> FloatArray:
    pc = np.clip(p, 1e-6, 1.0 - 1e-6)
    return np.asarray(np.log(pc / (1.0 - pc)), dtype=np.float64)


def _bce_loss(y_bin: FloatArray, probs: FloatArray) -> float:
    pc = np.clip(probs, 1e-7, 1.0 - 1e-7)
    return float(-np.mean(y_bin * np.log(pc) + (1.0 - y_bin) * np.log(1.0 - pc)))


def _extract_matrix(x: Any, feature_names: Sequence[str]) -> FloatArray:
    """Convert ndarray / DataFrame-like / dict-of-cols / row-dicts into 2D float64 array."""
    n_feats = len(feature_names)
    if isinstance(x, Mapping):
        if not x:
            return np.empty((0, n_feats), dtype=np.float64)
        first_col = next(iter(x.values()))
        n_rows = len(first_col)
        mat = np.full((n_rows, n_feats), np.nan, dtype=np.float64)
        for j, name in enumerate(feature_names):
            if name in x:
                col_arr = np.asarray(
                    [_safe_float(v) for v in x[name]],
                    dtype=np.float64,
                )
                if col_arr.size != n_rows:
                    raise ValueError(f"Column {name!r} length {col_arr.size} != {n_rows}")
                mat[:, j] = col_arr
        return mat

    # Duck-typed DataFrame (pandas / polars) without importing pandas.
    if hasattr(x, "columns") and hasattr(x, "__getitem__"):
        cols = set(x.columns)
        n_rows = len(x)
        mat = np.full((n_rows, n_feats), np.nan, dtype=np.float64)
        for j, name in enumerate(feature_names):
            if name in cols:
                raw_col = x[name]
                if hasattr(raw_col, "to_numpy"):
                    arr_c = np.asarray(raw_col.to_numpy(), dtype=np.float64)
                else:
                    arr_c = np.asarray([_safe_float(v) for v in raw_col], dtype=np.float64)
                mat[:, j] = np.where(np.isfinite(arr_c), arr_c, np.nan)
        return mat

    # Sequence of row dicts (e.g. pyarrow Table.to_pylist()).
    if (
        isinstance(x, Sequence)
        and not isinstance(x, (str, bytes))
        and len(x) > 0
        and isinstance(x[0], Mapping)
    ):
        n_rows = len(x)
        mat = np.full((n_rows, n_feats), np.nan, dtype=np.float64)
        for i, row in enumerate(x):
            for j, name in enumerate(feature_names):
                if name in row:
                    mat[i, j] = _safe_float(row[name])
        return mat

    arr = np.asarray(x, dtype=np.float64)
    if arr.ndim == 1:
        arr = arr.reshape(1, n_feats) if n_feats > 0 and arr.size == n_feats else arr.reshape(-1, 1)
    if arr.ndim != 2:
        raise ValueError(f"Expected 2D feature array, got shape {arr.shape}")
    return arr


def _extract_theaters(
    x: Any,
    theaters: Sequence[str] | NDArray[Any] | None,
    n_rows: int,
) -> list[str] | None:
    if theaters is not None:
        arr = [str(t) for t in theaters]
        if len(arr) != n_rows:
            raise ValueError(f"theaters length {len(arr)} != n_rows {n_rows}")
        return arr
    if isinstance(x, Mapping) and "theater" in x:
        return [str(t) for t in x["theater"]]
    if hasattr(x, "columns") and "theater" in set(x.columns):
        return [str(t) for t in x["theater"]]
    if (
        isinstance(x, Sequence)
        and not isinstance(x, (str, bytes))
        and len(x) == n_rows
        and n_rows > 0
        and isinstance(x[0], Mapping)
        and "theater" in x[0]
    ):
        return [str(row.get("theater", "")) for row in x]
    return None


@dataclass
class _FoldPreprocessor:
    """Fold-only winsorizer ([p1, p99]), median imputer, and z-score scaler."""

    lo_: FloatArray | None = None
    hi_: FloatArray | None = None
    median_: FloatArray | None = None
    mean_: FloatArray | None = None
    std_: FloatArray | None = None

    def fit(self, x: FloatArray) -> _FoldPreprocessor:
        n_cols = x.shape[1]
        lo = np.zeros(n_cols, dtype=np.float64)
        hi = np.zeros(n_cols, dtype=np.float64)
        med = np.zeros(n_cols, dtype=np.float64)
        mean = np.zeros(n_cols, dtype=np.float64)
        std = np.ones(n_cols, dtype=np.float64)

        for j in range(n_cols):
            col = x[:, j]
            fin = col[np.isfinite(col)]
            if fin.size == 0:
                continue
            p01, p99 = np.percentile(fin, [1.0, 99.0])
            lo[j] = float(p01)
            hi[j] = float(p99)
            clipped = np.clip(fin, lo[j], hi[j])
            med[j] = float(np.median(clipped))
            filled = np.where(np.isfinite(col), np.clip(col, lo[j], hi[j]), med[j])
            mean[j] = float(np.mean(filled))
            s = float(np.std(filled))
            std[j] = s if s > 1e-8 else 1.0

        self.lo_ = lo
        self.hi_ = hi
        self.median_ = med
        self.mean_ = mean
        self.std_ = std
        return self

    def transform(self, x: FloatArray) -> FloatArray:
        if (
            self.lo_ is None
            or self.hi_ is None
            or self.median_ is None
            or self.mean_ is None
            or self.std_ is None
        ):
            raise RuntimeError("_FoldPreprocessor must be fit before transform()")
        out = np.empty_like(x, dtype=np.float64)
        for j in range(x.shape[1]):
            col = x[:, j]
            filled = np.where(
                np.isfinite(col),
                np.clip(col, self.lo_[j], self.hi_[j]),
                self.median_[j],
            )
            out[:, j] = (filled - self.mean_[j]) / self.std_[j]
        return out

    def fit_transform(self, x: FloatArray) -> FloatArray:
        return self.fit(x).transform(x)


def _to_utc_day_array(dates: Sequence[Any] | NDArray[Any]) -> NDArray[Any]:
    """Normalize ISO strings / datetimes / UTC timestamps safely to ``datetime64[D]``."""
    out_strs: list[str] = []
    for raw in dates:
        if isinstance(raw, np.datetime64):
            s = np.datetime_as_string(raw, unit="D")
            out_strs.append(str(s)[:10])
        elif hasattr(raw, "astimezone") and hasattr(raw, "utcoffset"):
            try:
                from datetime import UTC as _UTC

                dt_utc = raw.astimezone(_UTC) if raw.utcoffset() is not None else raw
                out_strs.append(dt_utc.strftime("%Y-%m-%d"))
            except Exception:
                out_strs.append(str(raw)[:10])
        else:
            out_strs.append(str(raw)[:10])
    return np.asarray(out_strs, dtype="datetime64[D]")


def purged_date_splits(
    dates: Sequence[Any] | NDArray[Any],
    *,
    k: int = 3,
    horizon: int = 7,
    embargo: int = 20,
) -> list[tuple[NDArray[np.int64], NDArray[np.int64]]]:
    """Calendar-date K-block purged & embargoed CV splits (handles duplicate theater dates).

    Safely normalizes UTC timestamps to ``datetime64[D]``, partitions unique sorted
    calendar dates into ``k`` contiguous blocks, and excludes from training every row
    whose date falls inside ``[val_start - purge, val_end + embargo]`` where
    ``purge = max(int(horizon), 10)``.
    """
    day_arr = _to_utc_day_array(dates)
    n = int(day_arr.size)
    if n < 6:
        return []
    uniq_days = np.unique(day_arr)
    if uniq_days.size < 2:
        return []
    k_eff = min(max(2, int(k)), int(uniq_days.size))
    purge_days = np.timedelta64(max(int(horizon), 10), "D")
    embargo_days = np.timedelta64(max(0, int(embargo)), "D")
    chunks = np.array_split(uniq_days, k_eff)

    splits: list[tuple[NDArray[np.int64], NDArray[np.int64]]] = []
    for chunk in chunks:
        if chunk.size == 0:
            continue
        val_start = chunk[0]
        val_end = chunk[-1]
        va_mask = (day_arr >= val_start) & (day_arr <= val_end)
        tr_mask = (day_arr < (val_start - purge_days)) | (day_arr > (val_end + embargo_days))
        va_idx = np.flatnonzero(va_mask).astype(np.int64)
        tr_idx = np.flatnonzero(tr_mask).astype(np.int64)
        if va_idx.size > 0 and tr_idx.size >= 4:
            splits.append((tr_idx, va_idx))
    return splits


def oof_probs(
    x: Any,
    y: ArrayLike,
    dates: Sequence[Any] | NDArray[Any],
    *,
    feature_names: Sequence[str] = MACRO_CROSS_ASSET_FEATURES,
    c_grid: Sequence[float] = _C_GRID_STANDARD,
    k: int = 3,
    horizon: int = 7,
    embargo: int = 20,
) -> FloatArray:
    """Compute strictly out-of-fold ``M1`` probabilities via :func:`purged_date_splits`.

    Any row lacking an out-of-fold prediction stays ``nan`` so callers can filter
    ``np.isfinite(p)`` cleanly before taking ``logit()`` (clipping finite values to
    ``[1e-6, 1 - 1e-6]``).
    """
    x_mat = _extract_matrix(x, feature_names)
    yb = (np.asarray(y, dtype=np.float64).reshape(-1) > 0.5).astype(np.float64)
    n = int(yb.size)
    out = np.full(n, np.nan, dtype=np.float64)
    splits = purged_date_splits(dates, k=k, horizon=horizon, embargo=embargo)
    if not splits:
        return out
    for tr_idx, va_idx in splits:
        y_tr = yb[tr_idx]
        if np.all(y_tr == y_tr[0]):
            fill = float(np.clip(np.mean(y_tr), 1e-6, 1.0 - 1e-6))
            out[va_idx] = fill
            continue
        c_val = _select_best_c_logistic(
            x_mat[tr_idx], y_tr, c_grid, n_splits=k, dates=np.asarray(dates)[tr_idx],
            horizon=horizon, embargo=embargo,
        )
        prep = _FoldPreprocessor()
        x_tr_s = prep.fit_transform(x_mat[tr_idx])
        x_va_s = prep.transform(x_mat[va_idx])
        clf = _fit_logistic_l2(x_tr_s, y_tr, c_val)
        p_va = np.asarray(clf.predict_proba(x_va_s)[:, 1], dtype=np.float64)
        out[va_idx] = np.clip(p_va, 1e-6, 1.0 - 1e-6)
    return out


def _temporal_block_splits(
    n_samples: int,
    n_splits: int = 3,
) -> list[tuple[NDArray[np.int64], NDArray[np.int64]]]:
    """Contiguous chronological K-block CV splits strictly inside a training fold."""
    if n_samples < 6:
        return []
    k = min(max(2, n_splits), n_samples // 3)
    indices = np.arange(n_samples, dtype=np.int64)
    chunks = np.array_split(indices, k)
    splits: list[tuple[NDArray[np.int64], NDArray[np.int64]]] = []
    for i in range(k):
        val_idx = chunks[i]
        if val_idx.size == 0:
            continue
        tr_parts = [chunks[j] for j in range(k) if j != i]
        tr_idx = np.concatenate(tr_parts) if tr_parts else np.empty(0, dtype=np.int64)
        if tr_idx.size >= 4:
            splits.append((tr_idx, val_idx))
    return splits


def _fit_logistic_l2(x_scaled: FloatArray, y_bin: FloatArray, c_val: float) -> LogisticRegression:
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        clf = LogisticRegression(
            C=float(c_val),
            solver="lbfgs",
            max_iter=1000,
        )
        clf.fit(x_scaled, y_bin.astype(np.int64))
        return clf


def _select_best_c_logistic(
    x_raw: FloatArray,
    y_bin: FloatArray,
    c_grid: Sequence[float],
    n_splits: int = 3,
    *,
    dates: Sequence[Any] | NDArray[Any] | None = None,
    horizon: int = 7,
    embargo: int = 20,
) -> float:
    splits = (
        purged_date_splits(dates, k=n_splits, horizon=horizon, embargo=embargo)
        if dates is not None
        else _temporal_block_splits(int(y_bin.size), n_splits=n_splits)
    )
    if not splits:
        return float(c_grid[len(c_grid) // 2])

    # Guard inner validation chunks where len(unique(y_va)) < 2 (avoid single-class distortion).
    usable = [(tr, va) for tr, va in splits if np.unique(y_bin[va]).size >= 2]
    eval_splits = usable if usable else splits

    best_c = float(c_grid[0])
    best_loss = float("inf")
    for c_val in c_grid:
        losses: list[float] = []
        for tr_idx, va_idx in eval_splits:
            y_tr = y_bin[tr_idx]
            y_va = y_bin[va_idx]
            if np.all(y_tr == y_tr[0]):
                p_va = np.full(y_va.size, float(np.clip(np.mean(y_tr), 1e-6, 1.0 - 1e-6)))
            else:
                prep = _FoldPreprocessor()
                x_tr_s = prep.fit_transform(x_raw[tr_idx])
                x_va_s = prep.transform(x_raw[va_idx])
                clf = _fit_logistic_l2(x_tr_s, y_tr, float(c_val))
                p_va = np.asarray(clf.predict_proba(x_va_s)[:, 1], dtype=np.float64)
            losses.append(_bce_loss(y_va, p_va))
        mean_loss = float(np.mean(losses))
        if mean_loss < best_loss - 1e-9:
            best_loss = mean_loss
            best_c = float(c_val)
    return best_c


class M0ClimatologyPrior:
    """In-fold global & empirical-Bayes shrunk per-theater prevalence baseline."""

    def __init__(self, *, prior_strength: float = 20.0) -> None:
        self.prior_strength = float(max(0.0, prior_strength))
        self.global_prior_: float = 0.5
        self.theater_priors_: dict[str, float] = {}

    def fit(
        self,
        x: Any,
        y: ArrayLike,
        *,
        theaters: Sequence[str] | NDArray[Any] | None = None,
    ) -> M0ClimatologyPrior:
        yb = (np.asarray(y, dtype=np.float64).reshape(-1) > 0.5).astype(np.float64)
        n = int(yb.size)
        if n == 0:
            self.global_prior_ = 0.5
            self.theater_priors_ = {}
            return self

        p_glob = float(np.clip(np.mean(yb), 1e-6, 1.0 - 1e-6))
        self.global_prior_ = p_glob
        self.theater_priors_ = {}

        th_list = _extract_theaters(x, theaters, n)
        if th_list is not None:
            sums: dict[str, float] = {}
            cnts: dict[str, int] = {}
            for th, yi in zip(th_list, yb, strict=True):
                sums[th] = sums.get(th, 0.0) + float(yi)
                cnts[th] = cnts.get(th, 0) + 1
            for th, cnt in cnts.items():
                p_t = (sums[th] + self.prior_strength * p_glob) / (float(cnt) + self.prior_strength)
                self.theater_priors_[th] = float(np.clip(p_t, 1e-6, 1.0 - 1e-6))
        return self

    def predict_proba(
        self,
        x: Any,
        *,
        theaters: Sequence[str] | NDArray[Any] | None = None,
    ) -> FloatArray:
        if isinstance(x, Mapping):
            n_rows = len(next(iter(x.values()))) if x else 0
        elif hasattr(x, "__len__"):
            n_rows = len(x)
        else:
            n_rows = int(np.asarray(x).shape[0])

        th_list = _extract_theaters(x, theaters, n_rows)
        if th_list is None or not self.theater_priors_:
            return np.full(n_rows, self.global_prior_, dtype=np.float64)
        return np.asarray(
            [self.theater_priors_.get(th, self.global_prior_) for th in th_list],
            dtype=np.float64,
        )


class M1ArmAMacroPrice:
    """L2-regularized LogisticRegression on ``MACRO_CROSS_ASSET_FEATURES``."""

    def __init__(
        self,
        *,
        feature_names: Sequence[str] = MACRO_CROSS_ASSET_FEATURES,
        c_grid: Sequence[float] = _C_GRID_STANDARD,
        inner_splits: int = 3,
    ) -> None:
        self.feature_names: tuple[str, ...] = tuple(feature_names)
        self.c_grid: tuple[float, ...] = tuple(float(c) for c in c_grid)
        self.inner_splits = int(inner_splits)
        self.preprocessor_: _FoldPreprocessor | None = None
        self.model_: LogisticRegression | None = None
        self.best_c_: float | None = None
        self.constant_prob_: float | None = None

    def fit(
        self,
        x: Any,
        y: ArrayLike,
        *,
        dates: Sequence[Any] | NDArray[Any] | None = None,
        horizon: int = 7,
        embargo: int = 20,
    ) -> M1ArmAMacroPrice:
        x_mat = _extract_matrix(x, self.feature_names)
        yb = (np.asarray(y, dtype=np.float64).reshape(-1) > 0.5).astype(np.float64)
        if x_mat.shape[0] != yb.size:
            raise ValueError(f"X rows {x_mat.shape[0]} != y len {yb.size}")

        if yb.size < 4 or np.all(yb == yb[0]):
            self.constant_prob_ = float(np.clip(np.mean(yb), 1e-6, 1.0 - 1e-6)) if yb.size else 0.5
            self.model_ = None
            self.preprocessor_ = None
            self.best_c_ = None
            return self

        self.constant_prob_ = None
        self.best_c_ = _select_best_c_logistic(
            x_mat,
            yb,
            self.c_grid,
            n_splits=self.inner_splits,
            dates=dates,
            horizon=horizon,
            embargo=embargo,
        )
        self.preprocessor_ = _FoldPreprocessor()
        x_scaled = self.preprocessor_.fit_transform(x_mat)
        self.model_ = _fit_logistic_l2(x_scaled, yb, self.best_c_)
        return self

    def predict_proba(self, x: Any) -> FloatArray:
        x_mat = _extract_matrix(x, self.feature_names)
        if self.constant_prob_ is not None or self.model_ is None or self.preprocessor_ is None:
            fill = 0.5 if self.constant_prob_ is None else self.constant_prob_
            return np.full(x_mat.shape[0], fill, dtype=np.float64)
        x_scaled = self.preprocessor_.transform(x_mat)
        probs = np.asarray(self.model_.predict_proba(x_scaled)[:, 1], dtype=np.float64)
        return np.clip(probs, 0.0, 1.0)


class M2SparseL2LinearV42:
    """L2-regularized LogisticRegression on the locked ``COMBINED_12_FEATURES`` whitelist."""

    def __init__(
        self,
        *,
        feature_names: Sequence[str] = COMBINED_12_FEATURES,
        c_grid: Sequence[float] = _C_GRID_STANDARD,
        inner_splits: int = 3,
    ) -> None:
        self.feature_names: tuple[str, ...] = tuple(feature_names)
        self.c_grid: tuple[float, ...] = tuple(float(c) for c in c_grid)
        self.inner_splits = int(inner_splits)
        self.preprocessor_: _FoldPreprocessor | None = None
        self.model_: LogisticRegression | None = None
        self.best_c_: float | None = None
        self.constant_prob_: float | None = None

    def fit(
        self,
        x: Any,
        y: ArrayLike,
        *,
        dates: Sequence[Any] | NDArray[Any] | None = None,
        horizon: int = 7,
        embargo: int = 20,
    ) -> M2SparseL2LinearV42:
        x_mat = _extract_matrix(x, self.feature_names)
        yb = (np.asarray(y, dtype=np.float64).reshape(-1) > 0.5).astype(np.float64)
        if x_mat.shape[0] != yb.size:
            raise ValueError(f"X rows {x_mat.shape[0]} != y len {yb.size}")

        if yb.size < 4 or np.all(yb == yb[0]):
            self.constant_prob_ = float(np.clip(np.mean(yb), 1e-6, 1.0 - 1e-6)) if yb.size else 0.5
            self.model_ = None
            self.preprocessor_ = None
            self.best_c_ = None
            return self

        self.constant_prob_ = None
        self.best_c_ = _select_best_c_logistic(
            x_mat,
            yb,
            self.c_grid,
            n_splits=self.inner_splits,
            dates=dates,
            horizon=horizon,
            embargo=embargo,
        )
        self.preprocessor_ = _FoldPreprocessor()
        x_scaled = self.preprocessor_.fit_transform(x_mat)
        self.model_ = _fit_logistic_l2(x_scaled, yb, self.best_c_)
        return self

    def predict_proba(self, x: Any) -> FloatArray:
        x_mat = _extract_matrix(x, self.feature_names)
        if self.constant_prob_ is not None or self.model_ is None or self.preprocessor_ is None:
            fill = 0.5 if self.constant_prob_ is None else self.constant_prob_
            return np.full(x_mat.shape[0], fill, dtype=np.float64)
        x_scaled = self.preprocessor_.transform(x_mat)
        probs = np.asarray(self.model_.predict_proba(x_scaled)[:, 1], dtype=np.float64)
        return np.clip(probs, 0.0, 1.0)


def _fit_monotone_platt(raw_probs: FloatArray, y_bin: FloatArray) -> tuple[float, float]:
    """Fit Platt calibration ``sigmoid(a * logit(p) + b)`` with ``a >= 0`` (strictly monotone)."""
    if y_bin.size < 40 or float(np.sum(y_bin)) < 5.0 or float(np.sum(1.0 - y_bin)) < 5.0:
        return 1.0, 0.0
    logits = _logit(raw_probs)
    if float(np.std(logits)) <= 1e-9:
        return 1.0, 0.0

    def obj(params: FloatArray) -> tuple[float, FloatArray]:
        a, b = float(params[0]), float(params[1])
        eta = np.clip(a * logits + b, -30.0, 30.0)
        p_hat = expit(eta)
        reg = 1e-3 * ((a - 1.0) ** 2 + b * b)
        loss = float(np.mean(np.logaddexp(0.0, eta) - y_bin * eta)) + reg
        diff = (p_hat - y_bin) / float(y_bin.size)
        ga = float(np.sum(diff * logits)) + 2e-3 * (a - 1.0)
        gb = float(np.sum(diff)) + 2e-3 * b
        return loss, np.array([ga, gb], dtype=np.float64)

    res = minimize(
        obj,
        x0=np.array([1.0, 0.0], dtype=np.float64),
        jac=True,
        method="L-BFGS-B",
        bounds=[(0.0, 10.0), (-5.0, 5.0)],
    )
    if not res.success or not np.all(np.isfinite(res.x)):
        return 1.0, 0.0
    return float(max(0.0, res.x[0])), float(res.x[1])


class M3MonotonicShallowLGBM:
    """Constrained shallow monotonic LightGBM + fold-level monotone Platt calibration."""

    def __init__(
        self,
        *,
        feature_names: Sequence[str] = COMBINED_12_FEATURES,
        monotone_constraints: Sequence[int] = MONOTONE_CONSTRAINTS_12,
        n_estimators: int = 60,
        learning_rate: float = 0.05,
        reg_lambda: float = 5.0,
        random_state: int = 42,
        inner_splits: int = 3,
    ) -> None:
        self.feature_names: tuple[str, ...] = tuple(feature_names)
        self.monotone_constraints: tuple[int, ...] = tuple(int(c) for c in monotone_constraints)
        self.n_estimators = int(n_estimators)
        self.learning_rate = float(learning_rate)
        self.reg_lambda = float(reg_lambda)
        self.random_state = int(random_state)
        self.inner_splits = int(inner_splits)
        self.preprocessor_: _FoldPreprocessor | None = None
        self.model_: lgb.LGBMClassifier | None = None
        self.platt_a_: float = 1.0
        self.platt_b_: float = 0.0
        self.constant_prob_: float | None = None

    def _build_lgbm(self, n_train: int, n_cols: int) -> lgb.LGBMClassifier:
        mc = list(self.monotone_constraints)
        if len(mc) != n_cols:
            mc = [0] * n_cols
        min_child = max(5, min(40, n_train // 15))
        return lgb.LGBMClassifier(
            max_depth=2,
            num_leaves=4,
            min_child_samples=min_child,
            reg_lambda=self.reg_lambda,
            learning_rate=self.learning_rate,
            n_estimators=self.n_estimators,
            monotone_constraints=mc,
            random_state=self.random_state,
            n_jobs=1,
            verbose=-1,
        )

    def fit(
        self,
        x: Any,
        y: ArrayLike,
        *,
        dates: Sequence[Any] | NDArray[Any] | None = None,
        horizon: int = 7,
        embargo: int = 20,
    ) -> M3MonotonicShallowLGBM:
        x_mat = _extract_matrix(x, self.feature_names)
        yb = (np.asarray(y, dtype=np.float64).reshape(-1) > 0.5).astype(np.float64)
        n = int(yb.size)
        if x_mat.shape[0] != n:
            raise ValueError(f"X rows {x_mat.shape[0]} != y len {n}")

        if n < 10 or np.all(yb == yb[0]):
            self.constant_prob_ = float(np.clip(np.mean(yb), 1e-6, 1.0 - 1e-6)) if n else 0.5
            self.model_ = None
            self.preprocessor_ = None
            self.platt_a_ = 1.0
            self.platt_b_ = 0.0
            return self

        self.constant_prob_ = None
        # Compute strictly out-of-fold inner predictions for Platt temperature calibration.
        splits = (
            purged_date_splits(dates, k=self.inner_splits, horizon=horizon, embargo=embargo)
            if dates is not None
            else _temporal_block_splits(n, n_splits=self.inner_splits)
        )
        oof_probs = np.full(n, np.nan, dtype=np.float64)
        for tr_idx, va_idx in splits:
            y_tr = yb[tr_idx]
            if np.all(y_tr == y_tr[0]):
                continue
            prep_in = _FoldPreprocessor()
            x_tr_s = prep_in.fit_transform(x_mat[tr_idx])
            x_va_s = prep_in.transform(x_mat[va_idx])
            clf_in = self._build_lgbm(int(tr_idx.size), x_mat.shape[1])
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                clf_in.fit(x_tr_s, y_tr.astype(np.int64))
                oof_probs[va_idx] = np.asarray(clf_in.predict_proba(x_va_s), dtype=np.float64)[:, 1]

        valid_oof = np.isfinite(oof_probs)
        if int(np.sum(valid_oof)) >= 40:
            self.platt_a_, self.platt_b_ = _fit_monotone_platt(oof_probs[valid_oof], yb[valid_oof])
        else:
            self.platt_a_, self.platt_b_ = 1.0, 0.0

        self.preprocessor_ = _FoldPreprocessor()
        x_scaled = self.preprocessor_.fit_transform(x_mat)
        self.model_ = self._build_lgbm(n, x_mat.shape[1])
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            self.model_.fit(x_scaled, yb.astype(np.int64))
        return self

    def predict_proba(self, x: Any) -> FloatArray:
        x_mat = _extract_matrix(x, self.feature_names)
        if self.constant_prob_ is not None or self.model_ is None or self.preprocessor_ is None:
            fill = 0.5 if self.constant_prob_ is None else self.constant_prob_
            return np.full(x_mat.shape[0], fill, dtype=np.float64)
        x_scaled = self.preprocessor_.transform(x_mat)
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            raw = np.asarray(self.model_.predict_proba(x_scaled), dtype=np.float64)[:, 1]
        if self.platt_a_ == 1.0 and self.platt_b_ == 0.0:
            return np.clip(raw, 0.0, 1.0)
        cal = np.asarray(expit(self.platt_a_ * _logit(raw) + self.platt_b_), dtype=np.float64)
        return np.clip(cal, 0.0, 1.0)


def _fit_offset_l2_logistic(
    x_scaled: FloatArray,
    y_bin: FloatArray,
    offset: FloatArray,
    c_resid: float,
) -> FloatArray:
    """Fit ``w`` (``w_0 = 0``) minimizing sum BCE(y, sigmoid(offset + Xw)) + 0.5/C ||w||^2."""
    p = x_scaled.shape[1]
    if c_resid <= 0.0 or p == 0 or y_bin.size == 0:
        return np.zeros(p, dtype=np.float64)

    lam = 1.0 / float(c_resid)

    def obj(w: FloatArray) -> tuple[float, FloatArray]:
        eta = np.clip(offset + x_scaled @ w, -30.0, 30.0)
        p_hat = expit(eta)
        loss = float(np.sum(np.logaddexp(0.0, eta) - y_bin * eta)) + 0.5 * lam * float(np.dot(w, w))
        grad = x_scaled.T @ (p_hat - y_bin) + lam * w
        return loss, np.asarray(grad, dtype=np.float64)

    res = minimize(
        obj,
        x0=np.zeros(p, dtype=np.float64),
        jac=True,
        method="L-BFGS-B",
    )
    if not res.success or not np.all(np.isfinite(res.x)):
        return np.zeros(p, dtype=np.float64)
    return np.asarray(res.x, dtype=np.float64)


class M4NestedLogOddsStacker:
    """Frozen ``logit(p_m1)`` offset prior + heavily L2-shrunk OSINT residual correction.

    The inner temporal-blocked CV grid explicitly includes ``0.0`` (zero residual
    weights), so pure noise reverts identically to ``M1``.
    """

    def __init__(
        self,
        *,
        feature_names: Sequence[str] = OSINT_PHYSICAL_RESIDUAL_FEATURES,
        c_grid: Sequence[float] = _C_GRID_RESIDUAL,
        inner_splits: int = 3,
        improvement_margin: float = 1e-3,
    ) -> None:
        self.feature_names: tuple[str, ...] = tuple(feature_names)
        self.c_grid: tuple[float, ...] = tuple(float(c) for c in c_grid)
        self.inner_splits = int(inner_splits)
        self.improvement_margin = float(max(0.0, improvement_margin))
        self.preprocessor_: _FoldPreprocessor | None = None
        self.weights_: FloatArray | None = None
        self.best_c_resid_: float = 0.0

    def fit(
        self,
        x: Any,
        y: ArrayLike,
        p_m1_train: ArrayLike,
        *,
        dates: Sequence[Any] | NDArray[Any] | None = None,
        horizon: int = 7,
        embargo: int = 20,
    ) -> M4NestedLogOddsStacker:
        x_mat = _extract_matrix(x, self.feature_names)
        yb = (np.asarray(y, dtype=np.float64).reshape(-1) > 0.5).astype(np.float64)
        pm1 = np.asarray(p_m1_train, dtype=np.float64).reshape(-1)
        n_raw = int(yb.size)
        if not (x_mat.shape[0] == n_raw == pm1.size):
            raise ValueError(f"Length mismatch: X={x_mat.shape[0]}, y={n_raw}, p_m1={pm1.size}")

        # Filter strictly finite out-of-fold prior probabilities and clip before logit().
        fin_mask = np.isfinite(pm1) & np.isfinite(yb)
        x_mat = x_mat[fin_mask]
        yb = yb[fin_mask]
        pm1 = np.clip(pm1[fin_mask], 1e-6, 1.0 - 1e-6)
        dates_f: NDArray[Any] | None = None
        if dates is not None:
            d_all = np.asarray(dates, dtype=object).reshape(-1)
            if d_all.size != n_raw:
                raise ValueError(f"dates len {d_all.size} != y len {n_raw}")
            dates_f = d_all[fin_mask]

        n = int(yb.size)
        offsets = _logit(pm1)
        n_cols = x_mat.shape[1]
        if n < 6 or np.all(yb == yb[0]) or n_cols == 0:
            self.best_c_resid_ = 0.0
            self.weights_ = np.zeros(n_cols, dtype=np.float64)
            self.preprocessor_ = None
            return self

        splits = (
            purged_date_splits(dates_f, k=self.inner_splits, horizon=horizon, embargo=embargo)
            if dates_f is not None
            else _temporal_block_splits(n, n_splits=self.inner_splits)
        )
        if not splits:
            self.best_c_resid_ = 0.0
            self.weights_ = np.zeros(n_cols, dtype=np.float64)
            self.preprocessor_ = None
            return self

        usable = [(tr, va) for tr, va in splits if np.unique(yb[va]).size >= 2]
        eval_splits = usable if usable else splits

        # Always compute exact null (C_resid = 0.0) CV loss first.
        null_losses = [
            _bce_loss(yb[va_idx], np.asarray(expit(offsets[va_idx]), dtype=np.float64))
            for _, va_idx in eval_splits
        ]
        null_loss = float(np.mean(null_losses))

        best_c = 0.0
        best_loss = null_loss
        for c_val in self.c_grid:
            if c_val <= 0.0:
                continue
            losses: list[float] = []
            for tr_idx, va_idx in eval_splits:
                y_tr = yb[tr_idx]
                if np.all(y_tr == y_tr[0]):
                    p_va = np.asarray(expit(offsets[va_idx]), dtype=np.float64)
                else:
                    prep_in = _FoldPreprocessor()
                    x_tr_s = prep_in.fit_transform(x_mat[tr_idx])
                    x_va_s = prep_in.transform(x_mat[va_idx])
                    w_in = _fit_offset_l2_logistic(x_tr_s, y_tr, offsets[tr_idx], c_val)
                    p_va = np.asarray(expit(offsets[va_idx] + x_va_s @ w_in), dtype=np.float64)
                losses.append(_bce_loss(yb[va_idx], p_va))
            mean_loss = float(np.mean(losses))
            threshold = null_loss - self.improvement_margin if best_c == 0.0 else best_loss - 1e-9
            if mean_loss < threshold:
                best_loss = mean_loss
                best_c = float(c_val)

        self.best_c_resid_ = best_c
        if best_c <= 0.0:
            self.weights_ = np.zeros(n_cols, dtype=np.float64)
            self.preprocessor_ = None
            return self

        self.preprocessor_ = _FoldPreprocessor()
        x_scaled = self.preprocessor_.fit_transform(x_mat)
        self.weights_ = _fit_offset_l2_logistic(x_scaled, yb, offsets, best_c)
        return self

    def predict_proba(self, x: Any, p_m1: ArrayLike) -> FloatArray:
        x_mat = _extract_matrix(x, self.feature_names)
        pm1 = np.clip(np.asarray(p_m1, dtype=np.float64).reshape(-1), 0.0, 1.0)
        if x_mat.shape[0] != pm1.size:
            raise ValueError(f"Length mismatch: X={x_mat.shape[0]}, p_m1={pm1.size}")

        if (
            self.best_c_resid_ <= 0.0
            or self.weights_ is None
            or self.preprocessor_ is None
            or not np.any(self.weights_ != 0.0)
        ):
            return pm1.copy()

        x_scaled = self.preprocessor_.transform(x_mat)
        eta = _logit(pm1) + x_scaled @ self.weights_
        return np.clip(np.asarray(expit(eta), dtype=np.float64), 0.0, 1.0)


def _select_ridge_alpha(
    x_raw: FloatArray,
    y: FloatArray,
    inner_splits: int = 3,
    *,
    dates: Sequence[Any] | NDArray[Any] | None = None,
    horizon: int = 10,
    embargo: int = 20,
) -> float:
    splits = (
        purged_date_splits(dates, k=inner_splits, horizon=horizon, embargo=embargo)
        if dates is not None
        else _temporal_block_splits(int(y.size), n_splits=inner_splits)
    )
    if not splits:
        return 10.0
    best_alpha = _RIDGE_ALPHA_GRID[0]
    best_mse = float("inf")
    for alpha in _RIDGE_ALPHA_GRID:
        mses: list[float] = []
        for tr_idx, va_idx in splits:
            prep = _FoldPreprocessor()
            x_tr_s = prep.fit_transform(x_raw[tr_idx])
            x_va_s = prep.transform(x_raw[va_idx])
            reg = Ridge(alpha=float(alpha))
            reg.fit(x_tr_s, y[tr_idx])
            pred = np.asarray(reg.predict(x_va_s), dtype=np.float64)
            mses.append(float(np.mean((y[va_idx] - pred) ** 2)))
        mean_mse = float(np.mean(mses))
        if mean_mse < best_mse:
            best_mse = mean_mse
            best_alpha = float(alpha)
    return best_alpha


def _fit_predict_quantiles_ridge(
    x_tr_s: FloatArray,
    y_tr: FloatArray,
    x_cal_s: FloatArray,
    x_va_s: FloatArray,
    q_lo: float,
    q_hi: float,
) -> tuple[
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
]:
    alpha_r = _select_ridge_alpha(x_tr_s, y_tr, inner_splits=3)
    ridge = Ridge(alpha=alpha_r)
    ridge.fit(x_tr_s, y_tr)
    pred_cal = np.asarray(ridge.predict(x_cal_s), dtype=np.float64)
    pred_va = np.asarray(ridge.predict(x_va_s), dtype=np.float64)

    q_cal_list: list[FloatArray] = []
    q_va_list: list[FloatArray] = []
    resid = y_tr - np.asarray(ridge.predict(x_tr_s), dtype=np.float64)

    for q in (q_lo, 0.50, q_hi):
        if y_tr.size < 20:
            shift = float(np.quantile(resid, q))
            q_cal_list.append(pred_cal + shift)
            q_va_list.append(pred_va + shift)
            continue
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                qr = QuantileRegressor(quantile=float(q), alpha=0.05, solver="highs")
                qr.fit(x_tr_s, y_tr)
                q_cal_list.append(np.asarray(qr.predict(x_cal_s), dtype=np.float64))
                q_va_list.append(np.asarray(qr.predict(x_va_s), dtype=np.float64))
        except Exception:
            shift = float(np.quantile(resid, q))
            q_cal_list.append(pred_cal + shift)
            q_va_list.append(pred_va + shift)

    return (
        pred_cal,
        pred_va,
        q_cal_list[0],
        q_cal_list[1],
        q_cal_list[2],
        q_va_list[0],
        q_va_list[1],
        q_va_list[2],
    )


def _fit_predict_quantiles_lgbm(
    x_tr_s: FloatArray,
    y_tr: FloatArray,
    x_cal_s: FloatArray,
    x_va_s: FloatArray,
    q_lo: float,
    q_hi: float,
    mc: list[int],
    random_state: int,
) -> tuple[
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
    FloatArray,
]:
    min_child = max(5, min(40, int(y_tr.size) // 15))
    common_params: dict[str, Any] = {
        "max_depth": 2,
        "num_leaves": 4,
        "min_child_samples": min_child,
        "reg_lambda": 5.0,
        "learning_rate": 0.05,
        "n_estimators": 60,
        "random_state": int(random_state),
        "n_jobs": 1,
        "verbose": -1,
    }
    with warnings.catch_warnings():
        warnings.simplefilter("ignore")
        # LightGBM 4.7.0 supports monotone_constraints on L2 point loss but forbids
        # monotone_constraints on the quantile objective.
        reg = lgb.LGBMRegressor(monotone_constraints=mc, **common_params)
        reg.fit(x_tr_s, y_tr)
        pred_cal = np.asarray(reg.predict(x_cal_s), dtype=np.float64)
        pred_va = np.asarray(reg.predict(x_va_s), dtype=np.float64)

        q_cal_list: list[FloatArray] = []
        q_va_list: list[FloatArray] = []
        for q in (q_lo, 0.50, q_hi):
            qr = lgb.LGBMRegressor(objective="quantile", alpha=float(q), **common_params)
            qr.fit(x_tr_s, y_tr)
            q_cal_list.append(np.asarray(qr.predict(x_cal_s), dtype=np.float64))
            q_va_list.append(np.asarray(qr.predict(x_va_s), dtype=np.float64))

    return (
        pred_cal,
        pred_va,
        q_cal_list[0],
        q_cal_list[1],
        q_cal_list[2],
        q_va_list[0],
        q_va_list[1],
        q_va_list[2],
    )


def fit_predict_regression_cqr(
    x_train: Any,
    y_train: ArrayLike,
    x_val: Any,
    *,
    model_kind: Literal["ridge", "lgbm_mono"] = "ridge",
    monotone_constraints: Sequence[int] | None = None,
    cqr_alpha: float = 0.20,
    cal_fraction: float = 0.25,
    random_state: int = 42,
) -> dict[str, FloatArray | float]:
    """Fit regression + Conformalized Quantile Regression (CQR) on a strict chronological split.

    Splits ``(x_train, y_train)`` chronologically into 75% proper-train / 25% calibration
    (configurable via ``cal_fraction``). Fits ``_FoldPreprocessor`` strictly on proper-train,
    computes finite-sample conformal quantile ``q_hat`` on the held-out calibration slice,
    and returns ``y_pred``, ``q10``, ``q50``, ``q90``, ``cqr_low``, ``cqr_high``, and ``q_hat``.
    """
    if not (0.01 < cqr_alpha < 0.99):
        raise ValueError(f"cqr_alpha must be in (0.01, 0.99), got {cqr_alpha}")
    if not (0.10 <= cal_fraction <= 0.45):
        raise ValueError(f"cal_fraction must be in [0.10, 0.45], got {cal_fraction}")

    x_tr_all = np.asarray(x_train, dtype=np.float64)
    x_va_all = np.asarray(x_val, dtype=np.float64)
    if x_tr_all.ndim == 1:
        x_tr_all = x_tr_all.reshape(-1, 1)
    if x_va_all.ndim == 1:
        x_va_all = x_va_all.reshape(-1, 1)
    y_all = np.asarray(y_train, dtype=np.float64).reshape(-1)
    if x_tr_all.shape[0] != y_all.size:
        raise ValueError(f"x_train rows {x_tr_all.shape[0]} != y_train len {y_all.size}")

    fin_y = np.isfinite(y_all)
    x_tr_all = x_tr_all[fin_y]
    y_all = y_all[fin_y]
    n_total = int(y_all.size)
    n_val = int(x_va_all.shape[0])

    if n_total < 8:
        fill = float(np.mean(y_all)) if n_total > 0 else 0.0
        spread = float(np.std(y_all)) if n_total > 1 else 0.0
        z_arr = np.full(n_val, fill, dtype=np.float64)
        return {
            "y_pred": z_arr.copy(),
            "q10": z_arr - spread,
            "q50": z_arr.copy(),
            "q90": z_arr + spread,
            "cqr_low": z_arr - spread,
            "cqr_high": z_arr + spread,
            "q_hat": float(spread),
        }

    # Strict chronological split: first (1 - cal_fraction) proper-train, last cal_fraction cal.
    n_cal = max(2, round(float(n_total) * float(cal_fraction)))
    n_prop = n_total - n_cal
    if n_prop < 4:
        n_prop = max(4, n_total // 2)
        n_cal = n_total - n_prop

    prep = _FoldPreprocessor()
    x_prop_s = prep.fit_transform(x_tr_all[:n_prop])
    y_prop = y_all[:n_prop]
    x_cal_s = prep.transform(x_tr_all[n_prop:])
    y_cal = y_all[n_prop:]
    x_va_s = prep.transform(x_va_all)

    q_lo_level = float(cqr_alpha) / 2.0
    q_hi_level = 1.0 - q_lo_level

    if model_kind == "ridge":
        (
            _,
            pred_va,
            qlo_cal,
            q50_cal,
            qhi_cal,
            qlo_va,
            q50_va,
            qhi_va,
        ) = _fit_predict_quantiles_ridge(
            x_prop_s, y_prop, x_cal_s, x_va_s, q_lo_level, q_hi_level
        )
    elif model_kind == "lgbm_mono":
        n_cols = x_tr_all.shape[1]
        if monotone_constraints is None:
            mc = [0] * n_cols
        else:
            mc = [int(c) for c in monotone_constraints]
            if len(mc) != n_cols:
                raise ValueError(f"monotone_constraints length {len(mc)} != n_cols {n_cols}")
        _, pred_va, qlo_cal, q50_cal, qhi_cal, qlo_va, q50_va, qhi_va = _fit_predict_quantiles_lgbm(
            x_prop_s, y_prop, x_cal_s, x_va_s, q_lo_level, q_hi_level, mc, random_state
        )
    else:
        raise ValueError(f"Unsupported model_kind={model_kind!r}; expected 'ridge' or 'lgbm_mono'")

    # Enforce quantile non-crossing before CQR scoring.
    qlo_cal = np.minimum(qlo_cal, q50_cal)
    qhi_cal = np.maximum(qhi_cal, q50_cal)
    qlo_va = np.minimum(qlo_va, q50_va)
    qhi_va = np.maximum(qhi_va, q50_va)

    # Romano, Patterson & Candès (2019) split CQR conformity scores.
    scores = np.maximum(qlo_cal - y_cal, y_cal - qhi_cal)
    k = math.ceil((1.0 - float(cqr_alpha)) * float(n_cal + 1))
    k_clamped = max(1, min(n_cal, k))
    q_hat = float(np.sort(scores)[k_clamped - 1])

    cqr_low = qlo_va - q_hat
    cqr_high = qhi_va + q_hat

    return {
        "y_pred": pred_va,
        "q10": qlo_va,
        "q50": q50_va,
        "q90": qhi_va,
        "cqr_low": cqr_low,
        "cqr_high": cqr_high,
        "q_hat": q_hat,
    }


def apply_causal_vol_scaled_aci(
    y_cal: ArrayLike,
    qlo_cal: ArrayLike,
    qhi_cal: ArrayLike,
    y_val: ArrayLike,
    qlo_val: ArrayLike,
    qhi_val: ArrayLike,
    *,
    cqr_alpha: float = 0.20,
    aci_gamma: float = 0.05,
    vol_window: int = 20,
    min_vol_obs: int = 5,
    alpha_min: float = 0.01,
    alpha_max: float = 0.50,
    label_lag: int = 1,
) -> dict[str, FloatArray]:
    """Gibbs & Candès (2021) causal Volatility-Scaled Adaptive Conformal Inference (ACI).

    Normalizes CQR nonconformity scores ``e_t = max(qlo_t - y_t, y_t - qhi_t)`` by a
    strictly causal trailing scale ``sigma_t`` estimated ONLY from realized residuals
    already observed at or before ``t - label_lag``. Updates the miscoverage level via:

        alpha_{t+1} = clip(alpha_t + aci_gamma * (cqr_alpha - miss_t), alpha_min, alpha_max)

    where ``miss_t`` is evaluated only after ``y_t`` is revealed (``label_lag`` steps
    later — e.g. ``label_lag=5`` for 5-trading-day forward targets so zero future bar
    information ever leaks into ``alpha_t`` or ``sigma_t``).
    """
    if not (0.01 < cqr_alpha < 0.99):
        raise ValueError(f"cqr_alpha must be in (0.01, 0.99), got {cqr_alpha}")
    if aci_gamma < 0.0 or not math.isfinite(aci_gamma):
        raise ValueError(f"aci_gamma must be finite and >= 0, got {aci_gamma}")
    if label_lag < 1:
        raise ValueError(f"label_lag must be >= 1, got {label_lag}")

    yc = np.asarray(y_cal, dtype=np.float64).reshape(-1)
    qlc = np.asarray(qlo_cal, dtype=np.float64).reshape(-1)
    qhc = np.asarray(qhi_cal, dtype=np.float64).reshape(-1)
    yv = np.asarray(y_val, dtype=np.float64).reshape(-1)
    qlv = np.asarray(qlo_val, dtype=np.float64).reshape(-1)
    qhv = np.asarray(qhi_val, dtype=np.float64).reshape(-1)
    if not (yc.size == qlc.size == qhc.size):
        raise ValueError("Calibration array lengths must match")
    if not (yv.size == qlv.size == qhv.size):
        raise ValueError("Validation array lengths must match")

    n_val = int(yv.size)
    if n_val == 0:
        empty = np.empty(0, dtype=np.float64)
        return {
            "aci_low": empty,
            "aci_high": empty,
            "alpha_trace": empty,
            "q_trace": empty,
            "sigma_trace": empty,
            "miss_trace": empty,
        }

    # Base conformity errors on calibration slice (non-negative signed distance via CQR).
    mid_c = 0.5 * (qlc + qhc)
    abs_err_c = np.abs(yc - mid_c)
    fin_c = np.isfinite(abs_err_c)
    abs_err_c_fin = abs_err_c[fin_c]
    # Robust floor derived strictly from calibration errors (zero validation peek).
    base_scale = (
        float(max(1e-6, np.median(abs_err_c_fin) * 1.4826))
        if abs_err_c_fin.size > 0
        else 1.0
    )
    sigma_floor = max(1e-6, 0.10 * base_scale)

    # Seed rolling volatility history strictly from calibration |y - mid|.
    err_history: list[float] = [float(x) for x in abs_err_c_fin[-max(vol_window, 1) :]]

    # Build causal rolling sigma_cal and normalized calibration scores.
    norm_cal_scores: list[float] = []
    cal_hist: list[float] = []
    for i in range(yc.size):
        if not (math.isfinite(yc[i]) and math.isfinite(qlc[i]) and math.isfinite(qhc[i])):
            continue
        if len(cal_hist) >= min_vol_obs:
            sig_i = float(max(sigma_floor, np.std(cal_hist[-vol_window:], ddof=1)))
        else:
            sig_i = base_scale
        e_i = float(max(qlc[i] - yc[i], yc[i] - qhc[i]))
        norm_cal_scores.append(e_i / sig_i)
        cal_hist.append(float(abs(yc[i] - mid_c[i])))

    if not norm_cal_scores:
        norm_cal_scores = [0.0]

    avail_scores: list[float] = list(norm_cal_scores)
    aci_low = np.zeros(n_val, dtype=np.float64)
    aci_high = np.zeros(n_val, dtype=np.float64)
    alpha_trace = np.zeros(n_val, dtype=np.float64)
    q_trace = np.zeros(n_val, dtype=np.float64)
    sigma_trace = np.zeros(n_val, dtype=np.float64)
    miss_trace = np.zeros(n_val, dtype=np.float64)

    alpha_t = float(cqr_alpha)
    lag = int(label_lag)
    # Keep track of realized predictions waiting for revelation at t_emit + lag.
    revealed_upto = -1

    for t in range(n_val):
        # Reveal any past step r with r + lag <= t (strictly already realized before t!).
        while revealed_upto + 1 <= t - lag:
            revealed_upto += 1
            r = revealed_upto
            if math.isfinite(yv[r]) and math.isfinite(aci_low[r]) and math.isfinite(aci_high[r]):
                miss_r = 1.0 if (yv[r] < aci_low[r] or yv[r] > aci_high[r]) else 0.0
                miss_trace[r] = miss_r
                alpha_t = float(
                    np.clip(alpha_t + aci_gamma * (cqr_alpha - miss_r), alpha_min, alpha_max)
                )
                mid_r = 0.5 * (qlv[r] + qhv[r])
                err_history.append(float(abs(yv[r] - mid_r)))
                e_r = float(max(qlv[r] - yv[r], yv[r] - qhv[r]))
                avail_scores.append(e_r / max(sigma_floor, float(sigma_trace[r])))
            else:
                miss_trace[r] = float("nan")

        # Causal scale sigma_t computed strictly from err_history (obs <= t - lag).
        if len(err_history) >= min_vol_obs:
            # RMS magnitude of recent residuals captures jump volatility rapidly.
            tail = np.asarray(err_history[-vol_window:], dtype=np.float64)
            sigma_t = float(max(sigma_floor, math.sqrt(float(np.mean(tail * tail)))))
        else:
            sigma_t = base_scale

        # Conformal quantile at current adaptive alpha_t.
        m = len(avail_scores)
        s_win = avail_scores[-max(200, len(norm_cal_scores)) :]
        s_sorted = np.sort(np.asarray(s_win, dtype=np.float64))
        m_eff = int(s_sorted.size)
        k = math.ceil((1.0 - alpha_t) * float(m_eff + 1))
        if k > m_eff:
            # When adaptive alpha_t shrinks below 1/(m+1), inflate slightly past max score.
            q_t = float(s_sorted[-1]) * 1.10 if s_sorted[-1] > 0.0 else float(s_sorted[-1] + 0.25)
        elif k < 1:
            q_t = float(s_sorted[0])
        else:
            q_t = float(s_sorted[k - 1])
        # Keep non-negative minimal safety margin only when alpha_t < cqr_alpha? No — standard CQR
        # signed score allows slight tightening when interval is overly wide.
        alpha_trace[t] = alpha_t
        q_trace[t] = q_t
        sigma_trace[t] = sigma_t
        aci_low[t] = float(qlv[t]) - q_t * sigma_t
        aci_high[t] = float(qhv[t]) + q_t * sigma_t
        _ = m  # silence lint if unused

    # Fill miss_trace for the final unrevealed tail (strictly for post-hoc evaluation).
    for r in range(revealed_upto + 1, n_val):
        if math.isfinite(yv[r]) and math.isfinite(aci_low[r]) and math.isfinite(aci_high[r]):
            miss_trace[r] = 1.0 if (yv[r] < aci_low[r] or yv[r] > aci_high[r]) else 0.0
        else:
            miss_trace[r] = float("nan")

    return {
        "aci_low": aci_low,
        "aci_high": aci_high,
        "alpha_trace": alpha_trace,
        "q_trace": q_trace,
        "sigma_trace": sigma_trace,
        "miss_trace": miss_trace,
    }


def fit_predict_regression_aci(
    x_train: Any,
    y_train: ArrayLike,
    x_val: Any,
    y_val: ArrayLike,
    *,
    model_kind: Literal["ridge", "lgbm_mono"] = "ridge",
    monotone_constraints: Sequence[int] | None = None,
    cqr_alpha: float = 0.20,
    cal_fraction: float = 0.25,
    aci_gamma: float = 0.05,
    vol_window: int = 20,
    label_lag: int = 5,
    random_state: int = 42,
) -> dict[str, FloatArray | float]:
    """Fit regression + Split CQR + causal Vol-Scaled ACI (Gibbs & Candès 2021)."""
    x_tr_all = np.asarray(x_train, dtype=np.float64)
    x_va_all = np.asarray(x_val, dtype=np.float64)
    if x_tr_all.ndim == 1:
        x_tr_all = x_tr_all.reshape(-1, 1)
    if x_va_all.ndim == 1:
        x_va_all = x_va_all.reshape(-1, 1)
    y_all = np.asarray(y_train, dtype=np.float64).reshape(-1)
    y_va_arr = np.asarray(y_val, dtype=np.float64).reshape(-1)
    fin_y = np.isfinite(y_all)
    x_tr_all = x_tr_all[fin_y]
    y_all = y_all[fin_y]
    n_total = int(y_all.size)
    n_val = int(x_va_all.shape[0])

    if n_total < 8 or n_val == 0:
        base = fit_predict_regression_cqr(
            x_tr_all,
            y_all,
            x_va_all,
            model_kind=model_kind,
            monotone_constraints=monotone_constraints,
            cqr_alpha=cqr_alpha,
            cal_fraction=cal_fraction,
            random_state=random_state,
        )
        return {
            **base,
            "aci_low": base["cqr_low"],
            "aci_high": base["cqr_high"],
        }

    n_cal = max(2, round(float(n_total) * float(cal_fraction)))
    n_prop = n_total - n_cal
    if n_prop < 4:
        n_prop = max(4, n_total // 2)
        n_cal = n_total - n_prop

    prep = _FoldPreprocessor()
    x_prop_s = prep.fit_transform(x_tr_all[:n_prop])
    y_prop = y_all[:n_prop]
    x_cal_s = prep.transform(x_tr_all[n_prop:])
    y_cal = y_all[n_prop:]
    x_va_s = prep.transform(x_va_all)

    q_lo_level = float(cqr_alpha) / 2.0
    q_hi_level = 1.0 - q_lo_level
    if model_kind == "ridge":
        _, pred_va, qlo_cal, q50_cal, qhi_cal, qlo_va, q50_va, qhi_va = (
            _fit_predict_quantiles_ridge(x_prop_s, y_prop, x_cal_s, x_va_s, q_lo_level, q_hi_level)
        )
    elif model_kind == "lgbm_mono":
        n_cols = x_tr_all.shape[1]
        mc = (
            [0] * n_cols
            if monotone_constraints is None
            else [int(c) for c in monotone_constraints]
        )
        _, pred_va, qlo_cal, q50_cal, qhi_cal, qlo_va, q50_va, qhi_va = (
            _fit_predict_quantiles_lgbm(
                x_prop_s, y_prop, x_cal_s, x_va_s, q_lo_level, q_hi_level, mc, random_state
            )
        )
    else:
        raise ValueError(f"Unsupported model_kind={model_kind!r}")

    qlo_cal = np.minimum(qlo_cal, q50_cal)
    qhi_cal = np.maximum(qhi_cal, q50_cal)
    qlo_va = np.minimum(qlo_va, q50_va)
    qhi_va = np.maximum(qhi_va, q50_va)

    scores = np.maximum(qlo_cal - y_cal, y_cal - qhi_cal)
    k = math.ceil((1.0 - float(cqr_alpha)) * float(n_cal + 1))
    q_hat = float(np.sort(scores)[max(1, min(n_cal, k)) - 1])

    aci = apply_causal_vol_scaled_aci(
        y_cal,
        qlo_cal,
        qhi_cal,
        y_va_arr,
        qlo_va,
        qhi_va,
        cqr_alpha=cqr_alpha,
        aci_gamma=aci_gamma,
        vol_window=vol_window,
        label_lag=label_lag,
    )
    return {
        "y_pred": pred_va,
        "q10": qlo_va,
        "q50": q50_va,
        "q90": qhi_va,
        "cqr_low": qlo_va - q_hat,
        "cqr_high": qhi_va + q_hat,
        "q_hat": q_hat,
        "aci_low": aci["aci_low"],
        "aci_high": aci["aci_high"],
        "aci_alpha_trace": aci["alpha_trace"],
        "aci_sigma_trace": aci["sigma_trace"],
        "aci_q_trace": aci["q_trace"],
    }


__all__ = [
    "COMBINED_12_FEATURES",
    "MACRO_CROSS_ASSET_FEATURES",
    "MONOTONE_CONSTRAINTS_12",
    "OSINT_PHYSICAL_RESIDUAL_FEATURES",
    "M0ClimatologyPrior",
    "M1ArmAMacroPrice",
    "M2SparseL2LinearV42",
    "M3MonotonicShallowLGBM",
    "M4NestedLogOddsStacker",
    "apply_causal_vol_scaled_aci",
    "fit_predict_regression_aci",
    "fit_predict_regression_cqr",
    "oof_probs",
    "purged_date_splits",
]
