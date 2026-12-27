"""Full research-window backfill for Bybit 1m OHLCV, 1m mark price and funding.

Everything is research-guarded against the sealed holdout
(``/opt/smc-governance/state/holdout_start``): end must be <= holdout start.
Data is written to staging (default ``SMC_v4/data_staging``), monthly parts are
resumable, and a global ``data-manifest.json`` records sha256/rows/ranges.

Sources (verified 2026-12-26/27):
- GET /v5/market/kline            interval=1, limit<=1000, returns (start, end]
- GET /v5/market/mark-price-kline interval=1, limit<=1000, returns [start, end]
- GET /v5/market/funding/history  limit<=200, startTime/endTime, newest first
"""
from __future__ import annotations

import hashlib
import json
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np
import pandas as pd

from ..config import DEFAULT_SYMBOLS
from ..governance import GovernanceViolation, research_cutoff_ms
from .bybit import normalize_symbol
from .bybit_next import (
    BYBIT_PUBLIC_API,
    STEP_1M_MS,
    audit_1m_bars,
)

__all__ = [
    "DEFAULT_STAGING_ROOT",
    "DEFAULT_1M_ROOT",
    "DEFAULT_MARK_ROOT",
    "DEFAULT_FUNDING_ROOT",
    "fetch_mark_price_1m_bars",
    "fetch_funding_history",
    "backfill_kline_staging",
    "backfill_data",
    "build_data_manifest",
]

DEFAULT_STAGING_ROOT = Path("/home/da/iflow/rdagent-crypto-SMC/SMC_v4/data_staging")
DEFAULT_1M_ROOT = DEFAULT_STAGING_ROOT / "bybit_1m"
DEFAULT_MARK_ROOT = DEFAULT_STAGING_ROOT / "bybit_mark"
DEFAULT_FUNDING_ROOT = DEFAULT_STAGING_ROOT / "bybit_funding"

JsonTransport = Callable[[str, dict[str, Any]], dict[str, Any]]
_THREAD_LOCAL = threading.local()
try:
    import requests as _requests
except Exception:  # noqa: BLE001
    _requests = None  # type: ignore[assignment]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _http_session() -> Any:
    sess = getattr(_THREAD_LOCAL, "session", None)
    if sess is None:
        if _requests is None:
            return None
        sess = _requests.Session()
        sess.headers.update({"User-Agent": "smc-e2e-backfill/0.1", "Accept": "application/json",
                             "Accept-Encoding": "gzip"})
        _THREAD_LOCAL.session = sess
    return sess


def _default_transport(path: str, params: dict[str, Any], timeout: float = 30.0, retries: int = 8) -> dict[str, Any]:
    sess = _http_session()
    last: Exception | None = None
    for attempt in range(retries):
        try:
            if sess is not None:
                resp = sess.get(BYBIT_PUBLIC_API + path, params=params, timeout=timeout)
                if resp.status_code in (403, 429, 500, 502, 503, 504):
                    last = RuntimeError(f"HTTP {resp.status_code}")
                    time.sleep(min(30.0, (1.5 ** attempt) + random.random()))
                    continue
                resp.raise_for_status()
                data = resp.json()
            else:
                url = BYBIT_PUBLIC_API + path + "?" + urllib.parse.urlencode(params)
                req = urllib.request.Request(url, headers={"User-Agent": "smc-e2e-backfill/0.1", "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed Bybit host
                    data = json.loads(resp.read().decode("utf-8"))
            code = int(data.get("retCode", -1))
            if code != 0:
                if code in (10006, 10018, 429):
                    last = RuntimeError(f"rate limited retCode={code}")
                    time.sleep(min(30.0, (1.5 ** attempt) + random.random()))
                    continue
                raise RuntimeError(f"Bybit API error retCode={code} retMsg={data.get('retMsg')}")
            return data
        except urllib.error.HTTPError as exc:
            last = exc
            if exc.code in (403, 429, 500, 502, 503, 504):
                time.sleep(min(30.0, (1.5 ** attempt) + random.random()))
                continue
            raise RuntimeError(f"Bybit HTTP {exc.code} for {path}") from exc
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt + 1 < retries:
                time.sleep(min(30.0, (1.5 ** attempt) + random.random()))
    raise RuntimeError(f"Bybit GET {path} failed after {retries} attempts: {last}")


def _get_json(path: str, params: dict[str, Any], transport: JsonTransport | None) -> dict[str, Any]:
    if transport is not None:
        data = transport(path, params)
        if int(data.get("retCode", -1)) != 0:
            raise RuntimeError(f"Bybit API error retCode={data.get('retCode')} retMsg={data.get('retMsg')}")
        return data
    return _default_transport(path, params)


def _month_windows(start_ms: int, end_ms: int) -> list[tuple[str, int, int]]:
    out: list[tuple[str, int, int]] = []
    cur = datetime.fromtimestamp(start_ms / 1000.0, tz=timezone.utc)
    y, m = cur.year, cur.month
    while True:
        mstart = int(datetime(y, m, 1, tzinfo=timezone.utc).timestamp() * 1000)
        if mstart >= end_ms:
            break
        ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
        nstart = int(datetime(ny, nm, 1, tzinfo=timezone.utc).timestamp() * 1000)
        ps, pe = max(int(start_ms), mstart), min(int(end_ms), nstart)
        if pe > ps:
            out.append((f"{y:04d}-{m:02d}", ps, pe))
        y, m = ny, nm
    return out


def _kline_path(out_root: str | Path, symbol: str, kind: str) -> Path:
    sym = normalize_symbol(symbol)
    sub = "1m" if kind == "1m" else "1m"
    name = f"{sym}_1m.parquet" if kind == "1m" else f"{sym}_mark_1m.parquet"
    return Path(out_root) / sym / sub / name


def _mark_path(out_root: str | Path, symbol: str) -> Path:
    return _kline_path(out_root, symbol, "mark")


def _funding_path(out_root: str | Path, symbol: str) -> Path:
    sym = normalize_symbol(symbol)
    return Path(out_root) / sym / f"{sym}_funding_rate.parquet"


def _part_path(final_path: Path, label: str) -> Path:
    return final_path.parent / "_parts" / f"{final_path.stem}_{label}.parquet"


def _normalize_rows(kind: str, rows: Iterable[list[Any]]) -> list[dict[str, Any]]:
    out = []
    for r in rows:
        ts = int(r[0])
        if kind == "1m":
            out.append({
                "timestamp": ts, "open": float(r[1]), "high": float(r[2]),
                "low": float(r[3]), "close": float(r[4]), "volume": float(r[5]),
                "quote_volume": float(r[6]) if len(r) > 6 and r[6] not in (None, "") else float(r[4]) * float(r[5]),
            })
        else:
            out.append({
                "timestamp": ts, "open": float(r[1]), "high": float(r[2]),
                "low": float(r[3]), "close": float(r[4]),
            })
    return out


def _download_kline_frame(
    kind: str,
    symbol: str,
    start_ms: int,
    end_ms: int,
    *,
    transport: JsonTransport | None = None,
    page_limit: int = 1000,
    sleep_s: float = 0.0,
) -> pd.DataFrame:
    sym = normalize_symbol(symbol)
    if kind not in ("1m", "mark"):
        raise ValueError(f"unknown kind {kind}")
    path = "/v5/market/kline" if kind == "1m" else "/v5/market/mark-price-kline"
    collected: dict[int, dict[str, Any]] = {}
    cursor = int(start_ms)
    pages = 0
    limit = min(1000, int(page_limit))
    while cursor < end_ms:
        if kind == "1m":
            # kline returns (start, end]; offset start by -1 bar to include cursor
            req_start = cursor - STEP_1M_MS
            req_end = min(end_ms, cursor + (limit - 1) * STEP_1M_MS)
        else:
            # mark-price-kline is inclusive on both ends
            req_start = cursor
            req_end = min(end_ms - STEP_1M_MS, cursor + (limit - 1) * STEP_1M_MS)
        if req_end < req_start:
            break
        resp = _get_json(path, {
            "category": "linear", "symbol": sym, "interval": "1",
            "start": req_start, "end": req_end, "limit": limit,
        }, transport)
        rows = resp.get("result", {}).get("list", []) or []
        pages += 1
        now_ms = int(time.time() * 1000)
        parsed = [
            r for r in _normalize_rows(kind, rows)
            if cursor <= int(r["timestamp"]) < end_ms and int(r["timestamp"]) <= req_end
            and int(r["timestamp"]) + STEP_1M_MS <= now_ms
        ]
        for r in parsed:
            collected[int(r["timestamp"])] = r
        if parsed:
            max_ts = max(int(r["timestamp"]) for r in parsed)
            cursor = max(cursor + STEP_1M_MS, min(max_ts + STEP_1M_MS, end_ms))
        else:
            cursor = min(end_ms, cursor + limit * STEP_1M_MS)
        if transport is None and cursor < end_ms and sleep_s > 0:
            time.sleep(sleep_s)
        if pages > 100_000:
            raise RuntimeError(f"pagination runaway for {sym} {kind}")
    df = pd.DataFrame(sorted(collected.values(), key=lambda x: x["timestamp"]))
    _validate_frame(kind, df, sym)
    return df


def _validate_frame(kind: str, df: pd.DataFrame, symbol: str) -> None:
    if len(df) == 0:
        raise RuntimeError(f"{symbol} {kind}: empty frame")
    ts = df["timestamp"].to_numpy(dtype=np.int64)
    if not np.all(np.diff(ts) > 0):
        raise ValueError(f"{symbol} {kind}: timestamps not strictly increasing")
    if np.any(ts % STEP_1M_MS != 0):
        raise ValueError(f"{symbol} {kind}: timestamps not 1m aligned")
    o, h, l, c = (df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
    # Bybit mark-price-kline occasionally has a tiny vendor high/open envelope
    # anomaly (verified 1 row in BNBUSDT 2022-05: open 303.56 > high 303.50).
    # Preserve raw data; execution/funding uses mark close only. 1m OHLCV stays strict.
    if kind == "1m" and not (np.all(h >= np.maximum(o, c)) and np.all(l <= np.minimum(o, c)) and np.all(h >= l)):
        raise ValueError(f"{symbol} {kind}: OHLC envelope violation")
    if not (np.all(o > 0) and np.all(h > 0) and np.all(l > 0) and np.all(c > 0)):
        raise ValueError(f"{symbol} {kind}: non-positive price")
    cols = list(df.columns)
    if not np.isfinite(df[cols].to_numpy(dtype=float)).all():
        raise ValueError(f"{symbol} {kind}: non-finite values")
    if kind == "1m" and np.any(df["volume"].to_numpy(dtype=float) < 0):
        raise ValueError(f"{symbol} 1m: negative volume")


def audit_mark_1m_bars(symbol: str, path: str | Path, *, start_ms: int | None = None,
                       end_ms: int | None = None, pages: int | None = None) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    p = Path(path)
    df = pd.read_parquet(p)
    ts = df["timestamp"].to_numpy(dtype=np.int64)
    diffs = np.diff(ts) if len(ts) > 1 else np.array([], dtype=np.int64)
    o, h, l, c = (df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
    cutoff = research_cutoff_ms()
    rep = {
        "schema": "smc.e2e.bybit_mark_1m_audit.v1",
        "symbol": sym,
        "interval": "1m",
        "kind": "mark",
        "path": str(p),
        "rows": int(len(df)),
        "requested_start_ms": start_ms,
        "requested_end_ms": end_ms,
        "first_open_ms": int(ts[0]) if len(ts) else None,
        "last_close_ms": int(ts[-1] + STEP_1M_MS) if len(ts) else None,
        "first_utc": str(pd.to_datetime(int(ts[0]), unit="ms", utc=True)) if len(ts) else None,
        "last_close_utc": str(pd.to_datetime(int(ts[-1] + STEP_1M_MS), unit="ms", utc=True)) if len(ts) else None,
        "gap_count": int(np.sum(diffs > STEP_1M_MS)) if len(diffs) else 0,
        "duplicates": int(len(ts) - len(np.unique(ts))),
        "grid_misaligned": int(np.sum(ts % STEP_1M_MS != 0)),
        "ohlc_violations": int(np.sum(~((h >= np.maximum(o, c)) & (l <= np.minimum(o, c)) & (h >= l)))),
        "nonpositive_prices": int(np.sum((o <= 0) | (h <= 0) | (l <= 0) | (c <= 0))),
        "nonfinite": int(np.sum(~np.isfinite(np.column_stack([o, h, l, c])))),
        "holdout_cutoff_ms": cutoff,
        "pages_fetched": pages,
        "sha256": _sha256_file(p),
        "size_bytes": int(p.stat().st_size),
        "fetched_utc": _utc_now(),
        "source": "Bybit V5 /v5/market/mark-price-kline interval=1",
    }
    covered = (
        start_ms is None or end_ms is None
        or (rep["first_open_ms"] is not None and rep["last_close_ms"] is not None
            and int(rep["first_open_ms"]) <= int(start_ms) and int(rep["last_close_ms"]) >= int(end_ms))
    )
    rep["requested_coverage_ok"] = bool(covered)
    # Mark price is consumed via close only; vendor OHLC envelope anomalies are
    # preserved and reported rather than silently repaired.
    rep["ok"] = bool(
        len(ts) > 0 and rep["duplicates"] == 0 and rep["gap_count"] == 0
        and rep["grid_misaligned"] == 0
        and rep["nonpositive_prices"] == 0 and rep["nonfinite"] == 0
        and rep["last_close_ms"] is not None and rep["last_close_ms"] <= cutoff
        and covered
    )
    if rep["ohlc_violations"]:
        rep["note"] = "vendor mark OHLC envelope anomalies preserved; mark close is authoritative for funding/triggers"
    p.with_suffix(".audit.json").write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return rep


def fetch_mark_price_1m_bars(
    symbol: str,
    start_ms: int,
    end_ms: int,
    out_root: str | Path = DEFAULT_MARK_ROOT,
    *,
    transport: JsonTransport | None = None,
    page_limit: int = 1000,
    sleep_s: float = 0.05,
    merge_existing: bool = True,
) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms <= start_ms:
        raise ValueError("end_ms must be > start_ms")
    cutoff = research_cutoff_ms()
    if end_ms > cutoff or start_ms >= cutoff:
        raise GovernanceViolation(f"refusing research mark fetch [{start_ms}, {end_ms}) at/after holdout {cutoff}")
    new_df = _download_kline_frame("mark", sym, start_ms, end_ms, transport=transport,
                                   page_limit=page_limit, sleep_s=sleep_s)
    if merge_existing:
        p = _mark_path(out_root, sym)
        if p.exists():
            old = pd.read_parquet(p)
            new_df = pd.concat([old, new_df], ignore_index=True)
            new_df = new_df.drop_duplicates("timestamp", keep="last").sort_values("timestamp").reset_index(drop=True)
    _validate_frame("mark", new_df, sym)
    out_path = _mark_path(out_root, sym)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".parquet.tmp")
    new_df.to_parquet(tmp, index=False)
    tmp.replace(out_path)
    audit = audit_mark_1m_bars(sym, out_path, start_ms=start_ms, end_ms=end_ms)
    if not audit["ok"]:
        try:
            out_path.replace(out_path.with_suffix(".parquet.invalid"))
        except OSError:
            pass
        raise RuntimeError(f"mark 1m audit failed for {sym}: {audit}")
    return audit


def fetch_funding_history(
    symbol: str,
    start_ms: int,
    end_ms: int,
    out_root: str | Path = DEFAULT_FUNDING_ROOT,
    *,
    transport: JsonTransport | None = None,
    sleep_s: float = 0.1,
) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms <= start_ms:
        raise ValueError("end_ms must be > start_ms")
    cutoff = research_cutoff_ms()
    if end_ms > cutoff or start_ms >= cutoff:
        raise GovernanceViolation(f"refusing research funding fetch [{start_ms}, {end_ms}) at/after holdout {cutoff}")
    collected: dict[int, float] = {}
    cursor = start_ms
    pages = 0
    # Bybit funding/history returns newest-first up to 200 rows; paginate by
    # bounded time windows so a 5-year request never truncates the earliest
    # settlements. 30 days holds <= 180 settlements even at a 4h interval.
    window_ms = 30 * 86_400_000
    while cursor < end_ms:
        win_end = min(end_ms, cursor + window_ms)
        resp = _get_json("/v5/market/funding/history", {
            "category": "linear", "symbol": sym,
            "startTime": cursor, "endTime": win_end - 1, "limit": 200,
        }, transport)
        rows = resp.get("result", {}).get("list", []) or []
        pages += 1
        for r in rows:
            ts = int(r.get("fundingRateTimestamp", 0))
            if cursor <= ts < win_end:
                collected[ts] = float(r.get("fundingRate", "nan"))
        cursor = win_end
        if transport is None and sleep_s > 0:
            time.sleep(sleep_s)
        if pages > 10_000:
            raise RuntimeError("funding pagination runaway")
    if not collected:
        raise RuntimeError(f"no funding history returned for {sym} [{start_ms}, {end_ms})")
    df = pd.DataFrame({
        "ts_event": sorted(collected),
        "funding_rate": [collected[t] for t in sorted(collected)],
    })
    df = df.drop_duplicates("ts_event").sort_values("ts_event").reset_index(drop=True)
    ts = df["ts_event"].to_numpy(dtype=np.int64)
    diffs = np.diff(ts)
    if len(diffs):
        median_ms = int(np.median(diffs))
        if median_ms <= 0 or median_ms % 3_600_000 != 0:
            raise ValueError(f"{sym} funding interval is not whole hours: {median_ms}")
        interval_h = int(round(median_ms / 3_600_000))
    else:
        interval_h = 8
    df["funding_interval_hours"] = interval_h
    out_path = _funding_path(out_root, sym)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(out_path)
    audit = audit_funding(sym, out_path, interval_h=interval_h, pages=pages,
                          start_ms=start_ms, end_ms=end_ms)
    if not audit["ok"]:
        try:
            out_path.replace(out_path.with_suffix(".parquet.invalid"))
        except OSError:
            pass
        raise RuntimeError(f"funding audit failed for {sym}: {audit}")
    return audit


def audit_funding(symbol: str, path: str | Path, *, interval_h: int | None = None,
                  pages: int | None = None, start_ms: int | None = None,
                  end_ms: int | None = None) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    p = Path(path)
    df = pd.read_parquet(p)
    ts = df["ts_event"].to_numpy(dtype=np.int64)
    diffs = np.diff(ts) if len(ts) > 1 else np.array([], dtype=np.int64)
    iv = int(interval_h) if interval_h is not None else (
        int(np.median(df["funding_interval_hours"].to_numpy(dtype=int))) if len(df) and "funding_interval_hours" in df.columns else 8
    )
    step = iv * 3_600_000
    cutoff = research_cutoff_ms()
    rep = {
        "schema": "smc.e2e.bybit_funding_audit.v1",
        "symbol": sym,
        "path": str(p),
        "rows": int(len(df)),
        "interval_hours": iv,
        "requested_start_ms": start_ms,
        "requested_end_ms": end_ms,
        "first_ms": int(ts[0]) if len(ts) else None,
        "last_ms": int(ts[-1]) if len(ts) else None,
        "first_utc": str(pd.to_datetime(int(ts[0]), unit="ms", utc=True)) if len(ts) else None,
        "last_utc": str(pd.to_datetime(int(ts[-1]), unit="ms", utc=True)) if len(ts) else None,
        "gap_count": int(np.sum(diffs > step)) if len(diffs) else 0,
        "off_grid": int(np.sum(ts % step != 0)) if len(ts) else 0,
        "duplicates": int(len(ts) - len(np.unique(ts))),
        "nonfinite": int(np.sum(~np.isfinite(df["funding_rate"].to_numpy(dtype=float)))),
        "holdout_cutoff_ms": cutoff,
        "pages_fetched": pages,
        "sha256": _sha256_file(p),
        "size_bytes": int(p.stat().st_size),
        "fetched_utc": _utc_now(),
        "source": "Bybit V5 /v5/market/funding/history",
    }
    repl = np.diff(df["funding_rate"].to_numpy(dtype=float)) if len(df) > 1 else np.array([])
    rep["rate_changes"] = int(np.sum(repl != 0)) if len(repl) else 0
    rep["ok"] = bool(
        len(ts) > 0 and rep["gap_count"] == 0 and rep["off_grid"] == 0 and rep["duplicates"] == 0
        and rep["nonfinite"] == 0 and rep["last_ms"] is not None and rep["last_ms"] < cutoff
    )
    p.with_suffix(".audit.json").write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return rep


def _part_complete(path: Path, start_ms: int, end_ms: int) -> bool:
    if not path.exists():
        return False
    try:
        df = pd.read_parquet(path)
    except Exception:  # noqa: BLE001
        return False
    if len(df) == 0 or "timestamp" not in df.columns:
        return False
    ts = df["timestamp"].to_numpy(dtype=np.int64)
    expected = (int(end_ms) - int(start_ms)) // STEP_1M_MS
    return bool(
        len(ts) == expected and int(ts[0]) == int(start_ms)
        and int(ts[-1]) == int(end_ms) - STEP_1M_MS
        and np.all(np.diff(ts) == STEP_1M_MS)
    )


def backfill_kline_staging(
    kind: str,
    symbol: str,
    start_ms: int,
    end_ms: int,
    out_root: str | Path,
    *,
    transport: JsonTransport | None = None,
    page_limit: int = 1000,
    sleep_s: float = 0.0,
    part_workers: int = 8,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Download/merge monthly 1m or mark parts for [start_ms, end_ms)."""
    sym = normalize_symbol(symbol)
    start_ms, end_ms = int(start_ms), int(end_ms)
    if kind not in ("1m", "mark"):
        raise ValueError(f"unknown kind {kind}")
    cutoff = research_cutoff_ms()
    if end_ms > cutoff or start_ms >= cutoff:
        raise GovernanceViolation(f"refusing backfill {kind} [{start_ms}, {end_ms}) at/after holdout {cutoff}")
    final_path = _kline_path(out_root, sym, kind)
    parts: list[Path] = []
    windows = _month_windows(start_ms, end_ms)
    pending: list[tuple[str, int, int, Path]] = []
    for label, ps, pe in windows:
        part = _part_path(final_path, label)
        parts.append(part)
        if not _part_complete(part, ps, pe):
            pending.append((label, ps, pe, part))
    lock = threading.Lock()
    completed = len(windows) - len(pending)

    def _download_part(item: tuple[str, int, int, Path]) -> None:
        nonlocal completed
        label, ps, pe, part = item
        df = _download_kline_frame(kind, sym, ps, pe, transport=transport,
                                   page_limit=page_limit, sleep_s=sleep_s)
        if len(df) != (pe - ps) // STEP_1M_MS:
            raise RuntimeError(
                f"{sym} {kind} {label}: incomplete rows {len(df)} expected {(pe - ps)//STEP_1M_MS}"
            )
        part.parent.mkdir(parents=True, exist_ok=True)
        tmp = part.with_suffix(".parquet.tmp")
        df.to_parquet(tmp, index=False)
        tmp.replace(part)
        with lock:
            completed += 1
            if log and (completed % 6 == 0 or completed == len(windows)):
                log(f"[backfill] {kind} {sym} {label} done ({completed}/{len(windows)})")

    if pending:
        with ThreadPoolExecutor(max_workers=max(1, int(part_workers))) as pex:
            futures = [pex.submit(_download_part, item) for item in pending]
            for fut in as_completed(futures):
                fut.result()
    if not parts:
        raise RuntimeError("no part windows generated")
    frames = [pd.read_parquet(p) for p in parts]
    merged = pd.concat(frames, ignore_index=True).sort_values("timestamp").reset_index(drop=True)
    if merged["timestamp"].duplicated().any():
        raise RuntimeError(f"{sym} {kind}: duplicate timestamps across parts")
    _validate_frame(kind, merged, sym)
    final_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = final_path.with_suffix(".parquet.tmp")
    merged.to_parquet(tmp, index=False)
    tmp.replace(final_path)
    if kind == "1m":
        audit = audit_1m_bars(sym, final_path, start_ms=start_ms, end_ms=end_ms, pages=None)
        covered = (
            audit["first_open_ms"] is not None and audit["last_close_ms"] is not None
            and int(audit["first_open_ms"]) <= start_ms and int(audit["last_close_ms"]) >= end_ms
        )
        audit["requested_coverage_ok"] = bool(covered)
        audit["ok"] = bool(audit["ok"] and covered)
        final_path.with_suffix(".audit.json").write_text(json.dumps(audit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    else:
        audit = audit_mark_1m_bars(sym, final_path, start_ms=start_ms, end_ms=end_ms)
    if not audit["ok"]:
        try:
            final_path.replace(final_path.with_suffix(".parquet.invalid"))
        except OSError:
            pass
        raise RuntimeError(f"final {kind} audit failed for {sym}: {audit}")
    if log:
        log(f"[backfill] {kind} {sym} complete rows={audit['rows']} ok={audit['ok']}")
    return audit


def _audit_for_file(path: Path) -> dict[str, Any]:
    ap = path.with_suffix(".audit.json")
    if ap.exists():
        try:
            return json.loads(ap.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            pass
    return {}


def build_data_manifest(staging_root: str | Path = DEFAULT_STAGING_ROOT, *,
                        start_ms: int | None = None, end_ms: int | None = None) -> dict[str, Any]:
    root = Path(staging_root)
    entries: list[dict[str, Any]] = []
    patterns = [
        ("1m", root / "bybit_1m" / "*" / "1m" / "*_1m.parquet"),
        ("mark", root / "bybit_mark" / "*" / "1m" / "*_mark_1m.parquet"),
        ("funding", root / "bybit_funding" / "*" / "*_funding_rate.parquet"),
    ]
    for kind, pattern in patterns:
        for p in sorted(root.glob(str(Path(pattern).relative_to(root)))):
            if not p.is_file():
                continue
            audit = _audit_for_file(p)
            entries.append({
                "kind": kind,
                "path": str(p),
                "sha256": _sha256_file(p),
                "bytes": int(p.stat().st_size),
                "rows": audit.get("rows"),
                "first_ms": audit.get("first_open_ms", audit.get("first_ms")),
                "last_ms": audit.get("last_close_ms", audit.get("last_ms")),
                "interval": audit.get("interval", audit.get("interval_hours")),
                "gaps": audit.get("gap_count"),
                "duplicates": audit.get("duplicates"),
                "ok": audit.get("ok"),
                "audit_path": str(p.with_suffix(".audit.json")),
                "symbol": audit.get("symbol"),
            })
    cutoff = research_cutoff_ms()
    manifest = {
        "schema": "smc.e2e.bybit_data_manifest.v1",
        "venue": "BYBIT",
        "product": "LINEAR",
        "symbols": list(DEFAULT_SYMBOLS),
        "generated_utc": _utc_now(),
        "requested_start_ms": start_ms,
        "requested_end_ms": end_ms,
        "holdout_cutoff_ms": cutoff,
        "holdout_end_max_ok": bool(end_ms is None or end_ms <= cutoff),
        "source_endpoints": [
            "GET /v5/market/kline interval=1",
            "GET /v5/market/mark-price-kline interval=1",
            "GET /v5/market/funding/history",
        ],
        "files": entries,
        "counts": {
            "files": len(entries),
            "by_kind": {k: sum(1 for e in entries if e["kind"] == k) for k in ("1m", "mark", "funding")},
            "all_ok": bool(entries) and all(e.get("ok") for e in entries),
        },
    }
    out = root / "data-manifest.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(out)
    return manifest


def _funding_file_complete(path: Path, start_ms: int, end_ms: int) -> bool:
    if not path.exists():
        return False
    audit = _audit_for_file(path)
    if audit.get("ok") is not True or audit.get("gap_count") != 0:
        return False
    try:
        df = pd.read_parquet(path)
    except Exception:  # noqa: BLE001
        return False
    if len(df) == 0:
        return False
    ts = df["ts_event"].to_numpy(dtype=np.int64)
    step = int(audit.get("interval_hours", 8)) * 3_600_000
    return bool(int(ts[0]) <= int(start_ms) + step and int(ts[-1]) + step >= int(end_ms))


def backfill_data(
    start_ms: int,
    end_ms: int,
    *,
    symbols: tuple[str, ...] = DEFAULT_SYMBOLS,
    staging_root: str | Path = DEFAULT_STAGING_ROOT,
    workers: int = 6,
    part_workers: int = 8,
    kinds: tuple[str, ...] = ("1m", "mark", "funding"),
    transport: JsonTransport | None = None,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Run full funding + parallel 1m/mark backfill + global manifest."""
    start_ms, end_ms = int(start_ms), int(end_ms)
    cutoff = research_cutoff_ms()
    if end_ms > cutoff or start_ms >= cutoff:
        raise GovernanceViolation(f"refusing research backfill [{start_ms}, {end_ms}) at/after holdout {cutoff}")
    root = Path(staging_root)
    log = log or (lambda msg: print(msg, flush=True))
    results: dict[str, Any] = {}

    def _funding_job(sym: str) -> tuple[str, dict[str, Any]]:
        path = _funding_path(root / "bybit_funding", sym)
        if _funding_file_complete(path, start_ms, end_ms):
            audit = _audit_for_file(path)
            log(f"[backfill] funding {sym} resume/skip rows={audit.get('rows')}")
            return sym, audit
        log(f"[backfill] funding {sym} start")
        audit = fetch_funding_history(sym, start_ms, end_ms, root / "bybit_funding", transport=transport)
        log(f"[backfill] funding {sym} rows={audit['rows']}")
        return sym, audit

    jobs = []
    with ThreadPoolExecutor(max_workers=max(1, int(workers))) as ex:
        if "funding" in kinds:
            for sym in symbols:
                jobs.append(("funding", ex.submit(_funding_job, sym)))
        if "1m" in kinds:
            for sym in symbols:
                jobs.append(("kline", ex.submit(
                    backfill_kline_staging, "1m", sym, start_ms, end_ms, root / "bybit_1m",
                    transport=transport, page_limit=1000, sleep_s=0.0, part_workers=part_workers, log=log,
                )))
        if "mark" in kinds:
            for sym in symbols:
                jobs.append(("kline", ex.submit(
                    backfill_kline_staging, "mark", sym, start_ms, end_ms, root / "bybit_mark",
                    transport=transport, page_limit=1000, sleep_s=0.0, part_workers=part_workers, log=log,
                )))
        for job_kind, fut in jobs:
            try:
                out = fut.result()
            except Exception as exc:  # noqa: BLE001
                log(f"[backfill] worker failed: {exc}")
                raise
            if job_kind == "funding":
                sym, audit = out
                results[f"funding:{sym}"] = audit
            else:
                audit = out
                results[f"kline:{audit.get('symbol')}:{audit.get('kind', audit.get('schema'))}"] = audit
    manifest = build_data_manifest(root, start_ms=start_ms, end_ms=end_ms)
    results["manifest"] = {
        "path": str(root / "data-manifest.json"),
        "counts": manifest["counts"],
        "holdout_cutoff_ms": manifest["holdout_cutoff_ms"],
    }
    return results
