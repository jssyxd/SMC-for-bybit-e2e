"""Bybit V5 linear-perpetual execution seam (instrument mapping, order payloads,
signed REST client, guarded demo adapter).

Safety: the client defaults to ``demo=True, dry_run=True``.  ``dry_run`` write
methods never touch the network.  Live (mainnet) execution is refused unless
``E2E_ALLOW_BYBIT_LIVE=1`` is explicitly set in the environment.  No secrets
are stored in this repository; keys are read from ``BYBIT_DEMO_API_KEY`` /
``BYBIT_DEMO_API_SECRET`` (demo) or ``BYBIT_API_KEY`` / ``BYBIT_API_SECRET``
(mainnet, explicit unlock only).
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable

from ..data.bybit import normalize_symbol
from ..risk.engine import BYBIT_SPECS, floor_to_step

__all__ = [
    "BybitAPIError",
    "BybitV5Client",
    "normalize_symbol",
    "to_instrument_id",
    "from_instrument_id",
    "build_order_payload",
    "DemoExecutionAdapter",
    "sign_request",
]

DEMO_BASE_URL = "https://api-demo.bybit.com"
MAIN_BASE_URL = "https://api.bybit.com"
RECV_WINDOW = "5000"

Transport = Callable[[str, str, dict[str, Any] | None, dict[str, str]], dict[str, Any]]


class BybitAPIError(RuntimeError):
    def __init__(self, ret_code: int, ret_msg: str, payload: dict[str, Any] | None = None):
        super().__init__(f"Bybit API error retCode={ret_code} retMsg={ret_msg}")
        self.ret_code = int(ret_code)
        self.ret_msg = str(ret_msg)
        self.payload = payload or {}


def to_instrument_id(symbol: str) -> str:
    """NautilusTrader-style Bybit instrument id, e.g. ``BTCUSDT-LINEAR.BYBIT``."""
    return f"{normalize_symbol(symbol)}-LINEAR.BYBIT"


def from_instrument_id(instrument_id: str) -> str:
    s = str(instrument_id).strip().upper()
    if s.endswith(".BYBIT"):
        s = s[: -len(".BYBIT")]
    return normalize_symbol(s)


def sign_request(api_key: str, api_secret: str, timestamp: str, recv_window: str, payload: str) -> str:
    """Bybit V5 HMAC-SHA256 signature: hex(HMAC(secret, timestamp + key + window + payload))."""
    msg = f"{timestamp}{api_key}{recv_window}{payload}".encode("utf-8")
    return hmac.new(api_secret.encode("utf-8"), msg, hashlib.sha256).hexdigest()


def _fmt_price(px: float, spec: dict[str, Any]) -> str:
    return f"{float(px):.{int(spec['price_precision'])}f}"


def _fmt_qty(qty: float, spec: dict[str, Any]) -> str:
    return f"{float(qty):.{int(spec['size_precision'])}f}"


def build_order_payload(
    symbol: str,
    side: str,
    qty: float,
    price: float | None = None,
    order_type: str = "Limit",
    reduce_only: bool = False,
    time_in_force: str = "GTC",
    client_order_id: str | None = None,
    spec: dict[str, Any] | None = None,
    trigger_price: float | None = None,
    trigger_direction: int | None = None,
    trigger_by: str = "MarkPrice",
) -> dict[str, Any]:
    """Build a Bybit V5 ``/v5/order/create`` payload with step/tick alignment."""
    sym = normalize_symbol(symbol)
    sp = spec or BYBIT_SPECS[sym]
    sd = str(side).strip().upper()
    if sd in ("BUY", "LONG", "1"):
        side_s = "Buy"
    elif sd in ("SELL", "SHORT", "-1"):
        side_s = "Sell"
    else:
        raise ValueError(f"invalid side {side!r}")
    ot = str(order_type).strip().title()
    if ot not in ("Limit", "Market"):
        raise ValueError(f"invalid order_type {order_type!r}")
    step = float(sp["size_increment"])
    q = floor_to_step(float(qty), step)
    q = round(q, int(sp["size_precision"]))
    if q < float(sp["min_qty"]) - 1e-12 or q <= 0:
        raise ValueError(f"qty {qty} below min_qty {sp['min_qty']} after step alignment")
    if q > float(sp["max_qty"]) + 1e-9:
        raise ValueError(f"qty {qty} above max_qty {sp['max_qty']}")
    payload: dict[str, Any] = {
        "category": "linear",
        "symbol": sym,
        "side": side_s,
        "orderType": ot,
        "qty": _fmt_qty(q, sp),
    }
    ref_px = None
    if ot == "Limit":
        if price is None or float(price) <= 0:
            raise ValueError("Limit order requires a positive price")
        inc = float(sp["price_increment"])
        px = round(round(float(price) / inc) * inc, int(sp["price_precision"]))
        payload["price"] = _fmt_price(px, sp)
        payload["timeInForce"] = str(time_in_force).upper()
        ref_px = px
    elif price is not None and float(price) > 0:
        ref_px = float(price)
    if trigger_price is not None:
        if float(trigger_price) <= 0:
            raise ValueError("trigger_price must be positive")
        inc = float(sp["price_increment"])
        tpx = round(round(float(trigger_price) / inc) * inc, int(sp["price_precision"]))
        payload["triggerPrice"] = _fmt_price(tpx, sp)
        payload["triggerBy"] = str(trigger_by)
        if trigger_direction is not None:
            if int(trigger_direction) not in (1, 2):
                raise ValueError("trigger_direction must be 1 (rise) or 2 (fall)")
            payload["triggerDirection"] = int(trigger_direction)
        if ref_px is None:
            ref_px = tpx
    if ref_px is not None and q * ref_px < float(sp["min_notional"]) - 1e-9:
        raise ValueError(f"notional {q * ref_px:.4f} below min_notional {sp['min_notional']}")
    if reduce_only:
        payload["reduceOnly"] = True
    if client_order_id:
        cid = str(client_order_id)
        if len(cid) > 36 or not cid.isalnum():
            raise ValueError("client_order_id must be alphanumeric and <= 36 chars")
        payload["orderLinkId"] = cid
    return payload


def _default_transport(method: str, url: str, params: dict[str, Any] | None, headers: dict[str, str]) -> dict[str, Any]:
    data = None
    hdrs = {"User-Agent": "smc-e2e-bybit/0.1", "Accept": "application/json", **headers}
    if method.upper() == "GET":
        if params:
            url = url + "?" + urllib.parse.urlencode(params)
    else:
        data = json.dumps(params or {}).encode("utf-8")
        hdrs["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, headers=hdrs, method=method.upper())
    with urllib.request.urlopen(req, timeout=20) as resp:  # noqa: S310 - fixed Bybit hosts
        return json.loads(resp.read().decode("utf-8"))


class BybitV5Client:
    """Minimal Bybit V5 REST client (public + signed), dry-run by default."""

    def __init__(
        self,
        api_key: str | None = None,
        api_secret: str | None = None,
        demo: bool = True,
        dry_run: bool = True,
        transport: Transport | None = None,
        timeout: float = 20.0,
    ):
        self.demo = bool(demo)
        self.dry_run = bool(dry_run)
        if not self.demo and not self.dry_run and os.environ.get("E2E_ALLOW_BYBIT_LIVE") != "1":
            raise RuntimeError("live Bybit execution is blocked; set E2E_ALLOW_BYBIT_LIVE=1 explicitly")
        if api_key is None or api_secret is None:
            if self.demo:
                api_key = api_key or os.environ.get("BYBIT_DEMO_API_KEY") or os.environ.get("BYBIT_API_KEY")
                api_secret = api_secret or os.environ.get("BYBIT_DEMO_API_SECRET") or os.environ.get("BYBIT_API_SECRET")
            else:
                api_key = api_key or os.environ.get("BYBIT_API_KEY")
                api_secret = api_secret or os.environ.get("BYBIT_API_SECRET")
        self.api_key = api_key or ""
        self.api_secret = api_secret or ""
        self.base_url = DEMO_BASE_URL if self.demo else MAIN_BASE_URL
        self.transport = transport or _default_transport
        self.timeout = timeout
        self._dry_seq = 0

    def _headers(self, signed: bool, payload: str) -> dict[str, str]:
        h: dict[str, str] = {}
        if signed:
            if not self.api_key or not self.api_secret:
                raise RuntimeError("Bybit API credentials are required for signed endpoints")
            ts = str(int(time.time() * 1000))
            h.update({
                "X-BAPI-API-KEY": self.api_key,
                "X-BAPI-TIMESTAMP": ts,
                "X-BAPI-RECV-WINDOW": RECV_WINDOW,
                "X-BAPI-SIGN": sign_request(self.api_key, self.api_secret, ts, RECV_WINDOW, payload),
                "X-BAPI-SIGN-TYPE": "2",
            })
        return h

    def _request(self, method: str, path: str, params: dict[str, Any] | None = None, signed: bool = False) -> dict[str, Any]:
        if method.upper() == "GET":
            payload = urllib.parse.urlencode(params or {})
        else:
            payload = json.dumps(params or {}, separators=(",", ":"), sort_keys=True)
        headers = self._headers(signed, payload) if signed else {}
        resp = self.transport(method.upper(), self.base_url + path, params, headers)
        if int(resp.get("retCode", -1)) != 0:
            raise BybitAPIError(int(resp.get("retCode", -1)), str(resp.get("retMsg", "")), resp)
        return resp

    # ---- public endpoints ----
    def get_server_time(self) -> dict[str, Any]:
        return self._request("GET", "/v5/market/time")

    def get_instruments_info(self, symbol: str, category: str = "linear") -> dict[str, Any]:
        sym = normalize_symbol(symbol)
        return self._request("GET", "/v5/market/instruments-info", {"category": category, "symbol": sym})

    def get_tickers(self, symbol: str, category: str = "linear") -> dict[str, Any]:
        sym = normalize_symbol(symbol)
        return self._request("GET", "/v5/market/tickers", {"category": category, "symbol": sym})

    def get_klines(self, symbol: str, interval: str = "15", limit: int = 200, category: str = "linear") -> dict[str, Any]:
        sym = normalize_symbol(symbol)
        return self._request("GET", "/v5/market/kline", {
            "category": category, "symbol": sym, "interval": str(interval), "limit": int(limit),
        })

    # ---- private endpoints (dry-run returns synthetic ack without network) ----
    def _private(self, method: str, path: str, params: dict[str, Any], dry_result: dict[str, Any]) -> dict[str, Any]:
        if self.dry_run:
            return {"retCode": 0, "retMsg": "OK", "result": {"dry_run": True, **dry_result}, "time": int(time.time() * 1000)}
        return self._request(method, path, params, signed=True)

    def get_wallet_balance(self, account_type: str = "UNIFIED") -> dict[str, Any]:
        return self._private("GET", "/v5/account/wallet-balance", {"accountType": account_type},
                             {"list": [{"accountType": account_type, "totalEquity": "10000"}]})

    def get_positions(self, symbol: str | None = None, settle_coin: str = "USDT") -> dict[str, Any]:
        p: dict[str, Any] = {"category": "linear", "settleCoin": settle_coin}
        if symbol:
            p["symbol"] = normalize_symbol(symbol)
        return self._private("GET", "/v5/position/list", p, {"list": []})

    def place_order(self, payload: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(payload, dict) or "symbol" not in payload or "qty" not in payload:
            raise ValueError("place_order requires a build_order_payload() dict")
        if not self.dry_run and not self.demo and os.environ.get("E2E_ALLOW_BYBIT_LIVE") != "1":
            raise RuntimeError("live order placement blocked; set E2E_ALLOW_BYBIT_LIVE=1")
        self._dry_seq += 1
        return self._private("POST", "/v5/order/create", payload, {
            "orderId": f"DRY-{self._dry_seq:06d}",
            "orderLinkId": payload.get("orderLinkId", f"DRY{self._dry_seq:06d}"),
        })

    def cancel_order(self, symbol: str, order_id: str | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        sym = normalize_symbol(symbol)
        if not order_id and not client_order_id:
            raise ValueError("cancel_order requires order_id or client_order_id")
        p: dict[str, Any] = {"category": "linear", "symbol": sym}
        if order_id:
            p["orderId"] = order_id
        if client_order_id:
            p["orderLinkId"] = client_order_id
        return self._private("POST", "/v5/order/cancel", p, {"orderId": order_id or "DRY"})

    def set_leverage(self, symbol: str, leverage: float, buy_leverage: float | None = None,
                     sell_leverage: float | None = None) -> dict[str, Any]:
        sym = normalize_symbol(symbol)
        bl = float(leverage if buy_leverage is None else buy_leverage)
        sl = float(leverage if sell_leverage is None else sell_leverage)
        return self._private("POST", "/v5/position/set-leverage", {
            "category": "linear", "symbol": sym,
            "buyLeverage": str(bl), "sellLeverage": str(sl),
        }, {"leverage": str(leverage)})


@dataclass
class OrderAck:
    order_id: str
    client_order_id: str
    dry_run: bool
    payload: dict[str, Any]


class DemoExecutionAdapter:
    """High-level Bybit demo order helpers built on :class:`BybitV5Client`.

    Every method builds a validated Bybit V5 payload and delegates to the
    client; in ``dry_run`` mode nothing is sent.  Live mainnet placement is
    refused by the client unless ``E2E_ALLOW_BYBIT_LIVE=1``.
    """

    def __init__(self, client: BybitV5Client, sequence_start: int = 0):
        self.client = client
        self._seq = int(sequence_start)

    def _cid(self, symbol: str, role: str) -> str:
        self._seq += 1
        cid = f"SMC4{symbol}{role}{self._seq:05d}"
        return cid[:36].upper()

    def _place(self, payload: dict[str, Any]) -> OrderAck:
        resp = self.client.place_order(payload)
        res = resp.get("result", {})
        return OrderAck(
            order_id=str(res.get("orderId", "")),
            client_order_id=str(res.get("orderLinkId", payload.get("orderLinkId", ""))),
            dry_run=bool(res.get("dry_run", self.client.dry_run)),
            payload=payload,
        )

    def entry_limit(self, symbol: str, direction: int, qty: float, price: float) -> OrderAck:
        side = "Buy" if int(direction) == 1 else "Sell"
        payload = build_order_payload(
            symbol, side, qty, price=price, order_type="Limit",
            time_in_force="GTC", client_order_id=self._cid(symbol, "ENT"),
        )
        return self._place(payload)

    def exit_market(self, symbol: str, position_direction: int, qty: float, role: str = "X") -> OrderAck:
        side = "Sell" if int(position_direction) == 1 else "Buy"
        payload = build_order_payload(
            symbol, side, qty, order_type="Market", reduce_only=True,
            client_order_id=self._cid(symbol, role[:2]),
        )
        return self._place(payload)

    def tp1_limit(self, symbol: str, position_direction: int, qty: float, price: float) -> OrderAck:
        """V5 TP1: resting reduce-only LIMIT at TP1 (maker, 30% leg)."""
        side = "Sell" if int(position_direction) == 1 else "Buy"
        payload = build_order_payload(
            symbol, side, qty, price=price, order_type="Limit", reduce_only=True,
            time_in_force="GTC", client_order_id=self._cid(symbol, "T1"),
        )
        return self._place(payload)

    def tp2_market(self, symbol: str, position_direction: int, qty: float) -> OrderAck:
        """V5 TP2: MARKET reduce-only for the remaining 70% leg (taker)."""
        return self.exit_market(symbol, position_direction, qty, role="T2")

    def stop_loss_market(
        self, symbol: str, position_direction: int, qty: float,
        trigger_price: float | None = None,
    ) -> OrderAck:
        """V5 SL: reduce-only MARKET (or stop-market when trigger_price given)."""
        side = "Sell" if int(position_direction) == 1 else "Buy"
        payload = build_order_payload(
            symbol, side, qty, order_type="Market", reduce_only=True,
            client_order_id=self._cid(symbol, "SL"),
            trigger_price=trigger_price,
            trigger_direction=(2 if int(position_direction) == 1 else 1) if trigger_price is not None else None,
        )
        return self._place(payload)

    def tp1_fallback_stop_market(
        self, symbol: str, position_direction: int, qty: float, trigger_price: float,
    ) -> OrderAck:
        """V5 TP1 fallback: reduce-only STOP_MARKET at TP1 for the remaining 70%."""
        side = "Sell" if int(position_direction) == 1 else "Buy"
        payload = build_order_payload(
            symbol, side, qty, order_type="Market", reduce_only=True,
            client_order_id=self._cid(symbol, "FB"),
            trigger_price=trigger_price,
            trigger_direction=(2 if int(position_direction) == 1 else 1),
        )
        return self._place(payload)

    def cancel(self, symbol: str, order_id: str | None = None, client_order_id: str | None = None) -> dict[str, Any]:
        return self.client.cancel_order(symbol, order_id=order_id, client_order_id=client_order_id)
