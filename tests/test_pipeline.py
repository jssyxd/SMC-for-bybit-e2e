"""End-to-end pipeline smoke tests on a small synthetic Bybit lake."""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pandas as pd

from dataclasses import replace

import pytest

from smc_e2e.config import DataConfig, default_config
from smc_e2e.data.bybit import audit_universe
from smc_e2e.pipeline.e2e import run_baseline_backtest, run_e2e
from tests.conftest import write_lake


@pytest.fixture()
def pipeline_cfg(tmp_path: Path):
    data_root, fund_root = write_lake(tmp_path, n15=12500, seed=11)
    base = default_config()
    wf = replace(base.walkforward, start="2021-12-25", end="2022-04-28",
                 train_months=1, val_months=1, test_months=1, step_months=1,
                 min_train_samples=5, min_val_trades=2, max_folds=1)
    model = replace(base.model, n_estimators=20, num_leaves=7, min_child_samples=5,
                    threshold_grid=(0.3, 0.4, 0.5, 0.6), min_val_trades=2)
    return replace(base, data=DataConfig(root=str(data_root), funding_root=str(fund_root), warmup_bars=120),
                   walkforward=wf, model=model)


def test_audit_on_small_cfg(small_cfg):
    rep = audit_universe(small_cfg)
    assert rep["ok"], rep["errors"]
    assert rep["symbols"] == ["BTCUSDT", "ETHUSDT", "BNBUSDT"]


def test_run_e2e_synthetic_smoke(pipeline_cfg, tmp_path: Path):
    out = tmp_path / "run"
    summary = run_e2e(pipeline_cfg, out_dir=out, max_folds=1)
    assert summary["run_meta"]["symbols"] == ["BTCUSDT", "ETHUSDT", "BNBUSDT"]
    assert summary["run_meta"]["baseline_id"] == "v4_1_frozen"
    assert summary["run_meta"]["tp1_fraction"] == 0.30
    assert summary["run_meta"]["exit_fill_model"] == "v5_tp1_limit_tp2_market_sl_market_tp1_fallback"
    assert summary["gate_tuning"]["enabled"] is True
    assert summary["selection_validation"]["enabled"] is True
    assert summary["data_audit"]["ok"] is True
    for name in (
        "summary.json", "report.md", "folds.csv", "trades_b0.csv", "trades_b1.csv",
        "factor_ic.csv", "data_audit.json", "panel_manifest.json", "config.json",
        "candidate_summary.json", "gate_tuning.csv", "manifest.json",
        "selection_validation.json", "monthly_slices.csv",
        "selection_outer_trial_matrix.csv",
    ):
        assert (out / name).exists(), f"missing artifact {name}"
    assert summary["selection_validation"]["method"] == "monthly_weighted_lookback_nested_is_oos"
    assert len(summary["selection_validation"]["windows"]) == 3
    assert summary["selection_validation"]["windows"][0]["weight"] == 1.0
    assert summary["selection_validation"]["windows"][1]["weight"] == 0.5
    assert summary["selection_validation"]["windows"][2]["weight"] == 0.2
    assert "b0" in summary["monthly_slices"] and summary["monthly_slices"]["b0"]["slices"]
    assert len(summary["folds"]) == 1
    f = summary["folds"][0]
    assert f["val_start_utc"] == f["train_end_utc"]
    assert f["n_train"] >= 0 and f["n_test_candidates"] >= 0
    # B0 metrics must be finite and internally consistent
    b0 = summary["b0"]["metrics"]
    assert b0["trades"] >= 0
    if b0["trades"] > 0:
        assert abs(b0["net_pnl"] - (b0["gross_pnl"] - b0["fees"] - b0["funding"])) < 1e-3
    # verdict can only be REJECT or PASS (never fabricated)
    assert summary["overall_verdict"] in ("REJECT", "PASS", "B0_ONLY")
    if summary.get("b1") and summary["b1"]["verdict"]:
        v = summary["b1"]["verdict"]
        assert v["pass"] == (len(v["failed_checks"]) == 0)
    # manifest verifies
    from smc_e2e.models.registry import verify_directory
    assert verify_directory(out) is True
    # ledger appended next to the run dir
    ledger = out.parent / "ledger.jsonl"
    assert ledger.exists()
    rows = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert rows and rows[-1]["config_hash"] == summary["run_meta"]["config_hash"]


def test_run_e2e_skip_model_and_baseline(pipeline_cfg, tmp_path: Path):
    out = tmp_path / "run_skip"
    summary = run_e2e(pipeline_cfg, out_dir=out, max_folds=1, skip_model=True)
    assert summary["overall_verdict"] == "B0_ONLY"
    assert summary["b1"] is None
    assert (out / "trades_b1.csv").exists()
    # baseline CLI helper runs on a short window
    res = run_baseline_backtest(pipeline_cfg, start="2021-12-25", end="2022-01-10")
    assert "metrics" in res and res["metrics"]["trades"] >= 0


def test_pipeline_fails_closed_on_bad_data(small_cfg, tmp_path: Path):
    # remove one required file -> audit fails -> run_e2e raises
    root = Path(small_cfg.data.root)
    (root / "BNBUSDT" / "15m" / "BNBUSDT_15m.parquet").unlink()
    try:
        run_e2e(small_cfg, out_dir=tmp_path / "bad", max_folds=1)
        raised = False
    except RuntimeError:
        raised = True
    assert raised
