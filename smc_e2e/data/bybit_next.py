"""Next-stage Bybit market data:
- 1m kline downloader/auditor (Bybit V5 public REST, resumable, holdout-guarded)
- tick trade snapshot / public archive day loader/auditor (research-guarded)

Research staging is strictly before the protected holdout start
(``/opt/smc-governance/policy/v1/holdout.json``).  Any request/row whose
timestamp reaches or crosses the holdout start is refused for research staging;
holdout-period data belongs to the root-only holdout vault and requires the
Gatekeeper unlock process.
"""
from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import time
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

import numpy as np
import pandas as pd

from ..governance import GovernanceViolation, research_cutoff_ms
from .bybit import normalize_symbol

__all__ = [
    "BYBIT_PUBLIC_API",
    "BYBIT_PUBLIC_ARCHIVE",
    "fetch_1m_bars",
    "audit_1m_bars",
    "fetch_recent_trades",
    "write_tick_snapshot",
    "load_tick_archive_day",
    "audit_ticks",
]

BYBIT_PUBLIC_API = "https://api.bybit.com"
BYBIT_PUBLIC_ARCHIVE = "https://public.bybit.com/trading"
STEP_1M_MS = 60_000
DEFAULT_1M_ROOT = Path("/home/da/iflow/rdagent-crypto-SMC/SMC_v4/data_staging/bybit_1m")
DEFAULT_TICK_ROOT = Path("/home/da/iflow/rdagent-crypto-SMC/SMC_v4/data_staging/bybit_ticks")

JsonTransport = Callable[[str, dict[str, Any]], dict[str, Any]]


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def _default_transport(path: str, params: dict[str, Any], timeout: float = 20.0, retries: int = 3) -> dict[str, Any]:
    url = BYBIT_PUBLIC_API + path + "?" + urllib.parse.urlencode(params)
    last: Exception | None = None
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": "smc-e2e-nextdata/0.1", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed Bybit host
                data = json.loads(resp.read().decode("utf-8"))
            if int(data.get("retCode", -1)) != 0:
                raise RuntimeError(f"Bybit API error retCode={data.get('retCode')} retMsg={data.get('retMsg')}")
            return data
        except Exception as exc:  # noqa: BLE001
            last = exc
            if attempt + 1 < retries:
                time.sleep(0.5 * (attempt + 1))
    raise RuntimeError(f"Bybit GET {path} failed after {retries} attempts: {last}")


def _get_json(path: str, params: dict[str, Any], transport: JsonTransport | None) -> dict[str, Any]:
    if transport is not None:
        data = transport(path, params)
        if int(data.get("retCode", -1)) != 0:
            raise RuntimeError(f"Bybit API error retCode={data.get('retCode')} retMsg={data.get('retMsg')}")
        return data
    return _default_transport(path, params)


def _parse_ts_ms(value: str | int) -> int:
    if isinstance(value, int):
        return value
    s = str(value).strip()
    if s.isdigit():
        return int(s)
    return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp() * 1000)


def _normalize_1m_rows(list_rows: Iterable[list[Any]]) -> list[dict[str, Any]]:
    out = []
    for r in list_rows:
        # Bybit kline: [start_ms, open, high, low, close, volume, turnover]
        ts = int(r[0])
        out.append({
            "timestamp": ts,
            "open": float(r[1]),
            "high": float(r[2]),
            "low": float(r[3]),
            "close": float(r[4]),
            "volume": float(r[5]),
            "quote_volume": float(r[6]) if len(r) > 6 and r[6] not in (None, "") else float(r[4]) * float(r[5]),
        })
    return out


def _1m_path(out_root: str | Path, symbol: str) -> Path:
    sym = normalize_symbol(symbol)
    return Path(out_root) / sym / "1m" / f"{sym}_1m.parquet"


def fetch_1m_bars(
    symbol: str,
    start_ms: int,
    end_ms: int,
    out_root: str | Path = DEFAULT_1M_ROOT,
    *,
    transport: JsonTransport | None = None,
    page_limit: int = 1000,
    sleep_s: float = 0.12,
    merge_existing: bool = True,
) -> dict[str, Any]:
    """Fetch Bybit linear 1m klines for ``[start_ms, end_ms)`` into staging.

    Fails closed if the requested window reaches the sealed holdout start.
    Fetches ascending 1000-bar pages via start/end; deduplicates/merges with an
    existing staging parquet; validates invariants; writes audit JSON.
    """
    sym = normalize_symbol(symbol)
    start_ms, end_ms = int(start_ms), int(end_ms)
    if end_ms <= start_ms:
        raise ValueError("end_ms must be > start_ms")
    cutoff = research_cutoff_ms()
    if end_ms > cutoff or start_ms >= cutoff:
        raise GovernanceViolation(
            f"refusing research 1m fetch [{start_ms}, {end_ms}) at/after sealed holdout start {cutoff}"
        )
    collected: dict[int, dict[str, Any]] = {}
    if merge_existing:
        p = _1m_path(out_root, sym)
        if p.exists():
            old = pd.read_parquet(p)
            for rec in old.to_dict("records"):
                ts = int(rec["timestamp"])
                if ts < cutoff:
                    collected[ts] = {
                        "timestamp": ts,
                        "open": float(rec["open"]), "high": float(rec["high"]),
                        "low": float(rec["low"]), "close": float(rec["close"]),
                        "volume": float(rec["volume"]),
                        "quote_volume": float(rec.get("quote_volume", float(rec["close"]) * float(rec["volume"]))),
                    }
    cursor = start_ms
    pages = 0
    while cursor < end_ms:
        # Bybit kline returns (start, end] inclusive of end, exclusive of start.
        # Offset the request by one bar so the page begins exactly at cursor and
        # covers page_limit bars without dropping the first bar each page.
        req_start = cursor - STEP_1M_MS
        req_end = min(end_ms, cursor + (int(page_limit) - 1) * STEP_1M_MS)
        if req_end < req_start:
            break
        resp = _get_json("/v5/market/kline", {
            "category": "linear", "symbol": sym, "interval": "1",
            "start": req_start, "end": req_end, "limit": min(1000, int(page_limit)),
        }, transport)
        rows = resp.get("result", {}).get("list", []) or []
        pages += 1
        now_ms = int(time.time() * 1000)
        parsed = [
            r for r in _normalize_1m_rows(rows)
            if cursor <= int(r["timestamp"]) < end_ms and int(r["timestamp"]) <= req_end
            and int(r["timestamp"]) + STEP_1M_MS <= now_ms
        ]
        for r in parsed:
            if int(r["timestamp"]) >= cutoff:
                raise GovernanceViolation("Bybit returned a 1m bar inside sealed holdout")
            collected[int(r["timestamp"])] = r
        if parsed:
            max_ts = max(int(r["timestamp"]) for r in parsed)
            cursor = max(cursor + STEP_1M_MS, min(max_ts + STEP_1M_MS, end_ms))
        else:
            cursor = min(end_ms, cursor + int(page_limit) * STEP_1M_MS)
        if transport is None and cursor < end_ms and sleep_s > 0:
            time.sleep(sleep_s)
    if not collected:
        raise RuntimeError(f"no 1m bars returned for {sym} [{start_ms}, {end_ms})")
    df = pd.DataFrame(sorted(collected.values(), key=lambda x: x["timestamp"]))
    # invariants: strictly increasing, aligned to 1m grid, valid OHLC
    if not np.all(np.diff(df["timestamp"].to_numpy(dtype=np.int64)) > 0):
        raise ValueError(f"{sym} 1m timestamps not strictly increasing")
    if np.any(df["timestamp"].to_numpy(dtype=np.int64) % STEP_1M_MS != 0):
        raise ValueError(f"{sym} 1m timestamps not aligned")
    o, h, l, c = (df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close"))
    if not (np.all(h >= np.maximum(o, c)) and np.all(l <= np.minimum(o, c)) and np.all(h >= l)):
        raise ValueError(f"{sym} 1m OHLC envelope violation")
    if not np.isfinite(df[["timestamp", "open", "high", "low", "close", "volume", "quote_volume"]].to_numpy(dtype=float)).all():
        raise ValueError(f"{sym} 1m non-finite values")
    out_path = _1m_path(out_root, sym)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = out_path.with_suffix(".parquet.tmp")
    df.to_parquet(tmp, index=False)
    tmp.replace(out_path)
    audit = audit_1m_bars(sym, out_path, start_ms=start_ms, end_ms=end_ms, pages=pages)
    covered = (
        audit["first_open_ms"] is not None and audit["last_close_ms"] is not None
        and int(audit["first_open_ms"]) <= start_ms
        and int(audit["last_close_ms"]) >= end_ms
    )
    audit["requested_coverage_ok"] = bool(covered)
    audit["ok"] = bool(audit["ok"] and covered)
    out_path.with_suffix(".audit.json").write_text(json.dumps(audit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    if not audit["ok"]:
        try:
            out_path.replace(out_path.with_suffix(".parquet.invalid"))
        except OSError:
            pass
        raise RuntimeError(f"1m audit failed for {sym}: {audit}")
    return audit


def audit_1m_bars(symbol: str, path: str | Path, *, start_ms: int | None = None,
                  end_ms: int | None = None, pages: int | None = None) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    p = Path(path)
    df = pd.read_parquet(p)
    ts = df["timestamp"].to_numpy(dtype=np.int64)
    diffs = np.diff(ts) if len(ts) > 1 else np.array([], dtype=np.int64)
    o, h, l, c, v = (df[k].to_numpy(dtype=float) for k in ("open", "high", "low", "close", "volume"))
    qv = df["quote_volume"].to_numpy(dtype=float) if "quote_volume" in df.columns else c * v
    cutoff = research_cutoff_ms()
    rep = {
        "schema": "smc.e2e.bybit_1m_audit.v1",
        "symbol": sym,
        "interval": "1m",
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
        "ohlc_violations": int(np.sum(~((h >= np.maximum(o, c)) & (l <= np.minimum(o, c)) & (h >= l)))),
        "negative_volume": int(np.sum(v < 0)),
        "nonfinite": int(np.sum(~np.isfinite(np.column_stack([o, h, l, c, v, qv])))),
        "holdout_cutoff_ms": cutoff,
        "pages_fetched": pages,
        "sha256": _sha256_file(p),
        "size_bytes": int(p.stat().st_size),
        "fetched_utc": _utc_now(),
        "source": "Bybit V5 /v5/market/kline interval=1",
    }
    rep["ok"] = bool(
        len(ts) > 0 and rep["duplicates"] == 0 and rep["gap_count"] == 0
        and rep["ohlc_violations"] == 0 and rep["negative_volume"] == 0
        and rep["nonfinite"] == 0 and rep["last_close_ms"] is not None and rep["last_close_ms"] <= cutoff
    )
    ap = p.with_suffix(".audit.json")
    ap.write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return rep


def fetch_recent_trades(symbol: str, *, limit: int = 1000, transport: JsonTransport | None = None) -> pd.DataFrame:
    """Fetch a recent-trade snapshot (Bybit REST returns only recent trades)."""
    sym = normalize_symbol(symbol)
    resp = _get_json("/v5/market/recent-trade", {
        "category": "linear", "symbol": sym, "limit": min(1000, int(limit)),
    }, transport)
    rows = resp.get("result", {}).get("list", []) or []
    recs = []
    for r in rows:
        recs.append({
            "exec_id": str(r.get("execId", "")),
            "symbol": sym,
            "price": float(r.get("price", 0.0)),
            "size": float(r.get("size", 0.0)),
            "side": str(r.get("side", "")),
            "ts_ms": int(r.get("time", 0)),
            "is_block_trade": bool(r.get("isBlockTrade", False)),
            "is_rpi_trade": bool(r.get("isRPITrade", False)),
            "seq": int(r.get("seq", 0)) if str(r.get("seq", "")).isdigit() else None,
        })
    df = pd.DataFrame(recs)
    if len(df):
        df = df.sort_values(["ts_ms", "exec_id"]).reset_index(drop=True)
    return df


def write_tick_snapshot(
    symbol: str,
    out_root: str | Path = DEFAULT_TICK_ROOT,
    *,
    limit: int = 1000,
    transport: JsonTransport | None = None,
    df: pd.DataFrame | None = None,
) -> dict[str, Any]:
    """Save a recent-trade snapshot to research staging; refuses holdout-period ticks."""
    sym = normalize_symbol(symbol)
    cutoff = research_cutoff_ms()
    if df is None:
        df = fetch_recent_trades(sym, limit=limit, transport=transport)
    if len(df) == 0:
        raise RuntimeError(f"no recent trades returned for {sym}")
    if int(df["ts_ms"].max()) >= cutoff:
        raise GovernanceViolation(
            f"recent-trade snapshot for {sym} contains holdout-period ticks at/after {cutoff}; "
            "refusing research staging write"
        )
    d = Path(out_root) / "snapshots"
    d.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    p = d / f"{sym}_recent_trades_{stamp}.parquet"
    df.to_parquet(p, index=False)
    audit = audit_ticks(sym, p)
    return audit


def load_tick_archive_day(
    symbol: str,
    date: str,
    out_root: str | Path = DEFAULT_TICK_ROOT,
    *,
    raw_bytes: bytes | None = None,
    max_rows: int | None = None,
    timeout: float = 60.0,
) -> dict[str, Any]:
    """Load one Bybit public archive day of trades (gzip CSV) into staging.

    ``date`` is ``YYYY-MM-DD`` (UTC).  Research staging refuses holdout dates.
    ``raw_bytes`` allows offline fixture tests; otherwise downloads from
    ``https://public.bybit.com/trading/{symbol}/{symbol}{date}.csv.gz``.
    Bybit public archive timestamps are seconds (float) in the raw CSV.
    """
    sym = normalize_symbol(symbol)
    day_start = int(datetime.strptime(date, "%Y-%m-%d").replace(tzinfo=timezone.utc).timestamp() * 1000)
    day_end = day_start + 86_400_000
    cutoff = research_cutoff_ms()
    if day_end > cutoff or day_start >= cutoff:
        raise GovernanceViolation(
            f"refusing tick archive day {date} at/after sealed holdout start {cutoff}"
        )
    if raw_bytes is None:
        url = f"{BYBIT_PUBLIC_ARCHIVE}/{sym}/{sym}{date}.csv.gz"
        req = urllib.request.Request(url, headers={"User-Agent": "smc-e2e-nextdata/0.1"})
        with urllib.request.urlopen(req, timeout=timeout) as resp:  # noqa: S310 - fixed Bybit host
            raw_bytes = resp.read()
    with gzip.GzipFile(fileobj=io.BytesIO(raw_bytes)) as gz:
        text = io.TextIOWrapper(gz, encoding="utf-8", newline="")
        reader = csv.DictReader(text)
        fields = reader.fieldnames or []
        required = {"timestamp", "symbol", "side", "size", "price"}
        missing = required - set(fields)
        if missing:
            raise ValueError(f"tick archive missing columns: {sorted(missing)}; got {fields}")
        recs = []
        for idx, r in enumerate(reader):
            if max_rows is not None and idx >= int(max_rows):
                break
            ts_raw = float(r["timestamp"])
            ts_ms = int(round(ts_raw * 1000.0)) if ts_raw < 1e12 else int(ts_raw)
            if ts_ms >= cutoff:
                raise GovernanceViolation(f"tick archive {date} contains row in sealed holdout at {ts_ms}")
            recs.append({
                "exec_id": str(r.get("trdMatchID", "")),
                "symbol": sym,
                "price": float(r["price"]),
                "size": float(r["size"]),
                "side": str(r["side"]),
                "ts_ms": ts_ms,
                "tick_direction": r.get("tickDirection"),
                "gross_value": r.get("grossValue"),
                "home_notional": r.get("homeNotional"),
                "foreign_notional": r.get("foreignNotional"),
            })
    if not recs:
        raise RuntimeError(f"no trades parsed for {sym} {date}")
    df = pd.DataFrame(recs).sort_values(["ts_ms", "exec_id"]).reset_index(drop=True)
    d = Path(out_root) / sym / "archive"
    d.mkdir(parents=True, exist_ok=True)
    p = d / f"{sym}_{date}_trades.parquet"
    df.to_parquet(p, index=False)
    audit = audit_ticks(sym, p)
    audit["date"] = date
    audit["partial_max_rows"] = max_rows
    p.with_suffix(".audit.json").write_text(json.dumps(audit, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return audit


def audit_ticks(symbol: str, path: str | Path) -> dict[str, Any]:
    sym = normalize_symbol(symbol)
    p = Path(path)
    df = pd.read_parquet(p)
    cutoff = research_cutoff_ms()
    ts = df["ts_ms"].to_numpy(dtype=np.int64) if len(df) else np.array([], dtype=np.int64)
    price = df["price"].to_numpy(dtype=float) if len(df) else np.array([], dtype=float)
    size = df["size"].to_numpy(dtype=float) if len(df) else np.array([], dtype=float)
    rep = {
        "schema": "smc.e2e.bybit_ticks_audit.v1",
        "symbol": sym,
        "path": str(p),
        "rows": int(len(df)),
        "first_ts_ms": int(ts[0]) if len(ts) else None,
        "last_ts_ms": int(ts[-1]) if len(ts) else None,
        "first_utc": str(pd.to_datetime(int(ts[0]), unit="ms", utc=True)) if len(ts) else None,
        "last_utc": str(pd.to_datetime(int(ts[-1]), unit="ms", utc=True)) if len(ts) else None,
        "duplicate_exec_ids": int(df["exec_id"].duplicated().sum()) if "exec_id" in df.columns else None,
        "nonmonotonic_count": int(np.sum(np.diff(ts) < 0)) if len(ts) > 1 else 0,
        "nonpositive_price": int(np.sum(price <= 0)),
        "negative_size": int(np.sum(size < 0)),
        "nonfinite": int(np.sum(~np.isfinite(np.column_stack([price, size, ts])))) if len(df) else 0,
        "holdout_cutoff_ms": cutoff,
        "sha256": _sha256_file(p),
        "fetched_utc": _utc_now(),
    }
    rep["ok"] = bool(
        len(ts) > 0 and rep["duplicate_exec_ids"] == 0 and rep["nonmonotonic_count"] == 0
        and rep["nonpositive_price"] == 0 and rep["negative_size"] == 0
        and rep["nonfinite"] == 0 and rep["last_ts_ms"] is not None and rep["last_ts_ms"] < cutoff
    )
    p.with_suffix(".audit.json").write_text(json.dumps(rep, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return rep
