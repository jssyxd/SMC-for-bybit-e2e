"""Unit tests for monthly slice export + Kaggle notebook generation (no network)."""
from __future__ import annotations

import json

import pandas as pd

from smc_e2e.export_slices import export_walkforward_slices


def _write_json(path, obj):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj) + "\n", encoding="utf-8")


def test_export_walkforward_slices_without_model(tmp_path):
    run = tmp_path / "run"
    run.mkdir()
    _write_json(run / "config.json", {
        "config_hash": "cfg123",
        "config": {
            "strategy": {"u_max": 0.3, "c_max": 0.3, "tp1_r": 1.5, "tp2_r": 2.0, "tp1_fraction": 0.3,
                         "tp1_fallback": True, "sl_atr_mult": 1.5, "entry_offset_atr": 0.2,
                         "max_belief_min": 0.5, "max_pending_bars": 3},
            "model": {"type": "lightgbm_meta_label", "num_leaves": 15, "max_depth": 4,
                      "learning_rate": 0.05, "n_estimators": 150, "min_child_samples": 50,
                      "subsample": 0.8, "colsample_bytree": 0.8, "reg_lambda": 1.0, "seed": 0,
                      "threshold_grid": [0.4, 0.5, 0.6], "min_val_trades": 20, "threshold_metric": "net_expectancy"},
            "risk": {"risk_pct": 0.01, "leverage": 3.0, "max_concurrent_positions": 3,
                     "max_loss_streak": 3, "cooldown_bars": 48, "initial_equity": 100000.0},
            "walkforward": {"train_months": 18, "val_months": 3, "test_months": 1, "step_months": 1,
                            "purge_bars": 4, "embargo_bars": 4},
            "selection_validation": {"exclude_recent_days": 2},
        },
    })
    # test month starts 2024-01-01; selection cutoff = T - 2 days
    test_start = 1704067200000
    cutoff = test_start - 2 * 86400000
    folds = pd.DataFrame([{
        "index": 0, "label": "2024-01..2024-01", "partial": False,
        "train_start_utc": "2022-04-01T00:00:00+00:00",
        "train_end_utc": "2023-10-01T00:00:00+00:00",
        "val_start_utc": "2023-10-01T00:00:00+00:00",
        "val_end_utc": "2024-01-01T00:00:00+00:00",
        "test_start_utc": "2024-01-01T00:00:00+00:00",
        "test_end_utc": "2024-02-01T00:00:00+00:00",
        "status": "ok", "threshold": 0.55, "val_trades": 25, "val_win_rate": 0.44,
        "val_net_expectancy": 0.12, "val_sufficient": True, "gate_u_max": 0.25, "gate_c_max": 0.3,
        "gate_selection_mode": "monthly_nested_is_oos", "gate_selection_reason": "selected",
        "gate_selection_objective": -0.01, "gate_selection_trades": 50, "gate_selection_is_trades": 40,
        "gate_selection_oos_trades": 10, "gate_dsr": 0.01, "gate_pbo": 0.2,
        "gate_window3_full_coverage": True, "n_train": 1000, "n_val": 100, "n_test_candidates": 10,
    }])
    folds.to_csv(run / "folds.csv", index=False)
    monthly = pd.DataFrame([
        {"arm": "B0", "fold": 0, "slice_month": "2024-01", "trades": 2, "wins": 1, "win_rate": 0.5,
         "net_pnl": 10.0, "net_expectancy": 5.0, "max_drawdown": 2.0, "max_drawdown_pct": 0.02},
        {"arm": "B1", "fold": 0, "slice_month": "2024-01", "trades": 1, "wins": 1, "win_rate": 1.0,
         "net_pnl": 7.0, "net_expectancy": 7.0, "max_drawdown": 0.0, "max_drawdown_pct": 0.0},
    ])
    monthly.to_csv(run / "monthly_slices.csv", index=False)
    _write_json(run / "selection_validation.json", {
        "method": "monthly_weighted_lookback_nested_is_oos",
        "exclude_recent_days": 2,
        "windows": [{"name": "window1", "weight": 1.0}],
        "folds": [{
            "fold": 0, "is_weight_sum": 200.0, "oos_weight_sum": 100.0,
            "n_is_rows": 40, "n_oos_rows": 10,
            "nested_oos": {"trades": 10, "win_rate": 0.4, "net_expectancy": 0.05, "net_pnl": 0.5,
                           "net_lcb": -0.1, "max_drawdown_pct": 0.03, "n_oos_months": 4},
            "window_stats": {"selection_cutoff_ms": cutoff, "window3_full_coverage": True},
        }],
        "aggregate_outer_dsr": {"dsr": 0.1}, "aggregate_outer_pbo": {"pbo": 0.2},
    })
    cols = ["fold", "symbol", "direction", "signal_ts_ms", "entry_ts_ms", "exit_ts_ms", "entry_px",
            "qty_total", "sl", "tp1", "tp2", "sl_dist", "atr_signal", "score", "u", "c", "gross_pnl",
            "fees", "funding", "net_pnl", "r_net", "win", "outcome", "legs", "holding_bars",
            "params_hash", "boundary_close", "funding_complete"]
    pd.DataFrame([
        [0, "BTCUSDT", "long", 1, 2, 3, 100.0, 1.0, 99.0, 101.0, 102.0, 1.0, 0.5, 80.0, 0.2, 0.2,
         5.0, 1.0, 0.0, 4.0, 0.4, True, "TP1", "TP1", 2, "h", False, True],
        [0, "ETHUSDT", "short", 4, 5, 6, 10.0, 1.0, 11.0, 9.0, 8.0, 1.0, 0.5, 80.0, 0.2, 0.2,
         2.0, 1.0, 0.0, 1.0, 0.1, True, "TP2", "TP2", 2, "h", False, True],
    ], columns=cols).to_csv(run / "trades_b0.csv", index=False)
    pd.DataFrame([
        [0, "BTCUSDT", "long", 1, 2, 3, 100.0, 1.0, 99.0, 101.0, 102.0, 1.0, 0.5, 80.0, 0.2, 0.2,
         5.0, 1.0, 0.0, 4.0, 0.4, True, "TP1", "TP1", 2, "h", False, True],
    ], columns=cols).to_csv(run / "trades_b1.csv", index=False)

    res = export_walkforward_slices(run)
    out = run / "slices"
    assert res["n_slices"] == 1 and res["lookahead_ok"] is True
    assert res["n_b0_trades"] == 2 and res["n_b1_trades"] == 1
    for name in ("slice_params.csv", "slice_params.json", "model_weights_summary.csv",
                 "model_feature_importance.csv", "lookahead_audit.csv", "slice_manifest.json",
                 "all_trades_b0.csv", "all_trades_b1.csv"):
        assert (out / name).exists(), name
    p = pd.read_csv(out / "slice_params.csv")
    assert len(p) == 1 and p.iloc[0]["gate_u_max"] == 0.25 and p.iloc[0]["model_threshold"] == 0.55
    assert p.iloc[0]["b0_trades"] == 2 and p.iloc[0]["b1_trades"] == 1
    assert len(pd.read_csv(out / "fold_00" / "trades_b0.csv")) == 2
    assert len(pd.read_csv(out / "fold_00" / "trades_b1.csv")) == 1
    audit = pd.read_csv(out / "lookahead_audit.csv")
    assert bool(audit.iloc[0]["no_lookahead"]) is True
    assert (out / "fold_00" / "model_params.json").exists()
    nb_path = run / "walkforward_slices_kaggle.ipynb"
    assert nb_path.exists()
    nb = json.loads(nb_path.read_text(encoding="utf-8"))
    assert nb["nbformat"] == 4 and len(nb["cells"]) >= 5
    code_cells = [c for c in nb["cells"] if c["cell_type"] == "code"]
    for c in code_cells:
        compile("".join(c["source"]), "notebook-cell", "exec")
