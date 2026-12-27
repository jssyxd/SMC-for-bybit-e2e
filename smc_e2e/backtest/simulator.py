"""Deterministic bar-level SMC backtester for Bybit linear perpetuals.

All decisions happen at the close of a 15m bar ``t`` using features/bars with
``close_ms <= t``.  Limit entry orders submitted at ``t`` can only fill on
bars ``t+1 .. t+max_pending_bars`` (never same-bar).  Exits follow SMC v5:

  * SL = entry - dir * sl_dist: market/taker with conservative adverse gap
    fill; after TP1 the original SL remains in place (no breakeven move);
  * TP1 = entry + dir * 1.5R: resting LIMIT (maker) closes ``tp1_fraction``
    (30%);
  * TP2 = entry + dir * 2.0R: MARKET (taker) closes the remaining 70%;
  * TP1 fallback: once TP1 is filled and price trades strictly beyond TP1
    without touching TP2, the first pullback to TP1 closes the remaining 70%
    at TP1 (taker; mirrors live STOP_MARKET at TP1);
  * conservative intrabar ordering: SL wins if SL and TP/fallback touch the
    same bar; same-bar TP1+TP2 fills TP1 at limit and TP2 at market.

Costs: entry limit maker 2.0 bps; TP1 limit maker 2.0 bps; TP2 / SL / TP1
fallback taker 5.5 bps (+ optional adverse slippage).
Funding: charged on the remaining quantity at each settlement in
``(prev_close_ms, close_ms]`` while a position is open (long pays positive).
Portfolio: max concurrent positions, score-weighted batch allocation, 1% risk
budget, margin cap, per-symbol 3-loss/48-bar cooldown, daily loss limit and
kill-switch drawdown (see ``risk.engine.RiskEngine``).
"""
from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd

from ..config import E2EConfig, config_hash
from ..risk.engine import BYBIT_SPECS, RiskEngine, floor_to_step, round_price, split_exit_qty
from ..types import BAR_MS

__all__ = ["MarketData", "SMCv4Backtester"]

_COL_KEYS_INT = ("close_ms",)
_COL_KEYS_FLOAT = (
    "open", "high", "low", "close", "volume",
    "atr_fast", "score_long", "score_short", "u", "C", "b_bull", "b_bear",
)
_COL_KEYS_BOOL = ("ready",)


@dataclass
class MarketData:
    """Feature frames aligned on a common 15m close-time grid.

    Optionally carries a common 1m execution grid (``exec_close_ms`` /
    ``exec_cols``) and 1m mark close for funding/fill resolution.
    """

    symbols: tuple[str, ...]
    close_ms: np.ndarray
    cols: dict[str, dict[str, np.ndarray]]
    funding: dict[str, tuple[np.ndarray, np.ndarray]]
    index: dict[int, int]
    funding_step_ms: dict[str, int] = field(default_factory=dict)
    exec_close_ms: np.ndarray | None = None
    exec_cols: dict[str, dict[str, np.ndarray]] | None = None
    mark_close: dict[str, np.ndarray] | None = None

    @classmethod
    def from_panels(
        cls,
        panels: dict[str, pd.DataFrame],
        symbols: list[str] | tuple[str, ...] | None = None,
        funding_by_symbol: dict[str, pd.DataFrame] | None = None,
        exec_bars_by_symbol: dict[str, pd.DataFrame] | None = None,
        mark_by_symbol: dict[str, pd.DataFrame] | None = None,
    ) -> "MarketData":
        syms = tuple(symbols) if symbols is not None else tuple(panels.keys())
        if not syms:
            raise ValueError("MarketData requires at least one symbol")
        base = panels[syms[0]]["close_ms"].to_numpy(dtype=np.int64)
        for s in syms:
            if s not in panels:
                raise KeyError(f"missing panel for {s}")
            c = panels[s]["close_ms"].to_numpy(dtype=np.int64)
            if len(c) != len(base) or not np.array_equal(c, base):
                raise ValueError(f"{s}: 15m close-time grid mismatch")
        cols: dict[str, dict[str, np.ndarray]] = {}
        for s in syms:
            df = panels[s]
            d: dict[str, np.ndarray] = {}
            for k in ("open", "high", "low", "close", "volume", "atr_fast",
                      "score_long", "score_short", "u", "C", "b_bull", "b_bear"):
                if k not in df.columns:
                    raise ValueError(f"{s}: panel missing column {k}")
                d[k] = df[k].to_numpy(dtype=float)
            d["ready"] = df["ready"].to_numpy(dtype=bool)
            cols[s] = d
        funding: dict[str, tuple[np.ndarray, np.ndarray]] = {}
        funding_step_ms: dict[str, int] = {}
        for s in syms:
            f = (funding_by_symbol or {}).get(s)
            if f is None or len(f) == 0:
                funding[s] = (np.empty(0, dtype=np.int64), np.empty(0, dtype=float))
                funding_step_ms[s] = 8 * 3_600_000
            else:
                fs = f.sort_values("ts_event")
                ts = fs["ts_event"].to_numpy(dtype=np.int64)
                rates = fs["funding_rate"].to_numpy(dtype=float)
                funding[s] = (ts, rates)
                step = 8 * 3_600_000
                if "funding_interval_hours" in fs.columns and len(fs):
                    vals = pd.to_numeric(fs["funding_interval_hours"], errors="coerce").dropna()
                    if len(vals) and float(vals.median()) > 0:
                        step = int(round(float(vals.median()))) * 3_600_000
                elif len(ts) > 1:
                    diffs = np.diff(ts)
                    pos = diffs[diffs > 0]
                    if len(pos):
                        step = int(np.median(pos))
                funding_step_ms[s] = int(step)
        exec_close_ms = None
        exec_cols = None
        mark_close: dict[str, np.ndarray] | None = None
        if exec_bars_by_symbol:
            grid = None
            exec_cols = {}
            for s in syms:
                df = exec_bars_by_symbol.get(s)
                if df is None or len(df) == 0:
                    raise KeyError(f"missing 1m execution bars for {s}")
                if "close_ms" in df.columns:
                    cms = df["close_ms"].to_numpy(dtype=np.int64)
                elif "timestamp" in df.columns:
                    cms = df["timestamp"].to_numpy(dtype=np.int64) + 60_000
                else:
                    raise ValueError(f"{s}: 1m bars need close_ms or timestamp")
                order = np.argsort(cms)
                cms = cms[order]
                d = {
                    k: df[k].to_numpy(dtype=float)[order]
                    for k in ("open", "high", "low", "close")
                }
                if grid is None:
                    grid = cms
                elif len(cms) != len(grid) or not np.array_equal(cms, grid):
                    raise ValueError(f"{s}: 1m execution close-time grid mismatch")
                exec_cols[s] = d
            exec_close_ms = grid
            mark_close = {}
            for s in syms:
                mdf = (mark_by_symbol or {}).get(s)
                if mdf is None or len(mdf) == 0:
                    mark_close[s] = exec_cols[s]["close"].copy()
                    continue
                if "close_ms" in mdf.columns:
                    mms = mdf["close_ms"].to_numpy(dtype=np.int64)
                elif "timestamp" in mdf.columns:
                    mms = mdf["timestamp"].to_numpy(dtype=np.int64) + 60_000
                else:
                    raise ValueError(f"{s}: mark bars need close_ms or timestamp")
                if len(mms) == len(exec_close_ms) and np.array_equal(mms, exec_close_ms):
                    mark_close[s] = mdf["close"].to_numpy(dtype=float)
                else:
                    left = pd.DataFrame({"close_ms": exec_close_ms})
                    right = pd.DataFrame({
                        "close_ms": mms,
                        "mark_close": mdf["close"].to_numpy(dtype=float),
                    }).sort_values("close_ms").drop_duplicates("close_ms", keep="last")
                    merged = pd.merge_asof(left, right, on="close_ms", direction="backward")
                    mark_close[s] = merged["mark_close"].to_numpy(dtype=float)
        return cls(
            symbols=syms,
            close_ms=base,
            cols=cols,
            funding=funding,
            index={int(t): i for i, t in enumerate(base)},
            funding_step_ms=funding_step_ms,
            exec_close_ms=exec_close_ms,
            exec_cols=exec_cols,
            mark_close=mark_close,
        )

    def window(self, start_ms: int, end_ms: int) -> tuple[int, int]:
        lo = int(np.searchsorted(self.close_ms, int(start_ms), side="left"))
        hi = int(np.searchsorted(self.close_ms, int(end_ms), side="left"))
        return lo, hi


@dataclass
class PendingOrder:
    symbol: str
    direction: int
    price: float
    qty: float
    sl_dist: float
    atr: float
    close_signal: float
    score: float
    u: float
    c: float
    signal_i: int
    signal_ts_ms: int
    expires_i: int
    expires_ts_ms: int = 0


@dataclass
class Position:
    symbol: str
    direction: int
    entry_i: int
    entry_ts_ms: int
    entry_px: float
    qty_total: float
    qty_remaining: float
    qty_tp1: float
    qty_tp2: float
    sl: float
    tp1: float
    tp2: float
    sl_dist: float
    atr_signal: float
    score: float
    u: float
    c: float
    signal_i: int
    signal_ts_ms: int
    entry_fee: float = 0.0
    fees_total: float = 0.0
    funding_total: float = 0.0
    funding_events: int = 0
    gross_total: float = 0.0
    stage: str = "pre_tp1"
    tp1_filled: bool = False
    fallback_armed: bool = False
    legs: list = field(default_factory=list)
    funding_cursor: int = 0


class SMCv4Backtester:
    def __init__(self, market: MarketData, cfg: E2EConfig):
        self.m = market
        self.cfg = cfg
        self.p = cfg.strategy
        self.costs = cfg.costs
        self.risk_cfg = cfg.risk
        self.symbols = [s for s in cfg.universe.symbols if s in market.cols]
        if not self.symbols:
            self.symbols = list(market.symbols)
        self.specs = {s: BYBIT_SPECS[s] for s in self.symbols}
        self.cfg_hash = config_hash(cfg)
        if str(getattr(cfg.data, "execution_timeframe", "15m")) == "1m" and market.exec_close_ms is None:
            raise ValueError("execution_timeframe=1m requires MarketData 1m execution bars")

    def run(self, start_ms: int, end_ms: int, signal_fn=None, gate_fn=None) -> dict:
        p = self.p
        costs = self.costs
        cfg = self.cfg
        m = self.m
        lo, hi = m.window(start_ms, end_ms)
        if hi <= lo:
            return {
                "rounds": [], "legs": [], "signals": [], "equity_curve": [],
                "start_ms": int(start_ms), "end_ms": int(end_ms),
                "cfg_hash": self.cfg_hash, "halted": False,
                "risk_state": RiskEngine(cfg).state(),
            }
        syms = self.symbols
        cols = m.cols
        close_ms = m.close_ms
        O = {s: cols[s]["open"] for s in syms}
        H = {s: cols[s]["high"] for s in syms}
        L = {s: cols[s]["low"] for s in syms}
        Cc = {s: cols[s]["close"] for s in syms}
        AT = {s: cols[s]["atr_fast"] for s in syms}
        SLONG = {s: cols[s]["score_long"] for s in syms}
        SSHORT = {s: cols[s]["score_short"] for s in syms}
        U = {s: cols[s]["u"] for s in syms}
        CV = {s: cols[s]["C"] for s in syms}
        BB = {s: cols[s]["b_bull"] for s in syms}
        BE = {s: cols[s]["b_bear"] for s in syms}
        READY = {s: cols[s]["ready"] for s in syms}
        fts = {s: m.funding[s][0] for s in syms}
        frates = {s: m.funding[s][1] for s in syms}

        risk = RiskEngine(cfg)
        positions: dict[str, Position] = {}
        pending: dict[str, PendingOrder] = {}
        balance = float(cfg.risk.initial_equity)
        rounds: list[dict] = []
        legs_all: list[dict] = []
        signals: list[dict] = []
        equity_curve: list[tuple[int, float]] = []
        slip = float(costs.taker_slippage_bps) / 1e4
        maker_rate = float(costs.maker_fee_rate)
        taker_rate = float(costs.taker_fee_rate)
        include_funding = bool(costs.include_funding)
        funding_step = int(costs.funding_interval_hours) * 3600 * 1000
        max_hold = int(cfg.walkforward.label_max_hold_bars)
        use_1m = str(getattr(cfg.data, "execution_timeframe", "15m")) == "1m" and m.exec_close_ms is not None
        exec_close_ms = m.exec_close_ms if use_1m else None
        EO = {s: (m.exec_cols or {})[s]["open"] for s in syms} if use_1m else {}
        EH = {s: (m.exec_cols or {})[s]["high"] for s in syms} if use_1m else {}
        EL = {s: (m.exec_cols or {})[s]["low"] for s in syms} if use_1m else {}
        EC = {s: (m.exec_cols or {})[s]["close"] for s in syms} if use_1m else {}
        EMARK = m.mark_close if use_1m else None

        def fee(px: float, qty: float, maker: bool) -> float:
            return px * qty * (maker_rate if maker else taker_rate)

        def close_leg(pos: Position, qty: float, px_trigger: float, bar_i: int, ts_ms: int,
                      reason: str, maker: bool, gap_open: float | None = None) -> None:
            nonlocal balance
            q = min(float(qty), pos.qty_remaining)
            if q <= 1e-12:
                return
            fill_px = float(px_trigger)
            if not maker:
                fill_px = fill_px * (1.0 - pos.direction * slip)
                if gap_open is not None:
                    if pos.direction == 1 and gap_open < px_trigger:
                        fill_px = gap_open * (1.0 - slip)
                    elif pos.direction == -1 and gap_open > px_trigger:
                        fill_px = gap_open * (1.0 + slip)
            gross = (fill_px - pos.entry_px) * q * pos.direction
            f = fee(fill_px, q, maker)
            balance += gross - f
            pos.gross_total += gross
            pos.fees_total += f
            pos.qty_remaining = round(pos.qty_remaining - q, 10)
            leg = {
                "round_id": None,
                "symbol": pos.symbol,
                "direction": "long" if pos.direction == 1 else "short",
                "entry_ts_ms": pos.entry_ts_ms,
                "exit_ts_ms": ts_ms,
                "bar_i": bar_i,
                "exit_px": fill_px,
                "qty": q,
                "reason": reason,
                "maker": maker,
                "gross_pnl": gross,
                "fee": f,
                "net_pnl": gross - f,
            }
            pos.legs.append(leg)
            legs_all.append(leg)

        def finalize(pos: Position, bar_i: int, ts_ms: int, boundary_close: bool = False) -> None:
            gross = pos.gross_total
            fees = pos.entry_fee + pos.fees_total
            funding = pos.funding_total
            net = gross - fees - funding
            r_net = (
                net / (pos.sl_dist * pos.qty_total)
                if pos.qty_total > 0 and pos.sl_dist > 0 else 0.0
            )
            reasons = [l["reason"] for l in pos.legs]
            outcome = reasons[-1] if reasons else "UNKNOWN"
            sym_step = int((m.funding_step_ms or {}).get(pos.symbol, funding_step))
            if include_funding and sym_step > 0 and ts_ms > pos.entry_ts_ms:
                expected_funding = int((ts_ms - 1) // sym_step) - int((pos.entry_ts_ms - 1) // sym_step)
                funding_complete = bool(
                    len(fts[pos.symbol]) > 0 and pos.funding_events >= expected_funding
                )
            else:
                funding_complete = not include_funding
            rid = len(rounds)
            for l in pos.legs:
                l["round_id"] = rid
            rounds.append({
                "symbol": pos.symbol,
                "direction": "long" if pos.direction == 1 else "short",
                "signal_ts_ms": pos.signal_ts_ms,
                "entry_ts_ms": pos.entry_ts_ms,
                "exit_ts_ms": ts_ms,
                "entry_px": pos.entry_px,
                "qty_total": pos.qty_total,
                "qty_tp1": pos.qty_tp1,
                "qty_tp2": pos.qty_tp2,
                "sl": pos.sl,
                "tp1": pos.tp1,
                "tp2": pos.tp2,
                "sl_dist": pos.sl_dist,
                "atr_signal": pos.atr_signal,
                "score": pos.score,
                "u": pos.u,
                "c": pos.c,
                "gross_pnl": gross,
                "fees": fees,
                "funding": funding,
                "net_pnl": net,
                "r_net": r_net,
                "win": bool(net > 0),
                "outcome": outcome,
                "legs": "+".join(reasons),
                "n_legs": len(pos.legs),
                "holding_bars": int(bar_i - pos.entry_i),
                "params_hash": self.cfg_hash[:12],
                "boundary_close": bool(boundary_close),
                "funding_complete": bool(funding_complete),
                "funding_events": int(pos.funding_events),
            })
            risk.on_round_closed(pos.symbol, net, bar_i, ts_ms, update_streak=not boundary_close)
            risk.on_bar(bar_i, ts_ms, balance)

        def try_fill_pending(s: str, i: int, ts_ms: int) -> None:
            nonlocal balance
            po = pending.get(s)
            if po is None:
                return
            o, h, l = O[s][i], H[s][i], L[s][i]
            filled = (l <= po.price) if po.direction == 1 else (h >= po.price)
            if filled:
                spec = self.specs[s]
                tp1_qty, tp2_qty = split_exit_qty(po.qty, spec, p.tp1_fraction)
                qty_total = round(tp1_qty + tp2_qty, 10)
                if qty_total <= 0:
                    pending.pop(s, None)
                    return
                entry_px = po.price
                d = po.direction
                sl = round_price(entry_px - d * po.sl_dist, spec)
                tp1 = round_price(entry_px + d * p.tp1_r * po.sl_dist, spec)
                tp2 = round_price(entry_px + d * p.tp2_r * po.sl_dist, spec)
                efee = fee(entry_px, qty_total, maker=True)
                balance -= efee
                positions[s] = Position(
                    symbol=s, direction=d, entry_i=i, entry_ts_ms=ts_ms, entry_px=entry_px,
                    qty_total=qty_total, qty_remaining=qty_total,
                    qty_tp1=tp1_qty, qty_tp2=tp2_qty,
                    sl=sl, tp1=tp1, tp2=tp2, sl_dist=po.sl_dist,
                    atr_signal=po.atr, score=po.score, u=po.u, c=po.c,
                    signal_i=po.signal_i, signal_ts_ms=po.signal_ts_ms,
                    entry_fee=efee,
                )
                pending.pop(s, None)
                return
            if i >= po.expires_i:
                pending.pop(s, None)

        def process_exits(s: str, i: int, ts_ms: int) -> None:
            pos = positions.get(s)
            if pos is None:
                return
            o, h, l = O[s][i], H[s][i], L[s][i]
            d = pos.direction

            def hit_sl(level: float) -> bool:
                return (l <= level) if d == 1 else (h >= level)

            def hit_tp(level: float) -> bool:
                return (h >= level) if d == 1 else (l <= level)

            if pos.stage == "pre_tp1":
                sl_hit = hit_sl(pos.sl)
                tp1_hit = hit_tp(pos.tp1)
                tp2_hit = hit_tp(pos.tp2)
                if sl_hit and (tp1_hit or tp2_hit):
                    close_leg(pos, pos.qty_remaining, pos.sl, i, ts_ms, "STOP_LOSS", maker=False, gap_open=o)
                    finalize(pos, i, ts_ms)
                    positions.pop(s, None)
                    return
                if tp1_hit:
                    q1 = pos.qty_tp1 if pos.qty_tp1 > 1e-12 else pos.qty_remaining
                    close_leg(pos, q1, pos.tp1, i, ts_ms, "TP1", maker=True)
                    pos.tp1_filled = True
                    pos.stage = "post_tp1"
                    if pos.qty_remaining <= 1e-12:
                        finalize(pos, i, ts_ms)
                        positions.pop(s, None)
                        return
                    if tp2_hit:
                        close_leg(pos, pos.qty_remaining, pos.tp2, i, ts_ms, "TP2", maker=False)
                        finalize(pos, i, ts_ms)
                        positions.pop(s, None)
                        return
                    if bool(p.tp1_fallback) and (
                        (h > pos.tp1) if d == 1 else (l < pos.tp1)
                    ):
                        pos.fallback_armed = True
                    return
                if sl_hit:
                    close_leg(pos, pos.qty_remaining, pos.sl, i, ts_ms, "STOP_LOSS", maker=False, gap_open=o)
                    finalize(pos, i, ts_ms)
                    positions.pop(s, None)
                    return
                if max_hold > 0 and (i - pos.entry_i) >= max_hold:
                    close_leg(pos, pos.qty_remaining, float(Cc[s][i]), i, ts_ms, "TIMEOUT", maker=False)
                    finalize(pos, i, ts_ms)
                    positions.pop(s, None)
                return

            # post TP1: original SL stays in place; fallback closes remaining
            # at TP1 after price traded beyond TP1 and returns to it.
            stop_px = pos.sl
            sl_hit = hit_sl(stop_px)
            tp2_hit = hit_tp(pos.tp2)
            fb_hit = bool(
                p.tp1_fallback
                and pos.fallback_armed
                and ((l <= pos.tp1) if d == 1 else (h >= pos.tp1))
            )
            if sl_hit and (tp2_hit or fb_hit):
                close_leg(pos, pos.qty_remaining, stop_px, i, ts_ms, "STOP_LOSS", maker=False, gap_open=o)
                finalize(pos, i, ts_ms)
                positions.pop(s, None)
                return
            if tp2_hit:
                close_leg(pos, pos.qty_remaining, pos.tp2, i, ts_ms, "TP2", maker=False)
                finalize(pos, i, ts_ms)
                positions.pop(s, None)
                return
            if fb_hit:
                # live TP1 fallback is a stop-market at TP1: adverse gap through
                # TP1 fills at the open, not at TP1.
                close_leg(pos, pos.qty_remaining, pos.tp1, i, ts_ms, "TP1_FALLBACK", maker=False, gap_open=o)
                finalize(pos, i, ts_ms)
                positions.pop(s, None)
                return
            if sl_hit:
                close_leg(pos, pos.qty_remaining, stop_px, i, ts_ms, "STOP_LOSS", maker=False, gap_open=o)
                finalize(pos, i, ts_ms)
                positions.pop(s, None)
                return
            if bool(p.tp1_fallback) and (
                (h > pos.tp1) if d == 1 else (l < pos.tp1)
            ):
                pos.fallback_armed = True
            if max_hold > 0 and (i - pos.entry_i) >= max_hold:
                close_leg(pos, pos.qty_remaining, float(Cc[s][i]), i, ts_ms, "TIMEOUT", maker=False)
                finalize(pos, i, ts_ms)
                positions.pop(s, None)
                return

        def try_fill_pending_1m(s: str, e_idx: int, t1: int, i15: int) -> None:
            nonlocal balance
            po = pending.get(s)
            if po is None:
                return
            if po.expires_ts_ms and t1 > po.expires_ts_ms:
                pending.pop(s, None)
                return
            o, h, l = EO[s][e_idx], EH[s][e_idx], EL[s][e_idx]
            filled = (l <= po.price) if po.direction == 1 else (h >= po.price)
            if filled:
                spec = self.specs[s]
                tp1_qty, tp2_qty = split_exit_qty(po.qty, spec, p.tp1_fraction)
                qty_total = round(tp1_qty + tp2_qty, 10)
                if qty_total <= 0:
                    pending.pop(s, None)
                    return
                entry_px = po.price
                d = po.direction
                sl = round_price(entry_px - d * po.sl_dist, spec)
                tp1 = round_price(entry_px + d * p.tp1_r * po.sl_dist, spec)
                tp2 = round_price(entry_px + d * p.tp2_r * po.sl_dist, spec)
                efee = fee(entry_px, qty_total, maker=True)
                balance -= efee
                positions[s] = Position(
                    symbol=s, direction=d, entry_i=i15, entry_ts_ms=t1, entry_px=entry_px,
                    qty_total=qty_total, qty_remaining=qty_total,
                    qty_tp1=tp1_qty, qty_tp2=tp2_qty,
                    sl=sl, tp1=tp1, tp2=tp2, sl_dist=po.sl_dist,
                    atr_signal=po.atr, score=po.score, u=po.u, c=po.c,
                    signal_i=po.signal_i, signal_ts_ms=po.signal_ts_ms,
                    entry_fee=efee,
                    funding_cursor=int(np.searchsorted(fts[s], t1, side="left")),
                )
                pending.pop(s, None)
                return

        def process_exits_1m(s: str, e_idx: int, t1: int, i15: int) -> None:
            pos = positions.get(s)
            if pos is None:
                return
            o, h, l = EO[s][e_idx], EH[s][e_idx], EL[s][e_idx]
            c = float(EC[s][e_idx])
            d = pos.direction
            max_hold_ms = max_hold * BAR_MS if max_hold > 0 else 0

            def hit_sl(level: float) -> bool:
                return (l <= level) if d == 1 else (h >= level)

            def hit_tp(level: float) -> bool:
                return (h >= level) if d == 1 else (l <= level)

            if pos.stage == "pre_tp1":
                sl_hit = hit_sl(pos.sl)
                tp1_hit = hit_tp(pos.tp1)
                tp2_hit = hit_tp(pos.tp2)
                if sl_hit and (tp1_hit or tp2_hit):
                    close_leg(pos, pos.qty_remaining, pos.sl, i15, t1, "STOP_LOSS", maker=False, gap_open=o)
                    finalize(pos, i15, t1)
                    positions.pop(s, None)
                    return
                if tp1_hit:
                    q1 = pos.qty_tp1 if pos.qty_tp1 > 1e-12 else pos.qty_remaining
                    close_leg(pos, q1, pos.tp1, i15, t1, "TP1", maker=True)
                    pos.tp1_filled = True
                    pos.stage = "post_tp1"
                    if pos.qty_remaining <= 1e-12:
                        finalize(pos, i15, t1)
                        positions.pop(s, None)
                        return
                    if tp2_hit:
                        close_leg(pos, pos.qty_remaining, pos.tp2, i15, t1, "TP2", maker=False)
                        finalize(pos, i15, t1)
                        positions.pop(s, None)
                        return
                    if bool(p.tp1_fallback) and ((h > pos.tp1) if d == 1 else (l < pos.tp1)):
                        pos.fallback_armed = True
                    return
                if sl_hit:
                    close_leg(pos, pos.qty_remaining, pos.sl, i15, t1, "STOP_LOSS", maker=False, gap_open=o)
                    finalize(pos, i15, t1)
                    positions.pop(s, None)
                    return
                if max_hold_ms > 0 and (t1 - pos.entry_ts_ms) >= max_hold_ms:
                    close_leg(pos, pos.qty_remaining, c, i15, t1, "TIMEOUT", maker=False)
                    finalize(pos, i15, t1)
                    positions.pop(s, None)
                return

            stop_px = pos.sl
            sl_hit = hit_sl(stop_px)
            tp2_hit = hit_tp(pos.tp2)
            fb_hit = bool(
                p.tp1_fallback and pos.fallback_armed
                and ((l <= pos.tp1) if d == 1 else (h >= pos.tp1))
            )
            if sl_hit and (tp2_hit or fb_hit):
                close_leg(pos, pos.qty_remaining, stop_px, i15, t1, "STOP_LOSS", maker=False, gap_open=o)
                finalize(pos, i15, t1)
                positions.pop(s, None)
                return
            if tp2_hit:
                close_leg(pos, pos.qty_remaining, pos.tp2, i15, t1, "TP2", maker=False)
                finalize(pos, i15, t1)
                positions.pop(s, None)
                return
            if fb_hit:
                close_leg(pos, pos.qty_remaining, pos.tp1, i15, t1, "TP1_FALLBACK", maker=False, gap_open=o)
                finalize(pos, i15, t1)
                positions.pop(s, None)
                return
            if sl_hit:
                close_leg(pos, pos.qty_remaining, stop_px, i15, t1, "STOP_LOSS", maker=False, gap_open=o)
                finalize(pos, i15, t1)
                positions.pop(s, None)
                return
            if bool(p.tp1_fallback) and ((h > pos.tp1) if d == 1 else (l < pos.tp1)):
                pos.fallback_armed = True
            if max_hold_ms > 0 and (t1 - pos.entry_ts_ms) >= max_hold_ms:
                close_leg(pos, pos.qty_remaining, c, i15, t1, "TIMEOUT", maker=False)
                finalize(pos, i15, t1)
                positions.pop(s, None)
                return

        def apply_funding_1m(t1: int, e_idx: int) -> None:
            nonlocal balance
            if not (include_funding and positions):
                return
            for s, pos in list(positions.items()):
                ft = fts[s]
                if len(ft) == 0:
                    continue
                k = pos.funding_cursor
                if k >= len(ft):
                    continue
                px_now = float(EC[s][e_idx])
                if EMARK is not None and s in EMARK:
                    mv = float(EMARK[s][e_idx])
                    if np.isfinite(mv) and mv > 0:
                        px_now = mv
                while k < len(ft) and int(ft[k]) <= t1:
                    cost = pos.direction * pos.qty_remaining * px_now * float(frates[s][k])
                    pos.funding_total += cost
                    pos.funding_events += 1
                    balance -= cost
                    k += 1
                pos.funding_cursor = k

        for i in range(lo, hi):
            ts_ms = int(close_ms[i])
            risk.on_bar(i, ts_ms, balance)

            if use_1m:
                prev_ts = int(close_ms[i - 1]) if i > lo else ts_ms - BAR_MS
                if positions or pending:
                    e_lo = int(np.searchsorted(exec_close_ms, prev_ts, side="right"))
                    e_hi = int(np.searchsorted(exec_close_ms, ts_ms, side="right"))
                    for e in range(e_lo, e_hi):
                        t1 = int(exec_close_ms[e])
                        for s in syms:
                            if s in pending:
                                try_fill_pending_1m(s, e, t1, i)
                            elif s in positions:
                                process_exits_1m(s, e, t1, i)
                        apply_funding_1m(t1, e)
                    for s in list(pending):
                        if ts_ms >= pending[s].expires_ts_ms:
                            pending.pop(s, None)
            else:
                # 1) resting orders / open positions use this bar's OHLC
                for s in syms:
                    if s in pending:
                        try_fill_pending(s, i, ts_ms)
                    elif s in positions:
                        process_exits(s, i, ts_ms)

                # 2) funding settlements in (prev_close, cur_close] for open positions
                if include_funding and positions:
                    prev_ts = int(close_ms[i - 1]) if i > lo else ts_ms - BAR_MS
                    for s, pos in positions.items():
                        ft = fts[s]
                        if len(ft) == 0:
                            continue
                        k0 = int(np.searchsorted(ft, prev_ts, side="right"))
                        k1 = int(np.searchsorted(ft, ts_ms, side="right"))
                        if k1 <= k0:
                            continue
                        px_now = float(Cc[s][i])
                        for k in range(k0, k1):
                            cost = pos.direction * pos.qty_remaining * px_now * float(frates[s][k])
                            pos.funding_total += cost
                            pos.funding_events += 1
                            balance -= cost

            # 3) new signals at bar close
            candidates: list[dict] = []
            for s in syms:
                if s in positions or s in pending:
                    continue
                if not READY[s][i]:
                    continue
                if not risk.can_enter(s, i):
                    continue
                direction = score = sl_dist = atr_sig = None
                if signal_fn is not None:
                    sig = signal_fn(s, i, ts_ms, self)
                    if sig is None:
                        continue
                    direction, score, sl_dist, atr_sig = sig
                    direction = int(direction)
                    if direction not in (1, -1):
                        continue
                    score = float(score)
                    sl_dist = max(float(sl_dist), 1e-9)
                    atr_sig = max(float(atr_sig), 1e-9)
                    u_val = float(U[s][i])
                    c_val = float(CV[s][i])
                else:
                    sl_s = float(SLONG[s][i])
                    ss_s = float(SSHORT[s][i])
                    min_sc = p.min_score_for(s)
                    if sl_s >= min_sc and sl_s > ss_s:
                        direction, score = 1, sl_s
                    elif ss_s >= min_sc and ss_s > sl_s:
                        direction, score = -1, ss_s
                    else:
                        continue
                    u_val = float(U[s][i])
                    c_val = float(CV[s][i])
                    if gate_fn is not None:
                        gv = gate_fn(s, i, ts_ms)
                        u_lim, c_lim = (float(gv[0]), float(gv[1])) if gv is not None else (float(p.u_max), float(p.c_max))
                    else:
                        u_lim, c_lim = float(p.u_max), float(p.c_max)
                    if not (
                        u_val <= u_lim
                        and c_val < c_lim
                        and max(float(BB[s][i]), float(BE[s][i])) >= float(p.max_belief_min)
                    ):
                        signals.append({
                            "ts_ms": ts_ms, "symbol": s,
                            "direction": "long" if direction == 1 else "short",
                            "score": score, "u": u_val, "c": c_val,
                            "passed": False, "i": i,
                        })
                        continue
                    atr_sig = float(AT[s][i])
                    c_close = float(Cc[s][i])
                    sl_dist = max(atr_sig * float(p.sl_atr_mult), c_close * float(p.sl_floor_pct))
                signals.append({
                    "ts_ms": ts_ms, "symbol": s,
                    "direction": "long" if direction == 1 else "short",
                    "score": score, "u": u_val, "c": c_val,
                    "passed": True, "i": i,
                })
                candidates.append({
                    "symbol": s, "direction": direction, "score": score,
                    "close": float(Cc[s][i]), "atr": atr_sig,
                    "sl_dist": sl_dist, "u": u_val, "c": c_val, "i": i,
                })

            if candidates:
                margin_used = sum(
                    pos.qty_remaining * pos.entry_px / float(cfg.risk.leverage)
                    for pos in positions.values()
                )
                free = max(balance - margin_used, 0.0)
                x = len(candidates)
                total_score = sum(cd["score"] for cd in candidates) or 1.0
                for cd in candidates:
                    s = cd["symbol"]
                    if len(positions) + len(pending) >= int(cfg.risk.max_concurrent_positions):
                        break
                    if s in positions or s in pending:
                        continue
                    w = cd["score"] / total_score if total_score > 1e-9 else 1.0 / x
                    risk_budget = free * float(cfg.risk.risk_pct) * (w * x)
                    alloc_margin = free * float(cfg.risk.pool_margin) * w
                    sl_dist = max(float(cd["sl_dist"]), 1e-9)
                    risk_qty = risk_budget / sl_dist
                    margin_qty = alloc_margin * float(cfg.risk.leverage) / cd["close"]
                    spec = self.specs[s]
                    raw_qty = min(risk_qty, margin_qty, float(spec["max_qty"]))
                    qty = floor_to_step(raw_qty, float(spec["size_increment"]))
                    qty = round(qty, int(spec["size_precision"]))
                    if qty < float(spec["min_qty"]) - 1e-12:
                        continue
                    if qty * cd["close"] < float(spec["min_notional"]) - 1e-9:
                        continue
                    direction = cd["direction"]
                    off = float(p.entry_offset_atr) * cd["atr"]
                    px = round_price(cd["close"] - direction * off, spec)
                    pending[s] = PendingOrder(
                        symbol=s, direction=direction, price=px, qty=qty,
                        sl_dist=sl_dist, atr=cd["atr"], close_signal=cd["close"],
                        score=cd["score"], u=cd["u"], c=cd["c"],
                        signal_i=cd["i"], signal_ts_ms=ts_ms,
                        expires_i=cd["i"] + int(p.max_pending_bars),
                        expires_ts_ms=ts_ms + int(p.max_pending_bars) * BAR_MS,
                    )

            equity_curve.append((ts_ms, balance))

        # force-close any positions still open at the end of the requested window
        if positions:
            last_i = hi - 1
            last_ts = int(close_ms[last_i])
            for s in list(positions):
                pos = positions[s]
                if pos.qty_remaining > 1e-12:
                    close_leg(pos, pos.qty_remaining, float(Cc[s][last_i]), last_i, last_ts,
                              "END_OF_WINDOW", maker=False, gap_open=None)
                finalize(pos, last_i, last_ts, boundary_close=True)
                positions.pop(s, None)

        return {
            "rounds": rounds,
            "legs": legs_all,
            "signals": signals,
            "equity_curve": equity_curve,
            "start_ms": int(start_ms),
            "end_ms": int(end_ms),
            "cfg_hash": self.cfg_hash,
            "halted": bool(risk.halted),
            "halt_reason": risk.halt_reason,
            "risk_state": risk.state(),
        }
