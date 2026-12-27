"""Round-level trading metrics, block-bootstrap LCB, gates and attribution."""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Any, Iterable, Sequence

import numpy as np

from ..types import DAY_MS

__all__ = [
    "wilson_lower",
    "bootstrap_lcb",
    "bootstrap_month_lcb",
    "round_metrics",
    "gate_verdict",
    "attribution",
]

try:  # optional t critical value
    from scipy import stats as _scipy_stats  # type: ignore
except Exception:  # pragma: no cover - scipy is present in the research env
    _scipy_stats = None


def wilson_lower(wins: int, n: int, z: float = 1.96) -> float:
    if n <= 0:
        return 0.0
    phat = wins / n
    denom = 1.0 + z * z / n
    centre = phat + z * z / (2.0 * n)
    margin = z * math.sqrt((phat * (1.0 - phat) + z * z / (4.0 * n)) / n)
    return max(0.0, (centre - margin) / denom)


def bootstrap_lcb(
    pnls: Sequence[float] | Iterable[float],
    block: int = 5,
    n_boot: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
) -> float:
    """Block-bootstrap lower confidence bound for the mean of ``pnls``.

    Resamples contiguous blocks of length ``block`` (clipped to n) and returns
    the ``alpha`` quantile of the bootstrapped means.  Deterministic given seed.
    """
    x = np.asarray(list(pnls), dtype=float)
    n = int(len(x))
    if n == 0:
        return 0.0
    if n == 1 or not np.isfinite(x).all():
        return float(np.nanmean(x)) if np.isfinite(x).any() else 0.0
    blk = max(1, min(int(block), n))
    rng = np.random.default_rng(int(seed))
    n_blocks = int(math.ceil(n / blk))
    means = np.empty(int(n_boot), dtype=float)
    starts_max = n - blk + 1
    for b in range(int(n_boot)):
        starts = rng.integers(0, starts_max, size=n_blocks)
        idx = (starts[:, None] + np.arange(blk)[None, :]).ravel()[:n]
        means[b] = float(x[idx].mean())
    return float(np.quantile(means, float(alpha)))


def _truthy_sum(rounds: list[dict], key: str) -> float:
    return float(sum(float(r.get(key, 0.0) or 0.0) for r in rounds))


def bootstrap_month_lcb(
    rounds: list[dict],
    n_boot: int = 1000,
    seed: int = 0,
    alpha: float = 0.05,
) -> float:
    """Month-cluster bootstrap lower bound for mean net PnL per trade.

    Resamples exit months (UTC) with replacement, keeping all trades within a
    sampled month together.  Falls back to the trade-block bootstrap when there
    are fewer than two months or timestamps are missing.
    """
    net = [float(r.get("net_pnl", 0.0)) for r in rounds]
    if not net:
        return 0.0
    if not all("exit_ts_ms" in r and r.get("exit_ts_ms") for r in rounds):
        return bootstrap_lcb(net, block=5, n_boot=n_boot, seed=seed, alpha=alpha)
    groups: dict[int, list[float]] = defaultdict(list)
    for r in rounds:
        month = int(r["exit_ts_ms"]) // (30 * DAY_MS)
        groups[month].append(float(r.get("net_pnl", 0.0)))
    months = list(groups.values())
    if len(months) < 2:
        return bootstrap_lcb(net, block=5, n_boot=n_boot, seed=seed, alpha=alpha)
    rng = np.random.default_rng(int(seed))
    means = np.empty(int(n_boot), dtype=float)
    m = len(months)
    for b in range(int(n_boot)):
        idx = rng.integers(0, m, size=m)
        pooled = [v for i in idx for v in months[i]]
        means[b] = float(np.mean(pooled)) if pooled else 0.0
    return float(np.quantile(means, float(alpha)))


def round_metrics(rounds: list[dict], initial_equity: float = 100000.0) -> dict[str, Any]:
    n = len(rounds)
    if n == 0:
        return {
            "trades": 0, "wins": 0, "win_rate": 0.0, "win_rate_wilson_lb": 0.0,
            "gross_pnl": 0.0, "fees": 0.0, "funding": 0.0, "net_pnl": 0.0,
            "net_expectancy": 0.0, "net_expectancy_lcb": 0.0,
            "net_expectancy_wilson_lb": 0.0, "bootstrap_net_lcb": 0.0,
            "bootstrap_month_lcb": 0.0,
            "profit_factor": 0.0, "max_drawdown": 0.0, "max_drawdown_pct": 0.0,
            "total_return_pct": 0.0, "final_equity": float(initial_equity),
            "avg_win": 0.0, "avg_loss": 0.0, "payoff": 0.0,
            "max_consec_losses": 0, "sharpe": 0.0, "calmar": 0.0,
            "right_tail_share": 0.0, "avg_r": 0.0,
        }
    net = np.array([float(r.get("net_pnl", 0.0)) for r in rounds], dtype=float)
    gross = np.array([float(r.get("gross_pnl", 0.0)) for r in rounds], dtype=float)
    fees = np.array([float(r.get("fees", 0.0)) for r in rounds], dtype=float)
    funding = np.array([float(r.get("funding", 0.0)) for r in rounds], dtype=float)
    rnet = np.array([float(r.get("r_net", 0.0)) for r in rounds], dtype=float)
    wins_mask = net > 0
    nw = int(wins_mask.sum())
    wr = nw / n

    eq = float(initial_equity) + np.cumsum(net)
    peak = np.maximum.accumulate(np.concatenate([[float(initial_equity)], eq]))
    dd = peak - np.concatenate([[float(initial_equity)], eq])
    max_dd = float(dd.max())
    max_dd_pct = float((dd / np.maximum(peak, 1e-9)).max())
    pos_sum = float(net[net > 0].sum())
    neg_sum = float(-net[net < 0].sum())
    pf = pos_sum / neg_sum if neg_sum > 0 else (float("inf") if pos_sum > 0 else 0.0)

    pos_vals = np.sort(net[net > 0])[::-1]
    k = max(1, int(math.ceil(0.1 * len(pos_vals)))) if len(pos_vals) else 0
    right_tail = float(pos_vals[:k].sum() / pos_vals.sum()) if k and pos_vals.sum() > 0 else 0.0

    mcl = cur = 0
    for w in wins_mask:
        if not w:
            cur += 1
            mcl = max(mcl, cur)
        else:
            cur = 0

    mean_net = float(net.mean())
    sd_net = float(net.std(ddof=1)) if n > 1 else 0.0
    se = sd_net / math.sqrt(n) if n > 0 else 0.0
    if n > 1 and _scipy_stats is not None:
        tcrit = float(_scipy_stats.t.ppf(0.975, n - 1))
    else:
        tcrit = 1.96
    lcb = mean_net - tcrit * se
    boot_lcb = bootstrap_lcb(net.tolist(), block=5, n_boot=1000, seed=0)
    month_lcb = bootstrap_month_lcb(rounds, n_boot=1000, seed=0)

    # daily-realized Sharpe (annualized by 365) from exit timestamps
    sharpe = 0.0
    if all("exit_ts_ms" in r and r.get("exit_ts_ms") for r in rounds):
        daily: dict[int, float] = defaultdict(float)
        for r in rounds:
            daily[int(r["exit_ts_ms"]) // DAY_MS] += float(r.get("net_pnl", 0.0))
        days = np.array([daily[d] for d in sorted(daily)], dtype=float)
        if len(days) > 2:
            rets = days / max(float(initial_equity), 1e-9)
            s = float(rets.std(ddof=1))
            if s > 1e-15:
                sharpe = float(rets.mean() / s * math.sqrt(365.0))

    tr_pct = (eq[-1] / float(initial_equity) - 1.0) * 100.0
    calmar = (tr_pct / 100.0) / max_dd_pct if max_dd_pct > 1e-12 else 0.0
    avg_win = float(net[wins_mask].mean()) if nw else 0.0
    avg_loss = float(net[~wins_mask].mean()) if n - nw else 0.0
    payoff = (avg_win / abs(avg_loss)) if avg_loss < 0 else 0.0

    return {
        "trades": int(n),
        "wins": int(nw),
        "win_rate": float(wr),
        "win_rate_wilson_lb": float(wilson_lower(nw, n)),
        "gross_pnl": float(gross.sum()),
        "fees": float(fees.sum()),
        "funding": float(funding.sum()),
        "net_pnl": float(net.sum()),
        "net_expectancy": float(mean_net),
        "net_expectancy_lcb": float(lcb),
        "net_expectancy_wilson_lb": float(mean_net - 1.96 * se),
        "bootstrap_net_lcb": float(boot_lcb),
        "bootstrap_month_lcb": float(month_lcb),
        "profit_factor": float(pf),
        "max_drawdown": max_dd,
        "max_drawdown_pct": max_dd_pct,
        "total_return_pct": float(tr_pct),
        "final_equity": float(eq[-1]),
        "avg_win": avg_win,
        "avg_loss": avg_loss,
        "payoff": float(payoff),
        "max_consec_losses": int(mcl),
        "sharpe": float(sharpe),
        "calmar": float(calmar),
        "right_tail_share": right_tail,
        "avg_r": float(rnet.mean()),
    }


def gate_verdict(metrics: dict[str, Any], gate_cfg: Any, fold_stats: dict[str, Any] | None = None) -> dict[str, Any]:
    """Fail-closed research verdict on locked OOS (net EV primary, WR diagnostic)."""
    m = metrics
    checks: dict[str, bool] = {}
    details: dict[str, Any] = {}
    checks["min_oos_trades"] = bool(m.get("trades", 0) >= int(gate_cfg.min_oos_trades))
    details["min_oos_trades"] = {"value": m.get("trades", 0), "threshold": int(gate_cfg.min_oos_trades)}

    ev_ok = float(m.get("net_expectancy", 0.0)) > float(gate_cfg.min_net_expectancy)
    if gate_cfg.require_positive_net:
        ev_ok = ev_ok and float(m.get("net_pnl", 0.0)) > 0.0
    checks["net_expectancy_positive"] = bool(ev_ok)
    details["net_expectancy_positive"] = {
        "value": m.get("net_expectancy", 0.0), "threshold": float(gate_cfg.min_net_expectancy),
        "net_pnl": m.get("net_pnl", 0.0),
    }

    checks["profit_factor"] = bool(float(m.get("profit_factor", 0.0)) >= float(gate_cfg.min_profit_factor))
    details["profit_factor"] = {"value": m.get("profit_factor", 0.0), "threshold": float(gate_cfg.min_profit_factor)}

    checks["max_drawdown_pct"] = bool(float(m.get("max_drawdown_pct", 1.0)) <= float(gate_cfg.max_drawdown_pct))
    details["max_drawdown_pct"] = {"value": m.get("max_drawdown_pct", 0.0), "threshold": float(gate_cfg.max_drawdown_pct)}

    checks["bootstrap_net_lcb"] = bool(float(m.get("bootstrap_net_lcb", 0.0)) > float(gate_cfg.min_bootstrap_lcb))
    details["bootstrap_net_lcb"] = {"value": m.get("bootstrap_net_lcb", 0.0), "threshold": float(gate_cfg.min_bootstrap_lcb)}

    min_month = float(getattr(gate_cfg, "min_month_cluster_lcb", 0.0))
    checks["bootstrap_month_lcb"] = bool(float(m.get("bootstrap_month_lcb", 0.0)) > min_month)
    details["bootstrap_month_lcb"] = {"value": m.get("bootstrap_month_lcb", 0.0), "threshold": min_month}

    min_sharpe = float(getattr(gate_cfg, "min_sharpe", 0.0))
    checks["sharpe"] = bool(float(m.get("sharpe", 0.0)) >= min_sharpe)
    details["sharpe"] = {"value": m.get("sharpe", 0.0), "threshold": min_sharpe}

    require_funding = bool(getattr(gate_cfg, "require_funding_coverage", True))
    if fold_stats is None:
        checks["positive_fold_ratio"] = False
        details["positive_fold_ratio"] = {"value": None, "threshold": float(gate_cfg.min_positive_fold_ratio),
                                          "error": "fold_stats missing"}
        if require_funding:
            checks["funding_complete"] = False
            details["funding_complete"] = {"value": None, "threshold": 0, "error": "fold_stats missing"}
    else:
        pfr = float(fold_stats.get("positive_fold_ratio", 0.0))
        checks["positive_fold_ratio"] = bool(pfr >= float(gate_cfg.min_positive_fold_ratio))
        details["positive_fold_ratio"] = {"value": pfr, "threshold": float(gate_cfg.min_positive_fold_ratio)}
        if require_funding:
            inc = fold_stats.get("funding_incomplete_rounds")
            if inc is None:
                checks["funding_complete"] = False
                details["funding_complete"] = {"value": None, "threshold": 0, "error": "funding_incomplete_rounds missing"}
            else:
                checks["funding_complete"] = bool(int(inc) == 0)
                details["funding_complete"] = {"value": int(inc), "threshold": 0}

    failed = [k for k, v in checks.items() if not v]
    return {"pass": bool(all(checks.values())), "checks": checks, "failed_checks": failed, "details": details}


def _slice_metrics(rounds: list[dict], initial_equity: float) -> dict[str, Any]:
    n = len(rounds)
    if n == 0:
        return {"trades": 0, "win_rate": 0.0, "gross_pnl": 0.0, "fees": 0.0, "funding": 0.0,
                "net_pnl": 0.0, "net_expectancy": 0.0}
    net = np.array([float(r.get("net_pnl", 0.0)) for r in rounds], dtype=float)
    return {
        "trades": int(n),
        "win_rate": float((net > 0).mean()),
        "gross_pnl": float(sum(float(r.get("gross_pnl", 0.0)) for r in rounds)),
        "fees": float(sum(float(r.get("fees", 0.0)) for r in rounds)),
        "funding": float(sum(float(r.get("funding", 0.0)) for r in rounds)),
        "net_pnl": float(net.sum()),
        "net_expectancy": float(net.mean()),
    }


def attribution(rounds: list[dict], initial_equity: float = 100000.0) -> dict[str, Any]:
    """Break down rounds by symbol, direction, exit reason and exit month (UTC)."""
    out: dict[str, Any] = {"by_symbol": {}, "by_direction": {}, "by_exit_reason": {}, "by_month": {}}
    groups = {"by_symbol": defaultdict(list), "by_direction": defaultdict(list),
              "by_exit_reason": defaultdict(list), "by_month": defaultdict(list)}
    for r in rounds:
        groups["by_symbol"][str(r.get("symbol", "?"))].append(r)
        groups["by_direction"][str(r.get("direction", "?"))].append(r)
        groups["by_exit_reason"][str(r.get("outcome", "?"))].append(r)
        ts = r.get("exit_ts_ms")
        if ts:
            import pandas as pd
            month = pd.to_datetime(int(ts), unit="ms", utc=True).strftime("%Y-%m")
            groups["by_month"][month].append(r)
    for key, g in groups.items():
        out[key] = {k: _slice_metrics(v, initial_equity) for k, v in sorted(g.items())}
    return out
