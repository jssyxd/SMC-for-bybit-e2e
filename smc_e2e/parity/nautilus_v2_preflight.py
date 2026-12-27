#!/usr/bin/env python
"""NautilusTrader v2 preflight/parity harness (run with Python 3.13/3.14).

This is the *next-stage* parity bridge: it verifies the isolated Nautilus v2
environment, Bybit adapter/BacktestNode availability, protected policy read,
and runs a deterministic Bybit linear-perpetual fixture through
``BacktestEngine`` for BTCUSDT / ETHUSDT / BNBUSDT using Bybit fees
(maker 2.0 bps / taker 5.5 bps).  The fixture checks maker limit entry and
taker market exit fill prices/commissions against the pure-Python spec.

Full V5 TP1/TP2/SL/fallback/funding parity is specified in
``docs/E2E_NEXT_STAGE_SPEC.md`` and is NOT claimed by this preflight.  The
report records exactly which checks ran.

Run:
  /home/da/.venvs/nautilus-v2/bin/python smc_e2e/parity/nautilus_v2_preflight.py \
      --out reports/nautilus_v2_preflight.json
"""
from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[2]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

EXPECTED_VERSION = "2.0.0rc12"


def _policy_info() -> dict[str, Any]:
    proc = subprocess.run(
        ["/usr/bin/python3", "/opt/smc-governance/gatekeeper.py", "info"],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError(f"gatekeeper info failed: {proc.stdout} {proc.stderr}")
    return json.loads(proc.stdout)


def _run_symbol_fixture(sym: str, spec: dict[str, Any], maker_rate: float, taker_rate: float) -> dict[str, Any]:
    from nautilus_trader.backtest import BacktestEngine, BacktestEngineConfig
    from nautilus_trader.execution import DefaultFillModel, MakerTakerFeeModel
    from nautilus_trader.model import (
        AccountType, AggregationSource, Bar, BarAggregation, BarSpecification, BarType,
        CryptoPerpetual, Currency, InstrumentId, Money, OmsType, OrderSide, Price,
        Quantity, StrategyId, Symbol, TraderId, Venue, PriceType, TimeInForce,
    )
    from nautilus_trader.trading import Strategy, StrategyConfig

    venue = Venue("BYBIT")
    usdt = Currency.from_str("USDT")
    base = Currency.from_str(spec["base"])
    inst_id = InstrumentId(Symbol(f"{sym}-LINEAR"), venue)
    pp, sp = int(spec["price_precision"]), int(spec["size_precision"])
    qty = {"BTCUSDT": "0.100", "ETHUSDT": "1.00", "BNBUSDT": "10.00"}[sym]
    vol = {"BTCUSDT": "100.000", "ETHUSDT": "100.00", "BNBUSDT": "100.00"}[sym]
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
    bar_type = BarType(inst_id, BarSpecification(1, BarAggregation.MINUTE, PriceType.LAST), AggregationSource.EXTERNAL)

    class ParityStrategy(Strategy):
        def __init__(self) -> None:
            super().__init__(config=StrategyConfig(strategy_id=StrategyId(f"PARITY-{sym}"), order_id_tag="001"))
            self.entered = False
            self.exited = False
            self.fills: list[dict[str, Any]] = []

        def on_start(self) -> None:
            self.subscribe_bars(bar_type)

        def on_bar(self, bar: Any) -> None:
            if not self.entered:
                order = self.order_factory.limit(
                    instrument_id=inst_id,
                    order_side=OrderSide.BUY,
                    quantity=Quantity.from_str(qty),
                    price=Price.from_str("99.0"),
                    time_in_force=TimeInForce.GTC,
                )
                self.submit_order(order)
                self.entered = True

        def on_order_filled(self, event: Any) -> None:
            self.fills.append({
                "order_side": event.order_side.name,
                "order_type": event.order_type.name,
                "last_px": str(event.last_px),
                "last_px_float": float(event.last_px),
                "last_qty": str(event.last_qty),
                "commission": str(event.commission),
                "commission_amount": float(event.commission),
                "liquidity_side": event.liquidity_side.name,
                "ts_event": int(event.ts_event),
            })
            if not self.exited and event.order_side.name == "BUY":
                exit_order = self.order_factory.market(
                    instrument_id=inst_id,
                    order_side=OrderSide.SELL,
                    quantity=Quantity.from_str(qty),
                    reduce_only=True,
                )
                self.submit_order(exit_order)
                self.exited = True

    strategy = ParityStrategy()
    engine = BacktestEngine(config=BacktestEngineConfig(
        trader_id=TraderId("BACKTESTER-001"), bypass_logging=True,
    ))
    engine.add_venue(
        venue=venue,
        oms_type=OmsType.NETTING,
        account_type=AccountType.MARGIN,
        starting_balances=[Money(100000, usdt)],
        base_currency=usdt,
        default_leverage=3.0,
        fee_model=MakerTakerFeeModel(maker_rate, taker_rate),
        fill_model=DefaultFillModel(),
    )
    engine.add_instrument(inst)
    start = datetime(2026, 12, 20, tzinfo=timezone.utc)
    rows = [
        (99.5, 100.5, 99.1, 100.2),   # signal bar (not used for entry fill)
        (100.0, 100.2, 98.8, 99.5),   # limit buy 99.0 fills (maker); market exit at close 99.5
        (99.5, 101.0, 99.2, 100.8),
        (100.8, 101.0, 100.5, 100.9),
    ]
    bars = []
    for i, (o, h, l, c) in enumerate(rows):
        ts = int((start + timedelta(minutes=i + 1)).timestamp() * 1e9)
        bars.append(Bar(
            bar_type,
            Price.from_str(f"{o:.{max(1, pp)}f}"),
            Price.from_str(f"{h:.{max(1, pp)}f}"),
            Price.from_str(f"{l:.{max(1, pp)}f}"),
            Price.from_str(f"{c:.{max(1, pp)}f}"),
            Quantity.from_str(vol),
            ts, ts,
        ))
    engine.add_data(bars)
    engine.add_strategy(strategy)
    engine.run(start=int(start.timestamp() * 1e9), end=int((start + timedelta(minutes=6)).timestamp() * 1e9))
    result = engine.get_result()
    orders = engine.cache.orders()
    fills = strategy.fills
    q = float(qty)
    checks: dict[str, bool] = {}
    checks["two_fills"] = len(fills) == 2
    checks["entry_limit_maker"] = bool(
        len(fills) >= 1 and fills[0]["order_side"] == "BUY" and fills[0]["order_type"] == "LIMIT"
        and fills[0]["liquidity_side"] == "MAKER" and abs(fills[0]["last_px_float"] - 99.0) < 1e-9
    )
    checks["exit_market_taker"] = bool(
        len(fills) >= 2 and fills[1]["order_side"] == "SELL" and fills[1]["order_type"] == "MARKET"
        and fills[1]["liquidity_side"] == "TAKER"
    )
    exp_entry_fee = 99.0 * q * maker_rate
    exp_exit_fee = fills[1]["last_px_float"] * q * taker_rate if len(fills) >= 2 else -1.0
    checks["entry_maker_fee_matches"] = bool(len(fills) >= 1 and abs(fills[0]["commission_amount"] - exp_entry_fee) < 1e-7)
    checks["exit_taker_fee_matches"] = bool(len(fills) >= 2 and abs(fills[1]["commission_amount"] - exp_exit_fee) < 1e-7)
    checks["all_orders_filled"] = bool(orders) and all(o.status.name == "FILLED" for o in orders)
    checks["position_round_trip"] = int(result.total_orders) == 2 and int(result.total_positions) == 1
    engine.dispose()
    return {
        "symbol": sym,
        "instrument_id": str(inst_id),
        "spec": spec,
        "qty": qty,
        "fills": fills,
        "expected": {"entry_fee": exp_entry_fee, "exit_fee": exp_exit_fee},
        "orders": [{"status": o.status.name, "type": o.order_type.name} for o in orders],
        "result": {
            "total_orders": int(result.total_orders),
            "total_positions": int(result.total_positions),
            "iterations": int(result.iterations),
            "summary": result.summary,
        },
        "checks": checks,
        "pass": all(checks.values()),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="NautilusTrader v2 Bybit preflight/parity harness")
    parser.add_argument("--out", default="reports/nautilus_v2_preflight.json")
    parser.add_argument("--expected-version", default=EXPECTED_VERSION)
    args = parser.parse_args(argv)

    import nautilus_trader
    from nautilus_trader import adapters
    from nautilus_trader.backtest import BacktestNode, BacktestRunConfig
    from nautilus_trader.adapters.bybit import (
        BybitDataClientConfig, BybitDataClientFactory,
        BybitExecutionClientConfig, BybitExecutionClientFactory,
    )
    from smc_e2e.risk.engine import BYBIT_SPECS, MAKER_FEE_RATE, TAKER_FEE_RATE

    info = _policy_info()
    version = getattr(nautilus_trader, "__version__", "unknown")
    policy_universe = info["universe"]
    policy_costs = info["costs"]
    checks: dict[str, bool] = {}
    checks["nautilus_version_pinned"] = version == args.expected_version
    checks["bybit_adapter_imports"] = all([
        BybitDataClientFactory is not None, BybitExecutionClientFactory is not None,
        BybitDataClientConfig is not None, BybitExecutionClientConfig is not None,
    ])
    checks["backtest_node_available"] = BacktestNode is not None and BacktestRunConfig is not None
    checks["policy_fees_match_engine"] = bool(
        abs(float(policy_costs["maker_fee_rate"]) - MAKER_FEE_RATE) < 1e-12
        and abs(float(policy_costs["taker_fee_rate"]) - TAKER_FEE_RATE) < 1e-12
    )
    checks["policy_universe_matches"] = policy_universe["symbols"] == ["BTCUSDT", "ETHUSDT", "BNBUSDT"]
    fixture_results: dict[str, Any] = {}
    for sym in policy_universe["symbols"]:
        fixture_results[sym] = _run_symbol_fixture(sym, BYBIT_SPECS[sym], MAKER_FEE_RATE, TAKER_FEE_RATE)
        checks[f"fixture_{sym}"] = bool(fixture_results[sym]["pass"])
    report = {
        "schema": "smc.e2e.nautilus_v2_preflight.v1",
        "scope": "preflight: env/imports + Bybit linear-perpetual limit-maker/market-taker fee fixture; full V5 order-state/funding parity remains specified-not-complete",
        "python": sys.version.split()[0],
        "nautilus_version": version,
        "expected_version": args.expected_version,
        "policy_version": info.get("policy_version"),
        "policy_hash": info.get("policy_hash"),
        "checks": checks,
        "pass": all(checks.values()),
        "fixtures": fixture_results,
        "generated_utc": datetime.now(timezone.utc).isoformat(),
    }
    out = Path(args.out)
    if not out.is_absolute():
        out = REPO_ROOT / out
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, indent=2, sort_keys=True, ensure_ascii=False) + "\n", encoding="utf-8")
    print(json.dumps({"pass": report["pass"], "nautilus_version": version, "checks": checks, "out": str(out)}, indent=2))
    return 0 if report["pass"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
