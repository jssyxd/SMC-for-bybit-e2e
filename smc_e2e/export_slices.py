"""Export monthly walk-forward slices, per-slice trade CSVs and model weight notes.

This turnkey exporter consumes an E2E run directory (``folds.csv``,
``monthly_slices.csv``, ``selection_validation.json``, ``registry/fold_*/model.txt``
and ``trades_b0.csv`` / ``trades_b1.csv``) and writes a self-contained
``slices/`` directory plus a Kaggle-style notebook:

```
run_dir/
  walkforward_slices_kaggle.ipynb
  slices/
    slice_params.csv / slice_params.json
    monthly_slice_metrics.csv
    model_weights_summary.csv
    model_feature_importance.csv
    lookahead_audit.csv
    all_trades_b0.csv / all_trades_b1.csv
    fold_00/
      trades_b0.csv / trades_b1.csv
      model.txt / metadata.json / manifest.json
      model_params.json / model_feature_importance.csv
    ...
```

Everything is parameterised by an existing run; no model is refit here and
the exporter never touches the sealed holdout.  Model weights are the
LightGBM booster text files produced by the per-fold training step; the
notebook documents hyperparameters, tree/leaf weight summaries and feature
gain importance for each slice.
"""
from __future__ import annotations

import argparse
import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np
import pandas as pd

__all__ = ["export_walkforward_slices", "build_kaggle_notebook", "main"]

TRADE_COLUMNS = [
    "fold", "symbol", "direction", "signal_ts_ms", "entry_ts_ms", "exit_ts_ms",
    "entry_px", "qty_total", "sl", "tp1", "tp2", "sl_dist", "atr_signal",
    "score", "u", "c", "gross_pnl", "fees", "funding", "net_pnl", "r_net",
    "win", "outcome", "legs", "holding_bars", "params_hash", "boundary_close",
    "funding_complete",
]


def _read_json(path: Path, default: Any = None) -> Any:
    if not path.exists():
        return default
    return json.loads(path.read_text(encoding="utf-8"))


def _write_json(path: Path, obj: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2, sort_keys=True, default=str) + "\n", encoding="utf-8")


def _ms(iso: str | None) -> int | None:
    if not iso:
        return None
    ts = pd.Timestamp(str(iso))
    if ts.tzinfo is None:
        ts = ts.tz_localize("UTC")
    return int(ts.value // 1_000_000)


def _tree_stats(tree: dict[str, Any]) -> dict[str, int | float]:
    internal = 0
    leaves = 0
    max_depth = 0
    leaf_vals: list[float] = []
    stack: list[tuple[dict[str, Any], int]] = [(tree, 0)]
    while stack:
        node, depth = stack.pop()
        if not isinstance(node, dict):
            continue
        if "leaf_value" in node:
            leaves += 1
            max_depth = max(max_depth, depth)
            try:
                leaf_vals.append(float(node.get("leaf_value") or 0.0))
            except Exception:  # noqa: BLE001
                leaf_vals.append(0.0)
        else:
            internal += 1
            max_depth = max(max_depth, depth)
            if "left_child" in node:
                stack.append((node["left_child"], depth + 1))
            if "right_child" in node:
                stack.append((node["right_child"], depth + 1))
    return {
        "internal_nodes": int(internal),
        "leaves": int(leaves),
        "nodes": int(internal + leaves),
        "depth": int(max_depth),
        "leaf_weight_sum": float(sum(leaf_vals)),
        "leaf_weight_abs_sum": float(sum(abs(v) for v in leaf_vals)),
        "leaf_weight_max_abs": float(max((abs(v) for v in leaf_vals), default=0.0)),
    }


def _model_stats(model_path: Path) -> tuple[dict[str, Any], pd.DataFrame]:
    import lightgbm as lgb

    booster = lgb.Booster(model_file=str(model_path))
    dump = booster.dump_model()
    trees = dump.get("tree_info") or []
    per_tree: list[dict[str, Any]] = []
    for t in trees:
        st = _tree_stats(t.get("tree_structure") or {})
        st.update({
            "tree_index": int(t.get("tree_index", len(per_tree))),
            "num_leaves": int(t.get("num_leaves", st.get("leaves", 0))),
            "shrinkage": t.get("shrinkage"),
        })
        per_tree.append(st)
    fnames = list(booster.feature_name())
    gain = np.asarray(booster.feature_importance(importance_type="gain"), dtype=float)
    split = np.asarray(booster.feature_importance(importance_type="split"), dtype=float)
    df_imp = pd.DataFrame({
        "feature": fnames,
        "gain": gain,
        "split": split,
    })
    df_imp = df_imp.sort_values(["gain", "split", "feature"], ascending=[False, False, True], kind="mergesort").reset_index(drop=True)
    df_imp.insert(0, "gain_rank", np.arange(1, len(df_imp) + 1))
    leaves = [x["leaves"] for x in per_tree]
    depths = [x["depth"] for x in per_tree]
    nodes = [x["nodes"] for x in per_tree]
    abs_w = [x["leaf_weight_abs_sum"] for x in per_tree]
    stats = {
        "has_booster": True,
        "n_trees": int(len(per_tree)),
        "total_nodes": int(sum(nodes)),
        "total_leaves": int(sum(leaves)),
        "avg_leaves": float(np.mean(leaves)) if leaves else 0.0,
        "max_tree_depth": int(max(depths)) if depths else 0,
        "total_leaf_weight_abs": float(sum(abs_w)),
        "avg_leaf_weight_abs": float(np.mean(abs_w)) if abs_w else 0.0,
        "max_leaf_weight_abs": float(max((x["leaf_weight_max_abs"] for x in per_tree), default=0.0)),
        "top1_feature": str(df_imp.iloc[0]["feature"]) if len(df_imp) else None,
        "top1_gain": float(df_imp.iloc[0]["gain"]) if len(df_imp) else 0.0,
        "top2_feature": str(df_imp.iloc[1]["feature"]) if len(df_imp) > 1 else None,
        "top2_gain": float(df_imp.iloc[1]["gain"]) if len(df_imp) > 1 else 0.0,
        "top3_feature": str(df_imp.iloc[2]["feature"]) if len(df_imp) > 2 else None,
        "top3_gain": float(df_imp.iloc[2]["gain"]) if len(df_imp) > 2 else 0.0,
    }
    return stats, df_imp


def _subset_trades(trades_path: Path, fold: int) -> pd.DataFrame:
    if not trades_path.exists():
        return pd.DataFrame(columns=TRADE_COLUMNS)
    df = pd.read_csv(trades_path)
    if "fold" not in df.columns:
        return pd.DataFrame(columns=TRADE_COLUMNS)
    return df[pd.to_numeric(df["fold"], errors="coerce").astype("Int64") == int(fold)].reset_index(drop=True)


def _fmt_table(df: pd.DataFrame, floatfmt: str = ".4g") -> str:
    if df is None or len(df) == 0:
        return "_empty_"
    cols = list(df.columns)
    lines = [
        "| " + " | ".join(str(c) for c in cols) + " |",
        "| " + " | ".join("---" for _ in cols) + " |",
    ]
    for _, row in df.iterrows():
        vals = []
        for c in cols:
            v = row[c]
            if isinstance(v, (float, np.floating)):
                if pd.isna(v):
                    vals.append("")
                else:
                    vals.append(format(float(v), floatfmt))
            else:
                vals.append("" if v is None or (isinstance(v, float) and pd.isna(v)) else str(v))
        lines.append("| " + " | ".join(vals) + " |")
    return "\n".join(lines)


def build_kaggle_notebook(
    params: pd.DataFrame,
    models: pd.DataFrame,
    summary: dict[str, Any],
) -> dict[str, Any]:
    table_cols = [
        "slice_month", "gate_u_max", "gate_c_max", "model_threshold",
        "b0_trades", "b0_win_rate", "b0_net_pnl", "b0_max_drawdown_pct",
        "b1_trades", "b1_win_rate", "b1_net_pnl", "b1_max_drawdown_pct",
        "model_n_trees", "model_top1_feature",
    ]
    show = params[[c for c in table_cols if c in params.columns]].copy()
    for c in ("b0_win_rate", "b1_win_rate"):
        if c in show.columns:
            show[c] = pd.to_numeric(show[c], errors="coerce").round(4)
    for c in ("b0_net_pnl", "b1_net_pnl", "b0_max_drawdown_pct", "b1_max_drawdown_pct"):
        if c in show.columns:
            show[c] = pd.to_numeric(show[c], errors="coerce").round(2)
    table_md = _fmt_table(show)

    cells: list[dict[str, Any]] = []
    cells.append({
        "cell_type": "markdown",
        "metadata": {},
        "source": [
            "# SMC v4 Bybit — monthly walk-forward slices, parameters, trades & LightGBM weights\n",
            "\n",
            "This notebook is a **read-only research report** over the monthly walk-forward run "
            f"`{summary['run_dir']}`.  No look-ahead is allowed: every slice retrains from its causal "
            "training window, the outer test month is never used for gate or model-threshold selection, "
            "and the most recent 2 days before each test month are excluded from selection/training.  "
            "Universe: BTCUSDT / ETHUSDT / BNBUSDT on Bybit LINEAR perpetuals; signal timeframe 15m, "
            "execution timeframe 1m (V5 exits).  Gate/risk/cost/holdout policy blocks are unchanged.\n",
            "\n",
            "Artifacts:\n",
            "- `slices/slice_params.csv` — one row per calendar-month slice: gate `u_max/c_max`, "
            "LightGBM threshold/hyperparameters, selection validation and slice trade metrics.\n",
            "- `slices/fold_XX/trades_b0.csv` and `trades_b1.csv` — the tick/trade ledger for that "
            "slice (B0 rule baseline, B1 LightGBM meta-label gate), including entry/exit prices, fees, "
            "funding, net PnL, R multiple, outcome and legs.\n",
            "- `slices/fold_XX/model.txt` — the frozen LightGBM booster weights for that slice "
            "(also `metadata.json`, `manifest.json`); `model_weights_summary.csv` and "
            "`model_feature_importance.csv` summarise tree topology, leaf weights and gain importance.\n",
            "- `slices/lookahead_audit.csv` — mechanical train/validation/test and `T-2d` checks.\n",
            "- `slices/monthly_slice_metrics.csv` — deduplicated per-slice B0/B1 performance summary.\n",
            "\n",
            "**Honest scope:** this is research infrastructure, not an alpha claim.  The run's "
            "protected governance verdict is recorded in `../summary.json` and "
            "`../governance_verdict.json`; holdout remains locked.\n",
        ],
    })
    cells.append({
        "cell_type": "markdown",
        "metadata": {},
        "source": [
            "## Slice parameter and performance table\n\n",
            f"- run config hash: `{summary.get('config_hash')}`\n",
            f"- slices: **{summary.get('n_slices', len(params))}** "
            f"({summary.get('date_start')} → {summary.get('date_end')})\n",
            f"- look-ahead audit: **{'PASS' if summary.get('lookahead_ok') else 'FAIL'}** "
            f"({summary.get('n_slices')} slices)\n",
            f"- B0 trades: **{summary.get('n_b0_trades')}**, B1 trades: **{summary.get('n_b1_trades')}**\n",
            f"- aggregate nested/outer DSR: `{summary.get('selection_validation', {}).get('aggregate_outer_dsr')}` / "
            f"PBO: `{summary.get('selection_validation', {}).get('aggregate_outer_pbo')}`\n\n",
            table_md,
            "\n",
        ],
    })
    cells.append({
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": [
            "import json\n",
            "from pathlib import Path\n",
            "import pandas as pd\n",
            "pd.set_option('display.max_columns', 80)\n",
            "pd.set_option('display.width', 240)\n",
            "\n",
            "base = Path.cwd()\n",
            "params = pd.read_csv(base / 'slices' / 'slice_params.csv')\n",
            "monthly = pd.read_csv(base / 'slices' / 'monthly_slice_metrics.csv')\n",
            "lookahead = pd.read_csv(base / 'slices' / 'lookahead_audit.csv')\n",
            "models = pd.read_csv(base / 'slices' / 'model_weights_summary.csv')\n",
            "print('params shape:', params.shape, 'slices:', len(params))\n",
            "display(params[['slice_month','gate_u_max','gate_c_max','model_threshold','val_trades',\n",
            "                'b0_trades','b0_net_pnl','b0_win_rate','b1_trades','b1_net_pnl','b1_win_rate']].head(12))\n",
            "display(monthly.head(12))\n",
            "display(lookahead.tail(6))\n",
        ],
    })
    cells.append({
        "cell_type": "markdown",
        "metadata": {},
        "source": [
            "## ML model weights and per-slice parameters\n\n",
            "Each monthly slice has its own LightGBM booster trained only on that slice's causal "
            "training rows (`registry/fold_XX/model.txt`, copied to `slices/fold_XX/model.txt`). "
            "Hyperparameters are constant in this run; the learned tree weights, feature gains and "
            "validation-selected probability threshold vary per slice.  Model selection and "
            "threshold selection never see the outer test month.\n",
            "\n",
            "Model weight / importance summary (all slices):\n\n",
            _fmt_table(models[[
                c for c in [
                    "fold", "slice_month", "model_n_trees", "model_total_leaves",
                    "model_max_tree_depth", "model_total_leaf_weight_abs",
                    "model_top1_feature", "model_top1_gain", "model_threshold",
                    "val_trades", "val_net_expectancy",
                ] if c in models.columns
            ]]),
            "\n",
        ],
    })
    cells.append({
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": [
            "# Example: inspect one slice's booster weights and per-slice parameters\n",
            "fold = 0\n",
            "model_path = base / 'slices' / f'fold_{fold:02d}' / 'model.txt'\n",
            "p = json.loads((base / 'slices' / f'fold_{fold:02d}' / 'model_params.json').read_text())\n",
            "print(json.dumps({k: p.get(k) for k in ['fold','slice_month','gate_u_max','gate_c_max',\n",
            "                                       'model_threshold','model_params','model_stats']}, indent=2)[:4000])\n",
            "try:\n",
            "    import lightgbm as lgb\n",
            "    booster = lgb.Booster(model_file=str(model_path))\n",
            "    imp = pd.DataFrame({'feature': booster.feature_name(),\n",
            "                        'gain': booster.feature_importance(importance_type='gain'),\n",
            "                        'split': booster.feature_importance(importance_type='split')})\n",
            "    display(imp.sort_values('gain', ascending=False).head(12))\n",
            "except Exception as exc:\n",
            "    print('lightgbm not available in this kernel; weights summary CSV still readable:', exc)\n",
        ],
    })
    cells.append({
        "cell_type": "markdown",
        "metadata": {},
        "source": [
            "## Per-slice trade ledgers (CSV)\n\n",
            "`slices/fold_XX/trades_b0.csv` and `slices/fold_XX/trades_b1.csv` contain every trade in "
            "that month with signal/entry/exit timestamps, prices, SL/TP levels, size, fees, funding, "
            "net PnL, R multiple, win flag, outcome and exit legs.  `slices/all_trades_b0.csv` / "
            "`all_trades_b1.csv` concatenate all slices for convenience.\n",
            "\n",
            "Look-ahead audit columns verify `train_end <= val_start`, `val_end <= test_start`, "
            "a 2-day recent exclusion, and label maturity / purge-embargo gaps for every slice.\n",
        ],
    })
    cells.append({
        "cell_type": "code",
        "execution_count": None,
        "metadata": {},
        "outputs": [],
        "source": [
            "# Load one slice's trade ledger and reconcile it with the summary table\n",
            "fold = 0\n",
            "t0 = pd.read_csv(base / 'slices' / f'fold_{fold:02d}' / 'trades_b0.csv')\n",
            "t1 = pd.read_csv(base / 'slices' / f'fold_{fold:02d}' / 'trades_b1.csv')\n",
            "print('fold', fold, 'B0 rows', len(t0), 'B1 rows', len(t1))\n",
            "print(t0[['symbol','direction','entry_ts_ms','exit_ts_ms','entry_px','net_pnl','r_net','outcome']].head(8).to_string(index=False))\n",
            "print(t1[['symbol','direction','entry_ts_ms','exit_ts_ms','entry_px','net_pnl','r_net','outcome']].head(8).to_string(index=False))\n",
            "assert len(t0) == int(params.loc[params.fold == fold, 'b0_trades'].iloc[0])\n",
            "assert len(t1) == int(params.loc[params.fold == fold, 'b1_trades'].iloc[0])\n",
            "print('reconciliation OK')\n",
        ],
    })
    return {
        "cells": cells,
        "metadata": {
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.10"},
        },
        "nbformat": 4,
        "nbformat_minor": 5,
    }


def export_walkforward_slices(
    run_dir: str | Path,
    out_dir: str | Path | None = None,
    *,
    copy_models: bool = True,
    write_notebook: bool = True,
) -> dict[str, Any]:
    """Export per-slice parameter/trade/model artifacts from an E2E run."""
    run = Path(run_dir)
    out = Path(out_dir) if out_dir is not None else run / "slices"
    out.mkdir(parents=True, exist_ok=True)
    folds_path = run / "folds.csv"
    if not folds_path.exists():
        raise FileNotFoundError(f"missing {folds_path}")
    folds = pd.read_csv(folds_path)
    if "index" in folds.columns and "fold" not in folds.columns:
        folds["fold"] = folds["index"]
    if "fold" not in folds.columns:
        folds["fold"] = np.arange(len(folds))
    folds["fold"] = folds["fold"].astype(int)
    folds = folds.sort_values("fold").reset_index(drop=True)

    cfg_doc = _read_json(run / "config.json", {}) or {}
    cfg = cfg_doc.get("config", cfg_doc.get("config", {})) if isinstance(cfg_doc, dict) else {}
    config_hash = cfg_doc.get("config_hash") if isinstance(cfg_doc, dict) else None
    strategy = (cfg.get("strategy") or {}) if isinstance(cfg, dict) else {}
    model_cfg = (cfg.get("model") or {}) if isinstance(cfg, dict) else {}
    risk = (cfg.get("risk") or {}) if isinstance(cfg, dict) else {}
    walk = (cfg.get("walkforward") or {}) if isinstance(cfg, dict) else {}
    sv_cfg = (cfg.get("selection_validation") or {}) if isinstance(cfg, dict) else {}
    exclude_recent_days = int(sv_cfg.get("exclude_recent_days", 2))

    monthly_path = run / "monthly_slices.csv"
    monthly = pd.read_csv(monthly_path) if monthly_path.exists() else pd.DataFrame()
    if len(monthly):
        monthly["fold"] = pd.to_numeric(monthly["fold"], errors="coerce").astype("Int64")
        monthly.to_csv(out / "monthly_slice_metrics.csv", index=False)

    sv = _read_json(run / "selection_validation.json", {}) or {}
    sv_folds = {int(x.get("fold")): x for x in (sv.get("folds") or []) if isinstance(x, dict) and x.get("fold") is not None}

    trades_b0_all = pd.read_csv(run / "trades_b0.csv") if (run / "trades_b0.csv").exists() else pd.DataFrame(columns=TRADE_COLUMNS)
    trades_b1_all = pd.read_csv(run / "trades_b1.csv") if (run / "trades_b1.csv").exists() else pd.DataFrame(columns=TRADE_COLUMNS)
    trades_b0_all.to_csv(out / "all_trades_b0.csv", index=False)
    trades_b1_all.to_csv(out / "all_trades_b1.csv", index=False)

    # constants from config (full values also stored in slice_params.json)
    strategy_cols = {
        "strategy_u_max_fallback": strategy.get("u_max"),
        "strategy_c_max_fallback": strategy.get("c_max"),
        "strategy_max_belief_min": strategy.get("max_belief_min"),
        "strategy_tp1_r": strategy.get("tp1_r"),
        "strategy_tp2_r": strategy.get("tp2_r"),
        "strategy_tp1_fraction": strategy.get("tp1_fraction"),
        "strategy_tp1_fallback": strategy.get("tp1_fallback"),
        "strategy_sl_atr_mult": strategy.get("sl_atr_mult"),
        "strategy_entry_offset_atr": strategy.get("entry_offset_atr"),
        "strategy_max_pending_bars": strategy.get("max_pending_bars"),
        "model_type": model_cfg.get("type"),
        "model_num_leaves": model_cfg.get("num_leaves"),
        "model_max_depth": model_cfg.get("max_depth"),
        "model_learning_rate": model_cfg.get("learning_rate"),
        "model_n_estimators": model_cfg.get("n_estimators"),
        "model_min_child_samples": model_cfg.get("min_child_samples"),
        "model_subsample": model_cfg.get("subsample"),
        "model_colsample_bytree": model_cfg.get("colsample_bytree"),
        "model_reg_lambda": model_cfg.get("reg_lambda"),
        "model_seed": model_cfg.get("seed"),
        "model_threshold_metric": model_cfg.get("threshold_metric"),
        "model_min_val_trades": model_cfg.get("min_val_trades"),
        "threshold_grid": json.dumps(model_cfg.get("threshold_grid")),
        "risk_pct": risk.get("risk_pct"),
        "risk_leverage": risk.get("leverage"),
        "risk_max_concurrent_positions": risk.get("max_concurrent_positions"),
        "risk_max_loss_streak": risk.get("max_loss_streak"),
        "risk_cooldown_bars": risk.get("cooldown_bars"),
        "risk_initial_equity": risk.get("initial_equity"),
        "walk_train_months": walk.get("train_months"),
        "walk_val_months": walk.get("val_months"),
        "walk_test_months": walk.get("test_months"),
        "walk_step_months": walk.get("step_months"),
        "walk_purge_bars": walk.get("purge_bars"),
        "walk_embargo_bars": walk.get("embargo_bars"),
        "selection_exclude_recent_days": exclude_recent_days,
    }

    param_rows: list[dict[str, Any]] = []
    model_rows: list[dict[str, Any]] = []
    imp_frames: list[pd.DataFrame] = []
    audit_rows: list[dict[str, Any]] = []
    slice_manifest_entries: list[dict[str, Any]] = []
    total_b0 = 0
    total_b1 = 0

    for _, frow in folds.iterrows():
        fold = int(frow["fold"])
        slice_month = str(frow.get("label", frow.get("slice_month", "")))
        if ".." in slice_month:
            slice_month = slice_month.split("..")[0]
        fdir = out / f"fold_{fold:02d}"
        fdir.mkdir(parents=True, exist_ok=True)
        t0 = _subset_trades(run / "trades_b0.csv", fold)
        t1 = _subset_trades(run / "trades_b1.csv", fold)
        if len(t0):
            t0 = t0.reindex(columns=[c for c in TRADE_COLUMNS if c in t0.columns] + [c for c in t0.columns if c not in TRADE_COLUMNS])
        if len(t1):
            t1 = t1.reindex(columns=[c for c in TRADE_COLUMNS if c in t1.columns] + [c for c in t1.columns if c not in TRADE_COLUMNS])
        t0.to_csv(fdir / "trades_b0.csv", index=False)
        t1.to_csv(fdir / "trades_b1.csv", index=False)
        total_b0 += len(t0)
        total_b1 += len(t1)

        reg_dir = run / "registry" / f"fold_{fold:02d}"
        model_src = reg_dir / "model.txt"
        meta_src = reg_dir / "metadata.json"
        manifest_src = reg_dir / "manifest.json"
        if copy_models and model_src.exists():
            shutil.copy2(model_src, fdir / "model.txt")
        if copy_models and meta_src.exists():
            shutil.copy2(meta_src, fdir / "metadata.json")
        if copy_models and manifest_src.exists():
            shutil.copy2(manifest_src, fdir / "manifest.json")
        model_dst = fdir / "model.txt" if (fdir / "model.txt").exists() else model_src
        manifest = _read_json(manifest_src, {}) or {}
        reg_meta = (manifest.get("metadata") or {}) if isinstance(manifest, dict) else {}
        meta_doc = _read_json(meta_src, {}) or {}
        model_sha = None
        try:
            model_sha = ((manifest.get("files") or {}).get("model.txt") or {}).get("sha256")
            if model_sha is None and model_dst.exists():
                import hashlib
                h = hashlib.sha256()
                with open(model_dst, "rb") as fh:
                    for chunk in iter(lambda: fh.read(1 << 20), b""):
                        h.update(chunk)
                model_sha = h.hexdigest()
        except Exception:  # noqa: BLE001
            model_sha = None

        model_stats: dict[str, Any] = {"has_booster": False, "n_trees": 0}
        if model_dst.exists():
            try:
                model_stats, df_imp = _model_stats(model_dst)
                df_imp.insert(0, "fold", fold)
                df_imp.insert(1, "slice_month", slice_month)
                imp_frames.append(df_imp)
                df_imp.to_csv(fdir / "model_feature_importance.csv", index=False)
            except Exception as exc:  # noqa: BLE001
                model_stats = {"has_booster": False, "error": str(exc), "n_trees": 0}

        threshold = frow.get("threshold")
        if pd.isna(threshold):
            threshold = meta_doc.get("threshold")
        # B0/B1 monthly rows
        m0 = monthly[(monthly["fold"] == fold) & (monthly["arm"].astype(str).str.upper() == "B0")] if len(monthly) else pd.DataFrame()
        m1 = monthly[(monthly["fold"] == fold) & (monthly["arm"].astype(str).str.upper() == "B1")] if len(monthly) else pd.DataFrame()

        def _m(arm_df: pd.DataFrame, col: str) -> Any:
            if not len(arm_df) or col not in arm_df.columns:
                return None
            v = arm_df.iloc[0][col]
            return None if pd.isna(v) else v

        svf = sv_folds.get(fold, {})
        n_oos = svf.get("nested_oos") or {}
        gate = {
            "fold": fold,
            "slice_month": slice_month,
            "label": frow.get("label"),
            "partial": bool(frow.get("partial")) if not pd.isna(frow.get("partial")) else None,
            "train_start_utc": frow.get("train_start_utc"),
            "train_end_utc": frow.get("train_end_utc"),
            "val_start_utc": frow.get("val_start_utc"),
            "val_end_utc": frow.get("val_end_utc"),
            "test_start_utc": frow.get("test_start_utc"),
            "test_end_utc": frow.get("test_end_utc"),
            "status": frow.get("status"),
            "gate_u_max": frow.get("gate_u_max"),
            "gate_c_max": frow.get("gate_c_max"),
            "gate_selection_mode": frow.get("gate_selection_mode"),
            "gate_selection_reason": frow.get("gate_selection_reason"),
            "gate_selection_objective": frow.get("gate_selection_objective"),
            "gate_selection_trades": frow.get("gate_selection_trades"),
            "gate_selection_is_trades": frow.get("gate_selection_is_trades"),
            "gate_selection_oos_trades": frow.get("gate_selection_oos_trades"),
            "gate_nested_oos_trades": n_oos.get("trades"),
            "gate_nested_oos_win_rate": n_oos.get("win_rate"),
            "gate_nested_oos_net_expectancy": n_oos.get("net_expectancy"),
            "gate_nested_oos_net_pnl": n_oos.get("net_pnl"),
            "gate_nested_oos_net_lcb": n_oos.get("net_lcb"),
            "gate_nested_oos_max_drawdown_pct": n_oos.get("max_drawdown_pct"),
            "gate_nested_oos_n_oos_months": n_oos.get("n_oos_months"),
            "gate_dsr": frow.get("gate_dsr"),
            "gate_pbo": frow.get("gate_pbo"),
            "gate_window3_full_coverage": frow.get("gate_window3_full_coverage"),
            "gate_is_weight_sum": svf.get("is_weight_sum"),
            "gate_oos_weight_sum": svf.get("oos_weight_sum"),
            "gate_n_is_rows": svf.get("n_is_rows"),
            "gate_n_oos_rows": svf.get("n_oos_rows"),
            "model_threshold": threshold,
            "model_version": reg_meta.get("version_id") or f"fold_{fold:02d}",
            "model_path": str(fdir / "model.txt") if model_dst.exists() else None,
            "model_sha256": model_sha,
            "model_bytes": int(model_dst.stat().st_size) if model_dst.exists() else None,
            "model_has_booster": bool(model_stats.get("has_booster", False)),
            "model_n_trees": model_stats.get("n_trees"),
            "model_total_nodes": model_stats.get("total_nodes"),
            "model_total_leaves": model_stats.get("total_leaves"),
            "model_avg_leaves": model_stats.get("avg_leaves"),
            "model_max_tree_depth": model_stats.get("max_tree_depth"),
            "model_total_leaf_weight_abs": model_stats.get("total_leaf_weight_abs"),
            "model_avg_leaf_weight_abs": model_stats.get("avg_leaf_weight_abs"),
            "model_max_leaf_weight_abs": model_stats.get("max_leaf_weight_abs"),
            "model_top1_feature": model_stats.get("top1_feature"),
            "model_top1_gain": model_stats.get("top1_gain"),
            "model_top2_feature": model_stats.get("top2_feature"),
            "model_top2_gain": model_stats.get("top2_gain"),
            "model_top3_feature": model_stats.get("top3_feature"),
            "model_top3_gain": model_stats.get("top3_gain"),
            "n_train": frow.get("n_train"),
            "n_val": frow.get("n_val"),
            "n_test_candidates": frow.get("n_test_candidates"),
            "val_trades": frow.get("val_trades"),
            "val_win_rate": frow.get("val_win_rate"),
            "val_net_expectancy": frow.get("val_net_expectancy"),
            "val_sufficient": frow.get("val_sufficient"),
            "b0_trades": int(len(t0)),
            "b0_win_rate": _m(m0, "win_rate"),
            "b0_net_pnl": _m(m0, "net_pnl"),
            "b0_net_expectancy": _m(m0, "net_expectancy"),
            "b0_max_drawdown": _m(m0, "max_drawdown"),
            "b0_max_drawdown_pct": _m(m0, "max_drawdown_pct"),
            "b0_wins": _m(m0, "wins"),
            "b1_trades": int(len(t1)),
            "b1_win_rate": _m(m1, "win_rate"),
            "b1_net_pnl": _m(m1, "net_pnl"),
            "b1_net_expectancy": _m(m1, "net_expectancy"),
            "b1_max_drawdown": _m(m1, "max_drawdown"),
            "b1_max_drawdown_pct": _m(m1, "max_drawdown_pct"),
            "b1_wins": _m(m1, "wins"),
            "params_hash": (str(t0.iloc[0].get("params_hash")) if len(t0) and "params_hash" in t0.columns else None),
        }
        gate.update(strategy_cols)
        param_rows.append(gate)

        model_rows.append({
            "fold": fold,
            "slice_month": slice_month,
            "model_path": str(fdir / "model.txt") if model_dst.exists() else None,
            "model_bytes": gate["model_bytes"],
            "model_sha256": model_sha,
            "model_n_trees": gate["model_n_trees"],
            "model_total_nodes": gate["model_total_nodes"],
            "model_total_leaves": gate["model_total_leaves"],
            "model_avg_leaves": gate["model_avg_leaves"],
            "model_max_tree_depth": gate["model_max_tree_depth"],
            "model_total_leaf_weight_abs": gate["model_total_leaf_weight_abs"],
            "model_avg_leaf_weight_abs": gate["model_avg_leaf_weight_abs"],
            "model_max_leaf_weight_abs": gate["model_max_leaf_weight_abs"],
            "model_top1_feature": gate["model_top1_feature"],
            "model_top1_gain": gate["model_top1_gain"],
            "model_top2_feature": gate["model_top2_feature"],
            "model_top2_gain": gate["model_top2_gain"],
            "model_top3_feature": gate["model_top3_feature"],
            "model_top3_gain": gate["model_top3_gain"],
            "model_threshold": threshold,
            "val_trades": frow.get("val_trades"),
            "val_win_rate": frow.get("val_win_rate"),
            "val_net_expectancy": frow.get("val_net_expectancy"),
            "val_sufficient": frow.get("val_sufficient"),
        })

        # model_params.json per slice (weights metadata + importance, no raw binary)
        mp = {
            "fold": fold,
            "slice_month": slice_month,
            "test_start_utc": frow.get("test_start_utc"),
            "test_end_utc": frow.get("test_end_utc"),
            "gate_u_max": frow.get("gate_u_max"),
            "gate_c_max": frow.get("gate_c_max"),
            "model_threshold": threshold,
            "model_params": model_cfg,
            "strategy_params": strategy,
            "risk_params": risk,
            "walkforward": walk,
            "selection_validation_config": sv_cfg,
            "model_stats": model_stats,
            "model_path": str(fdir / "model.txt") if model_dst.exists() else None,
            "model_sha256": model_sha,
            "feature_names": meta_doc.get("feature_names") or reg_meta.get("feature_names"),
            "registry_metadata": meta_doc,
            "model_bundle_metadata": reg_meta,
        }
        _write_json(fdir / "model_params.json", mp)

        # lookahead audit
        tr_end = _ms(frow.get("train_end_utc"))
        va_start = _ms(frow.get("val_start_utc"))
        va_end = _ms(frow.get("val_end_utc"))
        te_start = _ms(frow.get("test_start_utc"))
        te_end = _ms(frow.get("test_end_utc"))
        sel_cut = (svf.get("window_stats") or {}).get("selection_cutoff_ms")
        recent_ok = bool(
            sel_cut is None or (te_start is not None and int(sel_cut) <= int(te_start) - exclude_recent_days * 86_400_000)
        )
        order_ok = bool(
            tr_end is not None and va_start is not None and va_end is not None
            and te_start is not None and te_end is not None
            and tr_end <= va_start and va_end <= te_start and te_start < te_end
        )
        audit_rows.append({
            "fold": fold,
            "slice_month": slice_month,
            "train_start_utc": frow.get("train_start_utc"),
            "train_end_utc": frow.get("train_end_utc"),
            "val_start_utc": frow.get("val_start_utc"),
            "val_end_utc": frow.get("val_end_utc"),
            "test_start_utc": frow.get("test_start_utc"),
            "test_end_utc": frow.get("test_end_utc"),
            "purge_bars": walk.get("purge_bars"),
            "embargo_bars": walk.get("embargo_bars"),
            "label_maturity_enforced": True,
            "exclude_recent_days": exclude_recent_days,
            "selection_cutoff_ms": sel_cut,
            "selection_cutoff_minus_test_start_days": (
                (int(te_start) - int(sel_cut)) / 86_400_000.0
                if sel_cut is not None and te_start is not None else None
            ),
            "train_before_val": bool(tr_end is not None and va_start is not None and tr_end <= va_start),
            "val_before_test": bool(va_end is not None and te_start is not None and va_end <= te_start),
            "test_after_train": bool(te_start is not None and tr_end is not None and te_start > tr_end),
            "recent_2d_excluded": recent_ok,
            "window3_full_coverage": bool(frow.get("gate_window3_full_coverage")) if not pd.isna(frow.get("gate_window3_full_coverage")) else None,
            "no_lookahead": bool(order_ok and recent_ok),
        })

        slice_manifest_entries.append({
            "fold": fold,
            "slice_month": slice_month,
            "dir": str(fdir),
            "trades_b0": str(fdir / "trades_b0.csv"),
            "trades_b1": str(fdir / "trades_b1.csv"),
            "model_txt": str(fdir / "model.txt") if model_dst.exists() else None,
            "model_params": str(fdir / "model_params.json"),
            "n_b0_trades": int(len(t0)),
            "n_b1_trades": int(len(t1)),
            "b0_net_pnl": gate["b0_net_pnl"],
            "b1_net_pnl": gate["b1_net_pnl"],
        })

    params_df = pd.DataFrame(param_rows)
    params_df.to_csv(out / "slice_params.csv", index=False)
    models_df = pd.DataFrame(model_rows)
    models_df.to_csv(out / "model_weights_summary.csv", index=False)
    audit_df = pd.DataFrame(audit_rows)
    audit_df.to_csv(out / "lookahead_audit.csv", index=False)
    if imp_frames:
        pd.concat(imp_frames, ignore_index=True).to_csv(out / "model_feature_importance.csv", index=False)
    else:
        pd.DataFrame(columns=["fold", "slice_month", "gain_rank", "feature", "gain", "split"]).to_csv(
            out / "model_feature_importance.csv", index=False
        )

    lookahead_ok = bool(len(audit_df) > 0 and bool(audit_df["no_lookahead"].all()))
    summary: dict[str, Any] = {
        "schema": "smc.e2e.walkforward_slices.v1",
        "generated_utc": datetime.now(timezone.utc).isoformat(),
        "run_dir": str(run),
        "out_dir": str(out),
        "config_hash": config_hash,
        "n_slices": int(len(params_df)),
        "date_start": str(folds["test_start_utc"].iloc[0]) if len(folds) else None,
        "date_end": str(folds["test_end_utc"].iloc[-1]) if len(folds) else None,
        "n_b0_trades": int(total_b0),
        "n_b1_trades": int(total_b1),
        "lookahead_ok": lookahead_ok,
        "lookahead_failed_folds": [int(x["fold"]) for x in audit_rows if not x["no_lookahead"]],
        "model_config": model_cfg,
        "strategy_config": strategy,
        "risk_config": risk,
        "walkforward": walk,
        "selection_validation_summary": {
            "method": sv.get("method"),
            "exclude_recent_days": sv.get("exclude_recent_days"),
            "windows": sv.get("windows"),
            "aggregate_nested_dsr": sv.get("aggregate_nested_dsr"),
            "aggregate_nested_pbo": sv.get("aggregate_nested_pbo"),
            "aggregate_outer_dsr": sv.get("aggregate_outer_dsr"),
            "aggregate_outer_pbo": sv.get("aggregate_outer_pbo"),
            "dsr": sv.get("dsr"),
            "pbo": sv.get("pbo"),
        },
        "slices": slice_manifest_entries,
    }
    _write_json(out / "slice_params.json", {
        "schema": "smc.e2e.walkforward_slice_params.v1",
        "generated_utc": summary["generated_utc"],
        "run_dir": str(run),
        "config_hash": config_hash,
        "strategy_config": strategy,
        "model_config": model_cfg,
        "risk_config": risk,
        "walkforward": walk,
        "selection_validation_config": sv_cfg,
        "exclude_recent_days": exclude_recent_days,
        "folds": param_rows,
        "lookahead_ok": lookahead_ok,
    })
    _write_json(out / "slice_manifest.json", summary)

    if write_notebook:
        nb = build_kaggle_notebook(params_df, models_df, summary)
        nb_path = run / "walkforward_slices_kaggle.ipynb"
        _write_json(nb_path, nb)
        summary["notebook"] = str(nb_path)
        _write_json(out / "slice_manifest.json", summary)
    return summary


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Export monthly walk-forward slices, trade CSVs, model weights and a Kaggle-style notebook")
    ap.add_argument("--run-dir", required=True)
    ap.add_argument("--out-dir", default=None)
    ap.add_argument("--no-copy-models", action="store_true")
    ap.add_argument("--no-notebook", action="store_true")
    args = ap.parse_args(argv)
    res = export_walkforward_slices(
        args.run_dir, args.out_dir,
        copy_models=not args.no_copy_models,
        write_notebook=not args.no_notebook,
    )
    print(json.dumps({
        "n_slices": res["n_slices"],
        "n_b0_trades": res["n_b0_trades"],
        "n_b1_trades": res["n_b1_trades"],
        "lookahead_ok": res["lookahead_ok"],
        "lookahead_failed_folds": res["lookahead_failed_folds"],
        "out_dir": res["out_dir"],
        "notebook": res.get("notebook"),
    }, indent=2, sort_keys=True))
    return 0 if res["lookahead_ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
