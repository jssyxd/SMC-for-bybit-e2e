#!/usr/bin/env python
"""Production-grade NautilusTrader v2 backtest (run under Python 3.14).

Builds a ``ParquetDataCatalog`` from the research staging lake:

* 1m OHLCV bars + 1m mark prices + real 8h funding updates
* complete per-trade ticks (Bybit public trade archive) as ``TradeTick``
* L2 order-book depth snapshots derived from the full ob500/ob200 archive
  (top-N levels at a configurable cadence, default top-20 @ 1s)
* *signals.csv* prepared by ``nautilus_prod_prep.py`` (causal 15m SMC v4 B0
  candidates passing the selected monthly nested gate, with V5 levels)

and runs ``BacktestNode`` + ``BacktestRunConfig`` with a V5 lifecycle strategy:
limit-maker entry (valid up to 3x15m), TP1 limit maker 30%, TP2
market-if-touched taker 70%, stop-market SL (original SL never moved), TP1
fallback stop-market at TP1 after price trades beyond TP1, funding settlement
and the shared research risk engine (1% risk, 3 max concurrent, cooldown).
Bar-based fills are disabled (``bar_execution=False``); matching is against the
L2 book / trade ticks.  Result, fills, rounds and account summary are written
to the report path and compared with the 1m Python reference.

Run:
  /home/da/.venvs/nautilus-v2/bin/python smc_e2e/parity/nautilus_prod_backtest.py \
      --prep reports/nautilus_prod_2024-04-01_2024-04-08 \
      --out reports/nautilus_prod_2024-04-01_2024-04-08/report.json
"""
from __future__ import annotations

import argparse
import json
import math
import shutil
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import numpy as np
import pandas as pd
import pyarrow.parquet as pq

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from smc_e2e.risk.engine import (  # noqa: E402
    BYBIT_SPECS,
    MAKER_FEE_RATE,
    TAKER_FEE_RATE,
    RiskEngine,
    floor_to_step,
    round_price,
    split_exit_qty,
)
from smc_e2e.data.bybit_tick_l2 import utc_day_range  # noqa: E402

EXPECTED_VERSION = "2.0.0rc12"
BARS_MS = 60_000
BAR15_MS = 15 * 60_000


def _iso(ts_ms: int | None) -> str | None:
    if ts_ms is None:
        return None
    return datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc).isoformat()


def _f(value: Any, default: float = 0.0) -> float:
    try:
        v = float(value)
        return v if math.isfinite(v) else default
    except Exception:  # noqa: BLE001
        return default


def _instrument(sym: str):
    from nautilus_trader.model import (
        CryptoPerpetual, Currency, InstrumentId, Money, Price, Quantity, Symbol, Venue,
    )
    spec = BYBIT_SPECS[sym]
    venue = Venue("BYBIT")
    usdt = Currency.from_str("USDT")
    base = Currency.from_str(str(spec["base"]))
    inst_id = InstrumentId(Symbol(f"{sym}-LINEAR"), venue)
    pp, sp = int(spec["price_precision"]), int(spec["size_precision"])
    inst = CryptoPerpetual(
        instrument_id=inst_id,
        raw_symbol=Symbol(sym),
        base_currency=base,
        quote_currency=usdt,
        settlement_currency=usdt,
        is_inverse=False,
        price_precision=pp,
        size_precision=sp,
        price_increment=Price.from_str(str(spec["price_increment"])),
        size_increment=Quantity.from_str(str(spec["size_increment"])),
        ts_event=0,
        ts_init=0,
        multiplier=Quantity.from_str("1"),
        lot_size=Quantity.from_str(str(spec["min_qty"])),
        max_quantity=Quantity.from_str(str(spec["max_qty"])),
        min_quantity=Quantity.from_str(str(spec["min_qty"])),
        min_notional=Money(float(spec["min_notional"]), usdt),
        max_price=Price.from_str("1000000"),
        min_price=Price.from_str(str(spec["price_increment"])),
        margin_init=Decimal("0.3333333333"),
        margin_maint=Decimal("0.1"),
    )
    return inst, inst_id


def _price_str(value: float, precision: int) -> str:
    return f"{float(value):.{max(1, int(precision))}f}"


def _qty_str(value: float, precision: int) -> str:
    return f"{float(value):.{max(0, int(precision))}f}"


# ---------------------------------------------------------------------------
# Catalog builder
# ---------------------------------------------------------------------------

def _write_bars(catalog, inst_id, sym: str, start_ms: int, end_ms: int, exec_root: Path) -> dict[str, int]:
    from nautilus_trader.model import (
        AggregationSource, Bar, BarAggregation, BarSpecification, BarType, Price, PriceType, Quantity,
    )
    spec = BYBIT_SPECS[sym]
    pp, sp = int(spec["price_precision"]), int(spec["size_precision"])
    p = exec_root / sym / "1m" / f"{sym}_1m.parquet"
    df = pd.read_parquet(p, columns=["timestamp", "open", "high", "low", "close", "volume"])
    df["close_ms"] = df["timestamp"].astype("int64") + BARS_MS
    df = df.loc[(df["close_ms"] >= start_ms) & (df["close_ms"] < end_ms)].sort_values("close_ms")
    bar_type = BarType(inst_id, BarSpecification(1, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL)
    bars = []
    for r in df.itertuples(index=False):
        ts_ns = int(r.close_ms) * 1_000_000
        bars.append(Bar(
            bar_type,
            Price.from_str(_price_str(r.open, pp)),
            Price.from_str(_price_str(r.high, pp)),
            Price.from_str(_price_str(r.low, pp)),
            Price.from_str(_price_str(r.close, pp)),
            Quantity.from_str(_qty_str(r.volume, sp)),
            ts_ns, ts_ns,
        ))
    if bars:
        catalog.write_bars(bars)
    return {"bars_1m": len(bars), "bar_type": str(bar_type), "last_bar_ts_ms": int(df["close_ms"].iloc[-1]) if len(df) else None}


def _write_mark_and_funding(catalog, inst_id, sym: str, start_ms: int, end_ms: int,
                            mark_root: Path, funding_root: Path) -> dict[str, int]:
    from nautilus_trader.model import FundingRateUpdate, MarkPriceUpdate, Price
    spec = BYBIT_SPECS[sym]
    pp = int(spec["price_precision"])
    # mark 1m closes
    mp = mark_root / sym / "1m" / f"{sym}_mark_1m.parquet"
    mdf = pd.read_parquet(mp, columns=["timestamp", "close"])
    mdf["close_ms"] = mdf["timestamp"].astype("int64") + BARS_MS
    mdf = mdf.loc[(mdf["close_ms"] >= start_ms) & (mdf["close_ms"] < end_ms)].sort_values("close_ms")
    mups = []
    for r in mdf.itertuples(index=False):
        ns = int(r.close_ms) * 1_000_000
        mups.append(MarkPriceUpdate(inst_id, Price.from_str(_price_str(r.close, pp)), ns, ns))
    if mups:
        catalog.write_mark_price_updates(mups)

    fp = funding_root / sym / f"{sym}_funding_rate.parquet"
    fdf = pd.read_parquet(fp)
    fdf = fdf.loc[(fdf["ts_event"].astype("int64") >= start_ms) & (fdf["ts_event"].astype("int64") < end_ms)].sort_values("ts_event")
    fups = []
    for r in fdf.itertuples(index=False):
        ns = int(r.ts_event) * 1_000_000
        interval = int(round(float(getattr(r, "funding_interval_hours", 8) or 8) * 60))
        fups.append(FundingRateUpdate(
            instrument_id=inst_id,
            rate=Decimal(str(float(r.funding_rate))),
            ts_event=ns, ts_init=ns,
            interval=interval, next_funding_ns=ns,
        ))
    if fups:
        catalog.write_funding_rate_updates(fups)
    return {"mark_updates": len(mups), "funding_updates": len(fups)}


def _write_trades(catalog, inst_id, sym: str, start_ms: int, end_ms: int, tick_root: Path) -> dict[str, int]:
    from nautilus_trader.model import AggressorSide, Price, Quantity, TradeId, TradeTick
    spec = BYBIT_SPECS[sym]
    pp, sp = int(spec["price_precision"]), int(spec["size_precision"])
    total = 0
    days = 0
    for date, ds, de in utc_day_range(start_ms, end_ms):
        p = tick_root / sym / "archive" / f"{sym}_{date}_trades.parquet"
        if not p.exists():
            continue
        cols = ["exec_id", "price", "size", "side", "ts_ms"]
        df = pd.read_parquet(p, columns=cols)
        df = df.loc[(df["ts_ms"].astype("int64") >= start_ms) & (df["ts_ms"].astype("int64") < end_ms)]
        if len(df) == 0:
            continue
        ticks = []
        for r in df.itertuples(index=False):
            side = str(r.side).lower()
            agg = AggressorSide.BUY if side == "buy" else (AggressorSide.SELL if side == "sell" else AggressorSide.NO_AGGRESSOR)
            ns = int(r.ts_ms) * 1_000_000
            ticks.append(TradeTick(
                instrument_id=inst_id,
                price=Price.from_str(_price_str(r.price, pp)),
                size=Quantity.from_str(_qty_str(r.size, sp)),
                aggressor_side=agg,
                trade_id=TradeId(str(r.exec_id)),
                ts_event=ns, ts_init=ns,
            ))
        if ticks:
            catalog.write_trades(ticks, start=int(df["ts_ms"].min()) * 1_000_000, end=int(df["ts_ms"].max()) * 1_000_000)
            total += len(ticks)
            days += 1
    return {"trade_ticks": total, "trade_days": days}


def _iter_l2_events(path: Path):
    """Yield ``(event_id, ts_ms, is_snapshot, rows)`` grouped from long parquet."""
    pf = pq.ParquetFile(str(path))
    cur_id: int | None = None
    cur_ts = 0
    cur_snap = 0
    cur_rows: list[tuple[int, str, float, float]] = []
    for batch in pf.iter_batches(batch_size=500_000, columns=["event_id", "ts_ms", "is_snapshot", "side", "action", "price", "size"]):
        cols = batch.to_pydict()
        for ev, ts, snap, side, act, price, size in zip(
            cols["event_id"], cols["ts_ms"], cols["is_snapshot"], cols["side"],
            cols["action"], cols["price"], cols["size"],
        ):
            ev_i = int(ev)
            if cur_id is not None and ev_i != cur_id:
                yield cur_id, cur_ts, bool(cur_snap), cur_rows
                cur_rows = []
            if cur_id != ev_i:
                cur_id = ev_i
                cur_ts = int(ts)
                cur_snap = int(snap)
            cur_rows.append((int(side), str(act), float(price), float(size)))
    if cur_id is not None:
        yield cur_id, cur_ts, bool(cur_snap), cur_rows


def _write_l2_depth(catalog, inst_id, sym: str, start_ms: int, end_ms: int, l2_root: Path,
                    *, depth_levels: int, interval_ms: int) -> dict[str, int]:
    from nautilus_trader.model import BookOrder, OrderBookDepth, OrderSide, Price, Quantity
    spec = BYBIT_SPECS[sym]
    pp, sp = int(spec["price_precision"]), int(spec["size_precision"])
    total_snaps = 0
    total_events = 0
    total_rows = 0
    days = 0
    for date, _ds, _de in utc_day_range(start_ms, end_ms):
        p = l2_root / sym / "archive" / f"{sym}_{date}_l2.parquet"
        dp = l2_root / sym / "archive" / f"{sym}_{date}_l2_depth{depth_levels}_{interval_ms}ms.parquet"
        if dp.exists():
            tbl = pq.read_table(
                str(dp),
                columns=["ts_ms", "event_id", "bid_prices", "bid_sizes", "ask_prices", "ask_sizes"],
            ).to_pydict()
            snaps: list[Any] = []
            for ts_ms, ev_id, bp, bs, ap, as_ in zip(
                tbl["ts_ms"], tbl["event_id"], tbl["bid_prices"], tbl["bid_sizes"],
                tbl["ask_prices"], tbl["ask_sizes"],
            ):
                if ts_ms < start_ms or ts_ms >= end_ms:
                    continue
                b_objs = [BookOrder(OrderSide.BUY, Price.from_str(_price_str(px, pp)), Quantity.from_str(_qty_str(sz, sp)), 0) for px, sz in zip(bp, bs)]
                a_objs = [BookOrder(OrderSide.SELL, Price.from_str(_price_str(px, pp)), Quantity.from_str(_qty_str(sz, sp)), 0) for px, sz in zip(ap, as_)]
                if not b_objs or not a_objs:
                    continue
                ns = int(ts_ms) * 1_000_000
                snaps.append(OrderBookDepth(
                    instrument_id=inst_id, bids=b_objs, asks=a_objs,
                    bid_counts=[1] * len(b_objs), ask_counts=[1] * len(a_objs),
                    flags=0, sequence=int(ev_id), ts_event=ns, ts_init=ns,
                ))
                if len(snaps) >= 20000:
                    catalog.write_order_book_depths(snaps)
                    total_snaps += len(snaps)
                    snaps = []
            if snaps:
                catalog.write_order_book_depths(snaps)
                total_snaps += len(snaps)
            if total_snaps:
                days += 1
            continue
        if not p.exists():
            continue
        bids: dict[float, float] = {}
        asks: dict[float, float] = {}
        snaps: list[Any] = []
        next_sample = max(start_ms, _date_ms_utc(date))
        day_rows = 0
        for ev_id, ts_ms, is_snap, rows in _iter_l2_events(p):
            total_events += 1
            if ts_ms < start_ms or ts_ms >= end_ms:
                continue
            if is_snap:
                bids.clear()
                asks.clear()
            for side, act, price, size in rows:
                day_rows += 1
                book = bids if side == 0 else asks
                if act == "DELETE" or size <= 0.0:
                    book.pop(price, None)
                else:
                    book[price] = size
            if ts_ms >= next_sample and bids and asks:
                top_bids = sorted(bids.items(), key=lambda kv: -kv[0])[:depth_levels]
                top_asks = sorted(asks.items(), key=lambda kv: kv[0])[:depth_levels]
                b_objs = [BookOrder(OrderSide.BUY, Price.from_str(_price_str(px, pp)), Quantity.from_str(_qty_str(sz, sp)), 0) for px, sz in top_bids]
                a_objs = [BookOrder(OrderSide.SELL, Price.from_str(_price_str(px, pp)), Quantity.from_str(_qty_str(sz, sp)), 0) for px, sz in top_asks]
                ns = int(ts_ms) * 1_000_000
                snaps.append(OrderBookDepth(
                    instrument_id=inst_id, bids=b_objs, asks=a_objs,
                    bid_counts=[1] * len(b_objs), ask_counts=[1] * len(a_objs),
                    flags=0, sequence=int(ev_id), ts_event=ns, ts_init=ns,
                ))
                next_sample = int(ts_ms) + max(1, int(interval_ms))
        if snaps:
            catalog.write_order_book_depths(snaps)
            total_snaps += len(snaps)
            total_rows += day_rows
            days += 1
    return {"depth_snapshots": total_snaps, "depth_days": days, "l2_rows_processed": total_rows, "l2_events_processed": total_events}


def _date_ms_utc(date: str) -> int:
    return int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def build_catalog(meta: dict[str, Any], *, catalog_dir: Path, tick_root: Path, l2_root: Path,
                  exec_root: Path, mark_root: Path, funding_root: Path,
                  depth_levels: int = 20, depth_interval_ms: int = 1000,
                  rebuild: bool = False, log=print) -> dict[str, Any]:
    from nautilus_trader.persistence import ParquetDataCatalog
    start_ms, end_ms = int(meta["start_ms"]), int(meta["end_ms"])
    syms = list(meta["symbols"])
    marker = catalog_dir.with_name(catalog_dir.name + "_build.json")
    if catalog_dir.exists() and marker.exists() and not rebuild:
        old = json.loads(marker.read_text(encoding="utf-8"))
        if old.get("start_ms") == start_ms and old.get("end_ms") == end_ms and old.get("symbols") == syms:
            log(f"[catalog] reuse {catalog_dir}")
            return old
    if rebuild and catalog_dir.exists():
        shutil.rmtree(catalog_dir)
    catalog_dir.mkdir(parents=True, exist_ok=True)
    catalog = ParquetDataCatalog(str(catalog_dir))
    insts = {}
    ids = {}
    for sym in syms:
        inst, inst_id = _instrument(sym)
        insts[sym] = inst
        ids[sym] = inst_id
    catalog.write_instruments([insts[s] for s in syms])
    info: dict[str, Any] = {
        "start_ms": start_ms, "end_ms": end_ms, "symbols": syms,
        "depth_levels": int(depth_levels), "depth_interval_ms": int(depth_interval_ms),
        "instruments": {s: str(ids[s]) for s in syms},
        "per_symbol": {},
        "last_bar_ts_ms": None,
    }
    for sym in syms:
        t0 = time.time()
        inst_id = ids[sym]
        log(f"[catalog] {sym} bars/mark/funding ...")
        b = _write_bars(catalog, inst_id, sym, start_ms, end_ms, exec_root)
        mf = _write_mark_and_funding(catalog, inst_id, sym, start_ms, end_ms, mark_root, funding_root)
        log(f"[catalog] {sym} trades ...")
        tr = _write_trades(catalog, inst_id, sym, start_ms, end_ms, tick_root)
        log(f"[catalog] {sym} L2 depth snapshots ...")
        l2 = _write_l2_depth(catalog, inst_id, sym, start_ms, end_ms, l2_root,
                             depth_levels=depth_levels, interval_ms=depth_interval_ms)
        rec = {**b, **mf, **tr, **l2, "elapsed_sec": round(time.time() - t0, 2)}
        info["per_symbol"][sym] = rec
        if b.get("last_bar_ts_ms") is not None:
            info["last_bar_ts_ms"] = max(int(info["last_bar_ts_ms"] or 0), int(b["last_bar_ts_ms"]))
        log(f"[catalog] {sym} done {rec}")
    marker.write_text(json.dumps(info, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return info


# ---------------------------------------------------------------------------
# V5 production strategy
# ---------------------------------------------------------------------------

def _make_strategy_class():
    from nautilus_trader.model import (
        BookType, ClientOrderId, OrderSide, Price, Quantity, StrategyId, TimeInForce,
    )
    from nautilus_trader.trading import Strategy, StrategyConfig

    class SMCV5ProductionStrategy(Strategy):
        def __init__(self) -> None:
            super().__init__(config=StrategyConfig(strategy_id=StrategyId("SMC-PROD-001"), order_id_tag="001"))
            self.meta: dict[str, Any] = {}
            self.signals_by_ts: dict[int, list[dict[str, Any]]] = {}
            self.sym_by_inst: dict[Any, str] = {}
            self.inst_by_sym: dict[str, Any] = {}
            self.bar_types: dict[str, Any] = {}
            self.flatten_ts_ms = 0
            self.risk_cfg = SimpleNamespace()
            self.risk = None
            self.balance = 0.0
            self.pending: dict[str, dict[str, Any]] = {}
            self.positions: dict[str, dict[str, Any]] = {}
            self.roles: dict[Any, tuple[str, str]] = {}
            self.fills: list[dict[str, Any]] = []
            self.rounds: list[dict[str, Any]] = []
            self.signal_log: list[dict[str, Any]] = []
            self.order_log: list[dict[str, Any]] = []
            self.latest_mark: dict[str, float] = {}
            self.trade_subscribed: set[str] = set()
            self.seq = 0
            self.processed_signal_ts: set[int] = set()
            self.last_risk_bar_idx: int | None = None
            self.flattened = False
            self.funding_total = 0.0

        def configure(
            self,
            *,
            meta: dict[str, Any],
            signals_by_ts: dict[int, list[dict[str, Any]]],
            sym_by_inst: dict[Any, str],
            inst_by_sym: dict[str, Any],
            bar_types: dict[str, Any],
            flatten_ts_ms: int,
        ) -> None:
            self.meta = meta
            self.signals_by_ts = signals_by_ts
            self.sym_by_inst = sym_by_inst
            self.inst_by_sym = inst_by_sym
            self.bar_types = bar_types
            self.flatten_ts_ms = int(flatten_ts_ms)
            self.risk_cfg = SimpleNamespace(**meta["risk"])
            self.risk = RiskEngine(SimpleNamespace(
                risk=self.risk_cfg, universe=SimpleNamespace(symbols=list(meta["symbols"])),
            ))
            self.balance = float(meta["risk"]["initial_equity"])

        def _cid(self, role: str, sym: str) -> Any:
            self.seq += 1
            cid = ClientOrderId(f"PROD-{sym}-{role}-{self.seq}")
            self.roles[cid] = (role, sym)
            return cid

        def _spec(self, sym: str) -> dict[str, Any]:
            return BYBIT_SPECS[sym]

        def _px(self, sym: str, value: float):
            return Price.from_str(_price_str(value, int(self._spec(sym)["price_precision"])))

        def _qty(self, sym: str, value: float):
            return Quantity.from_str(_qty_str(value, int(self._spec(sym)["size_precision"])))

        def _cancel(self, cid: Any) -> None:
            try:
                self.cancel_order(cid)
            except Exception:  # noqa: BLE001
                pass

        def _cancel_symbol_orders(self, sym: str) -> None:
            for cid, (role, s) in list(self.roles.items()):
                if s != sym or role.startswith(("ENT", "TP", "SL", "FB", "CLOSE")):
                    # cancellation of inactive/unknown orders is harmless; only remove pending below
                    pass
            for p in list(self.pending.values()):
                if p["symbol"] == sym:
                    self._cancel(p["cid"])
            pos = self.positions.get(sym)
            if pos:
                for cid in list(pos.get("order_cids", [])):
                    self._cancel(cid)

        def on_start(self) -> None:
            for sym in self.meta["symbols"]:
                self.subscribe_bars(self.bar_types[sym])
                self.subscribe_mark_prices(self.inst_by_sym[sym])
                self.subscribe_funding_rates(self.inst_by_sym[sym])
                # managed L2 book lets fallback arming detect an already-crossed
                # TP1 (submit market instead of an invalid stop in market)
                self.subscribe_book_depth(self.inst_by_sym[sym], BookType.L2_MBP, managed=True)
            # initial account balance is the configured equity; we track a
            # research-equivalent realized balance locally for sizing.
            self.log.info(f"production V5 strategy started signals={sum(len(v) for v in self.signals_by_ts.values())}")

        def _bar_idx(self, ts_ms: int) -> int:
            return int(ts_ms) // BAR15_MS

        def _margin_used(self) -> float:
            return sum(
                p["qty_remaining"] * p["entry_px"] / float(self.risk_cfg.leverage)
                for p in self.positions.values()
            )

        def _submit_entry(self, sig: dict[str, Any], qty: float) -> None:
            sym = sig["symbol"]
            inst_id = self.inst_by_sym[sym]
            side = OrderSide.BUY if int(sig["direction"]) == 1 else OrderSide.SELL
            cid = self._cid("ENT", sym)
            order = self.order_factory.limit(
                instrument_id=inst_id, order_side=side, quantity=self._qty(sym, qty),
                price=self._px(sym, float(sig["entry_limit"])),
                time_in_force=TimeInForce.GTC, reduce_only=False,
                client_order_id=cid,
            )
            self.pending[sym] = {
                **sig, "qty": float(qty), "cid": cid,
                "ts_submitted_ms": int(sig["signal_ts_ms"]),
                "filled_qty": 0.0, "filled_notional": 0.0,
                "entry_fees": 0.0, "first_fill_ts_ms": None,
            }
            self.order_log.append({"role": "ENT", "symbol": sym, "cid": str(cid), "side": side.name, "qty": qty, "px": float(sig["entry_limit"]), "ts_ms": int(sig["signal_ts_ms"])})
            self.submit_order(order)

        def _process_signals(self, ts_ms: int) -> None:
            if ts_ms in self.processed_signal_ts:
                return
            sigs = self.signals_by_ts.get(ts_ms)
            if not sigs:
                return
            self.processed_signal_ts.add(ts_ms)
            bar_idx = self._bar_idx(ts_ms)
            candidates: list[dict[str, Any]] = []
            for sig in sigs:
                sym = sig["symbol"]
                if sym in self.positions or sym in self.pending:
                    continue
                if not self.risk.can_enter(sym, bar_idx):
                    self.signal_log.append({"ts_ms": ts_ms, "symbol": sym, "passed": False, "reason": "risk_or_cooldown"})
                    continue
                candidates.append(sig)
            if not candidates:
                return
            free = max(self.balance - self._margin_used(), 0.0)
            x = len(candidates)
            total_score = sum(_f(c["score"]) for c in candidates) or 1.0
            max_pos = int(self.risk_cfg.max_concurrent_positions)
            for cd in candidates:
                if len(self.positions) + len(self.pending) >= max_pos:
                    break
                sym = cd["symbol"]
                if sym in self.positions or sym in self.pending:
                    continue
                spec = self._spec(sym)
                w = (_f(cd["score"]) / total_score) if total_score > 1e-9 else (1.0 / x)
                risk_budget = free * float(self.risk_cfg.risk_pct) * (w * x)
                alloc_margin = free * float(self.risk_cfg.pool_margin) * w
                sl_dist = max(_f(cd["sl_dist"]), 1e-9)
                close = max(_f(cd["close"]), 1e-9)
                risk_qty = risk_budget / sl_dist
                margin_qty = alloc_margin * float(self.risk_cfg.leverage) / close
                raw_qty = min(risk_qty, margin_qty, float(spec["max_qty"]))
                qty = floor_to_step(raw_qty, float(spec["size_increment"]))
                qty = round(qty, int(spec["size_precision"]))
                if qty < float(spec["min_qty"]) - 1e-12:
                    continue
                if qty * close < float(spec["min_notional"]) - 1e-9:
                    continue
                self.signal_log.append({"ts_ms": ts_ms, "symbol": sym, "passed": True, "qty": qty, "score": _f(cd["score"])})
                self._submit_entry(cd, qty)

        def _fallback_market(self, sym: str, pos: dict[str, Any]) -> None:
            pos["fallback_placed"] = True
            pos["fb_market_sent"] = True
            exit_side = OrderSide.SELL if pos["direction"] == 1 else OrderSide.BUY
            mcid = self._cid("FB2", sym)
            pos["order_cids"].append(mcid)
            self.submit_order(self.order_factory.market(
                instrument_id=self.inst_by_sym[sym], order_side=exit_side,
                quantity=self._qty(sym, pos["qty_remaining"]),
                reduce_only=True, client_order_id=mcid,
            ))

        def _arm_fallback(self, sym: str) -> None:
            pos = self.positions.get(sym)
            if pos is None or pos["fallback_placed"] or pos["qty_remaining"] <= 0:
                return
            if pos["qty_remaining"] > pos["qty_tp2"] + 1e-9:
                # TP1 not complete yet; only the remaining 70% is fallback-eligible.
                return
            book = None
            try:
                book = self.cache.order_book(self.inst_by_sym[sym])
            except Exception:  # noqa: BLE001
                book = None
            if book is not None:
                if pos["direction"] == 1:
                    bb = book.best_bid_price()
                    if bb is not None and float(bb) <= pos["tp1"] + 1e-12:
                        self._fallback_market(sym, pos)
                        return
                else:
                    ba = book.best_ask_price()
                    if ba is not None and float(ba) >= pos["tp1"] - 1e-12:
                        self._fallback_market(sym, pos)
                        return
            pos["fallback_placed"] = True
            inst_id = self.inst_by_sym[sym]
            exit_side = OrderSide.SELL if pos["direction"] == 1 else OrderSide.BUY
            cid = self._cid("FB", sym)
            order = self.order_factory.stop_market(
                instrument_id=inst_id, order_side=exit_side, quantity=self._qty(sym, pos["qty_remaining"]),
                trigger_price=self._px(sym, pos["tp1"]), time_in_force=TimeInForce.GTC,
                reduce_only=True, client_order_id=cid,
            )
            pos["order_cids"].append(cid)
            pos["fallback_cid"] = cid
            self.submit_order(order)

        def _replace_sl(self, sym: str, pos: dict[str, Any], qty: float, role: str) -> None:
            old = pos.get("sl_cid")
            if old is not None:
                self._cancel(old)
                pos["sl_cid"] = None
            if qty <= 1e-9:
                return
            inst_id = self.inst_by_sym[sym]
            exit_side = OrderSide.SELL if pos["direction"] == 1 else OrderSide.BUY
            cid = self._cid(role, sym)
            pos["sl_cid"] = cid
            pos["order_cids"].append(cid)
            self.submit_order(self.order_factory.stop_market(
                instrument_id=inst_id, order_side=exit_side, quantity=self._qty(sym, qty),
                trigger_price=self._px(sym, pos["sl"]), time_in_force=TimeInForce.GTC,
                reduce_only=True, client_order_id=cid,
            ))

        def _place_exits(self, sym: str, pos: dict[str, Any]) -> None:
            inst_id = self.inst_by_sym[sym]
            exit_side = OrderSide.SELL if pos["direction"] == 1 else OrderSide.BUY
            if pos["qty_tp1"] > 0:
                cid = self._cid("TP1", sym)
                pos["tp1_cid"] = cid
                pos["order_cids"].append(cid)
                self.submit_order(self.order_factory.limit(
                    instrument_id=inst_id, order_side=exit_side, quantity=self._qty(sym, pos["qty_tp1"]),
                    price=self._px(sym, pos["tp1"]), time_in_force=TimeInForce.GTC,
                    reduce_only=True, client_order_id=cid,
                ))
            self._replace_sl(sym, pos, pos["qty_total"], "SL")
            if pos["qty_tp2"] > 0:
                cid = self._cid("TP2", sym)
                pos["tp2_cid"] = cid
                pos["order_cids"].append(cid)
                self.submit_order(self.order_factory.market_if_touched(
                    instrument_id=inst_id, order_side=exit_side, quantity=self._qty(sym, pos["qty_tp2"]),
                    trigger_price=self._px(sym, pos["tp2"]), time_in_force=TimeInForce.GTC,
                    reduce_only=True, client_order_id=cid,
                ))

        def _open_position(self, sym: str, p: dict[str, Any], entry_px: float, qty_total: float,
                           entry_ts_ms: int, entry_fees: float) -> None:
            q1, q2 = split_exit_qty(qty_total, self._spec(sym), float(self.meta["strategy"]["tp1_fraction"]))
            if q1 + q2 <= 0:
                return
            pos = {
                "symbol": sym, "direction": int(p["direction"]),
                "signal_ts_ms": int(p["signal_ts_ms"]), "entry_ts_ms": int(entry_ts_ms),
                "entry_px": float(entry_px), "qty_total": float(qty_total),
                "qty_remaining": float(qty_total), "qty_tp1": q1, "qty_tp2": q2,
                "sl": float(p["sl"]), "tp1": float(p["tp1"]), "tp2": float(p["tp2"]),
                "sl_dist": float(p["sl_dist"]), "atr": float(p["atr"]),
                "score": float(p["score"]), "u": float(p["u"]), "c": float(p["c"]),
                "gross": 0.0, "fees": float(entry_fees), "funding": 0.0,
                "funding_events": 0, "legs": [], "order_cids": [],
                "tp1_filled": False, "tp1_filled_qty": 0.0,
                "tp1_cid": None, "sl_cid": None, "tp2_cid": None,
                "fallback_placed": False, "fallback_cid": None,
            }
            self.positions[sym] = pos
            self._place_exits(sym, pos)

        def _expire_pending(self, sym: str, p: dict[str, Any], ts_ms: int) -> None:
            self._cancel(p["cid"])
            if self.pending.get(sym) is p:
                self.pending.pop(sym, None)
            filled = float(p.get("filled_qty", 0.0))
            if filled > 1e-12:
                avg_px = float(p.get("filled_notional", 0.0)) / filled
                self._open_position(
                    sym, p, avg_px, filled,
                    int(p.get("first_fill_ts_ms") or ts_ms),
                    float(p.get("entry_fees", 0.0)),
                )
            self.order_log.append({"role": "ENT", "symbol": sym, "event": "EXPIRED", "ts_ms": ts_ms, "filled_qty": filled})

        def _maybe_finalize(self, sym: str, ts_ms: int, reason: str) -> None:
            pos = self.positions.get(sym)
            if pos is None:
                return
            if pos["qty_remaining"] > 1e-9:
                return
            for cid in list(pos.get("order_cids", [])):
                self._cancel(cid)
            if sym in self.trade_subscribed:
                try:
                    self.unsubscribe_trades(self.inst_by_sym[sym])
                except Exception:  # noqa: BLE001
                    pass
                self.trade_subscribed.discard(sym)
            net = pos["gross"] - pos["fees"] - pos["funding"]
            rounds_entry = {
                "symbol": sym,
                "direction": "long" if pos["direction"] == 1 else "short",
                "signal_ts_ms": int(pos["signal_ts_ms"]),
                "entry_ts_ms": int(pos["entry_ts_ms"]),
                "exit_ts_ms": int(ts_ms),
                "entry_px": pos["entry_px"],
                "qty_total": pos["qty_total"],
                "qty_tp1": pos["qty_tp1"],
                "qty_tp2": pos["qty_tp2"],
                "sl": pos["sl"], "tp1": pos["tp1"], "tp2": pos["tp2"],
                "sl_dist": pos["sl_dist"],
                "atr_signal": pos["atr"],
                "score": pos["score"], "u": pos["u"], "c": pos["c"],
                "gross_pnl": pos["gross"], "fees": pos["fees"], "funding": pos["funding"],
                "net_pnl": net,
                "r_net": net / (pos["sl_dist"] * pos["qty_total"]) if pos["sl_dist"] > 0 and pos["qty_total"] > 0 else 0.0,
                "win": bool(net > 0),
                "outcome": reason,
                "legs": "+".join(pos["legs"]),
                "n_legs": len(pos["legs"]),
                "boundary_close": reason == "END_OF_WINDOW",
                "funding_complete": True,
                "funding_events": pos.get("funding_events", 0),
            }
            self.rounds.append(rounds_entry)
            self.risk.on_round_closed(sym, net, self._bar_idx(ts_ms), ts_ms)
            self.positions.pop(sym, None)

        def _add_leg(self, pos: dict[str, Any], reason: str) -> None:
            if not pos["legs"] or pos["legs"][-1] != reason:
                pos["legs"].append(reason)

        def _reason_for_role(self, role: str) -> str:
            if role in ("SL", "SL2"):
                return "STOP_LOSS"
            if role in ("FB", "FB2"):
                return "TP1_FALLBACK"
            if role == "TP2":
                return "TP2"
            if role == "TP1":
                return "TP1"
            if role == "CLOSE":
                return "END_OF_WINDOW"
            return role

        def on_order_filled(self, event: Any) -> None:
            cid = event.client_order_id
            role, sym = self.roles.get(cid, ("?", "?"))
            px = float(event.last_px)
            qty = float(event.last_qty)
            commission = float(event.commission) if event.commission is not None else 0.0
            ts_ms = int(event.ts_event) // 1_000_000
            liq = event.liquidity_side.name
            self.fills.append({
                "role": role, "symbol": sym, "cid": str(cid),
                "side": event.order_side.name, "type": event.order_type.name,
                "px": px, "qty": qty, "commission": commission,
                "liquidity": liq, "ts_ms": ts_ms,
            })
            self.order_log.append({"role": role, "symbol": sym, "event": "FILLED", "px": px, "qty": qty, "liq": liq, "ts_ms": ts_ms})
            if role == "ENT":
                p = self.pending.get(sym)
                if p is None or p["cid"] != cid:
                    return
                self.balance -= commission
                p["filled_qty"] = float(p.get("filled_qty", 0.0)) + qty
                p["filled_notional"] = float(p.get("filled_notional", 0.0)) + px * qty
                p["entry_fees"] = float(p.get("entry_fees", 0.0)) + commission
                if p.get("first_fill_ts_ms") is None:
                    p["first_fill_ts_ms"] = ts_ms
                if p["filled_qty"] >= p["qty"] - max(1e-9, 1e-9 * p["qty"]):
                    self.pending.pop(sym, None)
                    self._open_position(
                        sym, p,
                        p["filled_notional"] / p["filled_qty"],
                        p["filled_qty"], int(p["first_fill_ts_ms"]), p["entry_fees"],
                    )
                return
            pos = self.positions.get(sym)
            if pos is None:
                return
            direction = pos["direction"]
            gross = (px - pos["entry_px"]) * qty * direction
            pos["gross"] += gross
            pos["fees"] += commission
            pos["qty_remaining"] = max(0.0, pos["qty_remaining"] - qty)
            self.balance += gross - commission
            if role == "TP1":
                pos["tp1_filled_qty"] = float(pos.get("tp1_filled_qty", 0.0)) + qty
                self._add_leg(pos, "TP1")
                if pos["qty_remaining"] <= 1e-9:
                    self._maybe_finalize(sym, ts_ms, "TP1" if pos["qty_tp2"] <= 0 else "TP2")
                    return
                tp1_target = pos["qty_tp1"]
                tp1_done = tp1_target <= 0 or pos["tp1_filled_qty"] >= tp1_target - max(1e-9, 1e-9 * max(1.0, tp1_target))
                if tp1_done and not pos["tp1_filled"]:
                    pos["tp1_filled"] = True
                    pos["tp1_cid"] = None
                    pos["tp1_filled_ts_ms"] = ts_ms
                    if self.meta["strategy"].get("tp1_fallback", True) and pos["qty_remaining"] > 0:
                        if sym not in self.trade_subscribed:
                            self.subscribe_trades(self.inst_by_sym[sym])
                            self.trade_subscribed.add(sym)
                # keep SL / SL2 covering the current open quantity at the original SL
                self._replace_sl(sym, pos, pos["qty_remaining"], "SL2" if pos["tp1_filled"] else "SL")
                return
            reason = self._reason_for_role(role)
            self._add_leg(pos, reason)
            self._maybe_finalize(sym, ts_ms, reason)

        def on_trade(self, trade: Any) -> None:
            sym = self.sym_by_inst.get(trade.instrument_id)
            pos = self.positions.get(sym) if sym else None
            if pos is None:
                return
            if not pos["tp1_filled"] or pos["fallback_placed"] or pos["qty_tp2"] <= 0:
                return
            trade_ts_ms = int(trade.ts_event) // 1_000_000
            if trade_ts_ms < int(pos.get("tp1_filled_ts_ms", 0)):
                return
            price = float(trade.price)
            beyond = price > pos["tp1"] if pos["direction"] == 1 else price < pos["tp1"]
            if beyond:
                self._arm_fallback(sym)

        def on_funding_rate(self, funding_rate: Any) -> None:
            sym = self.sym_by_inst.get(funding_rate.instrument_id)
            pos = self.positions.get(sym) if sym else None
            if pos is None or pos["qty_remaining"] <= 0:
                return
            px = self.latest_mark.get(sym, pos["entry_px"])
            qty = pos["qty_remaining"]
            cost = pos["direction"] * qty * px * float(funding_rate.rate)
            pos["funding"] += cost
            pos["funding_events"] = pos.get("funding_events", 0) + 1
            self.balance -= cost
            self.funding_total += cost

        def on_mark_price(self, mark_price: Any) -> None:
            sym = self.sym_by_inst.get(mark_price.instrument_id)
            if sym is not None:
                self.latest_mark[sym] = float(mark_price.value)

        def on_bar(self, bar: Any) -> None:
            ts_ms = int(bar.ts_event) // 1_000_000
            sym = self.sym_by_inst.get(bar.bar_type.instrument_id)
            bar_idx = self._bar_idx(ts_ms)
            if bar_idx != self.last_risk_bar_idx:
                self.last_risk_bar_idx = bar_idx
                self.risk.on_bar(bar_idx, ts_ms, self.balance)
            # cancel expired pending entries (partial fills become positions)
            for s, p in list(self.pending.items()):
                if ts_ms >= int(p["expiry_ts_ms"]):
                    self._expire_pending(s, p, ts_ms)
            # end-of-window flatten
            if (not self.flattened) and ts_ms >= self.flatten_ts_ms:
                self.flattened = True
                for s, p in list(self.pending.items()):
                    self._expire_pending(s, p, ts_ms)
                for s, pos in list(self.positions.items()):
                    if pos["qty_remaining"] <= 1e-9:
                        continue
                    exit_side = OrderSide.SELL if pos["direction"] == 1 else OrderSide.BUY
                    cid = self._cid("CLOSE", s)
                    pos["order_cids"].append(cid)
                    self.submit_order(self.order_factory.market(
                        instrument_id=self.inst_by_sym[s], order_side=exit_side,
                        quantity=self._qty(s, pos["qty_remaining"]),
                        reduce_only=True, client_order_id=cid,
                    ))
            # signals at this timestamp (processed once across symbols)
            self._process_signals(ts_ms)

        def on_order_rejected(self, event: Any) -> None:
            cid = getattr(event, "client_order_id", None)
            self.order_log.append({"event": "REJECTED", "cid": str(cid), "reason": str(event)})
            role, sym = self.roles.get(cid, ("?", "?"))
            if role == "FB":
                pos = self.positions.get(sym)
                if pos is not None and pos["qty_remaining"] > 1e-9 and not pos.get("fb_market_sent"):
                    # A stop whose trigger is already in the market is, for the
                    # live stop-market, an immediately triggered exit.
                    self._fallback_market(sym, pos)

        def on_order_denied(self, event: Any) -> None:
            self.order_log.append({"event": "DENIED", "cid": str(getattr(event, "client_order_id", "")), "reason": str(event)})

    return SMCV5ProductionStrategy


# ---------------------------------------------------------------------------
# Run
# ---------------------------------------------------------------------------

def _summarize_rounds(rounds: list[dict[str, Any]]) -> dict[str, Any]:
    if not rounds:
        return {"trades": 0, "win_rate": 0.0, "net_pnl": 0.0, "gross_pnl": 0.0, "fees": 0.0,
                "funding": 0.0, "net_expectancy": 0.0, "profit_factor": 0.0,
                "max_drawdown": 0.0, "max_drawdown_pct": 0.0}
    net = np.array([_f(r["net_pnl"]) for r in rounds], dtype=float)
    gross = float(sum(_f(r["gross_pnl"]) for r in rounds))
    fees = float(sum(_f(r["fees"]) for r in rounds))
    funding = float(sum(_f(r["funding"]) for r in rounds))
    wins = int(np.sum(net > 0))
    gains = float(net[net > 0].sum())
    losses = float(-net[net < 0].sum())
    pf = gains / losses if losses > 1e-12 else (float("inf") if gains > 0 else 0.0)
    eq = 100000.0
    peak = eq
    max_dd = 0.0
    max_dd_pct = 0.0
    for r in sorted(rounds, key=lambda x: int(x.get("exit_ts_ms", 0))):
        eq += _f(r["net_pnl"])
        peak = max(peak, eq)
        dd = peak - eq
        max_dd = max(max_dd, dd)
        if peak > 0:
            max_dd_pct = max(max_dd_pct, dd / peak)
    return {
        "trades": int(len(rounds)),
        "wins": wins,
        "win_rate": float(wins / len(rounds)),
        "gross_pnl": gross,
        "fees": fees,
        "funding": funding,
        "net_pnl": float(net.sum()),
        "net_expectancy": float(net.mean()),
        "profit_factor": float(pf),
        "max_drawdown": float(max_dd),
        "max_drawdown_pct": float(max_dd_pct),
    }


def run_production(
    prep_dir: Path,
    *,
    catalog_dir: Path,
    tick_root: Path,
    l2_root: Path,
    depth_levels: int = 20,
    depth_interval_ms: int = 1000,
    rebuild_catalog: bool = False,
    log=print,
) -> dict[str, Any]:
    from nautilus_trader.backtest import (
        BacktestDataConfig, BacktestEngineConfig, BacktestNode, BacktestRunConfig, BacktestVenueConfig,
    )
    from nautilus_trader.execution import DefaultFillModel, MakerTakerFeeModel
    from nautilus_trader.model import (
        AccountType, AggregationSource, BarAggregation, BarSpecification, BarType,
        BookType, Currency, NautilusDataType, OmsType, PriceType, TraderId, Venue,
    )
    from nautilus_trader.persistence import DataCatalogConfig
    import nautilus_trader

    meta = json.loads((prep_dir / "meta.json").read_text(encoding="utf-8"))
    sig_df = pd.read_csv(prep_dir / "signals.csv")
    signals_by_ts: dict[int, list[dict[str, Any]]] = {}
    for r in sig_df.to_dict("records"):
        ts = int(r["signal_ts_ms"])
        rec = {
            "symbol": str(r["symbol"]),
            "signal_ts_ms": ts,
            "direction": int(r["direction"]),
            "score": _f(r["score"]), "u": _f(r["u"]), "c": _f(r["c"]),
            "close": _f(r["close"]), "atr": _f(r["atr"]), "sl_dist": _f(r["sl_dist"]),
            "entry_limit": _f(r["entry_limit"]), "sl": _f(r["sl"]),
            "tp1": _f(r["tp1"]), "tp2": _f(r["tp2"]),
            "expiry_ts_ms": int(r["expiry_ts_ms"]),
        }
        signals_by_ts.setdefault(ts, []).append(rec)

    exec_root = Path(meta["paths"]["execution_root"])
    mark_root = Path(meta["paths"]["mark_root"])
    funding_root = Path(meta["paths"]["funding_root"])
    start_ms, end_ms = int(meta["start_ms"]), int(meta["end_ms"])
    start_ns, end_ns = start_ms * 1_000_000, end_ms * 1_000_000

    build = build_catalog(
        meta, catalog_dir=catalog_dir, tick_root=tick_root, l2_root=l2_root,
        exec_root=exec_root, mark_root=mark_root, funding_root=funding_root,
        depth_levels=depth_levels, depth_interval_ms=depth_interval_ms,
        rebuild=rebuild_catalog, log=log,
    )
    flatten_ts_ms = int(build.get("last_bar_ts_ms") or (end_ms - BARS_MS))

    # nautilus instruments/ids/bar types
    inst_by_sym = {}
    inst_id_by_sym = {}
    sym_by_inst = {}
    bar_types = {}
    for sym in meta["symbols"]:
        inst, inst_id = _instrument(sym)
        inst_by_sym[sym] = inst_id
        inst_id_by_sym[sym] = inst_id
        sym_by_inst[inst_id] = sym
        bar_types[sym] = BarType(inst_id, BarSpecification(1, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL)

    cat_cfg = DataCatalogConfig(path=str(catalog_dir), name="prod", read_only=True)
    data_cfgs: list[Any] = []
    for sym in meta["symbols"]:
        inst_id = inst_id_by_sym[sym]
        data_cfgs.append(BacktestDataConfig(
            data_type=NautilusDataType.Bar, catalog=cat_cfg, instrument_id=inst_id,
            bar_spec=BarSpecification(1, BarAggregation.MINUTE, PriceType.LAST),
            start_time=start_ns, end_time=end_ns,
        ))
        data_cfgs.append(BacktestDataConfig(
            data_type=NautilusDataType.TradeTick, catalog=cat_cfg, instrument_id=inst_id,
            start_time=start_ns, end_time=end_ns,
        ))
        data_cfgs.append(BacktestDataConfig(
            data_type=NautilusDataType.OrderBookDepth, catalog=cat_cfg, instrument_id=inst_id,
            start_time=start_ns, end_time=end_ns,
        ))
        data_cfgs.append(BacktestDataConfig(
            data_type=NautilusDataType.MarkPriceUpdate, catalog=cat_cfg, instrument_id=inst_id,
            start_time=start_ns, end_time=end_ns,
        ))
        data_cfgs.append(BacktestDataConfig(
            data_type=NautilusDataType.FundingRateUpdate, catalog=cat_cfg, instrument_id=inst_id,
            start_time=start_ns, end_time=end_ns,
        ))

    usdt = Currency.from_str("USDT")
    venue_cfg = BacktestVenueConfig(
        name="BYBIT", oms_type=OmsType.NETTING, account_type=AccountType.MARGIN,
        starting_balances=[f"{_f(meta['risk']['initial_equity']):.2f} USDT"],
        base_currency=usdt, default_leverage=Decimal(str(meta["risk"]["leverage"])),
        book_type=BookType.L2_MBP,
        fee_model=MakerTakerFeeModel(MAKER_FEE_RATE, TAKER_FEE_RATE),
        fill_model=DefaultFillModel(),
        bar_execution=False, trade_execution=True,
    )
    engine_cfg = BacktestEngineConfig(trader_id=TraderId("BACKTESTER-001"), bypass_logging=True)
    run_cfg = BacktestRunConfig(
        venues=[venue_cfg], data=data_cfgs, engine=engine_cfg,
        id="smc-prod", start=start_ns, end=end_ns,
        raise_exception=True, dispose_on_completion=False,
    )
    node = BacktestNode([run_cfg])
    t0 = time.time()
    node.build()
    StrategyCls = _make_strategy_class()
    strat = StrategyCls()
    strat.configure(
        meta=meta, signals_by_ts=signals_by_ts, sym_by_inst=sym_by_inst,
        inst_by_sym=inst_by_sym, bar_types=bar_types, flatten_ts_ms=flatten_ts_ms,
    )
    node.add_strategy("smc-prod", strat)
    results = node.run()
    elapsed = time.time() - t0
    res = results[0] if results else None
    summary = dict(res.summary) if res is not None else {}
    end_balance = None
    for k, v in summary.items():
        if k.endswith("balance.USDT.total"):
            try:
                end_balance = float(str(v).split()[0])
            except Exception:  # noqa: BLE001
                pass
    account_pnl = (end_balance - float(meta["risk"]["initial_equity"])) if end_balance is not None else None
    metrics = _summarize_rounds(strat.rounds)
    reference = None
    ref_metrics_path = prep_dir / "reference_metrics.json"
    ref_rounds_path = prep_dir / "reference_rounds.csv"
    if ref_metrics_path.exists():
        ref_metrics = json.loads(ref_metrics_path.read_text(encoding="utf-8"))
        reference = {
            "metrics": ref_metrics,
            "n_rounds": int(len(pd.read_csv(ref_rounds_path))) if ref_rounds_path.exists() else None,
        }
        reference["delta_net_pnl"] = metrics["net_pnl"] - _f(ref_metrics.get("net_pnl"))
        reference["delta_trades"] = metrics["trades"] - int(ref_metrics.get("trades", 0))
        reference["delta_win_rate"] = metrics["win_rate"] - _f(ref_metrics.get("win_rate"))
    pnl_matches_account = bool(
        account_pnl is not None
        and abs(float(metrics["net_pnl"]) - float(account_pnl)) <= max(0.05, 1e-5 * max(1.0, abs(float(account_pnl))))
    )
    report = {
        "schema": "smc.e2e.nautilus_prod_backtest.v1",
        "python": sys.version.split()[0],
        "nautilus_version": getattr(nautilus_trader, "__version__", "unknown"),
        "expected_version": EXPECTED_VERSION,
        "scope": "Nautilus v2 BacktestNode + ParquetDataCatalog production-window run on real 1m/mark/funding + full trade ticks + L2 depth snapshots",
        "window": {"start_ms": start_ms, "end_ms": end_ms, "start_utc": _iso(start_ms), "end_utc": _iso(end_ms)},
        "meta": meta,
        "catalog": {**build, "catalog_dir": str(catalog_dir), "reference_used_depth": {"depth_levels": depth_levels, "depth_interval_ms": depth_interval_ms}},
        "n_signals": int(len(sig_df)),
        "strategy": {
            "fills": strat.fills,
            "rounds": strat.rounds,
            "signals": strat.signal_log,
            "orders": strat.order_log,
            "funding_total": strat.funding_total,
        },
        "metrics": metrics,
        "reference": reference,
        "nautilus_account": {
            "end_balance": end_balance,
            "account_pnl": account_pnl,
            "summary": summary,
            "iterations": int(res.iterations) if res is not None else None,
            "total_orders": int(res.total_orders) if res is not None else None,
            "total_positions": int(res.total_positions) if res is not None else None,
            "elapsed_sec": round(elapsed, 2),
        },
        "checks": {
            "version_pinned": getattr(nautilus_trader, "__version__", "unknown") == EXPECTED_VERSION,
            "backtest_result_present": res is not None,
            "fills_recorded": len(strat.fills) > 0,
            "no_bar_execution": True,
            "rounds_observed": len(strat.rounds) > 0,
            "pnl_matches_account": pnl_matches_account,
        },
        "pass": bool(res is not None and len(strat.rounds) > 0 and pnl_matches_account),
        "generated_utc": datetime.now(timezone.utc).isoformat(),
    }
    if strat.rounds:
        pd.DataFrame(strat.rounds).to_csv(prep_dir / "nautilus_rounds.csv", index=False)
    if strat.fills:
        pd.DataFrame(strat.fills).to_csv(prep_dir / "nautilus_fills.csv", index=False)
    try:
        node.dispose()
    except Exception:  # noqa: BLE001
        pass
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Nautilus v2 production BacktestNode run")
    parser.add_argument("--prep", required=True, help="directory containing meta.json + signals.csv")
    parser.add_argument("--out", required=True, help="report JSON path")
    parser.add_argument("--catalog", default=None)
    parser.add_argument("--tick-root", default=None)
    parser.add_argument("--l2-root", default=None)
    parser.add_argument("--depth-levels", type=int, default=20)
    parser.add_argument("--depth-interval-ms", type=int, default=1000)
    parser.add_argument("--rebuild-catalog", action="store_true")
    args = parser.parse_args(argv)
    prep_dir = Path(args.prep).resolve()
    meta = json.loads((prep_dir / "meta.json").read_text(encoding="utf-8"))
    catalog_dir = Path(args.catalog).resolve() if args.catalog else (prep_dir / "catalog")
    tick_root = Path(args.tick_root).resolve() if args.tick_root else (REPO_ROOT / "data_staging" / "bybit_ticks")
    l2_root = Path(args.l2_root).resolve() if args.l2_root else (REPO_ROOT / "data_staging" / "bybit_l2")
    report = run_production(
        prep_dir, catalog_dir=catalog_dir, tick_root=tick_root, l2_root=l2_root,
        depth_levels=args.depth_levels, depth_interval_ms=args.depth_interval_ms,
        rebuild_catalog=args.rebuild_catalog,
        log=lambda msg: print(msg, flush=True),
    )
    out = Path(args.out)
    if not out.is_absolute():
        out = REPO_ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({
        "pass": report["pass"],
        "n_signals": report["n_signals"],
        "metrics": report["metrics"],
        "reference": (report.get("reference") or {}).get("metrics"),
        "account_pnl": report["nautilus_account"].get("account_pnl"),
        "fills": len(report["strategy"]["fills"]),
        "rounds": len(report["strategy"]["rounds"]),
        "out": str(out),
    }, indent=2, sort_keys=True))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
