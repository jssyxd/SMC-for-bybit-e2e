"""Fetch Bybit public history and build the exact causal E2E feature panel.

The live trader refreshes OHLCV 15m/1h/4h and funding history through Bybit's
public REST API and reuses the same ``build_panel`` / ``build_candidate_matrix``
code as the walk-forward research pipeline (run #9).  No features are computed
from unclosed candles: klines with ``start + interval > now_ms`` are dropped.
"""
from __future__ import annotations

import json
import time
import urllib.parse
import urllib.request
from typing import Any, Callable

import numpy as np
import pandas as pd

from ..config import E2EConfig
from ..features.panel import build_candidate_matrix, build_panel
from ..features.smc import build_candidates
from ..types import TF_MS

__all__ = [
    "PUBLIC_BASE_URL",
    "fetch_live_inputs",
    "build_live_decision_frame",
    "select_latest_candidates",
]

PUBLIC_BASE_URL = "https://api.bybit.com"
_INTERVAL = {"15m": "15", "1h": "60", "4h": "240"}
_TF_MS = {"15m": 15 * 60 * 1000, "1h": 60 * 60 * 1000, "4h": 4 * 60 * 60 * 1000}


def _get_json(url: str, params: dict[str, Any] | None = None, timeout: float = 20.0,
               opener: Callable[..., Any] | None = None) -> dict[str, Any]:
    if params:
        url = f"{url}?{urllib.parse.urlencode(params)}"
    req = urllib.request.Request(url, headers={"Accept": "application/json", "User-Agent": "smc-v4-live/1"})
    fn = opener or urllib.request.urlopen
    last_exc: Exception | None = None
    for attempt in range(5):
        try:
            with fn(req, timeout=timeout) as resp:
                out = json.loads(resp.read().decode("utf-8"))
            ret = int(out.get("retCode", -1))
            if ret == 0:
                return out
            msg = str(out.get("retMsg", ""))
            last_exc = RuntimeError(f"Bybit public API {url} failed retCode={ret} retMsg={msg}")
            # 10006 = rate limit; back off and retry with a little jitter-free delay.
            if ret == 10006 and attempt < 4:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise last_exc
        except Exception as exc:
            last_exc = exc
            if attempt < 4:
                time.sleep(1.0 * (attempt + 1))
                continue
            raise
    raise RuntimeError(f"Bybit public API {url} failed: {last_exc}")


def _parse_klines(rows: list[list[Any]], tf: str, now_ms: int) -> pd.DataFrame:
    step = _TF_MS[tf]
    data: dict[int, tuple[float, float, float, float, float, float]] = {}
    for row in rows:
        if not row or len(row) < 7:
            continue
        start = int(row[0])
        # Only include candles that have fully closed at decision time.
        if start + step > int(now_ms):
            continue
        o, h, l, c, v, qv = (float(x) for x in row[1:7])
        data[start] = (o, h, l, c, v, qv)
    if not data:
        return pd.DataFrame(columns=["timestamp", "open_time", "close_ms", "close_time", "open", "high", "low", "close", "volume", "quote_volume"])
    starts = sorted(data)
    ts = np.asarray(starts, dtype=np.int64)
    vals = np.asarray([data[t] for t in starts], dtype=float)
    close_ms = ts + step
    return pd.DataFrame({
        "timestamp": ts,
        "open_time": pd.to_datetime(ts, unit="ms", utc=True),
        "close_ms": close_ms,
        "close_time": pd.to_datetime(close_ms, unit="ms", utc=True),
        "open": vals[:, 0], "high": vals[:, 1], "low": vals[:, 2], "close": vals[:, 3],
        "volume": vals[:, 4], "quote_volume": vals[:, 5],
    })


def _fetch_klines(symbol: str, tf: str, limit: int, now_ms: int,
                  base_url: str, opener: Callable[..., Any] | None = None) -> pd.DataFrame:
    out = _get_json(
        base_url + "/v5/market/kline",
        {"category": "linear", "symbol": symbol, "interval": _INTERVAL[tf], "limit": int(limit)},
        opener=opener,
    )
    return _parse_klines(out.get("result", {}).get("list", []), tf, now_ms)


def _fetch_funding(symbol: str, limit: int, base_url: str,
                   opener: Callable[..., Any] | None = None) -> pd.DataFrame:
    out = _get_json(
        base_url + "/v5/market/funding/history",
        {"category": "linear", "symbol": symbol, "limit": int(limit)},
        opener=opener,
    )
    rows: list[tuple[int, float]] = []
    for r in out.get("result", {}).get("list", []) or []:
        try:
            ts = int(r.get("fundingRateTimestamp") or r.get("ts_event") or r.get("timestamp"))
            rate = float(r.get("fundingRate") if "fundingRate" in r else r.get("funding_rate"))
            rows.append((ts, rate))
        except Exception:
            continue
    if not rows:
        return pd.DataFrame({"ts_event": np.array([], dtype=np.int64),
                             "funding_rate": np.array([], dtype=float),
                             "funding_interval_hours": np.array([], dtype=int)})
    df = pd.DataFrame(rows, columns=["ts_event", "funding_rate"]).drop_duplicates("ts_event").sort_values("ts_event")
    df["funding_interval_hours"] = 8
    return df.reset_index(drop=True)


def fetch_live_inputs(
    cfg: E2EConfig,
    *,
    now_ms: int | None = None,
    base_url: str = PUBLIC_BASE_URL,
    kline_limit: int = 1000,
    funding_limit: int = 200,
    opener: Callable[..., Any] | None = None,
) -> tuple[dict[str, pd.DataFrame], dict[str, dict[str, pd.DataFrame]], dict[str, pd.DataFrame], dict[str, Any]]:
    """Fetch closed Bybit bars/funding for all configured symbols."""
    now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
    bars: dict[str, pd.DataFrame] = {}
    htf: dict[str, dict[str, pd.DataFrame]] = {}
    funding: dict[str, pd.DataFrame] = {}
    for sym in cfg.universe.symbols:
        bars[sym] = _fetch_klines(sym, cfg.universe.timeframe, kline_limit, now_ms, base_url, opener=opener)
        time.sleep(0.15)
        htf[sym] = {}
        for tf in cfg.universe.higher_timeframes:
            htf[sym][tf] = _fetch_klines(sym, tf, kline_limit, now_ms, base_url, opener=opener)
            time.sleep(0.15)
        funding[sym] = _fetch_funding(sym, funding_limit, base_url, opener=opener)
        time.sleep(0.15)
    meta = {
        "now_ms": now_ms,
        "base_url": base_url,
        "rows": {s: int(len(df)) for s, df in bars.items()},
        "htf_rows": {s: {tf: int(len(df)) for tf, df in d.items()} for s, d in htf.items()},
        "funding_rows": {s: int(len(df)) for s, df in funding.items()},
    }
    return bars, htf, funding, meta


def build_live_decision_frame(
    cfg: E2EConfig,
    *,
    now_ms: int | None = None,
    base_url: str = PUBLIC_BASE_URL,
    kline_limit: int = 1000,
    funding_limit: int = 200,
    opener: Callable[..., Any] | None = None,
) -> tuple[int | None, pd.DataFrame, list[str], dict[str, Any]]:
    """Fetch + build panel + candidate matrix and return latest closed 15m candidates.

    Returns ``(target_close_ms, candidate_matrix_for_latest_bar, feature_names, meta)``.
    Candidates are restricted to the latest timestamp common to all symbols,
    so cross-sectional features are complete.
    """
    bars, htf, funding, meta = fetch_live_inputs(
        cfg, now_ms=now_ms, base_url=base_url, kline_limit=kline_limit,
        funding_limit=funding_limit, opener=opener,
    )
    for sym in cfg.universe.symbols:
        if bars.get(sym) is None or len(bars[sym]) == 0:
            raise RuntimeError(f"no closed 15m bars for {sym}")
    panel = build_panel(bars, funding, cfg, htf_bars_by_symbol=htf)
    # latest common close timestamp across symbols
    common: set[int] | None = None
    for sym in cfg.universe.symbols:
        ts = set(panel[sym]["close_ms"].astype(int).tolist())
        common = ts if common is None else (common & ts)
    if not common:
        raise RuntimeError("no common closed 15m timestamp across symbols")
    target_ts = int(max(common))
    smc_features = {sym: panel[sym] for sym in cfg.universe.symbols}
    cands = build_candidates(smc_features, cfg, apply_gate=False)
    if len(cands):
        cands = cands.loc[cands["ts_ms"].astype(np.int64) == target_ts].reset_index(drop=True)
    matrix, fnames = build_candidate_matrix(panel, cands, cfg)
    meta["target_close_ms"] = target_ts
    meta["n_candidates"] = int(len(matrix))
    return target_ts, matrix, fnames, meta


def select_latest_candidates(
    matrix: pd.DataFrame,
    *,
    feature_names: list[str],
    gate_u_max: float,
    gate_c_max: float,
    min_belief: float = 0.50,
) -> pd.DataFrame:
    """Apply the run #9 fold gate to the latest candidate matrix."""
    if matrix is None or len(matrix) == 0:
        return matrix
    out = matrix.copy()
    # candidate matrix rows already satisfy score/min_score envelope; enforce fold gate
    gate = (
        (out["u"].astype(float) <= float(gate_u_max))
        & (out["c"].astype(float) < float(gate_c_max))
        & (np.maximum(out["b_bull"].astype(float), out["b_bear"].astype(float)) >= float(min_belief))
    )
    if "features_complete" in out.columns:
        gate &= out["features_complete"].astype(bool)
    out = out.loc[gate].reset_index(drop=True)
    return out
