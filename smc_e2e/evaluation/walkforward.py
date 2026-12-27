"""Rolling walk-forward folds with purge/embargo and label-maturity checks."""
from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

import numpy as np
import pandas as pd

from ..config import WalkForwardConfig
from ..types import BAR_MS, Fold

__all__ = ["parse_date_ms", "generate_folds", "purge_ms", "matured_mask", "fold_for_ts"]


def parse_date_ms(s: str) -> int:
    """Parse ``YYYY-MM-DD`` or ISO-8601 datetime as UTC epoch ms."""
    text = str(s).strip()
    if "T" in text:
        iso = text[:-1] + "+00:00" if text.endswith("Z") else text
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return int(dt.timestamp() * 1000)
    dt = datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _month_start_ms(year: int, month: int) -> int:
    return int(datetime(year, month, 1, tzinfo=timezone.utc).timestamp() * 1000)


def _add_months(year: int, month: int, n: int) -> tuple[int, int]:
    m = year * 12 + (month - 1) + int(n)
    return m // 12, m % 12 + 1


def _add_months_ms(ts_ms: int, n: int) -> int:
    dt = datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
    y, m = _add_months(dt.year, dt.month, n)
    return _month_start_ms(y, m)


def add_months_ms(ts_ms: int, n: int) -> int:
    return _add_months_ms(int(ts_ms), int(n))


def purge_ms(purge_bars: int, bar_ms: int = BAR_MS) -> int:
    return int(purge_bars) * int(bar_ms)


def generate_folds(wf: WalkForwardConfig, max_folds: int | None = None) -> list[Fold]:
    """Generate rolling train/val/test folds in UTC calendar months.

    Fold k: train ``[cursor, +train_months)``, val ``[+val_months)``,
    test ``[+test_months)``; next cursor advances by ``step_months``.
    Test windows are clamped to ``wf.end`` and never used for selection.
    """
    start_ms = parse_date_ms(wf.start)
    end_ms = parse_date_ms(wf.end)
    if end_ms <= start_ms:
        raise ValueError("walkforward end must be after start")
    if wf.train_months <= 0 or wf.val_months <= 0 or wf.test_months <= 0 or wf.step_months <= 0:
        raise ValueError("walkforward month lengths must be > 0")
    folds: list[Fold] = []
    cursor = start_ms
    idx = 0
    limit = int(max_folds) if max_folds else 0
    while idx < 1000:
        train_end = _add_months_ms(cursor, int(wf.train_months))
        val_end = _add_months_ms(train_end, int(wf.val_months))
        test_start = val_end
        test_end = min(_add_months_ms(test_start, int(wf.test_months)), end_ms)
        if test_start >= end_ms:
            break
        if test_end > test_start:
            d0 = datetime.fromtimestamp(test_start / 1000.0, tz=timezone.utc)
            d1 = datetime.fromtimestamp((test_end - 1) / 1000.0, tz=timezone.utc)
            folds.append(Fold(
                index=idx,
                train_start_ms=cursor,
                train_end_ms=train_end,
                val_start_ms=train_end,
                val_end_ms=val_end,
                test_start_ms=test_start,
                test_end_ms=test_end,
                label=f"{d0.strftime('%Y-%m')}..{d1.strftime('%Y-%m')}",
            ))
            idx += 1
            if limit and idx >= limit:
                break
        cursor = _add_months_ms(cursor, int(wf.step_months))
    return folds


def matured_mask(
    df: pd.DataFrame,
    cutoff_ms: int,
    purge_bars: int = 4,
    ts_col: str = "ts_ms",
    require_valid: bool = True,
    bar_ms: int = BAR_MS,
) -> np.ndarray:
    """Boolean mask of labels matured at or before ``cutoff_ms - purge``.

    A label is matured when ``outcome_close_ms <= cutoff_ms - purge_bars*bar_ms``.
    Optionally also requires ``filled & valid`` when those columns exist.
    """
    n = len(df)
    if n == 0:
        return np.zeros(0, dtype=bool)
    if "outcome_close_ms" not in df.columns:
        raise ValueError("matured_mask requires 'outcome_close_ms'")
    out = df["outcome_close_ms"].to_numpy(dtype=float)
    limit = float(int(cutoff_ms) - purge_ms(purge_bars, bar_ms))
    mask = np.isfinite(out) & (out <= limit)
    if require_valid:
        if "filled" in df.columns:
            mask &= df["filled"].to_numpy(dtype=bool)
        if "valid" in df.columns:
            mask &= df["valid"].to_numpy(dtype=bool)
    return mask


def fold_for_ts(folds: list[Fold], ts_ms: int) -> int:
    """Return the index of the fold whose test window contains ``ts_ms`` (else -1)."""
    for f in folds:
        if f.test_start_ms <= int(ts_ms) < f.test_end_ms:
            return int(f.index)
    return -1


def fold_summary(rounds: list[dict], folds: list[Fold], initial_equity: float = 100000.0) -> dict[str, Any]:
    """Per-fold positive ratio and funding-incomplete count for gates."""
    by_fold: dict[int, list[dict]] = {}
    for r in rounds:
        fid = r.get("fold")
        if fid is None or int(fid) < 0:
            fid = fold_for_ts(folds, int(r.get("entry_ts_ms", 0)))
        if int(fid) < 0:
            continue  # round outside any test fold: excluded from fold statistics
        by_fold.setdefault(int(fid), []).append(r)
    fold_rows = []
    for fid in sorted(by_fold):
        rr = by_fold[fid]
        net = sum(float(x.get("net_pnl", 0.0)) for x in rr)
        fold_rows.append({
            "fold": fid,
            "trades": len(rr),
            "net_pnl": net,
            "positive": bool(len(rr) > 0 and net > 0),
        })
    active = [r for r in fold_rows if r["trades"] > 0]
    pos_ratio = float(sum(1 for r in active if r["positive"])) / len(active) if active else 0.0
    incomplete = sum(1 for x in rounds if x.get("funding_complete") is False)
    return {
        "folds": fold_rows,
        "positive_folds": int(sum(1 for r in active if r["positive"])),
        "active_folds": len(active),
        "positive_fold_ratio": pos_ratio,
        "funding_incomplete_rounds": int(incomplete),
    }
