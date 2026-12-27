#!/usr/bin/env python3
"""SMC v4 -> Bybit E2E live trader (run #9) on NautilusTrader 1.221.

Deploys the retained walk-forward configuration:
- symbols: BTCUSDT / ETHUSDT / BNBUSDT linear perpetuals, 15m bars
- candidate gate from latest fold 35: u_max=0.25, C<0.35, belief>=0.50
- LightGBM net-R Huber regression model (fold_35/model.txt, 60 features)
- entry only when predicted net_r >= fold threshold (-0.141979...)
- V5 lifecycle: passive 0.20*ATR limit entry (3-bar expiry), SL 1.5*ATR
  stop-market, TP1 1.5R limit 30%, TP2 2.0R market 70%, TP1 first-pullback
  fallback, per-symbol 3-loss/48-bar cooldown, max 3 concurrent positions.

Data/features are refreshed from Bybit public REST using the exact causal
``smc_e2e`` feature panel.  Orders/positions are managed by NautilusTrader's
Bybit live execution client against the Bybit demo (testnet) API.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import sys
import time
import urllib.parse
import urllib.request
from datetime import timedelta
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import numpy as np
import pandas as pd

from smc_e2e.config import load_config
from smc_e2e.features.panel import build_panel
from smc_e2e.features.smc import build_candidates
from smc_e2e.features.panel import build_candidate_matrix
from smc_e2e.data.bybit import normalize_symbol
from smc_e2e.execution.bybit import BybitV5Client
from smc_e2e.risk.engine import BYBIT_SPECS, calc_order_qty, round_price, split_exit_qty
from smc_e2e.live.features import build_live_decision_frame, select_latest_candidates
from smc_e2e.types import BAR_MS

from nautilus_trader.adapters.bybit import (
    BybitDataClientConfig,
    BybitExecClientConfig,
    BybitLiveDataClientFactory,
    BybitLiveExecClientFactory,
    BybitProductType,
)
from nautilus_trader.adapters.bybit.providers import BybitInstrumentProvider
from nautilus_trader.adapters.bybit.schemas.account.fee_rate import BybitFeeRate
from nautilus_trader.common import Environment
from nautilus_trader.common.factories import OrderFactory
from nautilus_trader.config import (
    InstrumentProviderConfig,
    LiveExecEngineConfig,
    LiveRiskEngineConfig,
    StrategyConfig,
    TradingNodeConfig,
)
from nautilus_trader.live.node import TradingNode
from nautilus_trader.model import ClientOrderId, InstrumentId, Price, Quantity, TraderId, Venue
from nautilus_trader.model.enums import OrderSide, TimeInForce, TriggerType
from nautilus_trader.model.events import (
    OrderCanceled,
    OrderDenied,
    OrderFilled,
    OrderRejected,
)
from nautilus_trader.trading import Strategy

# Nautilus 1.221 Bybit demo fixes:
# 1) demo public WS stream-demo.bybit.com returns HTTP 404; market data is
#    served by the production public stream.
# 2) Bybit demo does not support the asset coin-info / fee-rate endpoints used
#    by BybitInstrumentProvider; load public linear instruments and use the
#    documented Bybit maker/taker fee schedule instead.
import nautilus_trader.adapters.bybit.factories as _bybit_factories
_bybit_factories.get_ws_base_url_public = lambda product_type, is_demo, is_testnet: "wss://stream.bybit.com/v5/public/linear"

_FEE_BY_SYMBOL = {
    "BTCUSDT": BybitFeeRate(symbol="BTCUSDT", takerFeeRate="0.00055", makerFeeRate="0.0002", baseCoin="BTC"),
    "ETHUSDT": BybitFeeRate(symbol="ETHUSDT", takerFeeRate="0.00055", makerFeeRate="0.0002", baseCoin="ETH"),
    "BNBUSDT": BybitFeeRate(symbol="BNBUSDT", takerFeeRate="0.00055", makerFeeRate="0.0002", baseCoin="BNB"),
}


async def _load_demo_instruments(self, filters=None):
    for sym in ("BTCUSDT", "ETHUSDT", "BNBUSDT"):
        inst = await self._http_market.fetch_instrument(BybitProductType.LINEAR, sym)
        self._parse_instrument(inst, _FEE_BY_SYMBOL[sym])


async def _noop_load_coins(self):
    return None


BybitInstrumentProvider.load_all_async = _load_demo_instruments
BybitInstrumentProvider._load_coins = _noop_load_coins

LOGGER = logging.getLogger("smc_v4_live")
_TRIGGER_TYPE = getattr(TriggerType, "LAST_PRICE", getattr(TriggerType, "DEFAULT", TriggerType.DEFAULT))


def _load_env_file(path: str | None = None) -> None:
    p = Path(path) if path else None
    if p and p.exists():
        for line in p.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            os.environ.setdefault(k.strip(), v.strip().strip('"'))


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


class LiveBybitREST:
    """Signed/private Bybit V5 client plus public ticker helper for live management."""

    def __init__(self, env: dict[str, str] | None = None):
        env = env or os.environ
        self.api_key = env.get("BYBIT_API_KEY", "")
        self.api_secret = env.get("BYBIT_API_SECRET", "")
        self.base_url = env.get("BYBIT_BASE_URL", "https://api-demo.bybit.com").rstrip("/")
        self.public_base = env.get("SMC_V4_PUBLIC_BASE_URL", "https://api.bybit.com").rstrip("/")

    def _signed(self, method: str, path: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        params = params or {}
        if method == "GET":
            payload = urllib.parse.urlencode(params)
            url = self.base_url + path + (("?" + payload) if payload else "")
            data = None
        else:
            payload = json.dumps(params, separators=(",", ":"), sort_keys=True)
            url = self.base_url + path
            data = payload.encode("utf-8")
        ts = str(int(time.time() * 1000))
        win = "5000"
        sig = hmac.new(
            self.api_secret.encode(), f"{ts}{self.api_key}{win}{payload}".encode(), hashlib.sha256
        ).hexdigest()
        headers = {
            "Accept": "application/json",
            "Content-Type": "application/json",
            "User-Agent": "smc-v4-live/1",
            "X-BAPI-API-KEY": self.api_key,
            "X-BAPI-TIMESTAMP": ts,
            "X-BAPI-RECV-WINDOW": win,
            "X-BAPI-SIGN": sig,
            "X-BAPI-SIGN-TYPE": "2",
        }
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        with urllib.request.urlopen(req, timeout=20) as resp:
            out = json.loads(resp.read().decode("utf-8"))
        if int(out.get("retCode", -1)) != 0:
            raise RuntimeError(f"Bybit private {method} {path} failed retCode={out.get('retCode')} retMsg={out.get('retMsg')}")
        return out

    def wallet_free_usdt(self) -> float:
        out = self._signed("GET", "/v5/account/wallet-balance", {"accountType": "UNIFIED"})
        lst = (out.get("result") or {}).get("list") or []
        if not lst:
            return 0.0
        row = lst[0]
        for key in ("totalAvailableBalance", "totalEquity", "totalWalletBalance"):
            if row.get(key) not in (None, ""):
                try:
                    return float(row[key])
                except Exception:
                    continue
        return 0.0

    def positions(self) -> dict[str, dict[str, Any]]:
        out = self._signed("GET", "/v5/position/list", {"category": "linear", "settleCoin": "USDT"})
        result: dict[str, dict[str, Any]] = {}
        for r in (out.get("result") or {}).get("list", []) or []:
            try:
                size = float(r.get("size") or 0)
            except Exception:
                size = 0.0
            if size > 0:
                result[str(r.get("symbol"))] = r
        return result

    def tickers(self, symbols: list[str]) -> dict[str, dict[str, float]]:
        out: dict[str, dict[str, float]] = {}
        for sym in symbols:
            url = self.public_base + "/v5/market/tickers?" + urllib.parse.urlencode(
                {"category": "linear", "symbol": sym}
            )
            try:
                req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "smc-v4-live/1"})
                with urllib.request.urlopen(req, timeout=10) as resp:
                    data = json.loads(resp.read().decode("utf-8"))
                rows = (data.get("result") or {}).get("list") or []
                if rows:
                    r = rows[0]
                    def _f(k: str) -> float:
                        try:
                            return float(r.get(k))
                        except Exception:
                            return float("nan")
                    out[sym] = {"bid": _f("bid1Price"), "ask": _f("ask1Price"), "last": _f("lastPrice"), "mark": _f("markPrice")}
            except Exception as exc:  # pragma: no cover - network transient
                LOGGER.warning("ticker fetch %s failed: %s", sym, exc)
        return out

    def cancel_all_orders(self) -> None:
        try:
            self._signed("POST", "/v5/order/cancel-all", {"category": "linear", "settleCoin": "USDT"})
        except Exception as exc:  # pragma: no cover
            LOGGER.warning("cancel-all failed: %s", exc)


def _qty_str(qty: float, spec: dict[str, Any]) -> str:
    return f"{float(qty):.{int(spec['size_precision'])}f}"


def _px_str(px: float, spec: dict[str, Any]) -> str:
    return f"{float(px):.{int(spec['price_precision'])}f}"


class SMCv4LiveStrategy(Strategy):
    def __init__(self, config: StrategyConfig):
        super().__init__(config)
        self.cfg_path = Path(os.environ.get("SMC_V4_CONFIG", str(ROOT / "configs" / "e2e_bybit.yaml")))
        self.model_dir = Path(os.environ.get("SMC_V4_MODEL_DIR", str(ROOT / "model" / "fold_35")))
        self.log_dir = Path(os.environ.get("SMC_V4_LOG_DIR", str(ROOT / "logs")))
        self.log_dir.mkdir(parents=True, exist_ok=True)
        self.e2e_cfg = load_config(self.cfg_path)
        self.fold_meta = _load_json(self.model_dir / "metadata.json")
        self.live_params = _load_json(self.model_dir / "live_params.json")
        self.feature_names: list[str] = list(self.fold_meta["feature_names"])
        self.threshold = float(self.live_params.get("threshold", self.fold_meta.get("threshold")))
        self.gate_u_max = float(self.live_params["gate_u_max"])
        self.gate_c_max = float(self.live_params["gate_c_max"])
        self.min_belief = float(self.live_params.get("min_belief", 0.50))
        self.fold = int(self.live_params.get("fold", 35))
        self.symbols = list(self.e2e_cfg.universe.symbols)
        self.iids = {s: InstrumentId.from_str(self.e2e_cfg.universe.instrument_ids[s]) for s in self.symbols}

        import lightgbm as lgb
        self.booster = lgb.Booster(model_file=str(self.model_dir / "model.txt"))
        model_feats = list(self.booster.feature_name())
        if model_feats != self.feature_names:
            raise RuntimeError("model feature order does not match fold metadata")
        self.rest = LiveBybitREST()
        self._timer_n = 0
        self._last_eval_bar_ms: int | None = None
        self._last_predictions: dict[str, float] = {}
        self._last_heartbeat_ts = 0.0
        self._orders: dict[str, Any] = {}
        self._roles: dict[str, tuple[str, str]] = {}
        self.pending: dict[str, dict[str, Any]] = {}
        self.positions: dict[str, dict[str, Any]] = {}
        self.cooldown_until_ms = {s: 0 for s in self.symbols}
        self.consec_losses = {s: 0 for s in self.symbols}
        self.counters = {
            "bars": 0,
            "signals": 0,
            "signals_passed": 0,
            "entries_submitted": 0,
            "entries_filled": 0,
            "entries_canceled": 0,
            "entries_rejected": 0,
            "rounds_closed": 0,
            "tp1_fills": 0,
            "tp2_fills": 0,
            "fallback_fills": 0,
            "stop_losses": 0,
            "wins": 0,
            "losses": 0,
        }
        self._seq = 0

    # ---------- logging / state ----------
    def _log(self, msg: str) -> None:
        LOGGER.info(msg)
        self.log.info(msg)

    def _write_runtime(self) -> None:
        state = {
            "strategy": "SMC_v4_Bybit_E2E_run9",
            "fold": self.fold,
            "threshold": self.threshold,
            "gate_u_max": self.gate_u_max,
            "gate_c_max": self.gate_c_max,
            "min_belief": self.min_belief,
            "account_mode": "demo",
            "params": {
                "target": self.e2e_cfg.model.target,
                "regression_objective": self.e2e_cfg.model.regression_objective,
                "huber_alpha": self.e2e_cfg.model.huber_alpha,
                "learning_rate": self.e2e_cfg.model.learning_rate,
                "n_estimators": self.e2e_cfg.model.n_estimators,
                "min_val_trades": self.e2e_cfg.model.min_val_trades,
                "min_val_lcb": self.e2e_cfg.model.min_val_lcb,
                "val_lcb_z": self.e2e_cfg.model.val_lcb_z,
                "risk_pct": self.e2e_cfg.risk.risk_pct,
                "leverage": self.e2e_cfg.risk.leverage,
                "max_concurrent_positions": self.e2e_cfg.risk.max_concurrent_positions,
                "max_loss_streak": self.e2e_cfg.risk.max_loss_streak,
                "cooldown_bars": self.e2e_cfg.risk.cooldown_bars,
                "entry_offset_atr": self.e2e_cfg.strategy.entry_offset_atr,
                "sl_atr_mult": self.e2e_cfg.strategy.sl_atr_mult,
                "tp1_r": self.e2e_cfg.strategy.tp1_r,
                "tp2_r": self.e2e_cfg.strategy.tp2_r,
                "tp1_fraction": self.e2e_cfg.strategy.tp1_fraction,
            },
            "counters": self.counters,
            "pending": self.pending,
            "positions": self.positions,
            "last_eval_bar_ms": self._last_eval_bar_ms,
            "last_predictions": self._last_predictions,
            "cooldown_until_ms": self.cooldown_until_ms,
            "consec_losses": self.consec_losses,
            "updated_utc": pd.Timestamp.utcnow().isoformat(),
        }
        tmp = self.log_dir / "runtime_state.json.tmp"
        tmp.write_text(json.dumps(state, indent=2, default=str, ensure_ascii=False))
        os.replace(tmp, self.log_dir / "runtime_state.json")

    # ---------- lifecycle ----------
    def on_start(self) -> None:
        self._log(f"START SMC v4 E2E run #9 fold={self.fold} threshold={self.threshold} gate_u={self.gate_u_max} gate_c={self.gate_c_max}")
        self.clock.set_timer("smc_v4_tick", timedelta(seconds=5), callback=self._on_timer)
        self._write_runtime()

    def on_stop(self) -> None:
        self._log("STOP SMC v4 E2E live strategy")
        self._write_runtime()

    def _on_timer(self, event) -> None:
        try:
            self._timer_n += 1
            now_ms = int(self.clock.timestamp_ns() // 1_000_000)
            self._manage_positions(now_ms)
            self._expire_pending(now_ms)
            # 15m bar cadence: evaluate once per newly closed bar (+ 5s buffer)
            closed_bar_close = (now_ms // BAR_MS) * BAR_MS
            if closed_bar_close > 0 and now_ms - closed_bar_close >= 3000:
                if self._last_eval_bar_ms is None or closed_bar_close > self._last_eval_bar_ms:
                    if self._evaluate_bar(closed_bar_close):
                        self._last_eval_bar_ms = closed_bar_close
            if time.time() - self._last_heartbeat_ts >= 60 or self._timer_n <= 2:
                self._last_heartbeat_ts = time.time()
                try:
                    free = self.rest.wallet_free_usdt()
                except Exception:
                    free = float("nan")
                self._log(
                    f"HEARTBEAT tick={self._timer_n} free_usdt={free:.4f} "
                    f"positions={len(self.positions)} pending={len(self.pending)} "
                    f"last_eval_bar_ms={self._last_eval_bar_ms}"
                )
            self._write_runtime()
        except Exception as exc:
            self._log(f"TIMER_ERROR {type(exc).__name__}: {exc}")
            try:
                self._write_runtime()
            except Exception:
                pass

    # ---------- entry evaluation ----------
    def _evaluate_bar(self, target_close_ms: int) -> bool:
        self.counters["bars"] += 1
        now_ms = int(self.clock.timestamp_ns() // 1_000_000)
        try:
            latest_ts, matrix, fnames, meta = build_live_decision_frame(
                self.e2e_cfg, now_ms=now_ms + 60_000,
                base_url=os.environ.get("SMC_V4_PUBLIC_BASE_URL", "https://api.bybit.com"),
            )
        except Exception as exc:
            self._log(f"FEATURE_REFRESH_ERROR {type(exc).__name__}: {exc}")
            return False
        if latest_ts is None:
            self._log("FEATURE_REFRESH no common closed bar")
            return False
        cands = select_latest_candidates(
            matrix, feature_names=fnames, gate_u_max=self.gate_u_max,
            gate_c_max=self.gate_c_max, min_belief=self.min_belief,
        )
        self._log(
            f"BAR_EVAL target={target_close_ms} latest_ts={latest_ts} candidates={len(matrix)} "
            f"gated={len(cands)} features={len(fnames)}"
        )
        if len(cands) == 0:
            return True
        missing = [f for f in self.feature_names if f not in cands.columns]
        if missing:
            self._log(f"FEATURE_SCHEMA_ERROR missing={missing[:5]}")
            return False
        x = cands[self.feature_names].to_numpy(dtype=float)
        x[~np.isfinite(x)] = 0.0
        preds = self.booster.predict(x)
        self._last_predictions = {str(r.symbol): float(p) for r, p in zip(cands.itertuples(index=False), preds)}
        for row, pred in zip(cands.itertuples(index=False), preds):
            sym = str(row.symbol)
            self.counters["signals"] += 1
            passed = bool(float(pred) >= self.threshold)
            self._log(
                f"SIGNAL {sym} dir={int(row.direction)} score={float(row.score):.1f} "
                f"u={float(row.u):.3f} c={float(row.c):.3f} pred_net_r={float(pred):.4f} "
                f"threshold={self.threshold:.4f} passed={passed}"
            )
            if passed:
                self.counters["signals_passed"] += 1
                self._submit_entry(row, pred, int(row.ts_ms if hasattr(row, "ts_ms") else latest_ts), now_ms)
        return True

    def _can_enter(self, sym: str, now_ms: int) -> str | None:
        if sym in self.pending or sym in self.positions:
            return "already_active_or_pending"
        if now_ms < int(self.cooldown_until_ms.get(sym, 0)):
            return "cooldown"
        if len(self.positions) + len(self.pending) >= int(self.e2e_cfg.risk.max_concurrent_positions):
            return "max_concurrent_positions"
        try:
            if sym in self.rest.positions():
                return "exchange_position_exists"
        except Exception as exc:
            self._log(f"POSITION_CHECK_WARN {sym}: {exc}")
        return None

    def _new_cid(self, sym: str, role: str) -> str:
        self._seq = (self._seq + 1) % 100
        stamp = str(int(time.time() * 1000) % 10_000_000_000)
        return f"SMC4{sym}{role}{stamp}{self._seq:02d}"[:36]

    def _submit_entry(self, row: Any, pred: float, signal_ts_ms: int, now_ms: int) -> None:
        sym = str(row.symbol)
        why = self._can_enter(sym, now_ms)
        if why:
            self._log(f"SKIP_ENTRY {sym} reason={why} pred={float(pred):.4f}")
            return
        spec = BYBIT_SPECS[sym]
        direction = int(row.direction)
        close = float(row.close)
        atr = float(row.atr)
        sl_dist = float(row.sl_dist)
        entry = round_price(close - direction * float(self.e2e_cfg.strategy.entry_offset_atr) * atr, spec)
        sl = round_price(entry - direction * sl_dist, spec)
        tp1 = round_price(entry + direction * float(self.e2e_cfg.strategy.tp1_r) * sl_dist, spec)
        tp2 = round_price(entry + direction * float(self.e2e_cfg.strategy.tp2_r) * sl_dist, spec)
        try:
            free = self.rest.wallet_free_usdt()
        except Exception as exc:
            self._log(f"SIZING_ERROR {sym}: {exc}")
            return
        qty = calc_order_qty(free, close, sl_dist, self.e2e_cfg.risk, spec)
        if qty <= 0:
            self._log(f"SKIP_ENTRY {sym} reason=qty_zero free={free:.2f} close={close} sl_dist={sl_dist}")
            return
        tp1_qty, tp2_qty = split_exit_qty(qty, spec, float(self.e2e_cfg.strategy.tp1_fraction))
        inst = self.cache.instrument(self.iids[sym])
        if inst is None:
            self._log(f"SKIP_ENTRY {sym} reason=no_instrument")
            return
        side = OrderSide.BUY if direction == 1 else OrderSide.SELL
        cid = ClientOrderId(self._new_cid(sym, "EN"))
        if os.environ.get("SMC_V4_DRY_RUN") == "1":
            self._log(
                f"DRY_RUN_ENTRY {sym} dir={direction} qty={qty} entry={entry} sl={sl} tp1={tp1} tp2={tp2} "
                f"free={free:.2f} pred={float(pred):.4f} cid={cid}"
            )
            return
        try:
            order = self.order_factory.limit(
                instrument_id=self.iids[sym],
                order_side=side,
                quantity=Quantity.from_str(_qty_str(qty, spec)),
                price=Price.from_str(_px_str(entry, spec)),
                time_in_force=TimeInForce.GTC,
                post_only=True,
                reduce_only=False,
                client_order_id=cid,
            )
            self.submit_order(order)
        except Exception as exc:
            self._log(f"ENTRY_SUBMIT_ERROR {sym}: {type(exc).__name__}: {exc}")
            return
        self._orders[str(cid)] = order
        self._roles[str(cid)] = ("ENTRY", sym)
        self.pending[sym] = {
            "symbol": sym,
            "direction": direction,
            "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2,
            "sl_dist": sl_dist, "atr": atr, "qty": qty,
            "tp1_qty": tp1_qty, "tp2_qty": tp2_qty,
            "cid": str(cid), "signal_ts_ms": int(signal_ts_ms),
            "expiry_ts_ms": int(signal_ts_ms) + 3 * BAR_MS,
            "pred_net_r": float(pred),
            "submitted_ts_ms": int(now_ms),
        }
        self.counters["entries_submitted"] += 1
        self._log(
            f"ENTRY_SUBMIT {sym} dir={direction} qty={qty} entry={entry} sl={sl} tp1={tp1} tp2={tp2} "
            f"free={free:.2f} pred={float(pred):.4f} cid={cid}"
        )

    # ---------- order/position management ----------
    def _expire_pending(self, now_ms: int) -> None:
        for sym, p in list(self.pending.items()):
            if now_ms >= int(p["expiry_ts_ms"]):
                cid = p["cid"]
                order = self._orders.get(cid) or self.cache.order(ClientOrderId(cid))
                if order is not None and getattr(order, "is_open", False):
                    try:
                        self.cancel_order(order)
                    except Exception as exc:
                        self._log(f"CANCEL_PENDING_ERROR {sym}: {exc}")
                self.pending.pop(sym, None)
                self.counters["entries_canceled"] += 1
                self._log(f"ENTRY_CANCEL {sym} reason=max_pending_bars cid={cid}")

    def _cancel_cid(self, cid: str | None, reason: str) -> None:
        if not cid:
            return
        order = self._orders.get(cid) or self.cache.order(ClientOrderId(cid))
        if order is not None and getattr(order, "is_open", False):
            try:
                self.cancel_order(order)
                self._log(f"ORDER_CANCEL {cid} reason={reason}")
            except Exception as exc:
                self._log(f"ORDER_CANCEL_ERROR {cid}: {exc}")

    def _submit_sl(self, sym: str) -> str | None:
        pos = self.positions.get(sym)
        if not pos:
            return None
        spec = BYBIT_SPECS[sym]
        remaining = float(pos.get("qty_remaining", 0.0))
        if remaining <= 0:
            return None
        close_side = OrderSide.SELL if int(pos["direction"]) == 1 else OrderSide.BUY
        cid = ClientOrderId(self._new_cid(sym, "SL"))
        try:
            order = self.order_factory.stop_market(
                instrument_id=self.iids[sym],
                order_side=close_side,
                quantity=Quantity.from_str(_qty_str(remaining, spec)),
                trigger_price=Price.from_str(_px_str(float(pos["sl"]), spec)),
                trigger_type=_TRIGGER_TYPE,
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
                client_order_id=cid,
            )
            self.submit_order(order)
        except Exception as exc:
            self._log(f"SL_SUBMIT_ERROR {sym}: {type(exc).__name__}: {exc}")
            return None
        self._orders[str(cid)] = order
        self._roles[str(cid)] = ("SL", sym)
        pos["sl_order_id"] = str(cid)
        self._log(f"SL_SUBMIT {sym} qty={remaining} trigger={pos['sl']} cid={cid}")
        return str(cid)

    def _submit_tp1(self, sym: str) -> str | None:
        pos = self.positions.get(sym)
        if not pos:
            return None
        spec = BYBIT_SPECS[sym]
        qty = float(pos.get("tp1_qty", 0.0))
        if qty <= 0:
            return None
        close_side = OrderSide.SELL if int(pos["direction"]) == 1 else OrderSide.BUY
        cid = ClientOrderId(self._new_cid(sym, "T1"))
        try:
            order = self.order_factory.limit(
                instrument_id=self.iids[sym],
                order_side=close_side,
                quantity=Quantity.from_str(_qty_str(qty, spec)),
                price=Price.from_str(_px_str(float(pos["tp1"]), spec)),
                time_in_force=TimeInForce.GTC,
                post_only=False,
                reduce_only=True,
                client_order_id=cid,
            )
            self.submit_order(order)
        except Exception as exc:
            self._log(f"TP1_SUBMIT_ERROR {sym}: {type(exc).__name__}: {exc}")
            return None
        self._orders[str(cid)] = order
        self._roles[str(cid)] = ("TP1", sym)
        pos["tp1_order_id"] = str(cid)
        self._log(f"TP1_SUBMIT {sym} qty={qty} price={pos['tp1']} cid={cid}")
        return str(cid)

    def _submit_market_close(self, sym: str, reason: str) -> str | None:
        pos = self.positions.get(sym)
        if not pos or pos.get("closing"):
            return None
        spec = BYBIT_SPECS[sym]
        remaining = float(pos.get("qty_remaining", 0.0))
        if remaining <= 0:
            return None
        close_side = OrderSide.SELL if int(pos["direction"]) == 1 else OrderSide.BUY
        cid = ClientOrderId(self._new_cid(sym, "CL"))
        try:
            order = self.order_factory.market(
                instrument_id=self.iids[sym],
                order_side=close_side,
                quantity=Quantity.from_str(_qty_str(remaining, spec)),
                time_in_force=TimeInForce.GTC,
                reduce_only=True,
                client_order_id=cid,
            )
            self.submit_order(order)
        except Exception as exc:
            self._log(f"CLOSE_SUBMIT_ERROR {sym} reason={reason}: {type(exc).__name__}: {exc}")
            return None
        self._orders[str(cid)] = order
        self._roles[str(cid)] = ("CLOSE", sym)
        pos["closing"] = True
        pos["closing_cid"] = str(cid)
        pos["close_reason"] = reason
        self._log(f"MARKET_CLOSE_SUBMIT {sym} reason={reason} qty={remaining} cid={cid}")
        return str(cid)

    def on_order_filled(self, event: OrderFilled) -> None:
        cid = str(event.client_order_id)
        role_sym = self._roles.get(cid)
        fill_px = float(event.last_px)
        fill_qty = float(event.last_qty)
        if not role_sym:
            self._log(f"FILL_UNKNOWN cid={cid} qty={fill_qty} px={fill_px}")
            return
        role, sym = role_sym
        self._log(f"FILL role={role} sym={sym} qty={fill_qty} px={fill_px} cid={cid}")
        if role == "ENTRY":
            p = self.pending.pop(sym, None)
            if p is None:
                return
            self.counters["entries_filled"] += 1
            total_qty = fill_qty
            tp1_qty, tp2_qty = split_exit_qty(total_qty, BYBIT_SPECS[sym], float(self.e2e_cfg.strategy.tp1_fraction))
            self.positions[sym] = {
                "symbol": sym, "direction": int(p["direction"]),
                "entry": fill_px, "qty_total": total_qty, "qty_remaining": total_qty,
                "tp1_qty": tp1_qty, "tp2_qty": tp2_qty,
                "sl": float(p["sl"]), "tp1": float(p["tp1"]), "tp2": float(p["tp2"]),
                "opened_ts_ms": int(self.clock.timestamp_ns() // 1_000_000),
                "tp1_filled": False, "fallback_armed": False,
                "sl_order_id": None, "tp1_order_id": None,
                "closing": False, "closing_cid": None, "close_reason": None,
                "pred_net_r": p.get("pred_net_r"),
            }
            self._submit_sl(sym)
            if tp1_qty > 0:
                self._submit_tp1(sym)
            return
        pos = self.positions.get(sym)
        if pos is None:
            return
        if role == "SL":
            self._finish_position(sym, "STOP_LOSS", fill_px, fill_qty)
        elif role == "TP1":
            self.counters["tp1_fills"] += 1
            pos["tp1_filled"] = True
            old_tp1 = pos.get("tp1_order_id")
            pos["tp1_order_id"] = None
            remaining = max(0.0, float(pos["qty_remaining"]) - fill_qty)
            pos["qty_remaining"] = remaining
            if remaining <= 1e-12:
                self._finish_position(sym, "TAKE_PROFIT_TP1", fill_px, fill_qty, already_flat=True)
                return
            # adjust SL quantity to remaining exposure
            self._cancel_cid(pos.get("sl_order_id"), "tp1_filled_adjust_sl")
            pos["sl_order_id"] = None
            self._submit_sl(sym)
            self._log(f"TP1_FILLED {sym} remaining={remaining}")
        elif role == "CLOSE":
            reason = pos.get("close_reason") or "MARKET_CLOSE"
            self._finish_position(sym, reason, fill_px, fill_qty)

    def on_order_canceled(self, event: OrderCanceled) -> None:
        cid = str(event.client_order_id)
        role_sym = self._roles.pop(cid, None)
        self._orders.pop(cid, None)
        if not role_sym:
            return
        role, sym = role_sym
        self._log(f"ORDER_CANCELED role={role} sym={sym} cid={cid}")
        if role == "ENTRY":
            self.pending.pop(sym, None)
        elif role == "SL" and sym in self.positions and self.positions[sym].get("sl_order_id") == cid:
            self.positions[sym]["sl_order_id"] = None
        elif role == "TP1" and sym in self.positions and self.positions[sym].get("tp1_order_id") == cid:
            self.positions[sym]["tp1_order_id"] = None

    def on_order_rejected(self, event: OrderRejected) -> None:
        cid = str(event.client_order_id)
        role_sym = self._roles.pop(cid, None)
        self._orders.pop(cid, None)
        self._log(f"ORDER_REJECTED cid={cid} reason={getattr(event, 'reason', '')}")
        if role_sym:
            role, sym = role_sym
            if role == "ENTRY":
                self.pending.pop(sym, None)
                self.counters["entries_rejected"] += 1
            elif role == "CLOSE" and sym in self.positions:
                self.positions[sym]["closing"] = False
                self.positions[sym]["closing_cid"] = None

    def on_order_denied(self, event: OrderDenied) -> None:
        cid = str(event.client_order_id)
        role_sym = self._roles.pop(cid, None)
        self._orders.pop(cid, None)
        self._log(f"ORDER_DENIED cid={cid} reason={getattr(event, 'reason', '')}")
        if role_sym:
            role, sym = role_sym
            if role == "ENTRY":
                self.pending.pop(sym, None)
                self.counters["entries_rejected"] += 1
            elif role == "CLOSE" and sym in self.positions:
                self.positions[sym]["closing"] = False
                self.positions[sym]["closing_cid"] = None

    def _finish_position(self, sym: str, reason: str, fill_px: float, fill_qty: float, already_flat: bool = False) -> None:
        pos = self.positions.pop(sym, None)
        if not pos:
            return
        now_ms = int(self.clock.timestamp_ns() // 1_000_000)
        for key, role_name in (("sl_order_id", "SL"), ("tp1_order_id", "TP1")):
            cid = pos.get(key)
            if cid and cid != pos.get("closing_cid"):
                self._cancel_cid(cid, f"position_closed_{reason}")
        # close reason -> streak update (SL = loss; TP2/fallback = win)
        is_loss = reason == "STOP_LOSS"
        if is_loss:
            self.counters["losses"] += 1
            self.consec_losses[sym] = int(self.consec_losses.get(sym, 0)) + 1
            if self.consec_losses[sym] >= int(self.e2e_cfg.risk.max_loss_streak):
                self.cooldown_until_ms[sym] = now_ms + int(self.e2e_cfg.risk.cooldown_bars) * BAR_MS
                self.consec_losses[sym] = 0
                self._log(f"COOLDOWN {sym} until_ms={self.cooldown_until_ms[sym]} reason=3_loss_streak")
        else:
            self.counters["wins"] += 1
            self.consec_losses[sym] = 0
        if reason == "TAKE_PROFIT_TP2":
            self.counters["tp2_fills"] += 1
        elif "FALLBACK" in reason:
            self.counters["fallback_fills"] += 1
        elif reason == "STOP_LOSS":
            self.counters["stop_losses"] += 1
        self.counters["rounds_closed"] += 1
        self._log(
            f"POSITION_CLOSED {sym} reason={reason} exit_px={fill_px} qty={fill_qty} "
            f"dir={pos['direction']} entry={pos['entry']} net_counter_win={not is_loss}"
        )

    def _manage_positions(self, now_ms: int) -> None:
        if not self.positions:
            return
        tickers = self.rest.tickers(list(self.positions))
        for sym in list(self.positions):
            pos = self.positions.get(sym)
            if not pos:
                continue
            t = tickers.get(sym, {})
            bid = t.get("bid", float("nan")); ask = t.get("ask", float("nan")); last = t.get("last", float("nan"))
            if not (math.isfinite(bid) and math.isfinite(ask)):
                continue
            long = int(pos["direction"]) == 1
            # safety stop if exchange SL missing/not yet working
            if (long and bid <= float(pos["sl"])) or ((not long) and ask >= float(pos["sl"])):
                self._submit_market_close(sym, "STOP_LOSS")
                continue
            # TP2 market take-profit
            if (long and bid >= float(pos["tp2"])) or ((not long) and ask <= float(pos["tp2"])):
                self._submit_market_close(sym, "TAKE_PROFIT_TP2")
                continue
            # TP1 fallback: after TP1, first pullback to TP1 closes remaining 70%
            if pos.get("tp1_filled") and not pos.get("closing"):
                ref = bid if long else ask
                if not pos.get("fallback_armed"):
                    if (long and ref > float(pos["tp1"])) or ((not long) and ref < float(pos["tp1"])):
                        pos["fallback_armed"] = True
                        self._log(f"FALLBACK_ARMED {sym} ref={ref} tp1={pos['tp1']}")
                else:
                    if (long and ref <= float(pos["tp1"])) or ((not long) and ref >= float(pos["tp1"])):
                        self._submit_market_close(sym, "TAKE_PROFIT_TP1_FALLBACK")
                        continue


def main() -> int:
    _load_env_file(os.environ.get("SMC_V4_ENV_FILE", "/opt/smc-v4-live/.env"))
    log_dir = Path(os.environ.get("SMC_V4_LOG_DIR", str(ROOT / "logs")))
    log_dir.mkdir(parents=True, exist_ok=True)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
        handlers=[logging.StreamHandler(), logging.FileHandler(log_dir / "strategy.log")],
        force=True,
    )
    LOGGER.info("=" * 72)
    LOGGER.info("SMC v4 Bybit E2E run #9 live trader starting (NautilusTrader 1.221)")
    LOGGER.info("=" * 72)
    api_key = os.environ.get("BYBIT_API_KEY", "")
    api_secret = os.environ.get("BYBIT_API_SECRET", "")
    if not api_key or not api_secret:
        raise RuntimeError("BYBIT_API_KEY/BYBIT_API_SECRET missing from environment")
    load_ids = [InstrumentId.from_str(x) for x in ("BTCUSDT-LINEAR.BYBIT", "ETHUSDT-LINEAR.BYBIT", "BNBUSDT-LINEAR.BYBIT")]
    provider_cfg = InstrumentProviderConfig(load_all=True)
    node_config = TradingNodeConfig(
        environment=Environment.LIVE,
        trader_id=TraderId("SMCV4-E2E-001"),
        exec_engine=LiveExecEngineConfig(reconciliation=True, load_cache=False),
        risk_engine=LiveRiskEngineConfig(bypass=True),
        data_clients={
            "BYBIT": BybitDataClientConfig(
                api_key=api_key, api_secret=api_secret,
                product_types=[BybitProductType.LINEAR], demo=True,
                instrument_provider=provider_cfg,
            )
        },
        exec_clients={
            "BYBIT": BybitExecClientConfig(
                api_key=api_key, api_secret=api_secret,
                product_types=[BybitProductType.LINEAR], demo=True,
                instrument_provider=provider_cfg,
            )
        },
    )
    node = TradingNode(config=node_config)
    node.add_data_client_factory("BYBIT", BybitLiveDataClientFactory)
    node.add_exec_client_factory("BYBIT", BybitLiveExecClientFactory)
    node.build()
    strat_cfg = StrategyConfig(
        strategy_id="SMCV4-E2E-001",
        order_id_tag="001",
        use_hyphens_in_client_order_ids=False,
        oms_type="NETTING",
    )
    strategy = SMCv4LiveStrategy(strat_cfg)
    node.trader.add_strategy(strategy)
    LOGGER.info("TradingNode starting")
    try:
        node.run()
    except KeyboardInterrupt:
        LOGGER.info("KeyboardInterrupt stopping node")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
