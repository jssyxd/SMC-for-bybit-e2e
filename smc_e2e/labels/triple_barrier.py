"""Path-aware triple-barrier / net-R labels for SMC candidate trades.

Mirrors the SMC v5 execution geometry (Bybit linear perpetuals):
  * signal at bar close ``i``; limit entry ``close_i - dir * 0.20 * ATR14``
    valid only on bars ``i+1 .. i+max_pending_bars`` (no same-bar fill);
  * SL = ``max(1.5*ATR14, 0.005*close)`` from signal bar; SL is a market
    exit (taker, adverse gap fill);
  * TP1 = 1.5R limit (maker) closes ``tp1_fraction`` (30%); TP2 = 2.0R is a
    market exit (taker) for the remaining 70%;
  * TP1 fallback: once TP1 is filled and price trades strictly beyond TP1
    without touching TP2, the first pullback to TP1 closes the remaining 70%
    at TP1 (taker; the live service uses a reduce-only STOP_MARKET at TP1).
    The stop is never moved to breakeven; the original SL stays in place;
  * conservative intrabar ordering: SL wins if SL and TP/fallback touch in the
    same bar; same-bar TP1+TP2 fills TP1 at the limit and TP2 at market;
  * funding is charged on the remaining quantity at every settlement
    ``ts_event`` in ``[entry_close_ms, exit_close_ms)`` (long pays positive);
  * no timeout unless ``label_max_hold_bars > 0``; a position still open at
    the end of data is ``valid=False``.

All monetary amounts are per 1 unit of initial base quantity and converted to
R units by dividing by ``sl_dist``.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any

import numpy as np
import pandas as pd

from ..config import E2EConfig
from ..risk.engine import BYBIT_SPECS, round_price
from ..types import BAR_MS

__all__ = ["simulate_trade", "build_trade_labels", "label_columns"]


@dataclass
class _Arrays:
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    atr: np.ndarray
    close_ms: np.ndarray
    n: int


def _arrays(bars: pd.DataFrame) -> _Arrays:
    return _Arrays(
        o=bars["open"].to_numpy(dtype=float),
        h=bars["high"].to_numpy(dtype=float),
        l=bars["low"].to_numpy(dtype=float),
        c=bars["close"].to_numpy(dtype=float),
        atr=bars["atr_fast"].to_numpy(dtype=float) if "atr_fast" in bars.columns else np.full(len(bars), np.nan),
        close_ms=bars["close_ms"].to_numpy(dtype=np.int64),
        n=len(bars),
    )


def _funding_events_for(funding: pd.DataFrame | None, entry_ms: int, exit_ms: int) -> list[tuple[int, float]]:
    """Funding settlements in the holding window ``[entry_ms, exit_ms)``."""
    if funding is None or len(funding) == 0 or exit_ms <= entry_ms:
        return []
    ts = funding["ts_event"].to_numpy(dtype=np.int64)
    lo = int(np.searchsorted(ts, entry_ms, side="left"))
    hi = int(np.searchsorted(ts, exit_ms, side="left"))
    if hi <= lo:
        return []
    rates = funding["funding_rate"].to_numpy(dtype=float)
    return [(int(ts[k]), float(rates[k])) for k in range(lo, hi)]


def _expected_funding_count_ms(entry_ms: int, exit_ms: int, step_ms: int) -> int:
    if step_ms <= 0 or exit_ms <= entry_ms:
        return 0
    return int((exit_ms - 1) // step_ms) - int((entry_ms - 1) // step_ms)


def _expected_funding_count(entry_ms: int, exit_ms: int, interval_hours: int) -> int:
    """Number of funding grid multiples in ``[entry_ms, exit_ms)``."""
    return _expected_funding_count_ms(entry_ms, exit_ms, int(interval_hours) * 3600 * 1000)


def _funding_interval_ms(funding: pd.DataFrame | None, cfg: E2EConfig) -> int:
    """Use the settlement cadence in the data (per symbol), fallback to config."""
    if funding is not None and len(funding):
        if "funding_interval_hours" in funding.columns:
            vals = pd.to_numeric(funding["funding_interval_hours"], errors="coerce").dropna()
            if len(vals):
                h = int(round(float(vals.median())))
                if h > 0:
                    return h * 3_600_000
        ts = funding["ts_event"].to_numpy(dtype=np.int64)
        if len(ts) > 1:
            diffs = np.diff(ts)
            positive = diffs[diffs > 0]
            if len(positive):
                med = int(np.median(positive))
                if med > 0:
                    return med
    return int(cfg.costs.funding_interval_hours) * 3_600_000


@dataclass
class _Exec1mArrays:
    o: np.ndarray
    h: np.ndarray
    l: np.ndarray
    c: np.ndarray
    close_ms: np.ndarray
    mark_close: np.ndarray | None
    n: int


def _exec_arrays(bars_1m: pd.DataFrame, mark_1m: pd.DataFrame | None = None) -> _Exec1mArrays:
    df = bars_1m
    required = ("open", "high", "low", "close")
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"1m bars missing columns: {missing}")
    if "close_ms" in df.columns:
        close_ms = df["close_ms"].to_numpy(dtype=np.int64)
    elif "timestamp" in df.columns:
        close_ms = df["timestamp"].to_numpy(dtype=np.int64) + 60_000
    else:
        raise ValueError("1m bars require close_ms or timestamp")
    order = np.argsort(close_ms)
    close_ms = close_ms[order]
    o = df["open"].to_numpy(dtype=float)[order]
    h = df["high"].to_numpy(dtype=float)[order]
    l = df["low"].to_numpy(dtype=float)[order]
    c = df["close"].to_numpy(dtype=float)[order]
    mark_close = None
    if mark_1m is not None and len(mark_1m):
        if "close_ms" in mark_1m.columns:
            m_ms = mark_1m["close_ms"].to_numpy(dtype=np.int64)
        elif "timestamp" in mark_1m.columns:
            m_ms = mark_1m["timestamp"].to_numpy(dtype=np.int64) + 60_000
        else:
            raise ValueError("mark_1m requires close_ms or timestamp")
        if len(m_ms) == len(close_ms) and np.array_equal(m_ms, close_ms):
            mark_close = mark_1m["close"].to_numpy(dtype=float)
        else:
            # align mark by back-asof on close_ms (same 1m grid expected)
            left = pd.DataFrame({"close_ms": close_ms})
            right = pd.DataFrame({
                "close_ms": m_ms,
                "mark_close": mark_1m["close"].to_numpy(dtype=float),
            }).sort_values("close_ms").drop_duplicates("close_ms", keep="last")
            merged = pd.merge_asof(left, right, on="close_ms", direction="backward")
            mark_close = merged["mark_close"].to_numpy(dtype=float)
    return _Exec1mArrays(o=o, h=h, l=l, c=c, close_ms=close_ms, mark_close=mark_close, n=len(close_ms))


def _simulate_arrays(
    a: _Arrays,
    symbol: str,
    bar_idx: int,
    direction: int,
    cfg: E2EConfig,
    funding: pd.DataFrame | None,
) -> dict[str, Any]:
    st = cfg.strategy
    co = cfg.costs
    spec = BYBIT_SPECS[symbol]
    d = int(direction)
    i = int(bar_idx)
    if i < 0 or i >= a.n:
        raise IndexError(f"bar_idx {i} out of range for {a.n} bars")
    close_i = float(a.c[i])
    atr_i = float(a.atr[i]) if np.isfinite(a.atr[i]) else close_i * 0.005
    sl_dist = max(float(st.sl_atr_mult) * atr_i, float(st.sl_floor_pct) * close_i)
    if not np.isfinite(sl_dist) or sl_dist <= 0:
        sl_dist = max(close_i * float(st.sl_floor_pct), 1e-9)
    entry_limit = round_price(close_i - d * float(st.entry_offset_atr) * atr_i, spec)

    max_pending = max(1, int(st.max_pending_bars))
    max_hold = int(cfg.walkforward.label_max_hold_bars)
    slip = float(co.taker_slippage_bps) / 1e4
    maker = float(co.maker_fee_rate)
    taker = float(co.taker_fee_rate)

    # --- pending limit entry: bars i+1 .. i+max_pending (never same bar) ---
    entry_idx = None
    for j in range(i + 1, min(i + max_pending + 1, a.n)):
        if d == 1 and a.l[j] <= entry_limit:
            entry_idx = j
            break
        if d == -1 and a.h[j] >= entry_limit:
            entry_idx = j
            break
    if entry_idx is None:
        end_idx = min(i + max_pending, a.n - 1)
        return {
            "filled": False,
            "entry_bar_idx": -1,
            "entry_ts_ms": 0,
            "entry_px": 0.0,
            "exit_ts_ms": int(a.close_ms[end_idx]),
            "outcome_close_ms": int(a.close_ms[end_idx]),
            "outcome_idx": int(end_idx),
            "exit_reason": "NO_FILL",
            "gross_r": 0.0,
            "fee_r": 0.0,
            "funding_r": 0.0,
            "net_r": 0.0,
            "win": False,
            "holding_bars": 0,
            "valid": False,
            "funding_complete": True,
            "sl_dist": float(sl_dist),
        }

    entry_px = float(entry_limit)
    entry_ms = int(a.close_ms[entry_idx])
    entry_fee = entry_px * maker  # per 1 unit
    sl = round_price(entry_px - d * sl_dist, spec)
    tp1 = round_price(entry_px + d * st.tp1_r * sl_dist, spec)
    tp2 = round_price(entry_px + d * st.tp2_r * sl_dist, spec)

    qty = 1.0
    tp1_frac = float(st.tp1_fraction)
    tp1_qty = tp1_frac if 0.0 < tp1_frac < 1.0 else (1.0 if tp1_frac >= 1.0 else 0.0)
    tp1_fallback = bool(getattr(st, "tp1_fallback", True))
    remaining = qty
    gross = 0.0
    fees = entry_fee
    funding_cost = 0.0
    funding_events_applied = 0
    legs: list[dict[str, Any]] = []

    def leg(q: float, px_trigger: float, ts_ms: int, reason: str, is_maker: bool, gap_open: float | None = None) -> None:
        nonlocal gross, fees, remaining
        q = min(float(q), remaining)
        if q <= 1e-12:
            return
        fill_px = float(px_trigger)
        if not is_maker:
            fill_px = fill_px * (1.0 - d * slip)
            if gap_open is not None:
                if d == 1 and gap_open < px_trigger:
                    fill_px = gap_open * (1.0 - slip)
                elif d == -1 and gap_open > px_trigger:
                    fill_px = gap_open * (1.0 + slip)
        g = (fill_px - entry_px) * q * d
        f = fill_px * q * (maker if is_maker else taker)
        gross += g
        fees += f
        remaining -= q
        legs.append({"qty": q, "px": fill_px, "ts_ms": ts_ms, "reason": reason, "gross": g, "fee": f})

    exit_idx = -1
    exit_reason = "OPEN_AT_END"
    exit_ms = int(a.close_ms[a.n - 1])
    stage = "pre_tp1"
    armed = False
    fts = funding["ts_event"].to_numpy(dtype=np.int64) if funding is not None and len(funding) else None
    frates = funding["funding_rate"].to_numpy(dtype=float) if funding is not None and len(funding) else None
    fptr = 0
    if fts is not None:
        # holding window is [entry_close_ms, exit_close_ms): include a settlement
        # at the entry bar's close, exclude the exit bar's close.
        fptr = int(np.searchsorted(fts, entry_ms, side="left"))

    def apply_funding(ts_now: int, px_now: float) -> None:
        nonlocal funding_cost, fptr, funding_events_applied
        if fts is None or frates is None:
            return
        while fptr < len(fts) and fts[fptr] <= ts_now:
            ft = int(fts[fptr])
            if ft >= entry_ms and remaining > 1e-12:
                funding_cost += d * remaining * px_now * float(frates[fptr])
                funding_events_applied += 1
            fptr += 1

    for k in range(entry_idx, a.n):
        o, h, l, c = float(a.o[k]), float(a.h[k]), float(a.l[k]), float(a.c[k])
        ts = int(a.close_ms[k])
        if k == entry_idx:
            # position opened during this bar; exits start on the next bar
            apply_funding(ts, c)
            if max_hold > 0 and k - entry_idx >= max_hold:
                leg(remaining, c, ts, "TIMEOUT", is_maker=False)
                exit_idx, exit_reason, exit_ms = k, "TIMEOUT", ts
                break
            continue

        if stage == "pre_tp1":
            sl_hit = (l <= sl) if d == 1 else (h >= sl)
            tp1_hit = (h >= tp1) if d == 1 else (l <= tp1)
            tp2_hit = (h >= tp2) if d == 1 else (l <= tp2)
            if sl_hit and (tp1_hit or tp2_hit):
                leg(remaining, sl, ts, "STOP_LOSS", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "STOP_LOSS", ts
                break
            if tp1_hit:
                leg(tp1_qty if tp1_qty < remaining else remaining, tp1, ts, "TP1", is_maker=True)
                stage = "post_tp1"
                if remaining <= 1e-12:
                    exit_idx, exit_reason, exit_ms = k, "TP1_ONLY", ts
                    break
                if tp2_hit:
                    leg(remaining, tp2, ts, "TP2", is_maker=False)
                    exit_idx, exit_reason, exit_ms = k, "TP1_TP2", ts
                    break
                if tp1_fallback:
                    armed = (h > tp1) if d == 1 else (l < tp1)
            elif sl_hit:
                leg(remaining, sl, ts, "STOP_LOSS", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "STOP_LOSS", ts
                break
        else:
            # Original SL stays in place (no breakeven move to entry).
            sl_hit = (l <= sl) if d == 1 else (h >= sl)
            tp2_hit = (h >= tp2) if d == 1 else (l <= tp2)
            fb_hit = bool(
                tp1_fallback
                and armed
                and ((l <= tp1) if d == 1 else (h >= tp1))
            )
            if sl_hit and (tp2_hit or fb_hit):
                leg(remaining, sl, ts, "STOP_LOSS", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "TP1_STOP_LOSS", ts
                break
            if tp2_hit:
                leg(remaining, tp2, ts, "TP2", is_maker=False)
                exit_idx, exit_reason, exit_ms = k, "TP1_TP2", ts
                break
            if fb_hit:
                # live TP1 fallback is a stop-market at TP1: an adverse gap
                # through TP1 fills at the open, not at TP1.
                leg(remaining, tp1, ts, "TP1_FALLBACK", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "TP1_FALLBACK", ts
                break
            if sl_hit:
                leg(remaining, sl, ts, "STOP_LOSS", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "TP1_STOP_LOSS", ts
                break
            if tp1_fallback and ((h > tp1) if d == 1 else (l < tp1)):
                armed = True

        apply_funding(ts, c)
        if max_hold > 0 and k - entry_idx >= max_hold:
            leg(remaining, c, ts, "TIMEOUT", is_maker=False)
            exit_idx, exit_reason, exit_ms = k, "TIMEOUT", ts
            break

    if exit_idx < 0:
        # still open at end of data: not a valid matured label
        exit_idx = a.n - 1
        exit_reason = "OPEN_AT_END"
        exit_ms = int(a.close_ms[-1])
        valid = False
    else:
        valid = True

    funding_step_ms = _funding_interval_ms(funding, cfg)
    expected = _expected_funding_count_ms(entry_ms, exit_ms, funding_step_ms)
    actual_events = _funding_events_for(funding, entry_ms, exit_ms)
    funding_complete = (not co.include_funding) or (
        funding is not None and len(actual_events) >= expected
    )
    if not co.include_funding:
        funding_cost = 0.0
    net = gross - fees - funding_cost
    net_r = net / sl_dist
    return {
        "filled": True,
        "entry_bar_idx": int(entry_idx),
        "entry_ts_ms": int(entry_ms),
        "entry_px": float(entry_px),
        "exit_ts_ms": int(exit_ms),
        "outcome_close_ms": int(exit_ms),
        "outcome_idx": int(exit_idx),
        "exit_reason": exit_reason,
        "gross_r": float(gross / sl_dist),
        "fee_r": float(fees / sl_dist),
        "funding_r": float(funding_cost / sl_dist),
        "net_r": float(net_r),
        "win": bool(net_r > 0),
        "holding_bars": int(exit_idx - entry_idx),
        "valid": bool(valid),
        "funding_complete": bool(funding_complete),
        "sl_dist": float(sl_dist),
        "legs": legs if valid else [],
    }


def _simulate_1m(
    signal_bars: _Arrays,
    exec_bars: _Exec1mArrays,
    symbol: str,
    bar_idx: int,
    direction: int,
    cfg: E2EConfig,
    funding: pd.DataFrame | None,
) -> dict[str, Any]:
    """Simulate one candidate using 1m bars after the 15m signal close.

    Signal/levels come from the 15m feature frame; entry validity is the next
    ``max_pending_bars`` 15m bars (``signal_close_ms < close_ms <= expiry``).
    Exits are evaluated on 1m bars after the entry-fill minute.  Funding uses
    1m mark close when supplied, otherwise the 1m close, at each real settlement
    in ``[entry_close_ms, exit_close_ms)``.  Intrabar ordering on a 1m bar is the
    same conservative rule as 15m (SL first; same-bar TP1+TP2 = TP1 maker + TP2
    taker; TP1 fallback adverse gap at bar open).
    """
    st = cfg.strategy
    co = cfg.costs
    spec = BYBIT_SPECS[symbol]
    d = int(direction)
    i = int(bar_idx)
    if i < 0 or i >= signal_bars.n:
        raise IndexError(f"bar_idx {i} out of range for {signal_bars.n} 15m bars")
    if exec_bars.n == 0:
        raise ValueError(f"{symbol}: empty 1m execution bars")
    close_i = float(signal_bars.c[i])
    atr_i = float(signal_bars.atr[i]) if np.isfinite(signal_bars.atr[i]) else close_i * 0.005
    sl_dist = max(float(st.sl_atr_mult) * atr_i, float(st.sl_floor_pct) * close_i)
    if not np.isfinite(sl_dist) or sl_dist <= 0:
        sl_dist = max(close_i * float(st.sl_floor_pct), 1e-9)
    entry_limit = round_price(close_i - d * float(st.entry_offset_atr) * atr_i, spec)
    signal_ts_ms = int(signal_bars.close_ms[i])
    max_pending = max(1, int(st.max_pending_bars))
    expiry_ms = signal_ts_ms + max_pending * BAR_MS
    max_hold = int(cfg.walkforward.label_max_hold_bars)
    slip = float(co.taker_slippage_bps) / 1e4
    maker = float(co.maker_fee_rate)
    taker = float(co.taker_fee_rate)
    ec_ms = exec_bars.close_ms

    start_idx = int(np.searchsorted(ec_ms, signal_ts_ms, side="right"))
    end_idx_limit = int(np.searchsorted(ec_ms, expiry_ms, side="right"))
    entry_idx = None
    for j in range(start_idx, min(end_idx_limit, exec_bars.n)):
        if d == 1 and exec_bars.l[j] <= entry_limit:
            entry_idx = j
            break
        if d == -1 and exec_bars.h[j] >= entry_limit:
            entry_idx = j
            break
    if entry_idx is None:
        last_idx = min(max(end_idx_limit - 1, start_idx), exec_bars.n - 1)
        outcome_ms = int(ec_ms[last_idx]) if last_idx >= start_idx else expiry_ms
        return {
            "filled": False,
            "entry_bar_idx": i,
            "entry_ts_ms": 0,
            "entry_px": 0.0,
            "exit_ts_ms": outcome_ms,
            "outcome_close_ms": outcome_ms,
            "outcome_idx": i,
            "exit_reason": "NO_FILL",
            "gross_r": 0.0,
            "fee_r": 0.0,
            "funding_r": 0.0,
            "net_r": 0.0,
            "win": False,
            "holding_bars": 0,
            "valid": False,
            "funding_complete": True,
            "sl_dist": float(sl_dist),
        }

    entry_px = float(entry_limit)
    entry_ms = int(ec_ms[entry_idx])
    entry_fee = entry_px * maker
    sl = round_price(entry_px - d * sl_dist, spec)
    tp1 = round_price(entry_px + d * st.tp1_r * sl_dist, spec)
    tp2 = round_price(entry_px + d * st.tp2_r * sl_dist, spec)
    tp1_frac = float(st.tp1_fraction)
    tp1_qty = tp1_frac if 0.0 < tp1_frac < 1.0 else (1.0 if tp1_frac >= 1.0 else 0.0)
    tp1_fallback = bool(getattr(st, "tp1_fallback", True))
    remaining = 1.0
    gross = 0.0
    fees = entry_fee
    funding_cost = 0.0
    funding_events_applied = 0
    legs: list[dict[str, Any]] = []
    mark_close = exec_bars.mark_close

    def leg(q: float, px_trigger: float, ts_ms: int, reason: str, is_maker: bool,
            gap_open: float | None = None) -> None:
        nonlocal gross, fees, remaining
        q = min(float(q), remaining)
        if q <= 1e-12:
            return
        fill_px = float(px_trigger)
        if not is_maker:
            fill_px = fill_px * (1.0 - d * slip)
            if gap_open is not None:
                if d == 1 and gap_open < px_trigger:
                    fill_px = gap_open * (1.0 - slip)
                elif d == -1 and gap_open > px_trigger:
                    fill_px = gap_open * (1.0 + slip)
        g = (fill_px - entry_px) * q * d
        f = fill_px * q * (maker if is_maker else taker)
        gross += g
        fees += f
        remaining -= q
        legs.append({"qty": q, "px": fill_px, "ts_ms": ts_ms, "reason": reason, "gross": g, "fee": f})

    fts = funding["ts_event"].to_numpy(dtype=np.int64) if funding is not None and len(funding) else None
    frates = funding["funding_rate"].to_numpy(dtype=float) if funding is not None and len(funding) else None
    fptr = 0
    if fts is not None:
        fptr = int(np.searchsorted(fts, entry_ms, side="left"))

    def funding_price(idx: int) -> float:
        if mark_close is not None and idx < len(mark_close) and np.isfinite(mark_close[idx]):
            return float(mark_close[idx])
        return float(exec_bars.c[idx])

    def apply_funding(ts_now: int, px_now: float) -> None:
        nonlocal funding_cost, fptr, funding_events_applied
        if fts is None or frates is None:
            return
        while fptr < len(fts) and fts[fptr] <= ts_now:
            ft = int(fts[fptr])
            if ft >= entry_ms and remaining > 1e-12:
                funding_cost += d * remaining * px_now * float(frates[fptr])
                funding_events_applied += 1
            fptr += 1

    apply_funding(entry_ms, funding_price(entry_idx))

    exit_idx = -1
    exit_reason = "OPEN_AT_END"
    exit_ms = int(ec_ms[-1])
    stage = "pre_tp1"
    armed = False
    max_hold_ms = max_hold * BAR_MS if max_hold > 0 else 0
    for k in range(entry_idx + 1, exec_bars.n):
        o, h, l, c = float(exec_bars.o[k]), float(exec_bars.h[k]), float(exec_bars.l[k]), float(exec_bars.c[k])
        ts = int(ec_ms[k])
        if stage == "pre_tp1":
            sl_hit = (l <= sl) if d == 1 else (h >= sl)
            tp1_hit = (h >= tp1) if d == 1 else (l <= tp1)
            tp2_hit = (h >= tp2) if d == 1 else (l <= tp2)
            if sl_hit and (tp1_hit or tp2_hit):
                leg(remaining, sl, ts, "STOP_LOSS", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "STOP_LOSS", ts
                break
            if tp1_hit:
                leg(tp1_qty if tp1_qty < remaining else remaining, tp1, ts, "TP1", is_maker=True)
                stage = "post_tp1"
                if remaining <= 1e-12:
                    exit_idx, exit_reason, exit_ms = k, "TP1_ONLY", ts
                    break
                if tp2_hit:
                    leg(remaining, tp2, ts, "TP2", is_maker=False)
                    exit_idx, exit_reason, exit_ms = k, "TP1_TP2", ts
                    break
                if tp1_fallback:
                    armed = (h > tp1) if d == 1 else (l < tp1)
            elif sl_hit:
                leg(remaining, sl, ts, "STOP_LOSS", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "STOP_LOSS", ts
                break
        else:
            sl_hit = (l <= sl) if d == 1 else (h >= sl)
            tp2_hit = (h >= tp2) if d == 1 else (l <= tp2)
            fb_hit = bool(tp1_fallback and armed and ((l <= tp1) if d == 1 else (h >= tp1)))
            if sl_hit and (tp2_hit or fb_hit):
                leg(remaining, sl, ts, "STOP_LOSS", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "TP1_STOP_LOSS", ts
                break
            if tp2_hit:
                leg(remaining, tp2, ts, "TP2", is_maker=False)
                exit_idx, exit_reason, exit_ms = k, "TP1_TP2", ts
                break
            if fb_hit:
                leg(remaining, tp1, ts, "TP1_FALLBACK", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "TP1_FALLBACK", ts
                break
            if sl_hit:
                leg(remaining, sl, ts, "STOP_LOSS", is_maker=False, gap_open=o)
                exit_idx, exit_reason, exit_ms = k, "TP1_STOP_LOSS", ts
                break
            if tp1_fallback and ((h > tp1) if d == 1 else (l < tp1)):
                armed = True
        apply_funding(ts, funding_price(k))
        if max_hold_ms > 0 and (ts - entry_ms) >= max_hold_ms:
            leg(remaining, c, ts, "TIMEOUT", is_maker=False)
            exit_idx, exit_reason, exit_ms = k, "TIMEOUT", ts
            break

    valid = True
    if exit_idx < 0:
        exit_idx = exec_bars.n - 1
        exit_reason = "OPEN_AT_END"
        exit_ms = int(ec_ms[-1])
        valid = False
    funding_step_ms = _funding_interval_ms(funding, cfg)
    expected = _expected_funding_count_ms(entry_ms, exit_ms, funding_step_ms)
    actual_events = _funding_events_for(funding, entry_ms, exit_ms)
    funding_complete = (not co.include_funding) or (
        funding is not None and len(actual_events) >= expected
    )
    if not co.include_funding:
        funding_cost = 0.0
    net = gross - fees - funding_cost
    net_r = net / sl_dist
    return {
        "filled": True,
        "entry_bar_idx": int(i),
        "entry_ts_ms": int(entry_ms),
        "entry_px": float(entry_px),
        "exit_ts_ms": int(exit_ms),
        "outcome_close_ms": int(exit_ms),
        "outcome_idx": int(i),
        "exit_reason": exit_reason,
        "gross_r": float(gross / sl_dist),
        "fee_r": float(fees / sl_dist),
        "funding_r": float(funding_cost / sl_dist),
        "net_r": float(net_r),
        "win": bool(net_r > 0),
        "holding_bars": int(max(0, round((exit_ms - entry_ms) / BAR_MS))),
        "valid": bool(valid),
        "funding_complete": bool(funding_complete),
        "sl_dist": float(sl_dist),
        "legs": legs if valid else [],
        "execution_timeframe": "1m",
    }


def simulate_trade(
    bars: pd.DataFrame,
    symbol: str,
    bar_idx: int,
    direction: int,
    cfg: E2EConfig,
    funding: pd.DataFrame | None = None,
    *,
    bars_1m: pd.DataFrame | None = None,
    mark_1m: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Simulate one SMC v4 candidate trade and return its net-R label.

    When ``bars_1m`` is supplied (or ``cfg.data.execution_timeframe == "1m"``)
    the entry/exit path is evaluated on 1m bars after the 15m signal close.
    """
    if "atr_fast" not in bars.columns:
        raise ValueError("bars must contain causal 'atr_fast' (compute_smc_features output)")
    if bars_1m is None and str(getattr(cfg.data, "execution_timeframe", "15m")) == "1m":
        raise ValueError("execution_timeframe=1m requires bars_1m")
    if bars_1m is not None:
        return _simulate_1m(_arrays(bars), _exec_arrays(bars_1m, mark_1m), symbol, bar_idx, direction, cfg, funding)
    return _simulate_arrays(_arrays(bars), symbol, bar_idx, direction, cfg, funding)


_LABEL_COLS = [
    "filled", "entry_bar_idx", "entry_ts_ms", "entry_px", "exit_ts_ms",
    "outcome_close_ms", "outcome_idx", "exit_reason", "gross_r", "fee_r",
    "funding_r", "net_r", "win", "holding_bars", "valid", "funding_complete",
    "sl_dist",
]


def label_columns() -> list[str]:
    return list(_LABEL_COLS)


def build_trade_labels(
    bars_by_symbol: dict[str, pd.DataFrame],
    candidates: pd.DataFrame,
    funding_by_symbol: dict[str, pd.DataFrame] | None,
    cfg: E2EConfig,
    *,
    exec_bars_by_symbol: dict[str, pd.DataFrame] | None = None,
    mark_by_symbol: dict[str, pd.DataFrame] | None = None,
) -> pd.DataFrame:
    """Attach net-R triple-barrier labels to every candidate signal.

    Input bars must be the output of ``compute_smc_features`` (or contain
    ``atr_fast``), aligned by bar index with the candidate ``bar_idx``.
    """
    funding_by_symbol = funding_by_symbol or {}
    if candidates is None or len(candidates) == 0:
        out = pd.DataFrame(columns=list(candidates.columns if candidates is not None else []) + _LABEL_COLS)
        return out
    arrays = {s: _arrays(df) for s, df in bars_by_symbol.items()}
    if str(getattr(cfg.data, "execution_timeframe", "15m")) == "1m" and not exec_bars_by_symbol:
        raise ValueError("execution_timeframe=1m requires exec_bars_by_symbol")
    exec_arrays = {
        s: _exec_arrays(df, (mark_by_symbol or {}).get(s))
        for s, df in (exec_bars_by_symbol or {}).items()
    }
    records: list[dict[str, Any]] = []
    for row in candidates.itertuples(index=False):
        sym = row.symbol
        a = arrays.get(sym)
        if a is None:
            raise KeyError(f"missing bars for symbol {sym}")
        if exec_arrays:
            e = exec_arrays.get(sym)
            if e is None:
                raise KeyError(f"missing 1m execution bars for symbol {sym}")
            res = _simulate_1m(a, e, sym, int(row.bar_idx), int(row.direction), cfg, funding_by_symbol.get(sym))
        else:
            res = _simulate_arrays(a, sym, int(row.bar_idx), int(row.direction), cfg, funding_by_symbol.get(sym))
        res.pop("legs", None)
        records.append(res)
    lab = pd.DataFrame(records, columns=_LABEL_COLS)
    base = candidates.reset_index(drop=True)
    lab = lab.reset_index(drop=True)
    return pd.concat([base, lab], axis=1)
