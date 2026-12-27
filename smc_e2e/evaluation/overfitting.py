"""Multiple-testing diagnostics for parameter-selection trials.

Implements:
  * Probabilistic Sharpe Ratio (PSR)
  * Deflated Sharpe Ratio (DSR, Bailey & Lopez de Prado) adjusted for the
    number of trials and non-normal returns
  * Probability of Backtest Overfitting (PBO) via Combinatorially Symmetric
    Cross-Validation (CSCV)

Pure numpy/stdlib deterministic; no protected governance policy is modified.
These diagnostics are reported alongside nested monthly validation and are
not added to the protected Gate thresholds.
"""
from __future__ import annotations

import itertools
import math
from statistics import NormalDist
from typing import Any

import numpy as np

__all__ = [
    "sharpe_ratio",
    "probabilistic_sharpe_ratio",
    "deflated_sharpe_ratio",
    "pbo_cscv",
]

_EULER = 0.5772156649015328606
_NORMAL = NormalDist()


def _norm_cdf(x: float) -> float:
    return float(_NORMAL.cdf(float(x)))


def _norm_ppf(p: float) -> float:
    p = min(max(float(p), 1e-12), 1.0 - 1e-12)
    return float(_NORMAL.inv_cdf(p))


def sharpe_ratio(returns: np.ndarray) -> float:
    """Per-period Sharpe ratio (sample std, ddof=1); 0 for degenerate input."""
    x = np.asarray(returns, dtype=float)
    x = x[np.isfinite(x)]
    if len(x) < 2:
        return 0.0
    sd = float(np.std(x, ddof=1))
    if not math.isfinite(sd) or sd <= 1e-15:
        return 0.0
    return float(np.mean(x) / sd)


def _higher_moments(x: np.ndarray) -> tuple[float, float]:
    """Return (skewness, non-excess kurtosis) for non-degenerate returns."""
    arr = np.asarray(x, dtype=float)
    arr = arr[np.isfinite(arr)]
    if len(arr) < 2:
        return 0.0, 3.0
    mean = float(arr.mean())
    sd = float(arr.std(ddof=0))
    if not math.isfinite(sd) or sd <= 1e-15:
        return 0.0, 3.0
    z = (arr - mean) / sd
    skew = float(np.mean(z ** 3))
    kurt = float(np.mean(z ** 4))
    return skew, kurt


def probabilistic_sharpe_ratio(
    returns: np.ndarray,
    sr_benchmark: float = 0.0,
) -> dict[str, Any]:
    """PSR = P(true Sharpe > benchmark) under non-normal returns."""
    x = np.asarray(returns, dtype=float)
    x = x[np.isfinite(x)]
    n = int(len(x))
    sr = sharpe_ratio(x)
    if n < 2:
        return {
            "psr": None,
            "observed_sharpe": sr,
            "benchmark_sharpe": float(sr_benchmark),
            "n_periods": n,
            "skew": 0.0,
            "kurtosis": 3.0,
            "reason": "insufficient_periods",
        }
    skew, kurt = _higher_moments(x)
    denom_sq = 1.0 - skew * sr + ((kurt - 1.0) / 4.0) * (sr ** 2)
    denom = math.sqrt(max(denom_sq, 1e-12))
    z = (sr - float(sr_benchmark)) * math.sqrt(max(n - 1, 1)) / denom
    return {
        "psr": _norm_cdf(z),
        "observed_sharpe": float(sr),
        "benchmark_sharpe": float(sr_benchmark),
        "n_periods": n,
        "skew": float(skew),
        "kurtosis": float(kurt),
    }


def deflated_sharpe_ratio(
    trial_returns: np.ndarray,
    *,
    selected_trial: int | None = None,
    sr_benchmark: float = 0.0,
) -> dict[str, Any]:
    """Deflated Sharpe Ratio across a ``T x N`` matrix of trial returns.

    ``trial_returns[t, j]`` is the periodic return of trial ``j`` at time
    ``t`` (rows must be aligned in time across trials).  The observed Sharpe
    is the maximum trial Sharpe (or ``selected_trial`` if explicitly given);
    the benchmark is the expected maximum Sharpe under the null across ``N``
    independent trials.  Returns a JSON-serializable dict; never NaN.
    """
    arr = np.asarray(trial_returns, dtype=float)
    if arr.ndim == 1:
        arr = arr[:, None]
    if arr.ndim != 2 or arr.size == 0:
        return {
            "dsr": None, "psr": None, "n_trials": 0, "n_periods": 0,
            "reason": "empty_return_matrix",
        }
    n_periods, n_trials_total = int(arr.shape[0]), int(arr.shape[1])
    finite_cols = [j for j in range(n_trials_total) if np.isfinite(arr[:, j]).any()]
    if not finite_cols:
        return {
            "dsr": None, "psr": None, "n_trials": 0, "n_trials_total": n_trials_total,
            "n_periods": n_periods, "reason": "no_finite_returns",
        }
    # Exclude all-zero / inactive trials (e.g. a strict gate with no trades):
    # a zero-return dummy has Sharpe 0 and would distort the deflated benchmark.
    active_cols = [
        j for j in finite_cols
        if np.any(np.abs(np.where(np.isfinite(arr[:, j]), arr[:, j], 0.0)) > 1e-15)
    ]
    inactive = int(n_trials_total - len(active_cols))
    if not active_cols:
        return {
            "dsr": None, "psr": None, "n_trials": 0, "n_trials_total": n_trials_total,
            "n_periods": n_periods, "reason": "no_active_trials",
        }
    arr = arr[:, active_cols]
    n_trials = int(arr.shape[1])
    # Fill missing cells with 0 for aligned matrix moments; report missing count.
    missing = int((~np.isfinite(arr)).sum())
    clean = np.where(np.isfinite(arr), arr, 0.0)
    sharpes = np.array([sharpe_ratio(clean[:, j]) for j in range(n_trials)], dtype=float)
    if selected_trial is not None and 0 <= int(selected_trial) < n_trials:
        sel = int(selected_trial)
    else:
        sel = int(np.argmax(sharpes))
    sr_obs = float(sharpes[sel])
    if n_trials > 1:
        sr_var = float(np.var(sharpes, ddof=1))
        if sr_var > 0.0 and math.isfinite(sr_var):
            # Expected maximum Sharpe under the null (Bailey & Lopez de Prado).
            sr0 = math.sqrt(sr_var) * (
                (1.0 - _EULER) * _norm_ppf(1.0 - 1.0 / n_trials)
                + _EULER * _norm_ppf(1.0 - 1.0 / (n_trials * math.e))
            )
        else:
            sr0 = 0.0
    else:
        sr0 = 0.0
    benchmark = max(float(sr_benchmark), float(sr0))
    series = clean[:, sel]
    if n_periods < 2:
        return {
            "dsr": None, "psr": None, "observed_sharpe": sr_obs,
            "benchmark_sharpe": benchmark, "expected_max_sharpe": sr0,
            "n_trials": n_trials, "n_trials_total": n_trials_total,
            "inactive_trials": inactive, "n_periods": n_periods,
            "selected_trial": sel, "trial_sharpes": sharpes.tolist(),
            "missing_cells": missing, "reason": "insufficient_periods",
        }
    skew, kurt = _higher_moments(series)
    denom_sq = 1.0 - skew * sr_obs + ((kurt - 1.0) / 4.0) * (sr_obs ** 2)
    denom = math.sqrt(max(denom_sq, 1e-12))
    z = (sr_obs - benchmark) * math.sqrt(max(n_periods - 1, 1)) / denom
    dsr = _norm_cdf(z)
    psr = probabilistic_sharpe_ratio(series, sr_benchmark=0.0)["psr"]
    return {
        "dsr": float(dsr),
        "psr": float(psr) if psr is not None else None,
        "observed_sharpe": float(sr_obs),
        "benchmark_sharpe": float(benchmark),
        "expected_max_sharpe": float(sr0),
        "n_trials": n_trials,
        "n_trials_total": n_trials_total,
        "inactive_trials": inactive,
        "n_periods": n_periods,
        "selected_trial": sel,
        "selected_trial_sharpe": float(sr_obs),
        "trial_sharpes": [float(s) for s in sharpes],
        "skew": float(skew),
        "kurtosis": float(kurt),
        "missing_cells": missing,
        "pass_95": bool(dsr >= 0.95),
    }


def _split_combination_rows(
    blocks: list[np.ndarray],
    combo: tuple[int, ...],
) -> tuple[np.ndarray, np.ndarray]:
    chosen = set(combo)
    is_rows = np.concatenate([blocks[i] for i in combo])
    oos_rows = np.concatenate([blocks[i] for i in range(len(blocks)) if i not in chosen])
    return is_rows, oos_rows


def pbo_cscv(
    trial_returns: np.ndarray,
    *,
    n_blocks: int = 8,
    max_combinations: int = 2000,
    seed: int = 0,
    metric: str = "mean",
) -> dict[str, Any]:
    """Probability of Backtest Overfitting via CSCV.

    ``trial_returns`` is a ``T x N`` matrix of periodic returns (rows are
    time periods, columns are trial configurations).  Rows are split into
    ``S`` contiguous blocks; all/sampled splits of ``S/2`` blocks are used as
    in-sample (IS), the complement as out-of-sample (OOS).  For each split the
    best IS trial is selected and its OOS rank among all trials is recorded;
    PBO is the fraction of splits where its OOS rank is at or below the median
    (rank <= N/2).  Also reports the mean OOS rank and mean logit.
    """
    arr = np.asarray(trial_returns, dtype=float)
    if arr.ndim == 1:
        arr = arr[:, None]
    if arr.ndim != 2:
        return {"pbo": None, "reason": "invalid_shape"}
    n_periods, n_trials_total = int(arr.shape[0]), int(arr.shape[1])
    if n_periods < 4 or n_trials_total < 2:
        return {
            "pbo": None,
            "reason": "insufficient_periods_or_trials",
            "n_periods": n_periods,
            "n_trials": n_trials_total,
        }
    active_cols = [
        j for j in range(n_trials_total)
        if np.any(np.abs(np.where(np.isfinite(arr[:, j]), arr[:, j], 0.0)) > 1e-15)
    ]
    n_trials = len(active_cols)
    inactive = int(n_trials_total - n_trials)
    if n_trials < 2:
        return {
            "pbo": None,
            "reason": "insufficient_active_trials",
            "n_periods": n_periods,
            "n_trials": n_trials,
            "n_trials_total": n_trials_total,
            "inactive_trials": inactive,
        }
    arr = arr[:, active_cols]
    clean = np.where(np.isfinite(arr), arr, 0.0)
    s = int(n_blocks)
    if s % 2 != 0:
        s -= 1
    s = min(s, n_periods)
    if s < 4:
        return {
            "pbo": None,
            "reason": "insufficient_blocks",
            "n_periods": n_periods,
            "n_trials": n_trials,
        }
    blocks = [np.asarray(b, dtype=int) for b in np.array_split(np.arange(n_periods), s)]
    all_combos = list(itertools.combinations(range(s), s // 2))
    total_combos = len(all_combos)
    if total_combos > int(max_combinations):
        rng = np.random.default_rng(int(seed))
        idx = np.sort(rng.choice(total_combos, size=int(max_combinations), replace=False))
        combos = [all_combos[int(i)] for i in idx]
    else:
        combos = all_combos

    ranks: list[float] = []
    logits: list[float] = []
    is_selected: list[int] = []
    overfit = 0
    for combo in combos:
        is_rows, oos_rows = _split_combination_rows(blocks, combo)
        if metric == "sharpe":
            is_perf = np.array([sharpe_ratio(clean[is_rows, j]) for j in range(n_trials)])
            oos_perf = np.array([sharpe_ratio(clean[oos_rows, j]) for j in range(n_trials)])
        else:
            is_perf = clean[is_rows].mean(axis=0)
            oos_perf = clean[oos_rows].mean(axis=0)
        best = int(np.argmax(is_perf))
        is_selected.append(best)
        # average rank, 1 = worst, N = best (ties share average rank)
        less = int(np.sum(oos_perf < oos_perf[best]))
        equal = int(np.sum(oos_perf == oos_perf[best]))
        rank = 1.0 + float(less) + max(equal - 1, 0) / 2.0
        ranks.append(rank)
        rank_pct = (rank - 1.0) / max(n_trials - 1, 1)
        if rank <= (n_trials / 2.0):
            overfit += 1
        # smoothed logit to avoid infinities at extremes
        prob = min(max(rank / (n_trials + 1.0), 1e-6), 1.0 - 1e-6)
        logits.append(float(math.log(prob / (1.0 - prob))))
    n_splits = len(combos)
    pbo = float(overfit / n_splits) if n_splits else None
    ranks_arr = np.array(ranks, dtype=float)
    logits_arr = np.array(logits, dtype=float)
    return {
        "pbo": pbo,
        "n_splits": int(n_splits),
        "n_blocks": int(s),
        "n_periods": n_periods,
        "n_trials": n_trials,
        "n_trials_total": n_trials_total,
        "inactive_trials": inactive,
        "total_combinations": int(total_combos),
        "metric": metric,
        "overfit_splits": int(overfit),
        "median_oos_rank": float(np.median(ranks_arr)) if len(ranks_arr) else None,
        "mean_oos_rank_pct": float(np.mean((ranks_arr - 1.0) / max(n_trials - 1, 1))) if len(ranks_arr) else None,
        "mean_logit": float(np.mean(logits_arr)) if len(logits_arr) else None,
        "selected_is_trial_counts": {
            str(k): int(np.sum(np.asarray(is_selected) == k))
            for k in sorted(set(is_selected))
        },
        "pass_50": bool(pbo is not None and pbo <= 0.5) if pbo is not None else None,
    }
