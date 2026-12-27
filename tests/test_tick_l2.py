"""Unit tests for Bybit trade-tick and L2 orderbook archive backfill (no network)."""
from __future__ import annotations

import gzip
import io
import json
import zipfile

import pandas as pd
import pyarrow.parquet as pq
import pytest

from smc_e2e.data.bybit_tick_l2 import (
    backfill_l2_day,
    backfill_l2_raw_day,
    backfill_tick_l2,
    backfill_trade_day,
    build_tick_l2_manifest,
    parse_orderbook_archive_bytes,
    parse_trade_archive_bytes,
)
from smc_e2e.governance import GovernanceViolation, research_cutoff_ms

DAY = "2024-01-01"


def _trade_gz() -> bytes:
    csv_text = (
        "timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional\n"
        "1704067200.500,BTCUSDT,Sell,0.02,46199.0,MinusTick,b,923.98,0.02,923.98\n"
        "1704067200.100,BTCUSDT,Buy,0.01,46200.5,PlusTick,a,462.0,0.01,462.0\n"
    )
    return gzip.compress(csv_text.encode("utf-8"))


def _l2_zip(events: list[dict] | None = None) -> bytes:
    if events is None:
        events = [
            {
                "topic": "orderbook.500.BTCUSDT", "type": "snapshot", "ts": 1704067200000, "cts": 1704067200000,
                "data": {
                    "s": "BTCUSDT", "u": 1, "seq": 10,
                    "b": [["100.0", "1.0"], ["99.9", "2.0"]],
                    "a": [["100.1", "1.5"], ["100.2", "2.0"]],
                },
            },
            {
                "topic": "orderbook.500.BTCUSDT", "type": "delta", "ts": 1704067200100, "cts": 1704067200101,
                "data": {
                    "s": "BTCUSDT", "u": 2, "seq": 11,
                    "b": [["100.0", "1.5"], ["99.8", "1.0"]],
                    "a": [["100.1", "0.0"]],
                },
            },
        ]
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("2024-01-01_BTCUSDT_ob500.data", "\n".join(json.dumps(e) for e in events) + "\n")
    return buf.getvalue()


def test_fast_trade_file_parser_matches_reference(tmp_path):
    from smc_e2e.data.bybit_tick_l2 import _parse_trade_archive_file_fast
    p = tmp_path / "trades.csv.gz"
    p.write_bytes(_trade_gz())
    ref_df, ref_meta = parse_trade_archive_bytes(_trade_gz(), "BTCUSDT", DAY)
    fast_tbl, fast_meta = _parse_trade_archive_file_fast(p, "BTCUSDT", DAY)
    fast_df = fast_tbl.to_pandas()
    assert fast_df["exec_id"].tolist() == ref_df["exec_id"].tolist()
    assert fast_df["ts_ms"].tolist() == ref_df["ts_ms"].tolist()
    assert fast_df["price"].tolist() == ref_df["price"].tolist()
    assert fast_df["size"].tolist() == ref_df["size"].tolist()
    assert fast_meta["out_of_range_rows"] == ref_meta["out_of_range_rows"]
    assert fast_meta["nonfinite_rows"] == ref_meta["nonfinite_rows"]
    with pytest.raises(GovernanceViolation):
        _parse_trade_archive_file_fast(p, "BTCUSDT", "2026-12-25")


def test_fast_trade_parser_drops_exact_vendor_duplicate(tmp_path):
    from smc_e2e.data.bybit_tick_l2 import _parse_trade_archive_file_fast
    csv_text = (
        "timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional\n"
        "1704067200.100,BTCUSDT,Buy,0.01,46200.5,PlusTick,a,462.0,0.01,462.0\n"
        "1704067200.100,BTCUSDT,Buy,0.01,46200.5,PlusTick,a,462.0,0.01,462.0\n"
        "1704067200.500,BTCUSDT,Sell,0.02,46199.0,MinusTick,b,923.98,0.02,923.98\n"
    )
    p = tmp_path / "dup.csv.gz"
    p.write_bytes(gzip.compress(csv_text.encode("utf-8")))
    tbl, meta = _parse_trade_archive_file_fast(p, "BTCUSDT", DAY)
    assert tbl.num_rows == 2
    assert meta["raw_duplicate_exec_ids"] == 1 and meta["duplicate_exec_ids_dropped"] == 1


def test_parse_trade_archive_and_holdout(tmp_path):
    raw = _trade_gz()
    df, meta = parse_trade_archive_bytes(raw, "BTCUSDT", DAY)
    assert len(df) == 2 and meta["out_of_range_rows"] == 0
    assert df["exec_id"].tolist() == ["a", "b"]
    assert df["ts_ms"].tolist() == [1704067200100, 1704067200500]
    rep = backfill_trade_day("BTCUSDT", DAY, tmp_path, raw_bytes=raw)
    assert rep["ok"] is True and rep["rows"] == 2 and rep["date"] == DAY
    assert (tmp_path / "BTCUSDT" / "archive" / "BTCUSDT_2024-01-01_trades.parquet").exists()

    with pytest.raises(GovernanceViolation):
        backfill_trade_day("BTCUSDT", "2026-12-25", tmp_path, raw_bytes=raw)
    with pytest.raises(GovernanceViolation):
        parse_trade_archive_bytes(raw, "BTCUSDT", "2026-12-25")


def test_parse_l2_archive_actions_and_holdout(tmp_path):
    raw = _l2_zip()
    out = tmp_path / "BTCUSDT" / "archive" / "BTCUSDT_2024-01-01_l2.parquet"
    meta = parse_orderbook_archive_bytes(raw, "BTCUSDT", DAY, out, depth=500)
    assert meta["rows"] == 7 and meta["events"] == 2 and meta["snapshots"] == 1
    df = pq.read_table(out).to_pandas()
    assert df["is_snapshot"].sum() == 4
    assert set(df.loc[df["is_snapshot"] == 1, "action"]) == {"ADD"}
    delta = df.loc[df["is_snapshot"] == 0]
    assert len(delta) == 3
    assert set(delta["action"]) == {"UPDATE", "ADD", "DELETE"}
    # 100.0 bid updated, 99.8 bid added, 100.1 ask deleted (size 0)
    upd = delta.loc[delta["action"] == "UPDATE"].iloc[0]
    assert upd["side"] == 0 and upd["price"] == 100.0 and upd["size"] == 1.5
    dele = delta.loc[delta["action"] == "DELETE"].iloc[0]
    assert dele["side"] == 1 and dele["price"] == 100.1 and dele["size"] == 0.0
    rep = backfill_l2_day("BTCUSDT", DAY, tmp_path, raw_bytes=raw, depth=500)
    assert rep["ok"] is True and rep["rows"] == 7 and rep["depth"] == 500
    assert rep["actions"] == {"ADD": 5, "UPDATE": 1, "DELETE": 1}
    assert rep["depth_snapshots"] == 1 and rep["depth_levels"] == 20
    dp = tmp_path / "BTCUSDT" / "archive" / "BTCUSDT_2024-01-01_l2_depth20_1000ms.parquet"
    assert dp.exists()
    depth_df = pq.read_table(dp).to_pandas()
    assert len(depth_df) == 1
    assert list(depth_df.iloc[0]["bid_prices"]) == [100.0, 99.9]
    assert list(depth_df.iloc[0]["ask_prices"]) == [100.1, 100.2]
    with pytest.raises(GovernanceViolation):
        backfill_l2_day("BTCUSDT", "2026-12-25", tmp_path, raw_bytes=raw, depth=500)
    # event timestamp at/after sealed cutoff is refused even for date 2026-12-24
    cutoff = research_cutoff_ms()
    bad = _l2_zip([{
        "topic": "orderbook.500.BTCUSDT", "type": "snapshot", "ts": cutoff, "cts": cutoff,
        "data": {"s": "BTCUSDT", "u": 1, "seq": 1, "b": [["100.0", "1.0"]], "a": [["100.1", "1.0"]]},
    }])
    with pytest.raises(GovernanceViolation):
        parse_orderbook_archive_bytes(bad, "BTCUSDT", "2026-12-24", tmp_path / "bad.parquet", depth=500)


def test_backfill_l2_raw_only_and_manifest(tmp_path):
    raw = _l2_zip()
    l_root = tmp_path / "bybit_l2"
    rep = backfill_l2_raw_day("BTCUSDT", DAY, l_root, raw_bytes=raw, depth=500)
    assert rep["ok"] is True and rep["raw_only"] is True and rep["depth"] == 500
    z = l_root / "BTCUSDT" / "archive" / "BTCUSDT_2024-01-01_ob500.data.zip"
    assert z.exists() and z.stat().st_size == len(raw)
    assert rep["zip_member"] == "2024-01-01_BTCUSDT_ob500.data"
    assert rep["first_event_type"] == "snapshot"
    # resuming raw-only day is idempotent (audit hit)
    again = backfill_l2_raw_day("BTCUSDT", DAY, l_root, raw_bytes=b"not-used")
    assert again["sha256"] == rep["sha256"]
    manifest = build_tick_l2_manifest(tmp_path)
    assert manifest["all_ok"] is True
    assert manifest["counts"]["l2"] == 1 and manifest["counts"]["l2_raw"] == 1
    assert manifest["counts"]["l2_parsed"] == 0
    assert manifest["files"][0]["storage"] == "raw_zip"
    with pytest.raises(GovernanceViolation):
        backfill_l2_raw_day("BTCUSDT", "2026-12-25", l_root, raw_bytes=raw, depth=200)


def test_backfill_tick_l2_manifest(tmp_path):
    # Manifest expects bybit_ticks/... and bybit_l2/... under staging root.
    t_root = tmp_path / "bybit_ticks"
    l_root = tmp_path / "bybit_l2"
    backfill_trade_day("BTCUSDT", DAY, t_root, raw_bytes=_trade_gz())
    backfill_l2_day("BTCUSDT", DAY, l_root, raw_bytes=_l2_zip(), depth=500)
    manifest = build_tick_l2_manifest(tmp_path)
    assert manifest["all_ok"] is True
    assert manifest["counts"]["files"] == 2
    assert manifest["by_kind"] == {"ticks": 1, "l2": 1}
    assert manifest["counts"]["ticks"] == 1 and manifest["counts"]["l2"] == 1

    # mocked backfill pipeline selecting both kinds and resuming an existing day
    res = backfill_tick_l2(
        ["BTCUSDT"], 1704067200000, 1704067200000 + 86400000,
        staging_root=tmp_path, kinds=("ticks", "l2"), workers=1,
    )
    assert res["ok"] is True and res["ticks"]["rows"] == 2 and res["l2"]["rows"] == 7
