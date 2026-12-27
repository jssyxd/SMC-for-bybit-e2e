"""Shared synthetic fixtures for the smc_e2e test-suite (no network, no real data)."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from dataclasses import replace

from smc_e2e.config import (
    DataConfig,
    E2EConfig,
    ModelConfig,
    UniverseConfig,
    WalkForwardConfig,
    default_config,
)
from smc_e2e.types import BAR_MS, HOUR_MS, FOUR_HOUR_MS

START_MS = 1640044800000  # 2021-12-21 00:00 UTC


def make_bars(
    n: int,
    tf_ms: int = BAR_MS,
    start_ms: int = START_MS,
    seed: int = 0,
    base: float = 100.0,
    vol: float = 0.003,
) -> pd.DataFrame:
    """Synthetic OHLCV bars with trends, pullbacks and volume spikes."""
    rng = np.random.default_rng(seed)
    t = np.arange(n, dtype=float)
    # deterministic slow waves + noise so trends/pullbacks exist
    drift = 0.0006 * np.sin(2.0 * np.pi * t / 640.0) + 0.0002 * np.sin(2.0 * np.pi * t / 97.0)
    steps = drift + rng.normal(0.0, vol, n)
    close = base * np.exp(np.cumsum(steps))
    open_ = np.empty(n)
    open_[0] = base
    open_[1:] = close[:-1]
    rng_hi = rng.uniform(0.0002, 0.0020, n)
    rng_lo = rng.uniform(0.0002, 0.0020, n)
    high = np.maximum(open_, close) * (1.0 + rng_hi)
    low = np.minimum(open_, close) * (1.0 - rng_lo)
    volume = rng.uniform(10.0, 20.0, n)
    spike_idx = rng.choice(n, size=max(1, n // 25), replace=False)
    volume[spike_idx] *= rng.uniform(2.5, 4.5, size=len(spike_idx))
    ts = start_ms + np.arange(n, dtype=np.int64) * int(tf_ms)
    df = pd.DataFrame({
        "timestamp": ts,
        "datetime": pd.to_datetime(ts, unit="ms", utc=True),
        "open": open_,
        "high": high,
        "low": low,
        "close": close,
        "volume": volume,
        "quote_volume": volume * close,
    })
    return df


def make_funding(
    start_ms: int,
    end_ms: int,
    step_h: int = 8,
    seed: int = 0,
    rate: float = 0.0001,
) -> pd.DataFrame:
    rng = np.random.default_rng(seed + 7)
    step = step_h * HOUR_MS
    first = ((int(start_ms) + step - 1) // step) * step
    ts = np.arange(first, int(end_ms) + 1, step, dtype=np.int64)
    rates = rate + rng.normal(0.0, rate * 0.5, len(ts))
    return pd.DataFrame({
        "ts_event": ts,
        "funding_interval_hours": np.full(len(ts), step_h, dtype=int),
        "funding_rate": rates,
    })


def write_lake(
    root: Path,
    symbols: tuple[str, ...] = ("BTCUSDT", "ETHUSDT", "BNBUSDT"),
    n15: int = 1200,
    start_ms: int = START_MS,
    seed: int = 0,
) -> tuple[Path, Path]:
    """Write a tiny synthetic Bybit governed lake (15m, 1h, 4h, funding)."""
    data_root = root / "bybit_perpetuals"
    fund_root = root / "funding_rate_bybit"
    for idx, sym in enumerate(symbols):
        for tf, tf_ms, n in (
            ("15m", BAR_MS, n15),
            ("1h", HOUR_MS, max(60, n15 // 4)),
            ("4h", FOUR_HOUR_MS, max(60, n15 // 16)),
        ):
            df = make_bars(n, tf_ms=tf_ms, start_ms=start_ms, seed=seed + idx * 10 + {"15m": 0, "1h": 1, "4h": 2}[tf],
                           base=100.0 * (idx + 1))
            d = data_root / sym / tf
            d.mkdir(parents=True, exist_ok=True)
            df.to_parquet(d / f"{sym}_{tf}.parquet", index=False)
        end_ms = start_ms + n15 * BAR_MS
        f = make_funding(start_ms, end_ms, seed=seed + idx)
        fd = fund_root / sym
        fd.mkdir(parents=True, exist_ok=True)
        f.to_parquet(fd / f"{sym}_funding_rate.parquet", index=False)
    return data_root, fund_root


@pytest.fixture()
def synthetic_lake(tmp_path: Path) -> tuple[Path, Path]:
    return write_lake(tmp_path, n15=1300)


@pytest.fixture()
def small_cfg(synthetic_lake: tuple[Path, Path]) -> E2EConfig:
    data_root, fund_root = synthetic_lake
    base = default_config()
    cfg = E2EConfig(
        name="smc_v4_test",
        version="test",
        universe=UniverseConfig(),
        data=DataConfig(root=str(data_root), funding_root=str(fund_root), warmup_bars=120),
        strategy=base.strategy,
        walkforward=WalkForwardConfig(
            start="2021-12-25", end="2022-02-01",
            train_months=1, val_months=1, test_months=1, step_months=1,
            purge_bars=4, embargo_bars=4, min_train_samples=5, min_val_trades=2,
            max_folds=1,
        ),
        model=ModelConfig(n_estimators=20, num_leaves=7, min_child_samples=5,
                          threshold_grid=(0.3, 0.4, 0.5, 0.6), min_val_trades=2),
        risk=base.risk,
        gates=base.gates,
    )
    return cfg
