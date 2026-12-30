"""Canonical institutional metrics, HAC inference & stress library for Neton v6 TITAN.

Every metric is standardized identically across DEV, VAL, SEALED_TEST_2025_2026,
and full stitched 16-year OOF:
- Sortino Ratio uses EXACT full-period downside deviation:
      ann_ret / (sqrt(mean(min(r_daily, 0)^2)) * sqrt(252))
- Analytical DSR uses exact cumulative v6 ``n_trials`` with
      std_null = 1 / sqrt(max(n_eff - 1, 1))
  and real empirical skewness and raw Pearson kurtosis (normal = 3.0).
- ``panel_dm`` performs daily-summed cross-sectional Diebold-Mariano HAC testing
  with Bartlett kernel at configurable lag (14 and 21).
- ``delisting_monte_carlo_stress`` injects random -100% single-stock bankruptcies
  at annualized hazard 2.0%/yr across 500 draws.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import numpy as np
from numpy.typing import ArrayLike, NDArray
from scipy.stats import norm

FloatArray = NDArray[np.float64]


def _clean_1d(values: ArrayLike) -> FloatArray:
    arr = np.asarray(values, dtype=np.float64).reshape(-1)
    return arr[np.isfinite(arr)]


def annualized_cagr(returns: ArrayLike, *, periods_per_year: float = 252.0) -> float:
    """Compound annualized growth rate from simple periodic returns."""
    r = _clean_1d(returns)
    if r.size == 0:
        return 0.0
    # Clamp single-period loss at -100% to avoid log domain errors
    r_clamped = np.maximum(r, -0.999999999)
    log_eq = float(np.sum(np.log1p(r_clamped)))
    years = float(r.size) / float(periods_per_year)
    if years <= 0.0:
        return 0.0
    return float(math.expm1(log_eq / years))


def annualized_vol(returns: ArrayLike, *, periods_per_year: float = 252.0) -> float:
    """Sample annualized volatility (ddof=1)."""
    r = _clean_1d(returns)
    if r.size < 2:
        return 0.0
    return float(np.std(r, ddof=1) * math.sqrt(float(periods_per_year)))


def annualized_sharpe(returns: ArrayLike, *, periods_per_year: float = 252.0) -> float:
    """Zero-rf annualized Sharpe ratio."""
    r = _clean_1d(returns)
    if r.size < 2:
        return 0.0
    sd = float(np.std(r, ddof=1))
    if sd <= 1e-12:
        return 0.0
    return float((float(np.mean(r)) / sd) * math.sqrt(float(periods_per_year)))


def annualized_sortino(returns: ArrayLike, *, periods_per_year: float = 252.0) -> float:
    """Standardized full-period annualized Sortino ratio.

    Exact formula mandated by Neton v6 TITAN:
        ann_ret = mean(r_daily) * periods_per_year
        dd_ann  = sqrt(mean(min(r_daily, 0.0)^2)) * sqrt(periods_per_year)
        sortino = ann_ret / dd_ann
    """
    r = _clean_1d(returns)
    if r.size < 2:
        return 0.0
    ann_ret = float(np.mean(r)) * float(periods_per_year)
    neg = np.minimum(r, 0.0)
    downside_dev = math.sqrt(float(np.mean(neg * neg))) * math.sqrt(float(periods_per_year))
    if downside_dev <= 1e-12:
        return 0.0 if ann_ret <= 0.0 else 99.0
    return float(ann_ret / downside_dev)


def max_drawdown(returns: ArrayLike) -> float:
    """Maximum peak-to-trough drawdown as a positive fraction in [0, 1]."""
    r = _clean_1d(returns)
    if r.size == 0:
        return 0.0
    r_clamped = np.maximum(r, -0.999999999)
    eq = np.cumprod(1.0 + r_clamped)
    eq_full = np.concatenate(([1.0], eq))
    peaks = np.maximum.accumulate(eq_full)
    dd = 1.0 - eq_full / np.maximum(peaks, 1e-12)
    return float(np.max(dd))


def calmar_ratio(returns: ArrayLike, *, periods_per_year: float = 252.0) -> float:
    """Calmar ratio ``CAGR / MaxDD``."""
    mdd = max_drawdown(returns)
    if mdd <= 1e-12:
        return 0.0
    return float(annualized_cagr(returns, periods_per_year=periods_per_year) / mdd)


def sample_skew_kurt(returns: ArrayLike) -> tuple[float, float]:
    """Empirical skewness and raw Pearson kurtosis (normal = 3.0)."""
    r = _clean_1d(returns)
    n = r.size
    if n < 4:
        return 0.0, 3.0
    mu = float(np.mean(r))
    centered = r - mu
    m2 = float(np.mean(centered * centered))
    if m2 <= 1e-18:
        return 0.0, 3.0
    m3 = float(np.mean(centered**3))
    m4 = float(np.mean(centered**4))
    skew = m3 / (m2**1.5)
    kurt = m4 / (m2**2.0)
    return float(skew), float(kurt)


def effective_sample_size(series: ArrayLike, *, max_lag: int = 20) -> float:
    """Autocorrelation-adjusted effective sample size ``n_eff``."""
    x = _clean_1d(series)
    n = int(x.size)
    if n == 0:
        return 0.0
    if n == 1:
        return 1.0
    lag_limit = min(max(0, int(max_lag)), n - 1)
    if lag_limit == 0:
        return float(n)
    xc = x - float(np.mean(x))
    denom = float(np.dot(xc, xc))
    if denom <= 1e-18:
        return 1.0
    weighted_sum = 0.0
    n_f = float(n)
    for k in range(1, lag_limit + 1):
        rho_k = float(np.dot(xc[:-k], xc[k:])) / denom
        if rho_k > 0.0:
            weighted_sum += (1.0 - float(k) / n_f) * rho_k
    n_eff = n_f / (1.0 + 2.0 * weighted_sum)
    return float(min(n_f, max(1.0, n_eff)))


def newey_west_lrv(series: ArrayLike, *, max_lag: int | None = None) -> float:
    """Bartlett-kernel Newey-West long-run variance."""
    x = _clean_1d(series)
    n = int(x.size)
    if n <= 1:
        return 0.0
    if max_lag is None:
        raw = math.floor(4.0 * ((float(n) / 100.0) ** (2.0 / 9.0)))
        lag_limit = max(1, min(n - 1, raw))
    else:
        lag_limit = max(0, min(int(max_lag), n - 1))
    xc = x - float(np.mean(x))
    n_f = float(n)
    gamma_0 = float(np.dot(xc, xc)) / n_f
    if gamma_0 <= 1e-18:
        return 0.0
    lrv = gamma_0
    denom_w = float(lag_limit + 1)
    for k in range(1, lag_limit + 1):
        weight = 1.0 - float(k) / denom_w
        gamma_k = float(np.dot(xc[k:], xc[:-k])) / n_f
        lrv += 2.0 * weight * gamma_k
    return float(max(0.0, lrv))


def capm_alpha_beta(
    returns: ArrayLike,
    benchmark_returns: ArrayLike,
    *,
    periods_per_year: float = 252.0,
    hac_lag: int | None = None,
) -> dict[str, float]:
    """OLS CAPM alpha (annualized), beta, and Newey-West HAC t-statistic on alpha."""
    y = np.asarray(returns, dtype=np.float64).reshape(-1)
    x = np.asarray(benchmark_returns, dtype=np.float64).reshape(-1)
    mask = np.isfinite(y) & np.isfinite(x)
    y = y[mask]
    x = x[mask]
    n = int(y.size)
    if n < 5:
        return {"alpha_ann": 0.0, "beta": 0.0, "alpha_tstat": 0.0, "alpha_pval": 1.0}
    xm = float(np.mean(x))
    ym = float(np.mean(y))
    xc = x - xm
    var_x = float(np.dot(xc, xc))
    beta = float(np.dot(xc, y - ym) / var_x) if var_x > 1e-18 else 0.0
    alpha_daily = ym - beta * xm
    resid = y - alpha_daily - beta * x
    lrv = newey_west_lrv(resid, max_lag=hac_lag)
    se_alpha = math.sqrt(max(lrv / float(n), 1e-24))
    t_stat = float(alpha_daily / se_alpha) if se_alpha > 1e-12 else 0.0
    p_val = float(2.0 * (1.0 - float(norm.cdf(abs(t_stat)))))
    return {
        "alpha_ann": float(alpha_daily * float(periods_per_year)),
        "beta": beta,
        "alpha_tstat": t_stat,
        "alpha_pval": p_val,
    }


def information_ratio(
    returns: ArrayLike,
    benchmark_returns: ArrayLike,
    *,
    periods_per_year: float = 252.0,
) -> dict[str, float]:
    """Annualized active return, tracking error, and information ratio vs benchmark."""
    y = np.asarray(returns, dtype=np.float64).reshape(-1)
    b = np.asarray(benchmark_returns, dtype=np.float64).reshape(-1)
    mask = np.isfinite(y) & np.isfinite(b)
    diff = y[mask] - b[mask]
    if diff.size < 2:
        return {"ir_ann": 0.0, "active_ret_ann": 0.0, "tracking_error_ann": 0.0}
    active_ret = float(np.mean(diff)) * float(periods_per_year)
    te = float(np.std(diff, ddof=1)) * math.sqrt(float(periods_per_year))
    ir = active_ret / te if te > 1e-12 else 0.0
    return {
        "ir_ann": float(ir),
        "active_ret_ann": float(active_ret),
        "tracking_error_ann": float(te),
    }


def analytical_dsr(
    sr_period: float,
    n_eff: float,
    skew: float,
    kurt: float,
    n_trials: int,
) -> dict[str, float]:
    """Exact Bailey & Lopez de Prado (2014) analytical PSR & cumulative DSR.

    Uses ``std_null = 1 / sqrt(max(n_eff - 1, 1))``, Euler-Mascheroni extreme-value
    approximation for ``E[max_n SR]``, and empirical skewness & raw Pearson kurtosis
    (normal = 3.0).
    """
    n_e = max(2.0, float(n_eff)) if math.isfinite(n_eff) else 2.0
    n_t = max(1, int(n_trials))
    std_null = 1.0 / math.sqrt(n_e - 1.0)
    euler = 0.5772156649015329
    if n_t == 1:
        sr_star = 0.0
    else:
        z1 = float(norm.ppf(1.0 - 1.0 / float(n_t)))
        z2 = float(norm.ppf(1.0 - 1.0 / (float(n_t) * math.e)))
        sr_star = max(0.0, std_null * ((1.0 - euler) * z1 + euler * z2))

    def _psr(bench: float) -> float:
        denom_sq = (
            1.0
            - float(skew) * float(sr_period)
            + ((float(kurt) - 1.0) / 4.0) * (float(sr_period) ** 2)
        )
        z = (float(sr_period) - bench) * math.sqrt(n_e - 1.0) / math.sqrt(max(denom_sq, 1e-12))
        return float(min(1.0, max(0.0, float(norm.cdf(z)))))

    return {
        "sr_hat_period": float(sr_period),
        "n_eff": float(n_e),
        "n_trials_cum": float(n_t),
        "std_null": float(std_null),
        "expected_max_sr": float(sr_star),
        "psr": _psr(0.0),
        "dsr": _psr(sr_star),
    }


def panel_dm(
    loss_model: ArrayLike,
    loss_bench: ArrayLike,
    dates: Sequence[Any] | NDArray[Any],
    *,
    hac_lag: int = 14,
) -> dict[str, float]:
    """Daily-summed cross-sectional Diebold-Mariano HAC test (one-sided: model < bench)."""
    lm = np.asarray(loss_model, dtype=np.float64).reshape(-1)
    lb = np.asarray(loss_bench, dtype=np.float64).reshape(-1)
    if lm.size != lb.size or lm.size != len(dates):
        raise ValueError("loss_model, loss_bench, and dates must have equal length")

    daily_diff: dict[str, float] = {}
    for m_val, b_val, d_raw in zip(lm, lb, dates, strict=True):
        if math.isfinite(m_val) and math.isfinite(b_val):
            key = str(d_raw)[:10]
            daily_diff[key] = daily_diff.get(key, 0.0) + float(m_val - b_val)

    if len(daily_diff) < 5:
        return {
            "mean_diff": 0.0,
            "dm_stat": 0.0,
            "p_one_sided": 1.0,
            "n_days": float(len(daily_diff)),
        }

    ordered = np.asarray([daily_diff[k] for k in sorted(daily_diff)], dtype=np.float64)
    n_d = int(ordered.size)
    mean_d = float(np.mean(ordered))
    lrv = newey_west_lrv(ordered, max_lag=hac_lag)
    se = math.sqrt(max(lrv / float(n_d), 1e-24))
    dm_stat = float(mean_d / se) if se > 1e-18 else 0.0
    # One-sided H1: model loss < benchmark loss (mean_diff < 0)
    p_one = float(norm.cdf(dm_stat))
    return {
        "mean_diff": mean_d,
        "dm_stat": dm_stat,
        "p_one_sided": p_one,
        "n_days": float(n_d),
    }


def drop_top_k_months_retention(
    returns: ArrayLike,
    dates: Sequence[Any] | NDArray[Any],
    *,
    k: int = 3,
    periods_per_year: float = 252.0,
) -> dict[str, Any]:
    """Sharpe retention after dropping the top-``k`` best calendar months."""
    r = np.asarray(returns, dtype=np.float64).reshape(-1)
    if r.size != len(dates):
        raise ValueError("returns and dates must have equal length")
    months = np.asarray([str(d)[:7] for d in dates], dtype=object)
    base_sr = annualized_sharpe(r, periods_per_year=periods_per_year)
    month_sum: dict[str, float] = {}
    for rv, mv in zip(r, months, strict=True):
        if math.isfinite(rv):
            month_sum[str(mv)] = month_sum.get(str(mv), 0.0) + float(rv)
    ranked = sorted(month_sum.items(), key=lambda kv: kv[1], reverse=True)
    drop_set = {m for m, _ in ranked[: max(0, int(k))]}
    keep_mask = np.asarray([str(m) not in drop_set for m in months], dtype=bool)
    dropped_sr = annualized_sharpe(r[keep_mask], periods_per_year=periods_per_year)
    retention = (dropped_sr / base_sr) if abs(base_sr) > 1e-9 else 0.0
    return {
        "base_sr": float(base_sr),
        "dropped_sr": float(dropped_sr),
        "retention_ratio": float(retention),
        "dropped_months": sorted(drop_set),
    }


def delisting_monte_carlo_stress(
    stock_long_weights: NDArray[np.float64],
    base_portfolio_returns: ArrayLike,
    *,
    annual_hazard: float = 0.02,
    loss_severity: float = -1.0,
    n_draws: int = 500,
    seed: int = 42,
    periods_per_year: float = 252.0,
) -> dict[str, float]:
    """Inject independent random -100% delisting shocks into active single-stock longs.

    Args:
        stock_long_weights: 2D array ``(T, M)`` of non-negative long single-stock weights.
        base_portfolio_returns: 1D array ``(T,)`` of base portfolio daily returns.
        annual_hazard: Annualized probability of delisting per stock (default ``0.02``).
        loss_severity: Return shock upon delisting (default ``-1.0`` i.e. ``-100%``).
        n_draws: Number of Monte Carlo draws (default ``500``).
    """
    w = np.asarray(stock_long_weights, dtype=np.float64)
    if w.ndim != 2:
        raise ValueError("stock_long_weights must be 2D (T, M)")
    r_base = np.asarray(base_portfolio_returns, dtype=np.float64).reshape(-1)
    n_t, n_m = w.shape
    if r_base.size != n_t:
        raise ValueError("Time dimension mismatch between weights and base_portfolio_returns")

    base_sr = annualized_sharpe(r_base, periods_per_year=periods_per_year)
    if n_m == 0 or float(np.sum(np.maximum(w, 0.0))) <= 1e-12:
        return {
            "base_sr": float(base_sr),
            "mean_sr": float(base_sr),
            "median_sr": float(base_sr),
            "p05_sr": float(base_sr),
            "p01_sr": float(base_sr),
            "avg_delistings_per_draw": 0.0,
            "n_draws": float(n_draws),
        }

    w_pos = np.maximum(np.nan_to_num(w, nan=0.0, posinf=0.0, neginf=0.0), 0.0)
    p_daily = 1.0 - (1.0 - float(np.clip(annual_hazard, 0.0, 0.9999))) ** (1.0 / periods_per_year)
    rng = np.random.default_rng(seed)

    # Active indicator: only stocks with positive weight can inflict a long loss
    active_mask = w_pos > 1e-8
    srs = np.zeros(n_draws, dtype=np.float64)
    total_events = 0

    for d_i in range(n_draws):
        # Sample first delisting day per stock from Bernoulli(p_daily)
        hits = rng.random((n_t, n_m)) < p_daily
        r_shock = np.zeros(n_t, dtype=np.float64)
        # For each stock that has at least one hit while active, take its earliest hit day
        hit_active = hits & active_mask
        any_hit = np.any(hit_active, axis=0)
        if np.any(any_hit):
            hit_cols = np.flatnonzero(any_hit)
            first_days = np.argmax(hit_active[:, hit_cols], axis=0)
            total_events += int(hit_cols.size)
            for t_idx, col_idx in zip(first_days, hit_cols, strict=True):
                r_shock[t_idx] += w_pos[t_idx, col_idx] * float(loss_severity)
        srs[d_i] = annualized_sharpe(r_base + r_shock, periods_per_year=periods_per_year)

    return {
        "base_sr": float(base_sr),
        "mean_sr": float(np.mean(srs)),
        "median_sr": float(np.median(srs)),
        "p05_sr": float(np.percentile(srs, 5.0)),
        "p01_sr": float(np.percentile(srs, 1.0)),
        "avg_delistings_per_draw": float(total_events / max(1, n_draws)),
        "n_draws": float(n_draws),
    }


def causal_vol_scaled_aci(
    y_cal: ArrayLike,
    y_pred_cal: ArrayLike,
    y_val: ArrayLike,
    y_pred_val: ArrayLike,
    *,
    alpha: float = 0.20,
    gamma: float = 0.05,
    vol_window: int = 20,
    label_lag: int = 5,
    alpha_min: float = 0.01,
    alpha_max: float = 0.50,
) -> dict[str, FloatArray]:
    """Causal rolling-vol-normalized Adaptive Conformal Inference (Gibbs & Candes 2021)."""
    yc = np.asarray(y_cal, dtype=np.float64).reshape(-1)
    pc = np.asarray(y_pred_cal, dtype=np.float64).reshape(-1)
    yv = np.asarray(y_val, dtype=np.float64).reshape(-1)
    pv = np.asarray(y_pred_val, dtype=np.float64).reshape(-1)
    n_val = int(yv.size)
    if n_val == 0:
        e = np.empty(0, dtype=np.float64)
        return {"low": e, "high": e, "width": e, "alpha_trace": e, "sigma_trace": e}

    fin_c = np.isfinite(yc) & np.isfinite(pc)
    err_c = np.abs(yc[fin_c] - pc[fin_c])
    base_sig = float(max(1e-6, np.median(err_c) * 1.4826)) if err_c.size > 0 else 1.0
    sig_floor = max(1e-6, 0.15 * base_sig)

    hist: list[float] = [float(x) for x in err_c[-vol_window:]]
    norm_scores: list[float] = []
    cal_hist: list[float] = []
    for e_val in err_c:
        sig_i = (
            float(max(sig_floor, math.sqrt(float(np.mean(np.square(cal_hist[-vol_window:]))))))
            if len(cal_hist) >= 5
            else base_sig
        )
        norm_scores.append(float(e_val / sig_i))
        cal_hist.append(float(e_val))
    if not norm_scores:
        norm_scores = [1.0]

    avail = list(norm_scores)
    low = np.zeros(n_val, dtype=np.float64)
    high = np.zeros(n_val, dtype=np.float64)
    alpha_tr = np.zeros(n_val, dtype=np.float64)
    sigma_tr = np.zeros(n_val, dtype=np.float64)

    alpha_t = float(alpha)
    revealed = -1
    for t in range(n_val):
        while revealed + 1 <= t - label_lag:
            revealed += 1
            r = revealed
            if math.isfinite(yv[r]) and math.isfinite(pv[r]):
                miss = 1.0 if (yv[r] < low[r] or yv[r] > high[r]) else 0.0
                alpha_t = float(np.clip(alpha_t + gamma * (alpha - miss), alpha_min, alpha_max))
                ae = abs(float(yv[r] - pv[r]))
                hist.append(ae)
                avail.append(ae / max(sig_floor, float(sigma_tr[r])))

        if len(hist) >= 5:
            tail = np.asarray(hist[-vol_window:], dtype=np.float64)
            sig_t = float(max(sig_floor, math.sqrt(float(np.mean(tail * tail)))))
        else:
            sig_t = base_sig

        win = np.sort(np.asarray(avail[-max(200, len(norm_scores)) :], dtype=np.float64))
        m = int(win.size)
        k = math.ceil((1.0 - alpha_t) * float(m + 1))
        if k > m:
            q_t = float(win[-1]) * 1.10
        elif k < 1:
            q_t = float(win[0])
        else:
            q_t = float(win[k - 1])
        half_w = q_t * sig_t
        low[t] = float(pv[t]) - half_w
        high[t] = float(pv[t]) + half_w
        alpha_tr[t] = alpha_t
        sigma_tr[t] = sig_t

    return {
        "low": low,
        "high": high,
        "width": high - low,
        "alpha_trace": alpha_tr,
        "sigma_trace": sigma_tr,
    }


def portfolio_summary(
    returns: ArrayLike,
    dates: Sequence[Any] | NDArray[Any],
    *,
    n_trials_cum: int = 1,
    benchmark_spy: ArrayLike | None = None,
    benchmark_rp: ArrayLike | None = None,
    periods_per_year: float = 252.0,
) -> dict[str, Any]:
    """Compute standardized full portfolio scorecard dictionary."""
    r = np.asarray(returns, dtype=np.float64).reshape(-1)
    fin = np.isfinite(r)
    r_f = r[fin]
    d_f = [dates[int(i)] for i in np.flatnonzero(fin)]
    n_obs = int(r_f.size)
    n_eff = effective_sample_size(r_f, max_lag=20)
    sr_ann = annualized_sharpe(r_f, periods_per_year=periods_per_year)
    sr_daily = sr_ann / math.sqrt(float(periods_per_year))
    skew, kurt = sample_skew_kurt(r_f)
    dsr_stats = analytical_dsr(sr_daily, n_eff, skew, kurt, n_trials_cum)
    drop3 = drop_top_k_months_retention(r_f, d_f, k=3, periods_per_year=periods_per_year)
    out: dict[str, Any] = {
        "n_obs": n_obs,
        "n_eff": float(n_eff),
        "cagr": annualized_cagr(r_f, periods_per_year=periods_per_year),
        "vol": annualized_vol(r_f, periods_per_year=periods_per_year),
        "sharpe": sr_ann,
        "sortino": annualized_sortino(r_f, periods_per_year=periods_per_year),
        "calmar": calmar_ratio(r_f, periods_per_year=periods_per_year),
        "max_dd": max_drawdown(r_f),
        "skew": skew,
        "kurt": kurt,
        "psr": dsr_stats["psr"],
        "dsr": dsr_stats["dsr"],
        "expected_max_sr_period": dsr_stats["expected_max_sr"],
        "std_null": dsr_stats["std_null"],
        "drop_top3m_sr": drop3["dropped_sr"],
        "drop_top3m_retention": drop3["retention_ratio"],
        "drop_top3m_months": drop3["dropped_months"],
    }
    if benchmark_spy is not None:
        b_spy = np.asarray(benchmark_spy, dtype=np.float64).reshape(-1)[fin]
        capm = capm_alpha_beta(r_f, b_spy, periods_per_year=periods_per_year)
        out["capm_alpha_ann"] = capm["alpha_ann"]
        out["capm_beta"] = capm["beta"]
        out["capm_alpha_tstat"] = capm["alpha_tstat"]
        out["capm_alpha_pval"] = capm["alpha_pval"]
    if benchmark_rp is not None:
        b_rp = np.asarray(benchmark_rp, dtype=np.float64).reshape(-1)[fin]
        ir = information_ratio(r_f, b_rp, periods_per_year=periods_per_year)
        out["ir_vs_ewrp"] = ir["ir_ann"]
        out["active_ret_vs_ewrp"] = ir["active_ret_ann"]
    return out


__all__ = [
    "analytical_dsr",
    "annualized_cagr",
    "annualized_sharpe",
    "annualized_sortino",
    "annualized_vol",
    "calmar_ratio",
    "capm_alpha_beta",
    "causal_vol_scaled_aci",
    "delisting_monte_carlo_stress",
    "drop_top_k_months_retention",
    "effective_sample_size",
    "information_ratio",
    "max_drawdown",
    "newey_west_lrv",
    "panel_dm",
    "portfolio_summary",
    "sample_skew_kurt",
]
