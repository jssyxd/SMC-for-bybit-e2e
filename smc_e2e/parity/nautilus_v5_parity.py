#!/usr/bin/env python
"""NautilusTrader v2 full V5 execution parity fixtures (run under Python 3.14).

Compares Nautilus ``BacktestEngine`` fills/commissions/account balance against
the pure-Python 1m label reference (``smc_e2e.labels.triple_barrier``) for the
SMC v5 exit machine:

  entry LIMIT maker -> TP1 LIMIT maker 30% -> TP2 MARKET_IF_TOUCHED taker 70%
  / SL STOP_MARKET taker / TP1 fallback STOP_MARKET taker after price trades
  beyond TP1; no breakeven; FundingRateUpdate settlement.

Fixtures: fallback, fallback adverse-gap, same-bar TP1+TP2, SL, SL gap,
short TP1+TP2, entry expiry/no-fill, minQty split, funding settlement.

Run:
  /home/da/.venvs/nautilus-v2/bin/python smc_e2e/parity/nautilus_v5_parity.py \
      --out reports/nautilus_v5_parity.json
"""
from __future__ import annotations

import argparse
import json
import math
import sys
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from smc_e2e.config import default_config  # noqa: E402
from smc_e2e.labels.triple_barrier import simulate_trade  # noqa: E402
from smc_e2e.risk.engine import BYBIT_SPECS, MAKER_FEE_RATE, TAKER_FEE_RATE, round_price, split_exit_qty  # noqa: E402

EXPECTED_VERSION = "2.0.0rc12"
T0_MS = int(datetime(2026, 12, 20, 0, 0, tzinfo=timezone.utc).timestamp() * 1000)
QTY = 0.100  # BTCUSDT min notional satisfied
UNIT = 0.1
FUNDING_TS_MS = T0_MS + 10 * 60_000


@dataclass
class Fixture:
    name: str
    direction: int
    rows: list[tuple[float, float, float, float]]
    qty: float = QTY
    funding_rate: float | None = None
    min_qty_mode: bool = False
    t0_ms: int = T0_MS
    price_scale: float = 1.0
    note: str = ""


def _levels(direction: int, qty: float, spec: dict[str, Any], price_scale: float = 1.0) -> dict[str, Any]:
    close, atr = 100.0 * price_scale, 1.0 * price_scale
    sl_dist = max(1.5 * atr, 0.005 * close)
    entry = round_price(close - direction * 0.20 * atr, spec)
    sl = round_price(entry - direction * sl_dist, spec)
    tp1 = round_price(entry + direction * 1.5 * sl_dist, spec)
    tp2 = round_price(entry + direction * 2.0 * sl_dist, spec)
    q1, q2 = split_exit_qty(qty, spec, 0.30)
    return {"entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "sl_dist": sl_dist,
            "qty": qty, "qty_tp1": q1, "qty_tp2": q2}


def _fixtures() -> list[Fixture]:
    flat = (100.0, 100.2, 99.9, 100.0)
    fill = (100.0, 100.1, 99.7, 99.9)
    return [
        Fixture("v5_fallback_long", 1, [
            flat, fill,
            (99.9, 102.6, 99.9, 102.4),
            (102.4, 102.6, 102.0, 102.1),
            (102.1, 102.3, 101.8, 102.0),
            (102.0, 102.2, 101.8, 102.0),
        ], note="TP1 limit maker then fallback stop-market at TP1"),
        Fixture("v5_fallback_gap_long", 1, [
            flat, fill,
            (99.9, 102.6, 99.9, 102.4),
            (101.5, 101.8, 101.4, 101.6),
            (101.6, 101.8, 101.4, 101.5),
        ], note="fallback adverse gap fills at open"),
        Fixture("v5_tp1_tp2_long", 1, [
            flat, fill,
            (99.9, 103.0, 99.9, 102.9),
            (102.5, 102.8, 102.2, 102.6),
            (102.6, 102.8, 102.4, 102.5),
        ], note="same 1m bar TP1 maker + TP2 market-if-touched taker"),
        Fixture("v5_tp1_then_original_sl_long", 1, [
            flat, fill,
            (99.9, 102.0, 99.9, 102.0),  # TP1 touched exactly, never strictly beyond
            (102.0, 102.0, 98.0, 98.5),  # original SL 98.3 stays (no breakeven)
            (98.5, 98.8, 98.2, 98.4),
        ], note="TP1 filled without beyond -> fallback unarmed; original SL 70% fills"),
        Fixture("v5_sl_long", 1, [
            flat, fill,
            (99.9, 100.2, 98.0, 98.5),
            (98.5, 98.8, 98.2, 98.4),
        ], note="stop-market SL"),
        Fixture("v5_sl_gap_long", 1, [
            flat, fill,
            (97.5, 97.8, 97.0, 97.2),
            (97.2, 97.5, 97.0, 97.1),
        ], note="SL adverse gap fills at open"),
        Fixture("v5_tp1_tp2_short", -1, [
            flat,
            (100.0, 100.3, 99.8, 100.1),
            (100.1, 101.0, 97.0, 97.5),
            (97.5, 97.8, 97.3, 97.4),
        ], note="short TP1 limit + TP2 market-if-touched"),
        Fixture("v5_entry_expiry", 1, [flat] * 50, note="no entry touch within 45m"),
        Fixture("v5_min_qty", 1, [
            flat, fill,
            (99.9, 102.6, 99.9, 102.4),
            (102.4, 102.6, 102.0, 102.1),
        ], qty=0.001, min_qty_mode=True, price_scale=1000.0,
            note="min_qty position (price scaled 1000x for Bybit minNotional): TP1 full qty, no TP2"),
        Fixture("v5_funding_long", 1, [
            flat,
            fill,
            # minutes 3..10 flat around 100 until funding settlement at t0+10m
            (100.0, 100.2, 99.9, 100.0),
            (100.0, 100.2, 99.9, 100.0),
            (100.0, 100.2, 99.9, 100.0),
            (100.0, 100.2, 99.9, 100.0),
            (100.0, 100.2, 99.9, 100.0),
            (100.0, 100.2, 99.9, 100.0),
            (100.0, 100.2, 99.9, 100.0),
            (100.0, 100.2, 99.9, 100.0),
            (100.0, 100.2, 99.9, 100.0),  # minute 10 close = funding ts
            (99.9, 103.0, 99.9, 102.9),   # minute 11 TP1+TP2 exit
            (102.5, 102.8, 102.2, 102.6),
        ], funding_rate=0.001, note="FundingRateUpdate settled on open position"),
    ]


def _bars_dfs(fx: Fixture) -> tuple[Any, Any, Any]:
    import pandas as pd

    sc = float(fx.price_scale)
    sig = pd.DataFrame([{
        "close_ms": fx.t0_ms, "open": 100.0 * sc, "high": 100.5 * sc, "low": 99.9 * sc,
        "close": 100.0 * sc, "volume": 10.0, "atr_fast": 1.0 * sc,
        "score_long": 90.0, "score_short": 15.0, "u": 0.20, "C": 0.20,
        "b_bull": 0.60, "b_bear": 0.10, "ready": True,
    }])
    recs = []
    for k, (o, h, l, c) in enumerate(fx.rows, start=1):
        cms = fx.t0_ms + k * 60_000
        recs.append({"timestamp": cms - 60_000, "close_ms": cms,
                     "open": o * sc, "high": h * sc, "low": l * sc, "close": c * sc, "volume": 100.0})
    exec_df = pd.DataFrame(recs)
    mark_df = exec_df[["timestamp", "close_ms", "close"]].copy()
    # mark price equals close in these fixtures (Nautilus settling on last price)
    return sig, exec_df, mark_df


def _reference(fx: Fixture, sig: Any, exec_df: Any, mark_df: Any) -> dict[str, Any]:
    import pandas as pd
    from dataclasses import replace

    base = default_config()
    cfg = replace(
        base,
        data=replace(base.data, execution_timeframe="1m"),
        costs=replace(base.costs, include_funding=bool(fx.funding_rate is not None)),
    )
    funding = None
    if fx.funding_rate is not None:
        funding = pd.DataFrame({
            "ts_event": [FUNDING_TS_MS],
            "funding_rate": [fx.funding_rate],
            "funding_interval_hours": [8],
        })
    res = simulate_trade(
        sig, "BTCUSDT", 0, fx.direction, cfg, funding=funding,
        bars_1m=exec_df, mark_1m=mark_df if fx.funding_rate is not None else None,
    )
    return res


def _run_nautilus(fx: Fixture, exec_df: Any, spec: dict[str, Any], levels: dict[str, Any]) -> dict[str, Any]:
    from nautilus_trader.backtest import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.execution import DefaultFillModel, MakerTakerFeeModel
    from nautilus_trader.model import (
        AccountType, AggregationSource, Bar, BarAggregation, BarSpecification, BarType,
        ClientOrderId, CryptoPerpetual, Currency, FundingRateUpdate, InstrumentId, Money,
        OmsType, OrderSide, Price, Quantity, StrategyId, Symbol, TimeInForce, TraderId,
        Venue, PriceType,
    )
    from nautilus_trader.trading import Strategy, StrategyConfig

    venue = Venue("BYBIT")
    usdt = Currency.from_str("USDT")
    btc = Currency.from_str("BTC")
    inst_id = InstrumentId(Symbol("BTCUSDT-LINEAR"), venue)
    pp, sp = int(spec["price_precision"]), int(spec["size_precision"])
    inst = CryptoPerpetual(
        instrument_id=inst_id, raw_symbol=Symbol("BTCUSDT"),
        base_currency=btc, quote_currency=usdt, settlement_currency=usdt, is_inverse=False,
        price_precision=pp, size_precision=sp,
        price_increment=Price.from_str(str(spec["price_increment"])),
        size_increment=Quantity.from_str(str(spec["size_increment"])),
        ts_event=0, ts_init=0, multiplier=Quantity.from_str("1"),
        lot_size=Quantity.from_str(str(spec["min_qty"])),
        max_quantity=Quantity.from_str(str(spec["max_qty"])),
        min_quantity=Quantity.from_str(str(spec["min_qty"])),
        min_notional=Money(float(spec["min_notional"]), usdt),
        max_price=Price.from_str("1000000"), min_price=Price.from_str("0.1"),
        margin_init=Decimal("0.3333333333"), margin_maint=Decimal("0.1"),
    )
    bar_type = BarType(inst_id, BarSpecification(1, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL)
    roles: dict[Any, str] = {}
    d = int(fx.direction)
    entry_side = OrderSide.BUY if d == 1 else OrderSide.SELL
    exit_side = OrderSide.SELL if d == 1 else OrderSide.BUY
    expiry_ms = fx.t0_ms + 45 * 60_000
    min_qty_mode = bool(fx.min_qty_mode)

    class V5Parity(Strategy):
        def __init__(self) -> None:
            super().__init__(config=StrategyConfig(strategy_id=StrategyId("V5-PARITY"), order_id_tag="001"))
            self.fills: list[dict[str, Any]] = []
            self.entered = False
            self.entry_filled = False
            self.entry_cid = None
            self.sl_cid = None
            self.tp1_cid = None
            self.tp1_filled = False
            self.fallback_placed = False
            self.latest_bar = None
            self.seq = 0

        def _cid(self, role: str):
            self.seq += 1
            cid = ClientOrderId(f"V5-{role}-{self.seq}")
            roles[cid] = role
            return cid

        def _qty(self, q: float) -> Quantity:
            return Quantity.from_str(f"{q:.{sp}f}")

        def _px(self, p: float) -> Price:
            return Price.from_str(f"{p:.{max(1, pp)}f}")

        def _arm_fallback(self, bar=None) -> None:
            if not self.tp1_filled or self.fallback_placed or min_qty_mode:
                return
            bar = bar or self.latest_bar
            if bar is None:
                return
            beyond = (float(bar.high) > levels["tp1"]) if d == 1 else (float(bar.low) < levels["tp1"])
            if beyond:
                self.fallback_placed = True
                cid = self._cid("FB")
                self.submit_order(self.order_factory.stop_market(
                    instrument_id=inst_id, order_side=exit_side,
                    quantity=self._qty(levels["qty_tp2"]), trigger_price=self._px(levels["tp1"]),
                    time_in_force=TimeInForce.GTC, reduce_only=True, client_order_id=cid,
                ))

        def on_start(self) -> None:
            self.subscribe_bars(bar_type)
            self.entry_cid = self._cid("ENT")
            self.submit_order(self.order_factory.limit(
                instrument_id=inst_id, order_side=entry_side,
                quantity=self._qty(levels["qty"]), price=self._px(levels["entry"]),
                time_in_force=TimeInForce.GTC, client_order_id=self.entry_cid,
            ))
            self.entered = True

        def on_bar(self, bar: Any) -> None:
            self.latest_bar = bar
            ts_ms = int(bar.ts_event) // 1_000_000
            if (not self.entry_filled) and ts_ms > expiry_ms:
                # cancel unfilled entry after the 3x15m validity window
                try:
                    self.cancel_order(self.entry_cid)
                except Exception:
                    pass
            if self.tp1_filled and not self.fallback_placed:
                self._arm_fallback(bar)

        def on_order_filled(self, event: Any) -> None:
            role = roles.get(event.client_order_id, "?")
            commission = float(event.commission) if event.commission is not None else 0.0
            self.fills.append({
                "role": role, "side": event.order_side.name, "type": event.order_type.name,
                "px": float(event.last_px), "qty": float(event.last_qty),
                "commission": commission, "liquidity": event.liquidity_side.name,
                "ts_ms": int(event.ts_event) // 1_000_000,
            })
            if role == "ENT":
                self.entry_filled = True
                self.tp1_cid = self._cid("TP1")
                self.submit_order(self.order_factory.limit(
                    instrument_id=inst_id, order_side=exit_side,
                    quantity=self._qty(levels["qty_tp1"]), price=self._px(levels["tp1"]),
                    time_in_force=TimeInForce.GTC, reduce_only=True, client_order_id=self.tp1_cid,
                ))
                self.sl_cid = self._cid("SL")
                self.submit_order(self.order_factory.stop_market(
                    instrument_id=inst_id, order_side=exit_side,
                    quantity=self._qty(levels["qty"]), trigger_price=self._px(levels["sl"]),
                    time_in_force=TimeInForce.GTC, reduce_only=True, client_order_id=self.sl_cid,
                ))
                if levels["qty_tp2"] > 0:
                    self._cid("TP2")
                    self.submit_order(self.order_factory.market_if_touched(
                        instrument_id=inst_id, order_side=exit_side,
                        quantity=self._qty(levels["qty_tp2"]), trigger_price=self._px(levels["tp2"]),
                        time_in_force=TimeInForce.GTC, reduce_only=True,
                    ))
            elif role == "TP1":
                self.tp1_filled = True
                if min_qty_mode or levels["qty_tp2"] <= 0:
                    self.cancel_all_orders()
                    return
                self.cancel_order(self.sl_cid)
                sl2 = self._cid("SL2")
                self.sl_cid = sl2
                self.submit_order(self.order_factory.stop_market(
                    instrument_id=inst_id, order_side=exit_side,
                    quantity=self._qty(levels["qty_tp2"]), trigger_price=self._px(levels["sl"]),
                    time_in_force=TimeInForce.GTC, reduce_only=True, client_order_id=sl2,
                ))
                self._arm_fallback()
            elif role in ("FB", "TP2", "SL", "SL2"):
                self.cancel_all_orders()

    strategy = V5Parity()
    engine = BacktestEngine(config=BacktestEngineConfig(trader_id=TraderId("BACKTESTER-001"), bypass_logging=True))
    engine.add_venue(
        venue=venue, oms_type=OmsType.NETTING, account_type=AccountType.MARGIN,
        starting_balances=[Money(100000, usdt)], base_currency=usdt, default_leverage=3.0,
        fee_model=MakerTakerFeeModel(MAKER_FEE_RATE, TAKER_FEE_RATE), fill_model=DefaultFillModel(),
    )
    engine.add_instrument(inst)
    bars = []
    for i, rec in enumerate(exec_df.itertuples(index=False)):
        ts_ns = int(rec.close_ms) * 1_000_000
        bars.append(Bar(
            bar_type, self_px(rec.open, pp), self_px(rec.high, pp), self_px(rec.low, pp),
            self_px(rec.close, pp), Quantity.from_str("100.000"), ts_ns, ts_ns,
        ))
    engine.add_data(bars)
    if fx.funding_rate is not None:
        fns = FUNDING_TS_MS * 1_000_000
        engine.add_data([FundingRateUpdate(
            instrument_id=inst_id, rate=Decimal(str(fx.funding_rate)),
            ts_event=fns, ts_init=fns, interval=480, next_funding_ns=fns,
        )])
    engine.add_strategy(strategy)
    start_ns = int(exec_df.iloc[0].close_ms) * 1_000_000
    end_ns = int(exec_df.iloc[-1].close_ms) * 1_000_000 + 60_000_000_000
    engine.run(start=start_ns, end=end_ns)
    result = engine.get_result()
    summary = result.summary
    total = summary.get("account.BYBIT.balance.USDT.total")
    end_balance = float(str(total).split()[0]) if total else None
    open_positions = int(summary.get("positions.open", "0") or 0)
    engine.dispose()
    return {
        "fills": strategy.fills,
        "summary": summary,
        "end_balance": end_balance,
        "open_positions": open_positions,
        "total_orders": int(result.total_orders),
    }


def self_px(value: float, precision: int):
    from nautilus_trader.model import Price
    return Price.from_str(f"{float(value):.{max(1, int(precision))}f}")


def _compare(fx: Fixture, ref: dict[str, Any], naut: dict[str, Any], levels: dict[str, Any]) -> dict[str, Any]:
    checks: dict[str, bool] = {}
    fills = naut["fills"]
    roles = [f["role"] for f in fills]
    if not ref.get("filled"):
        checks["no_fill_matches"] = len(fills) == 0
        return {"checks": checks, "pass": all(checks.values())}
    expected_legs = ref.get("legs", [])
    if fx.min_qty_mode:
        exp_q1, exp_q2 = split_exit_qty(fx.qty, BYBIT_SPECS["BTCUSDT"], 0.30)
        checks["min_qty_entry"] = bool(
            len(fills) >= 1 and fills[0]["role"] == "ENT" and abs(fills[0]["qty"] - fx.qty) < 1e-12
            and fills[0]["liquidity"] == "MAKER"
        )
        checks["min_qty_tp1_full"] = bool(
            len(fills) == 1 + (1 if exp_q1 > 0 else 0)
            and exp_q2 == 0.0
            and any(f["role"] == "TP1" and abs(f["qty"] - exp_q1) < 1e-12 and f["liquidity"] == "MAKER" for f in fills[1:])
        )
        checks["min_qty_no_tp2"] = not any(f["role"] in ("TP2", "FB") for f in fills)
        checks["position_closed"] = int(naut["open_positions"]) == 0
        return {"checks": checks, "pass": all(checks.values()),
                "expected_net": None, "actual_net": float(naut["end_balance"]) - 100000.0 if naut["end_balance"] is not None else None}
    checks["fill_count"] = len(fills) == 1 + len(expected_legs)
    if len(fills) >= 1:
        checks["entry_maker_price"] = bool(
            fills[0]["role"] == "ENT" and fills[0]["type"] == "LIMIT"
            and fills[0]["liquidity"] == "MAKER"
            and abs(fills[0]["px"] - levels["entry"]) < 1e-9
            and abs(fills[0]["commission"] - levels["entry"] * fx.qty * MAKER_FEE_RATE) < 1e-7
        )
    exit_fills = fills[1:]
    checks["exit_roles"] = len(exit_fills) == len(expected_legs)
    if len(exit_fills) == len(expected_legs) and exit_fills:
        price_ok = True
        fee_ok = True
        for nf, leg in zip(exit_fills, expected_legs):
            # leg qty is per 1 unit; scale to fixture qty
            exp_qty = float(leg["qty"]) * fx.qty
            is_maker = bool(leg["reason"] == "TP1")
            exp_fee = float(leg["px"]) * exp_qty * (MAKER_FEE_RATE if is_maker else TAKER_FEE_RATE)
            if abs(nf["px"] - float(leg["px"])) > 1e-6 or abs(nf["qty"] - exp_qty) > 1e-9:
                price_ok = False
            if abs(nf["commission"] - exp_fee) > 1e-6:
                fee_ok = False
            if nf["liquidity"] != ("MAKER" if is_maker else "TAKER"):
                fee_ok = False
        checks["exit_prices_qtys_match"] = price_ok
        checks["exit_fees_liquidity_match"] = fee_ok
    if fx.min_qty_mode:
        exp_q1, exp_q2 = split_exit_qty(fx.qty, BYBIT_SPECS["BTCUSDT"], 0.30)
        checks["min_qty_split_matches"] = bool(
            abs(levels["qty_tp1"] - exp_q1) < 1e-12 and abs(levels["qty_tp2"] - exp_q2) < 1e-12
            and len(fills) == 1 + (1 if exp_q1 > 0 else 0) + (1 if exp_q2 > 0 else 0)
            and not any(f["role"] in ("TP2", "FB") for f in fills)
        )
    else:
        # compare total net PnL scaled to fixture qty (mark price = close)
        expected_net = float(ref["gross_r"] - ref["fee_r"] - ref["funding_r"]) * levels["sl_dist"] * fx.qty
        actual_net = float(naut["end_balance"]) - 100000.0
        checks["net_pnl_matches_reference"] = bool(abs(actual_net - expected_net) <= max(2e-5, 1e-5 * abs(expected_net)))
        checks["position_closed"] = int(naut["open_positions"]) == 0
    return {
        "checks": checks,
        "pass": all(checks.values()),
        "expected_net": None if fx.min_qty_mode else float(
            (ref["gross_r"] - ref["fee_r"] - ref["funding_r"]) * levels["sl_dist"] * fx.qty
        ),
        "actual_net": float(naut["end_balance"]) - 100000.0 if naut["end_balance"] is not None else None,
        "reference": {k: ref.get(k) for k in ("filled", "exit_reason", "entry_px", "entry_ts_ms", "exit_ts_ms", "gross_r", "fee_r", "funding_r", "net_r")},
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NautilusTrader v2 V5 full parity fixtures")
    parser.add_argument("--out", default="reports/nautilus_v5_parity.json")
    parser.add_argument("--expected-version", default=EXPECTED_VERSION)
    args = parser.parse_args(argv)
    import nautilus_trader

    version = getattr(nautilus_trader, "__version__", "unknown")
    spec = BYBIT_SPECS["BTCUSDT"]
    results: dict[str, Any] = {}
    all_checks: dict[str, bool] = {"nautilus_version_pinned": version == args.expected_version}
    for fx in _fixtures():
        levels = _levels(fx.direction, fx.qty, spec, fx.price_scale)
        sig, exec_df, mark_df = _bars_dfs(fx)
        ref = _reference(fx, sig, exec_df, mark_df)
        naut = _run_nautilus(fx, exec_df, spec, levels)
        cmp = _compare(fx, ref, naut, levels)
        results[fx.name] = {
            "direction": fx.direction,
            "qty": fx.qty,
            "note": fx.note,
            "levels": levels,
            "pass": cmp["pass"],
            "checks": cmp["checks"],
            "comparison": cmp,
            "nautilus_fills": naut["fills"],
            "nautilus_summary": naut["summary"],
        }
        all_checks[f"fixture_{fx.name}"] = bool(cmp["pass"])
    report = {
        "schema": "smc.e2e.nautilus_v5_parity.v1",
        "python": sys.version.split()[0],
        "nautilus_version": version,
        "expected_version": args.expected_version,
        "scope": "Nautilus v2 BacktestEngine V5 exit-machine parity against 1m label reference",
        "fixtures": results,
        "checks": all_checks,
        "pass": all(all_checks.values()),
        "generated_utc": datetime.now(timezone.utc).isoformat(),
    }
    out = Path(args.out)
    if not out.is_absolute():
        out = REPO_ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"pass": report["pass"], "checks": all_checks, "out": str(out)}, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
