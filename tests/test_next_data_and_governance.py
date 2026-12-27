"""Tests for protected Gatekeeper, locked holdout, and 1m/tick staging."""
from __future__ import annotations

import gzip
import io
import json
import subprocess
from pathlib import Path

import pandas as pd
import pytest
from dataclasses import replace

from smc_e2e.config import DataConfig, default_config
from smc_e2e.data.bybit_next import (
    fetch_1m_bars,
    load_tick_archive_day,
    write_tick_snapshot,
)
from smc_e2e.governance import (
    GATEKEEPER,
    GovernanceViolation,
    research_cutoff_ms,
    assert_research_window,
    build_experiment_spec,
    verify_spec,
)
from smc_e2e.pipeline.e2e import run_e2e
from smc_e2e.types import BAR_MS
from tests.conftest import write_lake

START_MS = 1640044800000  # 2021-12-21 00:00 UTC


def _gk(*args: str) -> tuple[dict, int]:
    proc = subprocess.run([str(GATEKEEPER), *args], capture_output=True, text=True, timeout=120)
    try:
        verdict = json.loads(proc.stdout)
    except Exception:  # noqa: BLE001
        verdict = {"raw_out": proc.stdout, "raw_err": proc.stderr}
    return verdict, proc.returncode


def test_gatekeeper_info_and_policy_protection():
    verdict, rc = _gk("info")
    assert rc == 0, verdict
    assert verdict["schema"] == "smc.governance.info.v1"
    assert verdict["policy_version"] == "v1"
    assert len(verdict["policy_hash"]) == 64
    assert verdict["holdout"]["start"] == "2026-12-25T00:00:00Z"
    assert verdict["holdout"]["end"] == "2027-12-25T00:00:00Z"
    # normal agent (da) writes must be blocked by root-owned immutable files
    gates = Path("/opt/smc-governance/policy/v1/gates.json")
    if gates.exists():
        with pytest.raises(PermissionError):
            gates.open("a").write("\n{}")


def test_holdout_window_and_spec_guard(tmp_path):
    cutoff = research_cutoff_ms()
    assert_research_window(0, cutoff)  # exactly up to holdout start is research-safe
    with pytest.raises(GovernanceViolation):
        assert_research_window(0, cutoff + 1)

    cfg = default_config()
    spec = build_experiment_spec(cfg, tmp_path)
    p = tmp_path / "spec_ok.json"
    p.write_text(json.dumps(spec), encoding="utf-8")
    v = verify_spec(p)
    assert v["pass"] is True

    # research spec reaching into sealed holdout must be rejected
    bad = dict(spec)
    bad["data_end"] = "2026-12-25T00:00:00Z"
    bad["test_end"] = "2026-12-26T00:00:00Z"
    p2 = tmp_path / "spec_bad.json"
    p2.write_text(json.dumps(bad), encoding="utf-8")
    verdict, rc = _gk("verify-spec", "--spec", str(p2))
    assert rc == 1 and not verdict["pass"]
    assert "spec_research_before_holdout" in verdict["failed_checks"]

    # holdout evaluation requires a root-owned unlock file (none exists)
    ev = dict(spec)
    ev.update({
        "mode": "holdout_evaluation",
        "holdout_used": True,
        "holdout_id": "H1_2026-12-25_2027-12-24",
        "test_start": "2026-12-25T00:00:00Z",
        "test_end": "2027-01-25T00:00:00Z",
        "data_start": "2026-12-25T00:00:00Z",
        "data_end": "2027-01-25T00:00:00Z",
    })
    p3 = tmp_path / "spec_holdout.json"
    p3.write_text(json.dumps(ev), encoding="utf-8")
    verdict3, rc3 = _gk("verify-spec", "--spec", str(p3))
    assert rc3 == 1 and "holdout_unlock_present" in verdict3["failed_checks"]


def test_gatekeeper_verifies_synthetic_run_and_catches_tamper(tmp_path):
    data_root, fund_root = write_lake(tmp_path, n15=12500, seed=11)
    base = default_config()
    wf = replace(base.walkforward, start="2021-12-25", end="2022-04-28",
                 train_months=1, val_months=1, test_months=1, step_months=1,
                 min_train_samples=5, min_val_trades=2, max_folds=1)
    model = replace(base.model, n_estimators=20, num_leaves=7, min_child_samples=5,
                    threshold_grid=(0.3, 0.4, 0.5, 0.6), min_val_trades=2)
    cfg = replace(base, data=DataConfig(root=str(data_root), funding_root=str(fund_root), warmup_bars=120),
                  walkforward=wf, model=model)
    out = tmp_path / "run"
    run_e2e(cfg, out_dir=out, max_folds=1, skip_model=True)
    verdict = json.loads((out / "governance_verdict.json").read_text(encoding="utf-8"))
    assert verdict["pass"] is True, verdict.get("failed_checks")
    assert (out / "experiment_spec.json").exists()
    # clean re-verify via standalone Gatekeeper passes
    v0, rc0 = _gk("verify-run", "--run-dir", str(out), "--spec", str(out / "experiment_spec.json"))
    assert rc0 == 0 and v0["pass"]

    # tamper cost in config.json -> protected policy mismatch + manifest mismatch
    cfg_path = out / "config.json"
    cfg_obj = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg_obj["config"]["costs"]["taker_fee_rate"] = 0.0
    cfg_path.write_text(json.dumps(cfg_obj), encoding="utf-8")
    v1, rc1 = _gk("verify-run", "--run-dir", str(out))
    assert rc1 == 1 and not v1["pass"]
    assert "config_costs_match_policy" in v1["failed_checks"]
    assert "manifest_verified" in v1["failed_checks"]


def test_fetch_1m_guard_and_mock_download(tmp_path):
    def fake_transport(path, params):
        assert path == "/v5/market/kline"
        start, end = int(params["start"]), int(params["end"])
        rows = []
        ts = start
        while ts < end:
            rows.append([str(ts), "100", "101", "99", "100.5", "10", "1005"])
            ts += 60_000
        return {"retCode": 0, "result": {"list": list(reversed(rows))}}

    out_root = tmp_path / "1m"
    rep = fetch_1m_bars("BTCUSDT", START_MS, START_MS + 3 * 60_000, out_root, transport=fake_transport)
    assert rep["rows"] == 3 and rep["ok"]
    assert (out_root / "BTCUSDT" / "1m" / "BTCUSDT_1m.parquet").exists()
    assert (out_root / "BTCUSDT" / "1m" / "BTCUSDT_1m.audit.json").exists()
    # reaching holdout is refused before any network call
    cutoff = research_cutoff_ms()
    with pytest.raises(GovernanceViolation):
        fetch_1m_bars("BTCUSDT", cutoff - 60_000, cutoff + 60_000, out_root, transport=fake_transport)


def test_tick_snapshot_and_archive_guard(tmp_path):
    old_ts = START_MS
    df = pd.DataFrame([{
        "exec_id": "e1", "symbol": "BTCUSDT", "price": 100.0, "size": 0.1,
        "side": "Buy", "ts_ms": old_ts, "is_block_trade": False, "is_rpi_trade": False, "seq": 1,
    }])
    rep = write_tick_snapshot("BTCUSDT", tmp_path / "ticks", df=df)
    assert rep["ok"] is True
    # a holdout-period snapshot must be refused
    bad = df.copy()
    bad["ts_ms"] = research_cutoff_ms()
    with pytest.raises(GovernanceViolation):
        write_tick_snapshot("BTCUSDT", tmp_path / "ticks", df=bad)

    csv_text = (
        "timestamp,symbol,side,size,price,tickDirection,trdMatchID,grossValue,homeNotional,foreignNotional\n"
        "1640995200.123,BTCUSDT,Buy,0.01,46200.5,PlusTick,abc,462.0,0.01,462.0\n"
        "1640995201.500,BTCUSDT,Sell,0.02,46199.0,MinusTick,abd,923.98,0.02,923.98\n"
    )
    raw = gzip.compress(csv_text.encode("utf-8"))
    rep2 = load_tick_archive_day("BTCUSDT", "2022-01-01", tmp_path / "ticks", raw_bytes=raw)
    assert rep2["rows"] == 2 and rep2["ok"] is True
    with pytest.raises(GovernanceViolation):
        load_tick_archive_day("BTCUSDT", "2026-12-25", tmp_path / "ticks", raw_bytes=raw)
