"""Bybit data loader, validator and audit tests on synthetic lakes."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from smc_e2e.config import DataConfig, default_config, replace
from smc_e2e.data.bybit import (
    audit_universe,
    instrument_id,
    linear_alias,
    load_bars,
    load_funding,
    normalize_symbol,
    validate_bars,
    validate_funding,
)
from smc_e2e.types import BAR_MS
from tests.conftest import START_MS, make_bars, make_funding, write_lake


def test_symbol_normalization_and_instrument_ids():
    for raw in ("BTCUSDT", "btcusdt", "BTCUSDT.LINEAR", "BTCUSDT-LINEAR", "BTCUSDT-LINEAR.BYBIT"):
        assert normalize_symbol(raw) == "BTCUSDT"
    assert instrument_id("BTCUSDT") == "BTCUSDT-LINEAR.BYBIT"
    assert linear_alias("ETHUSDT") == "ETHUSDT.LINEAR"
    with pytest.raises(ValueError):
        normalize_symbol("SOLUSDT")
    with pytest.raises(ValueError):
        normalize_symbol("BTCUSDT-PERP")


def test_load_bars_columns_and_close_ms(tmp_path):
    root, _ = write_lake(tmp_path, symbols=("BTCUSDT",), n15=300)
    df = load_bars("BTCUSDT", "15m", root)
    assert len(df) == 300
    assert list(df.columns) == [
        "timestamp", "open_time", "close_ms", "close_time",
        "open", "high", "low", "close", "volume", "quote_volume",
    ]
    assert df["close_ms"].iloc[0] == df["timestamp"].iloc[0] + BAR_MS
    assert df["timestamp"].is_monotonic_increasing


def test_validate_bars_rejects_bad_frames():
    df = make_bars(50)
    validate_bars(df, "BTCUSDT", "15m")
    bad = df.copy()
    bad.loc[5, "high"] = bad.loc[5, "low"] - 1.0
    with pytest.raises(ValueError):
        validate_bars(bad, "BTCUSDT", "15m")
    dup = pd.concat([df, df.iloc[[10]]], ignore_index=True)
    with pytest.raises(ValueError):
        validate_bars(dup, "BTCUSDT", "15m")
    unsorted = df.iloc[::-1].reset_index(drop=True)
    with pytest.raises(ValueError):
        validate_bars(unsorted, "BTCUSDT", "15m")
    nan_qv = df.copy()
    nan_qv.loc[3, "quote_volume"] = np.nan
    with pytest.raises(ValueError):
        validate_bars(nan_qv, "BTCUSDT", "15m")


def test_load_bars_raises_on_unsorted_source(tmp_path):
    root = tmp_path / "bybit_perpetuals"
    d = root / "BTCUSDT" / "15m"
    d.mkdir(parents=True)
    df = make_bars(100).iloc[::-1].reset_index(drop=True)  # unsorted on disk
    df.to_parquet(d / "BTCUSDT_15m.parquet", index=False)
    with pytest.raises(ValueError):
        load_bars("BTCUSDT", "15m", root)


def test_funding_load_and_validation(tmp_path):
    _, froot = write_lake(tmp_path, symbols=("BTCUSDT",), n15=800)
    f = load_funding("BTCUSDT", froot)
    assert {"ts_event", "funding_rate", "funding_interval_hours"} <= set(f.columns)
    assert len(f) > 20
    validate_funding(f, "BTCUSDT")
    bad = f.copy()
    bad.loc[2, "ts_event"] = bad.loc[2, "ts_event"] + 12345  # off the 8h grid
    with pytest.raises(ValueError):
        validate_funding(bad, "BTCUSDT")


def test_audit_universe_ok_and_detects_gap(tmp_path):
    root, froot = write_lake(tmp_path, n15=400)
    cfg = replace(default_config(), data=DataConfig(root=str(root), funding_root=str(froot)))
    rep = audit_universe(cfg)
    assert rep["ok"], rep["errors"]
    assert len(rep["bars"]) == 9  # 3 symbols x (15m + 1h + 4h)
    assert all("sha256" in b and len(b["sha256"]) == 64 for b in rep["bars"])
    assert all(f["ok"] and f["monotonic"] for f in rep["funding"])

    # introduce a missing bar in ETH 15m -> audit must fail closed
    path = root / "ETHUSDT" / "15m" / "ETHUSDT_15m.parquet"
    df = pd.read_parquet(path)
    df.drop(index=10).to_parquet(path, index=False)
    rep2 = audit_universe(cfg)
    assert not rep2["ok"]
    eth = [b for b in rep2["bars"] if b["symbol"] == "ETHUSDT" and b["timeframe"] == "15m"][0]
    assert eth["gap_count"] >= 1 and eth["ok"] is False


def test_audit_detects_malformed_funding(tmp_path):
    root, froot = write_lake(tmp_path, symbols=("BTCUSDT",), n15=400)
    cfg = replace(default_config(), data=DataConfig(root=str(root), funding_root=str(froot)))
    p = froot / "BTCUSDT" / "BTCUSDT_funding_rate.parquet"
    f = pd.read_parquet(p)
    f.loc[3, "funding_rate"] = np.nan
    f.to_parquet(p, index=False)
    rep = audit_universe(cfg)
    assert not rep["ok"]
    assert rep["funding"][0]["ok"] is False
