#!/usr/bin/env python
"""Prepare deterministic production-window signals and 1m reference for Nautilus.

Run under the rdagent Python 3.10 environment (uses the research pipeline):

  $PY -m smc_e2e.parity.nautilus_prod_prep \
      --config configs/e2e_bybit.yaml \
      --start 2024-04-01 --end 2024-04-08 \
      --e2e-run reports/e2e/bybit_1m_monthly_v1 \
      --out reports/nautilus_prod_2024-04-01_2024-04-08

Outputs ``signals.csv`` (causal 15m SMC v4 B0 candidates passing the selected
monthly ``u_max/c_max`` gate, with exact V5 entry/SL/TP levels) and
``meta.json`` for ``nautilus_prod_backtest.py``.  It also runs the pure-Python
1m simulator on the same interval/gate and writes ``reference_rounds.csv`` +
``reference_metrics.json`` for comparison.  No holdout data is touched.
"""
from __future__ import annotations

import argparse
import json
from dataclasses import replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd

from ..config import config_hash, load_config, validate_config
from ..evaluation.walkforward import parse_date_ms
from ..features.smc import build_candidates
from ..governance import assert_research_window
from ..pipeline.e2e import prepare_panel, run_baseline_backtest
from ..risk.engine import BYBIT_SPECS, MAKER_FEE_RATE, TAKER_FEE_RATE, round_price
from ..types import BAR_MS

__all__ = ["prepare_production_window", "main"]


def _iso(ts_ms: int | None) -> str | None:
    if ts_ms is None:
        return None
    return datetime.fromtimestamp(int(ts_ms) / 1000.0, tz=timezone.utc).isoformat()


def _parse_utc(s: str) -> int:
    return int(datetime.fromisoformat(str(s).replace("Z", "+00:00")).timestamp() * 1000)


def _select_fold(folds: pd.DataFrame, start_ms: int, fold_index: int | None) -> dict[str, Any]:
    if fold_index is not None:
        rows = folds.loc[folds["index"] == int(fold_index)]
    else:
        starts = folds["test_start_utc"].map(_parse_utc)
        ends = folds["test_end_utc"].map(_parse_utc)
        rows = folds.loc[(starts <= int(start_ms)) & (ends > int(start_ms))]
    if len(rows) == 0:
        raise ValueError(f"no fold in e2e run matches fold={fold_index} start_ms={start_ms}")
    r = rows.iloc[0]
    return {
        "fold": int(r["index"]),
        "label": str(r.get("label", "")),
        "gate_u_max": float(r["gate_u_max"]),
        "gate_c_max": float(r["gate_c_max"]),
        "threshold": float(r["threshold"]) if pd.notna(r.get("threshold")) else None,
        "test_start_utc": str(r["test_start_utc"]),
        "test_end_utc": str(r["test_end_utc"]),
    }


def prepare_production_window(
    *,
    config_path: str,
    start_ms: int,
    end_ms: int,
    e2e_run: str,
    out_dir: str | Path,
    fold_index: int | None = None,
    with_reference: bool = True,
) -> dict[str, Any]:
    cfg = load_config(config_path)
    validate_config(cfg)
    assert_research_window(int(start_ms), int(end_ms))
    out = Path(out_dir)
    out.mkdir(parents=True, exist_ok=True)

    folds_path = Path(e2e_run) / "folds.csv"
    if not folds_path.exists():
        raise FileNotFoundError(f"folds.csv missing: {folds_path}")
    fold = _select_fold(pd.read_csv(folds_path), int(start_ms), fold_index)
    gate_u, gate_c = float(fold["gate_u_max"]), float(fold["gate_c_max"])

    bars_15m, funding, smc_features, panel = prepare_panel(cfg)
    cands = build_candidates(smc_features, cfg, apply_gate=False)
    if len(cands) == 0:
        raise RuntimeError("no candidates built")
    ts = cands["ts_ms"].astype("int64")
    mask = (
        (ts >= int(start_ms)) & (ts < int(end_ms))
        & (cands["u"].astype(float) <= gate_u)
        & (cands["c"].astype(float) < gate_c)
    )
    sub = cands.loc[mask].copy().sort_values(["ts_ms", "symbol"]).reset_index(drop=True)
    rows: list[dict[str, Any]] = []
    for r in sub.itertuples(index=False):
        sym = str(r.symbol)
        spec = BYBIT_SPECS[sym]
        d = int(r.direction)
        close = float(r.close)
        atr = float(r.atr)
        sl_dist = float(r.sl_dist)
        entry = round_price(close - d * float(cfg.strategy.entry_offset_atr) * atr, spec)
        sl = round_price(entry - d * sl_dist, spec)
        tp1 = round_price(entry + d * float(cfg.strategy.tp1_r) * sl_dist, spec)
        tp2 = round_price(entry + d * float(cfg.strategy.tp2_r) * sl_dist, spec)
        rows.append({
            "symbol": sym,
            "signal_ts_ms": int(r.ts_ms),
            "direction": d,
            "score": float(r.score),
            "u": float(r.u),
            "c": float(r.c),
            "close": close,
            "atr": atr,
            "sl_dist": sl_dist,
            "entry_limit": float(entry),
            "sl": float(sl),
            "tp1": float(tp1),
            "tp2": float(tp2),
            "expiry_ts_ms": int(r.ts_ms) + int(cfg.strategy.max_pending_bars) * BAR_MS,
            "fold": int(fold["fold"]),
            "gate_u_max": gate_u,
            "gate_c_max": gate_c,
        })
    signals = pd.DataFrame(rows)
    signals.to_csv(out / "signals.csv", index=False)

    meta: dict[str, Any] = {
        "schema": "smc.e2e.nautilus_prod_prep.v1",
        "config_path": str(Path(config_path).resolve()),
        "config_hash": config_hash(cfg),
        "e2e_run": str(Path(e2e_run).resolve()),
        "fold": fold,
        "start_ms": int(start_ms),
        "end_ms": int(end_ms),
        "start_utc": _iso(start_ms),
        "end_utc": _iso(end_ms),
        "symbols": list(cfg.universe.symbols),
        "gate_u_max": gate_u,
        "gate_c_max": gate_c,
        "n_signals": int(len(signals)),
        "signals_by_symbol": signals.groupby("symbol").size().to_dict() if len(signals) else {},
        "strategy": {
            "entry_offset_atr": float(cfg.strategy.entry_offset_atr),
            "sl_atr_mult": float(cfg.strategy.sl_atr_mult),
            "sl_floor_pct": float(cfg.strategy.sl_floor_pct),
            "tp1_r": float(cfg.strategy.tp1_r),
            "tp2_r": float(cfg.strategy.tp2_r),
            "tp1_fraction": float(cfg.strategy.tp1_fraction),
            "tp1_fallback": bool(cfg.strategy.tp1_fallback),
            "max_pending_bars": int(cfg.strategy.max_pending_bars),
            "max_pending_ms": int(cfg.strategy.max_pending_bars) * BAR_MS,
            "max_belief_min": float(cfg.strategy.max_belief_min),
        },
        "risk": {
            "risk_pct": float(cfg.risk.risk_pct),
            "pool_margin": float(cfg.risk.pool_margin),
            "leverage": float(cfg.risk.leverage),
            "max_concurrent_positions": int(cfg.risk.max_concurrent_positions),
            "max_loss_streak": int(cfg.risk.max_loss_streak),
            "cooldown_bars": int(cfg.risk.cooldown_bars),
            "initial_equity": float(cfg.risk.initial_equity),
            "enable_daily_loss_limit": bool(cfg.risk.enable_daily_loss_limit),
            "enable_kill_switch": bool(cfg.risk.enable_kill_switch),
        },
        "costs": {
            "maker_fee_rate": float(cfg.costs.maker_fee_rate),
            "taker_fee_rate": float(cfg.costs.taker_fee_rate),
            "taker_slippage_bps": float(cfg.costs.taker_slippage_bps),
            "include_funding": bool(cfg.costs.include_funding),
        },
        "paths": {
            "execution_root": str(cfg.data.execution_root),
            "mark_root": str(cfg.data.mark_root),
            "funding_root": str(cfg.data.funding_root),
            "signals_csv": str((out / "signals.csv").resolve()),
        },
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if with_reference:
        cfg_ref = replace(
            cfg,
            strategy=replace(cfg.strategy, u_max=gate_u, c_max=gate_c),
            gate_tuning=replace(cfg.gate_tuning, enabled=False),
        )
        ref = run_baseline_backtest(cfg_ref, start=_iso(start_ms), end=_iso(end_ms))
        pd.DataFrame(ref["rounds"]).to_csv(out / "reference_rounds.csv", index=False)
        ref_metrics = {
            k: (float(v) if isinstance(v, (int, float)) else v) for k, v in ref["metrics"].items()
        }
        (out / "reference_metrics.json").write_text(
            json.dumps(ref_metrics, indent=2, sort_keys=True) + "\n", encoding="utf-8",
        )
        meta["reference"] = {
            "n_rounds": len(ref["rounds"]),
            "metrics": ref_metrics,
            "simulator_execution": "1m OHLC conservative SL-first",
        }
        (out / "meta.json").write_text(json.dumps(meta, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Prepare production-window signals + 1m reference")
    parser.add_argument("--config", default="configs/e2e_bybit.yaml")
    parser.add_argument("--start", required=True)
    parser.add_argument("--end", required=True)
    parser.add_argument("--e2e-run", default="reports/e2e/bybit_1m_monthly_v1")
    parser.add_argument("--fold", type=int, default=None)
    parser.add_argument("--out", required=True)
    parser.add_argument("--skip-reference", action="store_true")
    args = parser.parse_args(argv)
    meta = prepare_production_window(
        config_path=args.config,
        start_ms=parse_date_ms(args.start),
        end_ms=parse_date_ms(args.end),
        e2e_run=args.e2e_run,
        out_dir=args.out,
        fold_index=args.fold,
        with_reference=not args.skip_reference,
    )
    print(json.dumps({
        "out": args.out,
        "fold": meta["fold"],
        "n_signals": meta["n_signals"],
        "signals_by_symbol": meta["signals_by_symbol"],
        "start_utc": meta["start_utc"],
        "end_utc": meta["end_utc"],
    }, indent=2, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
