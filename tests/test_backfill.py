"""Unit tests for 1m/mark/funding backfill helpers (no network)."""
from __future__ import annotations

import pytest

from smc_e2e.data.bybit_backfill import (
    backfill_kline_staging,
    fetch_funding_history,
    fetch_mark_price_1m_bars,
)
from smc_e2e.governance import GovernanceViolation, research_cutoff_ms

START = 1_640_044_800_000  # 2021-12-21 00:00 UTC
STEP = 60_000


def test_mark_1m_mock_and_holdout_guard(tmp_path):
    def transport(path, params):
        assert path == "/v5/market/mark-price-kline"
        s, e = int(params["start"]), int(params["end"])
        rows = []
        t = s
        while t <= e:
            rows.append([str(t), "100", "101", "99", "100.5"])
            t += STEP
        return {"retCode": 0, "result": {"list": list(reversed(rows))}}

    rep = fetch_mark_price_1m_bars("BTCUSDT", START, START + 5 * STEP, tmp_path, transport=transport)
    assert rep["rows"] == 5 and rep["ok"] is True and rep["gap_count"] == 0
    cutoff = research_cutoff_ms()
    with pytest.raises(GovernanceViolation):
        fetch_mark_price_1m_bars("BTCUSDT", cutoff - STEP, cutoff + STEP, tmp_path, transport=transport)


def test_mark_1m_vendor_envelope_anomaly_preserved(tmp_path):
    # One vendor bar (BNBUSDT 2022-05 shape): open > high. Mark close is
    # authoritative, so the raw row is preserved and audited, not rejected.
    def transport(path, params):
        s, e = int(params["start"]), int(params["end"])
        rows = []
        t = s
        while t <= e:
            if t == s + 2 * STEP:
                rows.append([str(t), "303.56", "303.50", "303.12", "303.49"])
            else:
                rows.append([str(t), "100", "101", "99", "100.5"])
            t += STEP
        return {"retCode": 0, "result": {"list": list(reversed(rows))}}

    rep = fetch_mark_price_1m_bars("BNBUSDT", START, START + 5 * STEP, tmp_path, transport=transport)
    assert rep["rows"] == 5 and rep["ok"] is True
    assert rep["ohlc_violations"] == 1
    assert "mark OHLC" in rep["note"]


def test_funding_mock_and_holdout_guard(tmp_path):
    def transport(path, params):
        assert path == "/v5/market/funding/history"
        s = int(params["startTime"])
        # two 8h settlements inside the 30-day window
        rows = [
            {"fundingRateTimestamp": str(s + 8 * 3_600_000), "fundingRate": "0.0001"},
            {"fundingRateTimestamp": str(s), "fundingRate": "0.0002"},
        ]
        return {"retCode": 0, "result": {"list": rows}}

    end = START + 30 * 86_400_000
    rep = fetch_funding_history("BTCUSDT", START, end, tmp_path, transport=transport, sleep_s=0.0)
    assert rep["rows"] >= 2 and rep["interval_hours"] == 8 and rep["ok"] is True
    cutoff = research_cutoff_ms()
    with pytest.raises(GovernanceViolation):
        fetch_funding_history("BTCUSDT", cutoff - 3_600_000, cutoff + 3_600_000, tmp_path, transport=transport, sleep_s=0.0)


def test_backfill_1m_month_part_mock(tmp_path):
    def transport(path, params):
        assert path == "/v5/market/kline"
        s, e = int(params["start"]), int(params["end"])
        # Bybit kline returns (start, end] descending, capped at limit
        t = s + STEP
        rows = []
        while t <= e:
            rows.append([str(t), "100", "101", "99", "100.5", "10", "1005"])
            t += STEP
        rows = rows[-int(params["limit"]):]
        return {"retCode": 0, "result": {"list": list(reversed(rows))}}

    out_root = tmp_path / "bybit_1m"
    rep = backfill_kline_staging("1m", "BTCUSDT", START, START + 1440 * STEP, out_root, transport=transport)
    assert rep["rows"] == 1440 and rep["ok"] is True and rep["requested_coverage_ok"] is True
    assert (out_root / "BTCUSDT" / "1m" / "BTCUSDT_1m.parquet").exists()
    assert (out_root / "BTCUSDT" / "1m" / "_parts" / "BTCUSDT_1m_2021-12.parquet").exists()
