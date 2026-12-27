"""Bybit instrument specs, sizing helpers and the portfolio risk engine.

Specs / fees verified against Bybit V5 ``/v5/market/instruments-info`` on
2026-12-26 (BTCUSDT / ETHUSDT / BNBUSDT linear perpetuals, USDT-settled;
maker 2.0 bps / taker 5.5 bps per side).
"""
from __future__ import annotations

import math
from typing import Any

from ..config import E2EConfig
from ..types import DAY_MS

__all__ = [
    "BYBIT_SPECS",
    "MAKER_FEE_RATE",
    "TAKER_FEE_RATE",
    "floor_to_step",
    "round_price",
    "split_exit_qty",
    "calc_order_qty",
    "RiskEngine",
]

MAKER_FEE_RATE = 0.0002
TAKER_FEE_RATE = 0.00055

BYBIT_SPECS: dict[str, dict[str, Any]] = {
    "BTCUSDT": {
        "base": "BTC", "quote": "USDT",
        "price_precision": 1, "price_increment": 0.1,
        "size_precision": 3, "size_increment": 0.001,
        "min_qty": 0.001, "min_notional": 5.0, "max_qty": 1500.0,
    },
    "ETHUSDT": {
        "base": "ETH", "quote": "USDT",
        "price_precision": 2, "price_increment": 0.01,
        "size_precision": 2, "size_increment": 0.01,
        "min_qty": 0.01, "min_notional": 5.0, "max_qty": 10000.0,
    },
    "BNBUSDT": {
        "base": "BNB", "quote": "USDT",
        "price_precision": 2, "price_increment": 0.01,
        "size_precision": 2, "size_increment": 0.01,
        "min_qty": 0.01, "min_notional": 5.0, "max_qty": 940.0,
    },
}


def floor_to_step(qty: float, step: float) -> float:
    if step <= 0:
        return float(qty)
    return math.floor(float(qty) / float(step) + 1e-12) * float(step)


def round_price(px: float, spec: dict[str, Any]) -> float:
    inc = float(spec["price_increment"])
    prec = int(spec["price_precision"])
    if inc <= 0:
        return round(float(px), prec)
    return round(round(float(px) / inc) * inc, prec)


def split_exit_qty(qty: float, spec: dict[str, Any], tp1_fraction: float) -> tuple[float, float]:
    """Split a step-aligned base quantity into TP1 / TP2 legs."""
    step = float(spec["size_increment"])
    min_q = float(spec["min_qty"])
    q = floor_to_step(qty, step)
    if q < min_q - 1e-12:
        return 0.0, 0.0
    if q <= min_q + 1e-12:
        return round(q, 10), 0.0
    tp1 = floor_to_step(q * float(tp1_fraction), step)
    if tp1 < min_q - 1e-12:
        tp1 = min_q
    tp2 = round((q - tp1) / step) * step if step > 0 else q - tp1
    if tp2 < min_q - 1e-12:
        if q - min_q >= min_q - 1e-12:
            tp1 = round((q - min_q) / step) * step if step > 0 else q - min_q
            tp2 = round((q - tp1) / step) * step if step > 0 else q - tp1
        else:
            tp1, tp2 = q, 0.0
    tp1 = min(tp1, q)
    tp2 = max(0.0, min(tp2, q - tp1))
    return round(tp1, 10), round(tp2, 10)


def calc_order_qty(
    free_usdt: float,
    close: float,
    sl_dist: float,
    risk_cfg: Any,
    spec: dict[str, Any],
    max_contracts: float | None = None,
) -> float:
    """USDT risk-budget -> base-asset quantity for a Bybit linear perpetual.

    qty = floor_to_step(min(risk_budget / sl_dist, margin_budget * leverage / close, max_qty))
    Returns 0.0 when below ``min_qty`` or ``min_notional`` (skip the trade).
    """
    if free_usdt <= 0 or close <= 0 or sl_dist <= 0:
        return 0.0
    risk_budget = float(free_usdt) * float(risk_cfg.risk_pct)
    qty_risk = risk_budget / float(sl_dist)
    qty_margin = float(free_usdt) * float(risk_cfg.pool_margin) * float(risk_cfg.leverage) / float(close)
    cap = float(spec["max_qty"])
    if max_contracts is not None and max_contracts > 0:
        cap = min(cap, float(max_contracts))
    raw = min(qty_risk, qty_margin, cap)
    step = float(spec["size_increment"])
    qty = floor_to_step(raw, step)
    qty = round(qty, int(spec["size_precision"]))
    if qty < float(spec["min_qty"]) - 1e-12:
        return 0.0
    if qty * float(close) < float(spec["min_notional"]) - 1e-9:
        return 0.0
    return qty


class RiskEngine:
    """Deterministic portfolio risk state: cooldown, loss streak, daily loss, kill switch."""

    def __init__(self, cfg: E2EConfig):
        self.cfg = cfg
        self.risk = cfg.risk
        self.symbols = list(cfg.universe.symbols)
        self.cooldown_until_idx: dict[str, int] = {s: -1 for s in self.symbols}
        self.consec_losses: dict[str, int] = {s: 0 for s in self.symbols}
        self.peak_equity = float(self.risk.initial_equity)
        self.day_key: int | None = None
        self.day_start_equity = float(self.risk.initial_equity)
        self.day_realized = 0.0
        self.day_halt = False
        self.halted = False
        self.halt_reason = ""
        self.total_realized = 0.0
        self.n_rounds = 0

    # ---- per-bar mark-to-market checks ----
    def on_bar(self, bar_idx: int, ts_ms: int, equity: float) -> None:
        day = int(ts_ms) // DAY_MS
        if day != self.day_key:
            self.day_key = day
            self.day_start_equity = float(equity)
            self.day_realized = 0.0
            self.day_halt = False
        eq = float(equity)
        if eq > self.peak_equity:
            self.peak_equity = eq
        if bool(getattr(self.risk, "enable_kill_switch", False)) and self.peak_equity > 0 and not self.halted:
            dd = (self.peak_equity - eq) / self.peak_equity
            if dd >= float(self.risk.kill_switch_drawdown_pct):
                self.halted = True
                self.halt_reason = "kill_switch_drawdown"
        if (
            bool(getattr(self.risk, "enable_daily_loss_limit", False))
            and not self.day_halt
            and self.day_start_equity > 0
            and self.day_realized <= -float(self.risk.daily_loss_limit_pct) * self.day_start_equity
        ):
            self.day_halt = True

    def can_enter(self, symbol: str, bar_idx: int) -> bool:
        if self.halted or self.day_halt:
            return False
        return int(bar_idx) > int(self.cooldown_until_idx.get(symbol, -1))

    def cooldown_remaining(self, symbol: str, bar_idx: int) -> int:
        return max(0, int(self.cooldown_until_idx.get(symbol, -1)) - int(bar_idx))

    def on_round_closed(
        self,
        symbol: str,
        net_pnl: float,
        bar_idx: int,
        ts_ms: int,
        update_streak: bool = True,
    ) -> None:
        net = float(net_pnl)
        self.total_realized += net
        self.day_realized += net
        self.n_rounds += 1
        if not update_streak:
            return
        if net > 0:
            self.consec_losses[symbol] = 0
        else:
            self.consec_losses[symbol] = int(self.consec_losses.get(symbol, 0)) + 1
            if self.consec_losses[symbol] >= int(self.risk.max_loss_streak):
                self.cooldown_until_idx[symbol] = int(bar_idx) + int(self.risk.cooldown_bars)
                self.consec_losses[symbol] = 0

    def pre_trade_check(self, symbol: str, qty: float, price: float | None = None,
                        bar_idx: int | None = None) -> str | None:
        """Deterministic pre-trade sanity check; None = pass, str = reject reason."""
        spec = BYBIT_SPECS.get(symbol)
        if spec is None:
            return f"unsupported_symbol:{symbol}"
        if bar_idx is not None and not self.can_enter(symbol, int(bar_idx)):
            return "halted_or_cooldown"
        if not math.isfinite(float(qty)) or qty <= 0:
            return "non_positive_qty"
        if qty < float(spec["min_qty"]) - 1e-12:
            return "below_min_qty"
        step = float(spec["size_increment"])
        if abs(qty / step - round(qty / step)) > 1e-6:
            return "qty_not_step_aligned"
        if qty > float(spec["max_qty"]) + 1e-9:
            return "above_max_qty"
        if price is not None and price > 0 and qty * price < float(spec["min_notional"]) - 1e-9:
            return "below_min_notional"
        if self.halted:
            return "kill_switch_halted"
        if self.day_halt:
            return "daily_loss_halt"
        return None

    def state(self) -> dict[str, Any]:
        return {
            "halted": self.halted,
            "halt_reason": self.halt_reason,
            "day_halt": self.day_halt,
            "day_key": self.day_key,
            "peak_equity": self.peak_equity,
            "day_realized": self.day_realized,
            "total_realized": self.total_realized,
            "n_rounds": self.n_rounds,
            "cooldown_until_idx": dict(self.cooldown_until_idx),
            "consec_losses": dict(self.consec_losses),
        }
