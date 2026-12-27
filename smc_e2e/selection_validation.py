"""Monthly rolling nested validation for non-frozen ``u_max/c_max`` selection.

Outer loop: every natural calendar month is an OOS test slice starting at T.
No future data may enter selection:

  * only rows whose signal timestamp is before ``T - exclude_recent_days``
    and whose label has matured (``outcome_close_ms < T - exclude_recent_days``)
    are eligible;
  * three overlapping lookback windows (relative to T) contribute additive
    sample weights:
      - window1: ``[T-32d, T-2d)``  weight 1.0
      - window2: ``[T-93d, T-33d)`` weight 0.5
      - window3: ``[T-730d, T-2d)`` weight 0.2
    (overlap is intentional: a row in window1 and window3 gets 1.2, etc.);
  * each calendar month inside the windows is split into IS (UTC day
    <= ``is_end_day``) and OOS (> ``is_end_day``);
  * ``u_max/c_max`` are selected on weighted IS rows only; OOS half-month rows
    are used solely for nested validation and DSR/PBO diagnostics;
  * the outer test month is never used for selection.

The protected ``gate_tuning`` config block remains untouched; these controls
live in ``selection_validation`` and are reported as diagnostics alongside the
existing Gatekeeper-verified run.
"""
from __future__ import annotations

import math
from typing import Any

import numpy as np
import pandas as pd

from .backtest.metrics import round_metrics
from .config import E2EConfig
from .evaluation.overfitting import deflated_sharpe_ratio, pbo_cscv
from .evaluation.walkforward import fold_for_ts
from .gate_tuning import gate_mask
from .types import DAY_MS

__all__ = [
    "window_definitions",
    "training_window_weights",
    "select_gate_monthly",
    "monthly_slice_metrics",
    "monthly_slice_summary",
]


def window_definitions(cfg: E2EConfig) -> list[dict[str, Any]]:
    sv = cfg.selection_validation
    return [
        {
            "name": "window1",
            "start_days": int(sv.window1_start_days),
            "end_days": int(sv.window1_end_days),
            "weight": float(sv.window1_weight),
            "lookback_days": int(sv.window1_start_days) - int(sv.window1_end_days),
        },
        {
            "name": "window2",
            "start_days": int(sv.window2_start_days),
            "end_days": int(sv.window2_end_days),
            "weight": float(sv.window2_weight),
            "lookback_days": int(sv.window2_start_days) - int(sv.window2_end_days),
        },
        {
            "name": "window3",
            "start_days": int(sv.window3_start_days),
            "end_days": int(sv.window3_end_days),
            "weight": float(sv.window3_weight),
            "lookback_days": int(sv.window3_start_days) - int(sv.window3_end_days),
        },
    ]


def training_window_weights(
    ts_ms: np.ndarray,
    T_ms: int,
    cfg: E2EConfig,
) -> tuple[np.ndarray, dict[str, np.ndarray]]:
    """Return additive sample weights and per-window masks for ``T_ms``.

    A window ``[start_days, end_days]`` is half-open on signal timestamps:
    ``T - start_days * DAY_MS <= ts < T - end_days * DAY_MS``.  Thus the
    recent ``exclude_recent_days`` (default 2) are excluded by construction.
    """
    sv = cfg.selection_validation
    t = np.asarray(ts_ms, dtype=np.int64)
    weights = np.zeros(len(t), dtype=float)
    memberships: dict[str, np.ndarray] = {}
    for idx, wdef in enumerate(window_definitions(cfg), start=1):
        start_bound = int(T_ms) - int(wdef["start_days"]) * DAY_MS
        end_bound = int(T_ms) - int(wdef["end_days"]) * DAY_MS
        mask = (t >= start_bound) & (t < end_bound)
        memberships[wdef["name"]] = mask
        if wdef["weight"] > 0:
            weights += np.where(mask, float(wdef["weight"]), 0.0)
    # enforce the global recent exclusion even if a window is misconfigured
    cutoff = int(T_ms) - int(sv.exclude_recent_days) * DAY_MS
    weights = np.where(t < cutoff, weights, 0.0)
    for key in memberships:
        memberships[key] = memberships[key] & (t < cutoff)
    return weights, memberships


def _weighted_stats(
    net_r: np.ndarray,
    win: np.ndarray,
    weights: np.ndarray,
) -> dict[str, float]:
    n = int(len(net_r))
    if n == 0:
        return {
            "trades": 0, "weight_sum": 0.0, "effective_n": 0.0,
            "weighted_net_expectancy": 0.0, "weighted_net_lcb": 0.0,
            "weighted_net_r_std": 0.0, "weighted_win_rate": 0.0,
            "net_r_sum": 0.0,
        }
    w = np.asarray(weights, dtype=float)
    w = np.where(np.isfinite(w) & (w > 0), w, 0.0)
    if not np.isfinite(net_r).all() or not np.isfinite(win).all():
        finite = np.isfinite(net_r) & np.isfinite(win) & (w > 0)
        net_r, win, w = net_r[finite], win[finite], w[finite]
        n = int(len(net_r))
    wsum = float(w.sum())
    if n == 0 or wsum <= 0.0:
        return {
            "trades": n, "weight_sum": 0.0, "effective_n": 0.0,
            "weighted_net_expectancy": 0.0, "weighted_net_lcb": 0.0,
            "weighted_net_r_std": 0.0, "weighted_win_rate": 0.0,
            "net_r_sum": 0.0,
        }
    mean = float(np.sum(w * net_r) / wsum)
    var = float(np.sum(w * (net_r - mean) ** 2) / wsum)
    std = math.sqrt(max(var, 0.0))
    # Kish effective sample size for weighted LCB (conservative vs raw count)
    n_eff = float(wsum * wsum / max(float(np.sum(w * w)), 1e-12))
    return {
        "trades": n,
        "weight_sum": wsum,
        "effective_n": n_eff,
        "weighted_net_expectancy": mean,
        "weighted_net_r_std": std,
        "weighted_win_rate": float(np.sum(w * win) / wsum),
        "net_r_sum": float(net_r.sum()),
    }


def _lcb(mean: float, std: float, n_eff: float, z: float) -> float:
    if n_eff <= 0:
        return 0.0
    return float(mean - float(z) * std / math.sqrt(max(n_eff, 1.0)))


def _max_drawdown(pnls: np.ndarray, initial_equity: float = 100000.0) -> tuple[float, float]:
    if len(pnls) == 0:
        return 0.0, 0.0
    eq = float(initial_equity) + np.cumsum(pnls)
    peak = np.maximum.accumulate(np.concatenate([[float(initial_equity)], eq]))
    dd = peak - np.concatenate([[float(initial_equity)], eq])
    max_dd = float(dd.max())
    max_dd_pct = float((dd / np.maximum(peak, 1e-9)).max())
    return max_dd, max_dd_pct


def _utc_day_of_month(ts_ms: np.ndarray) -> np.ndarray:
    # UTC day-of-month without pandas conversion overhead: epoch day -> civil
    # date using pandas Timestamp is fine for ~100k rows and vectorized.
    return pd.to_datetime(ts_ms, unit="ms", utc=True).day.to_numpy(dtype=int)


def _utc_month_key(ts_ms: np.ndarray) -> np.ndarray:
    return pd.to_datetime(ts_ms, unit="ms", utc=True).strftime("%Y-%m").to_numpy()


def _monthly_oos_trial_matrix(
    df: pd.DataFrame,
    oos_mask: np.ndarray,
    grid: list[tuple[float, float]],
    *,
    base_ok: np.ndarray,
    valid_net: np.ndarray,
) -> tuple[np.ndarray, list[str], list[tuple[float, float]]]:
    """Rows = OOS calendar months, columns = grid trials, values = mean net_r.

    Only OOS half-month rows inside the lookback windows are used (selection
    IS rows are never mixed into this diagnostic).  Months with no trial
    trades are filled with 0.0 so the matrix stays aligned; the caller reports
    the number of OOS months/trades.  Computed on the OOS subset only to keep
    per-fold validation fast.
    """
    if len(df) == 0 or not oos_mask.any():
        return np.zeros((0, len(grid)), dtype=float), [], grid
    sel_all = oos_mask & base_ok & valid_net
    if not sel_all.any():
        return np.zeros((0, len(grid)), dtype=float), [], grid
    ts = df["ts_ms"].to_numpy(dtype=np.int64)[sel_all]
    net_r = df["net_r"].to_numpy(dtype=float)[sel_all]
    u = pd.to_numeric(df["u"], errors="coerce").to_numpy(dtype=float)[sel_all]
    c = pd.to_numeric(df["c"], errors="coerce").to_numpy(dtype=float)[sel_all]
    u_ok = np.isfinite(u)
    c_ok = np.isfinite(c)
    month_keys = _utc_month_key(ts)
    months = sorted(set(month_keys.tolist()))
    month_idx = {m: i for i, m in enumerate(months)}
    row_month = np.array([month_idx[m] for m in month_keys], dtype=int)
    out = np.zeros((len(months), len(grid)), dtype=float)
    for ti, (u_max, c_max) in enumerate(grid):
        gm = u_ok & c_ok & (u <= float(u_max)) & (c < float(c_max))
        if not gm.any():
            continue
        for m_i in np.unique(row_month[gm]):
            vals = net_r[gm & (row_month == m_i)]
            if len(vals):
                out[int(m_i), ti] = float(np.mean(vals))
    return out, months, grid


def select_gate_monthly(
    df: pd.DataFrame,
    cfg: E2EConfig,
    T_ms: int,
    *,
    fold_index: int | None = None,
    base_mask: np.ndarray | None = None,
) -> dict[str, Any]:
    """Select ``(u_max,c_max)`` with monthly nested IS/OOS lookback windows.

    ``df`` is the candidate matrix; ``T_ms`` is the outer natural-month test
    slice start.  Filtering uses only timestamps/labels strictly before
    ``T_ms - exclude_recent_days``; test-month rows cannot influence selection.
    """
    sv = cfg.selection_validation
    gt = cfg.gate_tuning
    defaults = {"u_max": float(cfg.strategy.u_max), "c_max": float(cfg.strategy.c_max)}
    grid = [(float(u), float(c)) for u in gt.u_max_grid for c in gt.c_max_grid]
    empty_window_stats = {
        "windows": [
            {
                **w,
                "rows": 0,
                "weight_sum": 0.0,
                "is_rows": 0,
                "oos_rows": 0,
            }
            for w in window_definitions(cfg)
        ],
        "effective_train_start_ms": None,
        "window3_full_coverage": False,
    }
    if df is None or len(df) == 0:
        return {
            "fold": fold_index,
            "u_max": defaults["u_max"],
            "c_max": defaults["c_max"],
            "reason": "no_rows",
            "trades": 0,
            "net_expectancy": 0.0,
            "net_lcb": 0.0,
            "win_rate": 0.0,
            "objective": None,
            "grid_rows": [],
            "selection_split": "monthly_nested_is",
            "window_stats": empty_window_stats,
            "nested_oos": None,
            "dsr": None,
            "pbo": None,
            "nested_trial_means": [],
        }
    ts = df["ts_ms"].to_numpy(dtype=np.int64)
    net_r = df["net_r"].to_numpy(dtype=float)
    net_pnl = df["net_pnl"].to_numpy(dtype=float) if "net_pnl" in df.columns else net_r
    win = df["win"].to_numpy(dtype=float)
    valid_net = np.isfinite(net_r) & np.isfinite(win)
    if base_mask is None:
        base_mask = np.ones(len(df), dtype=bool)
        for col in ("filled", "valid", "features_complete", "funding_complete"):
            if col in df.columns:
                base_mask &= df[col].astype(bool).to_numpy()
    base_ok = np.asarray(base_mask, dtype=bool) & valid_net
    cutoff = int(T_ms) - int(sv.exclude_recent_days) * DAY_MS
    if "outcome_close_ms" in df.columns:
        outcome = pd.to_numeric(df["outcome_close_ms"], errors="coerce").to_numpy(dtype=float)
        matured = np.isfinite(outcome) & (outcome < cutoff)
    else:
        # fail closed: cannot verify label maturity -> no selection rows
        matured = np.zeros(len(df), dtype=bool)
    weights, memberships = training_window_weights(ts, int(T_ms), cfg)
    in_window = weights > 0.0
    eligible = base_ok & matured & in_window
    days = _utc_day_of_month(ts) if len(ts) else np.zeros(0, dtype=int)
    is_mask = eligible & (days <= int(sv.is_end_day))
    oos_mask = eligible & (days > int(sv.is_end_day))
    eligible_ts = ts[eligible]
    effective_start = int(eligible_ts.min()) if len(eligible_ts) else None
    w3_start = int(T_ms) - int(sv.window3_start_days) * DAY_MS
    # Data coverage check: if the candidate matrix begins after the requested
    # T-730d start, window3 is truncated by available history (early slices).
    min_data_ts = int(ts.min()) if len(ts) else None
    window3_full = bool(min_data_ts is not None and min_data_ts <= w3_start)
    # Effective training start after union of windows; record if window3 is
    # truncated by available data (early slices).
    win_rows: list[dict[str, Any]] = []
    for w in window_definitions(cfg):
        m = memberships[w["name"]]
        em = m & eligible
        win_rows.append({
            **w,
            "rows": int(em.sum()),
            "weight_sum": float(weights[em].sum()) if len(em) else 0.0,
            "is_rows": int((em & is_mask).sum()),
            "oos_rows": int((em & oos_mask).sum()),
        })
    window_stats = {
        "windows": win_rows,
        "effective_train_start_ms": effective_start,
        "window3_start_ms": w3_start,
        "window3_effective_start_ms": max(w3_start, min_data_ts) if min_data_ts is not None else None,
        "window3_full_coverage": window3_full,
        "min_available_ts_ms": min_data_ts,
        "exclude_recent_days": int(sv.exclude_recent_days),
        "selection_cutoff_ms": cutoff,
    }

    if not eligible.any():
        return {
            "fold": fold_index,
            "u_max": defaults["u_max"],
            "c_max": defaults["c_max"],
            "reason": "no_eligible_rows_before_cutoff",
            "trades": 0,
            "net_expectancy": 0.0,
            "net_lcb": 0.0,
            "win_rate": 0.0,
            "objective": None,
            "grid_rows": [],
            "selection_split": "monthly_nested_is",
            "window_stats": window_stats,
            "nested_oos": None,
            "dsr": None,
            "pbo": None,
            "nested_trial_means": [],
        }

    grid_rows: list[dict[str, Any]] = []
    eligible_rows: list[tuple[int, dict[str, Any]]] = []
    u_arr = pd.to_numeric(df["u"], errors="coerce").to_numpy(dtype=float)
    c_arr = pd.to_numeric(df["c"], errors="coerce").to_numpy(dtype=float)
    u_ok = np.isfinite(u_arr)
    c_ok = np.isfinite(c_arr)
    for ti, (u_max, c_max) in enumerate(grid):
        gm = u_ok & c_ok & (u_arr <= float(u_max)) & (c_arr < float(c_max))
        is_sel = is_mask & gm
        oos_sel = oos_mask & gm
        ist = _weighted_stats(net_r[is_sel], win[is_sel], weights[is_sel])
        ost = _weighted_stats(net_r[oos_sel], win[oos_sel], weights[oos_sel])
        is_lcb = _lcb(ist["weighted_net_expectancy"], ist["weighted_net_r_std"], ist["effective_n"], gt.lcb_z)
        oos_lcb = _lcb(ost["weighted_net_expectancy"], ost["weighted_net_r_std"], ost["effective_n"], gt.lcb_z)
        # Raw OOS metrics (net PnL after fees/funding and win rate)
        oos_pnl_all = net_pnl[oos_sel]
        oos_ts_all = ts[oos_sel]
        finite_pnl = np.isfinite(oos_pnl_all)
        oos_pnl = oos_pnl_all[finite_pnl]
        oos_ts = oos_ts_all[finite_pnl]
        if len(oos_ts) > 1:
            order = np.argsort(oos_ts, kind="mergesort")
            oos_pnl = oos_pnl[order]
        oos_dd, oos_dd_pct = _max_drawdown(oos_pnl, initial_equity=cfg.risk.initial_equity)
        row = {
            "fold": fold_index,
            "u_max": float(u_max),
            "c_max": float(c_max),
            "trades": int(ist["trades"]),
            "net_expectancy": float(ist["weighted_net_expectancy"]),
            "net_r_sum": float(ist["net_r_sum"]),
            "net_r_std": float(ist["weighted_net_r_std"]),
            "net_lcb": float(is_lcb),
            "win_rate": float(ist["weighted_win_rate"]),
            "eligible": bool(int(ist["trades"]) >= int(gt.min_trades) and ist["weight_sum"] > 0),
            "is_trades": int(ist["trades"]),
            "is_weight_sum": float(ist["weight_sum"]),
            "is_effective_n": float(ist["effective_n"]),
            "is_net_expectancy": float(ist["weighted_net_expectancy"]),
            "is_net_lcb": float(is_lcb),
            "is_win_rate": float(ist["weighted_win_rate"]),
            "oos_trades": int(ost["trades"]),
            "oos_weight_sum": float(ost["weight_sum"]),
            "oos_effective_n": float(ost["effective_n"]),
            "oos_net_expectancy": float(ost["weighted_net_expectancy"]),
            "oos_net_pnl": float(np.sum(oos_pnl)) if len(oos_pnl) else 0.0,
            "oos_win_rate": float(ost["weighted_win_rate"]),
            "oos_net_lcb": float(oos_lcb),
            "oos_max_drawdown": float(oos_dd),
            "oos_max_drawdown_pct": float(oos_dd_pct),
        }
        grid_rows.append(row)
        if row["eligible"]:
            eligible_rows.append((ti, row))

    nested_trial_means = [float(r["oos_net_expectancy"]) for r in grid_rows]
    oos_matrix, months, _ = _monthly_oos_trial_matrix(
        df, oos_mask, grid, base_ok=base_ok, valid_net=valid_net,
    )
    if len(oos_matrix) and len(grid):
        if eligible_rows:
            best_idx = max(
                eligible_rows,
                key=lambda item: (
                    item[1]["is_net_lcb" if gt.objective == "net_lcb" else "is_net_expectancy"],
                    -item[1]["u_max"],
                    -item[1]["c_max"],
                    item[1]["trades"],
                ),
            )[0]
        else:
            best_idx = None
        dsr = deflated_sharpe_ratio(
            oos_matrix,
            selected_trial=best_idx,
        )
        pbo = pbo_cscv(
            oos_matrix,
            n_blocks=int(sv.pbo_blocks),
            max_combinations=int(sv.pbo_max_combinations),
            seed=int(sv.seed) + int(fold_index or 0),
        )
    else:
        dsr = {"dsr": None, "reason": "no_oos_matrix"} if not len(oos_matrix) else None
        pbo = {"pbo": None, "reason": "no_oos_matrix"} if not len(oos_matrix) else None
        best_idx = None

    if not eligible_rows:
        selected = {
            "fold": fold_index,
            "u_max": defaults["u_max"],
            "c_max": defaults["c_max"],
            "reason": f"insufficient_is_trades(min={int(gt.min_trades)})",
            "trades": 0,
            "net_expectancy": 0.0,
            "net_lcb": 0.0,
            "win_rate": 0.0,
            "objective": None,
        }
        selected_row = None
    else:
        metric_key = "net_lcb" if gt.objective == "net_lcb" else "net_expectancy"
        idx, best = max(
            eligible_rows,
            key=lambda item: (
                item[1][metric_key],
                -item[1]["u_max"],
                -item[1]["c_max"],
                item[1]["trades"],
            ),
        )
        selected = {
            "fold": fold_index,
            "u_max": float(best["u_max"]),
            "c_max": float(best["c_max"]),
            "reason": "selected",
            "trades": int(best["trades"]),
            "net_expectancy": float(best["net_expectancy"]),
            "net_lcb": float(best["net_lcb"]),
            "win_rate": float(best["win_rate"]),
            "objective": float(best[metric_key]),
        }
        selected_row = best
    nested_oos = None
    if selected_row is not None:
        nested_oos = {
            "trades": int(selected_row["oos_trades"]),
            "weight_sum": float(selected_row["oos_weight_sum"]),
            "effective_n": float(selected_row["oos_effective_n"]),
            "net_expectancy": float(selected_row["oos_net_expectancy"]),
            "net_pnl": float(selected_row["oos_net_pnl"]),
            "win_rate": float(selected_row["oos_win_rate"]),
            "net_lcb": float(selected_row["oos_net_lcb"]),
            "max_drawdown": float(selected_row["oos_max_drawdown"]),
            "max_drawdown_pct": float(selected_row["oos_max_drawdown_pct"]),
            "n_oos_months": int(len(months)),
        }
    return {
        **selected,
        "grid_rows": grid_rows,
        "selection_split": "monthly_nested_is",
        "method": "monthly_weighted_lookback_nested_is_oos",
        "objective": selected.get("objective"),
        "window_stats": window_stats,
        "nested_oos": nested_oos,
        "dsr": dsr,
        "pbo": pbo,
        "nested_trial_means": nested_trial_means,
        "n_is_rows": int(is_mask.sum()),
        "n_oos_rows": int(oos_mask.sum()),
        "is_weight_sum": float(weights[is_mask].sum()) if len(weights) else 0.0,
        "oos_weight_sum": float(weights[oos_mask].sum()) if len(weights) else 0.0,
    }


def monthly_slice_metrics(
    rounds: list[dict],
    folds: list[Any],
    *,
    initial_equity: float = 100000.0,
) -> dict[str, Any]:
    """Rolling natural-month slice metrics: net PnL, win rate, max drawdown."""
    rows: list[dict[str, Any]] = []
    by_fold: dict[int, list[dict]] = {}
    for r in rounds:
        fid = r.get("fold")
        if fid is None or int(fid) < 0:
            fid = fold_for_ts(folds, int(r.get("entry_ts_ms", r.get("signal_ts_ms", 0))))
        if int(fid) < 0:
            continue
        by_fold.setdefault(int(fid), []).append(r)
    for f in folds:
        rr = by_fold.get(int(f.index), [])
        m = round_metrics(rr, initial_equity=initial_equity)
        rows.append({
            "fold": int(f.index),
            "slice_month": str(f.label).split("..")[0],
            "test_start_utc": _iso_utc(f.test_start_ms),
            "test_end_utc": _iso_utc(f.test_end_ms),
            "trades": int(m["trades"]),
            "wins": int(m["wins"]),
            "win_rate": float(m["win_rate"]),
            "gross_pnl": float(m["gross_pnl"]),
            "fees": float(m["fees"]),
            "funding": float(m["funding"]),
            "net_pnl": float(m["net_pnl"]),
            "net_expectancy": float(m["net_expectancy"]),
            "max_drawdown": float(m["max_drawdown"]),
            "max_drawdown_pct": float(m["max_drawdown_pct"]),
        })
    return {"slices": rows, "summary": monthly_slice_summary(rows, rounds, initial_equity)}


def monthly_slice_summary(
    slices: list[dict[str, Any]],
    rounds: list[dict],
    initial_equity: float = 100000.0,
) -> dict[str, Any]:
    active = [s for s in slices if int(s.get("trades", 0)) > 0]
    positive = [s for s in active if float(s.get("net_pnl", 0.0)) > 0]
    net_total = float(sum(float(s.get("net_pnl", 0.0)) for s in slices))
    overall = round_metrics(rounds, initial_equity=initial_equity)
    worst = min(active, key=lambda s: float(s["net_pnl"])) if active else None
    best = max(active, key=lambda s: float(s["net_pnl"])) if active else None
    return {
        "months": len(slices),
        "active_months": len(active),
        "positive_months": len(positive),
        "positive_month_ratio": float(len(positive) / len(active)) if active else 0.0,
        "net_pnl_sum": net_total,
        "avg_month_win_rate": float(np.mean([float(s["win_rate"]) for s in active])) if active else 0.0,
        "worst_month_net_pnl": float(worst["net_pnl"]) if worst else 0.0,
        "worst_month": worst["slice_month"] if worst else None,
        "best_month_net_pnl": float(best["net_pnl"]) if best else 0.0,
        "best_month": best["slice_month"] if best else None,
        "overall_net_pnl": float(overall["net_pnl"]),
        "overall_max_drawdown": float(overall["max_drawdown"]),
        "overall_max_drawdown_pct": float(overall["max_drawdown_pct"]),
    }


def _iso_utc(ts_ms: int) -> str:
    from datetime import datetime, timezone

    return datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc).isoformat()
