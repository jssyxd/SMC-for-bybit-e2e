"""Full Bybit research backfill for per-trade ticks and L2 order-book archives.

Sources (verified 2026-12-27):
- Per-trade ticks (gzip CSV, daily UTC files):
  ``https://public.bybit.com/trading/{SYM}/{SYM}{YYYY-MM-DD}.csv.gz``
  Available from the research start (2021-12-21) through the holdout boundary.
- L2 order-book snapshots + deltas (deflate JSONL inside a zip, daily UTC files):
  ``https://quote-saver.bycsi.com/orderbook/linear/{SYM}/{DATE}_{SYM}_ob500.data.zip``
  from 2023-01-18 through 2025-08-20, and ``ob200`` from 2025-08-21 onward.
  Format is Bybit's V5 ``orderbook.{depth}.{symbol}`` stream: first event is a
  snapshot (``b``/``a`` full levels), subsequent events are deltas.  ``cts`` is
  preferred as event time when present.

Storage layout under ``SMC_v4/data_staging`` (research staging, gitignored):

```
bybit_ticks/<SYM>/archive/<SYM>_<DATE>_trades.parquet (+ .audit.json)
bybit_l2/<SYM>/archive/<SYM>_<DATE>_l2.parquet (+ .audit.json)
tick_l2-manifest.json
```

L2 parquet is long-format, one row per changed price level per archive event:

``event_id, ts_ms, raw_ts_ms, is_snapshot, update_id, seq, side, action, price, size``

``side`` is 0=bid, 1=ask; ``action`` is ADD/UPDATE/DELETE (snapshot levels are
ADD with ``is_snapshot=1``).  This preserves the complete depth-500/200 delta
stream while keeping it columnar and streamable, and maps directly to Nautilus
``OrderBookDelta``/``OrderBookDepth``.

All writers are fail-closed on the sealed holdout cutoff and never write rows
at/after ``research_cutoff_ms()``.  Backfill is resumable at the day level and
leaves an audited parity manifest.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import heapq
import io
import json
import os
import random
import shutil
import tempfile
import time
import urllib.request
import uuid
import zipfile
from concurrent.futures import ProcessPoolExecutor, ThreadPoolExecutor, as_completed
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np
import pandas as pd
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.csv as pa_csv
import pyarrow.parquet as pq

from ..governance import GovernanceViolation, research_cutoff_ms
from .bybit import normalize_symbol

try:  # optional fast JSON parser (present in the research env)
    import orjson as _orjson  # type: ignore[import-not-found]
    _JSON_LOADS = _orjson.loads
except Exception:  # noqa: BLE001
    _JSON_LOADS = json.loads

__all__ = [
    "BYBIT_TRADE_ARCHIVE",
    "BYBIT_ORDERBOOK_ARCHIVE",
    "DEFAULT_STAGING_ROOT",
    "DEFAULT_TICK_ROOT",
    "DEFAULT_L2_ROOT",
    "DEFAULT_TICK_L2_MANIFEST",
    "L2_AVAILABLE_START_DATE",
    "trade_archive_url",
    "orderbook_archive_url",
    "utc_day_range",
    "parse_trade_archive_bytes",
    "parse_orderbook_archive_bytes",
    "backfill_trade_day",
    "backfill_l2_day",
    "backfill_l2_raw_day",
    "backfill_trade_ticks",
    "backfill_orderbook_l2",
    "backfill_tick_l2",
    "build_tick_l2_manifest",
    "audit_trade_day",
    "audit_l2_day",
]

BYBIT_TRADE_ARCHIVE = os.environ.get("SMC_BYBIT_TRADE_ARCHIVE", "https://public.bybit.com/trading").rstrip("/")
BYBIT_TRADE_HOST_HEADER = os.environ.get("SMC_BYBIT_TRADE_HOST_HEADER", "")
BYBIT_ORDERBOOK_ARCHIVE = "https://quote-saver.bycsi.com/orderbook/linear"
DEFAULT_STAGING_ROOT = Path("/home/da/iflow/rdagent-crypto-SMC/SMC_v4/data_staging")
DEFAULT_TICK_ROOT = DEFAULT_STAGING_ROOT / "bybit_ticks"
DEFAULT_L2_ROOT = DEFAULT_STAGING_ROOT / "bybit_l2"
DEFAULT_TICK_L2_MANIFEST = DEFAULT_STAGING_ROOT / "tick_l2-manifest.json"
L2_AVAILABLE_START_DATE = "2023-01-18"
L2_DEPTH_CANDIDATES = (500, 200)
DAY_MS = 86_400_000

_TICK_COLUMNS = [
    "exec_id", "symbol", "price", "size", "side", "ts_ms",
    "tick_direction", "gross_value", "home_notional", "foreign_notional",
]

_L2_SCHEMA = pa.schema([
    ("event_id", pa.int64()),
    ("ts_ms", pa.int64()),
    ("raw_ts_ms", pa.int64()),
    ("is_snapshot", pa.int8()),
    ("update_id", pa.int64()),
    ("seq", pa.int64()),
    ("side", pa.int8()),
    ("action", pa.string()),
    ("price", pa.float64()),
    ("size", pa.float64()),
])
_L2_DEPTH_SCHEMA = pa.schema([
    ("ts_ms", pa.int64()),
    ("event_id", pa.int64()),
    ("bid_prices", pa.list_(pa.float64())),
    ("bid_sizes", pa.list_(pa.float64())),
    ("ask_prices", pa.list_(pa.float64())),
    ("ask_sizes", pa.list_(pa.float64())),
])
DEFAULT_DEPTH_LEVELS = 20
DEFAULT_DEPTH_INTERVAL_MS = 1000


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _local_tmp_dir() -> Path:
    """Local (non-CIFS) scratch directory for downloads and in-flight parquet."""
    p = Path(tempfile.gettempdir()) / "smc_e2e_tick_l2_tmp"
    p.mkdir(parents=True, exist_ok=True)
    return p


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _date_ms(date: str) -> int:
    return int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)


def _ms_iso(ts_ms: int | None) -> str | None:
    if ts_ms is None:
        return None
    return str(pd.to_datetime(int(ts_ms), unit="ms", utc=True))


def trade_archive_url(symbol: str, date: str) -> str:
    sym = normalize_symbol(symbol)
    return f"{BYBIT_TRADE_ARCHIVE}/{sym}/{sym}{date}.csv.gz"


def orderbook_archive_url(symbol: str, date: str, depth: int = 500) -> str:
    sym = normalize_symbol(symbol)
    return f"{BYBIT_ORDERBOOK_ARCHIVE}/{sym}/{date}_{sym}_ob{int(depth)}.data.zip"


def utc_day_range(start_ms: int, end_ms: int) -> list[tuple[str, int, int]]:
    """UTC calendar days intersecting ``[start_ms, end_ms)``.

    Returns ``(YYYY-MM-DD, day_start_ms, day_end_ms)`` with day bounds clipped
    to the requested research interval (archive files are full days; partial
    boundary days are filtered to the requested interval at parse time).
    """
    if int(end_ms) <= int(start_ms):
        raise ValueError("end_ms must be > start_ms")
    cur = datetime.fromtimestamp(int(start_ms) / 1000.0, tz=timezone.utc).date()
    end_date = datetime.fromtimestamp((int(end_ms) - 1) / 1000.0, tz=timezone.utc).date()
    out: list[tuple[str, int, int]] = []
    while cur <= end_date:
        ds = int(datetime(cur.year, cur.month, cur.day, tzinfo=timezone.utc).timestamp() * 1000)
        de = ds + DAY_MS
        out.append((cur.isoformat(), max(int(start_ms), ds), min(int(end_ms), de)))
        cur += timedelta(days=1)
    return out


def tick_day_path(out_root: str | Path, symbol: str, date: str) -> Path:
    sym = normalize_symbol(symbol)
    return Path(out_root) / sym / "archive" / f"{sym}_{date}_trades.parquet"


def l2_day_path(out_root: str | Path, symbol: str, date: str) -> Path:
    sym = normalize_symbol(symbol)
    return Path(out_root) / sym / "archive" / f"{sym}_{date}_l2.parquet"


def l2_depth_path(out_root: str | Path, symbol: str, date: str,
                  depth_levels: int = DEFAULT_DEPTH_LEVELS,
                  interval_ms: int = DEFAULT_DEPTH_INTERVAL_MS) -> Path:
    sym = normalize_symbol(symbol)
    return Path(out_root) / sym / "archive" / f"{sym}_{date}_l2_depth{depth_levels}_{interval_ms}ms.parquet"


def l2_raw_zip_path(out_root: str | Path, symbol: str, date: str, depth: int) -> Path:
    sym = normalize_symbol(symbol)
    return Path(out_root) / sym / "archive" / f"{sym}_{date}_ob{int(depth)}.data.zip"


def l2_raw_audit_path(out_root: str | Path, symbol: str, date: str) -> Path:
    sym = normalize_symbol(symbol)
    return Path(out_root) / sym / "archive" / f"{sym}_{date}_l2_raw.audit.json"


# ---------------------------------------------------------------------------
# HTTP helpers
# ---------------------------------------------------------------------------

def _download_to_file(url: str, dest: Path, *, timeout: float = 120.0, retries: int = 5) -> bool:
    """Stream ``url`` to ``dest``; return False on 404, raise on other failure."""
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_name(dest.name + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    last: Exception | None = None
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; smc-e2e-tick-l2/0.1)",
        "Referer": "https://www.bybit.com/",
        "Accept": "*/*",
    }
    if BYBIT_TRADE_HOST_HEADER:
        headers["Host"] = BYBIT_TRADE_HOST_HEADER
    for attempt in range(int(retries)):
        try:
            req = urllib.request.Request(url, headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                if int(getattr(resp, "status", resp.getcode())) != 200:
                    raise RuntimeError(f"HTTP {getattr(resp, 'status', resp.getcode())}")
                expected = resp.headers.get("Content-Length")
                expected_n = int(expected) if expected and str(expected).isdigit() else None
                written = 0
                with open(tmp, "wb") as fh:
                    while True:
                        chunk = resp.read(1 << 20)
                        if not chunk:
                            break
                        fh.write(chunk)
                        written += len(chunk)
            if expected_n is not None and written != expected_n:
                raise IOError(f"truncated download {written}/{expected_n} bytes: {url}")
            tmp.replace(dest)
            return True
        except urllib.error.HTTPError as exc:
            last = exc
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            if exc.code == 404:
                return False
            if exc.code in (403, 408, 429, 500, 502, 503, 504):
                time.sleep(min(20.0, (1.5 ** attempt) + random.random()))
                continue
            raise RuntimeError(f"download failed HTTP {exc.code}: {url}") from exc
        except Exception as exc:  # noqa: BLE001
            last = exc
            try:
                tmp.unlink(missing_ok=True)
            except OSError:
                pass
            if attempt + 1 < int(retries):
                time.sleep(min(20.0, (1.5 ** attempt) + random.random()))
    raise RuntimeError(f"download failed after {retries} attempts: {url}: {last}")


def _url_exists(url: str, *, timeout: float = 20.0, retries: int = 4) -> bool:
    headers = {
        "User-Agent": "Mozilla/5.0 (compatible; smc-e2e-tick-l2/0.1)",
        "Referer": "https://www.bybit.com/",
    }
    if BYBIT_TRADE_HOST_HEADER:
        headers["Host"] = BYBIT_TRADE_HOST_HEADER
    for attempt in range(int(retries)):
        try:
            req = urllib.request.Request(url, method="HEAD", headers=headers)
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310
                return int(getattr(resp, "status", resp.getcode())) == 200
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                return False
            if exc.code in (403, 408, 429, 500, 502, 503, 504):
                time.sleep(min(15.0, (1.5 ** attempt) + random.random()))
                continue
            raise RuntimeError(f"HEAD failed HTTP {exc.code}: {url}") from exc
        except Exception as exc:  # noqa: BLE001
            if attempt + 1 < int(retries):
                time.sleep(min(15.0, (1.5 ** attempt) + random.random()))
                continue
            raise RuntimeError(f"HEAD failed: {url}: {exc}") from exc
    return False


# ---------------------------------------------------------------------------
# Trade tick parsing / backfill
# ---------------------------------------------------------------------------

def parse_trade_archive_bytes(
    raw: bytes,
    symbol: str,
    date: str,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> tuple[pd.DataFrame, dict[str, Any]]:
    """Parse one Bybit research archive trade day into canonical columns.

    ``date`` is UTC ``YYYY-MM-DD``.  Rows outside ``[day_start, day_end)`` or
    outside an explicit ``[start_ms, end_ms)`` filter are counted and dropped.
    A timestamp at/after the sealed holdout raises ``GovernanceViolation``.
    """
    sym = normalize_symbol(symbol)
    day_start = _date_ms(date)
    day_end = day_start + DAY_MS
    cutoff = research_cutoff_ms()
    if day_start >= cutoff or day_end > cutoff:
        raise GovernanceViolation(
            f"refusing trade tick day {date} at/after sealed holdout start {cutoff}"
        )
    lo = day_start if start_ms is None else max(day_start, int(start_ms))
    hi = day_end if end_ms is None else min(day_end, int(end_ms))
    if hi <= lo:
        raise ValueError(f"empty requested slice {date}: [{lo}, {hi})")

    with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
        text = io.TextIOWrapper(gz, encoding="utf-8", newline="")
        reader = csv.DictReader(text)
        fields = reader.fieldnames or []
        required = {"timestamp", "symbol", "side", "size", "price", "trdMatchID"}
        missing = required - set(fields)
        if missing:
            raise ValueError(f"trade archive missing columns: {sorted(missing)}; got {fields}")
        recs: list[tuple] = []
        out_of_range = 0
        holdout_rows = 0
        nonfinite = 0
        nonpositive = 0
        negative_size = 0
        for r in reader:
            ts_raw = float(r["timestamp"])
            ts_ms = int(round(ts_raw * 1000.0)) if ts_raw < 1e12 else int(ts_raw)
            if ts_ms >= cutoff:
                holdout_rows += 1
                continue
            if ts_ms < lo or ts_ms >= hi:
                out_of_range += 1
                continue
            try:
                price = float(r["price"])
                size = float(r["size"])
            except Exception:  # noqa: BLE001
                nonfinite += 1
                continue
            if not (np.isfinite(price) and np.isfinite(size)):
                nonfinite += 1
                continue
            if price <= 0:
                nonpositive += 1
                continue
            if size < 0:
                negative_size += 1
                continue
            try:
                gross = float(r.get("grossValue") or 0.0)
                home = float(r.get("homeNotional") or 0.0)
                foreign = float(r.get("foreignNotional") or 0.0)
            except Exception:  # noqa: BLE001
                gross = home = foreign = float("nan")
            recs.append((
                str(r.get("trdMatchID") or ""), sym, price, size, str(r.get("side") or ""),
                ts_ms, r.get("tickDirection"), gross, home, foreign,
            ))
    if holdout_rows:
        raise GovernanceViolation(
            f"trade archive {date} contains {holdout_rows} row(s) at/after sealed holdout {cutoff}"
        )
    df = pd.DataFrame(recs, columns=_TICK_COLUMNS)
    if len(df):
        df = df.sort_values(["ts_ms", "exec_id"], kind="mergesort").reset_index(drop=True)
    meta = {
        "date": date,
        "day_start_ms": day_start,
        "day_end_ms": day_end,
        "requested_start_ms": lo,
        "requested_end_ms": hi,
        "out_of_range_rows": int(out_of_range),
        "holdout_rows": int(holdout_rows),
        "nonfinite_rows": int(nonfinite),
        "nonpositive_price_rows": int(nonpositive),
        "negative_size_rows": int(negative_size),
    }
    return df, meta


def _parse_trade_archive_file_fast(
    raw_path: Path,
    symbol: str,
    date: str,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> tuple[pa.Table, dict[str, Any]]:
    """Fast gzip-CSV -> canonical Arrow table parser (pyarrow multithreaded CSV).

    Semantics mirror ``parse_trade_archive_bytes``: holdout/range filtering,
    non-finite/price/size counters, sort by ``(ts_ms, exec_id)`` and the exact
    canonical column order.
    """
    sym = normalize_symbol(symbol)
    day_start = _date_ms(date)
    day_end = day_start + DAY_MS
    cutoff = research_cutoff_ms()
    if day_start >= cutoff or day_end > cutoff:
        raise GovernanceViolation(
            f"refusing trade tick day {date} at/after sealed holdout start {cutoff}"
        )
    lo = day_start if start_ms is None else max(day_start, int(start_ms))
    hi = day_end if end_ms is None else min(day_end, int(end_ms))
    if hi <= lo:
        raise ValueError(f"empty requested slice {date}: [{lo}, {hi})")
    # One worker process owns one day; keep CSV parsing single-threaded so
    # queued workers do not oversubscribe the 6-core host.
    read_opts = pa_csv.ReadOptions(use_threads=False)
    conv = pa_csv.ConvertOptions(
        column_types={
            "symbol": pa.string(),
            "side": pa.string(),
            "trdMatchID": pa.string(),
            "tickDirection": pa.string(),
        },
    )
    tbl = pa_csv.read_csv(str(raw_path), read_options=read_opts, convert_options=conv)
    required = {"timestamp", "symbol", "side", "size", "price", "trdMatchID"}
    missing = required - set(tbl.column_names)
    if missing:
        raise ValueError(f"trade archive missing columns: {sorted(missing)}; got {tbl.column_names}")
    ts_raw = pc.cast(tbl["timestamp"], pa.float64()).to_numpy(zero_copy_only=False).astype(np.float64)
    if len(ts_raw) and float(np.nanmax(ts_raw)) < 1e12:
        ts_ms = np.rint(ts_raw * 1000.0).astype(np.int64)
    else:
        ts_ms = ts_raw.astype(np.int64)
    holdout_mask = ts_ms >= cutoff
    holdout_rows = int(holdout_mask.sum())
    if holdout_rows:
        raise GovernanceViolation(
            f"trade archive {date} contains {holdout_rows} row(s) at/after sealed holdout {cutoff}"
        )
    in_range = (ts_ms >= lo) & (ts_ms < hi)
    out_of_range = int((~in_range).sum())
    price = pc.cast(tbl["price"], pa.float64()).to_numpy(zero_copy_only=False).astype(np.float64)
    size = pc.cast(tbl["size"], pa.float64()).to_numpy(zero_copy_only=False).astype(np.float64)
    finite = in_range & np.isfinite(price) & np.isfinite(size)
    nonfinite = int((in_range & ~finite).sum())
    nonpositive_mask = finite & (price <= 0)
    nonpositive = int(nonpositive_mask.sum())
    remain = finite & ~nonpositive_mask
    neg_mask = remain & (size < 0)
    negative_size = int(neg_mask.sum())
    keep = remain & ~neg_mask
    sel = np.flatnonzero(keep)
    if len(sel):
        sel_ts = ts_ms[sel]
        # Bybit daily archives are chronological; preserve their natural order
        # when already nondecreasing (avoids a multi-second lexsort per day).
        if len(sel_ts) > 1 and bool(np.all(sel_ts[1:] >= sel_ts[:-1])):
            take = sel
        else:
            exec_ids = pc.fill_null(tbl["trdMatchID"], "").to_numpy(zero_copy_only=False)
            order = np.lexsort((exec_ids[sel], sel_ts))
            take = sel[order]
    else:
        take = sel
    n = int(len(take))
    identity = bool(
        len(take) == tbl.num_rows
        and (len(take) == 0 or (int(take[0]) == 0 and int(take[-1]) == tbl.num_rows - 1))
    )

    def _pick(name: str) -> Any:
        return tbl[name] if identity else tbl[name].take(take)

    def _str_col(name: str, fallback: str = "") -> Any:
        if name not in tbl.column_names:
            return pa.repeat(pa.scalar(fallback, type=pa.string()), n)
        col = pc.cast(_pick(name), pa.string())
        return col if col.null_count == 0 else pc.fill_null(col, fallback)

    def _float_col(name: str, fallback: float = 0.0) -> Any:
        if name not in tbl.column_names:
            return pa.repeat(pa.scalar(fallback, type=pa.float64()), n)
        col = pc.cast(_pick(name), pa.float64())
        return col if col.null_count == 0 else pc.fill_null(col, fallback)
    schema = pa.schema([
        ("exec_id", pa.string()), ("symbol", pa.string()), ("price", pa.float64()),
        ("size", pa.float64()), ("side", pa.string()), ("ts_ms", pa.int64()),
        ("tick_direction", pa.string()), ("gross_value", pa.float64()),
        ("home_notional", pa.float64()), ("foreign_notional", pa.float64()),
    ])
    if n:
        out = pa.table({
            "exec_id": _str_col("trdMatchID"),
            "symbol": pa.repeat(pa.scalar(sym, type=pa.string()), n),
            "price": _float_col("price"),
            "size": _float_col("size"),
            "side": _str_col("side"),
            "ts_ms": pa.array(ts_ms if identity else ts_ms[take], type=pa.int64()),
            "tick_direction": _str_col("tickDirection"),
            "gross_value": _float_col("grossValue"),
            "home_notional": _float_col("homeNotional"),
            "foreign_notional": _float_col("foreignNotional"),
        }, schema=schema)
    else:
        out = pa.table({name: pa.array([], type=typ) for name, typ in zip(schema.names, schema.types)}, schema=schema)
    # Bybit archives occasionally repeat an identical trade row (same
    # trdMatchID and payload).  Drop only exact duplicates; conflicting rows
    # with the same exec_id remain a hard error.
    duplicate_dropped = 0
    raw_duplicate_exec_ids = 0
    unique_exec = int(out.num_rows)
    if out.num_rows:
        exec_chunk = out["exec_id"].combine_chunks()
        unique_exec = int(pc.count_distinct(exec_chunk).as_py() or 0)
        raw_duplicate_exec_ids = int(out.num_rows - unique_exec)
        if raw_duplicate_exec_ids > 0:
            ids = exec_chunk.to_numpy(zero_copy_only=False)
            dup_mask = pd.Series(ids).duplicated(keep=False).to_numpy()
            dup_idx = np.flatnonzero(dup_mask)
            arrays = {name: out[name].combine_chunks() for name in out.column_names}

            def _row_tuple(i: int) -> tuple[Any, ...]:
                return tuple(arrays[name][i].as_py() for name in out.column_names)

            keep_mask = np.ones(out.num_rows, dtype=bool)
            first_for: dict[str, int] = {}
            for raw_i in dup_idx:
                i = int(raw_i)
                eid = str(ids[i])
                if eid not in first_for:
                    first_for[eid] = i
                    continue
                j = first_for[eid]
                if _row_tuple(i) != _row_tuple(j):
                    raise RuntimeError(
                        f"conflicting duplicate exec_id {eid} in {sym} {date}; refusing to drop"
                    )
                keep_mask[i] = False
                duplicate_dropped += 1
            if duplicate_dropped:
                out = out.filter(pa.array(keep_mask))
    meta = {
        "date": date,
        "day_start_ms": day_start,
        "day_end_ms": day_end,
        "requested_start_ms": lo,
        "requested_end_ms": hi,
        "out_of_range_rows": int(out_of_range),
        "holdout_rows": int(holdout_rows),
        "nonfinite_rows": int(nonfinite),
        "nonpositive_price_rows": int(nonpositive),
        "negative_size_rows": int(negative_size),
        "raw_duplicate_exec_ids": int(raw_duplicate_exec_ids),
        "duplicate_exec_ids_dropped": int(duplicate_dropped),
        "unique_exec_ids": int(unique_exec),
    }
    return out, meta


def audit_trade_day(symbol: str, date: str, path: str | Path) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    p = Path(path)
    df = pd.read_parquet(p)
    cutoff = research_cutoff_ms()
    day_start = _date_ms(date)
    day_end = day_start + DAY_MS
    ts = df["ts_ms"].to_numpy(dtype=np.int64) if len(df) else np.array([], dtype=np.int64)
    price = df["price"].to_numpy(dtype=float) if len(df) else np.array([], dtype=float)
    size = df["size"].to_numpy(dtype=float) if len(df) else np.array([], dtype=float)
    first = int(ts[0]) if len(ts) else None
    last = int(ts[-1]) if len(ts) else None
    rep: dict[str, Any] = {
        "schema": "smc.e2e.bybit_tick_trades_audit.v1",
        "kind": "ticks",
        "symbol": sym,
        "date": date,
        "path": str(p),
        "rows": int(len(df)),
        "requested_start_ms": day_start,
        "requested_end_ms": day_end,
        "first_ms": first,
        "last_ms": last,
        "first_utc": _ms_iso(first),
        "last_utc": _ms_iso(last),
        "first_in_day": bool(first is not None and day_start <= first < day_end),
        "last_in_day": bool(last is not None and day_start <= last < day_end),
        "duplicate_exec_ids": int(df["exec_id"].duplicated().sum()) if len(df) else 0,
        "empty_exec_ids": int((df["exec_id"].astype(str).str.len() == 0).sum()) if len(df) else 0,
        "nonmonotonic_count": int(np.sum(np.diff(ts) < 0)) if len(ts) > 1 else 0,
        "nonpositive_price": int(np.sum(price <= 0)),
        "negative_size": int(np.sum(size < 0)),
        "nonfinite": int(np.sum(~np.isfinite(np.column_stack([price, size, ts])))) if len(df) else 0,
        "holdout_cutoff_ms": cutoff,
        "source": "Bybit public archive trading gzip CSV",
        "source_url": trade_archive_url(sym, date),
        "sha256": _sha256_file(p),
        "size_bytes": int(p.stat().st_size),
        "fetched_utc": _utc_now(),
    }
    rep["ok"] = bool(
        rep["rows"] > 0
        and rep["duplicate_exec_ids"] == 0
        and rep["empty_exec_ids"] == 0
        and rep["nonmonotonic_count"] == 0
        and rep["nonpositive_price"] == 0
        and rep["negative_size"] == 0
        and rep["nonfinite"] == 0
        and rep["first_in_day"] and rep["last_in_day"]
        and last is not None and last < cutoff and last < day_end
    )
    p.with_suffix(".audit.json").write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return rep


def _audit_ok(parquet_path: Path) -> bool:
    ap = parquet_path.with_suffix(".audit.json")
    if not parquet_path.exists() or not ap.exists():
        return False
    try:
        a = json.loads(ap.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    return bool(a.get("ok"))


def _trade_audit_from_table(
    tbl: pa.Table,
    symbol: str,
    date: str,
    path: Path,
    meta: dict[str, Any],
) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    cutoff = research_cutoff_ms()
    day_start = _date_ms(date)
    day_end = day_start + DAY_MS
    n = int(tbl.num_rows)
    ts = tbl["ts_ms"].to_numpy(zero_copy_only=False).astype(np.int64, copy=False) if n else np.array([], dtype=np.int64)
    price = tbl["price"].to_numpy(zero_copy_only=False).astype(np.float64, copy=False) if n else np.array([], dtype=np.float64)
    size = tbl["size"].to_numpy(zero_copy_only=False).astype(np.float64, copy=False) if n else np.array([], dtype=np.float64)
    exec_col = tbl["exec_id"]
    if isinstance(exec_col, pa.ChunkedArray):
        exec_col = exec_col.combine_chunks()
    empty_exec = int(pc.sum(pc.equal(exec_col, "")).as_py() or 0) if n else 0
    if meta.get("unique_exec_ids") is not None:
        unique_exec = int(meta["unique_exec_ids"])
    else:
        unique_exec = int(pc.count_distinct(exec_col).as_py() or 0) if n else 0
    first = int(ts[0]) if n else None
    last = int(ts[-1]) if n else None
    rep: dict[str, Any] = {
        "schema": "smc.e2e.bybit_tick_trades_audit.v1",
        "kind": "ticks",
        "symbol": sym,
        "date": date,
        "path": str(path),
        "rows": n,
        "requested_start_ms": int(meta["requested_start_ms"]),
        "requested_end_ms": int(meta["requested_end_ms"]),
        "first_ms": first,
        "last_ms": last,
        "first_utc": _ms_iso(first),
        "last_utc": _ms_iso(last),
        "first_in_day": bool(first is not None and day_start <= first < day_end),
        "last_in_day": bool(last is not None and day_start <= last < day_end),
        "duplicate_exec_ids": int(n - unique_exec),
        "empty_exec_ids": empty_exec,
        "raw_duplicate_exec_ids": int(meta.get("raw_duplicate_exec_ids", 0)),
        "duplicate_exec_ids_dropped": int(meta.get("duplicate_exec_ids_dropped", 0)),
        "nonmonotonic_count": int(np.sum(np.diff(ts) < 0)) if n > 1 else 0,
        "nonpositive_price": int(np.sum(price <= 0)),
        "negative_size": int(np.sum(size < 0)),
        "nonfinite": int(np.sum(~np.isfinite(np.column_stack([price, size, ts])))) if n else 0,
        "out_of_range_rows": int(meta["out_of_range_rows"]),
        "nonfinite_rows": int(meta["nonfinite_rows"]),
        "nonpositive_price_rows": int(meta["nonpositive_price_rows"]),
        "negative_size_rows": int(meta["negative_size_rows"]),
        "holdout_cutoff_ms": cutoff,
        "source": "Bybit public archive trading gzip CSV",
        "source_url": trade_archive_url(sym, date),
        "sha256": _sha256_file(path),
        "size_bytes": int(path.stat().st_size),
        "fetched_utc": _utc_now(),
    }
    rep["ok"] = bool(
        rep["rows"] > 0
        and rep["duplicate_exec_ids"] == 0
        and rep["empty_exec_ids"] == 0
        and rep["nonmonotonic_count"] == 0
        and rep["nonpositive_price"] == 0
        and rep["negative_size"] == 0
        and rep["nonfinite"] == 0
        and rep["first_in_day"] and rep["last_in_day"]
        and last is not None and last < cutoff and last < day_end
    )
    return rep


def backfill_trade_day(
    symbol: str,
    date: str,
    out_root: str | Path = DEFAULT_TICK_ROOT,
    *,
    raw_bytes: bytes | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    force: bool = False,
    timeout: float = 120.0,
) -> dict[str, Any]:
    """Backfill one UTC trade archive day into research staging with audit."""
    sym = normalize_symbol(symbol)
    day_start = _date_ms(date)
    day_end = day_start + DAY_MS
    cutoff = research_cutoff_ms()
    if day_start >= cutoff or day_end > cutoff:
        raise GovernanceViolation(
            f"refusing trade tick day {date} at/after sealed holdout start {cutoff}"
        )
    final = tick_day_path(out_root, sym, date)
    if not force and _audit_ok(final):
        return json.loads(final.with_suffix(".audit.json").read_text(encoding="utf-8"))
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = _local_tmp_dir()
    raw_path: Path | None = None
    fast_tbl: pa.Table | None = None
    df: pd.DataFrame | None = None
    try:
        if raw_bytes is None:
            url = trade_archive_url(sym, date)
            last_err: Exception | None = None
            for attempt in range(3):
                raw_path = tmp_dir / f"{sym}_{date}_trades.{os.getpid()}.{uuid.uuid4().hex[:8]}.csv.gz"
                found = _download_to_file(url, raw_path, timeout=timeout)
                if not found:
                    raise FileNotFoundError(f"trade archive missing for {sym} {date}: {url}")
                try:
                    try:
                        fast_tbl, meta = _parse_trade_archive_file_fast(
                            raw_path, sym, date, start_ms=start_ms, end_ms=end_ms,
                        )
                    except GovernanceViolation:
                        raise
                    except Exception:  # noqa: BLE001 - fallback to pure-Python parser
                        raw = raw_path.read_bytes()
                        df, meta = parse_trade_archive_bytes(raw, sym, date, start_ms=start_ms, end_ms=end_ms)
                        fast_tbl = None
                    break
                except (EOFError, gzip.BadGzipFile, OSError) as exc:
                    last_err = exc
                    try:
                        raw_path.unlink(missing_ok=True)
                    except OSError:
                        pass
                    if attempt + 1 >= 3:
                        raise RuntimeError(f"corrupt trade archive {sym} {date} after 3 attempts: {exc}") from exc
                    time.sleep(1.0 + attempt)
        else:
            raw = raw_bytes
            df, meta = parse_trade_archive_bytes(raw, sym, date, start_ms=start_ms, end_ms=end_ms)
            fast_tbl = None
        if fast_tbl is not None:
            if fast_tbl.num_rows == 0:
                raise RuntimeError(f"no trades parsed for {sym} {date}")
            tmp_out = final.with_name(final.name + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            pq.write_table(fast_tbl, tmp_out, compression="zstd")
            tmp_out.replace(final)
        else:
            if df is None or len(df) == 0:
                raise RuntimeError(f"no trades parsed for {sym} {date}")
            tmp_out = final.with_name(final.name + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
            df.to_parquet(tmp_out, index=False, compression="zstd")
            tmp_out.replace(final)
    finally:
        if raw_path is not None:
            try:
                raw_path.unlink(missing_ok=True)
            except OSError:
                pass
    if fast_tbl is not None:
        audit = _trade_audit_from_table(fast_tbl, sym, date, final, meta)
        fast_tbl = None
    else:
        audit = audit_trade_day(sym, date, final)
        audit.update({
            "out_of_range_rows": int(meta["out_of_range_rows"]),
            "nonfinite_rows": int(meta["nonfinite_rows"]),
            "nonpositive_price_rows": int(meta["nonpositive_price_rows"]),
            "negative_size_rows": int(meta["negative_size_rows"]),
            "requested_start_ms": meta["requested_start_ms"],
            "requested_end_ms": meta["requested_end_ms"],
        })
    final.with_suffix(".audit.json").write_text(json.dumps(audit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not audit["ok"]:
        raise RuntimeError(f"trade tick audit failed for {sym} {date}: {audit}")
    return audit


def _trade_day_task(item: tuple[str, str, str, int, int, bool]) -> dict[str, Any]:
    symbol, date, out_root, ds, de, force = item
    return backfill_trade_day(symbol, date, out_root, start_ms=ds, end_ms=de, force=force)


def backfill_trade_ticks(
    symbols: Iterable[str],
    start_ms: int,
    end_ms: int,
    out_root: str | Path = DEFAULT_TICK_ROOT,
    *,
    workers: int = 4,
    force: bool = False,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Download/parse per-trade archive days for all symbols in ``[start,end)``."""
    cutoff = research_cutoff_ms()
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms > cutoff or start_ms >= cutoff:
        raise GovernanceViolation(f"refusing trade tick backfill [{start_ms}, {end_ms}) at/after holdout {cutoff}")
    syms = [normalize_symbol(s) for s in symbols]
    days = utc_day_range(start_ms, end_ms)
    tasks: list[tuple[str, str, int, int]] = [
        (s, date, ds, de) for s in syms for date, ds, de in days
    ]
    out_path = Path(out_root)
    completed: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    pending = []
    for s, date, ds, de in tasks:
        final = tick_day_path(out_path, s, date)
        if not force and _audit_ok(final):
            completed.append(json.loads(final.with_suffix(".audit.json").read_text(encoding="utf-8")))
        else:
            pending.append((s, date, ds, de))

    task_args = [(s, date, str(out_path), ds, de, bool(force)) for s, date, ds, de in pending]
    if pending:
        n = len(pending)
        if int(workers) <= 1 or n == 1:
            for k, item in enumerate(task_args, 1):
                try:
                    rep = _trade_day_task(item)
                    completed.append(rep)
                    if log and (k % 8 == 0 or k == n):
                        log(f"[ticks] {k}/{n} {item[0]} {item[1]} rows={rep['rows']}")
                except Exception as exc:  # noqa: BLE001
                    errors.append({"symbol": item[0], "date": item[1], "error": str(exc)})
                    if log:
                        log(f"[ticks] ERROR {item[0]} {item[1]}: {exc}")
        else:
            with ProcessPoolExecutor(max_workers=max(1, int(workers))) as ex:
                futs = {ex.submit(_trade_day_task, item): item for item in task_args}
                done = 0
                for fut in as_completed(futs):
                    item = futs[fut]
                    done += 1
                    try:
                        rep = fut.result()
                        completed.append(rep)
                        if log and (done % 8 == 0 or done == n):
                            log(f"[ticks] {done}/{n} {item[0]} {item[1]} rows={rep['rows']}")
                    except Exception as exc:  # noqa: BLE001
                        errors.append({"symbol": item[0], "date": item[1], "error": str(exc)})
                        if log:
                            log(f"[ticks] ERROR {item[0]} {item[1]}: {exc}")
    return {
        "kind": "ticks",
        "symbols": syms,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "days": [d for d, _, _ in days],
        "files": len(completed),
        "rows": int(sum(int(x.get("rows", 0)) for x in completed)),
        "errors": errors,
        "ok": bool(not errors and len(completed) == len(tasks)),
        "reports": completed,
    }


# ---------------------------------------------------------------------------
# L2 order-book parsing / backfill
# ---------------------------------------------------------------------------

def parse_orderbook_archive_stream(
    fh: Any,
    symbol: str,
    date: str,
    out_path: Path,
    *,
    depth: int = 500,
    start_ms: int | None = None,
    end_ms: int | None = None,
    source_url: str = "",
    depth_out_path: Path | None = None,
    depth_levels: int = DEFAULT_DEPTH_LEVELS,
    depth_interval_ms: int = DEFAULT_DEPTH_INTERVAL_MS,
) -> dict[str, Any]:
    """Stream-parse JSONL order-book lines from ``fh`` into long parquet.

    ``fh`` yields raw bytes lines (the decompressed ``.data`` JSONL stream).
    """
    sym = normalize_symbol(symbol)
    cutoff = research_cutoff_ms()
    day_start = _date_ms(date)
    day_end = day_start + DAY_MS
    if day_start >= cutoff or day_end > cutoff:
        raise GovernanceViolation(
            f"refusing L2 orderbook day {date} at/after sealed holdout start {cutoff}"
        )
    lo = day_start if start_ms is None else max(day_start, int(start_ms))
    hi = day_end if end_ms is None else min(day_end, int(end_ms))
    out_path.parent.mkdir(parents=True, exist_ok=True)
    local_tmp = _local_tmp_dir()
    tmp = local_tmp / (out_path.name + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
    writer = pq.ParquetWriter(str(tmp), _L2_SCHEMA, compression="zstd")
    depth_writer = None
    depth_tmp = None
    depth_batch = {k: [] for k in _L2_DEPTH_SCHEMA.names}
    depth_rows = 0
    next_depth_sample = lo
    loads = _JSON_LOADS
    if depth_out_path is not None:
        depth_out_path.parent.mkdir(parents=True, exist_ok=True)
        depth_tmp = local_tmp / (depth_out_path.name + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        depth_writer = pq.ParquetWriter(str(depth_tmp), _L2_DEPTH_SCHEMA, compression="zstd")
    bids: dict[float, float] = {}
    asks: dict[float, float] = {}
    event_id = 0
    rows = 0
    events = 0
    snapshots = 0
    deltas = 0
    max_levels = 0
    nonmonotonic = 0
    update_gaps = 0
    prev_ts: int | None = None
    prev_u: int | None = None
    nonpositive = 0
    negative_size = 0
    nonfinite = 0
    holdout_rows = 0
    out_of_range = 0
    batch = {k: [] for k in _L2_SCHEMA.names}
    last_ts: int | None = None
    first_ts: int | None = None

    def flush() -> None:
        nonlocal rows
        if not batch["event_id"]:
            return
        tbl = pa.table({k: pa.array(v, type=_L2_SCHEMA.field(k).type) for k, v in batch.items()}, schema=_L2_SCHEMA)
        writer.write_table(tbl, row_group_size=min(1_000_000, len(tbl)))
        for v in batch.values():
            v.clear()
        rows += len(tbl)

    def flush_depth() -> None:
        nonlocal depth_rows
        if depth_writer is None or not depth_batch["ts_ms"]:
            return
        tbl = pa.table(
            {k: pa.array(v, type=_L2_DEPTH_SCHEMA.field(k).type) for k, v in depth_batch.items()},
            schema=_L2_DEPTH_SCHEMA,
        )
        depth_writer.write_table(tbl, row_group_size=min(250_000, len(tbl)))
        depth_rows += len(tbl)
        for v in depth_batch.values():
            v.clear()

    try:
        for raw_line in fh:
            if not raw_line:
                continue
            if isinstance(raw_line, (bytes, bytearray)):
                idx = raw_line.find(b'"ts":')
                if idx >= 0:
                    j = idx + 5
                    nline = len(raw_line)
                    while j < nline and 48 <= raw_line[j] <= 57:
                        j += 1
                    if j > idx + 5:
                        hint = int(raw_line[idx + 5:j])
                        if hint and hint < lo - 60_000:
                            continue
                        if hint and hint >= hi + 60_000:
                            break
            obj = loads(raw_line)
            typ = str(obj.get("type") or "")
            if typ not in ("snapshot", "delta"):
                continue
            d = obj.get("data") or {}
            raw_ts = int(obj.get("ts") or 0)
            cts = int(obj.get("cts") or raw_ts)
            ts_ms = cts if cts > 0 else raw_ts
            if ts_ms >= cutoff:
                holdout_rows += 1
                continue
            if ts_ms < lo or ts_ms >= hi:
                out_of_range += 1
                continue
            if ts_ms <= 0:
                nonfinite += 1
                continue
            if prev_ts is not None and ts_ms < prev_ts:
                nonmonotonic += 1
            if first_ts is None:
                first_ts = ts_ms
            last_ts = ts_ms
            prev_ts = ts_ms
            event_id += 1
            events += 1
            is_snapshot = typ == "snapshot"
            if is_snapshot:
                snapshots += 1
                bids.clear()
                asks.clear()
                prev_u = None
            else:
                deltas += 1
            u_val = d.get("u")
            u_id = int(u_val) if u_val is not None else 0
            if not is_snapshot and u_id and prev_u is not None and u_id != prev_u + 1:
                update_gaps += 1
            if u_id:
                prev_u = u_id
            seq_val = d.get("seq")
            seq = int(seq_val) if seq_val is not None else 0
            b_arr = d.get("b") or []
            a_arr = d.get("a") or []
            max_levels = max(max_levels, len(b_arr), len(a_arr))
            for side_id, book, arr in ((0, bids, b_arr), (1, asks, a_arr)):
                for lvl in arr:
                    try:
                        price = float(lvl[0])
                        size = float(lvl[1])
                    except Exception:  # noqa: BLE001
                        nonfinite += 1
                        continue
                    if not (np.isfinite(price) and np.isfinite(size)):
                        nonfinite += 1
                        continue
                    if price <= 0:
                        nonpositive += 1
                        continue
                    if size < 0:
                        negative_size += 1
                        continue
                    if is_snapshot:
                        action = "ADD"
                        book[price] = size
                    else:
                        if size <= 0.0:
                            action = "DELETE"
                            book.pop(price, None)
                        elif price in book:
                            action = "UPDATE"
                            book[price] = size
                        else:
                            action = "ADD"
                            book[price] = size
                    batch["event_id"].append(event_id)
                    batch["ts_ms"].append(ts_ms)
                    batch["raw_ts_ms"].append(raw_ts)
                    batch["is_snapshot"].append(1 if is_snapshot else 0)
                    batch["update_id"].append(u_id)
                    batch["seq"].append(seq)
                    batch["side"].append(side_id)
                    batch["action"].append(action)
                    batch["price"].append(price)
                    batch["size"].append(size)
                    if len(batch["event_id"]) >= 250_000:
                        flush()
            # sample top-N depth on a fixed event-time cadence (derived from
            # the full depth stream; used by the Nautilus production catalog
            # without rescanning the full delta parquet).
            if depth_writer is not None and ts_ms >= next_depth_sample and bids and asks:
                top_bids = heapq.nlargest(int(depth_levels), bids.items(), key=lambda kv: kv[0])
                top_asks = heapq.nsmallest(int(depth_levels), asks.items(), key=lambda kv: kv[0])
                depth_batch["ts_ms"].append(ts_ms)
                depth_batch["event_id"].append(event_id)
                depth_batch["bid_prices"].append([float(k) for k, _ in top_bids])
                depth_batch["bid_sizes"].append([float(v) for _, v in top_bids])
                depth_batch["ask_prices"].append([float(k) for k, _ in top_asks])
                depth_batch["ask_sizes"].append([float(v) for _, v in top_asks])
                next_depth_sample = ts_ms + max(1, int(depth_interval_ms))
                if len(depth_batch["ts_ms"]) >= 50_000:
                    flush_depth()
        flush()
        flush_depth()
    finally:
        writer.close()
        if depth_writer is not None:
            depth_writer.close()
    if holdout_rows:
        tmp.unlink(missing_ok=True)
        if depth_tmp is not None:
            depth_tmp.unlink(missing_ok=True)
        raise GovernanceViolation(
            f"L2 archive {date} contains {holdout_rows} event(s) at/after sealed holdout {cutoff}"
        )
    shutil.move(str(tmp), str(out_path))
    if depth_tmp is not None and depth_out_path is not None:
        shutil.move(str(depth_tmp), str(depth_out_path))
    size_bytes = int(out_path.stat().st_size)
    return {
        "rows": int(rows),
        "depth_snapshots": int(depth_rows),
        "depth_levels": int(depth_levels),
        "depth_interval_ms": int(depth_interval_ms),
        "events": int(events),
        "snapshots": int(snapshots),
        "deltas": int(deltas),
        "depth": int(depth),
        "max_levels": int(max_levels),
        "first_ms": first_ts,
        "last_ms": last_ts,
        "nonmonotonic_events": int(nonmonotonic),
        "update_gap_count": int(update_gaps),
        "nonpositive_price": int(nonpositive),
        "negative_size": int(negative_size),
        "nonfinite": int(nonfinite),
        "out_of_range_events": int(out_of_range),
        "requested_start_ms": lo,
        "requested_end_ms": hi,
        "sha256": _sha256_file(out_path),
        "size_bytes": size_bytes,
        "source_url": source_url,
    }


def parse_orderbook_archive_bytes(
    raw_zip: bytes,
    symbol: str,
    date: str,
    out_path: Path,
    *,
    depth: int = 500,
    start_ms: int | None = None,
    end_ms: int | None = None,
    source_url: str = "",
    depth_out_path: Path | None = None,
    depth_levels: int = DEFAULT_DEPTH_LEVELS,
    depth_interval_ms: int = DEFAULT_DEPTH_INTERVAL_MS,
) -> dict[str, Any]:
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        if not names:
            raise ValueError(f"empty L2 zip for {symbol} {date}")
        with zf.open(names[0]) as fh:
            return parse_orderbook_archive_stream(
                fh, symbol, date, out_path, depth=depth,
                start_ms=start_ms, end_ms=end_ms, source_url=source_url,
                depth_out_path=depth_out_path, depth_levels=depth_levels,
                depth_interval_ms=depth_interval_ms,
            )


def audit_l2_day(symbol: str, date: str, path: str | Path, *, depth: int | None = None,
                 parse_meta: dict[str, Any] | None = None) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    p = Path(path)
    pf = pq.ParquetFile(str(p))
    rows = int(pf.metadata.num_rows)
    first_ms = None
    last_ms = None
    nonmonotonic = 0
    dup_events = 0
    nonpositive = 0
    negative_size = 0
    nonfinite = 0
    events = 0
    snapshots = 0
    actions = {"ADD": 0, "UPDATE": 0, "DELETE": 0}
    max_levels = int((parse_meta or {}).get("max_levels", 0) or 0)
    prev_last_ev: int | None = None
    for batch in pf.iter_batches(batch_size=1_000_000, columns=["event_id", "ts_ms", "is_snapshot", "action", "price", "size"]):
        d = batch.to_pydict()
        ts = np.asarray(d["ts_ms"], dtype=np.int64)
        if len(ts):
            if first_ms is None:
                first_ms = int(ts[0])
            if last_ms is not None and int(ts[0]) < last_ms:
                nonmonotonic += int(np.sum(ts < last_ms))
            elif len(ts) > 1:
                nonmonotonic += int(np.sum(np.diff(ts) < 0))
            last_ms = int(ts[-1])
        price = np.asarray(d["price"], dtype=float)
        size = np.asarray(d["size"], dtype=float)
        nonpositive += int(np.sum(price <= 0))
        negative_size += int(np.sum(size < 0))
        nonfinite += int(np.sum(~np.isfinite(np.column_stack([price, size, ts])))) if len(ts) else 0
        for act in d["action"]:
            if act in actions:
                actions[act] += 1
        ev_arr = np.asarray(d["event_id"], dtype=np.int64)
        snap_arr = np.asarray(d["is_snapshot"], dtype=np.int64)
        if len(ev_arr):
            starts = np.flatnonzero(np.r_[True, ev_arr[1:] != ev_arr[:-1]])
            if prev_last_ev is not None and int(ev_arr[0]) == prev_last_ev and len(starts):
                starts = starts[1:]
            events += int(len(starts))
            snapshots += int(np.sum(snap_arr[starts] == 1)) if len(starts) else 0
            counts = np.diff(np.r_[starts, len(ev_arr)])
            if len(counts):
                max_levels = max(max_levels, int(counts.max()))
            prev_last_ev = int(ev_arr[-1])
    if parse_meta:
        events = int(parse_meta.get("events", events))
        snapshots = int(parse_meta.get("snapshots", snapshots))
        max_levels = int(parse_meta.get("max_levels", max_levels))
    cutoff = research_cutoff_ms()
    day_start = _date_ms(date)
    day_end = day_start + DAY_MS
    rep: dict[str, Any] = {
        "schema": "smc.e2e.bybit_l2_audit.v1",
        "kind": "l2",
        "symbol": sym,
        "date": date,
        "path": str(p),
        "rows": int(rows),
        "events": int(events),
        "snapshots": int(snapshots),
        "deltas": int(max(0, events - snapshots)),
        "depth": int(depth) if depth is not None else None,
        "max_rows_per_event": int(max_levels),
        "actions": actions,
        "first_ms": first_ms,
        "last_ms": last_ms,
        "first_utc": _ms_iso(first_ms),
        "last_utc": _ms_iso(last_ms),
        "nonmonotonic_count": int(nonmonotonic),
        "nonpositive_price": int(nonpositive),
        "negative_size": int(negative_size),
        "nonfinite": int(nonfinite),
        "holdout_cutoff_ms": cutoff,
        "source": "Bybit history-data L2 orderbook archive (ob500/ob200 JSONL)",
        "source_url": (parse_meta or {}).get("source_url") or (orderbook_archive_url(sym, date, depth or 500)),
        "sha256": _sha256_file(p),
        "size_bytes": int(p.stat().st_size),
        "fetched_utc": _utc_now(),
    }
    if parse_meta:
        for k in ("events", "snapshots", "deltas", "depth", "first_ms", "last_ms",
                  "nonmonotonic_events", "update_gap_count", "out_of_range_events"):
            if k in parse_meta:
                rep[k] = parse_meta[k]
        rep["nonmonotonic_count"] = int(parse_meta.get("nonmonotonic_events", rep["nonmonotonic_count"]))
    all_in_day = bool(
        first_ms is not None and last_ms is not None
        and day_start <= first_ms < day_end and day_start <= last_ms < day_end
    )
    rep["first_in_day"] = bool(first_ms is not None and day_start <= first_ms < day_end)
    rep["last_in_day"] = bool(last_ms is not None and day_start <= last_ms < day_end)
    rep["ok"] = bool(
        rows > 0 and events > 0 and snapshots >= 1
        and rep["nonmonotonic_count"] == 0
        and rep["nonpositive_price"] == 0
        and rep["negative_size"] == 0
        and rep["nonfinite"] == 0
        and all_in_day
        and last_ms is not None and last_ms < cutoff and last_ms < day_end
    )
    p.with_suffix(".audit.json").write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return rep


def _l2_audit_ok(parquet_path: Path) -> bool:
    ap = parquet_path.with_suffix(".audit.json")
    if not parquet_path.exists() or not ap.exists():
        return False
    try:
        a = json.loads(ap.read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return False
    return bool(a.get("ok"))


def _l2_raw_audit_ok(out_root: str | Path, symbol: str, date: str) -> bool:
    ap = l2_raw_audit_path(out_root, symbol, date)
    if not ap.exists():
        return False
    try:
        a = json.loads(ap.read_text(encoding="utf-8"))
        raw_path = Path(str(a.get("raw_archive_path") or ""))
        return bool(
            a.get("ok") and a.get("raw_only")
            and raw_path.exists()
            and raw_path.stat().st_size == int(a.get("raw_archive_bytes") or -1)
        )
    except Exception:  # noqa: BLE001
        return False


def _validate_l2_raw_zip(path: Path, depth: int) -> dict[str, Any]:
    """Light structural validation of a complete Bybit L2 daily zip archive.

    The archive itself is the complete source stream; we verify the ZIP central
    directory, exactly one non-empty member, and that the first event is a
    parseable order-book snapshot for the expected depth.  Full CRC/JSONL
    parsing is intentionally deferred to on-demand conversion so a multi-year
    raw backfill is not CPU-bound twice.
    """
    out: dict[str, Any] = {
        "zip_members": [],
        "zip_member": None,
        "zip_member_size": None,
        "first_event_type": None,
        "first_ts_ms": None,
        "snapshot_ok": False,
    }
    with zipfile.ZipFile(path) as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]
        out["zip_members"] = names
        if len(names) != 1:
            raise ValueError(f"expected exactly one L2 zip member, got {names}")
        name = names[0]
        info = zf.getinfo(name)
        out["zip_member"] = name
        out["zip_member_size"] = int(info.file_size)
        if info.file_size <= 0:
            raise ValueError(f"empty L2 zip member {name}")
        with zf.open(name) as fh:
            line = fh.readline(1 << 20)
        obj = _JSON_LOADS(line)
        typ = str(obj.get("type") or "")
        data = obj.get("data") or {}
        ts_raw = int(obj.get("cts") or obj.get("ts") or 0)
        out["first_event_type"] = typ
        out["first_ts_ms"] = ts_raw if ts_raw > 0 else None
        topic = str(obj.get("topic") or "")
        out["snapshot_ok"] = bool(
            typ == "snapshot"
            and isinstance(data, dict)
            and isinstance(data.get("b"), list) and isinstance(data.get("a"), list)
            and (f"orderbook.{int(depth)}." in topic or str(data.get("s") or "").endswith("USDT"))
        )
    return out


def backfill_l2_raw_day(
    symbol: str,
    date: str,
    out_root: str | Path = DEFAULT_L2_ROOT,
    *,
    raw_bytes: bytes | None = None,
    depth: int | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    force: bool = False,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Download and retain the complete raw Bybit L2 archive zip for one day.

    This is the storage-efficient full-history mode: the raw ob500/ob200 zip
    is the complete order-book stream and is retained byte-for-byte with a
    sha256 audit.  Parsing to long-format delta parquet / depth snapshots can
    be done later (``backfill_l2_day``) without re-downloading.
    """
    sym = normalize_symbol(symbol)
    day_start = _date_ms(date)
    day_end = day_start + DAY_MS
    cutoff = research_cutoff_ms()
    if day_start >= cutoff or day_end > cutoff:
        raise GovernanceViolation(
            f"refusing L2 orderbook day {date} at/after sealed holdout start {cutoff}"
        )
    ap = l2_raw_audit_path(out_root, sym, date)
    if not force and _l2_raw_audit_ok(out_root, sym, date):
        return json.loads(ap.read_text(encoding="utf-8"))
    final_audit: dict[str, Any] | None = None
    chosen_depth: int | None = None
    source_url = ""
    tmp_dir = _local_tmp_dir()
    tmp_zip: Path | None = None
    downloaded_final: Path | None = None
    try:
        if raw_bytes is not None:
            chosen_depth = int(depth) if depth is not None else 500
            source_url = orderbook_archive_url(sym, date, chosen_depth)
            tmp_zip = tmp_dir / f"{sym}_{date}_ob{chosen_depth}.{os.getpid()}.{uuid.uuid4().hex[:8]}.zip"
            tmp_zip.write_bytes(raw_bytes)
        else:
            candidates = (int(depth),) if depth is not None else L2_DEPTH_CANDIDATES
            last_url = ""
            for cand in candidates:
                url = orderbook_archive_url(sym, date, cand)
                last_url = url
                # Stream directly to the final CIFS archive path (same-dir
                # atomic .tmp); this avoids a tmpfs copy and halves CIFS I/O.
                dest = l2_raw_zip_path(out_root, sym, date, cand)
                dest.parent.mkdir(parents=True, exist_ok=True)
                if _download_to_file(url, dest, timeout=timeout):
                    chosen_depth = int(cand)
                    source_url = url
                    downloaded_final = dest
                    break
            if downloaded_final is None or chosen_depth is None:
                raise FileNotFoundError(
                    f"L2 orderbook archive missing for {sym} {date} (tried {candidates}): {last_url}"
                )
        assert chosen_depth is not None
        check_path = downloaded_final if downloaded_final is not None else tmp_zip
        assert check_path is not None
        val = _validate_l2_raw_zip(check_path, chosen_depth)
        first_ts = val.get("first_ts_ms")
        if first_ts is not None and int(first_ts) >= cutoff:
            raise GovernanceViolation(
                f"L2 raw archive {sym} {date} starts at/after sealed holdout {cutoff}"
            )
        if not val.get("snapshot_ok"):
            raise RuntimeError(f"L2 raw archive {sym} {date} did not start with a snapshot: {val}")
        final_zip = l2_raw_zip_path(out_root, sym, date, chosen_depth)
        if downloaded_final is None:
            final_zip.parent.mkdir(parents=True, exist_ok=True)
            tmp_zip.replace(final_zip) if tmp_zip.parent == final_zip.parent else shutil.move(str(tmp_zip), str(final_zip))
            tmp_zip = None
        else:
            final_zip = downloaded_final
        size_bytes = int(final_zip.stat().st_size)
        audit = {
            "schema": "smc.e2e.bybit_l2_raw_audit.v1",
            "kind": "l2",
            "storage": "raw_zip",
            "raw_only": True,
            "symbol": sym,
            "date": date,
            "depth": int(chosen_depth),
            "path": str(final_zip),
            "raw_archive_path": str(final_zip),
            "raw_archive_bytes": size_bytes,
            "size_bytes": size_bytes,
            "sha256": _sha256_file(final_zip),
            "rows": None,
            "events": None,
            "requested_start_ms": day_start if start_ms is None else int(start_ms),
            "requested_end_ms": day_end if end_ms is None else int(end_ms),
            "requested_start_utc": _ms_iso(day_start if start_ms is None else int(start_ms)),
            "requested_end_utc": _ms_iso(day_end if end_ms is None else int(end_ms)),
            "first_ts_ms": val.get("first_ts_ms"),
            "first_utc": _ms_iso(val.get("first_ts_ms")),
            "first_event_type": val.get("first_event_type"),
            "zip_member": val.get("zip_member"),
            "zip_member_size": val.get("zip_member_size"),
            "zip_members": val.get("zip_members"),
            "covers_full_day": True,
            "holdout_cutoff_ms": cutoff,
            "source": "Bybit history-data L2 orderbook archive (complete raw ob500/ob200 zip)",
            "source_url": source_url,
            "fetched_utc": _utc_now(),
            "ok": bool(
                size_bytes > 0 and val.get("snapshot_ok")
                and val.get("first_ts_ms") is not None
                and int(val["first_ts_ms"]) < cutoff
            ),
        }
        final_audit = audit
        ap.parent.mkdir(parents=True, exist_ok=True)
        tmp_ap = ap.with_name(ap.name + f".{os.getpid()}.{uuid.uuid4().hex[:8]}.tmp")
        tmp_ap.write_text(json.dumps(audit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        tmp_ap.replace(ap)
        if not audit["ok"]:
            raise RuntimeError(f"L2 raw audit failed for {sym} {date}: {audit}")
        return audit
    finally:
        if tmp_zip is not None:
            try:
                tmp_zip.unlink(missing_ok=True)
            except OSError:
                pass


def _l2_raw_day_task(item: tuple[str, str, str, int, int, bool, bool]) -> dict[str, Any]:
    symbol, date, out_root, ds, de, force, _keep_raw = item
    try:
        return backfill_l2_raw_day(
            symbol, date, out_root, start_ms=ds, end_ms=de, force=force,
        )
    except FileNotFoundError as exc:
        return {"_missing": True, "symbol": symbol, "date": date, "reason": str(exc)}


def backfill_l2_day(
    symbol: str,
    date: str,
    out_root: str | Path = DEFAULT_L2_ROOT,
    *,
    raw_bytes: bytes | None = None,
    depth: int | None = None,
    start_ms: int | None = None,
    end_ms: int | None = None,
    force: bool = False,
    keep_raw: bool = False,
    timeout: float = 180.0,
) -> dict[str, Any]:
    """Backfill one UTC L2 orderbook archive day (auto-detects ob500/ob200)."""
    sym = normalize_symbol(symbol)
    day_start = _date_ms(date)
    day_end = day_start + DAY_MS
    cutoff = research_cutoff_ms()
    if day_start >= cutoff or day_end > cutoff:
        raise GovernanceViolation(
            f"refusing L2 orderbook day {date} at/after sealed holdout start {cutoff}"
        )
    final = l2_day_path(out_root, sym, date)
    if not force and _l2_audit_ok(final):
        existing = json.loads(final.with_suffix(".audit.json").read_text(encoding="utf-8"))
        req_lo = _date_ms(date) if start_ms is None else int(start_ms)
        req_hi = _date_ms(date) + DAY_MS if end_ms is None else int(end_ms)
        if existing.get("requested_start_ms") == req_lo and existing.get("requested_end_ms") == req_hi:
            return existing
    final.parent.mkdir(parents=True, exist_ok=True)
    tmp_dir = _local_tmp_dir()
    raw_path: Path | None = None
    try:
        if raw_bytes is None:
            if depth is not None:
                candidates = (int(depth),)
            else:
                # ob500 dominates 2023-01..2025-08; ob200 2025-08-21+.
                candidates = L2_DEPTH_CANDIDATES
            found = False
            chosen_depth = None
            last_url = None
            for cand in candidates:
                url = orderbook_archive_url(sym, date, cand)
                last_url = url
                raw_path = tmp_dir / f"{sym}_{date}_ob{cand}.{os.getpid()}.{uuid.uuid4().hex[:8]}.zip"
                if _download_to_file(url, raw_path, timeout=timeout):
                    found = True
                    chosen_depth = int(cand)
                    break
            if not found:
                raise FileNotFoundError(f"L2 orderbook archive missing for {sym} {date} (tried {candidates}): {last_url}")
            assert raw_path is not None and chosen_depth is not None
            source_url = orderbook_archive_url(sym, date, chosen_depth)
            with zipfile.ZipFile(raw_path) as zf:
                names = [n for n in zf.namelist() if not n.endswith("/")]
                if not names:
                    raise ValueError(f"empty L2 zip for {sym} {date}")
                with zf.open(names[0]) as fh:
                    meta = parse_orderbook_archive_stream(
                        fh, sym, date, final, depth=chosen_depth,
                        start_ms=start_ms, end_ms=end_ms, source_url=source_url,
                        depth_out_path=l2_depth_path(out_root, sym, date),
                    )
        else:
            chosen_depth = int(depth) if depth is not None else 500
            source_url = orderbook_archive_url(sym, date, chosen_depth)
            meta = parse_orderbook_archive_bytes(
                raw_bytes, sym, date, final, depth=chosen_depth,
                start_ms=start_ms, end_ms=end_ms, source_url=source_url,
                depth_out_path=l2_depth_path(out_root, sym, date),
            )
        audit = audit_l2_day(sym, date, final, depth=chosen_depth, parse_meta=meta)
        audit["out_of_range_events"] = int(meta.get("out_of_range_events", 0))
        audit["requested_start_ms"] = int(meta.get("requested_start_ms", day_start))
        audit["requested_end_ms"] = int(meta.get("requested_end_ms", day_end))
        audit["depth_snapshots"] = int(meta.get("depth_snapshots", 0))
        audit["depth_levels"] = int(meta.get("depth_levels", DEFAULT_DEPTH_LEVELS))
        audit["depth_interval_ms"] = int(meta.get("depth_interval_ms", DEFAULT_DEPTH_INTERVAL_MS))
        audit["depth_path"] = str(l2_depth_path(out_root, sym, date))
        if keep_raw and raw_path is not None and raw_path.exists():
            raw_dest = final.parent / f"{sym}_{date}_ob{chosen_depth}.data.zip"
            shutil.move(str(raw_path), str(raw_dest))
            raw_path = None
            audit["raw_archive_path"] = str(raw_dest)
            audit["raw_archive_bytes"] = int(raw_dest.stat().st_size)
        final.with_suffix(".audit.json").write_text(json.dumps(audit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        if not audit["ok"]:
            raise RuntimeError(f"L2 orderbook audit failed for {sym} {date}: {audit}")
        return audit
    finally:
        if raw_path is not None:
            try:
                raw_path.unlink(missing_ok=True)
            except OSError:
                pass


def _l2_day_task(item: tuple[str, str, str, int, int, bool, bool]) -> dict[str, Any]:
    symbol, date, out_root, ds, de, force, keep_raw = item
    try:
        return backfill_l2_day(symbol, date, out_root, start_ms=ds, end_ms=de, force=force, keep_raw=keep_raw)
    except FileNotFoundError as exc:
        return {"_missing": True, "symbol": symbol, "date": date, "reason": str(exc)}


def backfill_orderbook_l2(
    symbols: Iterable[str],
    start_ms: int,
    end_ms: int,
    out_root: str | Path = DEFAULT_L2_ROOT,
    *,
    workers: int = 4,
    force: bool = False,
    keep_raw: bool = False,
    raw_only: bool = False,
    allow_missing: bool = True,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Download/parse L2 archive days for all symbols in ``[start,end)``.

    Orderbook files are only available from ``L2_AVAILABLE_START_DATE``
    (2023-01-18).  Days before that (or any 404) are reported as ``missing``
    and do not raise when ``allow_missing`` is True; ``complete`` is False.
    """
    cutoff = research_cutoff_ms()
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms > cutoff or start_ms >= cutoff:
        raise GovernanceViolation(f"refusing L2 backfill [{start_ms}, {end_ms}) at/after holdout {cutoff}")
    syms = [normalize_symbol(s) for s in symbols]
    days = utc_day_range(start_ms, end_ms)
    tasks: list[tuple[str, str, int, int]] = [
        (s, date, ds, de) for s in syms for date, ds, de in days
    ]
    out_path = Path(out_root)
    completed: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    missing: list[dict[str, Any]] = []
    pending = []
    # Known pre-availability dates are missing without a network probe.
    for s, date, ds, de in tasks:
        if raw_only:
            ap = l2_raw_audit_path(out_path, s, date)
            if not force and _l2_raw_audit_ok(out_path, s, date):
                completed.append(json.loads(ap.read_text(encoding="utf-8")))
            elif date < L2_AVAILABLE_START_DATE:
                missing.append({"symbol": s, "date": date, "reason": f"before L2 archive start {L2_AVAILABLE_START_DATE}"})
            else:
                pending.append((s, date, ds, de))
        else:
            final = l2_day_path(out_path, s, date)
            if not force and _l2_audit_ok(final):
                completed.append(json.loads(final.with_suffix(".audit.json").read_text(encoding="utf-8")))
            elif date < L2_AVAILABLE_START_DATE:
                missing.append({"symbol": s, "date": date, "reason": f"before L2 archive start {L2_AVAILABLE_START_DATE}"})
            else:
                pending.append((s, date, ds, de))

    task_args = [
        (s, date, str(out_path), ds, de, bool(force), bool(keep_raw))
        for s, date, ds, de in pending
    ]
    task_fn = _l2_raw_day_task if raw_only else _l2_day_task
    if pending:
        n = len(pending)
        if int(workers) <= 1 or n == 1:
            for k, item in enumerate(task_args, 1):
                try:
                    rep = task_fn(item)
                    if rep.get("_missing"):
                        missing.append({"symbol": item[0], "date": item[1], "reason": rep.get("reason")})
                    else:
                        completed.append(rep)
                        if log and (k % 4 == 0 or k == n):
                            log(f"[l2] {k}/{n} {item[0]} {item[1]} rows={rep.get('rows')} events={rep.get('events')} depth={rep.get('depth')} raw={bool(rep.get('raw_only'))}")
                except Exception as exc:  # noqa: BLE001
                    errors.append({"symbol": item[0], "date": item[1], "error": str(exc)})
                    if log:
                        log(f"[l2] ERROR {item[0]} {item[1]}: {exc}")
        else:
            with ProcessPoolExecutor(max_workers=max(1, int(workers))) as ex:
                futs = {ex.submit(task_fn, item): item for item in task_args}
                done = 0
                for fut in as_completed(futs):
                    item = futs[fut]
                    done += 1
                    try:
                        rep = fut.result()
                        if rep.get("_missing"):
                            missing.append({"symbol": item[0], "date": item[1], "reason": rep.get("reason")})
                        else:
                            completed.append(rep)
                            if log and (done % 20 == 0 or done == n):
                                log(f"[l2] {done}/{n} {item[0]} {item[1]} rows={rep.get('rows')} events={rep.get('events')} depth={rep.get('depth')} raw={bool(rep.get('raw_only'))}")
                    except Exception as exc:  # noqa: BLE001
                        errors.append({"symbol": item[0], "date": item[1], "error": str(exc)})
                        if log:
                            log(f"[l2] ERROR {item[0]} {item[1]}: {exc}")
    complete = bool(not errors and not missing and len(completed) == len(tasks))
    return {
        "kind": "l2",
        "raw_only": bool(raw_only),
        "symbols": syms,
        "start_ms": start_ms,
        "end_ms": end_ms,
        "days": [d for d, _, _ in days],
        "files": len(completed),
        "rows": int(sum(int(x.get("rows") or 0) for x in completed)),
        "events": int(sum(int(x.get("events") or 0) for x in completed)),
        "raw_bytes": int(sum(int(x.get("raw_archive_bytes") or x.get("size_bytes") or 0) for x in completed)),
        "missing": missing,
        "errors": errors,
        "ok": bool(not errors and (complete or allow_missing)),
        "complete": complete,
        "reports": completed,
    }


def backfill_tick_l2(
    symbols: Iterable[str],
    start_ms: int,
    end_ms: int,
    *,
    staging_root: str | Path = DEFAULT_STAGING_ROOT,
    kinds: Iterable[str] = ("ticks", "l2"),
    workers: int = 4,
    force: bool = False,
    keep_raw: bool = False,
    l2_raw_only: bool = False,
    log: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Backfill trade ticks and/or L2 archive days + write manifest."""
    root = Path(staging_root)
    ks = tuple(str(k).lower() for k in kinds)
    unknown = [k for k in ks if k not in ("ticks", "l2")]
    if unknown:
        raise ValueError(f"unknown tick/l2 kinds: {unknown}")
    results: dict[str, Any] = {}
    if "ticks" in ks:
        results["ticks"] = backfill_trade_ticks(
            symbols, start_ms, end_ms, root / "bybit_ticks",
            workers=workers, force=force, log=log,
        )
    if "l2" in ks:
        results["l2"] = backfill_orderbook_l2(
            symbols, start_ms, end_ms, root / "bybit_l2",
            workers=workers, force=force, keep_raw=keep_raw, raw_only=l2_raw_only, log=log,
        )
    manifest = build_tick_l2_manifest(root)
    results["manifest"] = manifest
    results["manifest_path"] = str(root / "tick_l2-manifest.json")
    results["ok"] = bool(
        all(results[k]["ok"] for k in ("ticks", "l2") if k in results)
        and manifest["all_ok"]
    )
    return results


def build_tick_l2_manifest(
    staging_root: str | Path = DEFAULT_STAGING_ROOT,
    *,
    start_ms: int | None = None,
    end_ms: int | None = None,
) -> dict[str, Any]:
    root = Path(staging_root)
    entries: list[dict[str, Any]] = []
    for kind, sub, suffix in (
        ("ticks", "bybit_ticks", "_trades.parquet"),
        ("l2", "bybit_l2", "_l2.parquet"),
    ):
        for p in sorted((root / sub).glob(f"*/*/*{suffix}")):
            if not p.is_file():
                continue
            if start_ms is not None or end_ms is not None:
                # filter by filename date cheaply
                try:
                    date = p.name.split("_", 1)[1][:10]
                    ds = _date_ms(date)
                    if start_ms is not None and ds < int(start_ms):
                        continue
                    if end_ms is not None and ds >= int(end_ms):
                        continue
                except Exception:  # noqa: BLE001
                    pass
            ap = p.with_suffix(".audit.json")
            audit: dict[str, Any] = {}
            if ap.exists():
                try:
                    audit = json.loads(ap.read_text(encoding="utf-8"))
                except Exception:  # noqa: BLE001
                    audit = {}
            sym = p.parent.parent.name
            date = p.name.split("_", 1)[1][:10]
            entries.append({
                "kind": kind,
                "storage": "parquet",
                "symbol": sym,
                "date": date,
                "path": str(p),
                "rows": audit.get("rows"),
                "events": audit.get("events"),
                "depth": audit.get("depth"),
                "depth_snapshots": audit.get("depth_snapshots"),
                "depth_levels": audit.get("depth_levels"),
                "depth_interval_ms": audit.get("depth_interval_ms"),
                "depth_path": audit.get("depth_path"),
                "raw_archive_path": audit.get("raw_archive_path"),
                "raw_archive_bytes": audit.get("raw_archive_bytes"),
                "first_ms": audit.get("first_ms"),
                "last_ms": audit.get("last_ms"),
                "sha256": audit.get("sha256"),
                "size_bytes": audit.get("size_bytes"),
                "ok": bool(audit.get("ok", False)),
            })
    # Raw-only L2 archives (complete ob500/ob200 zips) are first-class entries
    # when no parsed parquet exists for the same symbol/date/storage.
    parsed_l2_keys = {(e["symbol"], e["date"]) for e in entries if e["kind"] == "l2"}
    for ap in sorted((root / "bybit_l2").glob("*/*/*_l2_raw.audit.json")):
        if not ap.is_file():
            continue
        try:
            audit = json.loads(ap.read_text(encoding="utf-8"))
        except Exception:  # noqa: BLE001
            audit = {}
        sym = ap.parent.parent.name
        date = ap.name.split("_", 1)[1][:10]
        if (sym, date) in parsed_l2_keys:
            continue
        if start_ms is not None or end_ms is not None:
            try:
                ds = _date_ms(date)
                if start_ms is not None and ds < int(start_ms):
                    continue
                if end_ms is not None and ds >= int(end_ms):
                    continue
            except Exception:  # noqa: BLE001
                pass
        raw_path = Path(str(audit.get("raw_archive_path") or audit.get("path") or ""))
        raw_ok = bool(
            audit.get("ok") and raw_path.exists()
            and raw_path.stat().st_size == int(audit.get("raw_archive_bytes") or audit.get("size_bytes") or -1)
        )
        entries.append({
            "kind": "l2",
            "storage": "raw_zip",
            "raw_only": True,
            "symbol": sym,
            "date": date,
            "path": str(raw_path),
            "rows": None,
            "events": None,
            "depth": audit.get("depth"),
            "depth_snapshots": None,
            "depth_levels": None,
            "depth_interval_ms": None,
            "depth_path": None,
            "raw_archive_path": str(raw_path),
            "raw_archive_bytes": audit.get("raw_archive_bytes"),
            "first_ms": audit.get("first_ts_ms"),
            "last_ms": None,
            "sha256": audit.get("sha256"),
            "size_bytes": audit.get("size_bytes"),
            "ok": raw_ok,
        })
    cutoff = research_cutoff_ms()
    by_kind = {k: sum(1 for e in entries if e["kind"] == k) for k in ("ticks", "l2")}
    l2_parsed = sum(1 for e in entries if e["kind"] == "l2" and e.get("storage") == "parquet")
    l2_raw = sum(1 for e in entries if e["kind"] == "l2" and e.get("storage") == "raw_zip")
    manifest = {
        "schema": "smc.e2e.tick_l2_manifest.v1",
        "venue": "BYBIT",
        "product": "LINEAR",
        "symbols": sorted({e["symbol"] for e in entries}),
        "generated_utc": _utc_now(),
        "holdout_cutoff_ms": cutoff,
        "source_endpoints": {
            "ticks": f"{BYBIT_TRADE_ARCHIVE}/<SYM>/<SYM><DATE>.csv.gz",
            "l2": f"{BYBIT_ORDERBOOK_ARCHIVE}/<SYM>/<DATE>_<SYM>_ob500|ob200.data.zip",
        },
        "by_kind": by_kind,
        "counts": {
            "files": int(len(entries)),
            "ticks": int(by_kind["ticks"]),
            "l2": int(by_kind["l2"]),
            "l2_parsed": int(l2_parsed),
            "l2_raw": int(l2_raw),
            "all_ok": bool(entries) and all(e["ok"] for e in entries),
            "rows": int(sum(int(e.get("rows") or 0) for e in entries)),
            "bytes": int(sum(int(e.get("size_bytes") or 0) for e in entries)),
            "raw_archive_bytes": int(sum(int(e.get("raw_archive_bytes") or 0) for e in entries)),
        },
        "all_ok": bool(entries) and all(e["ok"] for e in entries),
        "files": entries,
    }
    root.mkdir(parents=True, exist_ok=True)
    out = root / "tick_l2-manifest.json"
    tmp = out.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    tmp.replace(out)
    return manifest
