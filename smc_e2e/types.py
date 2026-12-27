"""Shared value types and constants for the SMC v4 Bybit E2E pipeline."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

BAR_MS = 15 * 60 * 1000
HOUR_MS = 60 * 60 * 1000
FOUR_HOUR_MS = 4 * HOUR_MS
DAY_MS = 24 * HOUR_MS

TF_MS: dict[str, int] = {
    "15m": BAR_MS,
    "30m": 30 * 60 * 1000,
    "1h": HOUR_MS,
    "4h": FOUR_HOUR_MS,
}


@dataclass(frozen=True)
class Bar:
    """One OHLCV bar.  ``ts_ms`` is the bar *open* time in UTC epoch ms."""

    symbol: str
    ts_ms: int
    open: float
    high: float
    low: float
    close: float
    volume: float
    quote_volume: float = 0.0
    tf_ms: int = BAR_MS

    @property
    def close_ms(self) -> int:
        return self.ts_ms + int(self.tf_ms)


@dataclass(frozen=True)
class Signal:
    """A candidate entry signal emitted at bar close ``ts_ms``."""

    symbol: str
    ts_ms: int
    direction: int
    score: float
    close: float
    atr: float
    sl_dist: float
    u: float = 0.0
    c: float = 0.0
    meta: Mapping[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class Fold:
    """A rolling walk-forward fold with purge/embargo at every boundary."""

    index: int
    train_start_ms: int
    train_end_ms: int
    val_start_ms: int
    val_end_ms: int
    test_start_ms: int
    test_end_ms: int
    label: str = ""

    def to_dict(self) -> dict:
        return {
            "index": self.index,
            "train_start_ms": self.train_start_ms,
            "train_end_ms": self.train_end_ms,
            "val_start_ms": self.val_start_ms,
            "val_end_ms": self.val_end_ms,
            "test_start_ms": self.test_start_ms,
            "test_end_ms": self.test_end_ms,
            "label": self.label,
        }
