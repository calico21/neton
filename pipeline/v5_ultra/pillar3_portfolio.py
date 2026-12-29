"""Pillar 3: Causal Multi-Asset Risk-Parity & Supply-Chain Alpha Portfolio (Neton v5 ULTRA).

Strictly bitemporal, zero-lookahead, zero-return-fitting escalation ladder across the
20 liquid ETFs in ``data/v5_ultra/market_micro_2019_2026.parquet``:

- ``T1``: Causal Ledoit-Wolf-shrunk Equal Risk Contribution (ERC) risk parity +
  volatility-managed cross-asset time-series momentum (20d/60d/120d) + HAR-RV
  crash-volatility de-risking (applied *after* vol-targeting so crash cuts are
  never undone by leverage scaling).
- ``T2``: ``T1`` + orthogonal variance-risk-premium / Diebold-Yilmaz spillover /
  ALFRED HY-OAS regime scaling + strictly Monday-lagged CFTC COT tilt
  (hedging-pressure contrarian ``-cot_pctl_52w`` in commodities, institutional
  flow ``+cot_flow_4w`` in equities).
- ``T3``: ``T2`` + strictly Wednesday-lagged IMF PortWatch chokepoint disruption
  stress (``first_tradable_date <= date``) mapped through the frozen, zero-fit
  ``leontief_v5_frozen.json`` ``etf_delta_x`` vectors
  (``hormuz``, ``red_sea``, ``panama``, ``black_sea``, ``taiwan``).
- ``T3_dd``: ``T3`` + causal smooth drawdown throttle (``0.50x`` when DD > 6%,
  ``0.25x`` when DD > 9%, recovering cleanly as DD falls below thresholds).
- ``T3_lf``: ``T3`` long-flat unshorted variant (``ls_frac = 0.0``).

Hard isolation invariants:
- Never reads, fits, or scores any row with ``date >= '2026-01-01'`` when
  ``split`` is ``DEV_TRAIN_CV``, ``LOCKED_VAL_2025``, or ``GAUNTLET``.
- Forward returns crossing out of a split's end date are masked to ``NaN``.
- Zero synthetic data, zero frozen v4.4 mutations, zero trading execution.
"""

from __future__ import annotations

import json
import math
import subprocess
from collections import defaultdict
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.parquet as pq
from numpy.typing import NDArray
from scipy.optimize import minimize
from scipy.stats import kurtosis as scipy_kurtosis
from scipy.stats import skew as scipy_skew

from pipeline.quant.significance import effective_sample_size, spearman_ic_with_nw_tstat
from pipeline.v5_ultra.contracts import (
    DEV_END_DATE,
    DEV_START_DATE,
    HOLDOUT_END_DATE,
    HOLDOUT_START_DATE,
    V5_DATA_DIR,
    VAL_END_DATE,
    VAL_START_DATE,
    SplitName,
    V5TrialRecord,
    append_v5_trial,
    compute_hypothesis_hash,
    load_v5_registry,
    next_v5_trial_number,
)
from pipeline.v5_ultra.cv_utils import v5_cumulative_dsr

FloatArray = NDArray[np.float64]
BoolArray = NDArray[np.bool_]

DEFAULT_PG_DSN = "postgresql://neton:neton_local_dev@127.0.0.1:5434/neton_geo"
PILLAR_ID = "P3_MULTIFACTOR_ALPHA"

# Economic taxonomy (fixed priors, zero return fitting).
COMMODITY_SYMBOLS: frozenset[str] = frozenset(
    {"BNO", "USO", "UGA", "UNG", "XLE", "XOP", "OIH", "GLD", "SLV"}
)
EQUITY_SYMBOLS: frozenset[str] = frozenset({"SPY", "QQQ", "SMH", "SOXX", "ITA", "JETS"})

# Strategic PortWatch chokepoint -> frozen Leontief v5 scenario mapping.
CHOKEPOINT_TO_SCENARIO: dict[str, str] = {
    "chokepoint6": "hormuz_shock",
    "chokepoint4": "red_sea_shock",
    "chokepoint1": "red_sea_shock",
    "chokepoint2": "panama_shock",
    "chokepoint3": "black_sea_shock",
    "chokepoint28": "black_sea_shock",
    "chokepoint11": "taiwan_shock",
}
SCENARIO_ORDER: tuple[str, ...] = (
    "hormuz_shock",
    "red_sea_shock",
    "panama_shock",
    "black_sea_shock",
    "taiwan_shock",
)

SUPPORTED_TIERS: tuple[str, ...] = ("T1", "T2", "T3", "T3_dd", "T3_lf")


@dataclass(frozen=True, slots=True)
class TierConfig:
    """Frozen, parsimonious configuration for a Pillar 3 tier."""

    tier: str
    mom_weight: float
    cot_weight: float
    pw_weight: float
    use_regime_scaler: bool
    ls_frac: float
    dd_throttle: bool
    scale_deadband: float
    rebal_every: int
    min_trade: float
    max_leverage: float
    mom_hl: float
    cot_hl: float
    pw_hl: float
    cov_window: int
    pw_recent_days: int
    pw_base_days: int
    pw_z_threshold: float
    perturbation_shift_days: int
    description: str

    def to_hash_payload(self) -> dict[str, Any]:
        return {
            "pillar": PILLAR_ID,
            "tier": self.tier,
            "mom_weight": self.mom_weight,
            "cot_weight": self.cot_weight,
            "pw_weight": self.pw_weight,
            "use_regime_scaler": self.use_regime_scaler,
            "ls_frac": self.ls_frac,
            "dd_throttle": self.dd_throttle,
            "scale_deadband": self.scale_deadband,
            "rebal_every": self.rebal_every,
            "min_trade": self.min_trade,
            "max_leverage": self.max_leverage,
            "mom_hl": self.mom_hl,
            "cot_hl": self.cot_hl,
            "pw_hl": self.pw_hl,
            "cov_window": self.cov_window,
            "pw_recent_days": self.pw_recent_days,
            "pw_base_days": self.pw_base_days,
            "pw_z_threshold": self.pw_z_threshold,
            "mom_horizons": [20, 60, 120],
            "mom_horizon_weights": [0.20, 0.30, 0.50],
            "erc_shrinkage": 0.30,
            "chokepoint_map": CHOKEPOINT_TO_SCENARIO,
        }


TIER_CONFIGS: dict[str, TierConfig] = {
    "T1": TierConfig(
        tier="T1",
        mom_weight=1.0,
        cot_weight=0.0,
        pw_weight=0.0,
        use_regime_scaler=False,
        ls_frac=0.30,
        dd_throttle=False,
        scale_deadband=0.20,
        rebal_every=5,
        min_trade=0.008,
        max_leverage=1.50,
        mom_hl=12.0,
        cot_hl=15.0,
        pw_hl=7.0,
        cov_window=120,
        pw_recent_days=14,
        pw_base_days=365,
        pw_z_threshold=1.0,
        perturbation_shift_days=126,
        description=(
            "Causal Ledoit-Wolf-shrunk ERC risk parity + vol-managed TSMOM "
            "(20/60/120d) + post-vol HAR-RV crash-vol guard"
        ),
    ),
    "T2": TierConfig(
        tier="T2",
        mom_weight=1.0,
        cot_weight=0.8,
        pw_weight=0.0,
        use_regime_scaler=True,
        ls_frac=0.30,
        dd_throttle=False,
        scale_deadband=0.20,
        rebal_every=5,
        min_trade=0.008,
        max_leverage=1.50,
        mom_hl=12.0,
        cot_hl=15.0,
        pw_hl=7.0,
        cov_window=120,
        pw_recent_days=14,
        pw_base_days=365,
        pw_z_threshold=1.0,
        perturbation_shift_days=126,
        description=(
            "T1 + VRP/DY/HY-OAS regime scaling + Monday-lagged CFTC COT "
            "(contrarian commodities, flow equities)"
        ),
    ),
    "T3": TierConfig(
        tier="T3",
        mom_weight=1.0,
        cot_weight=0.8,
        pw_weight=2.0,
        use_regime_scaler=True,
        ls_frac=0.30,
        dd_throttle=False,
        scale_deadband=0.20,
        rebal_every=5,
        min_trade=0.008,
        max_leverage=1.50,
        mom_hl=12.0,
        cot_hl=15.0,
        pw_hl=7.0,
        cov_window=120,
        pw_recent_days=14,
        pw_base_days=365,
        pw_z_threshold=1.0,
        perturbation_shift_days=126,
        description=(
            "T2 + Wednesday-lagged PortWatch chokepoint stress mapped via frozen "
            "Leontief v5 etf_delta_x (5 strategic corridors)"
        ),
    ),
    "T3_dd": TierConfig(
        tier="T3_dd",
        mom_weight=1.0,
        cot_weight=0.8,
        pw_weight=2.0,
        use_regime_scaler=True,
        ls_frac=0.30,
        dd_throttle=True,
        scale_deadband=0.20,
        rebal_every=5,
        min_trade=0.008,
        max_leverage=1.50,
        mom_hl=12.0,
        cot_hl=15.0,
        pw_hl=7.0,
        cov_window=120,
        pw_recent_days=14,
        pw_base_days=365,
        pw_z_threshold=1.0,
        perturbation_shift_days=126,
        description="T3 + smooth causal drawdown throttle (0.5x > 6% DD, 0.25x > 9% DD)",
    ),
    "T3_lf": TierConfig(
        tier="T3_lf",
        mom_weight=1.0,
        cot_weight=0.8,
        pw_weight=2.0,
        use_regime_scaler=True,
        ls_frac=0.0,
        dd_throttle=False,
        scale_deadband=0.20,
        rebal_every=5,
        min_trade=0.008,
        max_leverage=1.50,
        mom_hl=12.0,
        cot_hl=15.0,
        pw_hl=7.0,
        cov_window=120,
        pw_recent_days=14,
        pw_base_days=365,
        pw_z_threshold=1.0,
        perturbation_shift_days=126,
        description="T3 pure long-flat unshorted variant (ls_frac=0.0)",
    ),
}


def _git_short_commit() -> str:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--short=10", "HEAD"],
            text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        return out or "unknown"
    except Exception:
        return "unknown"


def _split_bounds(split: SplitName) -> tuple[date, date, date]:
    """Return ``(score_start, score_end, max_allowed_load_date)`` for a split."""
    if split == "DEV_TRAIN_CV":
        return DEV_START_DATE, DEV_END_DATE, DEV_END_DATE
    if split == "LOCKED_VAL_2025":
        return VAL_START_DATE, VAL_END_DATE, VAL_END_DATE
    if split == "GAUNTLET":
        return DEV_START_DATE, VAL_END_DATE, VAL_END_DATE
    if split == "SEALED_HOLDOUT_2026":
        return HOLDOUT_START_DATE, HOLDOUT_END_DATE, HOLDOUT_END_DATE
    raise ValueError(f"Unsupported split: {split!r}")


def _ema_2d(x_mat: FloatArray, halflife: float) -> FloatArray:
    """Strictly causal 2D exponential moving average along axis 0."""
    hl = max(1.0, float(halflife))
    alpha = 1.0 - math.exp(-math.log(2.0) / hl)
    out = np.zeros_like(x_mat, dtype=np.float64)
    cur = np.zeros(x_mat.shape[1], dtype=np.float64)
    for t in range(x_mat.shape[0]):
        row = x_mat[t]
        x = np.where(np.isfinite(row), row, cur)
        cur = (1.0 - alpha) * cur + alpha * x
        out[t] = cur
    return out


def _solve_erc(cov: FloatArray) -> FloatArray:
    """Solve long-only Equal Risk Contribution weights for a PSD covariance matrix."""
    m = int(cov.shape[0])
    if m == 0:
        return np.empty(0, dtype=np.float64)
    if m == 1:
        return np.array([1.0], dtype=np.float64)
    diag = np.maximum(np.diag(cov), 1e-8)
    w0 = 1.0 / np.sqrt(diag)
    w0_sum = float(np.sum(w0))
    w0 = w0 / w0_sum if w0_sum > 0.0 else np.full(m, 1.0 / float(m), dtype=np.float64)
    target = 1.0 / float(m)

    def _obj(w: FloatArray) -> float:
        cw = cov @ w
        pvar = float(np.dot(w, cw))
        if pvar <= 1e-12:
            return 0.0
        rc = (w * cw) / pvar
        return float(np.sum((rc - target) ** 2))

    res = minimize(
        _obj,
        w0,
        method="SLSQP",
        bounds=[(0.0, 1.0)] * m,
        constraints={"type": "eq", "fun": lambda w: float(np.sum(w) - 1.0)},
        options={"maxiter": 60, "ftol": 1e-8},
    )
    if res.success and np.all(np.isfinite(res.x)) and float(np.sum(res.x)) > 1e-12:
        w_sol: FloatArray = np.asarray(res.x, dtype=np.float64)
        w_sol = np.maximum(w_sol, 0.0)
        return w_sol / float(np.sum(w_sol))
    return w0


def _median_cross_section(mat: FloatArray) -> FloatArray:
    """Row-wise finite median (returns NaN when an entire row is NaN)."""
    t_len = int(mat.shape[0])
    out = np.full(t_len, np.nan, dtype=np.float64)
    for t in range(t_len):
        row = mat[t]
        fin = row[np.isfinite(row)]
        if fin.size > 0:
            out[t] = float(np.median(fin))
    return out


def _load_market_panel(
    market_path: Path,
    max_load_date_iso: str,
    *,
    forbid_2026: bool,
) -> tuple[list[str], list[str], BoolArray, dict[str, FloatArray]]:
    """Load market panel filtered strictly to ``date <= max_load_date_iso``."""
    raw_table = pq.read_table(
        market_path,
        columns=[
            "date",
            "symbol",
            "is_investable",
            "ret_1d",
            "ret_20d",
            "ret_60d",
            "ret_120d",
            "rv_5d",
            "rv_22d",
            "vix_vrp",
            "dy_spillover_index",
            "cot_pctl_52w",
            "cot_flow_4w",
            "alfred_hy_oas_chg20",
            "fwd_ret_1d",
            "fwd_ret_20d",
        ],
    )
    # Filter at Arrow layer before converting to Python lists.
    date_col = raw_table.column("date")
    keep_mask = pc.less_equal(date_col, pa.scalar(max_load_date_iso))
    table = raw_table.filter(keep_mask)

    d_list = [str(x)[:10] for x in table.column("date").to_pylist()]
    if forbid_2026 and any(d >= "2026-01-01" for d in d_list):
        raise AssertionError("HARD VIOLATION: 2026 rows leaked into DEV/VAL market load!")

    s_list = [str(x) for x in table.column("symbol").to_pylist()]
    inv_list = [bool(x) for x in table.column("is_investable").to_pylist()]

    dates = sorted(set(d_list))
    symbols = sorted(set(s_list))
    d_idx = {d: i for i, d in enumerate(dates)}
    s_idx = {s: j for j, s in enumerate(symbols)}
    n_t = len(dates)
    n_s = len(symbols)

    inv_mask = np.zeros((n_t, n_s), dtype=bool)
    for d, s, iv in zip(d_list, s_list, inv_list, strict=True):
        inv_mask[d_idx[d], s_idx[s]] = iv

    cols_to_build = (
        "ret_1d",
        "ret_20d",
        "ret_60d",
        "ret_120d",
        "rv_5d",
        "rv_22d",
        "vix_vrp",
        "dy_spillover_index",
        "cot_pctl_52w",
        "cot_flow_4w",
        "alfred_hy_oas_chg20",
        "fwd_ret_1d",
        "fwd_ret_20d",
    )
    matrices: dict[str, FloatArray] = {}
    for col in cols_to_build:
        mat = np.full((n_t, n_s), np.nan, dtype=np.float64)
        vals = table.column(col).to_pylist()
        for d, s, v in zip(d_list, s_list, vals, strict=True):
            if v is not None:
                fv = float(v)
                if math.isfinite(fv):
                    mat[d_idx[d], s_idx[s]] = fv
        matrices[col] = mat

    return dates, symbols, inv_mask, matrices


def _build_portwatch_leontief_signal(
    portwatch_path: Path,
    leontief_path: Path,
    dates: list[str],
    symbols: list[str],
    max_load_date_iso: str,
    *,
    forbid_2026: bool,
    recent_days: int,
    base_days: int,
    z_threshold: float,
    perturb_pw: bool,
    perturb_shift_days: int,
) -> tuple[FloatArray, FloatArray]:
    """Build strictly Wednesday-lagged PortWatch chokepoint stress mapped via Leontief v5.

    Uses ONLY observations with ``first_tradable_date <= date`` (and ``<= max_load_date_iso``)
    and multiplies by frozen ``etf_delta_x`` vectors (zero return fitting).
    """
    n_t = len(dates)
    n_s = len(symbols)
    n_scen = len(SCENARIO_ORDER)

    pw_raw = pq.read_table(
        portwatch_path,
        columns=["obs_date", "first_tradable_date", "portid", "n_total"],
    )
    ftd_strs = [str(x)[:10] for x in pw_raw.column("first_tradable_date").to_pylist()]
    pids = [str(x) for x in pw_raw.column("portid").to_pylist()]
    n_totals = pw_raw.column("n_total").to_pylist()

    cp_events: dict[str, list[tuple[str, float]]] = defaultdict(list)
    for ftd_s, pid, nt in zip(ftd_strs, pids, n_totals, strict=True):
        if pid not in CHOKEPOINT_TO_SCENARIO:
            continue
        if ftd_s > max_load_date_iso:
            continue
        if forbid_2026 and ftd_s >= "2026-01-01":
            raise AssertionError("HARD VIOLATION: 2026 PortWatch row leaked into DEV/VAL!")
        if nt is None:
            continue
        val = float(nt)
        if math.isfinite(val):
            cp_events[pid].append((ftd_s, val))

    for pid in cp_events:
        cp_events[pid].sort(key=lambda item: item[0])

    scen_stress = np.zeros((n_t, n_scen), dtype=np.float64)
    rec_w = max(5, int(recent_days))
    base_w = max(45, int(base_days))

    for pid, evs in cp_events.items():
        sc_idx = SCENARIO_ORDER.index(CHOKEPOINT_TO_SCENARIO[pid])
        ptr = 0
        seen: list[float] = []
        n_evs = len(evs)
        for t, d_iso in enumerate(dates):
            while ptr < n_evs and evs[ptr][0] <= d_iso:
                seen.append(evs[ptr][1])
                ptr += 1
            if len(seen) >= min(60, base_w):
                recent = np.asarray(seen[-rec_w:], dtype=np.float64)
                base = np.asarray(seen[-base_w:], dtype=np.float64)
                med = float(np.median(base))
                mad = float(np.median(np.abs(base - med)) * 1.4826)
                sd = max(mad, 0.05 * max(med, 1.0))
                z_val = (float(np.mean(recent)) - med) / sd
                stress = float(np.clip(-z_val - z_threshold, 0.0, 3.0))
                if stress > scen_stress[t, sc_idx]:
                    scen_stress[t, sc_idx] = stress

    if perturb_pw and n_t > 2:
        shift = min(max(1, int(perturb_shift_days)), n_t - 1)
        scen_stress = np.roll(scen_stress, shift, axis=0)

    with leontief_path.open("r", encoding="utf-8") as fh:
        leo = json.load(fh)
    scenarios_obj = leo.get("scenarios", {})
    leo_mat = np.zeros((n_scen, n_s), dtype=np.float64)
    for i, sc_name in enumerate(SCENARIO_ORDER):
        etf_dx = scenarios_obj.get(sc_name, {}).get("etf_delta_x", {})
        for j, sym in enumerate(symbols):
            leo_mat[i, j] = float(etf_dx.get(sym, 0.0))

    pw_etf_signal: FloatArray = scen_stress @ leo_mat
    return pw_etf_signal, scen_stress


def _build_erc_base_weights(
    r_clean: FloatArray,
    rv_safe: FloatArray,
    inv_mask: BoolArray,
    *,
    cov_window: int,
    rebal_every: int,
) -> FloatArray:
    """Strictly causal Ledoit-Wolf-shrunk ERC risk-parity base weights."""
    n_t, n_s = inv_mask.shape
    base_erc = np.zeros((n_t, n_s), dtype=np.float64)
    last_erc = np.zeros(n_s, dtype=np.float64)
    win_len = max(20, int(cov_window))
    rb = max(1, int(rebal_every))

    for t in range(n_t):
        idx = np.flatnonzero(inv_mask[t])
        if idx.size == 0:
            continue
        if t % rb == 0 or float(np.sum(last_erc[idx])) < 0.50:
            win = r_clean[max(0, t - win_len) : t + 1, :][:, idx]
            if win.shape[0] >= 30:
                cov_raw = np.cov(win, rowvar=False)
                cov = (
                    np.array([[float(cov_raw)]], dtype=np.float64)
                    if cov_raw.ndim == 0
                    else cov_raw
                )
                diag_cov = np.diag(np.maximum(np.diag(cov), 1e-6))
                cov_shrunk = 0.70 * cov + 0.30 * diag_cov
                w_sub = _solve_erc(cov_shrunk)
            else:
                iv = 1.0 / np.maximum(rv_safe[t, idx], 0.06)
                w_sub = iv / float(np.sum(iv))
            w_full = np.zeros(n_s, dtype=np.float64)
            w_full[idx] = w_sub
            last_erc = w_full
        base_erc[t] = np.where(inv_mask[t], last_erc, 0.0)
    return base_erc


def _run_portfolio_simulation(
    w_exec: FloatArray,
    fwd_ret: FloatArray,
    inv_mask: BoolArray,
    dates: list[str],
    score_mask: BoolArray,
    *,
    cost_bps: float,
    dd_throttle: bool,
) -> tuple[list[str], FloatArray, FloatArray]:
    """Simulate daily net returns & turnover over the scored split slice.

    Drawdown throttle equity/peak initializes strictly at the start of ``score_mask``
    so each split starts cleanly at equity ``1.0``.
    """
    n_t, n_s = w_exec.shape
    fee_rate = (float(cost_bps) / 2.0) / 10000.0
    prev_w = np.zeros(n_s, dtype=np.float64)
    eq = 1.0
    peak = 1.0

    scored_dates: list[str] = []
    scored_net: list[float] = []
    scored_to: list[float] = []

    for t in range(n_t):
        if not score_mask[t]:
            # Track pre-split zero position cleanly; do not leak pre-split equity peak.
            prev_w = np.zeros(n_s, dtype=np.float64)
            continue
        if not np.any(inv_mask[t]) or not np.any(np.isfinite(fwd_ret[t])):
            continue

        mult = 1.0
        if dd_throttle:
            dd = 1.0 - eq / max(peak, 1e-12)
            if dd > 0.09:
                mult = 0.25
            elif dd > 0.06:
                mult = 0.50

        wt = w_exec[t] * mult
        tur = float(np.sum(np.abs(wt - prev_w)))
        fr = np.where(np.isfinite(fwd_ret[t]), fwd_ret[t], 0.0)
        net_r = float(np.dot(wt, fr)) - tur * fee_rate
        prev_w = wt

        eq *= 1.0 + net_r
        if eq > peak:
            peak = eq

        scored_dates.append(dates[t])
        scored_net.append(net_r)
        scored_to.append(tur)

    return (
        scored_dates,
        np.asarray(scored_net, dtype=np.float64),
        np.asarray(scored_to, dtype=np.float64),
    )


def _compute_return_metrics(
    scored_dates: list[str],
    net_ret: FloatArray,
    turnovers: FloatArray,
    *,
    drop_top_months: int = 0,
) -> dict[str, Any]:
    """Compute annualized Sharpe, Sortino, Calmar, MaxDD, turnover & yearly Sharpes."""
    nr = net_ret
    dt = scored_dates
    to = turnovers
    if drop_top_months > 0 and nr.size > 0:
        mret: dict[str, float] = defaultdict(float)
        for d_iso, r in zip(dt, nr, strict=True):
            mret[d_iso[:7]] += float(r)
        top_m = {
            k
            for k, _ in sorted(mret.items(), key=lambda item: item[1], reverse=True)[
                : int(drop_top_months)
            ]
        }
        keep = np.asarray([d_iso[:7] not in top_m for d_iso in dt], dtype=bool)
        nr = nr[keep]
        dt = [d_iso for d_iso, k in zip(dt, keep, strict=True) if k]
        to = to[keep]

    n_obs = int(nr.size)
    if n_obs < 2:
        return {
            "sharpe": 0.0,
            "sr_daily": 0.0,
            "sortino": 0.0,
            "calmar": 0.0,
            "max_dd": 0.0,
            "cagr": 0.0,
            "ann_return": 0.0,
            "ann_vol": 0.0,
            "ann_turnover": 0.0,
            "skew": 0.0,
            "kurtosis": 3.0,
            "n_obs": n_obs,
            "n_eff": float(n_obs),
            "yearly_sharpe": {},
        }

    mu = float(np.mean(nr))
    sd = float(np.std(nr, ddof=1))
    sr_daily = mu / sd if sd > 1e-12 else 0.0
    sharpe = sr_daily * math.sqrt(252.0)

    downside_rms = float(np.sqrt(np.mean(np.minimum(nr, 0.0) ** 2)))
    sortino = (mu / downside_rms) * math.sqrt(252.0) if downside_rms > 1e-12 else 0.0

    eq_curve = np.cumprod(1.0 + nr)
    peaks = np.maximum.accumulate(np.insert(eq_curve, 0, 1.0))[1:]
    dd_curve = 1.0 - eq_curve / np.maximum(peaks, 1e-12)
    max_dd = float(np.max(dd_curve)) if dd_curve.size > 0 else 0.0
    final_eq = float(max(eq_curve[-1], 1e-12))
    cagr = final_eq ** (252.0 / float(n_obs)) - 1.0
    calmar = cagr / max_dd if max_dd > 1e-9 else 0.0

    sk = float(scipy_skew(nr, bias=False)) if sd > 1e-12 and n_obs >= 3 else 0.0
    ku = (
        float(scipy_kurtosis(nr, fisher=False, bias=False))
        if sd > 1e-12 and n_obs >= 4
        else 3.0
    )
    if not math.isfinite(sk):
        sk = 0.0
    if not math.isfinite(ku):
        ku = 3.0

    n_eff = effective_sample_size(nr, max_lag=20)
    yearly_sr: dict[str, float] = {}
    if drop_top_months == 0:
        by_yr: dict[str, list[float]] = defaultdict(list)
        for d_iso, r in zip(dt, nr, strict=True):
            by_yr[d_iso[:4]].append(float(r))
        for yr in sorted(by_yr):
            arr = np.asarray(by_yr[yr], dtype=np.float64)
            if arr.size >= 20:
                y_sd = float(np.std(arr, ddof=1))
                if y_sd > 1e-12:
                    yearly_sr[yr] = round(float(np.mean(arr) / y_sd * math.sqrt(252.0)), 4)

    return {
        "sharpe": float(sharpe),
        "sr_daily": float(sr_daily),
        "sortino": float(sortino),
        "calmar": float(calmar),
        "max_dd": float(max_dd),
        "cagr": float(cagr),
        "ann_return": float(mu * 252.0),
        "ann_vol": float(sd * math.sqrt(252.0)),
        "ann_turnover": float(np.mean(to) * 252.0) if to.size > 0 else 0.0,
        "skew": float(sk),
        "kurtosis": float(ku),
        "n_obs": n_obs,
        "n_eff": float(n_eff),
        "yearly_sharpe": yearly_sr,
    }


def evaluate_pillar3(
    split: SplitName,
    tier: str,
    *,
    data_dir: Path = Path("data/v5_ultra"),
    cost_bps: float = 25.0,
    delay_days: int = 0,
    drop_top_months: int = 0,
    lookback_scale: float = 1.0,
    vol_target: float = 0.10,
    perturb_cot: bool = False,
    perturb_pw: bool = False,
) -> dict[str, Any]:
    """Deterministically evaluate a frozen Pillar 3 tier on the requested split.

    Guarantees zero access to ``date >= '2026-01-01'`` rows whenever
    ``split`` is ``DEV_TRAIN_CV``, ``LOCKED_VAL_2025``, or ``GAUNTLET``.
    """
    if tier not in TIER_CONFIGS:
        raise ValueError(f"Unknown Pillar 3 tier {tier!r}. Supported: {SUPPORTED_TIERS}")
    if lookback_scale <= 0.0:
        raise ValueError(f"lookback_scale must be > 0, got {lookback_scale}")
    if delay_days < 0:
        raise ValueError(f"delay_days must be >= 0, got {delay_days}")
    if drop_top_months < 0:
        raise ValueError(f"drop_top_months must be >= 0, got {drop_top_months}")

    cfg = TIER_CONFIGS[tier]
    score_start, score_end, max_load_date = _split_bounds(split)
    forbid_2026 = split != "SEALED_HOLDOUT_2026"
    score_start_iso = score_start.isoformat()
    score_end_iso = score_end.isoformat()
    max_load_iso = max_load_date.isoformat()

    market_path = data_dir / "market_micro_2019_2026.parquet"
    portwatch_path = data_dir / "portwatch_chokepoints_2019_2026.parquet"
    leontief_path = data_dir / "leontief_v5_frozen.json"

    dates, symbols, inv_mask, mats = _load_market_panel(
        market_path,
        max_load_iso,
        forbid_2026=forbid_2026,
    )
    n_t = len(dates)
    n_s = len(symbols)
    if n_t == 0 or n_s == 0:
        raise RuntimeError(f"Empty market panel for split={split}")

    score_mask = np.asarray(
        [score_start_iso <= d <= score_end_iso for d in dates],
        dtype=bool,
    )
    if not np.any(score_mask):
        raise RuntimeError(f"No trading dates inside split={split} ({score_start}..{score_end})")

    # Right-censor forward returns that cross past the end of the scored split.
    fwd1 = mats["fwd_ret_1d"].copy()
    fwd20 = mats["fwd_ret_20d"].copy()
    score_indices = np.flatnonzero(score_mask)
    last_score_idx = int(score_indices[-1])
    # Mask final day of the split so close_t -> close_{t+1} never enters the next split.
    fwd1[last_score_idx:, :] = np.nan
    # Mask final 20 trading days of the split for 20d IC right-censoring.
    censor_20_start = max(int(score_indices[0]), last_score_idx - 19)
    fwd20[censor_20_start:, :] = np.nan

    ret1 = mats["ret_1d"]
    ret20 = mats["ret_20d"]
    ret60 = mats["ret_60d"]
    ret120 = mats["ret_120d"]
    rv5 = mats["rv_5d"]
    rv22 = mats["rv_22d"]
    cot_pctl = mats["cot_pctl_52w"]
    cot_flow = mats["cot_flow_4w"]

    vix_vrp = _median_cross_section(mats["vix_vrp"])
    dy_spill = _median_cross_section(mats["dy_spillover_index"])
    hy_chg20 = _median_cross_section(mats["alfred_hy_oas_chg20"])

    r_clean = np.where(np.isfinite(ret1), ret1, 0.0)
    rv_safe = np.where(np.isfinite(rv22) & (rv22 > 0.02), rv22, 0.25)
    rv5_safe = np.where(np.isfinite(rv5) & (rv5 > 0.02), rv5, rv_safe)

    # Scaled lookback windows for hyperparameter perturbation tests.
    lb = float(lookback_scale)
    mom_hl = max(2.0, cfg.mom_hl * lb)
    cot_hl = max(2.0, cfg.cot_hl * lb)
    pw_hl = max(2.0, cfg.pw_hl * lb)
    cov_window = max(20, round(cfg.cov_window * lb))
    vol_win_long = max(20, round(60 * lb))
    vol_win_mid = max(10, round(22 * lb))
    pw_recent_days = max(5, round(cfg.pw_recent_days * lb))
    pw_base_days = max(45, round(cfg.pw_base_days * lb))

    # 1. Cross-asset volatility-adjusted time-series momentum (strictly <= t - 1).
    def _z_mom(ret_mat: FloatArray, horizon: int) -> FloatArray:
        r_ok = np.where(np.isfinite(ret_mat), ret_mat, 0.0)
        denom = rv_safe * math.sqrt(float(horizon) / 252.0)
        return np.asarray(np.clip(r_ok / np.maximum(denom, 1e-4), -3.0, 3.0), dtype=np.float64)

    mom_raw = 0.20 * _z_mom(ret20, 20) + 0.30 * _z_mom(ret60, 60) + 0.50 * _z_mom(ret120, 120)
    mom_sm = _ema_2d(mom_raw, mom_hl)

    # 2. Monday-lagged asset-class-aware CFTC COT signal.
    cot_p = np.where(np.isfinite(cot_pctl), cot_pctl - 0.5, 0.0)
    cot_f = np.where(np.isfinite(cot_flow), np.clip(cot_flow / 0.05, -2.0, 2.0), 0.0)
    cot_raw = np.zeros((n_t, n_s), dtype=np.float64)
    for j, sym in enumerate(symbols):
        if sym in COMMODITY_SYMBOLS:
            cot_raw[:, j] = -1.0 * cot_p[:, j]
        elif sym in EQUITY_SYMBOLS:
            cot_raw[:, j] = 0.5 * cot_f[:, j]
    if perturb_cot and n_t > 2:
        shift_c = min(max(1, cfg.perturbation_shift_days), n_t - 1)
        cot_raw = np.roll(cot_raw, shift_c, axis=0)
    cot_sm = _ema_2d(cot_raw, cot_hl)

    # 3. Wednesday-lagged PortWatch chokepoint stress * frozen Leontief v5 etf_delta_x.
    pw_raw, _ = _build_portwatch_leontief_signal(
        portwatch_path,
        leontief_path,
        dates,
        symbols,
        max_load_iso,
        forbid_2026=forbid_2026,
        recent_days=pw_recent_days,
        base_days=pw_base_days,
        z_threshold=cfg.pw_z_threshold,
        perturb_pw=perturb_pw,
        perturb_shift_days=cfg.perturbation_shift_days,
    )
    pw_sm = _ema_2d(pw_raw, pw_hl)

    # 4. Composite cross-sectional alpha score.
    alpha_score = cfg.mom_weight * mom_sm + cfg.cot_weight * cot_sm + cfg.pw_weight * pw_sm

    # 5. Strictly causal Ledoit-Wolf-shrunk ERC base risk-parity weights.
    base_erc = _build_erc_base_weights(
        r_clean,
        rv_safe,
        inv_mask,
        cov_window=cov_window,
        rebal_every=cfg.rebal_every,
    )

    lf_w = base_erc * np.maximum(0.0, 0.50 + 0.50 * np.tanh(alpha_score))
    ls_w = base_erc * np.tanh(alpha_score)
    raw_w = np.where(
        inv_mask & np.isfinite(lf_w) & np.isfinite(ls_w),
        (1.0 - cfg.ls_frac) * lf_w + cfg.ls_frac * ls_w,
        0.0,
    )

    # 6. Slow weekly alpha rebalance with no-trade buffer (controls turnover).
    w_alpha = np.zeros_like(raw_w)
    cur = np.zeros(n_s, dtype=np.float64)
    for t in range(n_t):
        if t % cfg.rebal_every == 0:
            tgt = raw_w[t]
            upd = (np.abs(tgt - cur) >= cfg.min_trade) | (~inv_mask[t])
            cur = np.where(upd, np.where(inv_mask[t], tgt, 0.0), cur)
        else:
            cur = np.where(inv_mask[t], cur, 0.0)
        w_alpha[t] = cur

    # 7. Fast daily HAR-RV crash-vol guard + optional orthogonal VRP/DY/HY regime scaler.
    crash_scale = np.ones(n_t, dtype=np.float64)
    for t in range(n_t):
        m = inv_mask[t]
        if np.any(m):
            rr = float(np.median(rv5_safe[t, m] / np.maximum(rv_safe[t, m], 0.04)))
            cs = float(np.clip(1.0 / max(rr, 1.0), 0.35, 1.0))
        else:
            cs = 1.0
        if cfg.use_regime_scaler:
            mult = 1.0
            vrp_t = vix_vrp[t]
            if math.isfinite(vrp_t):
                if vrp_t > 0.03:
                    mult *= 1.10
                elif vrp_t < -0.05:
                    mult *= 0.60
            dy_t = dy_spill[t]
            if math.isfinite(dy_t) and dy_t > 62.0:
                mult *= 0.65
            hy_t = hy_chg20[t]
            if math.isfinite(hy_t) and hy_t > 0.40:
                mult *= 0.70
            cs = float(np.clip(cs * mult, 0.25, 1.15))
        crash_scale[t] = cs

    # 8. Causal volatility targeting + asymmetric deadband on risk scalar.
    w_vt = np.zeros_like(w_alpha)
    held_scale = 1.0
    vt = float(vol_target)
    max_lev = cfg.max_leverage
    db = cfg.scale_deadband

    for t in range(n_t):
        wt = w_alpha[t]
        if float(np.sum(np.abs(wt))) <= 1e-12:
            continue
        if t >= vol_win_mid:
            pr_l = r_clean[max(0, t - vol_win_long) : t + 1] @ wt
            pr_m = r_clean[max(0, t - vol_win_mid) : t + 1] @ wt
            pr_s = r_clean[max(0, t - 5) : t + 1] @ wt
            v_l = float(np.std(pr_l, ddof=1) * math.sqrt(252.0)) if pr_l.size >= 2 else vt
            v_m = float(np.std(pr_m, ddof=1) * math.sqrt(252.0)) if pr_m.size >= 2 else v_l
            v_s = float(np.std(pr_s, ddof=1) * math.sqrt(252.0)) if pr_s.size >= 4 else v_m
            raw_scale = vt / max(v_l, v_m, 0.85 * v_s, 1e-4)
        else:
            raw_scale = 1.0
        raw_scale *= float(crash_scale[t])
        rel_chg = (raw_scale - held_scale) / max(held_scale, 1e-6)
        if t == 0 or rel_chg < -0.15 or abs(rel_chg) > db:
            held_scale = raw_scale
        sc_w = wt * held_scale
        gross = float(np.sum(np.abs(sc_w)))
        if gross > max_lev:
            sc_w = sc_w * (max_lev / gross)
        w_vt[t] = sc_w

    # 9. Apply execution delay (e.g., delay_days=1 shifts weights by 1 full trading day).
    def _shift_weights(w_src: FloatArray, d_shift: int) -> FloatArray:
        if d_shift <= 0:
            return w_src.copy()
        w_out = np.zeros_like(w_src)
        if d_shift < w_src.shape[0]:
            w_out[d_shift:] = w_src[:-d_shift]
        return w_out

    w_exec = _shift_weights(w_vt, delay_days)

    # Primary simulation at requested cost_bps / delay_days / drop_top_months.
    sc_dates, sc_net, sc_to = _run_portfolio_simulation(
        w_exec, fwd1, inv_mask, dates, score_mask, cost_bps=cost_bps, dd_throttle=cfg.dd_throttle
    )
    m_main = _compute_return_metrics(
        sc_dates, sc_net, sc_to, drop_top_months=drop_top_months
    )

    # Baseline 25 bps / 50 bps / delay_1d / drop3 diagnostics (always computed at delay=0, drop=0).
    if abs(cost_bps - 25.0) < 1e-9 and delay_days == 0 and drop_top_months == 0:
        m_25 = m_main
        dates_25, net_25, to_25 = sc_dates, sc_net, sc_to
    else:
        w_d0 = _shift_weights(w_vt, 0)
        dates_25, net_25, to_25 = _run_portfolio_simulation(
            w_d0, fwd1, inv_mask, dates, score_mask, cost_bps=25.0, dd_throttle=cfg.dd_throttle
        )
        m_25 = _compute_return_metrics(dates_25, net_25, to_25, drop_top_months=0)

    w_d0 = _shift_weights(w_vt, 0)
    d50, n50, t50 = _run_portfolio_simulation(
        w_d0, fwd1, inv_mask, dates, score_mask, cost_bps=50.0, dd_throttle=cfg.dd_throttle
    )
    m_50 = _compute_return_metrics(d50, n50, t50, drop_top_months=0)

    w_d1 = _shift_weights(w_vt, 1)
    dd1, nd1, td1 = _run_portfolio_simulation(
        w_d1, fwd1, inv_mask, dates, score_mask, cost_bps=25.0, dd_throttle=cfg.dd_throttle
    )
    m_d1 = _compute_return_metrics(dd1, nd1, td1, drop_top_months=0)

    m_drop3 = _compute_return_metrics(dates_25, net_25, to_25, drop_top_months=3)

    # Cumulative v5 DSR using std_null = 1 / sqrt(n_eff - 1).
    reg_rows = load_v5_registry(data_dir / "v5_experiment_registry.parquet")
    n_trials_cum = max(
        1,
        max((int(r.get("n_trials_cum") or 0) for r in reg_rows), default=len(reg_rows)),
    )
    dsr_res = v5_cumulative_dsr(
        float(m_25["sr_daily"]),
        int(m_25["n_obs"]),
        n_trials_cum,
        n_eff=float(m_25["n_eff"]),
        skew=float(m_25["skew"]),
        kurtosis=float(m_25["kurtosis"]),
    )

    # Cross-sectional Spearman rank ICs (pooled strictly over investable split rows).
    ic_mask_1 = score_mask[:, None] & inv_mask & np.isfinite(alpha_score) & np.isfinite(fwd1)
    ic_mask_20 = score_mask[:, None] & inv_mask & np.isfinite(alpha_score) & np.isfinite(fwd20)
    ic1_res = (
        spearman_ic_with_nw_tstat(fwd1[ic_mask_1], alpha_score[ic_mask_1], max_lag=5)
        if int(np.sum(ic_mask_1)) >= 10
        else {"ic": None, "nw_tstat": None, "p_value_two_sided": None}
    )
    ic20_res = (
        spearman_ic_with_nw_tstat(fwd20[ic_mask_20], alpha_score[ic_mask_20], max_lag=20)
        if int(np.sum(ic_mask_20)) >= 10
        else {"ic": None, "nw_tstat": None, "p_value_two_sided": None}
    )

    # Standalone ETF-demeaned PortWatch-Leontief IC diagnostic (sparse active rows).
    ic_pw_1: float | None = None
    ic_pw_1_t: float | None = None
    ic_pw_20: float | None = None
    ic_pw_20_t: float | None = None
    pw_act_1 = score_mask[:, None] & inv_mask & np.isfinite(fwd1) & (np.abs(pw_raw) > 1e-4)
    if int(np.sum(pw_act_1)) >= 20:
        f1_sub = np.where(score_mask[:, None] & inv_mask, fwd1, np.nan)
        col_means_1 = np.nanmean(f1_sub, axis=0, keepdims=True)
        f1_dm = fwd1 - np.where(np.isfinite(col_means_1), col_means_1, 0.0)
        pw1_d = spearman_ic_with_nw_tstat(f1_dm[pw_act_1], pw_raw[pw_act_1], max_lag=5)
        ic_pw_1 = pw1_d["ic"]
        ic_pw_1_t = pw1_d["nw_tstat"]
    pw_act_20 = score_mask[:, None] & inv_mask & np.isfinite(fwd20) & (np.abs(pw_raw) > 1e-4)
    if int(np.sum(pw_act_20)) >= 20:
        f20_sub = np.where(score_mask[:, None] & inv_mask, fwd20, np.nan)
        col_means_20 = np.nanmean(f20_sub, axis=0, keepdims=True)
        f20_dm = fwd20 - np.where(np.isfinite(col_means_20), col_means_20, 0.0)
        pw20_d = spearman_ic_with_nw_tstat(f20_dm[pw_act_20], pw_raw[pw_act_20], max_lag=20)
        ic_pw_20 = pw20_d["ic"]
        ic_pw_20_t = pw20_d["nw_tstat"]

    sr25 = float(m_25["sharpe"])
    sr50 = float(m_50["sharpe"])
    sr_d1 = float(m_d1["sharpe"])
    sr_drop3 = float(m_drop3["sharpe"])

    top3_ret = sr_drop3 / sr25 if sr25 > 1e-9 else 0.0
    delay1_ret = sr_d1 / sr25 if sr25 > 1e-9 else 0.0

    ic_val = float(ic1_res["ic"]) if ic1_res["ic"] is not None else 0.0
    ic_t = float(ic1_res["nw_tstat"]) if ic1_res["nw_tstat"] is not None else 0.0

    gate_checks: dict[str, bool] = {
        "net_sharpe_25bps_ge_1.30": sr25 >= 1.30,
        "net_sharpe_50bps_ge_0.90": sr50 >= 0.90,
        "dsr_ge_0.95": float(dsr_res["dsr"]) >= 0.95,
        "psr_ge_0.99": float(dsr_res["psr"]) >= 0.99,
        "sortino_ge_1.80": float(m_25["sortino"]) >= 1.80,
        "calmar_ge_1.20": float(m_25["calmar"]) >= 1.20,
        "max_dd_le_0.12": float(m_25["max_dd"]) <= 0.12,
        "ic_ge_0.05_and_nwt_ge_3.0": ic_val >= 0.05 and ic_t >= 3.0,
        "top3_months_retention_ge_0.60": top3_ret >= 0.60,
        "delay_1d_retention_ge_0.70": delay1_ret >= 0.70,
    }
    passed_9_of_10 = sum(1 for ok in gate_checks.values() if ok) >= 9

    hypothesis_hash = compute_hypothesis_hash(cfg.to_hash_payload())
    return {
        "pillar": PILLAR_ID,
        "tier": tier,
        "split": split,
        "hypothesis_hash": hypothesis_hash,
        "date_start": sc_dates[0] if sc_dates else score_start_iso,
        "date_end": sc_dates[-1] if sc_dates else score_end_iso,
        "n_obs": int(m_main["n_obs"]),
        "n_eff": float(m_25["n_eff"]),
        "n_trials_cum": int(n_trials_cum),
        "cost_bps_requested": float(cost_bps),
        "delay_days_requested": int(delay_days),
        "drop_top_months_requested": int(drop_top_months),
        "lookback_scale": float(lookback_scale),
        "vol_target": float(vol_target),
        "perturb_cot": bool(perturb_cot),
        "perturb_pw": bool(perturb_pw),
        "net_sharpe_requested": float(m_main["sharpe"]),
        "net_sharpe_25bps": sr25,
        "net_sharpe_50bps": sr50,
        "sharpe_delay_1d": sr_d1,
        "sharpe_drop_top3_months": sr_drop3,
        "sortino": float(m_25["sortino"]),
        "calmar": float(m_25["calmar"]),
        "max_dd": float(m_25["max_dd"]),
        "cagr": float(m_25["cagr"]),
        "ann_return": float(m_25["ann_return"]),
        "ann_vol": float(m_25["ann_vol"]),
        "ann_turnover": float(m_25["ann_turnover"]),
        "skew": float(m_25["skew"]),
        "kurtosis": float(m_25["kurtosis"]),
        "psr": float(dsr_res["psr"]),
        "dsr": float(dsr_res["dsr"]),
        "dsr_expected_max_sr_daily": float(dsr_res["expected_max_sr"]),
        "dsr_std_null": float(dsr_res["std_null"]),
        "cross_sec_ic": ic1_res["ic"],
        "nw_tstat": ic1_res["nw_tstat"],
        "cross_sec_ic_20d": ic20_res["ic"],
        "nw_tstat_20d": ic20_res["nw_tstat"],
        "pw_leontief_demeaned_ic_1d": ic_pw_1,
        "pw_leontief_demeaned_nwt_1d": ic_pw_1_t,
        "pw_leontief_demeaned_ic_20d": ic_pw_20,
        "pw_leontief_demeaned_nwt_20d": ic_pw_20_t,
        "top3_months_removed_retention": float(top3_ret),
        "delay_1d_retention": float(delay1_ret),
        "yearly_sharpe": m_25["yearly_sharpe"],
        "gate_checks": gate_checks,
        "gates_passed_count": sum(1 for ok in gate_checks.values() if ok),
        "passed_9_of_10": bool(passed_9_of_10),
        "daily_dates": sc_dates,
        "daily_net_returns": [float(x) for x in sc_net],
    }


def _strip_series(res: dict[str, Any]) -> dict[str, Any]:
    """Remove bulky daily arrays before persisting JSON summaries / registry rows."""
    return {
        k: v
        for k, v in res.items()
        if k not in {"daily_dates", "daily_net_returns"}
    }


def run_dev_val_escalation(
    *,
    data_dir: Path = V5_DATA_DIR,
    dsn: str | None = DEFAULT_PG_DSN,
    tiers: tuple[str, ...] = SUPPORTED_TIERS,
) -> dict[str, Any]:
    """Run all Pillar 3 escalation tiers strictly on DEV (2019-2024) + VAL (2025).

    Appends each trial immutably to ``v5_experiment_registry`` (Parquet + PG) and
    writes ``data/v5_ultra/p3_dev_val_results.json``. NEVER touches 2026 rows.
    """
    if len(tiers) * 2 > 12:
        raise ValueError(f"Exceeds 12-trial per-pillar budget: {len(tiers) * 2}")

    git_commit = _git_short_commit()
    reg_parquet = data_dir / "v5_experiment_registry.parquet"
    results: dict[str, dict[str, dict[str, Any]]] = {}

    for tier in tiers:
        results[tier] = {}
        for split in ("DEV_TRAIN_CV", "LOCKED_VAL_2025"):
            split_lit: SplitName = split
            n_trial = next_v5_trial_number(parquet_path=reg_parquet, dsn=dsn)
            res = evaluate_pillar3(split_lit, tier, data_dir=data_dir)
            # Recompute DSR with the exact trial number including this new row.
            sr_daily = (
                float(res["net_sharpe_25bps"]) / math.sqrt(252.0)
                if math.isfinite(float(res["net_sharpe_25bps"]))
                else 0.0
            )
            dsr_upd = v5_cumulative_dsr(
                sr_daily,
                int(res["n_obs"]),
                n_trial,
                n_eff=float(res["n_eff"]),
                skew=float(res["skew"]),
                kurtosis=float(res["kurtosis"]),
            )
            res["n_trials_cum"] = int(n_trial)
            res["psr"] = float(dsr_upd["psr"])
            res["dsr"] = float(dsr_upd["dsr"])
            res["dsr_expected_max_sr_daily"] = float(dsr_upd["expected_max_sr"])
            res["dsr_std_null"] = float(dsr_upd["std_null"])
            res["gate_checks"]["psr_ge_0.99"] = float(dsr_upd["psr"]) >= 0.99
            res["gate_checks"]["dsr_ge_0.95"] = float(dsr_upd["dsr"]) >= 0.95
            res["gates_passed_count"] = sum(
                1 for ok in res["gate_checks"].values() if ok
            )
            res["passed_9_of_10"] = res["gates_passed_count"] >= 9

            clean_metrics = _strip_series(res)
            exp_key = f"v5_{PILLAR_ID}_{tier}_{split}_{res['hypothesis_hash']}"
            rec = V5TrialRecord(
                experiment_key=exp_key,
                pillar="P3_MULTIFACTOR_ALPHA",
                tier=tier,
                hypothesis_hash=str(res["hypothesis_hash"]),
                git_commit=git_commit,
                split=split_lit,
                n_obs=int(res["n_obs"]),
                n_eff=float(res["n_eff"]),
                n_trials_cum=int(n_trial),
                metrics_json=clean_metrics,
                passed_9_of_10=bool(res["passed_9_of_10"]),
                status="EVALUATED",
            )
            append_v5_trial(rec, parquet_path=reg_parquet, dsn=dsn)
            results[tier][split] = clean_metrics

    # Select winning tier deterministically using ONLY balanced DEV+VAL risk-adjusted score
    # (never peeking at 2026!). Prefer highest DEV net_sharpe_25bps + net_sharpe_50bps
    # conditional on positive VAL net_sharpe_25bps.
    def _rank_key(t: str) -> tuple[float, float, float]:
        dev_m = results[t]["DEV_TRAIN_CV"]
        val_m = results[t]["LOCKED_VAL_2025"]
        val_pos = 1.0 if float(val_m["net_sharpe_25bps"]) > 0.0 else 0.0
        dev_score = 0.5 * float(dev_m["net_sharpe_25bps"]) + 0.5 * float(dev_m["net_sharpe_50bps"])
        val_score = float(val_m["net_sharpe_25bps"])
        return (val_pos, dev_score, val_score)

    winning_tier = max(tiers, key=_rank_key)
    winning_cfg = TIER_CONFIGS[winning_tier]
    summary = {
        "pillar": PILLAR_ID,
        "git_commit": git_commit,
        "winning_tier": winning_tier,
        "winning_hypothesis_hash": compute_hypothesis_hash(winning_cfg.to_hash_payload()),
        "winning_description": winning_cfg.description,
        "tiers_evaluated": list(tiers),
        "total_trials_logged": len(tiers) * 2,
        "holdout_2026_touched": False,
        "results": results,
    }
    out_path = data_dir / "p3_dev_val_results.json"
    out_path.write_text(json.dumps(summary, indent=2), encoding="utf-8")
    return summary


if __name__ == "__main__":
    summary_out = run_dev_val_escalation()
    print(
        f"Pillar 3 escalation complete. Winner={summary_out['winning_tier']} "
        f"hash={summary_out['winning_hypothesis_hash']}"
    )
    for t_name in summary_out["tiers_evaluated"]:
        for sp in ("DEV_TRAIN_CV", "LOCKED_VAL_2025"):
            m = summary_out["results"][t_name][sp]
            ic1 = m["cross_sec_ic"]
            t1 = m["nw_tstat"]
            ic_s = f"{ic1:+.4f}(t={t1:+.2f})" if ic1 is not None and t1 is not None else "n/a"
            print(
                f"  {t_name:5s} {sp:16s} | "
                f"SR25={m['net_sharpe_25bps']:+.3f} SR50={m['net_sharpe_50bps']:+.3f} "
                f"Sort={m['sortino']:+.2f} Cal={m['calmar']:+.2f} DD={m['max_dd']:.1%} "
                f"TO={m['ann_turnover']:.1f}x PSR={m['psr']:.3f} DSR={m['dsr']:.3f} "
                f"IC1={ic_s} d1={m['delay_1d_retention']:.0%} "
                f"drop3={m['top3_months_removed_retention']:.0%} "
                f"gates={m['gates_passed_count']}/10"
            )
