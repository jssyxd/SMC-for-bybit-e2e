"""Bybit linear-perpetual data access: governed OHLCV lake + funding.

Canonical symbols are ``BTCUSDT``, ``ETHUSDT``, ``BNBUSDT``.  The lake is the
governed Parquet layer built by ``dataBaseLake``'s Bybit pipeline; bar
``timestamp`` is the bar *open* time in UTC ms and ``close_ms`` is the
decision time (``timestamp + TF_MS[tf]``).
"""
from __future__ import annotations

import hashlib
from pathlib import Path
from typing import Any, Mapping

import numpy as np
import pandas as pd

from ..config import (
    DEFAULT_DATA_ROOT,
    DEFAULT_FUNDING_ROOT,
    DEFAULT_INSTRUMENT_IDS,
    DEFAULT_SYMBOLS,
    E2EConfig,
)
from ..types import TF_MS

__all__ = [
    "instrument_id",
    "normalize_symbol",
    "linear_alias",
    "parquet_path",
    "funding_path",
    "validate_bars",
    "validate_funding",
    "load_bars",
    "load_funding",
    "load_universe_bars",
    "load_universe_funding",
    "audit_universe",
]

def normalize_symbol(raw: str) -> str:
    """Map any accepted Bybit symbol form to the canonical ``BTCUSDT`` form.

    Accepts ``BTCUSDT``, ``BTCUSDT.LINEAR``, ``BTCUSDT-LINEAR``,
    ``BTCUSDT-LINEAR.BYBIT`` and lower-case variants.
    """
    s = str(raw).strip().upper()
    if not s:
        raise ValueError("empty symbol")
    # strip venue suffix e.g. ".BYBIT"
    if "." in s:
        head, tail = s.rsplit(".", 1)
        if tail in ("BYBIT", "LINEAR"):
            s = head
        # "BTCUSDT.LINEAR" -> head "BTCUSDT"; "BTCUSDT-LINEAR.BYBIT" -> "BTCUSDT-LINEAR"
    if s.endswith("-LINEAR"):
        s = s[: -len("-LINEAR")]
    if s not in DEFAULT_SYMBOLS:
        raise ValueError(f"unsupported symbol {raw!r}; expected one of {DEFAULT_SYMBOLS}")
    return s


def instrument_id(symbol: str, cfg: E2EConfig | None = None) -> str:
    """NautilusTrader/Bybit instrument id, e.g. ``BTCUSDT-LINEAR.BYBIT``."""
    sym = normalize_symbol(symbol)
    if cfg is not None and sym in cfg.universe.instrument_ids:
        return cfg.universe.instrument_ids[sym]
    return DEFAULT_INSTRUMENT_IDS[sym]


def linear_alias(symbol: str) -> str:
    """The user-facing ``BTCUSDT.LINEAR`` alias for a canonical symbol."""
    return f"{normalize_symbol(symbol)}.LINEAR"


def parquet_path(data_root: str | Path, symbol: str, tf: str = "15m") -> Path:
    if tf not in ("15m", "30m", "1h", "4h"):
        raise ValueError(f"timeframe {tf!r} not in Bybit lake")
    sym = normalize_symbol(symbol)
    return Path(data_root) / sym / tf / f"{sym}_{tf}.parquet"


def funding_path(funding_root: str | Path, symbol: str) -> Path:
    sym = normalize_symbol(symbol)
    return Path(funding_root) / sym / f"{sym}_funding_rate.parquet"


def validate_bars(df: pd.DataFrame, symbol: str, tf: str) -> None:
    """Validate Bybit OHLCV invariants; raise ValueError on any violation."""
    step = TF_MS[tf]
    required = ("timestamp", "open", "high", "low", "close", "volume")
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"{symbol} {tf}: missing columns {missing}")
    if len(df) == 0:
        raise ValueError(f"{symbol} {tf}: empty")
    x = df[list(required)].to_numpy(dtype=float)
    if not np.isfinite(x).all():
        raise ValueError(f"{symbol} {tf}: non-finite values")
    ts = df["timestamp"].to_numpy(dtype=np.int64)
    if not np.all(np.diff(ts) > 0):
        raise ValueError(f"{symbol} {tf}: timestamps not strictly increasing")
    if len(np.unique(ts)) != len(ts):
        raise ValueError(f"{symbol} {tf}: duplicate timestamps")
    if np.any(np.diff(ts) % step != 0):
        raise ValueError(f"{symbol} {tf}: timestamps not aligned to {tf} grid")
    o, h, l, c = (df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
    if not (np.all(h >= np.maximum(o, c)) and np.all(l <= np.minimum(o, c)) and np.all(h >= l)):
        raise ValueError(f"{symbol} {tf}: OHLC envelope violation")
    if not (np.all(o > 0) and np.all(h > 0) and np.all(l > 0) and np.all(c > 0)):
        raise ValueError(f"{symbol} {tf}: non-positive price")
    if not np.all(df["volume"].to_numpy(dtype=float) >= 0):
        raise ValueError(f"{symbol} {tf}: negative volume")
    if "quote_volume" in df.columns:
        qv = df["quote_volume"].to_numpy(dtype=float)
        if not np.isfinite(qv).all():
            raise ValueError(f"{symbol} {tf}: non-finite quote_volume")
        if not np.all(qv >= 0):
            raise ValueError(f"{symbol} {tf}: negative quote_volume")


def validate_funding(df: pd.DataFrame, symbol: str) -> None:
    required = ("ts_event", "funding_rate")
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"{symbol} funding: missing columns {missing}")
    if len(df) == 0:
        raise ValueError(f"{symbol} funding: empty")
    ts = df["ts_event"].to_numpy(dtype=np.int64)
    if not np.all(np.diff(ts) > 0):
        raise ValueError(f"{symbol} funding: ts_event not strictly increasing")
    if len(np.unique(ts)) != len(ts):
        raise ValueError(f"{symbol} funding: duplicate ts_event")
    if not np.isfinite(df["funding_rate"].to_numpy(dtype=float)).all():
        raise ValueError(f"{symbol} funding: non-finite rate")
    if "funding_interval_hours" in df.columns:
        iv = df["funding_interval_hours"].to_numpy(dtype=int)
        if len(np.unique(iv)) != 1 and len(iv) > 0:
            raise ValueError(f"{symbol} funding: inconsistent funding_interval_hours")
        step = int(iv[0]) * 3600 * 1000 if len(iv) else 0
        if step > 0 and np.any(ts % step != 0):
            raise ValueError(f"{symbol} funding: ts_event off the {iv[0]}h grid")


def load_bars(
    symbol: str,
    tf: str = "15m",
    data_root: str | Path | None = None,
    validate: bool = True,
) -> pd.DataFrame:
    """Load one Bybit governed OHLCV parquet.

    Returns a sorted frame with columns:
    ``timestamp, open_time, close_ms, close_time, open, high, low, close,
    volume, quote_volume``.
    """
    root = Path(data_root or DEFAULT_DATA_ROOT)
    sym = normalize_symbol(symbol)
    path = parquet_path(root, sym, tf)
    if not path.exists():
        raise FileNotFoundError(f"Bybit bars not found: {path}")
    df = pd.read_parquet(path)
    if "quote_volume" not in df.columns:
        df["quote_volume"] = df["close"].astype(float) * df["volume"].astype(float)
    if validate:
        validate_bars(df, sym, tf)  # validate source order (strictly increasing) before sorting
    df = df.sort_values("timestamp").reset_index(drop=True)
    ts = df["timestamp"].astype("int64")
    df["timestamp"] = ts
    df["open_time"] = pd.to_datetime(ts, unit="ms", utc=True)
    df["close_ms"] = ts + TF_MS[tf]
    df["close_time"] = pd.to_datetime(df["close_ms"], unit="ms", utc=True)
    cols = [
        "timestamp", "open_time", "close_ms", "close_time",
        "open", "high", "low", "close", "volume", "quote_volume",
    ]
    return df[cols]


def load_funding(
    symbol: str,
    funding_root: str | Path | None = None,
    validate: bool = True,
) -> pd.DataFrame:
    """Load Bybit funding-rate history for one symbol.

    Returns columns ``ts_event, funding_rate, funding_interval_hours`` sorted by
    ``ts_event`` (UTC epoch ms).
    """
    root = Path(funding_root or DEFAULT_FUNDING_ROOT)
    sym = normalize_symbol(symbol)
    path = funding_path(root, sym)
    if not path.exists():
        raise FileNotFoundError(f"Bybit funding not found: {path}")
    df = pd.read_parquet(path)
    if "funding_interval_hours" not in df.columns:
        df["funding_interval_hours"] = 8
    keep = ["ts_event", "funding_rate", "funding_interval_hours"]
    df = df[keep].sort_values("ts_event").reset_index(drop=True)
    if validate:
        validate_funding(df, sym)
    return df


def load_universe_bars(cfg: E2EConfig) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    for sym in cfg.universe.symbols:
        out[sym] = load_bars(sym, cfg.universe.timeframe, cfg.data.root, cfg.data.validate)
    return out


def load_universe_funding(cfg: E2EConfig) -> dict[str, pd.DataFrame]:
    out: dict[str, pd.DataFrame] = {}
    for sym in cfg.universe.symbols:
        try:
            out[sym] = load_funding(sym, cfg.data.funding_root)
        except FileNotFoundError:
            if cfg.costs.include_funding:
                raise
            out[sym] = pd.DataFrame(
                {"ts_event": np.array([], dtype=np.int64), "funding_rate": np.array([], dtype=float),
                 "funding_interval_hours": np.array([], dtype=int)}
            )
    return out


def _file_sha256(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _audit_bars(df: pd.DataFrame, sym: str, tf: str, root: Path) -> dict[str, Any]:
    step = TF_MS[tf]
    ts = df["timestamp"].to_numpy(dtype=np.int64)
    diffs = np.diff(ts) if len(ts) > 1 else np.array([], dtype=np.int64)
    o = df["open"].to_numpy(dtype=float)
    h = df["high"].to_numpy(dtype=float)
    l = df["low"].to_numpy(dtype=float)
    c = df["close"].to_numpy(dtype=float)
    v = df["volume"].to_numpy(dtype=float)
    rep: dict[str, Any] = {
        "symbol": sym,
        "timeframe": tf,
        "path": str(root / sym / tf / f"{sym}_{tf}.parquet"),
        "rows": int(len(df)),
        "first_open_ms": int(ts[0]) if len(ts) else None,
        "last_close_ms": int(ts[-1] + step) if len(ts) else None,
        "first_utc": str(df["open_time"].iloc[0]) if len(df) else None,
        "last_close_utc": str(df["close_time"].iloc[-1]) if len(df) else None,
        "monotonic": bool(np.all(diffs > 0)) if len(diffs) else True,
        "duplicates": int(len(ts) - len(np.unique(ts))),
        "gap_count": int(np.sum(diffs > step)) if len(diffs) else 0,
        "max_gap_ms": int(diffs.max()) if len(diffs) else 0,
        "grid_misaligned": int(np.sum(diffs % step != 0)) if len(diffs) else 0,
        "ohlc_violations": int(np.sum(~((h >= np.maximum(o, c)) & (l <= np.minimum(o, c)) & (h >= l)))),
        "nonpositive_prices": int(np.sum((o <= 0) | (h <= 0) | (l <= 0) | (c <= 0))),
        "negative_volume": int(np.sum(v < 0)),
        "negative_quote_volume": int(
            np.sum(np.nan_to_num(df["quote_volume"].to_numpy(dtype=float), nan=0.0) < 0)
            if "quote_volume" in df.columns else 0
        ),
        "nonfinite": int(np.sum(~np.isfinite(np.column_stack([o, h, l, c, v])))),
        "sha256": _file_sha256(Path(root) / sym / tf / f"{sym}_{tf}.parquet"),
    }
    rep["ok"] = bool(
        rep["monotonic"] and rep["duplicates"] == 0 and rep["gap_count"] == 0
        and rep["grid_misaligned"] == 0 and rep["ohlc_violations"] == 0
        and rep["nonpositive_prices"] == 0 and rep["negative_volume"] == 0
        and rep["negative_quote_volume"] == 0
        and rep["nonfinite"] == 0 and rep["rows"] > 0
    )
    return rep


def _audit_funding(df: pd.DataFrame, sym: str, root: Path) -> dict[str, Any]:
    ts = df["ts_event"].to_numpy(dtype=np.int64) if len(df) else np.array([], dtype=np.int64)
    diffs = np.diff(ts) if len(ts) > 1 else np.array([], dtype=np.int64)
    intervals = df["funding_interval_hours"].to_numpy(dtype=int) if len(df) else np.array([], dtype=int)
    step = int(np.median(intervals) * 3600000) if len(intervals) else 8 * 3600000
    off_grid = int(np.sum(ts % step != 0)) if len(ts) and step > 0 else 0
    rep: dict[str, Any] = {
        "symbol": sym,
        "path": str(root / sym / f"{sym}_funding_rate.parquet"),
        "rows": int(len(df)),
        "first_ms": int(ts[0]) if len(ts) else None,
        "last_ms": int(ts[-1]) if len(ts) else None,
        "first_utc": (
            str(pd.to_datetime(int(ts[0]), unit="ms", utc=True)) if len(ts) else None
        ),
        "last_utc": (
            str(pd.to_datetime(int(ts[-1]), unit="ms", utc=True)) if len(ts) else None
        ),
        "median_interval_hours": float(step / 3600000),
        "monotonic": bool(np.all(diffs > 0)) if len(diffs) else True,
        "gap_count": int(np.sum(diffs > step)) if len(diffs) else 0,
        "off_grid": off_grid,
        "duplicates": int(len(ts) - len(np.unique(ts))),
        "nonfinite": int(np.sum(~np.isfinite(df["funding_rate"].to_numpy(dtype=float)))) if len(df) else 0,
        "sha256": _file_sha256(Path(root) / sym / f"{sym}_funding_rate.parquet"),
    }
    rep["ok"] = bool(
        rep["rows"] > 0 and rep["monotonic"] and rep["duplicates"] == 0
        and rep["gap_count"] == 0 and rep["off_grid"] == 0 and rep["nonfinite"] == 0
    )
    return rep


def audit_universe(cfg: E2EConfig) -> dict[str, Any]:
    """Audit every configured symbol, timeframe and funding series."""
    from ..governance import research_cutoff_ms

    root = Path(cfg.data.root)
    froot = Path(cfg.data.funding_root)
    tfs = (cfg.universe.timeframe, *cfg.universe.higher_timeframes)
    cutoff = int(research_cutoff_ms())
    report: dict[str, Any] = {
        "venue": cfg.universe.venue,
        "product": cfg.universe.product,
        "symbols": list(cfg.universe.symbols),
        "data_root": str(root),
        "funding_root": str(froot),
        "holdout_cutoff_ms": cutoff,
        "bars": [],
        "funding": [],
        "errors": [],
        "ok": True,
    }
    for sym in cfg.universe.symbols:
        for tf in tfs:
            try:
                df = load_bars(sym, tf, root, validate=False)
                try:
                    validate_bars(df, sym, tf)
                except ValueError as exc:
                    report["errors"].append(str(exc))
                rep = _audit_bars(df, sym, tf, root)
                rep["holdout_cutoff_ms"] = cutoff
                rep["holdout_ok"] = bool(
                    rep.get("last_close_ms") is None or int(rep["last_close_ms"]) <= cutoff
                )
                if not rep["holdout_ok"]:
                    report["errors"].append(
                        f"{sym} {tf}: data extends past holdout cutoff "
                        f"{rep['last_close_ms']} > {cutoff}"
                    )
                    rep["ok"] = False
                report["bars"].append(rep)
                if not rep["ok"]:
                    report["ok"] = False
            except Exception as exc:  # noqa: BLE001 - report every failure
                report["errors"].append(f"{sym} {tf}: {exc}")
                report["bars"].append({"symbol": sym, "timeframe": tf, "ok": False, "error": str(exc)})
                report["ok"] = False
        try:
            fdf = load_funding(sym, froot, validate=False)
            frep = _audit_funding(fdf, sym, froot)
            frep["holdout_cutoff_ms"] = cutoff
            frep["holdout_ok"] = bool(
                frep.get("last_ms") is None or int(frep["last_ms"]) <= cutoff
            )
            if not frep["holdout_ok"]:
                report["errors"].append(
                    f"{sym} funding: data extends past holdout cutoff "
                    f"{frep['last_ms']} > {cutoff}"
                )
                frep["ok"] = False
            report["funding"].append(frep)
            if not frep["ok"]:
                report["ok"] = False
        except Exception as exc:  # noqa: BLE001
            report["errors"].append(f"{sym} funding: {exc}")
            report["funding"].append({"symbol": sym, "ok": False, "error": str(exc)})
            report["ok"] = False
    if str(getattr(cfg.data, "execution_timeframe", "15m")) == "1m":
        from ..governance import research_cutoff_ms  # local import (avoid cycles)
        from ..evaluation.walkforward import parse_date_ms

        wf_start = parse_date_ms(cfg.walkforward.start)
        wf_end = parse_date_ms(cfg.walkforward.end)
        report["execution"] = []
        report["execution_root"] = str(cfg.data.execution_root)
        report["mark_root"] = str(cfg.data.mark_root)
        # ``cutoff`` is computed once at the top of audit_universe.
        for sym in cfg.universe.symbols:
            for kind, root, filename in (
                ("1m", Path(cfg.data.execution_root), f"{sym}_1m.parquet"),
                ("mark", Path(cfg.data.mark_root), f"{sym}_mark_1m.parquet"),
            ):
                p = root / sym / "1m" / filename
                entry: dict[str, Any] = {"symbol": sym, "kind": kind, "timeframe": "1m", "path": str(p)}
                try:
                    if not p.is_file():
                        raise FileNotFoundError(f"missing execution data file: {p}")
                    df = pd.read_parquet(p)
                    ts = df["timestamp"].to_numpy(dtype=np.int64)
                    close_ms = ts + 60_000
                    diffs = np.diff(ts) if len(ts) > 1 else np.array([], dtype=np.int64)
                    o, h, l, c = (df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
                    ohlc_bad = int(np.sum(~((h >= np.maximum(o, c)) & (l <= np.minimum(o, c)) & (h >= l))))
                    nonfinite = int(np.sum(~np.isfinite(df[["open", "high", "low", "close"]].to_numpy(dtype=float))))
                    gaps = int(np.sum(diffs > 60_000)) if len(diffs) else 0
                    dups = int(len(ts) - len(np.unique(ts)))
                    entry.update({
                        "rows": int(len(df)),
                        "first_open_ms": int(ts[0]) if len(ts) else None,
                        "last_close_ms": int(close_ms[-1]) if len(close_ms) else None,
                        "first_utc": str(pd.to_datetime(int(ts[0]), unit="ms", utc=True)) if len(ts) else None,
                        "last_close_utc": str(pd.to_datetime(int(close_ms[-1]), unit="ms", utc=True)) if len(close_ms) else None,
                        "gap_count": gaps,
                        "duplicates": dups,
                        "ohlc_violations": ohlc_bad,
                        "nonfinite": nonfinite,
                        "sha256": _file_sha256(p),
                    })
                    covered = bool(len(ts) > 0 and int(close_ms[0]) <= wf_start + 15 * 60_000 and int(close_ms[-1]) >= wf_end)
                    entry["coverage_ok"] = covered
                    # mark prices are consumed via close only; tolerate vendor
                    # high/open envelope anomalies (recorded, raw preserved).
                    ohlc_ok = True if kind == "mark" else (ohlc_bad == 0)
                    entry["ok"] = bool(
                        len(ts) > 0 and gaps == 0 and dups == 0 and ohlc_ok
                        and nonfinite == 0 and int(close_ms[-1]) <= cutoff and covered
                    )
                except Exception as exc:  # noqa: BLE001 - audit reports every failure
                    entry["ok"] = False
                    entry["error"] = str(exc)
                    report["errors"].append(f"{sym} {kind} 1m: {exc}")
                report["execution"].append(entry)
                if not entry.get("ok"):
                    report["ok"] = False
    if report["errors"]:
        report["ok"] = False
    return report
